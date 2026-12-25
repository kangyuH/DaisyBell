"""The timeline holds identity and ordering. Each producer owns its content."""

import json

EVENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, project TEXT NOT NULL, task_id TEXT NOT NULL,
 origin TEXT NOT NULL CHECK(origin IN ('dispatch','work','subtask','correction')),
 actor TEXT NOT NULL, created REAL NOT NULL, supersedes TEXT,
 UNIQUE(project,id), UNIQUE(supersedes),
 FOREIGN KEY(project,task_id) REFERENCES tasks(project,id),
 FOREIGN KEY(project,supersedes) REFERENCES events(project,id));
CREATE INDEX IF NOT EXISTS events_by_project_task ON events(project,task_id);
CREATE UNIQUE INDEX IF NOT EXISTS runs_by_project_id ON runs(project,id);
CREATE TABLE IF NOT EXISTS dispatch_actions(
 project TEXT NOT NULL, run_id TEXT NOT NULL, ref TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('create','follow','correct','reuse')),
 event_id TEXT NOT NULL, body TEXT,
 PRIMARY KEY(project,run_id,ref), CHECK((kind='reuse')=(body IS NULL)),
 FOREIGN KEY(project,run_id) REFERENCES runs(project,id),
 FOREIGN KEY(project,event_id) REFERENCES events(project,id));
CREATE UNIQUE INDEX IF NOT EXISTS dispatch_event_owner ON dispatch_actions(event_id) WHERE kind!='reuse';
CREATE TABLE IF NOT EXISTS work_records(
 event_id TEXT PRIMARY KEY REFERENCES events(id), source_id TEXT NOT NULL REFERENCES developer_sources(id),
 kind TEXT NOT NULL, body TEXT, evidence TEXT NOT NULL,
 CHECK(body IS NOT NULL OR kind='create'));
CREATE TABLE IF NOT EXISTS event_corrections(
 event_id TEXT PRIMARY KEY REFERENCES events(id), body TEXT NOT NULL);
"""

# A subtask's initial goal already lives in developer_task_specs. A migrated
# record can have a distinct historical value, which takes precedence.
_EVENT_JOINS = """
 FROM events e
 LEFT JOIN dispatch_actions a ON a.event_id=e.id AND a.kind!='reuse'
 LEFT JOIN work_records w ON w.event_id=e.id
 LEFT JOIN developer_task_specs t ON e.origin='subtask' AND t.project=e.project AND t.task_id=e.task_id
 LEFT JOIN event_corrections c ON c.event_id=e.id
"""
# V3 ledgers can predate tree skills. Check their original event owners before
# installing optional tables, so an incomplete restore still fails closed.
CHECK_OWNERS = "SELECT e.id,a.kind,w.kind,t.goal,c.body" + _EVENT_JOINS + " LIMIT 0"
_EVENT_JOINS += " LEFT JOIN task_initializations i ON i.event_id=e.id "
PUBLIC_EVENTS = """
 SELECT e.seq,e.id,e.project,e.task_id,e.origin,e.actor,e.created,e.supersedes,
        CASE WHEN i.event_id IS NOT NULL THEN 'initialize' ELSE coalesce(a.kind,w.kind,e.origin) END AS kind,
        i.child_task_id,coalesce(i.body,w.body,t.goal,c.body) AS body,
        w.evidence,w.source_id AS daisy_session_id
""" + _EVENT_JOINS

# Only the leased dispatcher's task_detail may read decision text. Expose
# replacement IDs even when the new owner belongs to a different task.
DISPATCHER_HISTORY = """
 SELECT e.id,e.project,e.task_id,coalesce(a.run_id,i.run_id) AS run_id,
        CASE WHEN i.event_id IS NOT NULL THEN 'initialize' ELSE coalesce(a.kind,w.kind,e.origin) END AS kind,
        i.child_task_id,
        coalesce(a.body,i.body,w.body,t.goal,c.body) AS body,e.actor,e.created,e.supersedes,
        (SELECT id FROM events newer WHERE newer.supersedes=e.id) AS superseded_by
""" + _EVENT_JOINS + " WHERE e.project=? AND e.task_id=?"
DISPATCHER_EVENTS = DISPATCHER_HISTORY + " ORDER BY e.seq"


def snapshot_events(db, project):
    sql = PUBLIC_EVENTS + " WHERE e.project=? ORDER BY e.seq"
    events = []
    for row in db.execute(sql, (project,)):
        event = dict(row)
        if event["child_task_id"] is None:
            del event["child_task_id"]
        if event["origin"] == "dispatch" and event["kind"] != "initialize":
            # The snapshot already has messages and source links.
            del event["body"]
        if event["evidence"] is None:
            del event["evidence"], event["daisy_session_id"]
        else:
            event["evidence"] = json.loads(event["evidence"])
        events.append(event)
    return events
