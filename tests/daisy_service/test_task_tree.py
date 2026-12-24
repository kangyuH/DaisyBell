"""Project-local organization is pinned, atomic and independent of source attribution."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from acceptance.wiki_fixture import Fixture
from daisy_v2 import task_tree
from daisy_v2.server import Application, authorized_tools
from daisy_v2.store import SCHEMA, Problem, digest, packed


class TreeSkillTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.file = root / "tree.md"
        self.content = "同一期图册归入同一交付，按验收月份分组。"
        self.file.write_text(self.content)
        f = self.f = Fixture(root, dispatch=True)
        f.first()
        f.adopt(f.publish(1), 0)
        self.project = f.config["projects"]["p"]
        self.project["tree_skill"] = str(self.file)
        self.path = ["图册出版", "五月图册"]

    def start(self):
        f = self.f
        f.app = Application(f.config)
        f.enqueue()
        self.mid = f.lease()[-1]["id"]
        return f.dispatch("project_context")

    def finish(self):
        self.f.queue("finish", lease_token=self.f.lease_token)

    def create(self, **kw):
        return dict(dict(kind="create", title="印刷版", ref="a", parent_path=self.path,
                         sources=[self.mid], body="交付印刷版", basis="独立签收", wiki_refs=["book"]), **kw)

    def decide(self, *actions):
        disposition = dict(message_id=self.mid)
        if actions:
            disposition["actions"] = [a["ref"] for a in actions]
        else:
            disposition["noop"] = "没有新的要求"
        return self.f.dispatch("apply_decision", run_id=self.f.run_id, key="once",
                               actions=list(actions), dispositions=[disposition])["receipt"]

    def rows(self, sql):
        with self.f.app.store.connection() as db:
            return [dict(r) for r in db.execute(sql)]

    def test_source_belongs_only_to_request_and_retries_do_not_duplicate(self):
        f = self.f
        self.assertEqual(self.start()["tree_skill"]["branches"], [])
        receipt = self.decide(self.create())
        self.assertEqual(self.decide(self.create()), receipt)
        root, parent = receipt["initializations"]
        leaf, = receipt["actions"]
        self.assertEqual(root["child_task_id"], parent["task_id"])
        self.assertEqual(parent["child_task_id"], leaf["task_id"])
        self.assertEqual(self.rows("SELECT event_id,message_id FROM sources"),
                         [dict(event_id=leaf["event_id"], message_id=self.mid)])
        self.assertEqual(self.rows("SELECT event_id FROM dispatch_actions"), [dict(event_id=leaf["event_id"])])
        tasks = self.rows("SELECT * FROM tasks ORDER BY rowid")
        self.assertEqual([t["parent_id"] for t in tasks], [None, root["task_id"], parent["task_id"]])
        self.assertEqual([t["version"] for t in tasks], [1, 1, 1])
        history = self.rows("SELECT * FROM task_history ORDER BY rowid")
        self.assertEqual([h["event_id"] for h in history], [a["event_id"] for a in [root, parent, leaf]])
        detail = f.dispatch("task_detail", task_id=parent["task_id"], limit=1)["events"][0]
        self.assertEqual((detail["kind"], detail["sources"], detail["run_id"]), ("initialize", [], f.run_id))
        self.assertEqual(detail["child_task_id"], leaf["task_id"])
        dev = f.app.call(f.app.auth("developer"), "developer", "task_detail",
                         dict(project="p", task_id=parent["task_id"]))
        self.assertEqual(dev["events"][0]["body"], detail["body"])
        self.assertEqual(dev["events"][0]["messages"], [])
        snap = f.app.store.snapshot("p")
        self.assertNotIn(self.content, packed(snap))
        self.assertEqual([e["kind"] for e in snap["events"]], ["initialize", "initialize", "create"])
        self.assertEqual(snap["events"][1]["body"], detail["body"])
        self.assertNotIn("body", snap["events"][2])
        self.finish()
        branches = self.start()["tree_skill"]["branches"]
        self.assertEqual([t["title"] for t in branches], self.path)
        self.assertNotIn("initializations", self.decide(self.create(title="核对页码")))
        self.assertEqual(len(self.rows("SELECT * FROM tasks")), 4)

    def test_sibling_paths_share_missing_ancestors_in_one_decision(self):
        self.start()
        self.assertNotIn("initializations", self.decide())
        self.assertEqual(self.rows("SELECT * FROM tasks"), [])
        self.finish()
        self.start()

        def split(ref, title, text):
            return self.create(ref=ref, title=title, sources=[dict(message_id=self.mid, mode="extract", text=text)])

        result = self.decide(split("a", "核对页码", "五月图册的文字识别漏了页码，请补齐并逐页核对。"),
                             split("b", "回归集", "另做一套可复用的 OCR 回归集，交付样本和预期结果。"))
        self.assertEqual(len(result["initializations"]), 2)
        self.assertEqual(len(self.rows("SELECT * FROM tasks")), 4)
        self.assertEqual(len(self.rows("SELECT * FROM sources")), 2)
        self.assertEqual(result["dispositions"][0]["actions"], ["a", "b"])

    def test_rejected_paths_and_late_failure_leave_no_parents(self):
        self.start()
        for invalid in ([], "parent", [""], [" "], [None], ["a", "a"], ["印刷版"], ["a" * 161],
                        [str(i) for i in range(task_tree.MAX_DEPTH + 1)]):
            with self.subTest(path=invalid), self.assertRaises(Problem):
                self.decide(self.create(parent_path=invalid))
        for change in (dict(kind="initialize"), dict(kind="follow"), dict(parent_ref="z"),
                       dict(parent_id="x"), dict(wiki_refs=["unknown"])):
            with self.subTest(change=change), self.assertRaises(Problem):
                self.decide(self.create(**change))
        for table in ("tasks", "events", "task_history", "task_initializations", "receipts"):
            self.assertEqual(self.rows("SELECT * FROM " + table), [])
        self.decide(self.create())

    def test_ambiguous_closed_or_duplicate_targets_require_review(self):
        self.start()
        self.decide(self.create())
        self.finish()
        self.start()
        with self.assertRaises(Problem):
            self.decide(self.create())
        with self.f.app.store.connection(True) as db:
            db.execute("UPDATE tasks SET status='closed' WHERE parent_id IS NULL")
        with self.assertRaises(Problem):
            self.decide(self.create(title="新稿"))
        with self.f.app.store.connection(True) as db:
            db.execute("UPDATE tasks SET status='open'")
            db.execute("INSERT INTO tasks VALUES ('other','p',?,NULL,1,'open')", (self.path[0],))
        with self.assertRaises(Problem):
            self.decide(self.create(title="新稿"))
        self.assertEqual(len(self.rows("SELECT * FROM task_initializations")), 2)

    def test_first_claim_pins_guidance_independent_of_wiki_and_retry(self):
        f = self.f
        del self.project["wiki_workspace"]["dispatch"]
        ctx = self.start()
        self.assertNotIn("wiki", ctx)
        self.assertEqual(ctx["tree_skill"]["content"], self.content)
        run = f.dispatch("run_context", run_id=f.run_id)
        self.assertEqual(run["tree_skill_sha256"], digest(self.content))
        f.queue("release", lease_token=f.lease_token)
        self.file.write_text("另一套方法")
        f.app = Application(f.config)
        f.lease()
        self.assertEqual(f.dispatch("project_context")["tree_skill"], ctx["tree_skill"])
        a = self.create()
        del a["wiki_refs"], a["basis"]
        self.decide(a)
        self.finish()
        self.assertEqual(self.start()["tree_skill"]["content"], "另一套方法")

    def test_enabling_between_retries_cannot_grant_initialization(self):
        f = self.f
        del self.project["tree_skill"]
        self.assertNotIn("tree_skill", self.start())
        f.queue("release", lease_token=f.lease_token)
        self.project["tree_skill"] = str(self.file)
        f.app = Application(f.config)
        f.lease()
        with self.assertRaises(Problem):
            self.decide(self.create())
        a = self.create()
        del a["parent_path"]
        self.assertNotIn("initializations", self.decide(a))

    def test_only_deliberate_parent_corrections_change_the_trigger_chain(self):
        self.start()
        receipt = self.decide(self.create())
        parent = receipt["initializations"][1]
        leaf = receipt["actions"][0]["task_id"]
        self.finish()
        self.start()
        action = dict(kind="follow", task_id=leaf, version=1, ref="a", body="进展", sources=[self.mid],
                      parent_id=None, basis="同一出版物")
        with self.assertRaises(Problem):
            self.decide(action)
        self.f.app.store.human_write("corrections", "p",
                                     dict(task_id=leaf, parent_id=None, version=1,
                                          body="独立签收", key="move"), "editor")
        event = self.f.dispatch("task_detail", task_id=parent["task_id"])["events"][0]
        self.assertEqual(event["child_task_id"], leaf)
        self.assertEqual(event["kind"], "initialize")
        self.assertEqual(self.rows("""SELECT prev.parent_id AS old, h.parent_id AS new, c.body
            FROM task_history h JOIN task_history prev ON prev.project=h.project
             AND prev.task_id=h.task_id AND prev.version=h.version-1
            JOIN event_corrections c ON c.event_id=h.event_id
            WHERE h.project='p' AND prev.parent_id IS NOT h.parent_id"""),
            [dict(old=parent["task_id"], new=None, body="独立签收")])

    def test_tools_only_offer_the_current_lease_capabilities(self):
        f = self.f
        for use_wiki, use_tree in ((False, False), (True, True), (True, False), (False, True)):
            with self.subTest(wiki=use_wiki, tree=use_tree):
                self.project["wiki_workspace"]["dispatch"] = use_wiki
                if use_tree:
                    self.project["tree_skill"] = str(self.file)
                else:
                    self.project.pop("tree_skill", None)
                ctx = self.start()
                self.assertEqual(("wiki" in ctx, "tree_skill" in ctx), (use_wiki, use_tree))
                tools = authorized_tools(f.app.auth(f.session))
                fields = tools["apply_decision"][1]["inputSchema"]["properties"]["actions"]["items"]["properties"]
                self.assertEqual("parent_path" in fields, use_tree)
                self.assertEqual("wiki_refs" in fields, use_wiki)
                self.assertEqual("basis" in fields, use_wiki)
                self.assertFalse({"delivery_period", "knowledge_ids", "knowledge_gap"} & fields.keys())
                self.assertEqual("wiki_lookup" in tools, use_wiki)
                self.assertEqual("task_candidates" in tools, use_wiki)
                self.decide()
                self.finish()

    def test_upgrade_existing_v3_and_validate_trusted_file(self):
        db_path = self.file.parent / "existing.sqlite"
        with closing(sqlite3.connect(db_path)) as db:
            db.executescript(SCHEMA.replace(task_tree.SCHEMA, ""))
        app = Application(dict(self.f.config, db=str(db_path)))
        with app.store.connection() as db:
            self.assertEqual(db.execute("SELECT * FROM task_initializations").fetchall(), [])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        for raw in (b"", b" \n", b"x" * 32769, b"\x00", b"\xff"):
            self.file.write_bytes(raw)
            with self.assertRaises(ValueError):
                Application(self.f.config)
        self.project["tree_skill"] = "relative.md"
        with self.assertRaises(ValueError):
            Application(self.f.config)
