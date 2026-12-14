"""Bounded, non-replayable upload of one attachment using the bound Feishu app."""

import hashlib
import http.client
import json
import os
import re
import selectors
import subprocess
import secrets
import threading
from contextlib import closing
from pathlib import Path
from time import monotonic
from urllib.parse import urlencode

from .diagnostics import failure
from .outbound import LarkError, resource_key

MAX_FILE_SIZE = 30_000_000
CHUNK_SIZE = 256 * 1024
_IO_TIMEOUT = 30
_TOTAL_TIMEOUT = 300
_RESPONSE_LIMIT = 64 * 1024
_TOKEN_LIMIT = 16 * 1024
_tokens = {}
_token_lock = threading.Lock()


def _config_error():
    return LarkError(503, "Feishu attachment upload unavailable", {
        "stage": "upload_auth", "reason": "configuration", "retryable": False,
        "action": "Check the source bot's upload configuration and mounted credential.",
    })


def validate(binding):
    """Return the declared app and tenant without accessing credentials."""
    config = binding.get("upload")
    if binding.get("as", "bot") != "bot" or not isinstance(config, dict):
        raise _config_error()
    identity = (config.get("app_id"), config.get("tenant_id"))
    if not all(isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,256}", item)
               for item in identity):
        raise _config_error()
    sources = config.keys() - {"app_id", "tenant_id"}
    if sources == {"profile_home"}:
        profile = binding.get("profile")
        if not isinstance(profile, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", profile):
            raise _config_error()
    elif sources not in ({"token_file"}, {"app_secret_file"}):
        raise _config_error()
    path = config[next(iter(sources))]
    if not isinstance(path, str) or not Path(path).is_absolute() or not path.isprintable():
        raise _config_error()
    return identity


def validate_filename(filename):
    if (not isinstance(filename, str) or not filename.strip() or not filename.isprintable()
            or filename in (".", "..") or any(c in filename for c in '/\\"')
            or len(filename.encode("utf-8")) > 255):
        raise LarkError(422, "Expected a printable attachment name without quotes or path components")
    return filename


def _read_credential(path):
    try:
        with open(path, "rb") as source:
            raw = source.read(_TOKEN_LIMIT + 1)
        value = raw.decode("ascii").strip()
    except (OSError, UnicodeError):
        raise _config_error() from None
    if len(raw) > _TOKEN_LIMIT or not re.fullmatch(r"[!-~]+", value):
        raise _config_error()
    return value


def _response(conn, stage):
    with conn.getresponse() as response:
        status = response.status
        raw = response.read(_RESPONSE_LIMIT + 1)
        log_id = response.getheader("X-Tt-Logid")
        truncated = bool(response.length)
    try:
        payload = json.loads(raw) if len(raw) <= _RESPONSE_LIMIT and not truncated else None
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict):
        payload = {}
    return _checked_response(payload, status, stage, log_id, truncated)


def _checked_response(payload, status, stage, log_id=None, truncated=False):
    code = payload.get("code")
    if 200 <= status < 300 and type(code) is int and code == 0:
        return payload
    nested = payload.get("error")
    if isinstance(nested, dict):
        log_id = nested.get("log_id") or log_id
    reason = "platform_rejected" if not 200 <= status < 300 or code else "invalid_response"
    error = failure(stage, reason, {"code": code, "log_id": log_id})
    if status == 429 or code == 99991400:
        error.status = 429
        error.details.update(reason="rate_limited", action="Respect the rate limit and retry with a fresh ticket.")
    error.details.update(http_status=status, retryable=error.status == 429 or status >= 500)
    raise error


def _token(config, identity):
    if "token_file" in config:
        # A mounted, externally refreshed tenant token. Never cache this file.
        return _read_credential(config["token_file"])
    secret = _read_credential(config["app_secret_file"])
    secret_hash = hashlib.sha256(secret.encode()).digest()
    now = monotonic()
    with _token_lock:
        cached = _tokens.get(identity)
        if cached and cached[0] == secret_hash and now < cached[1]:
            return cached[2]

    form = urlencode(dict(grant_type="client_credentials", client_id=identity[0], client_secret=secret))
    with closing(http.client.HTTPSConnection("accounts.feishu.cn", timeout=_IO_TIMEOUT)) as conn:
        conn.request("POST", "/oauth/v3/token", form,
                     {"Content-Type": "application/x-www-form-urlencoded"})
        result = _response(conn, "upload_auth")
    token, ttl = result.get("access_token"), result.get("expires_in")
    if (not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,16384}", token)
            or type(ttl) is not int or ttl <= 0):
        raise failure("upload_auth", "invalid_response")
    with _token_lock:
        _tokens[identity] = (secret_hash, now + ttl - 60, token)
    return token


def _multipart(filename, boundary):
    prefix = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file_type"\r\n\r\nstream\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file_name"\r\n\r\n{filename}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        'Content-Type: application/octet-stream\r\n\r\n'
    ).encode("utf-8")
    return prefix, f"\r\n--{boundary}--\r\n".encode("ascii")


