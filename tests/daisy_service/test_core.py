"""Service contracts exercised with synthetic messages and ephemeral databases."""

import concurrent.futures
import gzip
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from daisy_v2.server import server
from daisy_v2.store import Problem, Store


def config(root):
    return {
        "db": str(Path(root) / "service.db"),
        "port": 0,
        "lease_seconds": 10,
        "projects": {
            "example": {
                "identity": "bot-a",
                "chat_id": "room-a",
                "mentions": ["bot-a"],
                "knowledge": "Group deliveries by cycle.",
                "knowledge_version": "v1",
            },
            "other": {"identity": "bot-b", "chat_id": "room-b", "mentions": ["bot-b"]},
        },
        "tokens": {
            "human-for-test": {"role": "human", "projects": ["example"]},
            "daemon-for-test": {"role": "daemon", "projects": ["example"]},
            "ingress-for-test": {"role": "ingress", "projects": ["example"]},
        },
    }


class DomainTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        c = config(temp.name)
        self.now = [100.0]
        self.s = Store(c["db"], c["projects"], 10, lambda: self.now[0])

    def msg(self, mid, mention=False, topic="topic-a"):
        return self.s.ingest(
            {
                "identity": "bot-a",
                "chat_id": "room-a",
                "message_id": mid,
                "topic_id": topic,
                "text": "Synthetic delivery " + mid,
                "mentions": ["bot-a"] if mention else [],
            },
            ["example"],
        )

    def q(self, name, **a):
        return self.s.queue(name, dict(project="example", **a), "test-daemon")

    def claim(self, rid):
        return self.q("queue_claim", run_id=rid, owner="test-worker")

    def read(self, c):
        return self.s.read_session(
            "batch_context",
            {"project": "example", "batch_id": c["batch_id"]},
            c["session_token"],
        )["messages"]

    def decision(self, c, mid="m2", extra=None):
        return {
            "project": "example",
            "run_id": c["run_id"],
            "key": "commit",
            "actions": [
                {
                    "ref": "a",
                    "kind": "create",
                    "title": "Synthetic delivery",
                    "body": "Recorded request",
                    "sources": [mid],
                }
            ],
            "dispositions": [{"message_id": mid, "actions": ["a"]}]
            + ([{"message_id": extra, "noop": "Acknowledgment"}] if extra else []),
        }

    def test_freeze_dedup_order_and_takeover(self):
        self.msg("m1")
        first = self.msg("m2", True)
        second = self.msg("m3", True)
        self.assertEqual(first, self.msg("m2", True))
        self.msg("m4")
        self.assertEqual(
            [first["run_id"]], [r["run_id"] for r in self.q("queue_list")["items"]]
        )
        c = self.claim(first["run_id"])
        self.assertEqual(["m1", "m2"], [m["id"] for m in self.read(c)])
        dec = self.decision(c, extra="m1")
        receipt = self.s.apply_decision(dec, c["session_token"])
        self.assertEqual(receipt, self.s.apply_decision(dec, c["session_token"]))
        self.assertEqual([], self.q("queue_list")["items"])
        self.now[0] += 11
        c2 = self.claim(first["run_id"])
        with self.assertRaises(Problem):
            self.s.apply_decision(dec, c["session_token"])
        with self.assertRaises(Problem):
            self.q("queue_finish", run_id=first["run_id"], lease_token=c["lease_token"])
        self.assertEqual(
            receipt["receipt"], self.q("dispatch_result", run_id=c["run_id"])["receipt"]
        )
        self.q("queue_finish", run_id=c2["run_id"], lease_token=c2["lease_token"])
        self.assertEqual(second["run_id"], self.q("queue_list")["items"][0]["run_id"])
        self.assertEqual(1, len(self.s.snapshot("example")["events"]))

    def test_concurrent_claim_one_winner(self):
        r = self.msg("m2", True)

        def try_claim(_):
            try:
                return self.claim(r["run_id"])["run_id"]
            except Problem as e:
                return e.code

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(try_claim, range(4)))
        self.assertEqual(1, results.count(r["run_id"]))
        self.assertEqual(3, results.count("not_claimable"))

    def test_pause_between_listing_and_claim_and_drain_an_active_lease(self):
        first = self.msg("m2", True)["run_id"]
        second = self.msg("m3", True, topic="other-topic")["run_id"]
        self.assertEqual(2, len(self.q("queue_list")["items"]))
        c = self.claim(first)
        self.s.dispatcher("example", {"debug_enabled": True})
        paused = self.s.dispatcher("example", {"action": "pause"})
        self.assertTrue(paused["busy"])
        self.assertFalse(paused["can_step"])
        self.assertEqual([], self.q("queue_list")["items"])
        with self.assertRaisesRegex(Problem, "not eligible"):
            self.claim(second)
        with self.assertRaisesRegex(Problem, "finish"):
            self.s.dispatcher("example", {"action": "step", "key": "before-drain"})
        self.q("queue_renew", run_id=first, lease_token=c["lease_token"])
        self.read(c)
        self.s.apply_decision(self.decision(c), c["session_token"])
        # After committing but before confirmation a dead daemon's lease can expire.
        self.now[0] += 11
        self.assertTrue(self.s.dispatcher("example")["busy"])
        self.assertEqual([first], [r["id"] for r in self.q("queue_list")["items"]])
        with self.assertRaises(Problem):
            self.claim(second)
        recovered = self.claim(first)
        self.q("queue_finish", run_id=first, lease_token=recovered["lease_token"])
        self.assertTrue(self.s.dispatcher("example")["can_step"])
        self.assertEqual([], self.q("queue_list")["items"])

    def test_one_step_one_claim_even_with_retries_and_concurrent_operators(self):
        first = self.msg("m2", True)["run_id"]
        second = self.msg("m3", True, topic="other-topic")["run_id"]
        self.s.dispatcher("example", {"debug_enabled": True})
        self.s.dispatcher("example", {"action": "pause"})

        def step(key):
            try:
                self.s.dispatcher("example", {"action": "step", "key": key})
                return key
            except Problem as exc:
                self.assertEqual("not_available", exc.code)
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            keys = list(filter(None, pool.map(step, ["A", "B", "C", "D"])))
        self.assertEqual(1, len(keys))
        self.assertTrue(self.s.dispatcher("example", {"action": "pause"})["busy"])
        self.assertEqual([first], [r["id"] for r in self.q("queue_list")["items"]])
        with self.assertRaises(Problem):
            self.claim(second)
        c = self.claim(first)
        self.assertFalse(self.s.dispatcher("example")["can_step"])
        with self.assertRaises(Problem):
            self.claim(second)
        self.read(c)
        self.s.apply_decision(self.decision(c), c["session_token"])
        self.q("queue_finish", run_id=first, lease_token=c["lease_token"])
        self.assertTrue(self.s.dispatcher("example", {"action": "step", "key": keys[0]})["can_step"])
        self.assertEqual([], self.q("queue_list")["items"])
        self.s.dispatcher("example", {"action": "play"})
        self.assertEqual([second], [r["id"] for r in self.q("queue_list")["items"]])

    def test_progress_is_durable_counts_quick_noop_and_ignores_renewals(self):
        self.assertEqual(0, self.s.dispatcher("example")["revision"])
        rid = self.msg("m2", True)["run_id"]
        c = self.claim(rid)
        before = self.s.dispatcher("example")["revision"]
        self.assertGreater(before, 0)
        self.q("queue_renew", run_id=rid, lease_token=c["lease_token"])
        self.assertEqual(before, self.s.dispatcher("example")["revision"])
        self.read(c)
        self.s.apply_decision({
            "project": "example", "run_id": rid, "key": "noop", "actions": [],
            "dispositions": [{"message_id": "m2", "noop": "Acknowledgment"}],
        }, c["session_token"])
        self.q("queue_finish", run_id=rid, lease_token=c["lease_token"])
        state = self.s.dispatcher("example")
        self.assertGreater(state["revision"], before)
        self.assertFalse(state["busy"])
        self.s = Store(self.s.path, self.s.projects, 10, lambda: self.now[0])
        self.assertEqual(state["revision"], self.s.dispatcher("example")["revision"])
        self.assertEqual(0, self.s.dispatcher("other")["revision"])

    def test_step_failure_and_expiry_release_the_controls(self):
        rid = self.msg("m2", True)["run_id"]
        self.s.dispatcher("example", {"debug_enabled": True})
        self.s.dispatcher("example", {"action": "pause"})
        self.s.dispatcher("example", {"action": "step", "key": "a"})
        c = self.claim(rid)
        self.q("queue_release", run_id=rid, lease_token=c["lease_token"], error="runtime_failure")
        self.assertTrue(self.s.dispatcher("example")["can_step"])
        self.assertEqual([], self.q("queue_list")["items"])
        self.s.dispatcher("example", {"action": "step", "key": "b"})
        stale = self.claim(rid)
        self.now[0] += 11
        self.assertTrue(self.s.dispatcher("example")["can_step"])
        self.assertEqual([], self.q("queue_list")["items"])
        with self.assertRaises(Problem):
            self.q("queue_renew", run_id=rid, lease_token=stale["lease_token"])

    def test_runtime_is_frozen_for_each_claim_and_project_controls_persist(self):
        rid = self.msg("m2", True)["run_id"]
        first = self.q("queue_claim", run_id=rid, owner="worker", product="pi")
        self.assertEqual("pi", first["runtime"])
        self.s.dispatcher("example", {"debug_enabled": True})
        self.s.dispatcher("example", {"runtime": "cursor-cli"})
        self.s.dispatcher("example", {"action": "pause"})
        self.s.dispatcher("example", {"debug_enabled": False})
        self.s = Store(self.s.path, self.s.projects, 10, lambda: self.now[0])
        state = self.s.dispatcher("example")
        self.assertEqual((False, True, "cursor-cli"), (state["debug_enabled"], state["paused"], state["runtime"]))
        self.assertFalse(self.s.dispatcher("other")["paused"])
        self.assertIsNone(self.s.dispatcher("other")["runtime"])
        self.q("queue_release", run_id=rid, lease_token=first["lease_token"])
        self.assertEqual([], self.q("queue_list")["items"])
        self.s.dispatcher("example", {"debug_enabled": True})
        self.s.dispatcher("example", {"action": "step", "key": "after-restart"})
        second = self.q("queue_claim", run_id=rid, owner="worker", product="pi")
        self.assertEqual("cursor-cli", second["runtime"])
        self.assertEqual(["pi", "cursor-cli"],
                         [a["product"] for a in self.s.snapshot("example")["attempts"]])

    def test_entry_reports_are_bounded_and_scoped_to_project_and_daemon(self):
        self.s.dispatcher("example", {"debug_enabled": True})
        entries = ["a" * 32] + ["entry_" + str(n) for n in range(31)]
        for invalid in (None, [], ["pi", "pi"], ["UPPER"], ["-x"], ["x.y"], ["a/b"],
                        ["a b"], ["x\n"], [1], [{}], ["a" * 33], entries + ["extra"]):
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                self.q("queue_list", entries=invalid)
        self.assertEqual([], self.s.dispatcher("example")["entries"])
        self.q("queue_list", entries=entries)
        self.assertEqual(sorted(entries), self.s.dispatcher("example")["entries"])
        self.s.queue("queue_list", {"project": "example", "entries": ["review"]}, "other-daemon")
        self.s.queue("queue_list", {"project": "other", "entries": ["foreign"]}, "test-daemon")
        self.q("queue_list", entries=["primary"])
        self.assertEqual(["primary", "review"], self.s.dispatcher("example")["entries"])
        with self.assertRaises(Problem):
            self.s.dispatcher("example", {"runtime": "foreign"})

    def test_claim_rechecks_entries_before_consuming_step_or_attempt(self):
        rid = self.msg("m2", True)["run_id"]
        self.s.dispatcher("example", {"debug_enabled": True})
        self.s.dispatcher("example", {"action": "pause"})
        self.s.dispatcher("example", {"action": "step", "key": "once"})
        entries = ["primary", "review"]
        self.assertEqual(rid, self.q("queue_list", entries=entries)["items"][0]["run_id"])
        self.s.dispatcher("example", {"runtime": "review"})
        self.assertFalse(self.q("queue_list", entries=["primary"])["items"])
        for args in ({"product": "primary", "entries": ["primary"]}, {"product": "pi"}, {}):
            with self.subTest(args=args), self.assertRaises(Problem) as error:
                self.q("queue_claim", run_id=rid, owner="worker", **args)
            self.assertEqual("not_claimable", error.exception.code)
        for args in ({"product": "primary"}, {"product": "primary", "entries": ["review"]},
                     {"entries": entries}, {"product": "primary", "entries": ["primary", "/bin"]}):
            with self.subTest(args=args), self.assertRaises(Problem) as error:
                self.q("queue_claim", run_id=rid, owner="worker", **args)
            self.assertEqual("invalid_input", error.exception.code)
        self.assertEqual([], self.s.snapshot("example")["attempts"])
        # A cold UI cache cannot prevent a compatible daemon from using the one step.
        self.s = Store(self.s.path, self.s.projects, 10, lambda: self.now[0])
        self.assertEqual([], self.s.dispatcher("example")["entries"])
        claim = self.q("queue_claim", run_id=rid, owner="worker", product="primary", entries=entries)
        self.assertEqual(("review", 1), (claim["runtime"], claim["attempts"]))
        self.s.dispatcher("example", {"runtime": None})
        report = dict(run_id=rid, lease_token=claim["lease_token"], phase="started")
        with self.assertRaises(Problem):
            self.q("queue_attempt", product="primary", **report)
        self.q("queue_attempt", product="review", **report)
        self.q("queue_release", run_id=rid, lease_token=claim["lease_token"])
        self.assertFalse(self.q("queue_list", entries=entries)["items"])
        self.s.dispatcher("example", {"action": "play"})
        second = self.q("queue_claim", run_id=rid, owner="worker", product="primary", entries=entries)
        self.assertEqual("primary", second["runtime"])
        self.assertEqual(["review", "primary"], [a["product"] for a in self.s.snapshot("example")["attempts"]])

    def test_renew_keeps_only_the_active_report_and_expiry_preserves_selection(self):
        rid = self.msg("m2", True)["run_id"]
        entries = ["primary", "review"]
        claim = self.q("queue_claim", run_id=rid, owner="worker", entries=entries, product="primary")
        self.s.queue("queue_list", {"project": "example", "entries": ["idle"]}, "other-daemon")
        self.s.dispatcher("example", {"debug_enabled": True})
        self.s.dispatcher("example", {"runtime": "review"})
        for _ in range(80):
            self.now[0] += 9
            self.q("queue_renew", run_id=rid, lease_token=claim["lease_token"])
        self.assertEqual(entries, self.s.dispatcher("example")["entries"])
        self.now[0] += 31
        state = self.s.dispatcher("example")
        self.assertEqual(([], "review"), (state["entries"], state["runtime"]))
        with self.assertRaises(Problem):
            self.s.dispatcher("example", {"runtime": "primary"})
        self.assertIsNone(self.s.dispatcher("example", {"runtime": None})["runtime"])

    def test_receipt_confirmation_survives_unavailable_entry_while_paused(self):
        self.q("queue_list", entries=["review"])
        self.s.dispatcher("example", {"debug_enabled": True})
        self.s.dispatcher("example", {"runtime": "review"})
        rid = self.msg("m2", True)["run_id"]
        claim = self.q("queue_claim", run_id=rid, owner="worker", entries=["review"], product="review")
        self.read(claim)
        receipt = self.s.apply_decision(self.decision(claim), claim["session_token"])
        self.s.dispatcher("example", {"action": "pause"})
        for args in ({"entries": ["primary"], "product": "primary"}, {}):
            self.now[0] += 11
            opts = {"entries": args["entries"]} if args else {}
            self.assertEqual(rid, self.q("queue_list", **opts)["items"][0]["run_id"])
            recovered = self.q("queue_claim", run_id=rid, owner="worker", **args)
            self.assertIsNone(recovered["runtime"])
            self.assertEqual(receipt["receipt"], self.q("dispatch_result", run_id=rid)["receipt"])
        self.q("queue_finish", run_id=rid, lease_token=recovered["lease_token"])
        snapshot = self.s.snapshot("example")
        self.assertEqual(1, len(snapshot["receipts"]))
        self.assertIsNone(snapshot["attempts"][-1]["session_started"])

    def test_visibility_coverage_and_atomic_conflict(self):
        self.msg("m1")
        r = self.msg("m2", True)
        self.msg("m3")
        c = self.claim(r["run_id"])
        dec = self.decision(c, extra="m1")
        with self.assertRaisesRegex(Problem, "read every"):
            self.s.apply_decision(dec, c["session_token"])
        self.read(c)
        with self.assertRaises(Problem):
            self.s.read_session(
                "message_context",
                {"project": "example", "message_id": "m3"},
                c["session_token"],
            )
        with self.assertRaises(Problem):
            self.s.apply_decision(
                dict(dec, dispositions=dec["dispositions"][:1]), c["session_token"]
            )
        dec["actions"].append(
            {
                "ref": "bad",
                "kind": "follow",
                "task_id": "missing",
                "version": 1,
                "body": "proof",
                "sources": ["m2"],
            }
        )
        dec["dispositions"][0]["actions"].append("bad")
        with self.assertRaises(Problem):
            self.s.apply_decision(dec, c["session_token"])
        self.assertEqual([], self.s.snapshot("example")["tasks"])

    def test_transfer_requires_rerun_and_complete_sources_even_for_legacy_events(self):
        self.msg("m1")
        batch = self.msg("m2", True)
        first = self.claim(batch["run_id"])
        self.read(first)
        decision = self.decision(first)
        create, = decision["actions"]
        create["sources"] = ["m1", "m2"]
        decision["dispositions"] = [dict(message_id=mid, actions=["a"]) for mid in create["sources"]]
        with self.assertRaisesRegex(Problem, "requires a rerun"):
            self.s.apply_decision(dict(decision, actions=[dict(create, supersedes="event")]), first["session_token"])
        original, = self.s.apply_decision(decision, first["session_token"])["receipt"]["actions"]
        with self.s.connection(True) as db:
            # Simulate a pre-fragment ledger. Only the source links record ownership.
            db.execute("DELETE FROM dispatch_fragments")
            db.execute("DELETE FROM dispatch_source_groups")
        rerun = self.s.rerun("example", dict(batch_id=batch["batch_id"], key="move",
                                             instruction="Move the whole request"), "reviewer")
        claim = self.claim(rerun["run_id"])
        self.read(claim)
        child = dict(create, parent_id=original["task_id"], supersedes=original["event_id"], title="Check")
        partial = self.decision(claim, extra="m1")
        partial["actions"] = [dict(child, sources=["m2"])]
        before = self.s.snapshot("example")
        with self.assertRaisesRegex(Problem, "sources differ"):
            self.s.apply_decision(partial, claim["session_token"])
        self.assertEqual(before, self.s.snapshot("example"))
        full = dict(decision, run_id=claim["run_id"], actions=[child])
        moved, = self.s.apply_decision(full, claim["session_token"])["receipt"]["actions"]
        detail = self.s.read_session("task_detail", dict(project="example", task_id=moved["task_id"]),
                                     claim["session_token"])
        self.assertEqual(set(detail["events"][0]["sources"]), {"m1", "m2"})

    def test_rerun_and_human_correction(self):
        self.msg("m1")
        r = self.msg("m2", True)
        c = self.claim(r["run_id"])
        self.read(c)
        decision = self.decision(c)
        decision["actions"][0]["sources"] = ["m1", "m2"]
        decision["dispositions"] = [dict(message_id=mid, actions=["a"]) for mid in ("m1", "m2")]
        rec = self.s.apply_decision(decision, c["session_token"])["receipt"]
        tid = rec["actions"][0]["task_id"]
        event = rec["actions"][0]["event_id"]
        rr = {
            "batch_id": r["batch_id"],
            "key": "request",
            "instruction": "Keep existing decision",
        }
        r2 = self.s.rerun("example", rr, "reviewer")
        self.assertEqual(r2, self.s.rerun("example", rr, "reviewer"))
        self.assertNotEqual(c["run_id"], r2["run_id"])
        c2 = self.claim(r2["run_id"])
        self.read(c2)
        partial = self.decision(c2, extra="m1")
        partial["actions"] = [dict(ref="a", kind="reuse", event_id=event, sources=["m2"])]
        with self.assertRaisesRegex(Problem, "reused event sources differ"):
            self.s.apply_decision(partial, c2["session_token"])
        reused = dict(partial, dispositions=decision["dispositions"], actions=[
            dict(ref="a", kind="reuse", event_id=event, sources=["m1", "m2"])])
        reuse = self.s.apply_decision(reused, c2["session_token"])["receipt"]
        self.assertEqual(reuse["actions"], [dict(ref="a", kind="reuse", event_id=event, task_id=tid)])
        self.assertEqual(1, len(self.s.snapshot("example")["events"]))
        r3 = self.s.rerun("example", dict(rr, key="revise", instruction="Update the earlier judgment"), "reviewer")
        c3 = self.claim(r3["run_id"])
        self.read(c3)
        correction = dict(reused, run_id=r3["run_id"], actions=[dict(
            ref="a", kind="correct", event_id=event, task_id=tid, version=1, sources=["m1", "m2"],
            body="Private revised judgment")])
        corrected = self.s.apply_decision(correction, c3["session_token"])["receipt"]["actions"][0]["event_id"]
        private = self.s.read_session("task_detail", dict(project="example", task_id=tid), c3["session_token"])
        self.assertEqual([(e["id"], e["kind"], e["run_id"], e["body"]) for e in private["events"]],
                         [(event, "create", c["run_id"], decision["actions"][0]["body"]),
                          (corrected, "correct", r3["run_id"], "Private revised judgment")])
        correct = {
            "task_id": tid,
            "event_id": corrected,
            "version": 2,
            "key": "fix",
            "body": "Correct title",
            "title": "Updated",
        }
        one = self.s.human_write("corrections", "example", correct, "reviewer")
        self.assertEqual(
            one, self.s.human_write("corrections", "example", correct, "reviewer")
        )
        self.assertEqual(3, one["version"])
        with self.assertRaises(Problem):
            self.s.human_write(
                "corrections", "example", dict(correct, key="other"), "reviewer"
            )
        snapshot = self.s.snapshot("example")
        self.assertEqual([(e["origin"], e["supersedes"]) for e in snapshot["events"]],
                         [("dispatch", None), ("dispatch", event), ("correction", corrected)])
        self.assertEqual(snapshot["events"][-1]["body"], "Correct title")
        self.assertEqual([(h["version"], h["event_id"]) for h in snapshot["task_history"]],
                         [(1, event), (2, corrected), (3, one["event_id"])])
        self.assertEqual(self.q("dispatch_result", run_id=c["run_id"])["receipt"], rec)
        self.assertNotIn("Private revised judgment", json.dumps(snapshot))

    def test_distinct_ingress_identity_and_history_scope(self):
        projects = {
            "example": {
                "bindings": [
                    {"identity": i, "chat_id": "room-a", "mentions": [i]}
                    for i in ("agent-a", "agent-b")
                ]
            }
        }
        s = Store(self.s.path, projects, clock=lambda: self.now[0])

        def send(i):
            return s.ingest(
                dict(
                    identity=i,
                    chat_id="room-a",
                    message_id="original",
                    text=i,
                    topic_id="t",
                    mentions=[i],
                ),
                ["example"],
            )

        a, b = send("agent-a"), send("agent-b")
        self.assertEqual("original", a["message_id"])
        self.assertNotEqual(a["message_id"], b["message_id"])
        restarted = Store(self.s.path, projects, clock=lambda: self.now[0])
        self.assertEqual(b, send("agent-b"))
        self.assertEqual(
            2,
            len(
                restarted.queue("queue_list", {"project": "example"}, "worker")["items"]
            ),
        )
        c = s.queue(
            "queue_claim",
            dict(project="example", run_id=b["run_id"], owner="worker"),
            "daemon",
        )
        with self.assertRaises(Problem):
            s.read_session(
                "message_context",
                dict(project="example", message_id=a["message_id"]),
                c["session_token"],
            )
        h = s.read_session(
            "message_context",
            dict(project="example", message_id=b["message_id"]),
            c["session_token"],
        )
        self.assertEqual(["agent-b"], [r["text"] for r in h["history"]])

    def test_failed_predecessor_can_resume_same_run_after_restart(self):
        a = self.msg("m2", True)
        b = self.msg("m3", True)
        c = self.claim(a["run_id"])
        self.q(
            "queue_release",
            run_id=c["run_id"],
            lease_token=c["lease_token"],
            terminal=True,
            error="offline",
        )
        self.assertEqual([], self.q("queue_list")["items"])
        self.s = Store(self.s.path, self.s.projects, 10, lambda: self.now[0])
        retry = {
            "run_id": a["run_id"],
            "key": "repair",
            "reason": "Connectivity restored",
        }
        self.assertEqual(
            self.s.retry_failed("example", retry, "human"),
            self.s.retry_failed("example", retry, "human"),
        )
        self.assertEqual(
            [a["run_id"]], [x["run_id"] for x in self.q("queue_list")["items"]]
        )
        c = self.claim(a["run_id"])
        self.read(c)
        self.s.apply_decision(self.decision(c), c["session_token"])
        self.s = Store(self.s.path, self.s.projects, 10, lambda: self.now[0])
        self.assertIsNotNone(self.q("dispatch_result", run_id=c["run_id"])["receipt"])
        self.q("queue_finish", run_id=c["run_id"], lease_token=c["lease_token"])
        self.assertEqual(
            [b["run_id"]], [x["run_id"] for x in self.q("queue_list")["items"]]
        )
        self.assertEqual(1, len(self.s.snapshot("example")["retry_log"]))

    def test_seed_ids_are_project_scoped(self):
        with tempfile.TemporaryDirectory() as root:
            cfg = config(root)
            for p in cfg["projects"].values():
                p["seed_tasks"] = [
                    {"id": "leaf", "parent_id": "root", "title": "Leaf"},
                    {"id": "root", "title": "Root"},
                ]
            s = Store(cfg["db"], cfg["projects"])
            s.human_write(
                "corrections",
                "example",
                dict(
                    task_id="leaf",
                    key="change",
                    body="Update example only",
                    title="Updated",
                    version=1,
                ),
                "reviewer",
            )
            self.assertEqual(
                "Leaf",
                next(x for x in s.snapshot("other")["tasks"] if x["id"] == "leaf")[
                    "title"
                ],
            )

    def test_verified_reply_links_unclassified_root(self):
        self.msg("root", topic=None)
        r = self.s.ingest(
            {
                "identity": "bot-a",
                "chat_id": "room-a",
                "message_id": "reply",
                "topic_id": "T",
                "root_id": "root",
                "text": "Synthetic request",
                "mentions": ["bot-a"],
            },
            ["example"],
        )
        c = self.claim(r["run_id"])
        rows = self.read(c)
        self.assertEqual(["root", "reply"], [m["id"] for m in rows])
        self.assertEqual(["bot-a"], rows[1]["mentions"])
        self.assertEqual("root", rows[1]["root_id"])

    def test_attempt_provenance_survives_takeover_without_raw_output(self):
        rid = self.msg("m2", True)["run_id"]
        # An older daemon that supplies no product metadata can still claim and release.
        first = self.claim(rid)
        self.q(
            "queue_release",
            run_id=rid,
            lease_token=first["lease_token"],
            error="private host stdout",
        )
        self.assertEqual(
            "runtime_failure", self.s.snapshot("example")["runs"][0]["error"]
        )
        second = self.q(
            "queue_claim",
            run_id=rid,
            owner="host-b",
            product="pi",
            skill_version="a" * 64,
        )
        report = dict(run_id=rid, lease_token=second["lease_token"], phase="started")
        self.q("queue_attempt", **report)
        with self.assertRaises(Problem):
            self.q("queue_attempt", **dict(report, session_id="private host stdout"))
        self.now[0] += 11
        third = self.q(
            "queue_claim",
            run_id=rid,
            owner="host-c",
            product="cursor-cli",
            skill_version="2.1",
        )
        with self.assertRaises(Problem):
            self.q("queue_attempt", **dict(report, phase="ended", outcome="failed"))
        ended = dict(
            run_id=rid,
            lease_token=third["lease_token"],
            phase="ended",
            outcome="failed",
            session_id="00000000-0000-4000-8000-000000000001",
            exit_code=1,
        )
        self.assertEqual(
            self.q("queue_attempt", **ended), self.q("queue_attempt", **ended)
        )
        self.q("queue_release", run_id=rid, lease_token=third["lease_token"])
        self.s = Store(self.s.path, self.s.projects, 10, lambda: self.now[0])
        attempts = self.s.snapshot("example")["attempts"]
        self.assertEqual(
            ["released", "lease_expired", "failed"], [r["outcome"] for r in attempts]
        )
        self.assertEqual([None, "pi", "cursor-cli"], [r["product"] for r in attempts])
        self.assertEqual(third["attempt_id"], attempts[-1]["id"])
        self.assertEqual(ended["session_id"], attempts[-1]["session_id"])
        self.assertNotIn("private host stdout", json.dumps(self.s.snapshot("example")))
        self.assertEqual([], self.s.snapshot("other")["attempts"])

    def test_unknown_topic_and_pure_noop(self):
        self.msg("m1", topic=None)
        c = self.claim(self.msg("m2", True, topic=None)["run_id"])
        self.assertEqual(["m2"], [m["id"] for m in self.read(c)])
        dec = dict(
            project="example",
            run_id=c["run_id"],
            key="k",
            actions=[],
            dispositions=[{"message_id": "m2", "noop": "No requested change"}],
        )
        self.s.apply_decision(dec, c["session_token"])
        self.q("queue_finish", run_id=c["run_id"], lease_token=c["lease_token"])


class HttpTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = config(tmp.name)
        cfg["tokens"]["operator-for-test"] = {
            "role": "human", "projects": ["example"], "permissions": ["read", "dispatcher"]
        }
        h = server(cfg)
        self.addCleanup(h.server_close)
        t = threading.Thread(target=h.serve_forever, daemon=True)
        t.start()
        self.addCleanup(h.shutdown)
        self.base = "http://127.0.0.1:" + str(h.server_port)

    def req(self, path, token, body=None):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request) as resp:
            return json.load(resp)

    def daemon(self, name, **args):
        params = {"name": name, "arguments": {"project": "example", **args}}
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        return self.req("/mcp", "daemon-for-test", request)["result"]["structuredContent"]

    def test_entry_reporting_via_mcp_and_debug_visibility(self):
        path, operator = "/api/projects/example/dispatcher", "operator-for-test"
        self.assertEqual("forbidden", self.daemon("queue_list", project="other", entries=["x"])["error"]["code"])
        self.assertEqual("invalid_input", self.daemon("queue_list", entries=["/path"])["error"]["code"])
        entries = ["primary", "review"]
        self.assertEqual([], self.daemon("queue_list", entries=entries)["items"])
        self.assertFalse(self.req(path, operator)["entries"])
        self.assertEqual(entries, self.req(path, operator, {"debug_enabled": True})["entries"])
        self.assertEqual("review", self.req(path, operator, {"runtime": "review"})["runtime"])
        reader = self.req(path, "human-for-test")
        self.assertNotIn("entries", reader)
        self.assertNotIn("runtime", reader)
        for token in ("human-for-test", operator):
            data = self.req("/api/projects/example/snapshot", token)
            self.assertEqual(data["dispatcher"], self.req(path, token))
            self.assertEqual(data["dispatcher"]["revision"], 0)
        message = {"chat_id": "room-a", "identity": "bot-a", "message_id": "test",
                   "text": "Request", "mentions": ["bot-a"]}
        rid = self.req("/api/events", "ingress-for-test", message)["run_id"]
        claim = self.daemon("queue_claim", entries=entries, product="primary", owner="worker", run_id=rid)
        self.assertEqual("review", claim["runtime"])
        self.assertIsNone(self.req(path, operator, {"runtime": None})["runtime"])

    def test_snapshot_gzip_negotiation(self):
        path = "/api/projects/example/snapshot"
        token = "human-for-test"
        self.req("/api/events", "ingress-for-test", {
            "chat_id": "room-a", "identity": "bot-a", "message_id": "large",
            "text": "History " * 1024,
        })
        expected = self.req(path, token)
        for accept, compressed in [
            ("br, gzip", True), ("GZip;q=0.5", True),
            ("gzip;q=0, br", False), ("identity", False),
        ]:
            with self.subTest(accept=accept):
                request = urllib.request.Request(self.base + path, headers={
                    "Authorization": "Bearer " + token, "Accept-Encoding": accept,
                })
                with urllib.request.urlopen(request) as resp:
                    self.assertEqual(resp.headers["Vary"], "Accept-Encoding")
                    self.assertEqual(resp.headers["Cache-Control"], "no-store")
                    self.assertEqual(resp.headers["Content-Encoding"], "gzip" if compressed else None)
                    body = resp.read()
                    self.assertEqual(len(body), int(resp.headers["Content-Length"]))
                    self.assertEqual(json.loads(gzip.decompress(body) if compressed else body), expected)

    def test_dispatcher_settings_require_human_project_permission_and_debug(self):
        path = "/api/projects/example/dispatcher"
        reader, operator = "human-for-test", "operator-for-test"
        self.assertFalse(self.req(path, reader)["can_write"])
        self.assertTrue(self.req(path, operator)["can_write"])
        for route, token, body, status in [
            (path, reader, {"debug_enabled": True}, 403),
            (path, "daemon-for-test", None, 403),
            ("/api/projects/other/dispatcher", operator, {"debug_enabled": True}, 403),
            (path, operator, {"runtime": "pi"}, 409),
            (path, operator, {"action": "pause"}, 409),
            (path, operator, {"debug_enabled": 1}, 400),
        ]:
            with self.assertRaises(urllib.error.HTTPError) as err:
                self.req(route, token, body)
            self.assertEqual(status, err.exception.code)
            err.exception.close()
        self.req(path, operator, {"debug_enabled": True})
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.req(path, operator, {"runtime": "arbitrary-command"})
        self.assertEqual(400, err.exception.code)
        err.exception.close()
        # A legacy daemon still advertises its two supported built-in products.
        self.daemon("queue_list")
        self.assertEqual("cursor-cli", self.req(path, operator, {"runtime": "cursor-cli"})["runtime"])
        self.assertTrue(self.req(path, operator, {"action": "pause"})["paused"])
        self.assertFalse(self.req(path, operator)["can_step"])

    def test_mcp_and_separate_authority(self):
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.req("/api/projects/other/snapshot", "human-for-test")
        self.assertEqual(403, err.exception.code)
        err.exception.close()
        listed = self.req(
            "/mcp",
            "daemon-for-test",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )["result"]["tools"]
        self.assertIn("queue_claim", [t["name"] for t in listed])
        self.assertNotIn("apply_decision", [t["name"] for t in listed])
        msg = {
            "chat_id": "room-a",
            "identity": "bot-a",
            "message_id": "m",
            "sender": "u",
            "text": "x",
            "mentions": ["bot-a"],
        }
        self.assertIsNotNone(
            self.req("/api/events", "ingress-for-test", msg)["batch_id"]
        )
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.req("/api/events", "human-for-test", msg)
        err.exception.close()


if __name__ == "__main__":
    unittest.main()
