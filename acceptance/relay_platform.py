"""Loopback IM fixture mounted as sitecustomize only in the disposable test container."""

import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import sys
from threading import Thread
import time


DATA = Path("/var/lib/daisy")


class Upload(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        assert self.path == "/open-apis/im/v1/files"
        assert self.headers["Authorization"] == "Bearer example-token"
        assert self.headers.get_content_type() == "multipart/form-data"
        suffix = b"\r\n--" + self.headers.get_boundary().encode() + b"--\r\n"
        # The binary part comes last. Verify its bytes independently without
        # staging a copy in the same process as the service under test.
        prefix = b""
        while b'name="file";' not in prefix or not prefix.endswith(b"\r\n\r\n"):
            line = self.rfile.readline(1024)
            assert line and len(prefix) < 4096
            prefix += line
        name = re.search(rb'filename="([^"]+)"', prefix)[1]
        assert b'name="file_name"\r\n\r\n' + name + b"\r\n" in prefix
        name = name.decode()
        size = int(self.headers["Content-Length"]) - len(prefix) - len(suffix)
        assert size > 0
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            chunk = self.rfile.read(min(remaining, 65536))
            assert chunk
            if remaining == size:
                if name == "probe.bin":
                    (DATA / "first-block").touch()
                if name in ("slow-a.zip", "slow-b.zip"):
                    (DATA / (name + ".started")).touch()
                    deadline = time.monotonic() + 15
                    while not (DATA / "release").exists():
                        assert time.monotonic() < deadline
                        time.sleep(0.02)
            digest.update(chunk)
            remaining -= len(chunk)
        assert self.rfile.read(len(suffix)) == suffix
        key = "file_" + secrets.token_hex(8)
        row = dict(name=name, size_bytes=size, sha256=digest.hexdigest(), key=key)
        with (DATA / "uploaded").open("a", encoding="utf-8") as records:
            records.write(json.dumps(row) + "\n")
        result = json.dumps({"code": 0, "data": {"file_key": key}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(result)))
        self.end_headers()
        self.wfile.write(result)


if __name__ == "sitecustomize" and sys.argv[0] == "-m":
    from daisy_lark import stream_upload

    server = ThreadingHTTPServer(("127.0.0.1", 0), Upload)
    Thread(target=server.serve_forever, daemon=True).start()
    stream_upload._connection = lambda timeout: http.client.HTTPConnection(
        "127.0.0.1", server.server_port, timeout=timeout,
    )
