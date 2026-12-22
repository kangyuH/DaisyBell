"""End-to-end task delivery protocol with an isolated bot and synthetic byte streams."""

import hashlib
import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from unittest.mock import patch

from daisy_agent.mcp import Client, MCPError
from daisy_lark import gateway, stream_upload
from daisy_lark.diagnostics import failure
from daisy_v2.deliveries import DRAFT_TTL, TICKET_TTL, UPLOAD_LEASE
from . import test_feishu_send as send_tests


class DeliveryTests(unittest.TestCase):
    source = send_tests.FeishuSendTests.source
    set_binding = send_tests.FeishuSendTests.set_binding
    records = send_tests.FeishuSendTests.records
    outbox_count = send_tests.FeishuSendTests.outbox_count

    def setUp(self):
        send_tests.FeishuSendTests.setUp(self)
        self.app = self.http.app
        self.app.config["delivery"] = {"enabled": True}
        self.binding = dict(app_id="example", tenant_id="tenant", token_file="/test/token")
        self.set_binding(upload=self.binding, members_executable=str(self.platform))
        self.task = {"project": "sample", "task_id": "T-1"}
        self.seq = self.source(topic_id="omt_thread", root_id="om_root")
        self.clock = self.store.clock()
        self.store.clock = lambda: self.clock
        self.calls_to_upload = []
        mock = patch.object(stream_upload, "upload", side_effect=self.receive)
        self.upload = mock.start()
        self.addCleanup(mock.stop)

    def receive(self, binding, name, stream, size):
        data = stream.read(size)
        self.assertEqual(len(data), size)
        self.calls_to_upload.append((name, data))
        return dict(size_bytes=size, sha256=hashlib.sha256(data).hexdigest(),
                    file_key=f"file_{len(self.calls_to_upload)}")

    def prepare(self, **kwargs):
        args = dict(self.task, reply_to=self.seq, text="Results", files=["test.bin"])
        args.update(kwargs)
        return self.developer.call("prepare_delivery", **args)

    def retry(self, did, slots, client=None, **kwargs):
        return (client or self.developer).call("prepare_delivery", **self.task, delivery_id=did,
                                               retry_slots=slots, **kwargs)

    def commit(self, did, *receipts, client=None):
        return (client or self.developer).call("commit_delivery", **self.task,
                                              delivery_id=did, receipts=list(receipts))

    def history(self, client=None):
        return (client or self.developer).call("task_detail", **self.task)["deliveries"]

    def put(self, ticket, body=b"abc", *, path="/delivery/upload", status=200, headers=None):
        fields = {"Authorization": f"Bearer {ticket}", "Content-Type": "application/octet-stream"}
        fields.update(headers or {})
        with closing(HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)) as conn:
            conn.request("PUT", path, body, fields)
            resp = conn.getresponse()
            value = json.load(resp)
            self.assertEqual(resp.status, status, value)
            return value

    def issued(self, **args):
        draft = self.prepare(**args)
        return draft["delivery_id"], draft["uploads"][0]["ticket"]

    def other(self, name, actor):
        self.app.tokens[name] = dict(role="developer", actor=actor, projects=["sample"])
        return Client(f"http://127.0.0.1:{self.http.server_port}/mcp", name)

    def test_branch_first_client_submits_complete_previews(self):
        # Simulate a client which renders branches before top-level properties.
        tools = self.developer.rpc("tools/list", {})["tools"]
        schemas = {tool["name"]: tool["inputSchema"] for tool in tools}
        for name, extra in (("send_message", {}), ("prepare_delivery", {"files": ["draft.txt"]})):
            with self.subTest(tool=name):
                schema = schemas[name]
                branches = schema.get("anyOf") or schema.get("oneOf") or [schema]
                visible = {k for part in branches for k in part.get("properties", {})}
                request = dict(self.task, reply_to=self.seq, text="Please check.", dry_run=True, **extra)
                args = {k: v for k, v in request.items() if k in visible}
                self.assertEqual(args, request)
                preview = self.developer.call(name, **args)
                self.assertEqual((preview["status"], preview["source_seq"]), ("preview", self.seq))
                if name == "send_message":
                    self.assertIn(request["text"], json.dumps(preview["content"]))
                else:
                    self.assertEqual(preview["text"], request["text"])
                    self.assertEqual(preview["files"], request["files"])
                self.assertNotIn("uploads", preview)
                self.assertNotIn("delivery_id", preview)
        self.assertEqual(self.history(), [])
        self.assertEqual(self.records(), [])
        self.assertEqual(self.outbox_count(), 0)
        self.upload.assert_not_called()

    def test_incomplete_arguments_do_not_leak_data_or_start_delivery(self):
        for name, args, missing in (
            ("send_message", {"reply_to": self.seq}, ["project", "task_id"]),
            ("prepare_delivery", {}, ["project", "task_id"]),
            ("prepare_delivery", dict(self.task, **{"private-field": "private-value"}), []),
            ("send_message", {"project": "private-input", "private-field": "private-value"}, ["task_id"]),
        ):
            with self.subTest(tool=name, fields=list(args)):
                response = self.developer.rpc("tools/call", {"name": name, "arguments": args})
                error = response["structuredContent"]["error"]
                self.assertEqual(error["code"], "invalid_input")
                for field in missing:
                    self.assertIn(field, error["message"])
                self.assertEqual(error["details"]["missing"], missing)
                self.assertFalse(error["details"]["retryable"])
                self.assertNotIn("private-", json.dumps(response))
        self.assertEqual(self.history(), [])
        self.assertEqual(self.outbox_count(), 0)
        self.assertEqual(self.records(), [])
        self.upload.assert_not_called()

    def test_flat_inputs_preserve_binding_and_payload_guards(self):
        raw = self.sender.rpc("tools/list", {})["tools"]
        sender = next(t["inputSchema"] for t in raw if t["name"] == "send_message")
        self.assertEqual(set(sender["required"]), {"project", "key"})
        self.assertEqual(sender["properties"]["reply_to"]["type"], "string")
        self.assertIn("oneOf", sender["properties"]["media"])
        self.assertNotIn("notify", sender["properties"])
        with self.assertRaises(MCPError) as denied:
            self.sender.call("prepare_delivery")
        self.assertEqual(denied.exception.code, "forbidden")
        for args in (dict(text="missing key"), dict(reply_to="om_note", text="legacy without key"),
                     dict(reply_to=self.seq, text="ambiguous", media={"key": "file_example"}, msg_type="file"),
                     dict(reply_to=self.seq, msg_type="file",
                          media={"key": "file_example", "url": "https://example.test/file"})):
            with self.subTest(args=args), self.assertRaises(MCPError):
                self.developer.call("send_message", **self.task, **args)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.outbox_count(), 0)
        self.assertEqual(self.history(), [])

    def test_recovery_with_multiple_files_history_and_deduplication(self):
        request = dict(files=["汇总 [1].xlsx", "notes.zip"], notify=["Taylor", "Writer"])
        preview = self.prepare(**request, dry_run=True)
        self.assertEqual(preview["mentions"], ["Writer", "Taylor"])
        self.assertNotIn("uploads", preview)
        self.assertEqual(self.history(), [])
        draft = self.prepare(**request)
        first, second = draft["uploads"]
        did = draft["delivery_id"]
        r1 = self.put(first["ticket"], b"first")["receipt"]
        r2 = self.put(second["ticket"], b"second")["receipt"]
        with self.assertRaises(MCPError):
            self.commit(did, r2, r1)
        self.assertEqual(self.outbox_count(), 0)
        self.assertEqual(self.history()[0]["status"], "ready")
        client = self.other("alternate", "engineer")
        replacement, = self.retry(did, [2], client=client)["uploads"]
        with self.assertRaises(MCPError):
            self.commit(did, r1, r2)
        new = self.put(replacement["ticket"], b"second")["receipt"]
        sent = self.commit(did, r1, new, client=client)
        self.assertEqual(self.commit(did, r1, new), sent)
        self.assertEqual(self.history(), [sent])
        self.assertEqual(sent["files"], [
            dict(name=name, size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
            for name, data in zip(request["files"], [b"first", b"second"])
        ])
        self.assertEqual(len(self.calls_to_upload), 3)
        reply, = [row for row in self.records() if row["args"][1] == "+messages-reply"]
        self.assertIn("--reply-in-thread", reply["args"])
        post = json.loads(reply["stdin"])
        self.assertEqual(post["files"], [{"key": "file_1"}, {"key": "file_3"}])
        self.assertEqual([p["user_id"] for p in post["zh_cn"]["content"][0]], ["ou_writer", "ou_taylor"])
        with self.store.connection() as db:
            raw = "\n".join(db.iterdump())
        for private in [first["ticket"], r1, r2, new, "file_1", "file_2", "file_3"]:
            self.assertNotIn(private, raw)
        with self.assertRaises(MCPError):
            self.retry(did, [2])

    def test_file_boundaries_bad_headers_and_one_use(self):
        did, ticket = self.issued()
        self.put(ticket, path="/delivery/upload?url=invalid", status=404)
        self.put(ticket, headers={"Content-Type": "text/plain"}, status=415)
        self.put(ticket, headers={"Content-Encoding": "gzip"}, status=400)
        self.put(ticket, headers={"Transfer-Encoding": "chunked"}, status=400)
        self.put(ticket, headers={"Content-Length": "30000001"}, status=413)
        self.put(ticket, b"", status=413)
        self.put("developer", status=401)
        self.assertEqual(self.calls_to_upload, [])
        ack = self.put(ticket, b"z")
        self.put(ticket, status=401)
        self.assertEqual(len(self.calls_to_upload), 1)
        self.commit(did, ack["receipt"])

    def test_invalid_prepare_or_retry(self):
        for arg in (dict(files=[]), dict(files=["a"] * 11), dict(files=[True]), dict(text=" "),
                    dict(files=["/path"]), dict(files=["."]), dict(files=["un\nsafe"]),
                    dict(files=[".\\file"]), dict(files=["x" * 256]), dict(reply_to=123456),
                    dict(notify=["Duplicate"]), dict(binding_identity="other"),
                    dict(delivery_id="x", retry_slots=[1])):
            with self.subTest(arg=arg), self.assertRaises(MCPError):
                self.prepare(**arg)
        self.assertEqual(self.history(), [])
        did, ticket = self.issued()
        for slots in ([], [1, 1], [True], [1, 2], [0]):
            with self.assertRaises(MCPError):
                self.retry(did, slots)
        self.put(ticket)
        self.assertEqual(self.outbox_count(), 0)

    def test_ticket_expiry_revocation_actor_and_project(self):
        did, ticket = self.issued()
        self.clock += TICKET_TTL
        self.put(ticket, status=401)
        self.assertEqual(self.history()[0]["files"][0]["status"], "expired")
        other = self.other("outsider", "someone")
        self.assertEqual(self.history(other), [])
        with self.assertRaises(MCPError):
            self.retry(did, [1], other)
        with self.assertRaises(MCPError):
            self.commit(did, "receipt", client=other)
        with self.assertRaises(MCPError):
            self.prepare(project="outside")
        ticket = self.retry(did, [1])["uploads"][0]["ticket"]
        del self.app.tokens["developer"]
        self.put(ticket, status=401)
        self.clock += DRAFT_TTL
        alternate = self.other("alternate", "engineer")
        with self.assertRaises(MCPError):
            self.retry(did, [1], alternate)
        self.assertEqual(self.history(alternate), [])
        self.assertFalse(self.calls_to_upload)

    def test_cross_slot_rejection_and_changed_bytes(self):
        did, ticket = self.issued()
        ack = self.put(ticket)
        second = self.retry(did, [1])["uploads"][0]["ticket"]
        rejected = self.put(second, b"xyz", status=409)
        self.assertEqual(rejected["error"]["details"]["reason"], "file_changed")
        with self.assertRaises(MCPError):
            self.commit(did, ack["receipt"])
        self.assertEqual(self.outbox_count(), 0)
        other, ticket = self.issued()
        self.commit(other, self.put(ticket, b"xyz")["receipt"])
        fresh, ticket = self.issued()
        self.commit(fresh, self.put(ticket, b"abc")["receipt"])
        self.assertEqual(self.outbox_count(), 2)

    def test_same_ticket_race_and_late_result(self):
        did, ticket = self.issued()
        started, resume = threading.Event(), threading.Event()

        def paused(*args):
            started.set()
            self.assertTrue(resume.wait(5))
            return self.receive(*args)

        self.upload.side_effect = paused
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.put, ticket, status=409)
            try:
                self.assertTrue(started.wait(5))
                self.put(ticket, status=401)
                with self.assertRaises(MCPError) as race:
                    self.retry(did, [1])
                self.assertEqual(race.exception.code, "upload_in_progress")
                self.clock += UPLOAD_LEASE
                new = self.retry(did, [1])["uploads"][0]["ticket"]
                self.upload.side_effect = self.receive
                ack = self.put(new, b"valid")
            finally:
                resume.set()
            self.assertEqual(first.result()["error"]["code"], "expired_upload")
        sent = self.commit(did, ack["receipt"])
        self.assertEqual(sent["files"][0]["sha256"], hashlib.sha256(b"valid").hexdigest())

    def test_duplicate_preparations_share_the_first_outbox_in_parallel(self):
        attempts = []
        for _ in range(2):
            did, ticket = self.issued()
            attempts.append((did, self.put(ticket)["receipt"]))

        def commit_once(args):
            try:
                return self.commit(*args)["status"]
            except MCPError as exc:
                if exc.code == "delivery_in_progress":
                    return "frozen"
                return exc.details["status"]

        with ThreadPoolExecutor(4) as pool:
            statuses = list(pool.map(commit_once, attempts * 2))
        self.assertIn("sent", statuses)
        self.assertLessEqual(set(statuses), {"sent", "unknown", "frozen"})
        self.assertEqual(self.commit(*attempts[0]), self.commit(*attempts[1]))
        self.assertEqual(len(self.history()), 1)
        self.assertEqual((len(self.records()), self.outbox_count()), (1, 1))

    def test_binding_and_recipient_change_prevent_send(self):
        did, ticket = self.issued()
        self.set_binding(upload={**self.binding, "tenant_id": "changed"})
        self.put(ticket, status=409)
        self.set_binding(upload=self.binding, members_executable=str(self.platform))
        did, ticket = self.issued(notify=["Taylor"])
        proof = self.put(ticket)["receipt"]
        with patch.object(gateway, "reply_mentions", return_value={"ou_else": "Taylor"}):
            with self.assertRaises(MCPError) as error:
                self.commit(did, proof)
        self.assertEqual(error.exception.code, "binding_changed")
        self.assertEqual(self.outbox_count(), 0)

    def test_unknown_and_rejected_sends_surface_to_agent_and_block_replay(self):
        for code, status in [(230002, "failed"), (99999999, "unknown")]:
            did, ticket = self.issued(text=f"Test {status}")
            proof = self.put(ticket)["receipt"]
            with patch.dict(os.environ, FAKE_FEISHU_ERROR=str(code)):
                with self.assertRaises(MCPError) as exc:
                    self.commit(did, proof)
                details = exc.exception.details
                self.assertEqual(details["status"], status)
                self.assertEqual(details["platform_code"], code)
                self.assertFalse(details["retryable"])
                self.assertNotIn("sensitive", json.dumps(details))
            with self.assertRaises(MCPError) as replay:
                self.commit(did, proof)
            self.assertEqual(replay.exception.details, details)
            self.assertEqual(self.history()[0]["status"], status)
            with self.assertRaises(MCPError):
                self.retry(did, [1])
        self.assertEqual(len(self.records()), 2)

    def test_upload_diagnostic_and_retry(self):
        did, ticket = self.issued()
        self.upload.side_effect = failure("upload", "platform_rejected", {"code": 403})
        resp = self.put(ticket, status=502)
        detail = resp["error"]["details"]
        self.assertEqual((detail["stage"], detail["slot"], detail["platform_code"]), ("upload", 1, 403))
        self.assertEqual(self.history()[0]["files"][0]["error"], detail)
        self.assertEqual(self.outbox_count(), 0)
        self.upload.side_effect = self.receive
        proof = self.put(self.retry(did, [1])["uploads"][0]["ticket"])["receipt"]
        self.assertEqual(self.commit(did, proof)["status"], "sent")

    def test_crash_boundaries_use_durable_outbox(self):
        did, ticket = self.issued()
        proof = self.put(ticket)["receipt"]
        # Interrupt after the manifest was frozen, before creating an outbox record.
        with patch.object(gateway, "send", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.app.deliveries.commit("engineer", {**self.task, "delivery_id": did, "receipts": [proof]})
        self.assertEqual(self.history()[0]["status"], "frozen")
        with patch("daisy_v2.deliveries.release", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.app.deliveries.commit("engineer", {**self.task, "delivery_id": did, "receipts": [proof]})
        self.assertEqual(self.commit(did, proof)["status"], "sent")
        self.assertEqual(self.history()[0]["status"], "sent")
        self.assertEqual(len(self.records()), 1)
        # Interrupt after reservation. Do not assume the platform saw nothing.
        did, ticket = self.issued(text="Interrupted")
        proof = self.put(ticket)["receipt"]
        with patch.object(gateway, "run_json", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.app.deliveries.commit("engineer", {**self.task, "delivery_id": did, "receipts": [proof]})
        with self.assertRaises(MCPError) as exc:
            self.commit(did, proof)
        self.assertEqual(exc.exception.details["status"], "unknown")
        self.assertEqual(len(self.records()), 1)

    def test_same_names_keep_order_and_task_uri_matches_tool(self):
        name = "résumé [sample].txt"
        task = self.developer.call("task_detail", **self.task)
        draft = self.prepare(files=[name, name])
        proofs = [self.put(u["ticket"], data)["receipt"]
                  for u, data in zip(draft["uploads"], (b"one", b"two"))]
        sent = self.commit(draft["delivery_id"], *proofs)
        detail = self.developer.rpc("resources/read", {"uri": task["uri"]})
        history = json.loads(detail["contents"][0]["text"])
        self.assertEqual(history["version"], task["version"])
        self.assertEqual(history["deliveries"], [sent])
        self.assertEqual([f["name"] for f in sent["files"]], [name, name])
        self.assertEqual([f["sha256"] for f in sent["files"]],
                         [hashlib.sha256(x).hexdigest() for x in (b"one", b"two")])

    def test_cleanup_of_abandoned_frozen_draft_preserves_sent_proof(self):
        did, ticket = self.issued()
        proof = self.put(ticket)["receipt"]
        sent = self.commit(did, proof)
        abandon, ticket = self.issued(text="Not submitted")
        args = dict(self.task, delivery_id=abandon, receipts=[self.put(ticket)["receipt"]])
        self.app.deliveries.freeze("engineer", args)
        self.clock += DRAFT_TTL + 1
        with self.assertRaises(MCPError):
            self.commit(abandon, *args["receipts"])
        self.prepare()
        with self.store.connection() as db:
            self.assertIsNone(db.execute("SELECT id FROM deliveries WHERE id=?", (abandon,)).fetchone())
        self.assertEqual(self.commit(did, proof), sent)
        self.assertEqual(len(self.records()), 1)

    def test_disabled_blocks_upload_and_commit_but_keeps_history(self):
        did, ticket = self.issued()
        self.app.config["delivery"]["enabled"] = False
        self.put(ticket, status=503)
        with self.assertRaises(MCPError):
            self.commit(did, "example")
        self.assertEqual(self.history()[0]["status"], "pending")
        self.assertEqual(self.outbox_count(), 0)
