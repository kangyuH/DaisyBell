"""Developer operations use synthetic projects and an ephemeral SQLite ledger."""

import concurrent.futures
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from daisy_v2 import classification, developer, wiki
from daisy_v2.store import SCHEMA, Problem, Store


class DeveloperTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "ledger.sqlite3"
        self.projects = {p: dict(
            identity=f"bot-{p}", chat_id=f"room-{p}",
            seed_tasks=[dict(id="root", title="Milestone"), dict(id="part", parent_id="root", title="Milestone")],
            state_transitions={"open": ["done"]},
        ) for p in ("one", "two")}
        self.store = Store(self.path, self.projects)
        self.source = dict(source_agent="codex", session_id="local-123")
        self.attach = dict(task_id="root", request_key="attach", **self.source)
        self.append = dict(task_id="root", kind="progress", body="Checked the totals", request_key="report",
                           evidence=[dict(kind="test", ref="unit suite", label="12 passed")], **self.source)
        self.child = dict(parent_id="root", title="Cover empty months", goal="Test the empty result",
                          acceptance="The empty month passes", request_key="child", **self.source)

    def call(self, name, a, project="one", actor="alice"):
        return developer.call(self.store, name, dict(project=project, **a), actor)

    def problem(self, code, name, args, **scope):
        with self.assertRaises(Problem) as context:
            self.call(name, args, **scope)
        self.assertEqual(code, context.exception.code)
        return context.exception

    def test_interrupted_schema_creation_does_not_leave_a_legacy_database(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "new.sqlite"
            with patch("daisy_v2.store.SCHEMA", SCHEMA + "INVALID DDL;"):
                with self.assertRaises(sqlite3.OperationalError):
                    Store(path, self.projects)
            Store(path, self.projects)

    def test_opening_pre_v3_database_requires_offline_migration(self):
        old = self.path.parent / "before-developer.sqlite3"
        with closing(sqlite3.connect(old)) as db, db:
            db.executescript("""
                CREATE TABLE tasks(id TEXT,project TEXT,title TEXT,parent_id TEXT,version INTEGER,status TEXT,
                    PRIMARY KEY(project,id));
                CREATE TABLE events(id TEXT PRIMARY KEY,project TEXT,task_id TEXT,run_id TEXT,
                    kind TEXT,body TEXT,actor TEXT,created REAL,supersedes TEXT);
                CREATE TABLE task_history(project TEXT,task_id TEXT,version INTEGER,title TEXT,
                    parent_id TEXT,status TEXT,event_id TEXT,created REAL,PRIMARY KEY(project,task_id,version));
                INSERT INTO tasks VALUES('old','one','Existing task',NULL,2,'open');
                INSERT INTO events VALUES('event-old','one','old',NULL,'follow','Prior follow-up','dispatcher',1,NULL);
                INSERT INTO task_history VALUES('one','old',2,'Existing task',NULL,'open','event-old',1);
            """)
        original = old.read_bytes()
        with self.assertRaisesRegex(ValueError, "migrat"):
            Store(old, self.projects)
        self.assertEqual(old.read_bytes(), original)

    def test_pre_wiki_v3_search_retains_existing_unclassified_tasks(self):
        path = self.path.parent / "existing-v3.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA.replace(wiki.SCHEMA, "").replace(classification.SCHEMA, ""))
            db.execute("INSERT INTO tasks VALUES('untagged','one','Earlier work',NULL,1,'open')")
            db.commit()
        self.store = Store(path, self.projects)
        rows = self.call("search_tasks", {"query": "Earlier"})["tasks"]
        self.assertEqual([row["id"] for row in rows], ["untagged"])
        self.assertNotIn("knowledge_nodes", rows[0])
        self.assertEqual(self.call("search_tasks", {"library": "atlas", "node_id": "read"})["tasks"], [])

    def test_work_records_preserve_kind_body_session_and_message_evidence(self):
        self.store.ingest(dict(chat_id="room-one", identity="bot-one", message_id="m1", text="Count the trays"), ["one"])
        source = self.call("attach_task_source", self.attach)
        evidence = [dict(kind="message", ref="m1"), dict(kind="test", ref="tray-count")]
        expected = {}
        for kind in ("follow", "research", "sample-review"):
            body = f"Work entry of type {kind}."
            request = dict(self.append, kind=kind, body=body, evidence=evidence, request_key=kind)
            result = self.call("append_task_event", request)
            self.assertEqual(result, self.call("append_task_event", request))
            expected[result["event_id"]] = (kind, body)
        self.store = Store(self.path, self.projects)
        detail = self.call("task_detail", dict(task_id="root"))
        snapshot = self.store.snapshot("one")
        for events in (detail["events"], snapshot["events"]):
            self.assertEqual({e["id"]: (e["kind"], e["body"]) for e in events}, expected)
            for e in events:
                self.assertEqual((e["origin"], e["actor"], e["daisy_session_id"], e["evidence"]),
                                 ("work", "alice", source["daisy_session_id"], evidence))
        self.assertEqual({(s["event_id"], s["message_id"]) for s in snapshot["sources"]},
                         {(eid, "m1") for eid in expected})

    def test_seed_reads_and_pagination_never_attach(self):
        first = self.call("search_tasks", dict(query="milestone", limit=1))
        self.assertEqual(first["tasks"][0]["id"], "root")
        second = self.call("search_tasks", dict(query="milestone", limit=1, cursor=first["next_cursor"]))
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(second["tasks"][0]["parent_path"][0]["id"], "root")
        self.assertEqual(self.call("search_tasks", dict(query="part"))["tasks"][0]["id"], "part")
        self.problem("invalid_input", "search_tasks", dict(query="another", cursor=first["next_cursor"]))
        self.problem("invalid_input", "search_tasks", dict(limit=-1))
        detail = self.call("task_detail", dict(task_id="root"))
        self.assertIsNone(detail["goal"])
        self.assertEqual([], detail["agent_sources"])
        self.assertEqual(detail["children"][0]["id"], "part")
        self.assertEqual(self.call("task_detail", dict(task_id="part"))["parent"]["uri"], detail["uri"])

    def test_source_is_task_property_and_ref_is_scoped_to_project_and_actor(self):
        first = self.call("attach_task_source", self.attach)
        sid = first["daisy_session_id"]
        by_id = dict(task_id="part", request_key="second", daisy_session_id=sid)
        self.call("attach_task_source", by_id)
        self.assertEqual(first, self.call("attach_task_source", dict(self.attach, request_key="duplicate")))
        self.assertEqual(1, len(self.call("task_detail", dict(task_id="root"))["agent_sources"]))
        self.assertEqual(2, len(self.call("search_tasks", self.source)["tasks"]))
        self.problem("not_found", "attach_task_source", by_id, actor="bob")
        self.problem("not_found", "attach_task_source", by_id, project="two")
        self.problem("invalid_input", "attach_task_source", dict(by_id, request_key="mixed", **self.source))
        bob = self.call("attach_task_source", self.attach, actor="bob")
        other = self.call("attach_task_source", self.attach, project="two")
        self.assertEqual(3, len({sid, bob["daisy_session_id"], other["daisy_session_id"]}))

    def test_recover_native_session_only_finds_the_authenticated_actors_tasks(self):
        self.call("attach_task_source", self.attach)
        self.call("attach_task_source", dict(self.attach, task_id="part"), actor="bob")
        self.assertEqual([t["id"] for t in self.call("search_tasks", self.source)["tasks"]], ["root"])
        self.assertEqual([t["id"] for t in self.call("search_tasks", self.source, actor="bob")["tasks"]], ["part"])
        self.assertEqual(self.call("task_detail", dict(task_id="part"))["agent_sources"][0]["actor"], "bob")

    def test_snapshot_pins_ledger_and_metadata_to_one_read_while_a_writer_commits(self):
        original = developer.enrich_snapshot
        writes = []
        before = self.store.dispatcher("one")["revision"]
        def interleave(db, project, snapshot):
            self.assertTrue(db.in_transaction)
            writes.append(self.call("create_subtask", self.child))
            original(db, project, snapshot)
        # Inject a real commit after snapshot has read tasks/events but before it reads their metadata.
        with patch.object(developer, "enrich_snapshot", side_effect=interleave):
            older = self.store.snapshot("one", include_dispatcher=True)
        self.assertEqual(older["dispatcher"]["revision"], before)
        after = self.store.dispatcher("one")["revision"]
        self.assertGreater(after, before)
        tid = writes[0]["task_id"]
        self.assertNotIn(tid, [t["id"] for t in older["tasks"]])
        self.assertFalse(older["events"])
        current = self.store.snapshot("one", include_dispatcher=True)
        self.assertEqual(current["dispatcher"]["revision"], after)
        child = next(t for t in current["tasks"] if t["id"] == tid)
        self.assertEqual(child["agent_sources"][0]["actor"], "alice")
        self.assertEqual(current["events"][0]["id"], writes[0]["event_id"])
        self.call("create_subtask", self.child)
        self.assertEqual(self.store.dispatcher("one")["revision"], after)
        self.call("attach_task_source", self.attach)
        attached = self.store.dispatcher("one")["revision"]
        self.assertGreater(attached, after)
        self.call("attach_task_source", dict(self.attach, request_key="same-source"))
        self.assertEqual(self.store.dispatcher("one")["revision"], attached)

    def test_atomic_child_and_cas_after_replay_lookup(self):
        child = self.call("create_subtask", dict(self.child, expected_parent_version=1))
        self.assertEqual(child["parent_id"], "root")
        changed = self.call("append_task_event", dict(self.append, status="done", expected_version=1))
        self.store = Store(self.path, self.projects)
        self.assertEqual(changed, self.call("append_task_event", dict(self.append, status="done", expected_version=1)))
        self.assertEqual(child, self.call("create_subtask", dict(self.child, expected_parent_version=1)))
        self.problem("conflict", "create_subtask", dict(self.child, expected_parent_version=1, title="different"))
        self.problem("conflict", "append_task_event", dict(self.append, task_id="part"))
        err = self.problem("version_conflict", "create_subtask", dict(self.child, request_key="stale", expected_parent_version=1))
        self.assertIn("root", str(err))
        self.assertEqual({"task_id": "root", "current_version": 2}, err.details)
        detail = self.call("task_detail", dict(task_id=child["task_id"]))
        self.assertEqual((detail["goal"], detail["acceptance"]), (self.child["goal"], self.child["acceptance"]))
        self.assertEqual(detail["events"][0]["id"], child["event_id"])
        self.assertEqual(detail["events"][0]["daisy_session_id"], detail["agent_sources"][0]["daisy_session_id"])
        self.problem("not_found", "task_detail", dict(task_id=child["task_id"]), project="two")
        workbench = self.store.snapshot("one")
        ev = next(row for row in workbench["events"] if row["id"] == changed["event_id"])
        self.assertEqual((ev["actor"], ev["evidence"]), ("alice", self.append["evidence"]))
        node = next(row for row in workbench["tasks"] if row["id"] == child["task_id"])
        self.assertEqual(node["agent_sources"], detail["agent_sources"])
        history = [row for row in workbench["task_history"] if row["event_id"] == ev["id"]]
        self.assertEqual([(r["version"], r["status"]) for r in history], [(changed["version"], "done")])

    def test_invalid_evidence_and_transition_roll_back_source_and_key(self):
        self.store.ingest(dict(chat_id="room-two", identity="bot-two", message_id="m2", text="foreign"), ["two"])
        self.problem("not_found", "append_task_event", dict(self.append, evidence=[dict(kind="message", ref="m2")]))
        self.problem("invalid_input", "append_task_event", dict(self.append, evidence=[dict(ref="missing kind")]))
        self.problem("invalid_input", "append_task_event", dict(self.append, status="done"))
        self.problem("invalid_transition", "append_task_event", dict(self.append, status="invalid", expected_version=1))
        self.assertEqual(self.call("task_detail", dict(task_id="root"))["agent_sources"], [])
        self.assertEqual(self.store.snapshot("one")["events"], [])
        self.store.ingest(dict(chat_id="room-one", identity="bot-one", message_id="m1", text="local"), ["one"])
        self.call("append_task_event", dict(self.append, evidence=[dict(kind="message", ref="m1")]))
        self.assertEqual(self.call("task_detail", dict(task_id="root"))["events"][0]["sources"], ["m1"])

    def test_concurrent_writers_and_stable_event_pagination(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(lambda _: self.call("append_task_event", self.append), range(4)))
        self.assertEqual(len({r["event_id"] for r in replies}), 1)
        self.call("append_task_event", self.append, actor="bob")
        args = dict(task_id="root", limit=1)
        current = self.call("task_detail", args)
        self.call("append_task_event", dict(self.append, request_key="another"))
        older = self.call("task_detail", dict(args, cursor=current["next_cursor"]))
        self.assertEqual(older["events"][0]["id"], replies[0]["event_id"])
        self.assertIsNone(older["next_cursor"])
        self.problem("invalid_input", "task_detail", dict(task_id="part", cursor=current["next_cursor"]))
        rows = self.call("task_detail", args)["events"]
        self.assertEqual(rows[0]["actor"], "alice")
        self.assertEqual(self.call("task_detail", dict(task_id="root"))["version"], 4)


if __name__ == "__main__":
    unittest.main()
