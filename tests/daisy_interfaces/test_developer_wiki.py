"""A developer can consult a granted publication without gaining editing or review access."""

import json
import tempfile
import threading
import unittest
from pathlib import Path

from acceptance.wiki_fixture import BLUE, PAGES, RED, Fixture, config
from daisy_agent.developer_start import context
from daisy_v2.server import Application, server
from daisy_v2.store import Problem

from .test_wiki_protocol import Client


def project_config(root):
    cfg = config(root)
    cfg.update(port=0, db=str(root / "tasks.sqlite"))
    cfg["projects"]["p"]["seed_tasks"] = [
        dict(id="proof", title="修复图册校对中的页码显示"),
        dict(id="other", title="Regenerate icons"),
    ]
    cfg["projects"]["q"] = dict(
        identity="example",
        chat_id="second-room",
        seed_tasks=[dict(id="proof", title="页码")],
        wiki_workspace=dict(library="atlas", directory=str(root / "second")),
    )
    cfg["tokens"]["plain"] = dict(role="developer", actor="plain", projects=["p"])
    cfg["tokens"]["developer"].update(
        projects=["p", "q"], wiki_access={"p": dict(library="atlas", permissions=["read"])}
    )
    return cfg


def next_draft(f):
    f.request(
        "editor",
        "save",
        base=1,
        note="new layout",
        pages=[
            dict(
                id="proof",
                revision=1,
                title="新版页码",
                aliases=["页码", "校对"],
                body="DRAFT-ONLY ![样图](assets/blue.png)",
            )
        ],
        images={"assets/blue.png": BLUE},
    )


