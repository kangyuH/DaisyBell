PRAGMA foreign_keys=ON;
CREATE TABLE config (
  project_id TEXT NOT NULL, platform TEXT NOT NULL, scope TEXT NOT NULL, dispatcher_scope TEXT NOT NULL,
  tracking_start INTEGER NOT NULL, revision INTEGER NOT NULL, material TEXT NOT NULL, cursor_secret TEXT NOT NULL
);
CREATE TABLE messages (
  message_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, platform TEXT NOT NULL, scope TEXT NOT NULL,
  ori_id TEXT NOT NULL, chat_id TEXT NOT NULL, thread_id TEXT, reply_ori_id TEXT, visible_pos INTEGER UNIQUE NOT NULL,
  sent_at INTEGER NOT NULL, payload TEXT NOT NULL, UNIQUE(platform,scope,ori_id)
);
CREATE INDEX thread_messages ON messages(project_id,platform,scope,chat_id,thread_id,visible_pos);
CREATE TABLE observations (
  pos INTEGER PRIMARY KEY, message_id TEXT NOT NULL REFERENCES messages, bot TEXT, notification TEXT, trigger INTEGER NOT NULL
);
CREATE TABLE wake_matches (pos INTEGER PRIMARY KEY REFERENCES observations(pos), recipients TEXT NOT NULL);
CREATE TABLE wakeups (
  dispatcher_scope TEXT NOT NULL, anchor_id TEXT NOT NULL REFERENCES messages, visible_through INTEGER NOT NULL,
  PRIMARY KEY(dispatcher_scope,anchor_id)
);
CREATE TABLE tasks (
  task_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, parent_id TEXT REFERENCES tasks, title TEXT NOT NULL,
  version INTEGER NOT NULL, container_key TEXT, UNIQUE(project_id,parent_id,container_key)
);
CREATE UNIQUE INDEX root ON tasks(project_id) WHERE parent_id IS NULL;
CREATE INDEX children ON tasks(parent_id);
CREATE TABLE agent_sessions (
  session_id TEXT PRIMARY KEY, runtime TEXT NOT NULL, role TEXT NOT NULL, metadata TEXT NOT NULL
);
CREATE TABLE dispatch_batches (
  batch_id TEXT PRIMARY KEY, dispatcher_scope TEXT NOT NULL, anchor_id TEXT NOT NULL REFERENCES messages,
  visible_through INTEGER NOT NULL, thread_id TEXT, base_revision INTEGER NOT NULL, final_revision INTEGER,
  status TEXT NOT NULL, generation INTEGER NOT NULL, session_id TEXT REFERENCES agent_sessions,
  request_key TEXT, request_hash TEXT, receipt TEXT, UNIQUE(dispatcher_scope,anchor_id)
);
CREATE TABLE batch_messages (
  batch_id TEXT NOT NULL REFERENCES dispatch_batches, message_id TEXT NOT NULL REFERENCES messages,
  position INTEGER NOT NULL, PRIMARY KEY(batch_id,message_id), UNIQUE(batch_id,position)
);
CREATE TABLE attempts (
  session_id TEXT PRIMARY KEY REFERENCES agent_sessions, batch_id TEXT NOT NULL REFERENCES dispatch_batches,
  generation INTEGER NOT NULL, status TEXT NOT NULL, reason TEXT, started_at TEXT NOT NULL, ended_at TEXT
);
CREATE TABLE session_reads (
  session_id TEXT NOT NULL REFERENCES agent_sessions, item TEXT NOT NULL, PRIMARY KEY(session_id,item)
);
CREATE TABLE history_reads (
  seq INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES agent_sessions, message_ids TEXT NOT NULL,
  count INTEGER NOT NULL, elapsed_ms INTEGER NOT NULL
);
CREATE TABLE task_sessions (
  task_id TEXT NOT NULL REFERENCES tasks, session_id TEXT NOT NULL REFERENCES agent_sessions,
  PRIMARY KEY(task_id,session_id)
);
CREATE TABLE task_events (
  seq INTEGER PRIMARY KEY, event_id TEXT UNIQUE NOT NULL, task_id TEXT NOT NULL REFERENCES tasks,
  revision INTEGER NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, recorded_by TEXT NOT NULL,
  recorded_at TEXT NOT NULL, session_id TEXT REFERENCES agent_sessions, batch_id TEXT REFERENCES dispatch_batches,
  action_key TEXT, refs TEXT NOT NULL, UNIQUE(batch_id,action_key)
);
CREATE INDEX task_timeline ON task_events(task_id,seq);
CREATE TABLE event_messages (
  event_id TEXT NOT NULL REFERENCES task_events(event_id), message_id TEXT NOT NULL REFERENCES messages,
  PRIMARY KEY(event_id,message_id)
);
CREATE INDEX message_events ON event_messages(message_id,event_id);
CREATE TABLE event_relations (
  event_id TEXT PRIMARY KEY REFERENCES task_events(event_id), kind TEXT NOT NULL,
  target_event_id TEXT NOT NULL REFERENCES task_events(event_id), target_message_id TEXT REFERENCES messages
);
CREATE INDEX corrected_events ON event_relations(target_event_id);
CREATE TABLE event_refs (
  event_id TEXT NOT NULL REFERENCES task_events(event_id), kind TEXT NOT NULL, key TEXT NOT NULL,
  PRIMARY KEY(event_id,kind,key)
);
CREATE INDEX ref_lookup ON event_refs(kind,key);
CREATE TABLE task_versions (
  event_id TEXT PRIMARY KEY REFERENCES task_events(event_id), task_id TEXT NOT NULL REFERENCES tasks,
  revision INTEGER NOT NULL, version INTEGER NOT NULL, parent_id TEXT, title TEXT NOT NULL, UNIQUE(task_id,version)
);
CREATE TABLE message_receipts (
  dispatcher_scope TEXT NOT NULL, message_id TEXT NOT NULL REFERENCES messages, batch_id TEXT NOT NULL REFERENCES dispatch_batches,
  outcome TEXT NOT NULL, reason TEXT, PRIMARY KEY(dispatcher_scope,message_id)
);
CREATE TABLE outbox (
  outbox_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES dispatch_batches, purpose TEXT NOT NULL,
  payload TEXT NOT NULL, UNIQUE(batch_id,purpose)
);
CREATE TABLE observation_requests (request_key TEXT PRIMARY KEY, request_hash TEXT NOT NULL, event_id TEXT NOT NULL REFERENCES task_events(event_id));

-- An event's version snapshot seals its sources, structured references and correction relation.
-- Later maintenance expresses a new fact with a new event and a typed relation.
CREATE TRIGGER seal_event_sources BEFORE INSERT ON event_messages
WHEN EXISTS (SELECT 1 FROM task_versions WHERE event_id=NEW.event_id)
BEGIN SELECT RAISE(ABORT,'sources of an existing event are sealed'); END;
CREATE TRIGGER seal_event_refs BEFORE INSERT ON event_refs
WHEN EXISTS (SELECT 1 FROM task_versions WHERE event_id=NEW.event_id)
BEGIN SELECT RAISE(ABORT,'references of an existing event are sealed'); END;
CREATE TRIGGER seal_event_relations BEFORE INSERT ON event_relations
WHEN EXISTS (SELECT 1 FROM task_versions WHERE event_id=NEW.event_id)
BEGIN SELECT RAISE(ABORT,'relations of an existing event are sealed'); END;
