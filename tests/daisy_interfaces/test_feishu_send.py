"""Exercise Feishu message extensions through the MCP entry point with a synthetic CLI."""

import base64
import json
import os
import socket
import subprocess
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

from daisy_agent.mcp import Client, MCPError
from daisy_lark.outbound import LarkError, connect_public, download_media
from daisy_v2.server import server


class FeishuSendTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.db_path = self.root / "ledger.sqlite"
        self.calls = self.root / "calls.jsonl"
        self.config = self.root / "platform.json"
        self.platform = self.root / "fake-feishu"
        self.platform.write_text("""#!/usr/bin/env python3
import base64, json, os, sys
from pathlib import Path

args = sys.argv[1:]
stdin = sys.stdin.read()
media = {}
for flag in ("--image", "--file", "--audio", "--video", "--video-cover"):
    if flag in args:
        value = args[args.index(flag) + 1]
        if not value.startswith(("img_", "file_")):
            media[flag] = base64.b64encode(Path(value).read_bytes()).decode()
with open(os.environ["FAKE_SEND_LOG"], "a") as log:
    print(json.dumps({"args": args, "stdin": stdin, "media": media}), file=log)
if os.environ.get("FAKE_FEISHU_ERROR"):
    code = int(os.environ["FAKE_FEISHU_ERROR"])
    print(json.dumps({"ok": False, "error": {"code": code, "message": "sensitive",
                      "log_id": "sensitive", "token": "sensitive"}}),
          file=sys.stderr if code == 230002 else sys.stdout)
    raise SystemExit(0 if code == 403 else 1)
if args[:2] == ["im", "+chat-members-list"]:
    people = [("writer", "Writer"), ("taylor", "Taylor"), ("first", "Duplicate"), ("second", "Duplicate")]
    print(json.dumps({"ok": True, "data": {"chat_id": "room", "has_more": bool(os.getenv("PARTIAL_ROSTER")),
        "users": [{"member_id": "ou_" + uid, "name": name} for uid, name in people],
        "bots": [{"member_id": "ou_robot", "name": "Robot"}]}}))
elif args[:2] == ["api", "GET"]:
    message_id = args[2].rsplit("/", 1)[-1]
    if message_id == "om_unavailable":
        raise SystemExit(1)
    items = [{
        "message_id": message_id,
        "chat_id": "outside-room" if message_id == "om_outside" else "room",
        "deleted": message_id == "om_deleted",
    }] if message_id != "om_missing" else []
    print(json.dumps({"ok": True, "data": {"items": items}}))
else:
    print(json.dumps({"ok": True, "data": {"message_id": "om_test_receipt"}}))
""")
        self.platform.chmod(0o700)
        self.set_binding()
        env = patch.dict(os.environ, {
            "DAISY_LARK_CONFIG": str(self.config), "FAKE_SEND_LOG": str(self.calls),
        })
        env.start()
        self.addCleanup(env.stop)
        http = server({
            "db": str(self.db_path),
            "port": 0,
            "projects": {
                "sample": {
                    "identity": "robot", "chat_id": "room",
                    "seed_tasks": [{"id": "T-1", "title": "Sample task"}],
                },
                "outside": {"identity": "robot", "chat_id": "outside-room"},
            },
            "tokens": {
                "developer": {"role": "developer", "actor": "engineer", "projects": ["sample"]},
                "sender": {"role": "sender", "projects": ["sample"]},
            },
        })
        thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        self.addCleanup(http.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(http.shutdown)
        self.http = http
        self.store = http.app.store
        url = f"http://127.0.0.1:{http.server_port}/mcp"
        self.developer = Client(url, "developer")
        self.sender = Client(url, "sender")

    def set_binding(self, **overrides):
        binding = {
            "as": "bot", "profile": "sample", "chats": ["room", "outside-room"], "send": True,
            "read_reply": True,
        }
        self.config.write_text(json.dumps({
            "executable": str(self.platform), "identities": {"robot": dict(binding, **overrides)},
        }))

    def send(self, **args):
        return self.developer.call("send_message", project="sample", task_id="T-1", **args)

    def records(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def outbox_count(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute("SELECT COUNT(*) FROM lark_outbox").fetchone()[0]

    def test_preview_then_send_native_post_with_attachments(self):
        post = {
            "zh_cn": {"title": "进度", "content": [[{"tag": "text", "text": "完成"}]]},
            "en_us": {"title": "Progress", "content": [[{"tag": "text", "text": "Complete"}]]},
        }
        args = dict(key="post", msg_type="post", content=post, attachment_keys=["file_example"])
        preview = self.send(**args, dry_run=True)
        expected = dict(post, files=[{"key": "file_example"}])
        self.assertEqual((preview["status"], preview["chat_id"], preview["msg_type"]), ("preview", "room", "post"))
        self.assertEqual(preview["content"], expected)
        self.assertEqual(preview["task_id"], "T-1")
        self.assertEqual(self.outbox_count(), 0)
        self.assertEqual(self.records(), [])

        result = self.send(**args)
        self.assertEqual((result["status"], result["task_id"]), ("sent", "T-1"))
        self.assertEqual(preview["request_id"], result["request_id"])
        self.assertEqual(self.send(**args), result)
        with self.assertRaisesRegex(MCPError, "key was used for different content"):
            self.send(**dict(args, attachment_keys=["file_different"]))
        record, = self.records()
        self.assertEqual(json.loads(record["stdin"]), expected)
        self.assertIn("+messages-send", record["args"])
        detail = self.developer.call("task_detail", project="sample", task_id="T-1")
        self.assertEqual(detail["outbound_messages"][0]["message_id"], "om_test_receipt")

    def test_native_card_and_name_cards(self):
        cases = [
            ("interactive", {"schema": "2.0", "body": {"elements": [
                {"tag": "button", "text": {"tag": "plain_text", "content": "Open"},
                 "behaviors": [{"type": "open_url", "default_url": "https://example.test/"}]},
            ]}}),
            ("share_chat", {"chat_id": "oc_example"}),
            ("share_user", {"user_id": "ou_example"}),
            ("image", {"image_key": "img_example"}),
            ("file", {"file_key": "file_example"}),
            ("audio", {"file_key": "file_example"}),
            ("media", {"file_key": "file_video", "image_key": "img_cover"}),
        ]
        for kind, content in cases:
            with self.subTest(kind=kind):
                result = self.sender.call(
                    "send_message", project="sample", key=kind, msg_type=kind, content=content,
                )
                self.assertEqual(result["status"], "sent")
                self.assertNotIn("task_id", result)
                record = self.records()[-1]
                flags = record["args"]
                self.assertEqual(flags[flags.index("--msg-type") + 1], kind)
                self.assertEqual(json.loads(record["stdin"]), content)

    def test_upload_inline_video_and_url_cover_and_preview(self):
        data = base64.b64encode(b"synthetic video").decode()
        cover = base64.b64encode(b"synthetic cover").decode()
        args = dict(
            key="video", msg_type="media",
            media={"filename": "sample.mp4", "data_base64": data},
            video_cover={"url": "https://cdn.example.test/cover.png?signature=sample"},
        )

        def write_download(_url, path, _limit):
            path.write_bytes(b"synthetic cover")

        with patch("daisy_lark.outbound.download_media", side_effect=write_download) as download:
            preview = self.send(**args, dry_run=True)
            self.assertEqual(preview["content"], {
                "file_key": "file_dryrun_upload", "image_key": "img_dryrun_upload",
            })
            self.assertEqual(preview["uploads"], [
                {"source": "inline", "filename": "sample.mp4"},
                {"source": "url", "filename": "cover.png"},
            ])
            self.assertEqual(self.outbox_count(), 0)
            self.assertEqual(self.records(), [])
            download.assert_not_called()
            result = self.send(**args)
            self.assertEqual(result["status"], "sent")
            self.assertEqual(self.send(**args), result)
            download.assert_called_once()
            self.assertFalse(download.call_args.args[1].exists())
        record, = self.records()
        self.assertEqual(record["media"], {"--video": data, "--video-cover": cover})
        self.assertNotIn(args["video_cover"]["url"], record["args"])

    def test_concurrent_requests_upload_and_send_only_once(self):
        args = dict(key="concurrent", msg_type="file", media={"url": "https://cdn.example.test/report.pdf"})
        ready = threading.Barrier(2)

        def write_download(_url, path, _limit):
            ready.wait(timeout=5)
            path.write_bytes(b"sample file")

        with patch("daisy_lark.outbound.download_media", side_effect=write_download):
            with ThreadPoolExecutor(max_workers=2) as pool:
                requests = [pool.submit(self.send, **args) for _ in range(2)]
                results = [request.result(timeout=10) for request in requests]
        self.assertEqual({result["request_id"] for result in results}, {self.send(**args)["request_id"]})
        self.assertIn("sent", {result["status"] for result in results})
        self.assertEqual(self.outbox_count(), 1)
        record, = self.records()
        self.assertEqual(record["args"][:2], ["im", "+messages-send"])

    def test_download_failure_preserves_key_for_retry(self):
        args = dict(key="file", msg_type="file", media={"url": "https://cdn.example.test/report.pdf"})
        with patch("daisy_lark.outbound.download_media", side_effect=LarkError(502, "Download failed")):
            with self.assertRaisesRegex(MCPError, "Download failed"):
                self.send(**args)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.outbox_count(), 0)
        result = self.send(key="file", msg_type="file", media={"key": "file_example"})
        self.assertEqual(result["status"], "sent")

    def test_thread_replies_verify_platform_and_reuse_receipt(self):
        args = dict(key="thread", text="Sample reply", reply_to="om_unrecorded", reply_in_thread=True)
        preview = self.send(**args, dry_run=True)
        self.assertTrue(preview["reply_in_thread"])
        self.assertFalse(preview["reply_verified"])
        self.assertEqual(self.records(), [])
        result = self.send(**args)
        self.assertEqual(self.send(**args), result)
        with self.assertRaisesRegex(MCPError, "key was used for different content"):
            self.send(**dict(args, reply_in_thread=False))
        lookup, reply = self.records()
        self.assertEqual(lookup["args"][:3], ["api", "GET", "/open-apis/im/v1/messages/om_unrecorded"])
        self.assertEqual(lookup["args"][-4:], ["--as", "bot", "--profile", "sample"])
        self.assertIn("--reply-in-thread", reply["args"])
        self.assertEqual(reply["args"][reply["args"].index("--message-id") + 1], "om_unrecorded")

        self.store.ingest({"project": "sample", "identity": "robot", "chat_id": "room",
                           "message_id": "om_known", "text": "Sample"}, ["sample"])
        self.send(**dict(args, key="known", reply_to="om_known"))
        self.assertEqual([row["args"][:2] for row in self.records()], [
            ["api", "GET"], ["im", "+messages-reply"], ["im", "+messages-reply"],
        ])

    def test_reply_lookup_refuses_wrong_chat_and_unverified_targets(self):
        for identifier in ("om_outside", "om_deleted", "om_missing", "om_unavailable"):
            with self.subTest(identifier=identifier), self.assertRaises(MCPError):
                self.send(key=identifier, text="Sample", reply_to=identifier)
        self.assertEqual(self.outbox_count(), 0)
        records = self.records()
        self.assertEqual(len(records), 4)
        self.assertTrue(all(row["args"][:2] == ["api", "GET"] for row in records))
        self.set_binding(read_reply=False)
        with self.assertRaisesRegex(MCPError, "lookup is disabled"):
            self.send(key="disabled", text="Sample", reply_to="om_unrecorded")
        self.assertEqual(self.records(), records)

    def source(self, mid="om_note", *, sender="ou_writer", **fields):
        self.store.ingest(dict(identity="robot", chat_id="room", message_id=mid,
                               sender=sender, text="Question", **fields), ["sample"])
        self.developer.call("append_task_event", project="sample", task_id="T-1",
                            kind="progress", body="Source", source_agent="test", session_id="session",
                            request_key=mid, evidence=[{"kind": "message", "ref": mid}])
        detail = self.developer.call("task_detail", project="sample", task_id="T-1")
        return detail["events"][0]["messages"][0]["seq"]

    def test_reply_by_seq_selects_source_binding_and_exact_thread_message(self):
        seq = self.source(topic_id="omt_discussion", root_id="om_root", mentions=["ou_another"])
        self.store.bindings["other", "second"] = ("sample", {"identity": "other", "chat_id": "second"})
        self.store.save_sender_names("sample", "robot", "room", {"ou_writer": "Writer"})
        args = dict(reply_to=seq, text="Here is the report", attachment_keys=["file_report"])
        preview = self.send(**args, dry_run=True)
        self.assertEqual(preview["source_seq"], seq)
        self.assertEqual(preview["mentions"], ["Writer"])
        self.assertTrue(preview["reply_verified"])
        self.assertTrue(preview["reply_in_thread"])
        self.assertEqual((preview["binding_identity"], preview["chat_id"]), ("robot", "room"))
        self.assertEqual(self.records(), [])
        self.assertEqual(self.outbox_count(), 0)

        sent = self.send(**args)
        self.assertEqual(sent["status"], "sent")
        self.assertEqual(sent["request_id"], preview["request_id"])
        self.assertEqual(self.send(**args), sent)
        record, = self.records()
        self.assertEqual(record["args"][:5], ["im", "+messages-reply", "--message-id", "om_note",
                                              "--reply-in-thread"])
        self.assertEqual(record["args"][-4:], ["--as", "bot", "--profile", "sample"])
        post = json.loads(record["stdin"])
        self.assertEqual(post["zh_cn"]["content"][0], [{"tag": "at", "user_id": "ou_writer"}])
        self.assertEqual(post["files"], [{"key": "file_report"}])
        detail = self.developer.call("task_detail", project="sample", task_id="T-1")
        self.assertEqual(detail["outbound_messages"][0]["reply_to"], "om_note")

    def test_same_platform_id_in_two_bindings_uses_only_selected_source(self):
        first = self.source()
        self.store.bindings["second", "another"] = ("sample", {"identity": "second", "chat_id": "another"})
        self.store.ingest(dict(identity="second", chat_id="another", message_id="om_note",
                               sender="ou_second", text="Other"), ["sample"])
        with self.store.connection() as db:
            mid, seq = db.execute("SELECT id,seq FROM messages WHERE identity='second'").fetchone()
        self.assertNotEqual(mid, "om_note")
        with self.assertRaises(MCPError):
            self.send(reply_to=seq, text="Before linking")
        self.developer.call("append_task_event", project="sample", task_id="T-1", kind="progress",
                            source_agent="test", session_id="session", request_key="other",
                            body="Other", evidence=[{"kind": "message", "ref": mid}])
        cfg = json.loads(self.config.read_text())
        cfg["identities"]["second"] = dict(cfg["identities"]["robot"], profile="second", chats=["another"])
        self.config.write_text(json.dumps(cfg))
        for selected, profile, sender in [(first, "sample", "ou_writer"), (seq, "second", "ou_second")]:
            self.send(reply_to=selected, text="Reply")
            record = self.records()[-1]
            self.assertEqual(record["args"][-1], profile)
            self.assertEqual(record["args"][3], "om_note")
            self.assertEqual(json.loads(record["stdin"])["zh_cn"]["content"][0][0]["user_id"], sender)
        self.assertEqual(self.outbox_count(), 2)

    def test_plain_reply_quote_fallback_and_bot_messages(self):
        for i, extra in enumerate([{}, {"topic_id": "om_root", "root_id": "om_root"}]):
            seq = self.source(f"om_{i}", sender="cli_app", **extra)
            preview = self.send(reply_to=seq, text="Reply", dry_run=True)
            self.assertEqual(preview["mentions"], [])
            self.assertFalse(preview["reply_in_thread"])
            self.assertEqual(preview["msg_type"], "text")
        self.store.bindings["robot", "room"][1]["mentions"] = ["ou_self"]
        seq = self.source("om_self", sender="ou_self", topic_id="omt_room")
        self.assertEqual(self.send(reply_to=seq, text="Reply", dry_run=True)["mentions"], [])
        self.send(reply_to=seq, msg_type="file", media={"key": "file_report"})
        self.assertIn("--reply-in-thread", self.records()[0]["args"])

    def test_notify_uses_exact_names_in_bot_roster_and_deduplicates(self):
        self.set_binding(members_executable=str(self.platform))
        seq = self.source()
        args = dict(reply_to=seq, text="Report", notify=["Taylor", "Writer", "Taylor"])
        preview = self.send(**args, dry_run=True)
        self.assertEqual(preview["mentions"], ["Writer", "Taylor"])
        self.assertEqual(self.outbox_count(), 0)
        sent = self.send(**args)
        with patch.dict(os.environ, {"PARTIAL_ROSTER": "1"}):
            self.assertEqual(self.send(**args), sent)
        lookup, confirm, reply = self.records()
        self.assertEqual(lookup["args"][:4], ["im", "+chat-members-list", "--chat-id", "room"])
        self.assertEqual(lookup["args"][-4:], ["--as", "bot", "--profile", "sample"])
        self.assertEqual(lookup["args"], confirm["args"])
        self.assertEqual(json.loads(reply["stdin"])["zh_cn"]["content"][0], [
            {"tag": "at", "user_id": "ou_writer"}, {"tag": "at", "user_id": "ou_taylor"},
        ])

    def test_notify_stops_for_missing_ambiguous_bot_or_incomplete_roster(self):
        seq = self.source()
        with self.assertRaisesRegex(MCPError, "lookup is disabled"):
            self.send(reply_to=seq, text="Report", notify=["Taylor"])
        self.set_binding(members_executable=str(self.platform))
        for name, reason in [("Duplicate", "ambiguous"), ("Other", "not found"),
                             ("Robot", "not found"), ("", "nonempty"), (34, "nonempty")]:
            with self.subTest(name=name), self.assertRaisesRegex(MCPError, reason):
                self.send(reply_to=seq, text="Report", notify=[name])
        with patch.dict(os.environ, {"PARTIAL_ROSTER": "1"}), self.assertRaises(MCPError) as caught:
            self.send(reply_to=seq, text="Report", notify=["Taylor"])
        self.assertEqual(caught.exception.details["stage"], "members")
        self.assertEqual(self.outbox_count(), 0)
        self.assertTrue(all(r["args"][1] == "+chat-members-list" for r in self.records()))

    def test_seq_rejects_unrelated_sources_overrides_and_personal_fallback(self):
        self.store.ingest(dict(identity="robot", chat_id="room", message_id="om_unlinked",
                               text="Unrelated"), ["sample"])
        seq = self.source()
        for extra in ({"reply_to": seq - 1}, {"reply_to": seq + 1}, {"reply_to": 2**63},
                      {"reply_to": True}, {"reply_to": "om_note"}, {"binding_chat_id": "room"},
                      {"binding_identity": "robot"}, {"reply_in_thread": True},
                      {"mention_open_ids": ["ou_other"]}, {"content": {"text": "override"}}):
            with self.subTest(extra=extra), self.assertRaises(MCPError):
                self.send(**dict({"reply_to": seq, "text": "Report"}, **extra))
        with self.assertRaises(MCPError):
            self.sender.call("send_message", project="sample", reply_to=seq, text="Report", key="old")
        self.set_binding(**{"as": "user"})
        with self.assertRaisesRegex(MCPError, "source bot"):
            self.send(reply_to=seq, text="Report")
        self.set_binding()
        with self.store.connection(True) as db:
            db.execute("""INSERT INTO events(id,project,task_id,origin,actor,created,supersedes)
                          SELECT 'correction',project,task_id,'correction','tester',1,id FROM events""")
        with self.assertRaisesRegex(MCPError, "refresh task_detail"):
            self.send(reply_to=seq, text="Report")
        self.assertEqual(self.records(), [])
        self.assertEqual(self.outbox_count(), 0)

    def test_cli_error_reaches_agent_without_raw_platform_data(self):
        with patch.dict(os.environ, {"FAKE_FEISHU_ERROR": "99992354"}):
            result = self.developer.rpc("tools/call", {"name": "send_message", "arguments": dict(
                project="sample", task_id="T-1", reply_to="om_bad", text="Sample", key="verify")})
        self.assertTrue(result["isError"])
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        error = result["structuredContent"]["error"]
        self.assertEqual(error["code"], "platform_error")
        self.assertIn("99992354", error["message"])
        self.assertIn("task_detail", error["message"])
        self.assertEqual(error["details"]["stage"], "verify_reply")
        self.assertEqual(error["details"]["reason"], "invalid_message_id")
        self.assertEqual(error["details"]["platform_code"], 99992354)
        self.assertNotIn("sensitive", json.dumps(result))
        self.assertEqual(self.outbox_count(), 0)

    def test_send_rejection_and_timeout_are_replay_safe(self):
        seq = self.source()
        for code, reason in [(230002, "not_in_chat"), (403, "permission_denied")]:
            args = dict(reply_to=seq, text="Question", key=str(code))
            with patch.dict(os.environ, {"FAKE_FEISHU_ERROR": str(code)}), self.assertRaises(MCPError) as caught:
                self.send(**args)
            self.assertNotIn("sensitive", str(caught.exception))
            detail = caught.exception.details
            self.assertEqual((detail["stage"], detail["status"], detail["platform_code"], detail["reason"]),
                             ("send", "failed", code, reason))
            with self.assertRaises(MCPError) as replay:
                self.send(**args)
            self.assertEqual(replay.exception.details, detail)
        self.assertEqual(len(self.records()), 2)
        args = dict(reply_to=seq, text="Uncertain")
        with patch("daisy_lark.diagnostics.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("sensitive", 1)) as transport:
            for _ in range(2):
                with self.assertRaises(MCPError) as timeout:
                    self.send(**args)
                detail = timeout.exception.details
                self.assertEqual((detail["status"], detail["reason"]), ("unknown", "timeout"))
                self.assertIn("Verify delivery", detail["action"])
            transport.assert_called_once()

    def test_invalid_inputs_are_rejected_before_transport(self):
        cases = [
            {},
            {"text": "sample", "content": {"text": "duplicate"}, "msg_type": "text"},
            {"msg_type": "image", "content": {"image_key": "file_wrong"}},
            {"msg_type": "post", "content": {"title": "missing structure"}},
            {"msg_type": "interactive", "content": {"type": "template", "data": {}}},
            {"msg_type": "file", "media": {"filename": "report.pdf", "data_base64": "invalid!"}},
            {"msg_type": "file", "media": {"filename": "../report.pdf", "data_base64": "QQ=="}},
            {"msg_type": "file", "media": {"url": "file:///report.pdf"}},
            {"msg_type": "file", "media": {"url": "https://cdn.example.test:notaport/report.pdf"}},
            {"msg_type": "media", "media": {"key": "file_missing_cover"}},
            {"msg_type": "audio", "media": {"key": "file_example"}, "attachment_keys": ["file_attachment"]},
            {"reply_in_thread": True, "text": "missing target"},
            {"reply_to": "om_bad/id", "text": "invalid ID"},
            {"text": "sample", "binding_chat_id": "outside-room"},
        ]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(MCPError):
                self.send(key="invalid", **args)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.outbox_count(), 0)


class MediaDownloadTests(unittest.TestCase):
    def test_private_dns_results_are_rejected_before_connection(self):
        address = (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.1", 443))
        with patch("daisy_lark.outbound.socket.getaddrinfo", return_value=[address]), \
             patch("daisy_lark.outbound.socket.create_connection") as connect:
            with self.assertRaisesRegex(LarkError, "public network address"):
                connect_public(("cdn.example.test", 443), 5, None)
            connect.assert_not_called()

    def test_download_rejects_failed_responses_oversize_and_truncated_files(self):
        url = "https://cdn.example.test/report.pdf?signature=sample"
        cases = [
            (404, None, [], "did not return a file"),
            (200, "5", [], "exceeds its upload size limit"),
            (200, None, [b"abcde"], "exceeds its upload size limit"),
            (200, "4", [b"ab", b""], "empty or incomplete"),
            (200, "4", [b"ab", b"cd", b""], None),
        ]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.pdf"
            for status, length, chunks, error in cases:
                with self.subTest(status=status, length=length, chunks=chunks), \
                     patch("daisy_lark.outbound.http.client.HTTPSConnection") as https:
                    connection = https.return_value
                    response = MagicMock()
                    connection.getresponse.return_value.__enter__.return_value = response
                    response.status = status
                    response.getheader.return_value = length
                    response.read1.side_effect = chunks
                    if error:
                        with self.assertRaisesRegex(LarkError, error):
                            download_media(url, output, 4)
                    else:
                        download_media(url, output, 4)
                        self.assertEqual(output.read_bytes(), b"abcd")
                    connection.request.assert_called_once_with("GET", "/report.pdf?signature=sample")
                    connection.close.assert_called_once()

    def test_redirect_can_cross_public_host_and_upgrade_to_https(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch("daisy_lark.outbound.http.client.HTTPConnection") as http, \
             patch("daisy_lark.outbound.http.client.HTTPSConnection") as https:
            redirect = http.return_value.getresponse.return_value.__enter__.return_value
            redirect.status = 302
            redirect.getheader.return_value = "https://assets.example.test/report.pdf?ref=example"
            response = https.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.getheader.return_value = "4"
            response.read1.side_effect = [b"data", b""]
            output = Path(directory) / "report.pdf"
            download_media("http://downloads.example.test:8080/report", output, 4)
            self.assertEqual(output.read_bytes(), b"data")
            self.assertEqual(http.call_args.args, ("downloads.example.test", 8080))
            self.assertEqual(https.call_args.args, ("assets.example.test", None))
            self.assertIs(http.return_value._create_connection, connect_public)
            self.assertIs(https.return_value._create_connection, connect_public)
            https.return_value.request.assert_called_once_with("GET", "/report.pdf?ref=example")
            http.return_value.close.assert_called_once()
            https.return_value.close.assert_called_once()

    def test_redirect_cannot_downgrade_tls(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch("daisy_lark.outbound.http.client.HTTPConnection") as http, \
             patch("daisy_lark.outbound.http.client.HTTPSConnection") as https:
            response = https.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            response.getheader.return_value = "http://assets.example.test/report.pdf"
            output = Path(directory) / "report.pdf"
            with self.assertRaisesRegex(LarkError, "cannot redirect from HTTPS to HTTP"):
                download_media("https://downloads.example.test/report", output, 4)
            self.assertFalse(output.exists())
            http.assert_not_called()
