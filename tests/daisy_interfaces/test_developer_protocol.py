"""Exercise developer discovery and authorization over the real HTTP transport."""

import base64
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from daisy_v2 import developer_protocol as protocol
from daisy_v2.server import server


class DeveloperProtocolTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.http = server({
            "db": str(Path(temp.name) / "service.db"), "port": 0,
            "projects": {proj: {"identity": "bot", "chat_id": proj,
                                "seed_tasks": [{"id": "T-42", "title": "Example task"}]}
                         for proj in ["permitted", "other"]},
            "tokens": {"developer": {"role": "developer", "projects": ["permitted"], "actor": "engineer"},
                       "daemon": {"role": "daemon", "projects": ["permitted"]},
                       "human": {"role": "human", "projects": ["permitted"]}},
        })
        thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.http.shutdown)

    def rpc(self, method, params=None, *, token="developer", version=protocol.MODERN, headers=None):
        params = dict(params or {})
        fields = {"Content-Type": "application/json", "Authorization": "Bearer " + token,
                  "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": version}
        if version not in protocol.LEGACY:
            fields["Mcp-Method"] = method
            mirrored = {"tools/call": "name", "resources/read": "uri"}.get(method)
            if mirrored:
                fields["Mcp-Name"] = params[mirrored]
            params["_meta"] = {protocol.NS + "protocolVersion": version,
                               protocol.NS + "clientInfo": {"name": "test", "version": "1"},
                               protocol.NS + "clientCapabilities": {"extensions": {protocol.SKILLS: {}}}}
        fields.update(headers or {})
        req = Request(f"http://127.0.0.1:{self.http.server_port}/mcp", headers=fields,
                      data=json.dumps({"id": 1, "jsonrpc": "2.0", "method": method, "params": params}).encode())
        try:
            response = urlopen(req, timeout=5)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def result(self, method, params=None, **kwargs):
        status, msg = self.rpc(method, params, **kwargs)
        self.assertEqual(status, 200, msg)
        self.assertIn("result", msg)
        return msg["result"]

    def test_versioned_skill_manifest_and_contents(self):
        discovery = self.result("server/discover")
        self.assertIn(protocol.MODERN, discovery["supportedVersions"])
        self.assertEqual(discovery["capabilities"]["extensions"], {protocol.SKILLS: {}})
        self.assertEqual(discovery["cacheScope"], "private")
        self.assertIn("resources", discovery["capabilities"])
        skill, = self.result("skills/list")["skills"]
        self.assertEqual(self.result("skills/get", {"uri": skill["uri"]})["skill"], skill)
        file, = skill["resources"]
        content, = self.result("resources/read", {"uri": file["uri"]})["contents"]
        raw = content["text"].encode("utf-8")
        self.assertEqual(raw, protocol.SKILL_PATH.read_bytes())
        self.assertEqual(file["digest"], "sha256:" + hashlib.sha256(raw).hexdigest())
        self.assertEqual(file["size"], len(raw))
        release = skill["frontmatter"]["metadata"]["version"]
        self.assertRegex(release, r"^\d+\.\d+\.\d+")
        self.assertIn(f'  version: "{release}"', content["text"])
        self.assertIn("description: " + skill["frontmatter"]["description"], content["text"])
        self.assertEqual(content["mimeType"], "text/markdown")
        self.assertEqual(self.rpc("skills/get", {"uri": "skill://other/SKILL.md"})[1]["error"]["code"], -32602)

    def test_same_authorized_task_through_resource_and_tool(self):
        task = {"project": "permitted", "task_id": "T-42"}
        args = {"name": "task_detail", "arguments": task}
        detail = self.result("tools/call", args)["structuredContent"]
        self.assertEqual(detail["id"], "T-42")
        tmpl, = self.result("resources/templates/list")["resourceTemplates"]
        self.assertEqual(tmpl["uriTemplate"].format(**task), detail["uri"])
        content, = self.result("resources/read", {"uri": detail["uri"]})["contents"]
        self.assertEqual(json.loads(content["text"]), detail)
        for uri in ["daisy://projects/other/tasks/T-42", "daisy://projects/permitted/sessions/unknown",
                    "file:///etc/passwd", "skill://daisy-developer/another.md"]:
            with self.subTest(uri=uri):
                self.assertIn("error", self.rpc("resources/read", {"uri": uri})[1])
        forbidden = self.result("tools/call", dict(args, arguments=dict(task, project="other")))
        self.assertTrue(forbidden["isError"])
        self.assertEqual(forbidden["structuredContent"]["error"]["code"], "forbidden")

    def test_developer_catalog_isolated_and_legacy_works(self):
        expected = {
            "search_tasks", "task_detail", "attach_task_source", "append_task_event", "create_subtask", "send_message",
        }
        for version in [protocol.MODERN, "2025-03-26"]:
            tools = self.result("tools/list", version=version)["tools"]
            self.assertEqual({tool["name"] for tool in tools}, expected)
            for tool in tools:
                hints = tool["annotations"]
                self.assertEqual(hints["readOnlyHint"], tool["name"] in {"search_tasks", "task_detail"})
                self.assertTrue(hints["idempotentHint"])
                self.assertEqual(hints["openWorldHint"], tool["name"] == "send_message")
            send_tool = next(tool for tool in tools if tool["name"] == "send_message")
            schema = send_tool["inputSchema"]
            self.assertEqual(set(schema["required"]), {"project", "task_id", "key"})
            self.assertEqual(schema["oneOf"], [
                {"required": ["text"]},
                {"required": ["msg_type", "content"]},
                {"required": ["msg_type", "media"]},
            ])
            self.assertTrue({
                "markdown", "mention_open_ids", "msg_type", "content", "media", "video_cover",
                "attachment_keys", "reply_in_thread", "dry_run",
            } <= schema["properties"].keys())
        self.assertTrue(self.result("tools/call", {"name": "queue_claim", "arguments": {}})["isError"])
        old = self.result("initialize", {"protocolVersion": "2025-03-26"}, token="daemon", version="2025-03-26")
        self.assertEqual(old["protocolVersion"], "2025-03-26")
        self.assertNotIn("resources", old["capabilities"])
        self.assertNotIn("extensions", self.result("server/discover", token="daemon")["capabilities"])
        self.assertEqual(self.rpc("skills/list", token="daemon")[0], 404)
        old_task_uri = "daisy://projects/permitted/tasks/T-42"
        result = self.result("resources/read", {"uri": old_task_uri}, version="2025-03-26")
        self.assertNotIn("resultType", result)
        self.assertEqual(json.loads(result["contents"][0]["text"])["id"], "T-42")

    def test_developer_writes_use_the_authenticated_actor(self):
        source = {"source_agent": "codex", "session_id": "native-abc"}
        target = {"project": "permitted", "task_id": "T-42"}
        def call(name, **args):
            return self.result("tools/call", {"name": name, "arguments": args})

        attached = call("attach_task_source", **target, **source, request_key="attach")
        self.assertEqual(attached["structuredContent"]["session_id"], "native-abc")
        body = dict(**target, **source, kind="progress", body="Verified result",
                    request_key="progress", evidence=[{"kind": "artifact", "ref": "test/result"}])
        first = call("append_task_event", **body)["structuredContent"]
        self.assertEqual(first, call("append_task_event", **body)["structuredContent"])
        self.assertTrue(call("append_task_event", actor="pretender", **body)["isError"])
        child = call("create_subtask", project="permitted", parent_id="T-42", **source,
                     title="Cover an edge case", goal="Reproduce", acceptance="Test passes", request_key="child")
        self.assertEqual(child["structuredContent"]["parent_id"], target["task_id"])
        detail = call("task_detail", **target)["structuredContent"]
        event = next(e for e in detail["events"] if e["id"] == first["event_id"])
        self.assertEqual(event["actor"], "engineer")

    def test_human_detail_preserves_full_timeline_with_developer_metadata(self):
        app = self.http.app
        auth = app.auth("developer")
        def call(name, **args):
            return app.call(auth, "developer", name, dict(project="permitted", **args))
        source = dict(source_agent="cursor", session_id="native-abc")
        attached = call("attach_task_source", task_id="T-42", request_key="source", **source)
        ref = dict(daisy_session_id=attached["daisy_session_id"])
        child = call("create_subtask", parent_id="T-42", title="Child", goal="Verify evidence",
                     acceptance="Checks pass", request_key="child", **ref)
        tid = child["task_id"]
        call("attach_task_source", task_id=tid, request_key="reattach", **ref)
        expected = [child["event_id"]]
        evidence = [{"kind": "artifact", "ref": "test/report"}]
        for i in range(26):
            outcome = call("append_task_event", task_id=tid, request_key=f"event-{i}", kind="progress",
                           body=f"Check {i}", evidence=evidence, **ref)
            expected.append(outcome["event_id"])

        req = Request(f"http://127.0.0.1:{self.http.server_port}/api/projects/permitted/tasks/{tid}",
                      headers={"Authorization": "Bearer human"})
        with urlopen(req, timeout=5) as response:
            view = json.load(response)
        self.assertEqual((view["goal"], view["acceptance"]), ("Verify evidence", "Checks pass"))
        self.assertEqual([s["session_id"] for s in view["agent_sources"]], ["native-abc"])
        self.assertEqual([e["id"] for e in view["events"]], expected)
        self.assertEqual(view["events"][-1]["evidence"], evidence)
        self.assertEqual(view["events"][-1]["sources"], [])
        self.assertEqual(view["events"][-1]["daisy_session_id"], ref["daisy_session_id"])
        with app.store.connection() as db:
            batch_view = app.store.task_detail(db, "permitted", tid)
        self.assertNotIn("agent_sources", batch_view)

    def test_modern_headers_and_version_errors(self):
        method = "tools/call"
        params = {"name": "search_tasks", "arguments": {"project": "permitted", "query": "Example"}}
        for headers in [{"Mcp-Method": "tools/list"}, {"Mcp-Name": "task_detail"},
                        {"MCP-Protocol-Version": "2025-11-25"}, {"Mcp-Name": "=?base64?!!!?="}]:
            with self.subTest(headers=headers):
                status, msg = self.rpc(method, params, headers=headers)
                self.assertEqual((status, msg["error"]["code"]), (400, -32020))
        encoded = "=?base64?" + base64.b64encode(b"search_tasks").decode() + "?="
        self.assertFalse(self.result(method, params, headers={"Mcp-Name": encoded})["isError"])
        status, msg = self.rpc("server/discover", version="2999-01-01")
        self.assertEqual((status, msg["error"]["code"]), (400, -32022))
        self.assertIn(protocol.MODERN, msg["error"]["data"]["supported"])
        self.assertEqual(self.rpc("unknown/method")[0], 404)
