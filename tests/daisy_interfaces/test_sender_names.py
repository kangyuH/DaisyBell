"""Exercise post-commit name resolution with isolated bot profiles and a local ledger."""
from collections import Counter
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from daisy_v2.server import Application
from daisy_v2.store import Problem


class SenderNameTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = {
            "db": str(root / "ledger.sqlite3"),
            "projects": {
                "one": {"identity": "primary", "chat_id": "room-a", "mentions": ["bot"]},
                "two": {"identity": "secondary", "chat_id": "room-b"},
            },
            "tokens": {},
        }
        platform = root / "platform.json"
        platform.write_text(json.dumps({
            "executable": "/send-only",
            "identities": {
                "primary": {"chats": ["room-a"], "members_executable": "/first", "profile": "first"},
                "secondary": {"chats": ["room-b"], "members_executable": "/second", "profile": "second"},
            },
        }))
        self.enterContext(patch.dict("os.environ", {"DAISY_LARK_CONFIG": str(platform)}))
        self.app = Application(self.cfg)
        self.ingress = {"role": "ingress", "projects": ["one", "two"]}
        self.reader = {"role": "human", "projects": ["one", "two"]}

    def post(self, mid, sender, identity="primary", chat="room-a"):
        return self.app.api("POST", ["events"], self.ingress, {
            "identity": identity, "chat_id": chat, "message_id": mid, "sender": sender,
            "text": "Example", "mentions": ["bot"],
        })

    def names(self, project):
        return self.app.api("GET", ["projects", project, "display-names"], self.reader, {})["entries"]

    def idle(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.app.sender_names.lock:
                if not self.app.sender_names.pending:
                    return
            time.sleep(.005)
        self.fail("Lookup did not finish")

    @staticmethod
    def response(chat, users, bots=()):
        return subprocess.CompletedProcess([], 0, json.dumps({
            "ok": True, "data": {"chat_id": chat, "users": users, "bots": list(bots), "has_more": False},
        }).encode())

    def test_routes_coalesce_and_persist_without_delaying_receipts(self):
        entered, release = threading.Event(), threading.Event()
        calls = Counter()

        def run(args, **kwargs):
            profile = args[args.index("--profile") + 1]
            chat = args[args.index("--chat-id") + 1]
            calls[args[0], profile, chat] += 1
            if profile == "first":
                entered.set()
                if not release.wait(4):
                    raise RuntimeError("Ingress blocked on membership")
                return self.response(chat, [{"member_id": "same", "name": "Alpha"},
                                            {"member_id": "unused", "name": "Other"}],
                                     [{"app_id": "app", "name": "Helper"}])
            return self.response(chat, [{"member_id": "same", "name": "Beta"}])

        with patch("daisy_lark.gateway.subprocess.run", side_effect=run):
            try:
                receipt = self.post("a1", "same")
                self.assertTrue(receipt["run_id"])
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.names("one"), [])
                self.assertEqual(self.app.store.snapshot("one")["messages"][0]["sender"], "same")
                self.post("a2", "app")
                self.post("a1", "forged-duplicate")
                self.post("b1", "same", "secondary", "room-b")
                before = self.app.store.dispatcher("one")["revision"]
            finally:
                release.set()
            self.idle()
            self.assertGreater(self.app.store.dispatcher("one")["revision"], before)
            first = self.names("one")
            self.assertEqual({x["id"]: x["name"] for x in first}, {"same": "Alpha", "app": "Helper"})
            self.assertEqual(self.app.store.snapshot("one")["display_names"], first)
            self.assertEqual(self.names("two")[0]["name"], "Beta")
            self.app = Application(self.cfg)
            self.post("a3", "same")
            self.post("a1", "forged-duplicate")
            self.idle()
            self.assertEqual(self.names("one"), first)
        self.assertEqual(calls, {("/first", "first", "room-a"): 1, ("/second", "second", "room-b"): 1})

    def test_failed_lookup_does_not_stop_another_project_or_repeat_at_idle(self):
        calls = Counter()

        def run(args, **kwargs):
            chat = args[args.index("--chat-id") + 1]
            calls[chat] += 1
            if chat == "room-a":
                raise subprocess.TimeoutExpired(args, 60)
            return self.response(chat, [{"member_id": "s", "name": "Sender"}])

        with patch("daisy_lark.gateway.subprocess.run", side_effect=run):
            with self.assertLogs(level="WARNING"):
                self.assertTrue(self.post("a1", "s")["run_id"])
                self.idle()
            self.post("a2", "s")
            self.post("b1", "s", "secondary", "room-b")
            self.idle()
        self.assertEqual(calls, {"room-a": 1, "room-b": 1})
        self.assertEqual(self.names("one"), [])
        self.assertEqual(self.names("two")[0]["name"], "Sender")
        self.assertEqual(len(self.app.store.snapshot("one")["messages"]), 2)

    def test_unknown_sender_only_retries_on_a_later_event_and_reads_are_scoped(self):
        with patch("daisy_lark.gateway.subprocess.run", return_value=self.response("room-a", [])) as cli:
            self.post("a1", "")
            self.assertEqual(cli.call_count, 0)
            self.post("a2", "stranger")
            self.idle()
            self.post("a3", "stranger")
            self.idle()
            self.assertEqual(cli.call_count, 1)
            self.assertEqual(self.names("one"), [])
            self.app.sender_names.misses.clear()  # Expire the event-driven cooldown.
            self.assertEqual(cli.call_count, 1)
            cli.return_value = self.response("room-a", [{"member_id": "stranger", "name": "New user"}])
            self.post("a4", "stranger")
            self.idle()
            self.assertEqual(cli.call_count, 2)
            self.assertEqual(self.names("one")[0]["name"], "New user")
        for auth in ({"role": "human", "projects": ["two"]},
                     {"role": "human", "projects": ["one"], "permissions": []}, self.ingress):
            with self.assertRaises(Problem) as caught:
                self.app.api("GET", ["projects", "one", "display-names"], auth, {})
            self.assertEqual(caught.exception.status, 403)

    def test_rejects_wrong_chat_and_incomplete_rosters(self):
        for data in ({"chat_id": "room-b"}, {"chat_id": "room-a", "has_more": True},
                     {"chat_id": "room-a", "truncations": ["users"]}):
            data.update(users=[{"member_id": "stranger", "name": "Wrong"}], bots=[])
            self.app = Application(self.cfg)
            with patch("daisy_lark.gateway.subprocess.run",
                       return_value=subprocess.CompletedProcess([], 0, json.dumps({"ok": True, "data": data}))):
                with self.assertLogs(level="WARNING"):
                    self.post("a1", "stranger")
                    self.idle()
            self.assertEqual(self.names("one"), [])
