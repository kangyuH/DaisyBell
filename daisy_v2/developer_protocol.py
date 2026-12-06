"""Stateless MCP request metadata, scoped task resources and the shipped developer skill."""

import base64
import binascii
import hashlib
import re
from pathlib import Path
from urllib.parse import unquote

from .store import Problem, packed

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
VERSIONS = [MODERN, *LEGACY]
NS = "io.modelcontextprotocol/"
SKILLS = NS + "skills"
SERVER_INFO = {"name": "Daisy", "version": "2"}
TASK_TEMPLATE = "daisy://projects/{project}/tasks/{task_id}"
SKILL_NAME = "daisy-developer"
SKILL_URI = f"skill://{SKILL_NAME}/SKILL.md"
SKILL_PATH = Path(__file__).resolve().parents[1] / "daisy_agent" / "skills" / SKILL_NAME / "SKILL.md"
CACHEABLE = {
    "server/discover", "tools/list", "resources/list", "resources/templates/list",
    "resources/read", "skills/get", "skills/list",
}


class RPCError(Exception):
    def __init__(self, code, message, status=200, data=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.data = data


def checked_modern_request(headers, method, params):
    """Validate mirrored values before dispatch; keep older clients' handshake intact."""
    version = headers.get("MCP-Protocol-Version")
    meta = params.get("_meta", {})
    if not isinstance(meta, dict):
        raise RPCError(-32602, "Expected metadata object", 400)
    declared = meta.get(NS + "protocolVersion")
    if version in (None, *LEGACY) and declared is None and method not in {"server/discover", "skills/get", "skills/list"}:
        return False
    if not version or version != declared:
        raise RPCError(-32020, "Protocol version header does not match request metadata", 400)
    if version != MODERN:
        raise RPCError(-32022, "Unsupported protocol version", 400, {"requested": version, "supported": VERSIONS})
    if headers.get("Mcp-Method") != method:
        raise RPCError(-32020, "Method header does not match request", 400)
    name_field = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}.get(method)
    if name_field:
        name = headers.get("Mcp-Name")
        if name and name.startswith("=?base64?") and name.endswith("?="):
            try:
                name = base64.b64decode(name[9:-2], validate=True).decode("utf-8")
            except (binascii.Error, UnicodeError, ValueError):
                raise RPCError(-32020, "Invalid encoded name header", 400) from None
        if not isinstance(name, str) or name != params.get(name_field):
            raise RPCError(-32020, "Name header does not match request", 400)
    if not isinstance(meta.get(NS + "clientCapabilities"), dict):
        raise RPCError(-32602, "Client capabilities are required", 400)
    return True


def capabilities(role, modern):
    result = {"tools": {} if modern else {"listChanged": False}}
    if role == "developer":
        result["resources"] = {}
        if modern:
            result["extensions"] = {SKILLS: {}}
    return result


def modern_result(method, result):
    result = dict(result, resultType="complete", _meta={NS + "serverInfo": SERVER_INFO})
    if method in CACHEABLE:
        result.update(ttlMs=0, cacheScope="private")
    return result


def skill_bytes():
    try:
        return SKILL_PATH.read_bytes()
    except OSError:
        raise RPCError(-32603, "Packaged developer skill is unavailable", 500) from None


def skill_entry():
    data = skill_bytes()
    # Parse the fixed frontmatter format of the bundled skill without requiring
    # a YAML runtime in the standard-library service. Other layouts fail closed.
    match = re.match(
        rb'---\r?\nname: ([^\r\n]+)\r?\ndescription: ([^\r\n]+)\r?\n'
        rb'metadata:\r?\n  version: "([0-9A-Za-z.+-]+)"\r?\n---(?:\r?\n|$)',
        data,
    )
    if not match or match[1].decode() != SKILL_NAME:
        raise RPCError(-32603, "Invalid packaged developer skill frontmatter", 500)
    return {
        "uri": SKILL_URI,
        "frontmatter": {
            "name": SKILL_NAME,
            "description": match[2].decode(),
            "metadata": {"version": match[3].decode()},
        },
        "resources": [{"uri": SKILL_URI, "digest": "sha256:" + hashlib.sha256(data).hexdigest(), "size": len(data)}],
    }


def resource_request(app, auth, token, method, params, modern):
    if auth["role"] != "developer" or (method.startswith("skills/") and not modern):
        raise RPCError(-32601, "Method unavailable", 404 if modern else 200)
    if method.endswith("/list") and "cursor" in params:
        raise RPCError(-32602, "Unknown cursor")
    if method == "resources/templates/list":
        return {"resourceTemplates": [{"uriTemplate": TASK_TEMPLATE, "name": "task", "mimeType": "application/json"}]}
    if method == "skills/list":
        return {"skills": [skill_entry()]}
    if method == "resources/list":
        info = skill_entry()["frontmatter"]
        return {"resources": [{"uri": SKILL_URI, **info, "mimeType": "text/markdown"}]}
    uri = params.get("uri")
    if not isinstance(uri, str):
        raise RPCError(-32602, "Expected a resource URI")
    if method == "skills/get":
        if uri != SKILL_URI:
            raise RPCError(-32602, "Unknown skill URI")
        return {"skill": skill_entry()}
    if uri == SKILL_URI:
        item = {"uri": uri, "mimeType": "text/markdown", "text": skill_bytes().decode()}
    else:
        match = re.fullmatch(r"daisy://projects/([^/?#]+)/tasks/([^/?#]+)", uri)
        if not match:
            raise RPCError(-32602, "Unknown resource URI")
        project, task = (unquote(segment) for segment in match.groups())
        try:
            detail = app.call(auth, token, "task_detail", {"project": project, "task_id": task})
        except Problem as exc:
            # Do not disclose whether a resource exists outside the caller's project.
            if exc.status in (403, 404):
                raise RPCError(-32002, "Task resource unavailable") from None
            raise RPCError(-32602, str(exc)) from None
        item = {"uri": uri, "mimeType": "application/json", "text": packed(detail)}
    return {"contents": [item]}
