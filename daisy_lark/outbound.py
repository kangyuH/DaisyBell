"""Validate Feishu send payloads and stage caller-supplied media for the CLI."""

import base64
import http.client
import ipaddress
import json
import posixpath
import re
import socket
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from urllib.parse import unquote, urljoin, urlsplit

IMAGE_LIMIT = 5 * 1024 * 1024
FILE_LIMIT = 100 * 1024 * 1024
INLINE_LIMIT = 6 * 1024 * 1024
MEDIA_FIELDS = {
    "image": ("--image", "image_key"),
    "file": ("--file", "file_key"),
    "audio": ("--audio", "file_key"),
    "media": ("--video", "file_key"),
}


class LarkError(ValueError):
    def __init__(self, status, message, details=None):
        super().__init__(message)
        self.status = status
        self.details = details


@dataclass
class Upload:
    path: str
    limit: int
    data: bytes | None = None
    url: str | None = None


@dataclass
class Outbound:
    msg_type: str
    content: dict
    args: list
    stdin: str | None = None
    uploads: list[Upload] = field(default_factory=list)


def resource_key(value, field):
    prefix = "img_" if field == "image_key" else "file_"
    if not isinstance(value, str) or not re.fullmatch(prefix + r"[A-Za-z0-9_-]{1,256}", value):
        raise LarkError(422, f"{field} must be a Feishu resource key")
    return value


def json_content(msg_type, content):
    try:
        encoded = json.dumps(content, ensure_ascii=False, allow_nan=False)
        encoded.encode("utf-8")
    except (ValueError, TypeError, RecursionError) as exc:
        raise LarkError(422, "content must be valid JSON") from exc
    return Outbound(msg_type, content, ["--msg-type", msg_type, "--content", "-"], encoded)


def validate_native(msg_type, content):
    if not isinstance(content, dict) or not content:
        raise LarkError(422, "content must be a nonempty JSON object")
    if msg_type in MEDIA_FIELDS:
        resource_key(content.get(MEDIA_FIELDS[msg_type][1]), MEDIA_FIELDS[msg_type][1])
        if msg_type == "media":
            resource_key(content.get("image_key"), "image_key")
    elif msg_type in ("text", "share_chat", "share_user"):
        name = {"text": "text", "share_chat": "chat_id", "share_user": "user_id"}[msg_type]
        if not isinstance(content.get(name), str) or not content[name].strip():
            raise LarkError(422, f"content.{name} is required for {msg_type}")
    elif msg_type == "interactive":
        if content.get("type") == "template":
            data = content.get("data")
            if not isinstance(data, dict) or not isinstance(data.get("template_id"), str) or not data["template_id"]:
                raise LarkError(422, "A card template requires content.data.template_id")
        elif not any(isinstance(content.get(name), kind) for name, kind in (
            ("elements", list), ("body", dict), ("header", dict),
        )):
            raise LarkError(422, "Interactive content must contain a card or template")
    elif msg_type != "post":
        raise LarkError(422, "Unsupported Feishu message type")


def post_with_attachments(content, keys):
    if keys:
        if "files" in content:
            raise LarkError(422, "Specify attachments in either content.files or attachment_keys")
        content = dict(content, files=[{"key": key} for key in keys])
    if "files" in content:
        files = content["files"]
        if not isinstance(files, list) or not all(isinstance(item, dict) for item in files):
            raise LarkError(422, "content.files must be an array of file objects")
        for item in files:
            resource_key(item.get("key"), "file_key")
    locales = [
        value for name, value in content.items()
        if re.fullmatch(r"[a-z]{2}_[a-z]{2}", name)
    ]
    if not locales and not content.get("files"):
        raise LarkError(422, "A rich-text post requires localized content or attachments")
    for locale in locales:
        if not isinstance(locale, dict) or not isinstance(locale.get("content"), list):
            raise LarkError(422, "Each post language requires a content array")
    return content


def source_url(value):
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]+", value) or "\\" in value:
        raise LarkError(422, "media URL must be an HTTP or HTTPS URL")
    try:
        target = urlsplit(value)
        host = target.hostname
        target.port  # Reject malformed explicit ports.
    except ValueError as exc:
        raise LarkError(422, "media URL must be an HTTP or HTTPS URL") from exc
    if target.scheme not in ("http", "https") or not host or target.username is not None:
        raise LarkError(422, "media URL must use HTTP or HTTPS without credentials")
    return target


