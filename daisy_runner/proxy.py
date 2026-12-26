"""Single-turn model egress. The sandbox never sees the upstream credential."""

import http.client
import json
import logging
import os
import socketserver
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit


class Responses(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        gateway = self.server
        if not gateway.slot.acquire(blocking=False):
            return self.send_error(429)
        try:
            self.forward(gateway)
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as exc:
            logging.warning("Model connection ended (%s)", type(exc).__name__)
        finally:
            gateway.slot.release()

    def forward(self, gateway):
        self.connection.settimeout(60)
        if (
            self.path != "/v1/responses"
            or "Transfer-Encoding" in self.headers
            or "Content-Encoding" in self.headers
        ):
            logging.warning("Unsupported model route or encoding")
            return self.send_error(403)
        size = int(self.headers["Content-Length"])
        if not 0 < size <= 24 * 1024 * 1024:
            return self.send_error(413)
        body = self.rfile.read(size)
        request = json.loads(body)
        if (
            not isinstance(request, dict)
            or request.get("model") != gateway.model
            or len(body) != size
            or any(
                not isinstance(t, dict)
                or t.get("type") not in ("function", "custom", "namespace", "tool_search")
                for t in request.get("tools", [])
            )
        ):
            logging.warning("Model or tool outside approved policy")
            return self.send_error(403)
        target = gateway.target
        cls = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        conn = cls(target.hostname, target.port, timeout=240)
        try:
            headers = {
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "Authorization": "Bearer " + gateway.credential.read_text().strip(),
            }
            conn.request("POST", target.path.rstrip("/") + "/responses", body, headers)
            response = conn.getresponse()
            if response.status != 200:
                logging.warning("Provider returned status %s", response.status)
                return self.send_error(502)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while chunk := response.read1(65536):
                self.wfile.write(chunk)
        finally:
            conn.close()


class Gateway(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def handle_error(self, *args):
        logging.warning("Model request aborted")


@contextmanager
def proxy(path, url, credential, model):
    target = urlsplit(url)
    if (
        not target.hostname
        or target.scheme not in ("https", "http")
        or target.username
        or target.query
        or target.fragment
        or not target.path.rstrip("/").endswith("/v1")
    ):
        raise ValueError("invalid local provider")
    with Gateway(str(path), Responses) as gateway:
        os.chmod(path, 0o600)
        gateway.target = target
        gateway.credential = credential
        gateway.model = model
        gateway.slot = threading.BoundedSemaphore(2)
        thread = threading.Thread(target=gateway.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            gateway.shutdown()
            thread.join()
