"""SQLite domain state. Each mutation uses its own immediate transaction."""

import hashlib
import json
import logging
import secrets
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager

from . import classification, dispatch_context, fragments, task_tree, wiki
from .events import CHECK_OWNERS, DISPATCHER_EVENTS, DISPATCHER_HISTORY, EVENT_SCHEMA, snapshot_events


class Problem(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.status = code, status


def fail(code, message, status=400):
    raise Problem(code, message, status)


def need(value, name):
    if not isinstance(value, str) or not value.strip():
        fail("invalid_input", f"{name} must be a non-empty string")
    return value


def ident(prefix):
    return prefix + "_" + uuid.uuid4().hex


def packed(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def allrows(db, sql, params=()):
    return [dict(r) for r in db.execute(sql, params)]


def one(db, sql, params=(), what="record"):
    row = db.execute(sql, params).fetchone()
    if row is None:
        fail("not_found", f"{what} not found", 404)
    return dict(row)


OUTBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS lark_outbox (
 project TEXT,request_key TEXT,fingerprint TEXT NOT NULL,actor TEXT NOT NULL,
 identity TEXT NOT NULL,chat_id TEXT NOT NULL,reply_to TEXT,status TEXT NOT NULL,
 message_id TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(project,request_key));
CREATE TABLE IF NOT EXISTS lark_outbox_errors (
 project TEXT NOT NULL,request_key TEXT NOT NULL,diagnostic TEXT NOT NULL,
 PRIMARY KEY(project,request_key),
 FOREIGN KEY(project,request_key) REFERENCES lark_outbox(project,request_key));
CREATE TABLE IF NOT EXISTS lark_outbox_tasks (
 project TEXT NOT NULL,request_key TEXT NOT NULL,task_id TEXT NOT NULL,
 PRIMARY KEY(project,request_key),
 FOREIGN KEY(project,request_key) REFERENCES lark_outbox(project,request_key),
 FOREIGN KEY(project,task_id) REFERENCES tasks(project,id));
CREATE INDEX IF NOT EXISTS lark_outbox_by_message ON lark_outbox(project,identity,chat_id,message_id)
 WHERE status='sent';
CREATE INDEX IF NOT EXISTS lark_outbox_tasks_by_task ON lark_outbox_tasks(project,task_id);
"""


SCHEMA = """
CREATE TABLE IF NOT EXISTS seed_init(project TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS dispatcher_settings(
 project TEXT PRIMARY KEY, debug_enabled INTEGER NOT NULL DEFAULT 0, runtime TEXT,
 paused INTEGER NOT NULL DEFAULT 0, step_run TEXT REFERENCES runs(id));
CREATE TABLE IF NOT EXISTS sender_names(
 project TEXT NOT NULL, identity TEXT NOT NULL, chat_id TEXT NOT NULL, id TEXT NOT NULL, name TEXT NOT NULL,
 PRIMARY KEY(project,identity,chat_id,id));
CREATE TABLE IF NOT EXISTS dispatcher_progress(project TEXT PRIMARY KEY, revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS dispatcher_steps(
 project TEXT NOT NULL, key TEXT NOT NULL, run_id TEXT NOT NULL REFERENCES runs(id),
 PRIMARY KEY(project,key));
CREATE TABLE IF NOT EXISTS read_members(session_hash TEXT NOT NULL,message_id TEXT NOT NULL,PRIMARY KEY(session_hash,message_id));
CREATE TABLE IF NOT EXISTS messages(
 seq INTEGER PRIMARY KEY, project TEXT NOT NULL, id TEXT NOT NULL, identity TEXT NOT NULL,
 chat_id TEXT NOT NULL, topic_id TEXT, sender TEXT, text TEXT NOT NULL, reply_to TEXT,
 platform_ts TEXT, received REAL NOT NULL, UNIQUE(project,id));
CREATE INDEX IF NOT EXISTS scope_messages ON messages(project,chat_id,topic_id,seq);
CREATE TABLE IF NOT EXISTS message_details(project TEXT NOT NULL,id TEXT NOT NULL,mentions TEXT NOT NULL,root_id TEXT,
 PRIMARY KEY(project,id),FOREIGN KEY(project,id) REFERENCES messages(project,id));
CREATE TABLE IF NOT EXISTS archived_task_sends(
 project TEXT NOT NULL,message_id TEXT NOT NULL,PRIMARY KEY(project,message_id),
 FOREIGN KEY(project,message_id) REFERENCES messages(project,id));
CREATE TABLE IF NOT EXISTS platform_messages(project TEXT NOT NULL,identity TEXT NOT NULL,platform_id TEXT NOT NULL,
 canonical_id TEXT NOT NULL,PRIMARY KEY(project,identity,platform_id),UNIQUE(project,canonical_id));
CREATE TABLE IF NOT EXISTS retry_log(id INTEGER PRIMARY KEY,project TEXT NOT NULL,run_id TEXT NOT NULL,
 actor TEXT NOT NULL,reason TEXT NOT NULL,created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS observations(id INTEGER PRIMARY KEY,project TEXT NOT NULL,
 message_id TEXT NOT NULL,identity TEXT NOT NULL,received REAL NOT NULL);
CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY,project TEXT NOT NULL,anchor TEXT NOT NULL,
 topic_id TEXT,chat_id TEXT NOT NULL,cutoff INTEGER NOT NULL,predecessor TEXT,created REAL NOT NULL,
 UNIQUE(project,anchor));
CREATE TABLE IF NOT EXISTS members(project TEXT NOT NULL,batch_id TEXT NOT NULL REFERENCES batches(id),
 message_id TEXT NOT NULL,position INTEGER NOT NULL,PRIMARY KEY(project,message_id),
 UNIQUE(batch_id,position),FOREIGN KEY(project,message_id) REFERENCES messages(project,id));
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,project TEXT NOT NULL,batch_id TEXT NOT NULL REFERENCES batches(id),
 queue TEXT NOT NULL DEFAULT 'messages',reason TEXT NOT NULL,instruction TEXT NOT NULL,
 previous_run_id TEXT,request_key TEXT,request_hash TEXT,actor TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'ready',owner TEXT,daemon TEXT,lease_hash TEXT,session_hash TEXT,
 expires_at REAL,attempts INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL,updated REAL NOT NULL,error TEXT,
 knowledge TEXT,knowledge_version TEXT,started REAL,UNIQUE(project,request_key));
CREATE TABLE IF NOT EXISTS run_users(
 run_id TEXT PRIMARY KEY REFERENCES runs(id), user_id TEXT NOT NULL, name TEXT);
CREATE TABLE IF NOT EXISTS run_bots(
 run_id TEXT PRIMARY KEY REFERENCES runs(id), bot_id TEXT NOT NULL, name TEXT);
CREATE INDEX IF NOT EXISTS candidate ON runs(project,queue,state);
CREATE INDEX IF NOT EXISTS session_key ON runs(session_hash);
CREATE UNIQUE INDEX IF NOT EXISTS first_run ON runs(batch_id) WHERE reason='mention';
CREATE TABLE IF NOT EXISTS lease_history(id INTEGER PRIMARY KEY,run_id TEXT NOT NULL,owner TEXT NOT NULL,
 daemon TEXT NOT NULL,started REAL NOT NULL);
CREATE TABLE IF NOT EXISTS attempt_details(
 attempt_id INTEGER PRIMARY KEY REFERENCES lease_history(id),product TEXT,skill_version TEXT,session_id TEXT,
 session_started REAL,ended REAL,outcome TEXT,exit_code INTEGER);
CREATE INDEX IF NOT EXISTS lease_run ON lease_history(run_id,id);
CREATE TABLE IF NOT EXISTS tasks(id TEXT NOT NULL,project TEXT NOT NULL,title TEXT NOT NULL,parent_id TEXT,
 version INTEGER NOT NULL,status TEXT NOT NULL,PRIMARY KEY(project,id),FOREIGN KEY(project,parent_id) REFERENCES tasks(project,id));
""" + EVENT_SCHEMA + """
CREATE TABLE IF NOT EXISTS sources(event_id TEXT NOT NULL REFERENCES events(id),project TEXT NOT NULL,message_id TEXT NOT NULL,
 PRIMARY KEY(event_id,message_id),FOREIGN KEY(project,message_id) REFERENCES messages(project,id));
CREATE TABLE IF NOT EXISTS task_history(project TEXT NOT NULL,task_id TEXT NOT NULL,version INTEGER NOT NULL,
 title TEXT NOT NULL,parent_id TEXT,status TEXT NOT NULL,event_id TEXT NOT NULL,created REAL NOT NULL,PRIMARY KEY(project,task_id,version));
CREATE TABLE IF NOT EXISTS receipts(run_id TEXT PRIMARY KEY REFERENCES runs(id),project TEXT NOT NULL,
 request_key TEXT NOT NULL,body_hash TEXT NOT NULL,payload TEXT NOT NULL,created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS notes(id TEXT PRIMARY KEY,project TEXT NOT NULL,kind TEXT NOT NULL,
 target_id TEXT NOT NULL,body TEXT NOT NULL,actor TEXT NOT NULL,created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS developer_task_specs(
 project TEXT NOT NULL,task_id TEXT NOT NULL,goal TEXT NOT NULL,acceptance TEXT NOT NULL,
 PRIMARY KEY(project,task_id), FOREIGN KEY(project,task_id) REFERENCES tasks(project,id));
CREATE TABLE IF NOT EXISTS developer_sources(
 id TEXT PRIMARY KEY,project TEXT NOT NULL,actor TEXT NOT NULL,source_agent TEXT NOT NULL,session_id TEXT NOT NULL,
 UNIQUE(project,actor,source_agent,session_id), UNIQUE(project,id));
CREATE TABLE IF NOT EXISTS task_agent_sources(
 project TEXT NOT NULL,task_id TEXT NOT NULL,source_id TEXT NOT NULL,created REAL NOT NULL,
 PRIMARY KEY(project,task_id,source_id), FOREIGN KEY(project,task_id) REFERENCES tasks(project,id),
 FOREIGN KEY(project,source_id) REFERENCES developer_sources(project,id));
CREATE TABLE IF NOT EXISTS developer_requests(
 project TEXT NOT NULL,actor TEXT NOT NULL,tool TEXT NOT NULL,request_key TEXT NOT NULL,
 fingerprint TEXT NOT NULL,response TEXT NOT NULL,PRIMARY KEY(project,actor,tool,request_key));
CREATE TABLE IF NOT EXISTS deliveries(
 id TEXT PRIMARY KEY, project TEXT NOT NULL, task_id TEXT NOT NULL, actor TEXT NOT NULL,
 source_seq INTEGER NOT NULL, route TEXT NOT NULL, draft TEXT, created REAL NOT NULL, expires REAL NOT NULL,
 fingerprint TEXT UNIQUE, request_key TEXT UNIQUE, duplicate_of TEXT REFERENCES deliveries(id),
 FOREIGN KEY(project,task_id) REFERENCES tasks(project,id));
CREATE INDEX IF NOT EXISTS deliveries_task ON deliveries(project,task_id,created);
CREATE INDEX IF NOT EXISTS delivery_duplicates ON deliveries(duplicate_of) WHERE duplicate_of IS NOT NULL;
CREATE INDEX IF NOT EXISTS deliveries_expiry ON deliveries(expires) WHERE request_key IS NULL;
CREATE TABLE IF NOT EXISTS delivery_files(
 delivery_id TEXT REFERENCES deliveries(id) ON DELETE CASCADE, slot INTEGER NOT NULL, name TEXT NOT NULL,
 generation INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL, ticket_hash TEXT UNIQUE, issuer TEXT,
 deadline REAL, file_key TEXT, size_bytes INTEGER, sha256 TEXT, receipt_hash TEXT, diagnostic TEXT,
 PRIMARY KEY(delivery_id,slot));
CREATE TABLE IF NOT EXISTS human_requests(project TEXT NOT NULL,key TEXT NOT NULL,fingerprint TEXT NOT NULL,
 response TEXT NOT NULL,PRIMARY KEY(project,key));
""" + fragments.SCHEMA + OUTBOX_SCHEMA + wiki.SCHEMA + classification.SCHEMA + task_tree.SCHEMA + "\nPRAGMA user_version=3;\n"


# The workbench polls this per-project counter. Update it in the same transaction
# as each visible change, including a no-op receipt. Lease renewal is not a change.
for table, operation, trigger in (
    ("messages", "INSERT", "message"),
    ("sender_names", "INSERT", "sender_name"),
    ("runs", "INSERT", "new_run"),
    ("runs", "UPDATE OF state,attempts", "run_state"),
    ("receipts", "INSERT", "receipt"),
    ("events", "INSERT", "event"),
    ("notes", "INSERT", "note"),
    ("task_agent_sources", "INSERT", "task_source"),
):
    SCHEMA += f"""
CREATE TRIGGER IF NOT EXISTS dispatcher_progress_{trigger} AFTER {operation} ON {table}
BEGIN
    INSERT INTO dispatcher_progress(project,revision) VALUES(NEW.project,1)
    ON CONFLICT(project) DO UPDATE SET revision=revision+1;
END;
"""

ENTRY_PATTERN = r"^[a-z][a-z0-9_-]{0,31}$"
MAX_ENTRIES = 32
LEGACY_ENTRIES = ("pi", "cursor-cli")
LEGACY_PRODUCTS = (*LEGACY_ENTRIES, "fixture")


def daemon_entries(args):
    if "entries" not in args:
        return LEGACY_ENTRIES
    entries = args["entries"]
    if (
        not isinstance(entries, list)
        or not 1 <= len(entries) <= MAX_ENTRIES
        or any(not isinstance(e, str) or not re.fullmatch(ENTRY_PATTERN, e) for e in entries)
        or len(set(entries)) != len(entries)
    ):
        fail("invalid_input", "expected a bounded list of unique entry aliases")
    return tuple(entries)


class Store:
    def __init__(self, path, projects, lease_seconds=90, clock=time.time):
        self.path, self.projects, self.clock = str(path), projects, clock
        self.lease_seconds = float(lease_seconds)
        if not 0 < self.lease_seconds <= 86400:
            raise ValueError("invalid lease_seconds")
        # Advisory UI cache only. Each claim must supply its own capabilities.
        self._entry_reports = {}
        self.edition_readers = {}
        self.wiki_releases = {}
        self.managed_wikis = {}
        self.represented_users = {}
        self.tree_skills = {}
        self._entry_lock = threading.Lock()
        self._entry_ttl = max(30, 2 * self.lease_seconds)
        bindings = []
        for project, config in projects.items():
            if "tree_skill" in config:
                self.tree_skills[project] = task_tree.load(config["tree_skill"])
            if "wiki_workspace" in config:
                spec = config["wiki_workspace"]
                if (not isinstance(spec, dict) or not {"library", "directory"} <= spec.keys()
                        or spec.keys() - {"library", "directory", "title", "dispatch"}
                        or not isinstance(spec["directory"], str)
                        or type(spec.get("dispatch", False)) is not bool):
                    raise ValueError("invalid project Wiki settings")
            if ("wiki" in config or config.get("wiki_workspace", {}).get("dispatch")) and "represented_user" not in config:
                raise ValueError("Wiki dispatch requires a represented_user")
            if "represented_user" in config:
                self.represented_users[project] = dispatch_context.principal(
                    config["represented_user"], "represented_user")
            for b in config.get("bindings", [config]):
                if "represented_bot" in b:
                    bot = dispatch_context.principal(b["represented_bot"], "represented_bot")
                    if bot["id"] == self.represented_users.get(project, {}).get("id"):
                        raise ValueError("represented user and bot must be distinct")
                    b = dict(b, represented_bot=bot)
                elif config.get("wiki_workspace", {}).get("dispatch") is True:
                    raise ValueError("each dispatch binding requires a represented_bot")
                bindings.append((b["identity"], b["chat_id"], project, b))
        if len({x[:2] for x in bindings}) != len(bindings):
            raise ValueError("ambiguous project binding")
        self.bindings = {(i, c): (p, b) for i, c, p, b in bindings}
        db = sqlite3.connect(self.path)
        try:
            version, initialized = db.execute(
                """SELECT user_version, EXISTS(SELECT 1 FROM sqlite_master WHERE type='table')
                   FROM pragma_user_version"""
            ).fetchone()
            if version != 3 and (version or initialized):
                raise ValueError("V3 ledger required. Run python3 -m daisy_v2.migrate_events offline")
            if version == 3:
                # Never silently rebuild missing owners of historical data.
                db.execute(CHECK_OWNERS)
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
        finally:
            db.close()
        with self.connection(True) as db:
            # Older databases used the platform ID directly as their local message ID.
            db.execute("""INSERT OR IGNORE INTO platform_messages(project,identity,platform_id,canonical_id)
                SELECT project,identity,id,id FROM messages ORDER BY seq""")
            for project, config in projects.items():
                workspace = config.get("wiki_workspace")
                if workspace is not None:
                    library = workspace["library"]
                    if not wiki.key(library) or "wiki" in config:
                        raise ValueError("inconsistent workspace library")
                    wiki.check_time_zone(config.get("time_zone", "UTC"))
                    self.managed_wikis[project] = library
                managed = db.execute("SELECT library FROM wiki_workspaces WHERE project=?", (project,)).fetchone()
                if managed:
                    self.managed_wikis[project] = managed[0]
                    if workspace is not None and library != managed[0]:
                        raise ValueError("an existing Wiki binding cannot be replaced")
                if "wiki" in config:
                    if managed:
                        raise ValueError("cannot replace a managed Wiki with a file")
                    wiki.check_time_zone(config.get("time_zone", "UTC"))
                    self.wiki_releases[project] = wiki.install(db, project, config["wiki"])
                if db.execute(
                    "SELECT 1 FROM seed_init WHERE project=?", (project,)
                ).fetchone():
                    continue
                pending = list(config.get("seed_tasks", []))
                while pending:
                    remaining = []
                    for t in pending:
                        parent = t.get("parent_id")
                        if (
                            parent
                            and not db.execute(
                                "SELECT 1 FROM tasks WHERE project=? AND id=?",
                                (project, parent),
                            ).fetchone()
                        ):
                            remaining.append(t)
                            continue
                        db.execute(
                            "INSERT INTO tasks VALUES(?,?,?,?,?,?)",
                            (
                                need(t["id"], "id"),
                                project,
                                need(t["title"], "title"),
                                parent,
                                t.get("version", 1),
                                t.get("status", "open"),
                            ),
                        )
                        db.execute(
                            """INSERT INTO task_history SELECT project,id,version,title,parent_id,status,'seed',?
                            FROM tasks WHERE project=? AND id=?""",
                            (self.clock(), project, t["id"]),
                        )
                    if len(remaining) == len(pending):
                        raise ValueError(
                            "seed tasks reference a missing or cyclic parent"
                        )
                    pending = remaining
                db.execute("INSERT INTO seed_init VALUES(?)", (project,))

    @contextmanager
    def connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def save_sender_names(self, project, identity, chat, names):
        with self.connection(True) as db:
            db.executemany(
                "INSERT OR IGNORE INTO sender_names(project,identity,chat_id,id,name) VALUES(?,?,?,?,?)",
                ((project, identity, chat, sender, name) for sender, name in names.items()),
            )

    @staticmethod
    def display_name_entries(db, project):
        return allrows(db, "SELECT identity,chat_id,id,name FROM sender_names "
                           "WHERE project=? ORDER BY identity,chat_id,id", (project,))

    def ingest(self, msg, allowed, *, on_sender=None):
        chat = need(msg.get("chat_id"), "chat_id")
        identity = need(msg.get("identity"), "identity")
        platform_id = need(msg.get("message_id"), "message_id")
        text = msg.get("text")
        if not isinstance(text, str):
            fail("invalid_input", "text must be a string")
        match = self.bindings.get((identity, chat))
        if match is None or match[0] not in allowed:
            fail("forbidden", "unbound identity or project", 403)
        project, binding = match
        mentions = msg.get("mentions", [])
        if not isinstance(mentions, list) or not all(
            isinstance(x, str) for x in mentions
        ):
            fail("invalid_input", "mentions must be an array of identity IDs")
        topic = msg.get("topic_id") or None
        if topic is not None:
            need(topic, "topic_id")
        now = self.clock()
        with self.connection(True) as db:
            mapping = db.execute(
                "SELECT canonical_id FROM platform_messages WHERE project=? AND identity=? AND platform_id=?",
                (project, identity, platform_id),
            ).fetchone()
            if mapping is None:
                mid = platform_id
                suffix = 0
                while db.execute(
                    "SELECT 1 FROM platform_messages WHERE project=? AND canonical_id=?",
                    (project, mid),
                ).fetchone():
                    mid = "scoped_" + digest(packed([identity, platform_id, suffix]))
                    suffix += 1
                db.execute(
                    "INSERT INTO platform_messages VALUES(?,?,?,?)",
                    (project, identity, platform_id, mid),
                )
            else:
                mid = mapping["canonical_id"]
            reply_to = msg.get("reply_to")
            if reply_to:
                ref = db.execute(
                    "SELECT canonical_id FROM platform_messages WHERE project=? AND identity=? AND platform_id=?",
                    (project, identity, reply_to),
                ).fetchone()
                reply_to = ref[0] if ref else reply_to
            db.execute(
                "INSERT INTO observations(project,message_id,identity,received) VALUES(?,?,?,?)",
                (project, mid, identity, now),
            )
            existing = db.execute(
                "SELECT * FROM messages WHERE project=? AND id=?", (project, mid)
            ).fetchone()
            if existing and (
                existing["chat_id"] != chat or existing["identity"] != identity
            ):
                fail(
                    "identity_conflict",
                    "message ID belongs to a different binding",
                    409,
                )
            if existing is None:
                db.execute(
                    """INSERT INTO messages(project,id,identity,chat_id,topic_id,sender,text,reply_to,platform_ts,received)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        project,
                        mid,
                        identity,
                        chat,
                        topic,
                        msg.get("sender"),
                        text,
                        reply_to,
                        msg.get("platform_ts"),
                        now,
                    ),
                )
            if existing is None:
                db.execute(
                    "INSERT INTO message_details VALUES(?,?,?,?)",
                    (project, mid, packed(mentions), msg.get("root_id")),
                )
            root_id = msg.get("root_id")
            if topic and isinstance(root_id, str) and root_id:
                db.execute(
                    """UPDATE messages SET topic_id=?
                    WHERE project=? AND identity=? AND chat_id=? AND topic_id IS NULL AND id=(
                      SELECT canonical_id FROM platform_messages WHERE project=? AND identity=? AND platform_id=?)""",
                    (topic, project, identity, chat, project, identity, root_id),
                )
            batch = db.execute(
                "SELECT id FROM batches WHERE project=? AND anchor=?", (project, mid)
            ).fetchone()
            if batch:
                bid = batch["id"]
                rid = one(
                    db,
                    "SELECT id FROM runs WHERE batch_id=? AND reason='mention'",
                    (bid,),
                )["id"]
            elif set(mentions).intersection(binding.get("mentions", [])):
                seq = one(
                    db,
                    "SELECT seq FROM messages WHERE project=? AND id=?",
                    (project, mid),
                )["seq"]
                if (
                    existing is not None
                    and db.execute(
                        "SELECT 1 FROM members WHERE project=? AND message_id=?",
                        (project, mid),
                    ).fetchone()
                ):
                    fail(
                        "already_batched",
                        "message already belongs to a sealed batch",
                        409,
                    )
                bid, rid = ident("batch"), ident("run")
                prev = None
                if topic:
                    row = db.execute(
                        """SELECT b.id FROM batches b JOIN messages m ON m.project=b.project AND m.id=b.anchor
                        WHERE b.project=? AND b.chat_id=? AND b.topic_id=? AND m.identity=? ORDER BY b.cutoff DESC LIMIT 1""",
                        (project, chat, topic, identity),
                    ).fetchone()
                    prev = row[0] if row else None
                db.execute(
                    "INSERT INTO batches VALUES(?,?,?,?,?,?,?,?)",
                    (bid, project, mid, topic, chat, seq, prev, now),
                )
                members = db.execute(
                    """SELECT m.id FROM messages m WHERE m.project=? AND m.chat_id=?
                    AND m.identity=? AND m.seq<=? AND (m.id=? OR m.topic_id=?) AND m.received>=?
                    AND NOT EXISTS(SELECT 1 FROM members b WHERE b.project=m.project AND b.message_id=m.id)
                    ORDER BY m.seq""",
                    (
                        project,
                        chat,
                        identity,
                        seq,
                        mid,
                        topic,
                        float(binding.get("tracking_since", 0)),
                    ),
                ).fetchall()
                if not any(m[0] == mid for m in members):
                    fail("out_of_window", "trigger is outside tracking window")
                db.executemany(
                    "INSERT INTO members VALUES(?,?,?,?)",
                    ((project, bid, m[0], n) for n, m in enumerate(members)),
                )
                db.execute(
                    """INSERT INTO runs(id,project,batch_id,reason,instruction,actor,created,updated)
                    VALUES(?,?,?,'mention','','ingress',?,?)""",
                    (rid, project, bid, now, now),
                )
            else:
                bid = rid = None
            sender = existing["sender"] if existing is not None else msg.get("sender")
        if on_sender is not None:
            try:
                on_sender(project, identity, chat, sender)
            except Exception as exc:
                logging.warning("Could not schedule sender name lookup (%s)", type(exc).__name__)
        return {
            "project": project,
            "message_id": mid,
            "platform_message_id": platform_id,
            "batch_id": bid,
            "run_id": rid,
        }

    @staticmethod
    def public_run(run):
        return {
            k: v
            for k, v in dict(run).items()
            if k
            not in {
                "lease_hash",
                "session_hash",
                "request_hash",
                "request_key",
                "knowledge",
                "daemon",
            }
        }

    def run(self, db, project, run_id):
        return one(
            db, "SELECT * FROM runs WHERE project=? AND id=?", (project, run_id), "run"
        )

    def check_lease(self, run, daemon, token):
        if (
            run["state"] != "leased"
            or run["expires_at"] <= self.clock()
            or run["daemon"] != daemon
            or not secrets.compare_digest(run["lease_hash"], digest(token))
        ):
            fail("lease_lost", "current lease required", 409)

    def report_entries(self, project, actor, entries=None):
        with self._entry_lock:
            key = (project, actor)
            if entries is None:  # A valid renewal keeps this worker's last report live.
                if key not in self._entry_reports:
                    return
                entries = self._entry_reports[key][1]
            self._entry_reports[key] = (self.clock() + self._entry_ttl, entries)

    def available_entries(self, project):
        with self._entry_lock:
            now = self.clock()
            available = set()
            for key, (expires, entries) in list(self._entry_reports.items()):
                if expires <= now:
                    del self._entry_reports[key]
                elif key[0] == project:
                    available.update(entries)
            return sorted(available)

    @staticmethod
    def dispatcher_settings(db, project):
        row = db.execute(
            "SELECT debug_enabled,runtime,paused,step_run FROM dispatcher_settings WHERE project=?",
            (project,),
        ).fetchone()
        if row is None:
            return dict(debug_enabled=False, runtime=None, paused=False, step_run=None)
        return {
            "debug_enabled": bool(row["debug_enabled"]),
            "runtime": row["runtime"],
            "paused": bool(row["paused"]),
            "step_run": row["step_run"],
        }

    def dispatcher_busy(self, db, project, settings):
        if settings["step_run"] is not None:
            return True
        # A committed run with an expired lease still needs confirmation.
        pending = db.execute(
            """SELECT 1 FROM runs r WHERE r.project=? AND r.state='leased' AND
               (r.expires_at>? OR EXISTS(SELECT 1 FROM receipts WHERE run_id=r.id)) LIMIT 1""",
            (project, self.clock()),
        ).fetchone()
        return pending is not None

    def dispatcher_status(self, db, project, settings):
        busy = self.dispatcher_busy(db, project, settings)
        idle_and_paused = settings["debug_enabled"] and settings["paused"] and not busy
        progress = db.execute(
            "SELECT revision FROM dispatcher_progress WHERE project=?", (project,)
        ).fetchone()
        return {
            "revision": progress["revision"] if progress else 0,
            "debug_enabled": settings["debug_enabled"],
            "runtime": settings["runtime"],
            "entries": self.available_entries(project) if settings["debug_enabled"] else [],
            "paused": settings["paused"],
            "busy": busy,
            "can_step": idle_and_paused and bool(self.candidate(db, project, limit=1)),
        }

    def queue_one_step(self, db, project, settings, key):
        need(key, "key")
        if len(key) > 128:
            fail("invalid_input", "step key is too long")
        previous = db.execute(
            "SELECT 1 FROM dispatcher_steps WHERE project=? AND key=?", (project, key)
        ).fetchone()
        if previous:
            return
        if not settings["paused"] or self.dispatcher_busy(db, project, settings):
            fail("not_available", "pause and wait for active work to finish", 409)
        eligible = self.candidate(db, project, limit=1)
        if not eligible:
            fail("not_available", "no eligible batch", 409)
        rid = eligible[0]["id"]
        db.execute(
            "UPDATE dispatcher_settings SET step_run=? WHERE project=?", (rid, project)
        )
        db.execute(
            "INSERT INTO dispatcher_steps(project,key,run_id) VALUES(?,?,?)",
            (project, key, rid),
        )

    def dispatcher(self, project, change=None):
        with self.connection(change is not None) as db:
            settings = self.dispatcher_settings(db, project)
            if change is None:
                return self.dispatcher_status(db, project, settings)
            if set(change) not in (
                {"runtime"}, {"debug_enabled"}, {"action"}, {"action", "key"}
            ):
                fail("invalid_input", "expected one dispatcher setting or action")
            db.execute(
                "INSERT OR IGNORE INTO dispatcher_settings(project) VALUES(?)", (project,)
            )
            if "debug_enabled" in change:
                enabled = change["debug_enabled"]
                if type(enabled) is not bool:
                    fail("invalid_input", "debug_enabled must be a boolean")
                db.execute(
                    "UPDATE dispatcher_settings SET debug_enabled=? WHERE project=?",
                    (enabled, project),
                )
            elif not settings["debug_enabled"]:
                fail("debug_required", "enable debug controls first", 409)
            elif "runtime" in change:
                runtime = change["runtime"]
                if runtime is not None and runtime not in self.available_entries(project):
                    fail("invalid_input", "entry is unavailable for this project")
                db.execute(
                    "UPDATE dispatcher_settings SET runtime=? WHERE project=?", (runtime, project)
                )
            elif change["action"] in ("pause", "play") and "key" not in change:
                # A repeated pause must preserve a step granted while already paused.
                pause = change["action"] == "pause"
                if settings["paused"] != pause:
                    db.execute(
                        "UPDATE dispatcher_settings SET paused=?,step_run=NULL WHERE project=?",
                        (pause, project),
                    )
            elif change["action"] == "step" and "key" in change:
                self.queue_one_step(db, project, settings, change["key"])
            else:
                fail("invalid_input", "invalid dispatcher action")
            return self.dispatcher_status(db, project, self.dispatcher_settings(db, project))

    def candidate(self, db, project, run_id=None, *, paused=False, permit=None, limit=256):
        return allrows(
            db,
            """SELECT r.* FROM runs r JOIN batches b ON b.id=r.batch_id
        WHERE r.project=? AND r.queue='messages'
        AND (r.state='ready' OR (r.state='leased' AND r.expires_at<=?))
        AND (r.reason<>'mention' OR b.predecessor IS NULL OR EXISTS
           (SELECT 1 FROM runs before WHERE before.batch_id=b.predecessor AND before.reason='mention' AND before.state='done'))
        AND (? IS NULL OR r.id=?)
        AND (?=0 OR r.id=? OR (r.state='leased' AND EXISTS(SELECT 1 FROM receipts WHERE run_id=r.id)))
        ORDER BY r.created,r.rowid LIMIT ?""",
            (project, self.clock(), run_id, run_id, paused, permit, limit),
        )

    @staticmethod
    def attempt_fields(args):
        values = {}
        for key in ("product", "skill_version", "session_id", "outcome", "exit_code"):
            if key in args:
                values[key] = args[key]
        if "product" in values and (
            not isinstance(values["product"], str) or not re.fullmatch(ENTRY_PATTERN, values["product"])
        ):
            fail("invalid_input", "invalid entry alias")
        if "skill_version" in values and not re.fullmatch(
            r"(?:sha256:)?[a-fA-F0-9]{64}|[a-fA-F0-9]{40}|v?\d{1,8}(?:\.\d{1,8}){0,3}",
            values["skill_version"],
        ):
            fail("invalid_input", "expected a skill digest or numeric version")
        if "session_id" in values:
            value = values["session_id"]
            try:
                native_id = uuid.UUID(value)
            except (ValueError, AttributeError):
                fail("invalid_input", "session_id must be a UUID")
            if value.lower() not in (str(native_id), native_id.hex):
                fail("invalid_input", "expected native UUID")
            values["session_id"] = str(native_id)
        if "outcome" in values and values["outcome"] not in {
            "completed",
            "startup_failed",
            "failed",
            "timeout",
            "cancelled",
            "lease_lost",
            "interrupted",
            "recovered",
        }:
            fail("invalid_input", "unknown session outcome")
        if "exit_code" in values and (
            type(values["exit_code"]) is not int
            or not -255 <= values["exit_code"] <= 255
        ):
            fail("invalid_input", "invalid process exit code")
        return values

    @staticmethod
    def attempt_id(db, rid):
        return one(
            db,
            "SELECT id FROM lease_history WHERE run_id=? ORDER BY id DESC LIMIT 1",
            (rid,),
            "attempt",
        )["id"]

    @staticmethod
    def close_attempt(db, attempt, now, outcome):
        db.execute(
            """INSERT INTO attempt_details(attempt_id,ended,outcome) VALUES(?,?,?)
                    ON CONFLICT(attempt_id) DO UPDATE SET ended=excluded.ended,outcome=excluded.outcome
                    WHERE attempt_details.ended IS NULL""",
            (attempt, now, outcome),
        )

    def report_attempt(self, db, rid, args, now):
        attempt = self.attempt_id(db, rid)
        phase = args.get("phase")
        vals = self.attempt_fields(args)
        if phase == "started":
            if "outcome" in vals or "exit_code" in vals:
                fail("invalid_input", "exit metadata requires ended phase")
        elif phase == "ended":
            if "outcome" not in vals:
                fail("invalid_input", "ended phase requires an outcome")
        else:
            fail("invalid_input", "unknown attempt phase")
        db.execute(
            "INSERT OR IGNORE INTO attempt_details(attempt_id) VALUES(?)", (attempt,)
        )
        current = one(
            db, "SELECT * FROM attempt_details WHERE attempt_id=?", (attempt,)
        )
        if current["product"] is None and "product" in vals and vals["product"] not in LEGACY_PRODUCTS:
            fail("invalid_input", "entry was not selected at claim time")
        if any(current[k] is not None and current[k] != v for k, v in vals.items()):
            fail("conflict", "attempt metadata has already been recorded", 409)
        if phase == "started" and current["ended"] is not None:
            fail("conflict", "attempt already ended", 409)
        when = "session_started" if phase == "started" else "ended"
        vals[when] = current[when] if current[when] is not None else now
        assignments = ",".join(k + "=?" for k in vals)
        db.execute(
            "UPDATE attempt_details SET " + assignments + " WHERE attempt_id=?",
            (*vals.values(), attempt),
        )
        return {"attempt_id": attempt, "phase": phase}

    def queue(self, name, a, actor):
        project = a["project"]
        if a.get("queue", "messages") != "messages":
            fail("not_found", "unknown queue", 404)
        prepared = None
        if name == "queue_claim" and self.projects[project].get("wiki_workspace", {}).get("dispatch"):
            with self.connection() as db:
                run = self.run(db, project, need(a.get("run_id"), "run_id"))
                if run["knowledge"] is None:
                    reader = self.edition_readers.get(project)
                    if not reader:
                        fail("unavailable", "project Wiki reader unavailable", 503)
                    prepared = wiki.prepare(db, project, reader)
        with self.connection(name not in {"queue_list", "dispatch_result"}) as db:
            if name in {"queue_list", "queue_claim"}:
                settings = self.dispatcher_settings(db, project)
                gate = dict(paused=settings["paused"], permit=settings["step_run"])
                entries = daemon_entries(a)
            if name == "queue_list":
                self.report_entries(project, actor, entries)
                if settings["runtime"] and settings["runtime"] not in entries:
                    # As in a paused queue, only committed runs await confirmation.
                    gate = dict(paused=True, permit=None)
                return {
                    "items": [
                        dict(self.public_run(r), run_id=r["id"])
                        for r in self.candidate(db, project, **gate)
                    ]
                }
            rid = need(a.get("run_id"), "run_id")
            run = self.run(db, project, rid)
            now = self.clock()
            if name == "dispatch_result":
                return {"state": run["state"], "receipt": self.receipt(db, rid)}
            if name == "queue_claim":
                if not self.candidate(db, project, rid, **gate):
                    fail("not_claimable", "not eligible for claim", 409)
                owner = need(a.get("owner"), "owner")
                claim_fields = self.attempt_fields(a)
                default = claim_fields.get("product")
                if "entries" in a:
                    if default not in entries:
                        fail("invalid_input", "product must name a declared default entry")
                elif default is not None and default not in LEGACY_PRODUCTS:
                    fail("invalid_input", "unsupported legacy product")
                self.report_entries(project, actor, entries)
                runtime = settings["runtime"] or default
                if settings["runtime"] and runtime not in entries:
                    if self.receipt(db, rid) is None:
                        fail("not_claimable", "selected entry is unavailable on this daemon", 409)
                    # Confirmation requires no session. Never send an unsupported alias.
                    runtime = None
                if settings["step_run"] == rid:
                    db.execute(
                        "UPDATE dispatcher_settings SET step_run=NULL WHERE project=?", (project,)
                    )
                if run["state"] == "leased":
                    self.close_attempt(
                        db, self.attempt_id(db, rid), run["expires_at"], "lease_expired"
                    )
                db.execute(
                    "DELETE FROM read_members WHERE session_hash=?",
                    (run["session_hash"],),
                )
                lease, session = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
                config = self.projects[project]
                context = config.get("knowledge", "")
                version = str(config.get("knowledge_version", "1"))
                # Neither retries nor a changed trigger binding can change the person represented.
                if run["knowledge"] is None:
                    if project in self.tree_skills:
                        db.execute("INSERT INTO run_tree_skills VALUES(?,?,?,?)",
                                   (rid, project, *self.tree_skills[project]))
                    dispatch_context.pin_bot(db, project, run, self.bindings,
                                             required=config.get("wiki_workspace", {}).get("dispatch") is True)
                if run["knowledge"] is None and project in self.represented_users:
                    user = self.represented_users[project]
                    db.execute("INSERT INTO run_users VALUES(?,?,?)", (rid, user["id"], user.get("name")))
                if run["knowledge"] is None and (binding := self.pin_wiki(db, project, rid, prepared)):
                    library, number = binding
                    context = {"time_zone": config.get("time_zone", "UTC")}
                    version = f"{library}@{number}"
                db.execute(
                    """UPDATE runs SET state='leased',owner=?,daemon=?,lease_hash=?,session_hash=?,
                 expires_at=?,attempts=attempts+1,updated=?,started=coalesce(started,?),knowledge=coalesce(knowledge,?),knowledge_version=coalesce(knowledge_version,?)
                 WHERE id=?""",
                    (
                        owner,
                        actor,
                        digest(lease),
                        digest(session),
                        now + self.lease_seconds,
                        now,
                        now,
                        packed(context),
                        version,
                        rid,
                    ),
                )
                attempt = db.execute(
                    "INSERT INTO lease_history(run_id,owner,daemon,started) VALUES(?,?,?,?)",
                    (rid, owner, actor, now),
                ).lastrowid
                db.execute(
                    "INSERT INTO attempt_details(attempt_id,product,skill_version) VALUES(?,?,?)",
                    (
                        attempt,
                        runtime,
                        claim_fields.get("skill_version"),
                    ),
                )
                return dict(
                    self.public_run(self.run(db, project, rid)),
                    run_id=rid,
                    attempt_id=attempt,
                    runtime=runtime,
                    lease_token=lease,
                    session_token=session,
                )
            self.check_lease(run, actor, need(a.get("lease_token"), "lease_token"))
            if name == "queue_attempt":
                return self.report_attempt(db, rid, a, now)
            if name == "queue_renew":
                self.report_entries(project, actor)
                db.execute(
                    "UPDATE runs SET expires_at=?,updated=? WHERE id=?",
                    (now + self.lease_seconds, now, rid),
                )
                return {"expires_at": now + self.lease_seconds}
            if name == "queue_finish":
                if self.receipt(db, rid) is None:
                    fail("receipt_required", "business receipt required", 409)
                state = "done"
            elif name == "queue_release":
                state = "failed" if a.get("terminal", False) else "ready"
                if self.receipt(db, rid):
                    fail("already_committed", "finish the committed run", 409)
            else:
                fail("unknown_tool", "unknown queue operation", 404)
            error = a.get("error")
            categories = {
                "offline",
                "startup_failed",
                "product_exit",
                "shutdown",
                "session_timeout",
                "session_ended_without_receipt",
                "product_unavailable",
                "runtime_failure",
                "mcp_connection_failed",
                "login_required",
                "invalid_product_configuration",
            }
            # Legacy clients could send arbitrary text here; keep only bounded diagnostics.
            safe_error = (
                error
                if isinstance(error, str) and error in categories
                else ("runtime_failure" if error else None)
            )
            db.execute(
                """UPDATE runs SET state=?,error=?,lease_hash=NULL,session_hash=NULL,
                expires_at=NULL,updated=? WHERE id=?""",
                (state, safe_error, now, rid),
            )
            db.execute(
                "DELETE FROM read_members WHERE session_hash=?", (run["session_hash"],)
            )
            self.close_attempt(
                db,
                self.attempt_id(db, rid),
                now,
                "receipt_confirmed" if state == "done" else "released",
            )
            return {"run_id": rid, "state": state}

    @staticmethod
    def receipt(db, rid):
        r = db.execute("SELECT payload FROM receipts WHERE run_id=?", (rid,)).fetchone()
        return json.loads(r[0]) if r else None

    def find_session(self, token):
        with self.connection() as db:
            row = db.execute(
                """SELECT project,id,EXISTS(SELECT 1 FROM run_wiki WHERE run_id=runs.id) AS has_wiki
                   FROM runs WHERE session_hash=? AND state='leased' AND expires_at>?""",
                (digest(token), self.clock()),
            ).fetchone()
            return dict(row) if row else None

    def session_run(self, db, project, token):
        row = db.execute(
            "SELECT * FROM runs WHERE project=? AND session_hash=? AND state='leased' AND expires_at>?",
            (project, digest(token), self.clock()),
        ).fetchone()
        if row is None:
            fail("lease_lost", "inactive session or wrong project", 403)
        if not self.dispatch_allowed(db, project, row["id"]):
            fail("forbidden", "Wiki dispatch permission revoked", 403)
        return dict(row)

    def dispatch_allowed(self, db, project, rid):
        if project not in self.managed_wikis:
            return True
        release = wiki.pinned(db, project, rid)
        if not release:
            return True
        return (self.projects[project].get("wiki_workspace", {}).get("dispatch") is True
                and self.managed_wikis[project] == release["library"])

    @staticmethod
    def outbound_tasks(db, project, ids, *, replies=False):
        """Map local message IDs to linked sends, resolving the native ID in the same binding."""
        target = "m.reply_to" if replies else "m.id"
        tasks = {}
        for offset in range(0, len(ids), 500):
            segment = ids[offset : offset + 500]
            slots = ",".join("?" for _ in segment)
            rows = db.execute(
                f"""SELECT DISTINCT m.id,link.task_id
                    FROM messages m
                    LEFT JOIN platform_messages p
                      ON p.project=m.project AND p.identity=m.identity AND p.canonical_id={target}
                    JOIN lark_outbox outbox
                      ON outbox.project=m.project AND outbox.identity=m.identity AND outbox.chat_id=m.chat_id
                      AND outbox.message_id=coalesce(p.platform_id,{target})
                    JOIN lark_outbox_tasks link ON link.project=outbox.project AND link.request_key=outbox.request_key
                    WHERE m.project=? AND m.id IN ({slots}) AND outbox.status='sent'
                    ORDER BY m.id,link.task_id""",
                (project, *segment),
            )
            for mid, task in rows:
                tasks.setdefault(mid, []).append(task)
            if not replies:
                # A replay may retain verified send provenance without importing old tasks.
                for (mid,) in db.execute(
                    f"SELECT message_id FROM archived_task_sends WHERE project=? AND message_id IN ({slots})",
                    (project, *segment),
                ):
                    tasks.setdefault(mid, [])
        return tasks

    @staticmethod
    def enrich_messages(db, messages):
        if not messages:
            return messages
        project = messages[0]["project"]
        # Bound each statement below SQLite's variable limit, also for the human projection.
        for offset in range(0, len(messages), 500):
            segment = messages[offset : offset + 500]
            slots = ",".join("?" for _ in segment)
            params = (project, *(row["id"] for row in segment))
            details = {
                r["id"]: r
                for r in db.execute(
                    f"SELECT id,mentions,root_id FROM message_details WHERE project=? AND id IN ({slots})",
                    params,
                )
            }
            ids = [row["id"] for row in segment]
            reply_tasks = Store.outbound_tasks(db, project, ids, replies=True)
            outbound = Store.outbound_tasks(db, project, ids)
            for row in segment:
                extra = details.get(row["id"])
                row["mentions"] = json.loads(extra["mentions"]) if extra else []
                row["root_id"] = extra["root_id"] if extra else None
                if len(reply_tasks.get(row["id"], ())) == 1:
                    row["reply_to_task_id"] = reply_tasks[row["id"]][0]
                if row["id"] in outbound:
                    row["context_only"] = True
                    row["outbound_task_ids"] = outbound[row["id"]]
        return messages

    @staticmethod
    def enrich_runs(db, project, runs):
        targets = {r["id"]: r for r in runs}
        if not targets:
            return
        sql = """SELECT r.id,u.user_id,u.name,w.library,w.version,b.bot_id,b.name,s.sha256
                 FROM runs r LEFT JOIN run_users u ON u.run_id=r.id
                 LEFT JOIN run_bots b ON b.run_id=r.id
                 LEFT JOIN run_tree_skills s ON s.run_id=r.id
                 LEFT JOIN run_wiki w ON w.run_id=r.id WHERE r.project=?"""
        params = [project]
        if len(runs) == 1:
            sql += " AND r.id=?"
            params.append(runs[0]["id"])
        for rid, user_id, name, library, version, bot_id, bot_name, tree_version in db.execute(sql, params):
            run = targets.get(rid)
            if run is None:
                continue
            if tree_version:
                run["tree_skill_sha256"] = tree_version
            if user_id:
                run["represented_user"] = {"id": user_id}
                if name:
                    run["represented_user"]["name"] = name
            if bot_id:
                run["represented_bot"] = {"id": bot_id}
                if bot_name:
                    run["represented_bot"]["name"] = bot_name
            if library:
                run["wiki"] = dict(library=library, version=version)

    def read_session(self, name, a, token):
        project = a["project"]
        with self.connection(name == "batch_context") as db:
            run = self.session_run(db, project, token)
            bid, rid = run["batch_id"], run["id"]
            if a.get("batch_id", bid) != bid or a.get("run_id", rid) != rid:
                fail("forbidden", "outside assigned batch or run", 403)
            if name == "project_context":
                context = {
                    "project": project,
                    "knowledge": json.loads(run["knowledge"]),
                    "knowledge_version": run["knowledge_version"],
                }
                if tree := task_tree.context(db, project, rid):
                    context["tree_skill"] = tree
                if wiki.pinned(db, project, rid):
                    context["wiki"] = wiki.lookup(db, project, rid)
                    hints = classification.candidates(db, project, run, {"limit": 8})
                    context["candidates"] = dict(hints, complete=hints["next_offset"] is None)
                return context
            if name == "wiki_lookup":
                return wiki.lookup(db, project, rid, node_id=a.get("node_id"),
                                   query=a.get("query"), offset=a.get("offset", 0))
            if name == "task_candidates":
                return classification.candidates(db, project, run, a)
            if name == "run_context":
                public = self.public_run(run)
                self.enrich_runs(db, project, [public])
                previous = self.receipt(db, run["previous_run_id"])
                if previous and not self.dispatch_allowed(db, project, run["previous_run_id"]):
                    wiki.hide_citations(previous)
                return dict(public, run_id=rid, previous_receipt=previous)
            if name == "dispatch_result":
                return {"receipt": self.receipt(db, rid), "state": run["state"]}
            if name == "batch_context":
                offset, limit = a.get("offset", 0), a.get("limit", 100)
                if (
                    not isinstance(offset, int)
                    or offset < 0
                    or not isinstance(limit, int)
                    or not 1 <= limit <= 500
                ):
                    fail("invalid_input", "invalid paging bounds")
                rows = allrows(
                    db,
                    """SELECT m.* FROM members b JOIN messages m ON m.project=b.project AND m.id=b.message_id
                    WHERE b.batch_id=? ORDER BY b.position LIMIT ? OFFSET ?""",
                    (bid, limit + 1, offset),
                )
                db.executemany(
                    "INSERT OR IGNORE INTO read_members VALUES(?,?)",
                    ((digest(token), m["id"]) for m in rows[:limit]),
                )
                messages = self.enrich_messages(db, rows[:limit])
                if wiki.pinned(db, project, rid):
                    dispatch_context.annotate_messages(db, run, messages)
                    wiki.add_sent_at(messages, json.loads(run["knowledge"])["time_zone"])
                return {
                    "batch_id": bid,
                    "messages": messages,
                    "next_offset": offset + limit if len(rows) > limit else None,
                }
            if name == "task_tree":
                return {
                    "tasks": allrows(
                        db,
                        "SELECT * FROM tasks WHERE project=? ORDER BY rowid",
                        (project,),
                    )
                }
            if name == "task_detail":
                task = self.task_detail(db, project, need(a.get("task_id"), "task_id"), a.get("limit"))
                if wiki.pinned(db, project, rid):
                    dispatch_context.annotate_sources(db, run, task["events"])
                elif project in self.managed_wikis:
                    task.pop("knowledge_nodes", None)
                return task
            if name == "message_context":
                batch = dispatch_context.batch_scope(db, bid)
                current = dispatch_context.visible(batch, db, need(a.get("message_id"), "message_id"))
                before = current["seq"] + 1
                if a.get("before_seq") is not None:
                    if type(a["before_seq"]) is not int or not 0 <= a["before_seq"] < 2**63:
                        fail("invalid_input", "before_seq must be a nonnegative integer")
                    before = min(before, a["before_seq"])
                rows = dispatch_context.visible(batch, db, None, history_before=before)
                context = self.enrich_messages(db, list(reversed(rows[:50])) + [current])
                if wiki.pinned(db, project, rid):
                    dispatch_context.annotate_messages(db, run, context)
                return {
                    "message": context[-1],
                    "history": context[:-1],
                    "tasks": allrows(
                        db,
                        """SELECT DISTINCT t.* FROM tasks t JOIN events e ON e.project=t.project AND e.task_id=t.id
                       JOIN sources s ON s.event_id=e.id WHERE s.project=? AND s.message_id=?
                       AND NOT EXISTS(SELECT 1 FROM events newer WHERE newer.supersedes=e.id)""",
                        (project, current["id"]),
                    ),
                    "next_before_seq": rows[49]["seq"] if len(rows) > 50 else None,
                }
            fail("unknown_tool", "unknown session tool", 404)

    @staticmethod
    def task_detail(db, project, tid, limit=None):
        task = one(
            db, "SELECT * FROM tasks WHERE project=? AND id=?", (project, tid), "task"
        )
        if limit is None:
            events = allrows(db, DISPATCHER_EVENTS, (project, tid))
        else:
            if type(limit) is not int or not 1 <= limit <= 50:
                fail("invalid_input", "use a task event limit between 1 and 50")
            rows = allrows(db, DISPATCHER_HISTORY + " ORDER BY e.seq DESC LIMIT ?",
                           (project, tid, limit + 1))
            events = list(reversed(rows[:limit]))
            task["has_earlier_events"] = len(rows) > limit
        for ev in events:
            if ev["child_task_id"] is None:
                del ev["child_task_id"]
            if not ev["superseded_by"]:
                del ev["superseded_by"]
            # Keep task lookup compact. The workbench alone needs the audit groups.
            parts = fragments.read_fragments(db, project, ev["id"])
            if parts:
                ev["fragments"] = [
                    {key: part[key] for key in ("message_id", "mode", "text")}
                    for part in sorted(parts, key=lambda p: p["start"])
                ]
            ev["sources"] = [
                r[0]
                for r in db.execute(
                    "SELECT message_id FROM sources WHERE event_id=?", (ev["id"],)
                )
            ]
        classification.enrich(db, project, [task])
        return dict(task, events=events)

    def apply_decision(self, a, token):
        project = a["project"]
        key = need(a.get("key"), "key")
        actions, dispositions = a.get("actions"), a.get("dispositions")
        if not isinstance(actions, list) or not isinstance(dispositions, list):
            fail("invalid_input", "actions and dispositions must be arrays")
        fingerprint = digest(packed([actions, dispositions]))
        with self.connection(True) as db:
            run = self.session_run(db, project, token)
            if run["id"] != a.get("run_id"):
                fail("forbidden", "different run", 403)
            rid, bid = run["id"], run["batch_id"]
            old = db.execute("SELECT * FROM receipts WHERE run_id=?", (rid,)).fetchone()
            if old:
                if old["request_key"] != key or old["body_hash"] != fingerprint:
                    fail(
                        "conflict", "run already committed with different request", 409
                    )
                return {"receipt": json.loads(old["payload"])}
            attribution = fragments.Attribution(db, project, bid)
            members = set(attribution.messages)
            seen = {
                r[0]
                for r in db.execute(
                    "SELECT message_id FROM read_members WHERE session_hash=?",
                    (digest(token),),
                )
            }
            if members - seen:
                fail(
                    "unread_members",
                    "read every page of batch_context before submitting",
                    409,
                )
            coverage = {mid: set() for mid in members}
            source_ids = {}
            for action in actions:
                if not isinstance(action, dict):
                    fail("invalid_input", "invalid action")
                ref = need(action.get("ref"), "action.ref")
                if ref in source_ids:
                    fail("invalid_sources", "duplicate action ref")
                source_ids[ref] = attribution.add(action)
                for mid in source_ids[ref]:
                    coverage[mid].add(ref)
            declared = set()
            for d in dispositions:
                if not isinstance(d, dict):
                    fail("invalid_input", "invalid disposition")
                mid = need(d.get("message_id"), "message_id")
                if mid not in members or mid in declared:
                    fail("invalid_coverage", "unexpected or duplicate member")
                declared.add(mid)
                if coverage[mid]:
                    links = d.get("actions")
                    if (
                        d.get("noop")
                        or not isinstance(links, list)
                        or not all(isinstance(x, str) for x in links)
                        or set(links) != coverage[mid]
                        or len(links) != len(set(links))
                    ):
                        fail(
                            "invalid_coverage", "member links must match action sources"
                        )
                elif (
                    not isinstance(d.get("noop"), str)
                    or not d["noop"].strip()
                    or d.get("actions")
                ):
                    fail("invalid_coverage", "unaffected members need a noop reason")
            if declared != members:
                fail("invalid_coverage", "all members need a disposition")
            # A send can finish between reading the batch and committing the decision.
            outbound = self.outbound_tasks(db, project, [mid for mid, refs in coverage.items() if refs])
            resulting, task_refs, base_versions = [], {}, {}
            initializations = []
            prior_ids = set()
            now = self.clock()
            for action in actions:
                ref, kind = action["ref"], action.get("kind")
                if "parent_path" in action and kind != "create":
                    fail("invalid_parent", "parent_path is only available for create")
                echoes = outbound.keys() & set(source_ids[ref])
                transfer = "supersedes" in action
                if transfer and (kind != "create" or "event_id" in action or "parent_ref" in action):
                    fail("invalid_action", "supersedes requires create with parent_id and no event_id or parent_ref")
                if transfer or kind in {"reuse", "correct"}:
                    if run["reason"] != "rerun":
                        fail("invalid_action", "reusing or replacing an event requires a rerun")
                    field = "supersedes" if transfer else "event_id"
                    prior = one(
                        db,
                        """SELECT e.* FROM events e
                        JOIN dispatch_actions a ON a.event_id=e.id AND a.kind!='reuse'
                        JOIN runs r ON r.id=a.run_id
                        WHERE e.id=? AND r.project=? AND r.batch_id=?""",
                        (need(action.get(field), field), project, bid),
                        "prior batch event",
                    )
                    if prior["id"] in prior_ids:
                        fail("invalid_action", "an event can be reused or corrected only once")
                    prior_ids.add(prior["id"])
                    if db.execute(
                        "SELECT 1 FROM events WHERE supersedes=?", (prior["id"],)
                    ).fetchone():
                        fail("conflict", "event already superseded", 409)
                    if transfer and action.get("parent_id") != prior["task_id"]:
                        fail("invalid_parent", "parent_id must own the superseded event")
                    if transfer or kind == "reuse" or echoes:
                        linked = {
                            s[0]
                            for s in db.execute(
                                "SELECT message_id FROM sources WHERE event_id=?",
                                (prior["id"],),
                            )
                        }
                        # A rerun can retain historical evidence, but cannot add a new echo.
                        echoes -= linked
                        if kind != "correct" and linked != set(source_ids[ref]):
                            if transfer:
                                fail("invalid_sources", "superseded event sources differ")
                            fail("invalid_sources", "reused event sources differ")
                    if kind == "reuse":
                        db.execute(
                            "INSERT INTO dispatch_actions VALUES(?,?,?,?,?,NULL)",
                            (project, rid, ref, kind, prior["id"]),
                        )
                        task_refs[ref] = prior["task_id"]
                        resulting.append(
                            {
                                "ref": ref,
                                "kind": kind,
                                "event_id": prior["id"],
                                "task_id": prior["task_id"],
                            }
                        )
                        continue
                if echoes:
                    fail("invalid_sources", "A context_only outbound message cannot be a new source. "
                         "Read batch_context again, give it a noop and cite only the new messages.")
                body = need(action.get("body"), "action.body")
                if kind == "create" and "parent_path" in action:
                    tid = ident("task")
                    initializations.extend(task_tree.resolve(db, project, rid, action, tid, now))
                elif kind == "create":
                    tid = ident("task")
                    parent = action.get("parent_id")
                    if action.get("parent_ref"):
                        parent = task_refs.get(action["parent_ref"])
                        if not parent:
                            fail("invalid_parent", "unknown parent_ref")
                    if parent:
                        one(
                            db,
                            "SELECT id FROM tasks WHERE project=? AND id=?",
                            (project, parent),
                            "parent",
                        )
                    db.execute(
                        "INSERT INTO tasks VALUES(?,?,?,?,1,?)",
                        (
                            tid,
                            project,
                            need(action.get("title"), "title"),
                            parent,
                            "open",
                        ),
                    )
                elif kind in {"follow", "correct"}:
                    tid = need(action.get("task_id"), "task_id")
                    task = one(
                        db,
                        "SELECT * FROM tasks WHERE id=? AND project=?",
                        (tid, project),
                        "task",
                    )
                    version = base_versions.setdefault(tid, task["version"])
                    if (
                        type(action.get("version")) is not int
                        or action["version"] != version
                    ):
                        fail("version_conflict", f"reread task {tid}", 409)
                    if (kind == "follow" and run["reason"] == "mention"
                            and action.get("parent_id", task["parent_id"]) != task["parent_id"]
                            and db.execute("SELECT 1 FROM run_tree_skills WHERE run_id=?", (rid,)).fetchone()):
                        fail("invalid_parent", "follow the current task without changing its parent")
                    self.update_task(db, project, task, action)
                else:
                    fail("invalid_action", "expected create, follow, reuse or correct")
                eid = self.log_event(
                    db,
                    project,
                    tid,
                    "dispatch",
                    "dispatcher",
                    now,
                    prior["id"] if transfer or kind == "correct" else None,
                )
                if transfer:
                    fragments.inherit(db, project, prior["id"], eid, tid, source_ids[ref])
                db.execute(
                    "INSERT INTO dispatch_actions VALUES(?,?,?,?,?,?)",
                    (project, rid, ref, kind, eid, body),
                )
                db.executemany(
                    "INSERT INTO sources VALUES(?,?,?)",
                    ((eid, project, m) for m in source_ids[ref]),
                )
                task_refs[ref] = tid
                resulting.append(
                    {"ref": ref, "kind": kind, "task_id": tid, "event_id": eid}
                )
            attribution.save(db, resulting)
            classification.save(db, project, rid, actions, resulting)
            if run["expires_at"] <= self.clock():
                fail("lease_lost", "lease expired during this submission", 409)
            receipt = {
                "project": project,
                "batch_id": bid,
                "run_id": rid,
                "actions": resulting,
                "dispositions": dispositions,
                "actor": "dispatcher",
                "knowledge_version": run["knowledge_version"],
                "created": now,
            }
            if initializations:
                receipt["initializations"] = initializations
            db.execute(
                "INSERT INTO receipts VALUES(?,?,?,?,?,?)",
                (rid, project, key, fingerprint, packed(receipt), now),
            )
            return {"receipt": receipt}

    @staticmethod
    def log_event(db, project, tid, origin, actor, now, supersedes=None):
        eid = ident("event")
        db.execute(
            """INSERT INTO events(id,project,task_id,origin,actor,created,supersedes)
               VALUES(?,?,?,?,?,?,?)""",
            (eid, project, tid, origin, actor, now, supersedes),
        )
        db.execute(
            """INSERT INTO task_history(project,task_id,version,title,parent_id,status,event_id,created)
            SELECT project,id,version,title,parent_id,status,?,? FROM tasks WHERE project=? AND id=?""",
            (eid, now, project, tid),
        )
        return eid

    def rerun(self, project, a, actor):
        bid = need(a.get("batch_id"), "batch_id")
        key = need(a.get("key"), "key")
        instruction = need(a.get("instruction"), "instruction")
        previous = a.get("previous_run_id")
        f = digest(packed([actor, bid, instruction, previous]))
        with self.connection(True) as db:
            one(
                db,
                "SELECT id FROM batches WHERE project=? AND id=?",
                (project, bid),
                "batch",
            )
            existing = db.execute(
                "SELECT * FROM runs WHERE project=? AND request_key=?", (project, key)
            ).fetchone()
            if existing:
                if existing["request_hash"] != f:
                    fail("conflict", "request key reused with different content", 409)
                return {"batch_id": bid, "run_id": existing["id"]}
            if previous is None:
                found = db.execute(
                    """SELECT r.id FROM runs r JOIN receipts c ON r.id=c.run_id
                    WHERE r.project=? AND r.batch_id=? ORDER BY c.created DESC,r.rowid DESC LIMIT 1""",
                    (project, bid),
                ).fetchone()
                if found:
                    previous = found["id"]
            if (
                previous is None
                or not db.execute(
                    """SELECT 1 FROM runs r JOIN receipts c ON r.id=c.run_id
                 WHERE r.project=? AND r.batch_id=? AND r.id=?""",
                    (project, bid, previous),
                ).fetchone()
            ):
                fail(
                    "uncommitted",
                    "rerun requires a committed result in this batch",
                    409,
                )
            rid, now = ident("run"), self.clock()
            db.execute(
                """INSERT INTO runs(id,project,batch_id,reason,instruction,actor,previous_run_id,request_key,request_hash,created,updated)
                VALUES(?,?,?,'rerun',?,?,?,?,?,?,?)""",
                (rid, project, bid, instruction, actor, previous, key, f, now, now),
            )
            return {"batch_id": bid, "run_id": rid}

    def retry_failed(self, project, a, actor):
        rid = need(a.get("run_id"), "run_id")
        key = need(a.get("key"), "key")
        reason = a.get("reason", "")
        if not isinstance(reason, str):
            fail("invalid_input", "reason must be text")
        f = digest(packed(["retry", actor, rid, reason]))
        with self.connection(True) as db:
            old = db.execute(
                "SELECT * FROM human_requests WHERE project=? AND key=?", (project, key)
            ).fetchone()
            if old:
                if old["fingerprint"] != f:
                    fail("conflict", "request key already used", 409)
                return json.loads(old["response"])
            run = self.run(db, project, rid)
            if run["state"] != "failed" or self.receipt(db, rid):
                fail(
                    "not_failed", "only a terminal uncommitted run can be resumed", 409
                )
            now = self.clock()
            db.execute("UPDATE runs SET state='ready',updated=? WHERE id=?", (now, rid))
            db.execute(
                "INSERT INTO retry_log(project,run_id,actor,reason,created) VALUES(?,?,?,?,?)",
                (project, rid, actor, reason, now),
            )
            out = {"run_id": rid, "batch_id": run["batch_id"], "state": "ready"}
            db.execute(
                "INSERT INTO human_requests VALUES(?,?,?,?)",
                (project, key, f, packed(out)),
            )
            return out

    def update_task(self, db, project, task, a):
        tid = task["id"]
        parent = a.get("parent_id", task["parent_id"])
        visited = {tid}
        pointer = parent
        while pointer is not None:
            if pointer in visited:
                fail("invalid_parent", "cyclic task tree", 409)
            visited.add(pointer)
            pointer = one(
                db,
                "SELECT parent_id FROM tasks WHERE project=? AND id=?",
                (project, pointer),
                "parent",
            )["parent_id"]
        status = need(a.get("status", task["status"]), "status")
        transitions = self.projects[project].get("state_transitions")
        if (
            status != task["status"]
            and transitions is not None
            and status not in transitions.get(task["status"], [])
        ):
            fail("invalid_transition", "status transition not allowed", 409)
        db.execute(
            "UPDATE tasks SET parent_id=?,title=?,version=version+1,status=? WHERE project=? AND id=?",
            (
                parent,
                need(a.get("title", task["title"]), "title"),
                status,
                project,
                tid,
            ),
        )

    def human_write(self, name, project, a, actor):
        if name == "retries":
            return self.retry_failed(project, a, actor)
        if name == "reruns":
            return self.rerun(project, a, actor)
        with self.connection(True) as db:
            body = need(a.get("body"), "body")
            now = self.clock()
            if name == "notes":
                kinds = {
                    "task": "tasks",
                    "event": "events",
                    "message": "messages",
                    "run": "runs",
                    "batch": "batches",
                }
                target = need(a.get("target_id"), "target_id")
                kind = need(a.get("kind"), "kind")
                if kind not in kinds:
                    fail("invalid_input", "unknown note target kind")
                one(
                    db,
                    f"SELECT id FROM {kinds[kind]} WHERE project=? AND id=?",
                    (project, target),
                    "note target",
                )
                nid = ident("note")
                db.execute(
                    "INSERT INTO notes VALUES(?,?,?,?,?,?,?)",
                    (nid, project, kind, target, body, actor, now),
                )
                return {"id": nid}
            if name != "corrections":
                fail("not_found", "unknown operation", 404)
            key = need(a.get("key"), "key")
            fingerprint = digest(packed([actor, a]))
            prior = db.execute(
                "SELECT * FROM human_requests WHERE project=? AND key=?", (project, key)
            ).fetchone()
            if prior:
                if prior["fingerprint"] != fingerprint:
                    fail("conflict", "key already used for a different correction", 409)
                return json.loads(prior["response"])
            tid = need(a.get("task_id"), "task_id")
            task = one(
                db,
                "SELECT * FROM tasks WHERE project=? AND id=?",
                (project, tid),
                "task",
            )
            if type(a.get("version")) is not int or task["version"] != a["version"]:
                fail("version_conflict", "task version has changed", 409)
            self.update_task(db, project, task, a)
            supersedes = a.get("event_id")
            if supersedes:
                one(
                    db,
                    "SELECT id FROM events WHERE project=? AND id=?",
                    (project, supersedes),
                    "prior event",
                )
                if db.execute(
                    "SELECT 1 FROM events WHERE supersedes=?", (supersedes,)
                ).fetchone():
                    fail("conflict", "event already superseded", 409)
            eid = self.log_event(
                db, project, tid, "correction", actor, now, supersedes
            )
            db.execute("INSERT INTO event_corrections VALUES(?,?)", (eid, body))
            sources = a.get("sources")
            if sources is not None and (
                not isinstance(sources, list) or not all(isinstance(x, str) for x in sources)
                or len(set(sources)) != len(sources)
            ):
                fail("invalid_sources", "expected unique source message IDs")
            if supersedes:
                sources = fragments.inherit(db, project, supersedes, eid, tid, sources)
            for mid in sources or []:
                one(
                    db,
                    "SELECT id FROM messages WHERE project=? AND id=?",
                    (project, mid),
                    "source",
                )
                db.execute("INSERT INTO sources VALUES(?,?,?)", (eid, project, mid))
            response = {"task_id": tid, "event_id": eid, "version": a["version"] + 1}
            db.execute(
                "INSERT INTO human_requests VALUES(?,?,?,?)",
                (project, key, fingerprint, packed(response)),
            )
            return response

    def snapshot(self, project, *, include_dispatcher=False):
        from .developer import enrich_snapshot

        tables = (
            "tasks",
            "sources",
            "batches",
            "members",
            "runs",
            "receipts",
            "notes",
            "task_history",
            "retry_log",
        )
        with self.connection() as db:
            data = {
                k: allrows(
                    db, f"SELECT * FROM {k} WHERE project=? ORDER BY rowid", (project,)
                )
                for k in tables
            }
            data["messages"] = allrows(
                db,
                """SELECT m.*,p.platform_id FROM messages m JOIN platform_messages p
                 ON p.project=m.project AND p.canonical_id=m.id WHERE m.project=? ORDER BY m.seq""",
                (project,),
            )
            self.enrich_messages(db, data["messages"])
            names = self.display_name_entries(db, project)
            if names:
                data["display_names"] = names
            data["attempts"] = allrows(
                db,
                """SELECT h.id,h.run_id,h.owner,h.started,m.product,m.skill_version,m.session_id,
                m.session_started,m.ended,m.outcome,m.exit_code FROM lease_history h JOIN runs r ON r.id=h.run_id
                LEFT JOIN attempt_details m ON m.attempt_id=h.id WHERE r.project=? ORDER BY h.id""",
                (project,),
            )
            data["receipts"] = [json.loads(r["payload"]) for r in data["receipts"]]
            data["runs"] = [self.public_run(r) for r in data["runs"]]
            self.enrich_runs(db, project, data["runs"])
            data["fragments"] = fragments.read_fragments(db, project)
            data["events"] = snapshot_events(db, project)
            enrich_snapshot(db, project, data)
            classification.enrich(db, project, data["tasks"])
            pages = classification.referenced_pages(db, project)
            if pages:
                data["knowledge_pages"] = pages
            if include_dispatcher:
                # Pin the polling revision to the same SQLite read view as the ledger.
                settings = self.dispatcher_settings(db, project)
                data["dispatcher"] = self.dispatcher_status(db, project, settings)
            return dict(data, project=project)

    def pin_wiki(self, db, project, rid, prepared):
        release = self.wiki_releases.get(project)
        ref = None
        if prepared is not None:
            ref = wiki.capture(db, project, self.edition_readers[project], prepared)
            if ref:
                release = (ref.library, ref.version)
        if release:
            db.execute("INSERT INTO run_wiki VALUES(?,?,?,?)", (rid, project, *release))
            if ref:
                db.execute("INSERT INTO run_wiki_adoptions VALUES(?,?,?)", (rid, ref.generation, ref.snapshot))
        return release

    def historical_wiki(self, project, rid, node_id=None, offset=0):
        with self.connection() as db:
            return wiki.lookup(db, project, rid, node_id=node_id, offset=offset)

    def topic_args(self, project, token, bid):
        with self.connection() as db:
            run = self.session_run(db, project, token)
            if run["batch_id"] != bid:
                fail("forbidden", "outside batch", 403)
            row = one(
                db,
                """SELECT m.* FROM batches b JOIN messages m ON m.project=b.project AND m.id=b.anchor
                    WHERE b.project=? AND b.id=?""",
                (project, bid),
            )
            if not row["topic_id"] or not row["platform_ts"]:
                fail("context_unavailable", "reliable topic and cutoff required", 409)
            try:
                ms = float(row["platform_ts"])
                if ms < 10**11:
                    ms *= 1000
                return dict(
                    identity=row["identity"],
                    chat_id=row["chat_id"],
                    topic_id=row["topic_id"],
                    until_ms=int(ms),
                )
            except (TypeError, ValueError, OverflowError):
                fail("context_unavailable", "invalid platform timestamp", 409)

    def send_args(self, project, chat, reply, binding_identity=None, *, task_id=None):
        matches = [
            b
            for (identity, c), (p, b) in self.bindings.items()
            if p == project
            and (chat is None or c == chat)
            and (binding_identity is None or identity == binding_identity)
        ]
        if len(matches) != 1:
            fail("invalid_binding", "select a unique project binding")
        b = matches[0]
        verify_reply = False
        if task_id is not None or reply:
            with self.connection() as db:
                if task_id is not None:
                    one(
                        db, "SELECT id FROM tasks WHERE project=? AND id=?",
                        (project, task_id), "task",
                    )
                if reply:
                    scope = (project, b["identity"], b["chat_id"], reply)
                    row = db.execute(
                        """SELECT p.platform_id FROM messages m JOIN platform_messages p
                           ON p.project=m.project AND p.canonical_id=m.id
                           WHERE m.project=? AND m.identity=? AND m.chat_id=?
                             AND (m.id=? OR p.platform_id=?)
                           UNION ALL
                           SELECT message_id FROM lark_outbox
                           WHERE project=? AND identity=? AND chat_id=? AND message_id=? AND status='sent'
                           LIMIT 1""",
                        (*scope, reply, *scope),
                    ).fetchone()
                    if row is not None:
                        reply = row["platform_id"]
                    elif reply.startswith("om_"):
                        verify_reply = True
                    else:
                        fail("not_found", "reply target not found", 404)
        return dict(identity=b["identity"], chat_id=b["chat_id"], reply_to=reply, verify_reply=verify_reply)
