"""Same-thread continuity stays within the original-message read and version boundaries."""
import tempfile
import unittest

from tests.test_dispatcher_v2_store import action, acted, init, msg, noop, read


class ContinuityTests(unittest.TestCase):
    def test_candidate_links_come_only_from_visible_charged_same_thread_sources(self):
        rows = [{**msg("old", True), "text":"Assess Platform X in March."}, msg("other-thread", True, thread="other", reply="old"),
                {**msg("other-chat", True), "chat_id":"elsewhere"},
                msg("other-platform", platform="elsewhere"), msg("foreign-tenant", scope="elsewhere"),
                msg("ack", True), {**msg("new", True, reply="old"), "text":"Separately assess Platform Z in March."}, msg("future", True),
                msg("unknown-identity", True, thread=None)]
        with tempfile.TemporaryDirectory() as folder:
            s = init(folder, rows)
            first = s.claim("old","one")
            read(first)
            result = first.apply_decision("first", [
                action("x","create",["m1"],parent_id="month",title="Platform X assessment"),
                action("y","follow",["m1"],task_id="process",expected_version=1)], [acted("m1","x","y")])
            first_id = result["actions"][0]["task_id"]
            for ori,mid in (("other-thread","m2"),("other-chat","m3"),("ack","m6")):
                bound=s.claim(ori,ori)
                read(bound)
                if ori == "other-thread":
                    self.assertNotIn("prior_dispatch",bound.message_context(mid)["reply"])
                bound.apply_decision("ack",[],[noop(mid)])
            new=s.claim("new","new")
            read(new)
            # Explicit same-thread replies share the same source attribution and read budget.
            for limit in (0,25,True):
                with self.assertRaisesRegex(ValueError,"1..24"):
                    new.message_context("m7",limit=limit)
            ctx=new.message_context("m7",limit=1)
            self.assertEqual(first_id,ctx["reply"]["prior_dispatch"]["targets"][0]["task_id"])
            self.assertEqual(["m6"],[r["message_id"] for r in ctx["history"]])
            self.assertEqual("noop",ctx["history"][0]["prior_dispatch"]["outcome"])
            self.assertEqual(46,ctx["remaining_budget"])  # history + separate explicit reply
            # A later unrelated delivery remains free to choose a different task.
            changed = new.apply_decision("r",[action("z","create",["m7"],parent_id="month",
                                                   title="Platform Z assessment")],[acted("m7","z")])
            new_id = changed["actions"][0]["task_id"]
            self.assertNotEqual(first_id,new_id)
            later=s.claim("future","future")
            read(later)
            ctx=later.message_context("m8",limit=24)
            self.assertEqual(["m7","m6","m1"],[r["message_id"] for r in ctx["history"]])
            self.assertEqual(45,ctx["remaining_budget"])
            prior=ctx["history"][-1]
            self.assertEqual(0,prior["visible_pos"])
            self.assertEqual(0,prior["prior_dispatch"]["disposed_at_visible_pos"])
            links=prior["prior_dispatch"]["targets"]
            self.assertEqual([first_id,"process"],[l["task_id"] for l in links])
            self.assertEqual(["root","month"],[t["task_id"] for t in links[0]["ancestors"]])
            self.assertEqual(["project","month"],[t["title"] for t in links[0]["ancestors"]])
            self.assertEqual([a["event_id"] for a in result["actions"]],[l["event_id"] for l in links])
            self.assertEqual(new_id,ctx["history"][0]["prior_dispatch"]["targets"][0]["task_id"])
            later.apply_decision("skip",[],[noop("m8")])
            unknown=s.claim("unknown-identity","no-thread")
            self.assertEqual([],unknown.message_context("m9")["history"])
            # Even reading a completed older session cannot reveal later messages or newer receipts.
            self.assertEqual([],first.message_context("m1")["history"])

    def test_compact_preview_keeps_full_lookup_and_history_budget(self):
        with tempfile.TemporaryDirectory() as folder:
            store=init(folder,[msg("compound",True),msg("next",True)])
            first=store.claim("compound","first")
            read(first)
            actions=[action(str(i),"create",["m1"],title=f"Deliverable {i}",parent_id="month") for i in range(5)]
            first.apply_decision("compound",actions,[acted("m1",*[a["key"] for a in actions])])
            next_batch=store.claim("next","next")
            ctx=next_batch.message_context("m2",limit=24)
            preview=ctx["history"][0]["prior_dispatch"]
            self.assertEqual(4,len(preview["targets"]))
            self.assertTrue(preview["more_targets"])
            self.assertEqual(5,len(next_batch.get_message_tasks("m1")["tasks"]))
            self.assertEqual(47,ctx["remaining_budget"])

    def test_corrected_sources_disappear_only_after_the_correction_revision(self):
        with tempfile.TemporaryDirectory() as folder:
            s=init(folder,[msg("original",True),msg("correction",True),msg("again",True)])
            first=s.claim("original","one")
            read(first)
            e=first.apply_decision("r",[action("a","follow",["m1"],task_id="month",expected_version=1)],
                                   [acted("m1","a")])["actions"][0]
            fix=s.claim("correction","two")
            read(fix)
            self.assertEqual(e["event_id"],fix.message_context("m2")["history"][0]["prior_dispatch"]["targets"][0]["event_id"])
            fix.apply_decision("fixed",[action("b","invalidate_source",["m2"],task_id="month",expected_version=2,
                                               target_event_id=e["event_id"],target_message_id="m1")],[acted("m2","b")])
            last=s.claim("again","three")
            prior=last.message_context("m3")["history"][-1]["prior_dispatch"]
            self.assertEqual("acted",prior["outcome"])
            self.assertEqual([],prior["targets"])
            self.assertEqual(e["event_id"],fix.message_context("m2")["history"][0]["prior_dispatch"]["targets"][0]["event_id"])
