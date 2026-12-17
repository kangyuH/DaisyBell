"""Source claims, correction history and isolation use only synthetic conversations."""

import tempfile
import unittest
from pathlib import Path

from daisy_v2 import developer
from daisy_v2.store import Problem, Store


def extract(text, **extra):
    return dict(message_id="m", mode="extract", text=text, **extra)


def rewrite(text, quote="A、B明天交", group="due"):
    return dict(message_id="m", mode="rewrite", original=quote, text=text, group=group)


def follow(task, *sources, **extra):
    return dict(kind="follow", task_id=task, version=1, body="private reasoning",
                ref=task, sources=list(sources), **extra)


class FragmentTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.projects = {"demo": dict(identity="robot", chat_id="room", mentions=["robot"],
                                      seed_tasks=[dict(id=k, title=k) for k in "ABC"])}
        self.s = Store(Path(temp.name) / "ledger.db", self.projects)
        self.message = "🧾A、B明天交，C再核对，再核对。"
        batch = self.s.ingest(dict(identity="robot", chat_id="room", mentions=["robot"],
                                   message_id="m", text=self.message), ["demo"])
        self.bid = batch["batch_id"]
        self.claim(batch["run_id"])

    def claim(self, rid):
        claim = self.s.queue("queue_claim", dict(project="demo", run_id=rid, owner="worker"), "test")
        self.rid, self.token = rid, claim["session_token"]
        self.s.read_session("batch_context", {"project": "demo"}, self.token)

    def rerun(self):
        rr = self.s.rerun("demo", dict(batch_id=self.bid, key=self.rid, instruction="Check ownership"), "reviewer")
        self.claim(rr["run_id"])

    def commit(self, *actions):
        data = dict(project="demo", run_id=self.rid, key="submit", actions=list(actions),
                    dispositions=[dict(message_id="m", actions=[a["ref"] for a in actions])])
        return self.s.apply_decision(data, self.token)["receipt"]

    def snapshot(self):
        return self.s.snapshot("demo")

    def test_unicode_mixed_group_source_order_and_receipt_replay(self):
        decision = (follow("A", rewrite("A明天交")), follow("B", rewrite("B明天交")),
                    follow("C", extract("再核对", start=self.message.rindex("再核对")), extract("C再核对")))
        receipt = self.commit(*decision)
        self.assertEqual(self.commit(*decision), receipt)
        snap = self.snapshot()
        self.assertEqual(3, len(snap["sources"]))
        self.assertEqual(3, len(snap["events"]))
        self.assertNotIn("private reasoning", str(snap))
        a, b, _, _ = snap["fragments"]
        self.assertEqual((1, 7, "rewrite", "extract"), (a["start"], a["end"], a["mode"], b["mode"]))
        self.assertEqual(a["group_id"], b["group_id"])
        self.assertEqual("B明天交", self.message[b["original_start"]:b["original_end"]])
        detail = developer.call(self.s, "task_detail", dict(project="demo", task_id="C"), "reviewer")
        self.assertEqual("C再核对\n再核对", detail["events"][0]["body"])
        self.assertEqual(1, len(detail["events"][0]["messages"]))
        self.s = Store(self.s.path, self.projects)
        self.assertEqual(snap["fragments"], self.snapshot()["fragments"])
        with self.s.connection() as db:
            self.assertEqual([], db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(1, db.execute("SELECT count(rewritten) FROM dispatch_fragments").fetchone()[0])

    def test_conflicts_rollback_even_for_legacy_ids(self):
        for actions in (
            [follow("A", "m"), follow("B", "m")],
            [follow("A", "m"), follow("B", extract("明天交"))],
            [follow("A", extract("B明天")), follow("B", extract("明天交"))],
            [follow("A", extract("再核对"))],
            [follow("A", extract("明天交", start=True))],
            [follow("A", extract("A明天交"))],
            [follow("A", extract(""))],
            [follow("A", extract("A", start=-1))],
            [follow("A", dict(mode="original", message_id="m", text="fabricated"))],
            [follow("A", rewrite("A明天交"))],
            [follow("A", rewrite("A明天交")), follow("B", rewrite("B明天交", "B明天"))],
            [follow("A", rewrite("A")), follow("B", rewrite("B明天交"))],
            [follow("A", rewrite(self.message)), follow("B", rewrite("B明天交"))],
            [follow("A", rewrite("A明天交")), follow("B", rewrite("A明天交"))],
            [follow("A", rewrite("A明天交")), follow("B", rewrite("B明天交")),
             follow("C", extract("明天交"))],
            [follow("A", rewrite("A明天交")), dict(follow("A", rewrite("B明天交")), ref="other")],
        ):
            with self.subTest(actions=actions), self.assertRaises(Problem):
                self.commit(*actions)
            snap = self.snapshot()
            self.assertFalse(snap["events"] or snap["fragments"] or snap["receipts"])
            self.assertEqual({1}, {t["version"] for t in snap["tasks"]})
        self.commit(follow("A", extract("A、")), follow("B", extract("B明天交")))

    def test_group_rerun_reassignment_and_history(self):
        receipt = self.commit(follow("A", rewrite("A明天交")), follow("B", rewrite("B明天交")))
        a, b = [item["event_id"] for item in receipt["actions"]]
        self.rerun()
        reuse = dict(ref="a", kind="reuse", event_id=a, sources=["m"])
        with self.assertRaisesRegex(Problem, "only once"):
            self.commit(reuse, dict(reuse, ref="b"))
        with self.assertRaisesRegex(Problem, "only once"):
            self.commit(reuse, dict(follow("C", "m"), kind="correct", event_id=a))
        with self.assertRaisesRegex(Problem, "overlapping"):
            self.commit(follow("C", extract("明天交")))
        self.commit(reuse, dict(reuse, ref="b", event_id=b))
        self.assertEqual(2, len(self.snapshot()["fragments"]))
        self.rerun()
        self.commit(dict(follow("A", rewrite("A明天交")), kind="correct", event_id=a, version=2),
                    dict(follow("B", rewrite("B明天交")), kind="correct", event_id=b, version=2))
        snap = self.snapshot()
        self.assertEqual(2, len({f["group_id"] for f in snap["fragments"]}))
        a2 = snap["events"][-2]["id"]
        move = dict(task_id="C", version=1, event_id=a2, key="move", body="Change owner")
        for invalid in (dict(move, task_id="B", version=3), dict(move, sources=[])):
            with self.assertRaises(Problem):
                self.s.human_write("corrections", "demo", invalid, "editor")
        self.s.human_write("corrections", "demo", move, "editor")
        snap = self.snapshot()
        self.assertEqual(snap["fragments"][-3]["group_id"], snap["fragments"][-1]["group_id"])
        self.assertEqual("A明天交", snap["fragments"][-1]["text"])
        self.assertEqual(5, len(snap["events"]))

    def test_transfer_keeps_shared_group_and_exact_excerpts(self):
        original = self.commit(follow("A", rewrite("A明天交"), extract("再核对", start=self.message.rindex("再核对"))),
                               follow("B", rewrite("B明天交")))
        a, b = [item["event_id"] for item in original["actions"]]
        self.rerun()
        move = dict(kind="create", ref="child", parent_id="A", supersedes=a,
                    title="Review", body="Check again", sources=["m"])
        keep = dict(kind="reuse", ref="keep", event_id=b, sources=["m"])
        before = self.snapshot()
        for actions, reason in (
            ([dict(move, parent_id="B")], "parent_id"),
            ([dict(move, parent_ref="keep")], "parent_ref"),
            ([dict(move, event_id=b)], "event_id"),
            ([dict(follow("C", "m"), supersedes=a)], "requires create"),
            ([dict(move, sources=[extract("A")])], "unique message IDs"),
            ([dict(move, sources=["m", "m"])], "unique message IDs"),
            ([move, dict(keep, event_id=a)], "only once"),
            ([move, keep, follow("C", extract("明天交"))], "overlapping"),
        ):
            with self.subTest(actions=actions), self.assertRaisesRegex(Problem, reason):
                self.commit(*actions)
            self.assertEqual(before, self.snapshot())

        receipt = self.commit(move, keep)
        child, reused = receipt["actions"]
        self.assertEqual(reused["event_id"], b)
        parts = self.snapshot()["fragments"]
        inherited = [part for part in parts if part["event_id"] == child["event_id"]]
        self.assertEqual(inherited, [dict(part, event_id=child["event_id"])
                                     for part in before["fragments"] if part["event_id"] == a])
        self.assertEqual(len(inherited), 2)
        self.rerun()
        with self.assertRaisesRegex(Problem, "already superseded"):
            self.commit(move, keep)
        with self.assertRaisesRegex(Problem, "overlapping"):
            self.commit(follow("C", "m"))

    def test_legacy_whole_message_ownership_and_work_evidence(self):
        receipt = self.commit(follow("A", "m"))
        eid = receipt["actions"][0]["event_id"]
        with self.s.connection(True) as db:
            # Simulate a V3 ledger written before fragments were introduced.
            db.execute("DROP TABLE dispatch_fragments")
            db.execute("DROP TABLE dispatch_source_groups")
        self.s = Store(self.s.path, self.projects)
        self.assertEqual([], self.snapshot()["fragments"])
        self.rerun()
        with self.assertRaisesRegex(Problem, "overlapping"):
            self.commit(follow("B", extract("明天交")))
        developer.call(self.s, "append_task_event", dict(project="demo", task_id="C",
                       source_agent="test", session_id="test", request_key="work", kind="progress",
                       body="Checked", evidence=[dict(kind="message", ref="m")]), "reviewer")
        self.commit(follow("B", extract("B明天交")),
                    dict(follow("A", extract("A")), kind="correct", event_id=eid, version=2))
        self.assertEqual(2, len(self.snapshot()["fragments"]))

    def test_legacy_correction_preserves_active_claim(self):
        receipt = self.commit(follow("A", "m"))
        eid = receipt["actions"][0]["event_id"]
        with self.s.connection(True) as db:
            db.execute("DELETE FROM dispatch_fragments")
            db.execute("DELETE FROM dispatch_source_groups")
        for target in ("B", "C"):
            moved = self.s.human_write("corrections", "demo",
                dict(task_id=target, version=1, key=target, body="Move", event_id=eid, sources=["m"]), "editor")
            eid = moved["event_id"]
        self.rerun()
        detail = self.s.read_session("task_detail", dict(project="demo", task_id="A"), self.token)
        self.assertIsNotNone(detail["events"][0]["superseded_by"])
        with self.assertRaisesRegex(Problem, "overlapping"):
            self.commit(dict(follow("A", extract("A")), version=2))
