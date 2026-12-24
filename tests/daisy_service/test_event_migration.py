"""V3 migration contracts using only synthetic, disposable ledgers."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from daisy_v2 import classification, migrate_events, task_tree, wiki
from daisy_v2.events import EVENT_SCHEMA
from daisy_v2.store import SCHEMA, Store


LEGACY_EVENTS = """
CREATE TABLE events(id TEXT PRIMARY KEY,project TEXT NOT NULL,task_id TEXT NOT NULL,
 run_id TEXT,kind TEXT NOT NULL,body TEXT NOT NULL,actor TEXT NOT NULL,created REAL NOT NULL,supersedes TEXT,
 FOREIGN KEY(project,task_id) REFERENCES tasks(project,id));
CREATE INDEX events_by_project_task ON events(project,task_id);
CREATE TABLE developer_event_details(
 event_id TEXT PRIMARY KEY REFERENCES events(id),source_id TEXT NOT NULL REFERENCES developer_sources(id),
 evidence TEXT NOT NULL);
"""


def create_legacy(db):
    # The old ledger predates project-scoped event keys and versioned Wiki links.
    legacy = SCHEMA.replace(EVENT_SCHEMA, LEGACY_EVENTS).replace(task_tree.SCHEMA, "")
    db.executescript(legacy.replace(wiki.SCHEMA, "").replace(classification.SCHEMA, ""))
    db.executescript("""
        PRAGMA user_version=0;
        INSERT INTO tasks VALUES ('a','p','First',NULL,3,'open'),('b','p','Second','a',3,'open');
        INSERT INTO messages(project,id,identity,chat_id,text,received) VALUES
          ('p','m1','bot','room','First message',1),('p','m2','bot','room','Second message',2);
        INSERT INTO batches(id,project,anchor,chat_id,cutoff,created) VALUES('b1','p','m2','room',2,3);
        INSERT INTO members VALUES('p','b1','m1',0),('p','b1','m2',1);
        INSERT INTO runs(id,project,batch_id,reason,instruction,actor,state,created,updated) VALUES
          ('r1','p','b1','mention','','bot','done',3,4),
          ('r2','p','b1','rerun','','reviewer','done',5,6),
          ('r3','p','b1','rerun','','reviewer','done',7,8);
        INSERT INTO events(rowid,id,project,task_id,run_id,kind,body,actor,created,supersedes) VALUES
          (2,'e1','p','a','r1','follow','Private rationale','dispatcher',4,NULL),
          (4,'e2','p','b',NULL,'create','Goal','dev',5,NULL),
          (5,'e3','p','a',NULL,'follow','Work update','dev',5,NULL),
          (8,'e4','p','b','r3','correct','Revised rationale','dispatcher',8,'e1'),
          (9,'e5','p','b',NULL,'correction','Human correction','reviewer',9,'e4');
        INSERT INTO sources VALUES ('e1','p','m1'),('e1','p','m2'),('e3','p','m1'),
            ('e4','p','m1'),('e4','p','m2'),('e5','p','m2');
        INSERT INTO task_history VALUES
          ('p','a',1,'First',NULL,'open','seed',1),('p','a',2,'First',NULL,'open','e1',4),
          ('p','a',3,'First',NULL,'open','e3',5),('p','b',1,'Second','a','open','e2',5),
          ('p','b',2,'Second','a','open','e4',8),('p','b',3,'Second','a','open','e5',9);
        INSERT INTO developer_sources VALUES ('s1','p','dev','demo','test-session');
        INSERT INTO task_agent_sources VALUES ('p','a','s1',4),('p','b','s1',5);
        INSERT INTO developer_event_details VALUES ('e2','s1','[]'),
          ('e3','s1','[{"kind":"message","ref":"m1"}]');
        INSERT INTO developer_task_specs VALUES ('p','b','Goal','Finish');
        INSERT INTO developer_requests VALUES
          ('p','dev','create_subtask','k1','h','{"event_id":"e2","task_id":"b"}'),
          ('p','dev','append_task_event','k2','h','{"event_id":"e3","task_id":"a"}'),
          ('p','dev','attach_task_source','k3','h','{"task_id":"a","daisy_session_id":"s1"}');
        INSERT INTO human_requests VALUES
          ('p','review','h','{"event_id":"e5","task_id":"b"}'),
          ('p','retry','h','{"run_id":"r2","batch_id":"b1","state":"ready"}');
    """)
    for run, kind, event, task in (("r1", "follow", "e1", "a"), ("r2", "reuse", "e1", "a"),
                                   ("r3", "correct", "e4", "b")):
        receipt = dict(project="p", batch_id="b1", run_id=run,
                       actions=[dict(ref="x", kind=kind, event_id=event, task_id=task)],
                       dispositions=[dict(message_id=mid, actions=["x"]) for mid in ("m1", "m2")])
        db.execute("INSERT INTO receipts VALUES(?,'p','k','h',?,8)", (run, json.dumps(receipt)))
    db.commit()


class MigrationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.source = Path(folder.name) / "old data.sqlite3"
        self.target = self.source.with_name("v3.sqlite3")
        with closing(sqlite3.connect(self.source)) as db:
            create_legacy(db)

    def edit(self, sql):
        with closing(sqlite3.connect(self.source)) as db:
            db.executescript(sql)

    def test_migrate_grouped_sources_work_corrections_and_reuse(self):
        before = self.source.read_bytes()
        summary = migrate_events.migrate(self.source, self.target)
        self.assertEqual(before, self.source.read_bytes())
        self.assertEqual(summary["origins"], {"dispatch": 2, "work": 1, "subtask": 1, "correction": 1})
        self.assertEqual((summary["events"], summary["actions"], summary["sources"]), (5, 3, 6))
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (3,))
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
            self.assertEqual(db.execute("SELECT seq,id,supersedes FROM events ORDER BY seq").fetchall(),
                             [(2, "e1", None), (4, "e2", None), (5, "e3", None),
                              (8, "e4", "e1"), (9, "e5", "e4")])
            self.assertEqual(db.execute("SELECT run_id,kind,event_id,body FROM dispatch_actions ORDER BY run_id").fetchall(),
                             [("r1", "follow", "e1", "Private rationale"), ("r2", "reuse", "e1", None),
                              ("r3", "correct", "e4", "Revised rationale")])
            self.assertEqual(db.execute("SELECT event_id,kind,body FROM work_records ORDER BY event_id").fetchall(),
                             [("e2", "create", None), ("e3", "follow", "Work update")])
            self.assertEqual(db.execute("SELECT * FROM event_corrections").fetchall(), [("e5", "Human correction")])
            revision = db.execute("SELECT revision FROM dispatcher_progress WHERE project='p'").fetchone()[0]
        store = Store(self.target, {"p": {"identity": "bot", "chat_id": "room"}})
        self.assertEqual(store.dispatcher("p")["revision"], revision)
        store.human_write("corrections", "p", dict(task_id="a", version=3, key="edit", body="Change"), "reviewer")
        reopened = Store(self.target, store.projects)
        self.assertEqual(reopened.dispatcher("p")["revision"], revision + 1)
        self.assertEqual(len(reopened.snapshot("p")["events"]), 6)

    def test_non_event_human_requests_and_same_run_reuse(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("INSERT INTO human_requests VALUES('p','note','h',?)", (json.dumps({"id": "n1"}),))
            payload = json.loads(db.execute("SELECT payload FROM receipts WHERE run_id='r3'").fetchone()[0])
            payload["actions"].append(dict(ref="again", kind="reuse", event_id="e4", task_id="b"))
            for disposition in payload["dispositions"]:
                disposition["actions"].append("again")
            db.execute("UPDATE receipts SET payload=? WHERE run_id='r3'", (json.dumps(payload),))
            db.commit()
        summary = migrate_events.migrate(self.source, self.target)
        self.assertEqual((summary["actions"], summary["events"]), (4, 5))
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM human_requests").fetchone(), (3,))
            self.assertEqual(db.execute("SELECT event_id,body FROM dispatch_actions WHERE ref='again'").fetchone(),
                             ("e4", None))

    def test_original_goal_and_custom_kind_survive(self):
        self.edit("""
            UPDATE events SET body='Original goal' WHERE id='e2';
            UPDATE events SET kind='custom-kind' WHERE id='e3';
        """)
        migrate_events.migrate(self.source, self.target)
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute("SELECT kind,body FROM work_records ORDER BY event_id").fetchall(),
                             [("create", "Original goal"), ("custom-kind", "Work update")])

    def test_fail_closed_without_disclosing_material_or_publishing_partial_data(self):
        self.edit("DELETE FROM developer_requests WHERE tool='append_task_event';")
        result = subprocess.run([sys.executable, "-m", "daisy_v2.migrate_events", str(self.source), str(self.target)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown event origin", result.stderr)
        self.assertNotIn("Private rationale", result.stderr)
        self.assertNotIn(str(self.source), result.stderr)
        self.assertFalse(self.target.exists())

    def test_rejects_ambiguous_or_inconsistent_data(self):
        for sql in (
            """INSERT INTO human_requests VALUES ('p','ambiguous','h','{"event_id":"e3","task_id":"a"}');""",
            "UPDATE events SET project='q' WHERE id='e2';",
            "DELETE FROM sources WHERE event_id='e1' AND message_id='m1';",
            "DELETE FROM receipts WHERE run_id='r1';",
            "UPDATE events SET supersedes='e5' WHERE id='e4';",
            "UPDATE runs SET state='leased' WHERE id='r1';",
            "UPDATE developer_sources SET actor='different';",
            "DELETE FROM task_agent_sources WHERE task_id='a';",
            "DELETE FROM task_history WHERE event_id='e1';",
            "CREATE TABLE dispatch_actions(event_id TEXT);",
            "PRAGMA user_version=2;",
        ):
            with self.subTest(sql=sql):
                path = self.source.with_name("case.sqlite3")
                path.write_bytes(self.source.read_bytes())
                with closing(sqlite3.connect(path)) as db:
                    db.executescript(sql)
                with self.assertRaises((migrate_events.MigrationError, sqlite3.Error)):
                    migrate_events.migrate(path, self.target)
                self.assertFalse(self.target.exists())

    def test_interruption_retry_and_no_overwrite(self):
        before = self.source.read_bytes()
        with self.assertRaises(migrate_events.MigrationError):
            migrate_events.migrate(self.source, str(self.source) + "-wal")
        with patch.object(migrate_events, "verify", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                migrate_events.migrate(self.source, self.target)
        self.assertEqual(before, self.source.read_bytes())
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.source.parent.iterdir()), [self.source])
        migrate_events.migrate(self.source, self.target)
        after = self.target.read_bytes()
        with self.assertRaises(migrate_events.MigrationError):
            migrate_events.migrate(self.source, self.target)
        with self.assertRaises(migrate_events.MigrationError):
            migrate_events.migrate(self.target, self.target.with_name("second.sqlite3"))
        self.assertEqual(after, self.target.read_bytes())

    def test_verify_fails_on_changed_identity_and_revision(self):
        migrate_events.migrate(self.source, self.target)
        with closing(sqlite3.connect(self.source)) as old, closing(sqlite3.connect(self.target)) as new:
            actions = migrate_events.dispatch_rows(old)
            for sql in ("UPDATE events SET created=100 WHERE id='e3'",
                        "UPDATE dispatcher_progress SET revision=revision+1",
                        "DELETE FROM sources WHERE event_id='e3'",
                        "UPDATE receipts SET body_hash='bad'"):
                with self.subTest(sql=sql):
                    new.execute(sql)
                    with self.assertRaises(migrate_events.MigrationError):
                        migrate_events.verify(old, new, actions)
                    new.rollback()
