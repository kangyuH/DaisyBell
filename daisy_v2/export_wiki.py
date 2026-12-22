"""Offline, read-only export of the explicitly selected published DaisyWiki release."""

import argparse
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .wiki import validate


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("unexpected redirect from Wiki")


def published_snapshot(call, library, version):
    if type(version) is not int or version < 1:
        raise ValueError("expected a numeric publication")
    overview = call("wiki_overview", library=library, version="published")

    # Standalone DaisyWiki scopes requests by library but does not echo it.
    # A server that echoes a different library must still fail closed.
    def listed(view):
        return (
            view.get("library", library) == library
            and type(view.get("published")) is int and view["published"] >= version
            and any(type(r.get("seq")) is int and r["seq"] == version for r in view.get("releases", []))
        )

    if (overview.get("library", library) != library or type(overview.get("version")) is not int
            or type(overview.get("published")) is not int or overview["version"] != overview["published"]):
        raise ValueError("inconsistent current publication")
    if overview["version"] != version:
        if not listed(overview):
            raise ValueError("requested release has no publication record")
        overview = call("wiki_overview", library=library, version=version)
        if not listed(overview) or type(overview.get("version")) is not int or overview["version"] != version:
            raise ValueError("requested historical release cannot be verified")
    pages = []
    # Nothing below follows 'head' or 'published'. Publication may advance during the export.
    for node in overview["pages"]:
        doc = call("wiki_read", library=library, version=version, page=node["id"])
        if doc.get("library", library) != library or doc["page"] != node:
            raise ValueError("Wiki page does not match the published directory")
        page = {
            k: node[k] for k in ("id", "title", "aliases", "refs", "parent", "revision")
        }
        pages.append({"page": page, "body": doc["body"], "version": doc["version"]})
    data = {
        "library": library,
        "version": version,
        "published": version,
        "pages": pages,
    }
    validate(data, library, version)
    return data


def client(endpoint, token):
    url = urlsplit(endpoint)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or not token
    ):
        raise ValueError("use a trusted HTTPS Wiki MCP endpoint and a token file")
    opener = build_opener(NoRedirect())

    def call(name, **arguments):
        rpc = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        req = Request(
            endpoint,
            data=json.dumps(rpc).encode(),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-11-25",
                "Authorization": "Bearer " + token,
            },
        )
        with opener.open(req, timeout=30) as stream:
            payload = json.load(stream)
        if (
            payload.get("id") != 1
            or payload.get("error")
            or payload["result"].get("isError")
        ):
            raise ValueError("Wiki read failed")
        return payload["result"]["structuredContent"]

    return call


def save(data, path):
    # Never replace a previous export or expose a partially written one.
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        tmp = Path(directory) / "release"
        with tmp.open("x", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, sort_keys=True, allow_nan=False)
        tmp.chmod(0o600)
        os.link(tmp, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--library", required=True)
    parser.add_argument("--version", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        call = client(
            args.endpoint, args.token_file.read_text(encoding="utf-8").strip()
        )
        save(published_snapshot(call, args.library, args.version), args.output)
    except (KeyError, TypeError, ValueError, OSError):
        parser.error(
            "Wiki export failed. Check the release, credentials and unused private destination."
        )


if __name__ == "__main__":
    main()
