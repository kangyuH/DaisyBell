"""Synthetic receiving bindings, outbound delivery proof and readable source hints."""

import tempfile
import unittest
from pathlib import Path

from acceptance.wiki_fixture import Fixture
from daisy_v2.server import Application
from daisy_v2.store import Problem


class WikiContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        f = self.f = Fixture(Path(tmp.name))
        self.config = f.config["projects"]["p"]
        self.binding = self.config["bindings"][0]
        self.binding["mentions"] = ["writer", "desk"]
        self.config["bindings"].append(
            dict(
                self.binding,
                identity="second",
                mentions=["folio"],
                represented_bot=dict(id="folio", name="Folio"),
            )
        )
        f.app = Application(f.config)
        f.first()
        f.adopt(f.publish(1), 0)

    def message(self, mid, *, mentions=None, **args):
        msg = dict(
            identity="inbox",
            chat_id="studio",
            message_id=mid,
            text="核对图册",
            mentions=["desk"] if mentions is None else mentions,
            topic_id="proof",
            sender="visitor",
        )
        return self.f.app.store.ingest(dict(msg, **args), ["p"])

    def start(self, mid, **args):
        self.f.run_id = self.message(mid, **args)["run_id"]
        return self.f.lease()

    def sent(self, mid, task=None, chat="studio"):
        with self.f.app.store.connection(True) as db:
            db.execute(
                """INSERT INTO lark_outbox(project,request_key,fingerprint,actor,
                          identity,chat_id,status,message_id) VALUES('p',?,'fixture','tester',
                          'inbox',?,'sent',?)""",
                (mid, chat, mid),
            )
            if task:
                db.execute("INSERT INTO lark_outbox_tasks VALUES('p',?,?)", (mid, task))

    def noop(self, mid, why):
        f = self.f
        f.dispatch(
            "apply_decision",
            run_id=f.run_id,
            key="ignored",
            actions=[],
            dispositions=[dict(message_id=mid, noop=why)],
        )
        f.queue("finish", lease_token=f.lease_token)

    def test_principals_by_receiving_binding_and_retry(self):
        f = self.f
        self.start("m1", sender="writer")
        context = f.dispatch("run_context", run_id=f.run_id)
        self.assertEqual(context["represented_bot"], dict(id="desk", name="Desk"))
        self.assertEqual(context["represented_user"], dict(id="writer"))
        f.queue("release", lease_token=f.lease_token)
        self.binding["represented_bot"] = {"id": "new"}
        self.config["represented_user"] = {"id": "changed"}
        f.app = Application(f.config)
        f.lease()
        again = f.dispatch("run_context", run_id=f.run_id)
        for key in ("represented_bot", "represented_user"):
            self.assertEqual(again[key], context[key])
        f.task("m1")
        self.start("m2", identity="second", mentions=["folio"])
        other = f.dispatch("run_context", run_id=f.run_id)
        self.assertEqual(other["represented_bot"]["id"], "folio")
        self.assertEqual(other["represented_user"]["id"], "changed")
        self.assertEqual(f.app.store.snapshot("p")["runs"][0]["represented_bot"]["id"], "desk")

    def test_principal_is_never_inferred_from_trigger_or_added_to_old_run(self):
        f = self.f
        self.config["wiki_workspace"]["dispatch"] = False
        self.binding.pop("represented_bot")
        self.config.pop("wiki_workspace")
        # Use the supported legacy path in an independent ledger.
        f.config["db"] += ".legacy"
        f.config["tokens"] = {}
        f.app = Application(f.config)
        self.start("first")
        f.queue("release", lease_token=f.lease_token)
        self.binding["represented_bot"] = dict(id="desk")
        f.app = Application(f.config)
        f.lease()
        self.assertNotIn("represented_bot", f.dispatch("run_context", run_id=f.run_id))
        self.noop("first", "条件尚未成立")
        self.start("next")
        self.assertEqual(f.dispatch("run_context", run_id=f.run_id)["represented_bot"], {"id": "desk"})

    def test_no_missing_ambiguous_or_implicit_bot_for_new_workspace(self):
        for bad in (None, {"id": "writer"}, {"id": " "}, {"id": "desk", "role": "human"}):
            if bad is None:
                self.binding.pop("represented_bot", None)
            else:
                self.binding["represented_bot"] = bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Application(self.f.config)

    def test_task_linked_echo_is_context_only_and_human_reply_is_the_new_source(self):
        f = self.f
        self.start("ask", mentions=["desk", "writer"])
        self.assertEqual(self.message("ask")["run_id"], f.run_id)
        task = f.task("ask")
        self.sent("sent", task)
        self.assertIsNone(self.message("sent", sender="desk", mentions=[])["run_id"])
        echo, reply = self.start("follow", reply_to="sent", sender="writer", text="请再核对封面")
        self.assertTrue(echo["context_only"])
        self.assertEqual(echo["outbound_task_ids"], [task])
        self.assertEqual(reply["reply_to_task_id"], task)
        self.assertNotIn("context_only", reply)
        self.assertEqual(reply["context_links"]["reply_to"], "sent")
        context = f.dispatch("message_context", message_id="sent")
        self.assertEqual(context["message"]["sender"], "desk")
        self.assertTrue(context["message"]["context_only"])
        result = f.dispatch(
            "apply_decision",
            run_id=f.run_id,
            key="follow",
            actions=[
                dict(kind="follow", task_id=task, version=1, ref="a", body="增补封面校验", sources=["follow"])
            ],
            dispositions=[
                dict(message_id="sent", noop="回复已登记"),
                dict(message_id="follow", actions=["a"]),
            ],
        )
        self.assertEqual(result["receipt"]["actions"][0]["task_id"], task)
        snapshot = f.app.store.snapshot("p")
        self.assertEqual(len(snapshot["tasks"]), 1)
        self.assertEqual({s["message_id"] for s in snapshot["sources"]}, {"ask", "follow"})

    def test_late_receipt_is_rechecked_without_rewriting_sealed_members(self):
        f = self.f
        self.start("original")
        task = f.task("original")
        self.start("late")
        self.sent("late", task)
        with self.assertRaises(Problem) as error:
            f.task("late")
        self.assertEqual(error.exception.code, "invalid_sources")
        (late,) = f.dispatch("batch_context", batch_id=f.batch)["messages"]
        self.assertTrue(late["context_only"])
        self.noop("late", "已发送的消息回流")
        self.assertEqual(f.app.store.snapshot("p")["tasks"][0]["version"], 1)

    def test_unlinked_send_does_not_hide_a_genuine_request_on_bot_aware_bindings(self):
        self.sent("shared")
        (unlinked,) = self.start("shared")
        self.assertNotIn("context_only", unlinked)
        task = self.f.task("shared")
        self.sent("other", task, chat="elsewhere")
        (other,) = self.start("other")
        self.assertNotIn("context_only", other)

    def test_cross_topic_candidate_and_unthreaded_root_are_not_readable_sources(self):
        f = self.f
        self.start("elsewhere", topic_id="elsewhere")
        other = f.task("elsewhere")
        self.message("root", mentions=[], topic_id=None)
        (current,) = self.start("current", reply_to="root")
        self.assertEqual(current["context_links"], {})
        candidate = f.dispatch("task_detail", task_id=other)["events"][0]
        self.assertEqual(candidate["sources"], ["elsewhere"])
        self.assertEqual(candidate["context_sources"], [])
        for mid in ("elsewhere", "root"):
            with self.subTest(mid=mid), self.assertRaises(Problem):
                f.dispatch("message_context", message_id=mid)
        same = f.task("current")
        (reply,) = self.start("reply", reply_to="current", root_id="current")
        self.assertEqual(reply["context_links"], {"reply_to": "current", "root_id": "current"})
        (event,) = f.dispatch("task_detail", task_id=same)["events"]
        self.assertEqual(event["context_sources"], ["current"])
        self.message("future", mentions=[])
        with self.assertRaises(Problem):
            f.dispatch("message_context", message_id="future")
        with self.assertRaises(Problem):
            f.dispatch(
                "apply_decision",
                run_id=f.run_id,
                key="wrong",
                actions=[dict(kind="create", ref="a", body="old", title="old", sources=["current"])],
                dispositions=[dict(message_id="reply", actions=["a"])],
            )

    def test_duplicate_platform_id_across_identities_only_advertises_canonical_visible_refs(self):
        f = self.f
        self.message("same", mentions=[], text="另一身份的消息")
        self.message("same", identity="second", mentions=[], text="本身份的根消息")
        root, reply = self.start(
            "answer", identity="second", mentions=["folio"], reply_to="same", root_id="same"
        )
        self.assertNotEqual(root["id"], "same")
        self.assertEqual(reply["context_links"], {"reply_to": root["id"], "root_id": root["id"]})
        for mid in reply["context_links"].values():
            context = f.dispatch("message_context", message_id=mid)
            self.assertEqual(context["message"]["text"], "本身份的根消息")
        with self.assertRaises(Problem):
            f.dispatch("message_context", message_id="same")

    def test_revoking_dispatch_also_closes_existing_session(self):
        f = self.f
        self.start("current")
        self.config["wiki_workspace"]["dispatch"] = False
        with self.assertRaises(Problem):
            f.dispatch("wiki_lookup", node_id="proof")
        with self.assertRaises(Problem):
            f.task("current")
