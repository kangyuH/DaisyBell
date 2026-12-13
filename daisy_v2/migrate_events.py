"""Migrate an offline ledger into a new, verified V3 file. Never modify the input."""

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from itertools import zip_longest
from pathlib import Path

from .events import EVENT_SCHEMA
from .store import SCHEMA


class MigrationError(ValueError):
    """Safe to display: diagnostics never include record contents or identifiers."""


def require(condition, reason):
    if not condition:
        raise MigrationError(reason)


def check_integrity(db):
    require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "integrity check failed")
    require(db.execute("PRAGMA foreign_key_check").fetchone() is None, "foreign key check failed")


def check_source(db):
    require(db.execute("PRAGMA user_version").fetchone()[0] == 0, "expected an unversioned legacy ledger")
    fields = [row[1] for row in db.execute("PRAGMA table_info(events)")]
    require(fields == ["id", "project", "task_id", "run_id", "kind", "body", "actor", "created", "supersedes"],
            "unsupported event schema")
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    require(not tables.intersection({"dispatch_actions", "work_records", "event_corrections"}),
            "incomplete or previously migrated ledger")
    check_integrity(db)
    require(not db.execute("SELECT 1 FROM runs WHERE state IN ('leased','running','claimed')").fetchone(),
            "unfinished dispatcher lease")
    require(not db.execute("""
        SELECT 1 FROM sources s LEFT JOIN events e ON e.id=s.event_id AND e.project=s.project
        WHERE e.id IS NULL LIMIT 1""").fetchone(), "invalid message source")
    require(not db.execute("""
        SELECT 1 FROM task_history h LEFT JOIN events e
        ON e.project=h.project AND e.task_id=h.task_id AND e.id=h.event_id
        WHERE h.event_id<>'seed' AND e.id IS NULL LIMIT 1""").fetchone(), "unresolved task history")
    require(not db.execute("""
        SELECT e.id FROM events e LEFT JOIN task_history h ON h.event_id=e.id
        GROUP BY e.id HAVING count(h.event_id)<>1 LIMIT 1""").fetchone(), "ambiguous event version")
    require(not db.execute("""
        SELECT 1 FROM events e LEFT JOIN events prior ON prior.id=e.supersedes
        AND prior.project=e.project AND prior.rowid<e.rowid
        WHERE e.supersedes IS NOT NULL AND prior.id IS NULL LIMIT 1""").fetchone(),
        "invalid correction chain")


def request_origins(db):
    origins = {}
    for project, actor, tool, response in db.execute("""
            SELECT project,actor,tool,response FROM developer_requests
            UNION ALL SELECT project,NULL,'correction',response FROM human_requests"""):
        result = json.loads(response)
        if "event_id" not in result:
            # Human requests may also refer to notes or retries. Any unclaimed
            # event still fails the ownership check when we copy the timeline.
            require(tool == "attach_task_source" or actor is None,
                    "missing event in request result")
            continue
        event_id = result["event_id"]
        require(event_id not in origins, "duplicate request attribution")
        if actor is None:
            origin = "correction"
        else:
            origin = {"create_subtask": "subtask", "append_task_event": "work"}.get(tool)
            require(origin, "unknown work request")
        origins[event_id] = (project, result["task_id"], actor, origin)
    return origins