def media_source(flag, key_field, source):
    if not isinstance(source, dict) or source.keys() - {"key", "url", "filename", "data_base64"}:
        raise LarkError(422, "Media source must contain key, url, or data_base64")
    if len(source.keys() & {"key", "url", "data_base64"}) != 1:
        raise LarkError(422, "Specify exactly one of key, url, or data_base64 for each media source")
    if "key" in source:
        if "filename" in source:
            raise LarkError(422, "filename applies only to media uploads")
        key = resource_key(source["key"], key_field)
        return [flag, key], key, None

    limit = IMAGE_LIMIT if key_field == "image_key" else FILE_LIMIT
    filename = source.get("filename")
    data = url = None
    if "url" in source:
        url = source["url"]
        target = source_url(url)
        if "filename" not in source:
            filename = unquote(posixpath.basename(target.path)) or "download"
    else:
        encoded = source["data_base64"]
        inline_limit = min(limit, INLINE_LIMIT)
        if not isinstance(encoded, str) or len(encoded) > 4 * ((inline_limit + 2) // 3):
            raise LarkError(422, "Inline media is invalid or exceeds its upload size limit")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise LarkError(422, "data_base64 must contain valid base64") from exc
        if not data or len(data) > inline_limit:
            raise LarkError(422, "Inline media is empty or exceeds its upload size limit")
    if (
        not isinstance(filename, str) or not filename.strip() or not filename.isprintable()
        or filename in (".", "..") or "/" in filename or "\\" in filename
        or len(filename.encode("utf-8")) > 255
    ):
        raise LarkError(422, "Provide a filename without directory components or special characters")
    path = f"{flag[2:]}/{filename}"
    placeholder = "img_dryrun_upload" if key_field == "image_key" else "file_dryrun_upload"
    return [flag, path], placeholder, Upload(path, limit, data, url)


def media_content(msg_type, source, cover):
    if msg_type not in MEDIA_FIELDS or (cover is not None) != (msg_type == "media"):
        raise LarkError(422, "Media requires a media message type and a cover for video")
    flag, key_field = MEDIA_FIELDS[msg_type]
    args, key, upload = media_source(flag, key_field, source)
    outbound = Outbound(msg_type, {key_field: key}, args)
    if upload is not None:
        outbound.uploads.append(upload)
    if cover is not None:
        args, key, upload = media_source("--video-cover", "image_key", cover)
        outbound.args.extend(args)
        outbound.content["image_key"] = key
        if upload is not None:
            outbound.uploads.append(upload)
    return outbound


def message_content(*, text, markdown, mentions, msg_type, content, media, video_cover, attachment_keys):
    if sum(value is not None for value in (text, content, media)) != 1:
        raise LarkError(422, "Specify exactly one of text, content, or media")
    if attachment_keys is not None and not isinstance(attachment_keys, list):
        raise LarkError(422, "attachment_keys must be an array of Feishu file keys")
    keys = [resource_key(key, "file_key") for key in (attachment_keys or [])]
    if text is not None:
        if not isinstance(text, str) or not text.strip() or msg_type is not None or video_cover is not None:
            raise LarkError(422, "text must be nonempty and uses its own message format")
        if not markdown and not mentions and not keys:
            return Outbound("text", {"text": text}, ["--text", "-"], text)
        paragraphs = []
        if mentions:
            paragraphs.append([{"tag": "at", "user_id": user_id} for user_id in mentions])
        paragraphs.append([{"tag": "md" if markdown else "text", "text": text}])
        post = post_with_attachments({"zh_cn": {"content": paragraphs}}, keys)
        return json_content("post", post)
    if msg_type is None or markdown or mentions:
        raise LarkError(422, "content and media require msg_type and use their own message format")
    if keys and msg_type != "post":
        raise LarkError(422, "attachment_keys require a rich-text post")
    if media is not None:
        return media_content(msg_type, media, video_cover)
    if video_cover is not None:
        raise LarkError(422, "video_cover applies only to media")
    validate_native(msg_type, content)
    if msg_type == "post":
        content = post_with_attachments(content, keys)
    return json_content(msg_type, content)


def connect_public(address, timeout, source_address):
    """Validate and pin the address used for TLS, keeping the original hostname for SNI."""
    host, port = address
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    public = []
    for *_, sockaddr in addresses:
        ip = ipaddress.ip_address(sockaddr[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise LarkError(403, "media URL must resolve to a public network address")
        public.append(str(ip))
    deadline = monotonic() + timeout
    for ip in public:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        try:
            return socket.create_connection((ip, port), remaining, source_address)
        except OSError:
            continue
    raise OSError("Could not connect to the media host")


def save_download(response, destination, limit, deadline):
    header = response.getheader("Content-Length")
    expected = int(header) if header is not None else None
    if expected is not None and not 0 < expected <= limit:
        raise LarkError(422, "URL media is empty or exceeds its upload size limit")
    total = 0
    with destination.open("wb") as output:
        while chunk := response.read1(64 * 1024):
            total += len(chunk)
            if total > limit:
                raise LarkError(422, "URL media exceeds its upload size limit")
            if monotonic() > deadline:
                raise LarkError(502, "media URL download timed out")
            output.write(chunk)
    if total == 0 or (expected is not None and total != expected):
        raise LarkError(502, "media URL returned an empty or incomplete file")


def download_media(url, destination, limit):
    target = source_url(url)
    deadline = monotonic() + 30
    try:
        for _ in range(5):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise LarkError(502, "media URL download timed out")
            connect = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
            connection = connect(target.hostname, target.port, timeout=min(8, remaining))
            # The dialer checks every redirect destination and retains TLS hostname verification.
            connection._create_connection = connect_public
            path = target.path or "/"
            if target.query:
                path += "?" + target.query
            try:
                connection.request("GET", path)
                with connection.getresponse() as response:
                    if response.status == 200:
                        save_download(response, destination, limit, deadline)
                        return
                    if response.status not in (301, 302, 303, 307, 308):
                        raise LarkError(502, "media URL did not return a file")
                    location = response.getheader("Location")
                    if not location:
                        raise LarkError(502, "media URL redirect has no location")
                    redirected = source_url(urljoin(target.geturl(), location))
                    if target.scheme == "https" and redirected.scheme == "http":
                        raise LarkError(403, "media URL cannot redirect from HTTPS to HTTP")
                    target = redirected
            finally:
                connection.close()
        raise LarkError(502, "media URL returned too many redirects")
    except LarkError:
        raise
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise LarkError(502, "media URL could not be downloaded") from exc


def stage_uploads(uploads, directory):
    for upload in uploads:
        path = Path(directory, upload.path)
        try:
            path.parent.mkdir()
            if upload.url:
                download_media(upload.url, path, upload.limit)
            else:
                path.write_bytes(upload.data)
        except OSError as exc:
            raise LarkError(502, "media could not be staged for upload") from exc
