"""Optional extension of the task ledger. No changes to dispatch runs or source records."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_roots(device TEXT PRIMARY KEY,root TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS session_defaults(project TEXT PRIMARY KEY,device TEXT NOT NULL,agent TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task_spaces(
 project TEXT NOT NULL,task_id TEXT NOT NULL,device TEXT NOT NULL,root TEXT NOT NULL,
 mounts TEXT NOT NULL,readonly INTEGER NOT NULL DEFAULT 1,revision INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(project,task_id,device), FOREIGN KEY(project,task_id) REFERENCES tasks(project,id));
CREATE TABLE IF NOT EXISTS session_changes(
 project TEXT NOT NULL,task_id TEXT NOT NULL,device TEXT NOT NULL,action TEXT NOT NULL,
 value TEXT NOT NULL,actor TEXT NOT NULL,created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS task_sessions(
 id TEXT PRIMARY KEY,project TEXT NOT NULL,task_id TEXT NOT NULL,device TEXT NOT NULL,agent TEXT NOT NULL,
 model TEXT NOT NULL,effort TEXT NOT NULL,thread_id TEXT,actor TEXT NOT NULL,created REAL NOT NULL,
 fingerprint TEXT NOT NULL, UNIQUE(device,thread_id),UNIQUE(id,project,task_id,device),
 FOREIGN KEY(project,task_id,device) REFERENCES task_spaces(project,task_id,device));
CREATE INDEX IF NOT EXISTS by_task_session ON task_sessions(project,task_id);
CREATE TABLE IF NOT EXISTS task_turns(
 id TEXT PRIMARY KEY,project TEXT NOT NULL,task_id TEXT NOT NULL,device TEXT NOT NULL,session_id TEXT NOT NULL,
 fingerprint TEXT NOT NULL,actor TEXT NOT NULL,created REAL NOT NULL,ended REAL,model TEXT NOT NULL,
 effort TEXT NOT NULL,readonly INTEGER NOT NULL,revision INTEGER NOT NULL,prompt TEXT NOT NULL,
 files TEXT NOT NULL,answer TEXT NOT NULL DEFAULT '',usage TEXT,status TEXT NOT NULL,
 FOREIGN KEY(session_id,project,task_id,device) REFERENCES task_sessions(id,project,task_id,device));
CREATE UNIQUE INDEX IF NOT EXISTS active_task_turn ON task_turns(project,task_id,device) WHERE status='running';
CREATE INDEX IF NOT EXISTS by_task_turn ON task_turns(session_id,created);
CREATE TABLE IF NOT EXISTS task_handoffs(
 turn_id TEXT PRIMARY KEY REFERENCES task_turns(id),actor TEXT NOT NULL,summary TEXT NOT NULL,created REAL NOT NULL);
"""