def copy_events(old, new):
    requests = request_origins(old)
    counts = Counter()
    records = old.execute("""
        SELECT e.rowid,e.id,e.project,e.task_id,e.run_id,e.kind,e.body,e.actor,e.created,e.supersedes,
               d.source_id,d.evidence,s.actor,t.goal
          FROM events e
          LEFT JOIN developer_event_details d ON d.event_id=e.id
          LEFT JOIN task_agent_sources link
            ON link.source_id=d.source_id AND link.project=e.project AND link.task_id=e.task_id
          LEFT JOIN developer_sources s ON s.id=link.source_id AND s.project=e.project
          LEFT JOIN developer_task_specs t ON t.project=e.project AND t.task_id=e.task_id
         ORDER BY e.rowid""")
    for seq, eid, project, task, run, kind, body, actor, created, prior, source, evidence, owner, goal in records:
        request = requests.pop(eid, None)
        if run is not None:
            require(request is None and source is None and actor == "dispatcher", "conflicting dispatch origin")
            require(kind in ("create", "follow", "correct") and (kind == "correct") == (prior is not None),
                    "invalid dispatcher event")
            origin = "dispatch"
        else:
            require(request and request[:2] == (project, task), "unknown event origin")
            origin = request[3]
            if origin == "correction":
                require(source is None and kind == "correction", "conflicting correction origin")
                new.execute("INSERT INTO event_corrections(event_id,body) VALUES(?,?)", (eid, body))
            else:
                require(source and owner == actor == request[2] and prior is None, "invalid work session")
                require(isinstance(json.loads(evidence), list), "invalid work evidence")
                if origin == "subtask":
                    require(kind == "create" and goal is not None, "invalid subtask specification")
                    if goal == body:
                        body = None
                new.execute("""INSERT INTO work_records(event_id,source_id,kind,body,evidence)
                               VALUES(?,?,?,?,?)""", (eid, source, kind, body, evidence))
        new.execute("""INSERT INTO events(seq,id,project,task_id,origin,actor,created,supersedes)
                       VALUES(?,?,?,?,?,?,?,?)""", (seq, eid, project, task, origin, actor, created, prior))
        counts[origin] += 1
    require(not requests, "missing event for recorded request")
    return counts


def dispatch_rows(old):
    """Reconstruct each committed action, including reuse, from its original receipt."""
    sources = defaultdict(set)
    for eid, mid in old.execute("SELECT event_id,message_id FROM sources"):
        sources[eid].add(mid)
    actions = []
    for project, run, batch, reason, payload in old.execute("""
            SELECT c.project,c.run_id,r.batch_id,r.reason,c.payload FROM receipts c
            LEFT JOIN runs r ON r.id=c.run_id AND r.project=c.project"""):
        receipt = json.loads(payload)
        require(batch and (receipt["project"], receipt["run_id"], receipt["batch_id"]) == (project, run, batch),
                "receipt does not match run")
        members = {r[0] for r in old.execute(
            "SELECT message_id FROM members WHERE project=? AND batch_id=?", (project, batch))}
        links = defaultdict(set)
        for disposition in receipt["dispositions"]:
            mid = disposition["message_id"]
            require(mid in members, "unexpected receipt member")
            members.remove(mid)
            for ref in disposition.get("actions") or []:
                links[ref].add(mid)
        require(not members, "receipt coverage incomplete")
        created = set()
        for item in receipt["actions"]:
            ref, kind, eid = item["ref"], item["kind"], item["event_id"]
            row = old.execute("""
                SELECT e.task_id,e.run_id,e.kind,e.body,r.batch_id FROM events e
                JOIN runs r ON r.id=e.run_id AND r.project=e.project
                WHERE e.project=? AND e.id=?""", (project, eid)).fetchone()
            require(row and row[0] == item["task_id"] and row[4] == batch, "unresolved receipt action")
            require(sources[eid] and links.pop(ref, None) == sources[eid], "receipt sources differ")
            if kind == "reuse":
                # The original transaction can see events created by earlier
                # actions in this same rerun.
                require(reason == "rerun" and (row[1] != run or eid in created), "invalid reuse")
                body = None
            else:
                require(row[1:3] == (run, kind), "conflicting receipt action")
                body = row[3]
                created.add(eid)
            actions.append((project, run, ref, kind, eid, body))
        require(not links, "unknown disposition reference")
    return actions


def compare(left, right, label):
    if any(a != b for a, b in zip_longest(left, right)):
        raise MigrationError("verification mismatch: " + label)