class DeveloperWikiHTTP(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        f = Fixture(root)
        f.first()
        f.publish(1, eligible=False)
        next_draft(f)
        self.http = server(project_config(root))
        worker = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(self.http.shutdown)
        self.port = self.http.server_port
        self.dev = Client(self.port, "developer")
        self.plain = Client(self.port, "plain", "2025-11-25")

    def test_discover_read_and_resume_over_both_mcp_protocols(self):
        def tools(client):
            return {t["name"]: t for t in client.rpc("tools/list")["result"]["tools"]}

        plain = tools(self.plain)
        self.assertEqual(len(plain), 8)
        additions = {"wiki_libraries", "wiki_overview", "wiki_read", "wiki_search", "wiki_image"}
        for dev in (self.dev, Client(self.port, "developer", "2025-11-25")):
            granted = tools(dev)
            self.assertEqual(set(granted), set(plain) | additions)
            for name in additions:
                self.assertTrue(granted[name]["annotations"]["readOnlyHint"])
                if name not in {"wiki_overview", "wiki_libraries"}:
                    schema = granted[name]["inputSchema"]
                    self.assertIn("version", schema["required"])
                    self.assertEqual(schema["properties"]["version"]["type"], "integer")
            self.assertEqual(dev.call("libraries"), {"libraries": [dict(project="p", library="atlas")]})
            args = dict(project="p", task_id="proof")
            task = dev.rpc("tools/call", name="task_detail", arguments=args)["result"]["structuredContent"]
            wiki = task["wiki"]
            self.assertEqual((wiki["status"], wiki["source"], wiki["version"]), ("ready", "published", 1))
            self.assertEqual(wiki["recommendations"][0]["page"], "proof")
            self.assertNotIn("DRAFT-ONLY", json.dumps(wiki))
            (content,) = dev.rpc("resources/read", uri=task["uri"])["result"]["contents"]
            self.assertEqual(json.loads(content["text"])["wiki"], wiki)
            overview = dev.call("overview")
            self.assertEqual(overview["version"], 1)
            self.assertEqual(overview["releases"], [{"seq": 1}])
            self.assertFalse({"head", "open"} & overview.keys())
            self.assertFalse(any("actor" in p for p in overview["pages"]))
            search = dev.call("search", query="校对", version=wiki["version"])
            doc = dev.call("read", page=search["hits"][0]["id"], version=search["version"])
            self.assertEqual(doc["body"], PAGES[1]["body"])
            self.assertNotIn("actor", doc["page"])
            self.assertEqual(doc["backlinks"], ["book"])
            image = dev.rpc(
                "tools/call",
                name="wiki_image",
                arguments=dict(project="p", library="atlas", version=1, path="assets/red.png"),
            )["result"]
            self.assertEqual(image["content"][1]["data"], RED)
            self.assertNotIn("data", image["structuredContent"])
            self.assertEqual(dev.call("search", version=1, query="DRAFT-ONLY")["total"], 0)
        with self.http.app.store.connection() as db:
            for table in ("events", "developer_sources", "developer_requests", "lark_outbox"):
                self.assertEqual(db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)

    def test_discovery_and_invocation_require_the_same_grant(self):
        for dev, project in ((self.plain, "p"), (self.dev, "q")):
            args = dict(project=project, task_id="proof")
            detail = dev.rpc("tools/call", name="task_detail", arguments=args)["result"]["structuredContent"]
            self.assertNotIn("wiki", detail)
            (content,) = dev.rpc("resources/read", uri=detail["uri"])["result"]["contents"]
            self.assertNotIn("wiki", json.loads(content["text"]))
            bad = dev.rpc(
                "tools/call",
                name="wiki_read",
                arguments=dict(project=project, library="atlas", version=1, page="proof"),
            )["result"]
            self.assertEqual(bad["structuredContent"]["error"]["code"], "forbidden")
        with self.assertRaises(ValueError):
            self.plain.call("libraries")
        for name in ("save", "history", "diff", "comments", "review", "packet", "export", "adopt", "publish"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "forbidden"):
                self.dev.call(name)
        wrong = self.dev.rpc(
            "tools/call",
            name="wiki_read",
            arguments=dict(project="p", page="proof", version=1, library="other"),
        )["result"]
        self.assertTrue(wrong["isError"])
        self.assertNotIn("body", wrong["structuredContent"])
        for args in ({}, {"version": "draft"}, {"version": True}, {"version": 2}, {"version": -1}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.dev.call("read", page="proof", **args)
        with self.assertRaises(ValueError):
            self.dev.call("image", path="assets/blue.png", version=1)
        resources = self.dev.rpc("resources/list")["result"]["resources"]
        self.assertEqual([r["uri"] for r in resources], ["skill://daisy-developer/SKILL.md"])
        (skill,) = self.dev.rpc("resources/read", uri=resources[0]["uri"])["result"]["contents"]
        self.assertIn("wiki_read", skill["text"])

    def test_startup_gives_compact_hint_not_page_text(self):
        for client in ("codex", "cursor"):
            env = {"DAISY_DEVELOPER_TOKEN": "developer", "DAISY_TASK_ID": "proof"}
            hint = context(client, {"session_id": "native"}, dict(project="p", url=self.dev.url), env)
            self.assertIn("wiki_read", hint)
            self.assertIn('"library": "atlas"', hint)
            self.assertNotIn("按页检查", hint)
            self.assertNotIn("recommendations", hint)
            env["DAISY_DEVELOPER_TOKEN"] = "plain"
            self.assertNotIn("wiki_read", context(client, {}, dict(project="p", url=self.dev.url), env))


class DeveloperReadingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.f = Fixture(root)
        self.f.first()
        self.cfg = project_config(root)
        self.app = Application(self.cfg)

    def call(self, name, **kwargs):
        return self.app.call(self.app.auth("developer"), "developer", name, dict(project="p", **kwargs))

    def detail(self, task_id="proof", **kwargs):
        return self.call("task_detail", task_id=task_id, **kwargs)["wiki"]

    def test_grants_are_opt_in_and_read_only(self):
        grant = self.cfg["tokens"]["developer"]["wiki_access"]["p"]
        for bad in ([], ["edit"], ["read", "edit"], ["read", "export"], ["read", "read"], ["review"]):
            grant["permissions"] = bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Application(self.cfg)
        grant["permissions"] = ["read"]
        for key, value in (("library", "different"), ("library", 1)):
            grant[key] = value
            with self.assertRaises(ValueError):
                Application(self.cfg)
        grant["library"] = "atlas"
        self.cfg["tokens"]["developer"]["actor"] = "eye"
        with self.assertRaisesRegex(ValueError, "independent"):
            Application(self.cfg)

    def test_published_then_adopted_then_pinned_old_edition(self):
        self.assertEqual(self.detail()["status"], "unpublished")
        old = self.f.publish(1)
        self.assertEqual(self.detail()["source"], "published")
        self.f.adopt(old, 0)
        next_draft(self.f)
        new = self.f.publish(2)
        before = self.detail()
        self.assertEqual((before["source"], before["version"]), ("adopted", 1))
        self.assertEqual(self.call("wiki_overview", library="atlas")["version"], 1)
        self.f.adopt(new, 1)
        self.assertEqual(self.detail()["version"], 2)
        self.assertEqual(
            self.call("wiki_read", library="atlas", version=before["version"], page="proof")["body"],
            PAGES[1]["body"],
        )
        self.f.adopt(old, 2)
        self.assertEqual(self.detail(), before)
        self.assertIn("DRAFT-ONLY", self.call("wiki_read", library="atlas", version=2, page="proof")["body"])

    def test_task_spec_and_visible_text_recommend_without_writing(self):
        self.f.publish(1)
        self.assertEqual(self.detail("other")["recommendations"], [])
        source = dict(source_agent="codex", session_id="work")
        sub = self.call(
            "create_subtask",
            parent_id="other",
            title="Checklist",
            goal="核实校对步骤",
            acceptance="核验页码",
            request_key="child",
            **source,
        )
        self.assertEqual(self.detail(sub["task_id"])["recommendations"][0]["page"], "proof")
        self.assertNotIn("wiki", self.call("search_tasks")["tasks"][0])
        with self.app.store.connection(True) as db:
            self.add_event(db, "old", task="other")
            db.execute("INSERT INTO event_corrections(event_id,body) VALUES('old','核验页码')")
        self.assertEqual(self.detail("other")["recommendations"][0]["page"], "proof")
        with self.app.store.connection(True) as db:
            self.add_event(db, "new", task="other", supersedes="old")
        self.assertEqual(self.detail("other", include_history=True)["recommendations"], [])

    @staticmethod
    def add_event(db, eid, task="proof", supersedes=None):
        db.execute(
            """INSERT INTO events(id,project,task_id,origin,actor,created,supersedes)
               VALUES(?,'p',?,'correction','operator',1,?)""",
            (eid, task, supersedes),
        )

    def add_dispatch(self, digest, library="atlas"):
        # Build a real ledger projection, including intentionally stale references
        # for the restore and mismatch tests.
        with self.app.store.connection(True) as db:
            db.execute("INSERT INTO wiki_releases VALUES('p',?,1,?)", (library, digest))
            self.add_event(db, "cited")
            db.execute("INSERT INTO event_classification VALUES('cited','p',?,1,NULL,NULL)", (library,))
            for i, (page, role) in enumerate((("proof", "domain"), ("book", "citation"), ("removed", None))):
                db.execute("""INSERT INTO wiki_nodes VALUES(
                    'p',?,1,?,?,NULL,'[]','[]',1,'',?)""", (library, page, page, i))
                if role:
                    db.execute("INSERT INTO event_topics VALUES('cited','p',?,1,?,?)", (library, page, role))

    def test_dispatch_citations_survive_republication_but_not_supersession(self):
        self.f.publish(1)
        self.add_dispatch(self.detail()["sha256"])
        next_draft(self.f)
        self.f.adopt(self.f.publish(2), 0)
        wiki = self.detail()
        self.assertEqual((wiki["source"], wiki["version"]), ("dispatch", 1))
        self.assertEqual(
            wiki["dispatch"], dict(event_id="cited", wiki_refs=["book"], knowledge_ids=["proof"])
        )
        self.assertEqual([r["match"] for r in wiki["recommendations"]], ["citation", "domain"])
        self.assertEqual(self.detail("other")["version"], 2)
        with self.app.store.connection(True) as db:
            self.add_event(db, "replacement", supersedes="cited")
        self.assertEqual(self.detail(include_history=True)["source"], "adopted")

    def test_different_dispatch_digest_or_library_does_not_fall_back(self):
        self.f.publish(1)
        digest = self.detail()["sha256"]
        self.add_dispatch("wrong")
        expected = {"project": "p", "library": "atlas", "status": "unavailable"}
        self.assertEqual(self.detail(), expected)
        with self.app.store.connection(True) as db:
            db.execute("PRAGMA defer_foreign_keys=ON")
            db.execute("UPDATE wiki_releases SET sha256=?,library='other'", (digest,))
            for table in ("wiki_nodes", "event_classification", "event_topics"):
                db.execute("UPDATE " + table + " SET library='other'")
        self.assertEqual(self.detail(), expected)

    def test_broken_index_leaves_task_available_without_a_suggestion(self):
        self.f.publish(1)
        with self.f.app.workspaces.stores["p"].connect(True) as db:
            db.execute("UPDATE revisions SET plain='not verified'")
        task = self.call("task_detail", task_id="proof")
        self.assertEqual(task["id"], "proof")
        self.assertEqual(task["wiki"]["status"], "unavailable")
        self.assertNotIn("recommendations", task["wiki"])
        with self.assertRaises(Problem):
            self.call("wiki_search", library="atlas", version=1, query="not verified")

    def test_pagination_and_ambiguous_older_evidence_do_not_replace_dispatch_pin(self):
        self.f.publish(1)
        self.add_dispatch(self.detail()["sha256"])
        with self.app.store.connection(True) as db:
            self.add_event(db, "later")
            db.execute("INSERT INTO event_corrections(event_id,body) VALUES('later','页码')")
        # A title or more recent unclassified comment must not displace the cited release.
        page = self.call("task_detail", task_id="proof", limit=1)
        self.assertEqual(page["wiki"]["dispatch"]["event_id"], "cited")
        prior = self.detail(cursor=page["next_cursor"], limit=1)
        self.assertEqual(prior["snapshot"], page["wiki"]["snapshot"])
        with self.app.store.connection(True) as db:
            db.execute("UPDATE event_topics SET node_id='removed' WHERE role='citation'")
        self.assertEqual(self.detail()["status"], "unavailable")

    def test_absent_or_unpublished_wiki_never_enables_a_draft_read(self):
        self.assertEqual(self.detail()["status"], "unpublished")
        with self.assertRaises(Problem):
            self.call("wiki_read", library="atlas", version=1, page="proof")
        with self.assertRaises(Problem):
            self.call("wiki_overview", library="atlas")
        with self.assertRaises(Problem):
            self.app.api(
                "POST", ["projects", "p", "wiki", "info"], self.app.auth("developer"), dict(library="atlas")
            )


class Recommendations(unittest.TestCase):
    def test_specific_evidence_beats_a_directory_of_common_terms(self):
        from daisy_wiki.reading import suggest

        def entry(title, plain):
            return dict(meta=json.dumps(dict(title=title, aliases=[])), plain=plain)

        pages = {f"sheet{i}": entry(f"打印 {i}", "打印检查版本 通用复核。") for i in range(400)}
        pages["proof"] = entry("双面校对", "核验奇偶页顺序，保留清单。" + "样例" * 1000)
        for goal in ("", "".join(chr(i) for i in range(20000, 20200))):
            task = dict(title="新增打印流程中的奇偶页顺序校验", goal=goal, events=[])
            results = suggest(task, pages, [])
            self.assertEqual(results[0]["page"], "proof")
            self.assertLessEqual(len(results), 4)
            self.assertTrue(all(len(row["snippet"]) <= 128 for row in results))
            self.assertEqual(results, suggest(task, dict(reversed(list(pages.items()))), []))
        pages["guide"] = entry("Categories", "Education")
        self.assertEqual(suggest(dict(title="Cat", events=[]), pages, []), [])
        self.assertEqual(suggest(dict(title="任务", events=[]), pages, []), [])
        self.assertEqual(suggest(dict(title="EDUCATION", events=[]), pages, [])[0]["page"], "guide")
