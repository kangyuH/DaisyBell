"""Exercise role-scoped skill discovery and developer authorization over HTTP."""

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
from daisy_v2.developer import reply_target
from daisy_v2.server import server


class DeveloperProtocolTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.http = server({
            "db": str(Path(temp.name) / "service.db"), "port": 0,
            "projects": {proj: {"identity": "bot", "chat_id": proj, "mentions": ["bot"],
                                "seed_tasks": [{"id": "T-42", "title": "Example task"}]}
                         for proj in ["permitted", "other"]},
            "tokens": {"developer": {"role": "developer", "projects": ["permitted"], "actor": "engineer"},
                       "daemon": {"role": "daemon", "projects": ["permitted"]},
                       "ingress": {"role": "ingress", "projects": ["permitted"]},
                       "sender": {"role": "sender", "projects": ["permitted"]},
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
        self.assertEqual(raw, (protocol.SKILL_ROOT / "daisy-developer" / "SKILL.md").read_bytes())
        self.assertEqual(file["digest"], "sha256:" + hashlib.sha256(raw).hexdigest())
        self.assertEqual(file["size"], len(raw))
        release = skill["frontmatter"]["metadata"]["version"]
        self.assertRegex(release, r"^\d+\.\d+\.\d+")
        self.assertIn(f'  version: "{release}"', content["text"])
        self.assertIn("description: " + skill["frontmatter"]["description"], content["text"])
        self.assertEqual(content["mimeType"], "text/markdown")
        legacy, = self.result("resources/read", {"uri": file["uri"]}, version="2025-03-26")["contents"]
        self.assertEqual(legacy, content)
        for term in ("prepare_delivery", "retry_slots", "commit_delivery", "task_detail.deliveries",
                     "--upload-file", "--header @-", "/delivery/upload", "size_bytes", "sha256"):
            self.assertIn(term, content["text"])
        self.assertEqual(self.rpc("skills/get", {"uri": "skill://other/SKILL.md"})[1]["error"]["code"], -32602)

    def test_skill_discovery_uses_the_request_identity_and_live_lease(self):
        store = self.http.app.store
        trigger = store.ingest(dict(identity="bot", chat_id="permitted", topic_id="review", message_id="new",
                                    sender="member", text="Review the draft", mentions=["bot"]), ["permitted"])
        claim = store.queue("queue_claim", dict(project="permitted", run_id=trigger["run_id"], owner="fixture"),
                            "daemon")
        session = claim["session_token"]
        for token, name, hidden in [(session, "dispatcher", "daisy-developer"),
                                    ("developer", "daisy-developer", "dispatcher")]:
            uri = f"skill://{name}/SKILL.md"
            other = f"skill://{hidden}/SKILL.md"
            data = (protocol.SKILL_ROOT / name / "SKILL.md").read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            entry, = self.result("skills/list", token=token)["skills"]
            self.assertEqual(entry["uri"], uri)
            self.assertEqual(entry["frontmatter"]["name"], name)
            self.assertRegex(entry["frontmatter"]["metadata"]["version"], r"^\d+\.\d+\.\d+")
            self.assertEqual(entry["resources"], [{"uri": uri, "digest": "sha256:" + digest, "size": len(data)}])
            self.assertEqual(self.result("skills/get", {"uri": uri}, token=token)["skill"], entry)
            self.assertEqual(self.rpc("skills/get", {"uri": other}, token=token)[1]["error"]["code"], -32602)
            for version in protocol.VERSIONS:
                with self.subTest(name=name, version=version):
                    kwargs = dict(token=token, version=version)
                    if version == protocol.MODERN:
                        handshake = self.result("server/discover", **kwargs)
                        self.assertIn(protocol.SKILLS, handshake["capabilities"]["extensions"])
                    else:
                        handshake = self.result("initialize", {"protocolVersion": version}, **kwargs)
                        self.assertEqual(handshake["protocolVersion"], version)
                        self.assertNotIn("extensions", handshake["capabilities"])
                    self.assertIn("resources", handshake["capabilities"])
                    self.assertIn(uri, handshake["instructions"])
                    self.assertNotIn(other, handshake["instructions"])
                    listed, = self.result("resources/list", **kwargs)["resources"]
                    self.assertEqual(listed["uri"], uri)
                    self.assertEqual(listed["_meta"], {"daisy_sha256": digest, "daisy_size": len(data)})
                    item, = self.result("resources/read", {"uri": uri}, **kwargs)["contents"]
                    self.assertEqual(item["text"].encode("utf-8"), data)
                    self.assertEqual(self.rpc("resources/read", {"uri": other}, **kwargs)[1]["error"]["code"], -32602)
                    if name == "dispatcher":
                        self.assertFalse(self.result("resources/templates/list", **kwargs)["resourceTemplates"])
                        task = {"uri": "daisy://projects/permitted/tasks/T-42"}
                        self.assertEqual(self.rpc("resources/read", task, **kwargs)[1]["error"]["code"], -32602)

        store.clock = lambda: claim["expires_at"] + 1
        self.assertEqual(self.rpc("resources/list", token=session)[0], 401)
        self.assertEqual(self.rpc("resources/read", {"uri": "skill://dispatcher/SKILL.md"}, token=session)[0], 401)

    def test_non_agent_roles_have_no_skill_access(self):
        for token in ("daemon", "sender", "ingress", "human"):
            for version in (protocol.MODERN, "2025-03-26"):
                with self.subTest(role=token, version=version):
                    kwargs = dict(token=token, version=version)
                    method = "server/discover" if version == protocol.MODERN else "initialize"
                    handshake = self.result(method, **kwargs)
                    self.assertNotIn("instructions", handshake)
                    self.assertNotIn("resources", handshake["capabilities"])
                    self.assertNotIn("extensions", handshake["capabilities"])
                    methods = ["resources/list", "resources/templates/list", "resources/read"]
                    if version == protocol.MODERN:
                        methods.extend(["skills/list", "skills/get"])
                    for method in methods:
                        args = {} if method.endswith("/list") else {"uri": "skill://dispatcher/SKILL.md"}
                        self.assertEqual(self.rpc(method, args, **kwargs)[1]["error"]["code"], -32601)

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

    def human(self, resource):
        req = Request(f"http://127.0.0.1:{self.http.server_port}/api/projects/permitted/{resource}",
                      headers={"Authorization": "Bearer human"})
        with urlopen(req, timeout=5) as response:
            return json.load(response)

    def test_grouped_dispatch_event_private_and_public_projections(self):
        project, tid = "permitted", "T-42"
        target = dict(project=project, task_id=tid)
        store = self.http.app.store
        mids = ["first", "second"]
        texts = ["Count the blue trays.", "Two trays are missing."]
        for i, (mid, text) in enumerate(zip(mids, texts)):
            trigger = store.ingest(dict(identity="bot", chat_id=project, topic_id="trays", message_id=mid,
                                        sender=f"member-{i}", platform_ts=str(100 + i), text=text,
                                        mentions=["bot"] if i == 1 else []), [project])
        rid = trigger["run_id"]
        claim = store.queue("queue_claim", dict(project=project, run_id=rid, owner="fixture"), "daemon")
        def dispatch(name, **arguments):
            result = self.result("tools/call", {"name": name, "arguments": dict(project=project, **arguments)},
                                 token=claim["session_token"], version="2025-03-26")
            self.assertFalse(result.get("isError"), result)
            return json.loads(result["content"][0]["text"])

        dispatch("batch_context", batch_id=trigger["batch_id"])
        marker = "fixture-private-dispatch-rationale"
        decision = dict(run_id=rid, key="assign", actions=[dict(
            ref="trays", kind="follow", task_id=tid, version=1, sources=mids, body=marker)],
            dispositions=[dict(message_id=mid, actions=["trays"]) for mid in mids])
        committed = dispatch("apply_decision", **decision)["receipt"]
        self.assertEqual(dispatch("apply_decision", **decision)["receipt"], committed)
        saved, = committed["actions"]
        eid = saved["event_id"]
        self.assertEqual(saved, dict(event_id=eid, ref="trays", kind="follow", task_id=tid))
        self.assertEqual(committed["dispositions"], decision["dispositions"])
        private, = dispatch("task_detail", task_id=tid)["events"]
        self.assertEqual((private["id"], private["kind"], private["body"], private["run_id"]),
                         (eid, "follow", marker, rid))
        self.assertCountEqual(private["sources"], mids)

        snapshot = self.human("snapshot")
        public, = snapshot["events"]
        self.assertEqual((public["id"], public["task_id"], public["origin"], public["kind"]),
                         (eid, tid, "dispatch", "follow"))
        self.assertIsInstance(public["seq"], int)
        self.assertNotIn("dispatch_actions", snapshot)
        self.assertCountEqual([s["message_id"] for s in snapshot["sources"] if s["event_id"] == eid], mids)
        self.assertEqual(snapshot["receipts"], [committed])
        human_task = self.human(f"tasks/{tid}")
        human_event = self.human(f"events/{eid}")
        for event in (human_event, human_task["events"][0]):
            self.assertEqual(event["sources"], mids)
            self.assertEqual([m["text"] for m in event["messages"]], texts)
        for index in (public, human_event, human_task["events"][0]):
            self.assertNotIn("body", index)
            self.assertNotIn("run_id", index)
        detail_reply = self.result("tools/call", {"name": "task_detail", "arguments": target})
        detail = detail_reply["structuredContent"]
        grouped, = detail["events"]
        self.assertEqual(grouped["id"], eid)
        self.assertEqual(grouped["body"].splitlines(), texts)
        self.assertEqual(grouped["sources"], mids)
        self.assertEqual([(m["id"], m["sender"], m["text"]) for m in grouped["messages"]],
                         [(mid, f"member-{i}", texts[i]) for i, mid in enumerate(mids)])
        for m in grouped["messages"]:
            self.assertTrue({"seq", "received", "platform_ts"} <= m.keys())
            self.assertEqual(m["source_type"], "original")
        resource = self.result("resources/read", {"uri": detail["uri"]})
        self.assertEqual(json.loads(resource["contents"][0]["text"]), detail)
        for response in (snapshot, self.human("tasks"), human_task, self.human("events"),
                         human_event, detail_reply, resource):
            self.assertNotIn(marker, json.dumps(response))

    def split(self, text, left, right):
        store = self.http.app.store
        batch = store.ingest(dict(identity="bot", chat_id="permitted", message_id="shared",
                                  mentions=["bot"], text=text), ["permitted"])
        rid = batch["run_id"]
        claim = store.queue("queue_claim", dict(project="permitted", run_id=rid, owner="test"), "daemon")
        token = claim["session_token"]

        def dispatch(name, **kwargs):
            result = self.result("tools/call", {"name": name, "arguments": dict(project="permitted", **kwargs)},
                                 token=token)
            self.assertFalse(result["isError"], result)
            return result["structuredContent"]

        dispatch("batch_context", batch_id=batch["batch_id"])
        actions = [dict(kind="create", title=ref, ref=ref, body="private decision",
                        sources=[dict(message_id="shared", **part) for part in parts])
                   for ref, parts in [("A", left), ("B", right)]]
        receipt = dispatch("apply_decision", run_id=rid, key="assign", actions=actions,
                           dispositions=[dict(message_id="shared", actions=["A", "B"])])["receipt"]
        return receipt["actions"]

    def detail(self, tid, **options):
        args = dict(project="permitted", task_id=tid, **options)
        result = self.result("tools/call", {"name": "task_detail", "arguments": args})
        self.assertFalse(result["isError"], result)
        return result["structuredContent"]

    def test_rerun_moves_the_whole_request_to_one_new_child(self):
        project, parent = "permitted", "T-42"

        def post(token, resource, **data):
            req = Request(f"http://127.0.0.1:{self.http.server_port}/api/{resource}",
                          data=json.dumps(data).encode(),
                          headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            with urlopen(req, timeout=5) as response:
                return json.load(response)

        def call(token, name, **args):
            result = self.result("tools/call", dict(name=name, arguments=dict(project=project, **args)), token=token)
            self.assertFalse(result["isError"], result)
            return result["structuredContent"]

        def dispatch(batch, sources, **action):
            rid = batch["run_id"]
            claim = call("daemon", "queue_claim", run_id=rid, owner="test")
            token = claim["session_token"]
            if "supersedes" in action:
                tools = self.result("tools/list", token=token)["tools"]
                apply = next(t for t in tools if t["name"] == "apply_decision")
                item = apply["inputSchema"]["properties"]["actions"]["items"]
                self.assertEqual(item["properties"]["supersedes"]["type"], "string")
            call(token, "batch_context", batch_id=batch["batch_id"])
            decision = dict(run_id=rid, key="submit", actions=[dict(ref="a", sources=sources, **action)],
                            dispositions=[dict(message_id=mid, actions=["a"]) for mid in sources])
            receipt = call(token, "apply_decision", **decision)["receipt"]
            self.assertEqual(call(token, "apply_decision", **decision)["receipt"], receipt)
            call("daemon", "queue_finish", run_id=rid, lease_token=claim["lease_token"])
            return receipt["actions"][0]

        topic = dict(identity="bot", chat_id=project, topic_id="links", sender="member")
        texts = ["https://example.org/broken-links", "请逐项核查清单里的失效链接，反馈核查结果。"]
        post("ingress", "events", **topic, message_id="m1", text=texts[0])
        batch = post("ingress", "events", **topic, message_id="m2", text=texts[1], mentions=["bot"])
        mids = ["m1", "m2"]
        old = dispatch(batch, mids, kind="follow", task_id=parent, version=1, body="Parent progress")
        rerun = post("human", f"projects/{project}/reruns", batch_id=batch["batch_id"], key="reassign",
                     instruction="新建子任务，转入清单和指令。")
        moved = dispatch(rerun, mids, kind="create", parent_id=parent, title="失效链接核查",
                         supersedes=old["event_id"], body="Separate review")
        child = moved["task_id"]
        snapshot = self.human("snapshot")
        self.assertEqual([t["id"] for t in snapshot["tasks"] if t["parent_id"] == parent], [child])
        links = [s["message_id"] for s in snapshot["sources"] if s["event_id"] == moved["event_id"]]
        self.assertEqual(links, mids)
        for view in (self.human(f"tasks/{child}"), self.detail(child)):
            self.assertEqual(view["parent_id"], parent)
            event, = view["events"]
            self.assertEqual((event["id"], event["supersedes"]), (moved["event_id"], old["event_id"]))
            self.assertEqual(event["sources"], mids)
            self.assertEqual([m["text"] for m in event["messages"]], texts)

        progress = post("ingress", "events", **topic, message_id="m3", text="已核查一半", mentions=["bot"])
        dispatch(progress, ["m3"], kind="follow", task_id=child, version=1, body="Review in progress")
        self.assertCountEqual([e["sources"] for e in self.detail(child)["events"]], [mids, ["m3"]])
        for view in (self.human(f"tasks/{parent}"), self.detail(parent)):
            self.assertEqual(view["events"], [])
        prior, = self.detail(parent, include_history=True)["events"]
        self.assertEqual(prior["sources"], mids)
        self.assertEqual(prior["superseded_by"], moved["event_id"])
        self.assertEqual(self.human("events/" + old["event_id"])["superseded_by"], moved["event_id"])

    def test_split_outputs_keep_one_reply_target_and_only_show_selected_text(self):
        raw = "A 今天提交，B 明天复核，A 交两份"
        a, b = self.split(raw, [dict(mode="extract", text="A 交两份"), dict(mode="extract", text="A 今天提交")],
                          [dict(mode="extract", text="B 明天复核")])
        for act, expected in [(a, "A 今天提交\nA 交两份"), (b, "B 明天复核")]:
            tid = act["task_id"]
            detail = self.detail(tid)
            event, = detail["events"]
            msg, = event["messages"]
            self.assertEqual((event["body"], msg["text"], msg["source_type"]), (expected, expected, "extract"))
            self.assertEqual(event["sources"], ["shared"])
            self.assertNotIn("original_text", msg)
            self.assertEqual(reply_target(self.http.app.store, "permitted", tid, msg["seq"])["reply_to"], "shared")
            content, = self.result("resources/read", {"uri": detail["uri"]})["contents"]
            self.assertEqual(json.loads(content["text"]), detail)
            for read in (self.human(f"tasks/{tid}")["events"][0], self.human("events/" + event["id"])):
                self.assertEqual(read["messages"][0]["text"], expected)
                self.assertNotIn("body", read)
                self.assertNotIn(raw, str(read))
            self.assertNotIn("private decision", str(detail))
            expanded, = self.detail(tid, include_original=True)["events"]
            self.assertEqual(expanded["body"], expected)
            self.assertEqual(expanded["messages"][0]["original_text"], raw)
        self.assertEqual(self.human("messages/shared")["text"], raw)

    def test_rewritten_message_is_labelled_and_corrections_keep_the_output(self):
        raw = "A 和 B 都延期到下周五"
        common = dict(mode="rewrite", original=raw, group="dates")
        a, b = self.split(raw, [dict(common, text="A延期到下周五")], [dict(common, text="B延期到下周五")])
        for act in (a, b):
            event, = self.detail(act["task_id"])["events"]
            self.assertEqual(event["body"], act["ref"] + "延期到下周五")
            self.assertEqual(event["messages"][0]["source_type"], "rewrite")
            self.assertNotIn(raw, str(event))
        # The correction belongs to another task. Even the old task's URI must hide the replaced source.
        changed = self.http.app.store.human_write("corrections", "permitted", dict(
            key="reassign", task_id="T-42", version=1, event_id=a["event_id"],
            sources=["shared"], body="Moved A"), "reviewer")
        old = self.detail(a["task_id"])
        self.assertEqual(old["events"], [])
        content, = self.result("resources/read", {"uri": old["uri"]})["contents"]
        self.assertEqual(json.loads(content["text"])["events"], [])
        self.assertEqual(self.human("tasks/" + a["task_id"])["events"], [])
        prior, = self.detail(a["task_id"], include_history=True)["events"]
        self.assertEqual(prior["superseded_by"], changed["event_id"])
        self.assertEqual(self.human("events/" + a["event_id"])["superseded_by"], changed["event_id"])
        for moved in (self.detail("T-42"), self.human("tasks/T-42")):
            msg, = moved["events"][0]["messages"]
            self.assertEqual((msg["text"], msg["source_type"]), ("A延期到下周五", "rewrite"))
            self.assertNotIn(raw, str(moved))

    def test_developer_catalog_isolated_and_legacy_works(self):
        expected = {
            "search_tasks", "task_detail", "attach_task_source", "append_task_event", "create_subtask", "send_message",
            "prepare_delivery", "commit_delivery",
        }
        for version in [protocol.MODERN, "2025-03-26"]:
            tools = self.result("tools/list", version=version)["tools"]
            self.assertEqual({tool["name"] for tool in tools}, expected)
            for tool in tools:
                hints = tool["annotations"]
                self.assertEqual(hints["readOnlyHint"], tool["name"] in {"search_tasks", "task_detail"})
                self.assertEqual(hints["idempotentHint"], tool["name"] != "prepare_delivery")
                self.assertEqual(hints["openWorldHint"],
                                 tool["name"] in {"send_message", "prepare_delivery", "commit_delivery"})
            detail = next(tool for tool in tools if tool["name"] == "task_detail")
            self.assertTrue({"include_original", "include_history"} <= detail["inputSchema"]["properties"].keys())
            send_tool = next(tool for tool in tools if tool["name"] == "send_message")
            schema = send_tool["inputSchema"]
            self.assertEqual(set(schema["required"]), {"project", "task_id"})
            self.assertIn("notify", schema["properties"])
            self.assertIn("integer", schema["properties"]["reply_to"]["type"])
            self.assertFalse({"anyOf", "oneOf"} & schema.keys())
            for field in ("media", "video_cover"):
                media = schema["properties"][field]
                self.assertFalse({"anyOf", "oneOf"} & media.keys())
                self.assertEqual(set(media["properties"]), {"key", "url", "filename", "data_base64"})
            self.assertIn("key", send_tool["description"])
            self.assertIn("dry_run", send_tool["description"])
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

    def test_delivery_contract_and_default_disabled_state(self):
        task = {"project": "permitted", "task_id": "T-42"}
        delivery = dict(task, delivery_id="delivery_example")
        requests = (
            ("prepare_delivery", dict(task, reply_to=42, text="See attached.", files=["draft.txt"])),
            ("prepare_delivery", dict(delivery, retry_slots=[1])),
            ("commit_delivery", dict(delivery, receipts=["sample-receipt"])),
        )
        for version in (protocol.MODERN, "2025-03-26"):
            schemas = {t["name"]: t["inputSchema"] for t in self.result("tools/list", version=version)["tools"]}
            prepare = schemas["prepare_delivery"]
            self.assertEqual(set(prepare["required"]), {"project", "task_id"})
            self.assertFalse({"anyOf", "oneOf"} & prepare.keys())
            self.assertEqual(set(prepare["properties"]), {
                "project", "task_id", "reply_to", "text", "files", "delivery_id",
                "retry_slots", "notify", "markdown", "dry_run",
            })
            self.assertEqual(prepare["properties"]["reply_to"]["type"], "integer")
            self.assertTrue(prepare["properties"]["retry_slots"]["uniqueItems"])
            commit = schemas["commit_delivery"]
            fields = {"project", "task_id", "delivery_id", "receipts"}
            self.assertEqual(set(commit["required"]), fields)
            self.assertEqual(set(commit["properties"]), fields)
            for schema, key in ((prepare, "files"), (prepare, "retry_slots"), (commit, "receipts")):
                self.assertFalse(schema["additionalProperties"])
                items = schema["properties"][key]
                self.assertEqual((items["minItems"], items["maxItems"]), (1, 10))

            hidden = self.result("tools/list", token="daemon", version=version)["tools"]
            self.assertFalse({"prepare_delivery", "commit_delivery"} & {t["name"] for t in hidden})
            for name, args in requests:
                for token, arguments, expected in (
                    ("daemon", args, "forbidden"),
                    ("developer", dict(args, project="other"), "forbidden"),
                    ("developer", dict(args, binding_chat_id="override"), "invalid_input"),
                    ("developer", args, "delivery_disabled"),
                ):
                    with self.subTest(version=version, name=name, expected=expected, token=token):
                        result = self.result("tools/call", {"name": name, "arguments": arguments},
                                             token=token, version=version)
                        self.assertTrue(result["isError"])
                        self.assertEqual(result["structuredContent"]["error"]["code"], expected)
                        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])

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