def verify(old, new, actions):
    check_integrity(new)
    require(new.execute("PRAGMA user_version").fetchone()[0] == 3, "missing V3 schema marker")
    for name in ("tasks", "task_history", "sources", "receipts", "developer_requests",
                 "human_requests", "dispatcher_progress", "developer_sources", "task_agent_sources",
                 "developer_task_specs", "messages", "members", "runs", "notes"):
        sql = f"SELECT rowid,* FROM {name} ORDER BY rowid"
        compare(old.execute(sql), new.execute(sql), name)
    compare(old.execute("SELECT event_id,source_id,evidence FROM developer_event_details ORDER BY event_id"),
            new.execute("SELECT event_id,source_id,evidence FROM work_records ORDER BY event_id"),
            "work sources and evidence")
    compare(sorted(actions), new.execute("""
        SELECT project,run_id,ref,kind,event_id,body FROM dispatch_actions ORDER BY project,run_id,ref"""),
        "dispatch actions")
    # Reconstruct every old event from its domain owner, in the original cursor order.
    compare(old.execute("SELECT rowid,* FROM events ORDER BY rowid"), new.execute("""
        SELECT e.seq,e.id,e.project,e.task_id,a.run_id,
               CASE WHEN e.origin='correction' THEN 'correction' ELSE coalesce(a.kind,w.kind) END,
               CASE e.origin WHEN 'dispatch' THEN a.body WHEN 'correction' THEN c.body
                    WHEN 'subtask' THEN coalesce(w.body,t.goal) WHEN 'work' THEN w.body END,
               e.actor,e.created,e.supersedes
          FROM events e
          LEFT JOIN dispatch_actions a ON a.event_id=e.id AND a.kind<>'reuse'
          LEFT JOIN work_records w ON w.event_id=e.id
          LEFT JOIN developer_task_specs t ON t.project=e.project AND t.task_id=e.task_id
          LEFT JOIN event_corrections c ON c.event_id=e.id
         ORDER BY e.seq"""), "event round trip")


def convert(old, new):
    old.execute("PRAGMA query_only=ON")
    old.execute("BEGIN")
    check_source(old)
    old.backup(new)
    new.execute("PRAGMA journal_mode=DELETE")
    new.execute("PRAGMA secure_delete=ON")
    # The copy is private until verification completes. Preserve references to events(id)
    # during replacement and restore the revision trigger only after importing history.
    new.execute("PRAGMA foreign_keys=OFF")
    new.executescript("""
        BEGIN IMMEDIATE;
        DROP TABLE developer_event_details;
        DROP TABLE events;
    """ + EVENT_SCHEMA)
    counts = copy_events(old, new)
    actions = dispatch_rows(old)
    new.executemany("""INSERT INTO dispatch_actions(project,run_id,ref,kind,event_id,body)
                       VALUES(?,?,?,?,?,?)""", actions)
    new.commit()
    new.execute("PRAGMA foreign_keys=ON")
    new.executescript(SCHEMA)
    verify(old, new, actions)
    return {"version": 3, "events": sum(counts.values()), "origins": dict(counts),
            "actions": len(actions), "sources": new.execute("SELECT count(*) FROM sources").fetchone()[0]}


def migrate(source, destination):
    source = Path(source).resolve(strict=True)
    target = Path(destination).absolute()
    require(source.is_file(), "expected a source file")
    require(target.resolve() not in {Path(str(source) + suffix) for suffix in ("-wal", "-shm", "-journal")},
            "destination conflicts with source sidecar")
    require(not any(os.path.lexists(str(target) + suffix) for suffix in ("", "-wal", "-shm", "-journal")),
            "destination or sidecar already exists")
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".event-migration-") as directory:
        candidate = Path(directory) / "ledger.sqlite3"
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as old:
            with closing(sqlite3.connect(candidate)) as new:
                summary = convert(old, new)
        candidate.chmod(0o600)
        # Atomic publication on the same filesystem, without replacing a concurrent result.
        os.link(candidate, target)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", metavar="SOURCE")
    parser.add_argument("destination", metavar="DESTINATION")
    args = parser.parse_args()
    try:
        summary = migrate(args.source, args.destination)
    except MigrationError as exc:
        print(f"Migration blocked: {exc}", file=sys.stderr)
        return 1
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
        print("Migration failed: check ledger format, integrity and file access", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