def _chunks(stream, size, digest, prefix, suffix, deadline):
    # HTTPConnection sends each yielded block before requesting the next one.
    # read1 avoids waiting for an entire buffer on a slow or paused sender.
    read = getattr(stream, "read1", stream.read)
    yield prefix
    remaining = size
    while remaining:
        if monotonic() >= deadline:
            raise TimeoutError
        block = read(min(remaining, CHUNK_SIZE))
        if not block or len(block) > remaining:
            raise LarkError(400, "Attachment length mismatch", {
                "stage": "upload", "reason": "length_mismatch", "retryable": True,
                "action": "Check the source file and request a fresh upload ticket.",
            })
        remaining -= len(block)
        digest.update(block)
        yield block
    if monotonic() >= deadline:
        raise TimeoutError
    yield suffix


def _connection(timeout):
    return http.client.HTTPSConnection("open.feishu.cn", timeout=timeout)


_HELPER = "/usr/local/bin/daisy-bot-upload"


def _profile_environment(binding):
    """Read only public profile metadata. Leave all keychain access to the CLI."""
    config = binding["upload"]
    home = Path(config["profile_home"])
    try:
        entries = json.loads((home / ".lark-cli/config.json").read_bytes())["apps"]
        app, = [a for a in entries if a.get("name") == binding["profile"]]
        if (app["appId"] != config["app_id"] or app["brand"] != "feishu" or
                app["appSecret"].get("source") != "keychain"):
            raise _config_error()
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        raise _config_error() from None
    return dict(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
                XDG_DATA_HOME=str(home / ".local/share"), XDG_CACHE_HOME=str(home / ".cache"),
                XDG_STATE_HOME=str(home / ".local/state"), PATH="/usr/local/bin:/usr/bin:/bin")


def _profile_upload(binding, boundary, length, chunks, deadline):
    env = _profile_environment(binding)
    argv = [_HELPER, binding["profile"], boundary, str(length)]
    try:
        child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
                                 stderr=subprocess.DEVNULL, cwd=env["HOME"], env=env)
    except OSError:
        raise failure("upload_auth", "transport_unavailable") from None
    # The pipe bounds read-ahead. A blocked child cannot hold an upload slot indefinitely.
    complete = False
    with child, selectors.DefaultSelector() as selector:
        try:
            os.set_blocking(child.stdin.fileno(), False)
            selector.register(child.stdin, selectors.EVENT_WRITE)
            try:
                for chunk in chunks:
                    view = memoryview(chunk)
                    while view:
                        if not selector.select(min(_IO_TIMEOUT, deadline - monotonic())):
                            raise TimeoutError
                        count = child.stdin.write(view)
                        if count:
                            view = view[count:]
                complete = True
            except BrokenPipeError:
                pass  # Read the helper's exit status and safe platform diagnostic.
            child.stdin.close()
            code = child.wait(timeout=min(_IO_TIMEOUT, deadline - monotonic()))
            raw = child.stdout.read(_RESPONSE_LIMIT + 1)
        except subprocess.TimeoutExpired:
            raise TimeoutError from None
        finally:
            if child.poll() is None:
                child.kill()
    if code == 3:
        raise failure("upload_auth", "permission_denied")
    if code or not raw:
        raise failure("upload", "transport_error")
    try:
        result = json.loads(raw)
        status = result["http_status"]
        if type(status) is not int:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise failure("upload", "invalid_response") from None
    _checked_response(result, status, "upload")
    if not complete:
        raise failure("upload", "transport_error")
    return result


def upload(binding, filename, stream, size):
    """Forward exactly size bytes. No redirects, automatic replays, or temporary files."""
    identity = validate(binding)
    validate_filename(filename)
    if type(size) is not int or size <= 0:
        raise LarkError(422, "Attachment length must be positive")
    if size > MAX_FILE_SIZE:
        raise LarkError(413, "Attachment exceeds the file size limit")

    boundary = secrets.token_hex(24)
    prefix, suffix = _multipart(filename, boundary)
    digest = hashlib.sha256()
    deadline = monotonic() + _TOTAL_TIMEOUT
    stage = "upload_auth"
    try:
        length = len(prefix) + size + len(suffix)
        body = _chunks(stream, size, digest, prefix, suffix, deadline)
        if "profile_home" in binding["upload"]:
            stage = "upload"
            result = _profile_upload(binding, boundary, length, body, deadline)
        else:
            token = _token(binding["upload"], identity)
            stage = "upload"
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(length),
            }
            with closing(_connection(_IO_TIMEOUT)) as conn:
                conn.request("POST", "/open-apis/im/v1/files", body, headers)
                result = _response(conn, stage)
    except LarkError as exc:
        detail = exc.details or {}
        if stage == "upload" and (detail.get("http_status") == 401 or detail.get("platform_code") == 99991663):
            with _token_lock:
                _tokens.pop(identity, None)
        raise
    except (OSError, http.client.HTTPException) as exc:
        error = failure(stage, "timeout" if isinstance(exc, TimeoutError) else "transport_error")
        error.details["retryable"] = True
        raise error from None
    data = result.get("data")
    try:
        key = resource_key(data.get("file_key") if isinstance(data, dict) else None, "file_key")
    except LarkError:
        raise failure(stage, "invalid_response") from None
    return dict(file_key=key, size_bytes=size, sha256=digest.hexdigest())
