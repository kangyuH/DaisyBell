"""Only a sent, task-linked platform message is context-only for new dispatches."""

import tempfile
import unittest
from pathlib import Path

from daisy_v2.store import Problem, Store


class OutboundContextTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "test.db", {
            "demo": {
                "bindings": [
                    dict(identity="bot", chat_id="room", mentions=["target"]),
                    dict(identity="other", chat_id="elsewhere"),
                ],
                "seed_tasks": [dict(id=k, title=k) for k in ("A", "B")],
            },
            "alt": dict(identity="bot", chat_id="away", seed_tasks=[dict(id="C", title="C")]),
        })

    def send(self, mid, *, status="sent", task="A", chat="room", identity="bot", project="demo"):
        with self.store.connection(True) as db:
            key = mid + (task or "")
            db.execute("""INSERT INTO lark_outbox
                       (project,request_key,fingerprint,actor,identity,chat_id,status,message_id)
                       VALUES (?,?, 'test', 'sample', ?,?,?,?)""", (project, key, identity, chat, status, mid))
            if task:
                db.execute("INSERT INTO lark_outbox_tasks VALUES (?,?,?)", (project, key, task))

    def ingest(self, mid, **kw):
        msg = dict(identity="bot", chat_id="room", topic_id="thread", text="same text", message_id=mid)
        return self.store.ingest(dict(msg, **kw), ["demo"])

    def claim(self, batch):
        self.bid, self.rid = batch["batch_id"], batch["run_id"]
        self.token = self.store.queue("queue_claim", dict(
            project="demo", run_id=self.rid, owner="test"), "worker")["session_token"]
        return self.read("batch_context")["messages"]

    def read(self, tool, **kw):
        return self.store.read_session(tool, dict(project="demo", **kw), self.token)

    def commit(self, actions, dispositions):
        return self.store.apply_decision(dict(
            project="demo", run_id=self.rid, key="commit", actions=actions, dispositions=dispositions,
        ), self.token)["receipt"]

    def test_scoped_echo_visible_direct_reply_only_advances_once(self):
        self.send("out")
        self.ingest("out", identity="other", chat_id="elsewhere")
        mid = self.ingest("out")["message_id"]
        self.assertNotEqual(mid, "out")
        echo, reply = self.claim(self.ingest("user", reply_to="out", mentions=["target"]))
        self.assertEqual(echo["outbound_task_ids"], ["A"])
        self.assertTrue(echo["context_only"])
        self.assertEqual(self.read("message_context", message_id=mid)["message"], echo)
        self.assertEqual(reply["reply_to_task_id"], "A")
        self.assertNotIn("context_only", reply)
        self.assertNotIn("context_only", self.store.snapshot("demo")["messages"][0])

        action = dict(kind="follow", ref="a", task_id="A", version=1, body="new request", sources=["user"])
        dispositions = [dict(message_id=mid, noop="already sent"), dict(message_id="user", actions=["a"])]
        for source in (mid, dict(message_id=mid, mode="extract", text="same")):
            with self.assertRaisesRegex(Problem, "context_only"):
                self.commit([dict(action, sources=[source, "user"])],
                            [dict(message_id=mid, actions=["a"]), dispositions[1]])
        self.assertFalse(self.store.snapshot("demo")["events"])
        receipt = self.commit([action], dispositions)
        self.assertEqual(self.commit([action], dispositions), receipt)
        snap = self.store.snapshot("demo")
        self.assertEqual([s["message_id"] for s in snap["sources"]], ["user"])
        self.assertEqual({t["id"]: t["version"] for t in snap["tasks"]}, {"A": 2, "B": 1})

    def test_recheck_at_commit_and_keep_coverage_for_echo_alone(self):
        self.send("out", status="unknown")
        echo, = self.claim(self.ingest("out", mentions=["target"]))
        self.assertNotIn("context_only", echo)
        with self.store.connection(True) as db:
            db.execute("UPDATE lark_outbox SET status='sent'")
        for action in (dict(kind="create", title="duplicate"), dict(kind="follow", task_id="B", version=1)):
            with self.assertRaisesRegex(Problem, "context_only"):
                self.commit([dict(action, ref="a", body="duplicate", sources=["out"])],
                            [dict(message_id="out", actions=["a"])])
        with self.assertRaisesRegex(Problem, "disposition"):
            self.commit([], [])
        self.commit([], [dict(message_id="out", noop="previously sent")])
        snap = self.store.snapshot("demo")
        self.assertFalse(snap["events"])
        self.assertEqual([t["version"] for t in snap["tasks"]], [1, 1])

    def test_match_requires_exact_scope_and_link_not_text_or_sender(self):
        for mid, metadata in {
            "unlinked": dict(task=None), "unknown": dict(status="unknown"),
            "other-chat": dict(chat="elsewhere"), "other-identity": dict(identity="other"),
            "other-project": dict(project="alt", task="C"),
        }.items():
            self.send(mid, **metadata)
            self.ingest(mid, sender="robot")
        self.send("shared")
        self.send("shared", task="B")
        self.ingest("shared")
        rows = self.claim(self.ingest("human", mentions=["target"], reply_to="shared"))
        self.assertEqual([r["id"] for r in rows if r.get("context_only")], ["shared"])
        self.assertEqual(rows[-2]["outbound_task_ids"], ["A", "B"])
        self.assertNotIn("reply_to_task_id", rows[-1])
        sources = [r["id"] for r in rows if r["id"] != "shared"]
        self.commit([dict(ref="a", kind="follow", task_id="A", version=1, body="new", sources=sources)],
                    [dict(message_id=m, actions=["a"]) for m in sources] +
                    [dict(message_id="shared", noop="already registered")])

    def test_rerun_reuses_original_evidence_but_cannot_add_an_echo(self):
        self.ingest("echo")
        self.claim(self.ingest("user", mentions=["target"]))
        dispositions = [dict(message_id="echo", noop="outbound"), dict(message_id="user", actions=["a"])]
        action = dict(kind="follow", ref="a", task_id="A", version=1, body="request", sources=["user"])
        event = self.commit([action], dispositions)["actions"][0]["event_id"]
        self.send("echo")
        self.send("user")  # Simulate a historical dispatch before the outbound association was visible.
        self.claim(self.store.rerun("demo", dict(batch_id=self.bid, key="again", instruction="review"), "editor"))
        with self.assertRaisesRegex(Problem, "context_only"):
            self.commit([dict(action, kind="correct", version=2, event_id=event, sources=["user", "echo"])],
                        [dict(message_id="echo", actions=["a"]), dispositions[1]])
        self.commit([dict(kind="reuse", event_id=event, sources=["user"], ref="a")], dispositions)
        self.assertEqual(len(self.store.snapshot("demo")["events"]), 1)

    def test_mixed_actions_roll_back_together_and_keep_new_message_splits(self):
        echoes = ["out", "again"]
        for mid in echoes:
            self.send(mid)
            self.ingest(mid)
        rows = self.claim(self.ingest("user", mentions=["target"], text="read, check, report"))
        self.assertEqual([m["id"] for m in rows if m.get("context_only")], echoes)
        actions = [dict(ref=str(i), kind="create", title=text, body=text,
                        sources=[dict(message_id="user", mode="extract", text=text)])
                   for i, text in enumerate(("read", "check", "report"))]
        user = dict(message_id="user", actions=["0", "1", "2"])
        duplicate = dict(ref="bad", kind="follow", task_id="A", version=1, body="duplicate", sources=echoes)
        with self.assertRaisesRegex(Problem, "context_only"):
            self.commit([*actions, duplicate], [user] + [dict(message_id=m, actions=["bad"]) for m in echoes])
        snap = self.store.snapshot("demo")
        self.assertEqual(len(snap["tasks"]), 2)
        self.assertFalse(snap["events"] or snap["receipts"])
        self.commit(actions, [user] + [dict(message_id=m, noop="already sent") for m in echoes])
        snap = self.store.snapshot("demo")
        self.assertEqual(len(snap["events"]), 3)
        self.assertEqual([s["message_id"] for s in snap["sources"]], ["user"] * 3)

    def test_late_page_requires_read_and_is_checked_at_commit(self):
        ids = [f"m{i}" for i in range(501)]
        for mid in ids[:-1]:
            self.ingest(mid)
        self.send(ids[-1])
        self.claim(self.ingest(ids[-1], mentions=["target"]))
        last = self.read("batch_context", offset=500, limit=1)
        self.assertTrue(last["messages"][0]["context_only"])
        action = dict(ref="a", kind="follow", task_id="A", version=1, body="new", sources=ids)
        dispositions = [dict(message_id=m, actions=["a"]) for m in ids]
        with self.assertRaisesRegex(Problem, "read every page"):
            self.commit([action], dispositions)
        self.assertEqual(self.read("batch_context", limit=500)["next_offset"], 500)
        with self.assertRaisesRegex(Problem, "context_only"):
            self.commit([action], dispositions)
        self.assertFalse(self.store.snapshot("demo")["receipts"])

    def test_historical_transfer_retains_linked_sources_exactly(self):
        self.ingest("old")
        self.claim(self.ingest("request", mentions=["target"]))
        dispositions = [dict(message_id=m, actions=["a"]) for m in ("old", "request")]
        action = dict(kind="follow", ref="a", task_id="A", version=1, body="move", sources=["old", "request"])
        receipt = self.commit([action], dispositions)
        self.send("old")
        self.assertEqual(self.commit([action], dispositions), receipt)
        self.claim(self.store.rerun("demo", dict(batch_id=self.bid, key="move", instruction="move"), "editor"))
        transfer = dict(kind="create", ref="a", title="subtask", body="move", parent_id="A",
                        supersedes=receipt["actions"][0]["event_id"], sources=["old", "request"])
        with self.assertRaisesRegex(Problem, "sources differ"):
            self.commit([dict(transfer, sources=["old"])], [dispositions[0], dict(message_id="request", noop="unused")])
        self.commit([transfer], dispositions)
        self.assertEqual(len(self.store.snapshot("demo")["events"]), 2)
