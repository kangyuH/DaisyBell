"""Small stateless Streamable HTTP MCP client for the scheduling process."""
import itertools
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener


class MCPError(Exception):
    def __init__(self, code, message="", details=None):
        super().__init__(message or str(code))
        self.code = str(code)
        self.details = details


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, url, token, timeout=10):
        parts = urlsplit(url)
        local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
        if parts.scheme != "https" and not (parts.scheme == "http" and local):
            raise ValueError("MCP requires HTTPS or a loopback address")
        if not token or parts.username or parts.password or parts.fragment:
            raise ValueError("invalid MCP connection configuration")
        self.url, self.token, self.timeout = url, token, timeout
        self.ids = itertools.count(1)
        self.opener = build_opener(NoRedirect())
        self.session = None
        self.version = "2025-03-26"

    def rpc(self, method, params=None, notify=False):
        rpc = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            rpc["params"] = params
        if not notify:
            rpc["id"] = next(self.ids)
        headers = {"Authorization": "Bearer " + self.token,
                   "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": self.version}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        req = Request(self.url, data=json.dumps(rpc).encode(), headers=headers, method="POST")
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                if method == "initialize":
                    self.session = response.headers.get("Mcp-Session-Id")
                if notify:
                    return None
                body = response.read(4 * 1024 * 1024 + 1)
                if len(body) > 4 * 1024 * 1024:
                    raise MCPError("response_too_large")
                msg = json.loads(body)
        except HTTPError as exc:
            raise MCPError("http_" + str(exc.code)) from exc
        except (URLError, OSError, ValueError) as exc:
            raise MCPError("transport") from exc
        if msg.get("id") != rpc.get("id") or "result" not in msg:
            raise MCPError("protocol", str((msg.get("error") or {}).get("code", "bad reply")))
        return msg["result"]

    def connect(self):
        result = self.rpc("initialize", {"protocolVersion": self.version, "capabilities": {},
                          "clientInfo": {"name": "daisy-daemon", "version": "1.0"}})
        self.version = result["protocolVersion"]
        self.rpc("notifications/initialized", notify=True)

    def call(self, name, **args):
        result = self.rpc("tools/call", {"name": name, "arguments": args})
        payload = result.get("structuredContent")
        if payload is None:
            try:
                payload = json.loads(result["content"][0]["text"])
            except (IndexError, KeyError, TypeError, ValueError) as exc:
                raise MCPError("protocol") from exc
        if result.get("isError"):
            error = payload.get("error", {})
            raise MCPError(error.get("code", "domain"), error.get("message", ""), error.get("details"))
        return payload
