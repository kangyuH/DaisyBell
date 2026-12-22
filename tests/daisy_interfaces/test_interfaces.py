"""Exercise a real local service against a synthetic CLI; no platform account is used."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

from daisy_agent.mcp import Client, MCPError
from daisy_lark.consumer import Spool, normalize
from daisy_lark.gateway import LarkError, history, send
from daisy_ui.assets import asset
from daisy_v2.server import server


class InterfaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        path = self.root / "platform.json"
        executable = self.root / "simulated-platform"
        executable.write_text("""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ['SIM_CALLS'],'a') as file:
    print(json.dumps([args,sys.stdin.read()]), file=file)
if os.environ.get('SIM_FAILURE'):
    sys.exit(1)
if '+threads-messages-list' in args:
    print(json.dumps({'data':{'messages':[
        {'message_id':'old','chat_id':'room','create_time':'1000000000000','content':'reference'},
        {'message_id':'future','chat_id':'room','create_time':'2000000000000','content':'not visible'}]}}))
else:
    print(json.dumps({'ok':True,'data':{'message_id':'sent-by-test'}}))
""")
        executable.chmod(0o700)
        path.write_text(
            json.dumps(
                {
                    "executable": str(executable),
                    "identities": {
                        "receiver": {
                            "as": "bot",
                            "chats": ["room"],
                            "read_history": True,
                            "send": True,
                        }
                    },
                }
            )
        )
        self.calls = self.root / "calls"
        self.env = patch.dict(
            os.environ, {"DAISY_LARK_CONFIG": str(path), "SIM_CALLS": str(self.calls)}
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_send_deduplicates_and_unknown_stays_unknown(self):
        params = dict(
            db_path=self.root / "out.sqlite",
            project_id="example",
            identity="receiver",
            actor="tester",
            chat_id="room",
            key="sample",
            text="@literal-file-name",
        )
        self.assertEqual(send(**params)["status"], "sent")
        self.assertEqual(send(**params)["message_id"], "sent-by-test")
        with self.assertRaises(LarkError):
            send(**dict(params, text="different"))
        with patch.dict(os.environ, {"SIM_FAILURE": "1"}):
            uncertain = send(**dict(params, key="ambiguous", reply_to="parent"))
        self.assertEqual(uncertain["status"], "unknown")
        self.assertEqual(
            send(**dict(params, key="ambiguous", reply_to="parent"))["status"],
            "unknown",
        )
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(len(calls), 2)
        self.assertIn("+messages-reply", calls[1][0])
        self.assertEqual(calls[0][1], "@literal-file-name")
        self.assertNotIn("@literal-file-name", calls[0][0])

    def test_old_plain_send_receipt_and_structured_mention(self):
        db_path = self.root / "legacy.sqlite"
        db = sqlite3.connect(db_path)
        try:
            db.execute("""CREATE TABLE lark_outbox (
                project TEXT, request_key TEXT, fingerprint TEXT NOT NULL, actor TEXT NOT NULL,
                identity TEXT NOT NULL, chat_id TEXT NOT NULL, reply_to TEXT, status TEXT NOT NULL,
                message_id TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(project, request_key))""")
            payload = ["tester", "receiver", "room", None, "Hello"]
            fingerprint = hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()
            db.execute(
                """INSERT INTO lark_outbox
                   (project,request_key,fingerprint,actor,identity,chat_id,status,message_id)
                   VALUES ('sample','old',?,'tester','receiver','room','sent','old-message')""",
                (fingerprint,),
            )
            db.commit()
        finally:
            db.close()

        params = dict(db_path=db_path, project_id="sample", actor="tester", identity="receiver",
                      chat_id="room", key="old", text="Hello")
        self.assertEqual(send(**params)["message_id"], "old-message")
        self.assertFalse(self.calls.exists())
        with self.assertRaisesRegex(LarkError, "open IDs"):
            send(**dict(params, key="bad", mention_open_ids=["display name"]))
        send(**dict(params, key="mention", mention_open_ids=["ou_example", "ou_example"]))
        (args, body), = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(args[args.index("--msg-type") + 1], "post")
        self.assertEqual(json.loads(body)["zh_cn"]["content"], [
            [{"tag": "at", "user_id": "ou_example"}], [{"tag": "text", "text": "Hello"}],
        ])

    def test_developer_send_links_platform_message_to_task(self):
        project = "sample"
        http = server({
            "db": str(self.root / "task-sends.sqlite"), "port": 0,
            "projects": {
                project: {
                    "bindings": [
                        {"identity": "receiver", "chat_id": "room", "mentions": ["target"]},
                        {"identity": "reader", "chat_id": "another-room"},
                    ],
                    "seed_tasks": [{"id": "T-1", "title": "Primary"}, {"id": "T-2", "title": "Other"}],
                },
                "other": {"identity": "receiver", "chat_id": "other-project",
                          "seed_tasks": [{"id": "T-3", "title": "Outside scope"}]},
            },
            "tokens": {
                "developer": {"role": "developer", "actor": "engineer", "projects": [project]},
                "daemon": {"role": "daemon", "projects": [project]},
            },
        })
        thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        self.addCleanup(http.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(http.shutdown)
        url = f"http://127.0.0.1:{http.server_port}/mcp"
        developer = Client(url, "developer")
        daemon = Client(url, "daemon")
        store = http.app.store
        incoming = dict(identity="receiver", chat_id="room", topic_id="topic", text="Example")
        store.ingest(dict(incoming, message_id="parent"), [project])
        args = dict(project=project, task_id="T-1", binding_chat_id="room", reply_to="parent",
                    text="**Ready?**", markdown=True, mention_open_ids=["ou_reader"], key="ask")
        sent = developer.call("send_message", **args)
        self.assertEqual((sent["task_id"], sent["status"], sent["message_id"]),
                         ("T-1", "sent", "sent-by-test"))
        self.assertEqual(developer.call("send_message", **args), sent)

        for client, overrides, error in [
            (daemon, {}, "forbidden"),
            (developer, {"project": "other"}, "forbidden"),
            (developer, {"task_id": "T-3"}, "not_found"),
            (developer, {"task_id": "T-2"}, "platform_error"),
            (developer, {"reply_to": "missing"}, "not_found"),
        ]:
            with self.subTest(overrides=overrides, error=error), self.assertRaises(MCPError) as caught:
                client.call("send_message", **dict(args, **overrides))
            self.assertEqual(caught.exception.code, error)

        platform_config = self.root / "platform.json"
        disabled_config = json.loads(platform_config.read_text())
        disabled_config["identities"]["receiver"]["send"] = False
        disabled_path = self.root / "disabled-platform.json"
        disabled_path.write_text(json.dumps(disabled_config))
        with patch.dict(os.environ, {"DAISY_LARK_CONFIG": str(disabled_path)}):
            with self.assertRaisesRegex(MCPError, "capability is disabled"):
                developer.call("send_message", **dict(args, key="disabled"))

        (command, body), = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertIn("+messages-reply", command)
        self.assertEqual(command[command.index("--message-id") + 1], "parent")
        self.assertEqual(json.loads(body)["zh_cn"]["content"], [
            [{"tag": "at", "user_id": "ou_reader"}], [{"tag": "md", "text": "**Ready?**"}],
        ])
        task = developer.call("task_detail", project=project, task_id="T-1")
        message, = task["outbound_messages"]
        self.assertEqual((message["message_id"], message["actor"]), ("sent-by-test", "engineer"))
        self.assertEqual(task["events"], [])
        self.assertEqual(store.send_args(project, "room", "sent-by-test")["reply_to"], "sent-by-test")

        # Resolve a direct reply before the outbound platform event is present locally.
        batch = store.ingest(dict(incoming, message_id="reply", reply_to="sent-by-test", mentions=["target"]), [project])
        claim = daemon.call("queue_claim", project=project, run_id=batch["run_id"], owner="test")
        dispatcher = Client(url, claim["session_token"])
        context = dispatcher.call("message_context", project=project, message_id="reply")
        self.assertEqual(context["message"]["reply_to_task_id"], "T-1")

        # Resolve a canonical parent ID too, without linking from another chat.
        other_room = dict(identity="reader", chat_id="another-room", text="Example")
        store.ingest(dict(other_room, message_id="sent-by-test"), [project])
        store.ingest(dict(incoming, message_id="sent-by-test"), [project])
        store.ingest(dict(incoming, message_id="canonical-reply", reply_to="sent-by-test"), [project])
        store.ingest(dict(other_room, message_id="different-chat", reply_to="sent-by-test"), [project])
        messages = {m["id"]: m for m in store.snapshot(project)["messages"]}
        parent = messages["canonical-reply"]["reply_to"]
        self.assertNotEqual(parent, "sent-by-test")
        self.assertEqual(store.send_args(project, "room", parent)["reply_to"], "sent-by-test")
        self.assertEqual(store.send_args(project, "room", "sent-by-test")["reply_to"], "sent-by-test")
        self.assertTrue(messages[parent]["context_only"])
        self.assertEqual(messages[parent]["outbound_task_ids"], ["T-1"])
        self.assertNotIn("context_only", messages["sent-by-test"])
        self.assertNotIn("context_only", messages["canonical-reply"])
        self.assertEqual(messages["canonical-reply"]["reply_to_task_id"], "T-1")
        self.assertNotIn("reply_to_task_id", messages["different-chat"])

    def test_history_respects_chat_and_cutoff(self):
        got = history(
            identity="receiver",
            chat_id="room",
            topic_id="topic",
            until_ms=1500000000000,
        )
        self.assertEqual([m["message_id"] for m in got["messages"]], ["old"])
        with self.assertRaises(LarkError):
            history(
                identity="receiver",
                chat_id="another",
                topic_id="topic",
                until_ms=1500000000000,
            )

    def test_normalize_structured_mentions_and_nested_sdk_event(self):
        got = normalize(
            {
                "event": {
                    "message": {
                        "message_id": "m",
                        "chat_id": "room",
                        "content": "@Name",
                        "mentions": [{"id": {"open_id": "target"}}],
                        "root_id": "r",
                    },
                    "sender": {"sender_id": {"open_id": "author"}},
                }
            },
            "receiver",
        )
        self.assertEqual(
            (got["sender"], got["topic_id"], got["mentions"]),
            ("author", "r", ["target"]),
        )
        self.assertEqual(
            normalize(
                {"message_id": "m", "chat_id": "room", "content": "@Name"}, "receiver"
            )["mentions"],
            [],
        )

    def test_spool_recovers_unacknowledged_entry(self):
        file = self.root / "spool.sqlite"
        Spool(file).put({"message_id": "one"})

        def fail(_):
            raise ConnectionError

        with self.assertRaises(ConnectionError):
            Spool(file).deliver_next(fail)
        observed = []
        self.assertTrue(Spool(file).deliver_next(observed.append))
        self.assertFalse(Spool(file).deliver_next(observed.append))
        self.assertEqual(observed, [{"message_id": "one"}])

    def test_consumer_cli_replay_to_actual_service_and_human_review(self):
        config = {
            "db": str(self.root / "facts.sqlite"),
            "port": 0,
            "projects": {
                "sample": {
                    "title": "Sample project",
                    "identity": "receiver",
                    "chat_id": "room",
                    "mentions": ["target"],
                }
            },
            "tokens": {
                "intake": {"role": "ingress", "projects": ["sample"]},
                "review": {"role": "human", "projects": ["sample"]},
            },
        }
        http = server(config)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        url = "http://127.0.0.1:" + str(http.server_port)
        with urlopen(url + "/", timeout=5) as response:
            document = response.read().decode()
        panes = re.findall(r'<section class="pane" id="([^"]+)"', document)
        self.assertEqual(panes, ["tree-pane", "chat-pane"])
        self.assertIsNone(asset("/ui/../secrets"))
        token = self.root / "token"
        token.write_text("intake")
        raw = [
            {
                "message_id": "one",
                "chat_id": "room",
                "thread_id": "topic",
                "content": "Prepare sample",
            },
            {
                "message_id": "two",
                "chat_id": "room",
                "thread_id": "topic",
                "content": "Please record",
                "mentions": [{"id": "target"}],
            },
        ]
        raw += [raw[-1], dict(raw[-1], chat_id="outside", message_id="ignored")]
        process = subprocess.run(
            [
                sys.executable,
                "-m",
                "daisy_lark.consumer",
                "--identity",
                "receiver",
                "--service",
                url,
                "--spool",
                str(self.root / "incoming.sqlite"),
                "--token-file",
                str(token),
                "--stdin",
            ],
            input="\n".join(map(json.dumps, raw)) + "\n",
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(process.returncode, 0, process.stderr)

        def human(resource, data=None):
            request = Request(
                url + "/api/projects/sample/" + resource,
                data=json.dumps(data).encode() if data else None,
                headers={
                    "Authorization": "Bearer review",
                    "Content-Type": "application/json",
                },
            )
            with urlopen(request, timeout=5) as response:
                return json.load(response)

        snap = human("snapshot")
        self.assertEqual(len(snap["batches"]), 1)
        self.assertEqual([m["message_id"] for m in snap["members"]], ["one", "two"])
        bid = snap["batches"][0]["id"]
        self.assertTrue(
            human("notes", {"kind": "batch", "target_id": bid, "body": "check scope"})[
                "id"
            ]
        )
        rid = snap["runs"][0]["id"]
        # Prepare a committed result through the service's own domain operations.
        store = http.app.store
        claim = store.queue(
            "queue_claim",
            {"project": "sample", "run_id": rid, "owner": "local-test"},
            "tester",
        )
        store.read_session(
            "batch_context",
            {"project": "sample", "batch_id": bid},
            claim["session_token"],
        )
        store.apply_decision(
            {
                "project": "sample",
                "run_id": rid,
                "key": "noop",
                "actions": [],
                "dispositions": [
                    {"message_id": mid, "noop": "scenario verification"}
                    for mid in ("one", "two")
                ],
            },
            claim["session_token"],
        )
        response = human(
            "reruns", {"batch_id": bid, "key": "r", "instruction": "check scope"}
        )
        self.assertEqual(
            human(
                "reruns", {"batch_id": bid, "key": "r", "instruction": "check scope"}
            ),
            response,
        )
        self.assertEqual(len(human("snapshot")["runs"]), 2)
