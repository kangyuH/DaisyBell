"""Isolated V2 dispatcher ledger. No application, network, queue or platform clients."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import sqlite3
except ModuleNotFoundError:
    import pysqlite3 as sqlite3


APP_ID = 0x44535932
HISTORY_LIMIT = 48
INPUTS = ("seed.json", "messages.jsonl", "handbook.md", "sources.json")


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def string(value, name, maximum=4096):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"invalid {name} (1..{maximum} characters required)")
    return value


def strict_keys(value, allowed):
    if not isinstance(value, dict) or set(value) - set(allowed):
        raise ValueError(f"unexpected fields; allowed: {sorted(allowed)}")


def directory(root):
    path = Path(root).absolute()
    if path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("run directory must be a real, existing directory")
    return path


def row(db, sql, *args):
    result = db.execute(sql, args).fetchone()
    return dict(result) if result else None


def records(db, sql, *args):
    return [dict(item) for item in db.execute(sql, args)]


def col(db, sql, *args):
    return [r[0] for r in db.execute(sql, args)]


def next_event(db):
    return "e" + str(db.execute("SELECT coalesce(max(seq),0)+1 FROM task_events").fetchone()[0])


def append_event(db, *, task_id, revision, kind, body, actor, source_ids=(), refs=(),
                 session_id=None, batch_id=None, key=None, relation=None):
    eid = next_event(db)
    structured = []
    for ref in refs:
        strict_keys(ref, {"kind", "key"})
        structured.append((string(ref.get("kind"), "ref kind", 80), string(ref.get("key"), "ref key", 512)))
    if len(structured) > 64 or len(set(structured)) != len(structured):
        raise ValueError("invalid or duplicate refs")
    db.execute("""INSERT INTO task_events(event_id,task_id,revision,kind,body,recorded_by,recorded_at,
                  session_id,batch_id,action_key,refs) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
               (eid, task_id, revision, kind, string(body, "event body", 16000), actor, now(), session_id,
                batch_id, key, encode(list(refs))))
    db.executemany("INSERT INTO event_messages VALUES (?,?)", [(eid, mid) for mid in source_ids])
    db.executemany("INSERT INTO event_refs VALUES (?,?,?)", [(eid, k, v) for k, v in structured])
    if relation is not None:
        db.execute("INSERT INTO event_relations VALUES (?,?,?,?)", (eid, *relation))
    db.execute("""INSERT INTO task_versions SELECT ?,task_id,?,version,parent_id,title
                  FROM tasks WHERE task_id=?""", (eid, revision, task_id))
    if session_id:
        db.execute("INSERT OR IGNORE INTO task_sessions VALUES (?,?)", (task_id, session_id))
    return eid


def import_snapshot(db, files, *, tracking_start, platform, scope, dispatcher, binding):
    if binding is not None:
        fields = {"chat_id","self_open_id","bot_open_id"}
        strict_keys(binding,fields)
        for key in fields:
            string(binding.get(key),key,256)
        if binding["self_open_id"] == binding["bot_open_id"]:
            raise ValueError("self and bot must identify distinct accounts")

    seed = json.loads(files["seed.json"])
    project = string(seed["project"], "project")
    local_zone = ZoneInfo(seed.get("timezone", "Asia/Shanghai"))
    material = {"project": project, "handbook": files["handbook.md"].decode(),
                "sources": json.loads(files["sources.json"]),
                "versions": {n: hashlib.sha256(v).hexdigest() for n, v in files.items()}}
    dispatch_scope = encode([project, dispatcher])
    db.execute("INSERT INTO config VALUES (?,?,?,?,?,0,?,?)",
               (project, platform, scope, dispatch_scope, tracking_start, encode(material), secrets.token_hex(32)))
    names = {}
    first_wake = None
    lines = files["messages.jsonl"].splitlines()
    if type(tracking_start) is not int or not 0 <= tracking_start <= len(lines):
        raise ValueError("tracking_start must be a snapshot position")
    for pos, line in enumerate(lines):
        msg = json.loads(line)
        if msg.get("project") != project or type(msg.get("trigger")) is not bool:
            raise ValueError("foreign project or invalid trigger in snapshot")
        ori = string(msg["id"], "platform message ID", 512)
        # The importer is trusted. Production credentials and model arguments never choose a scope.
        plat = string(msg.get("platform", platform), "platform", 80)
        domain = string(msg.get("scope", scope), "scope", 256)
        chat = string(msg["chat_id"], "chat ID", 256)
        if binding is not None and (chat != binding["chat_id"] or (plat,domain) != (platform,scope)):
            raise ValueError("message outside the frozen receiving scope")
        prior = row(db, "SELECT * FROM messages WHERE platform=? AND scope=? AND ori_id=?", plat, domain, ori)
        if prior:
            if prior["chat_id"] != chat:
                raise ValueError("platform identity conflicts with archived conversation")
            mid = prior["message_id"]
        else:
            mid = f"m{pos+1}"
            mentions = []
            for mention in msg.get("mentions") or []:
                if not isinstance(mention, dict) or not isinstance(mention.get("id"), str):
                    continue
                ident, label = mention["id"], mention.get("name")
                mentions.append({"id": ident, "name": label, "source_message_id": mid})
                if isinstance(label, str) and label.strip():
                    names.setdefault((plat, domain, ident), {})[label] = mid
            sender = msg.get("sender")
            matched = names.get((plat, domain, sender), {})
            created_ms = msg.get("created_at_ms")
            created_local = (datetime.fromtimestamp(created_ms / 1000, local_zone).isoformat()
                             if isinstance(created_ms, (int, float)) else None)
            payload = {"text": msg.get("text"), "sender": sender, "mentions": mentions,
                       "sender_type": msg.get("sender_type"), "timezone": local_zone.key,
                       "created_at_local": created_local,
                       "first_visible_at_local": datetime.fromtimestamp(msg["ts"] / 1000, local_zone).isoformat(),
                       "sender_identity": {"id": sender, "name": next(iter(matched)) if len(matched)==1 else None,
                                           "name_evidence": [{"name": k, "message_id": v} for k,v in matched.items()]},
                       "created_at_ms": msg.get("created_at_ms"), "trigger": msg["trigger"]}
            db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (mid, project, plat, domain, ori, chat, msg.get("thread_id") or None, msg.get("reply_to"),
                        pos, msg["ts"], encode(payload)))
        db.execute("INSERT INTO observations VALUES (?,?,?,?,?)",
                   (pos, mid, msg.get("bot_id"), msg.get("notification_id"), msg["trigger"]))
        if msg["trigger"] and pos >= tracking_start and (plat, domain) == (platform, scope):
            if binding is not None:
                recipients = {m["id"]:m.get("name") for m in msg.get("mentions",[])
                              if isinstance(m,dict) and isinstance(m.get("id"),str)}
                matches = [{"role":role, "id":binding[key], "name":recipients[binding[key]]}
                           for role,key in (("self","self_open_id"),("bot","bot_open_id"))
                           if binding[key] in recipients]
                if not matches:
                    raise ValueError("archived trigger has no structured mention of a bound recipient")
                db.execute("INSERT INTO wake_matches VALUES (?,?)",(pos,encode(matches)))
            db.execute("INSERT OR IGNORE INTO wakeups VALUES (?,?,?)", (dispatch_scope, mid, pos))
            if first_wake is None:
                first_wake = pos

    for node in seed["nodes"]:
        tid = string(node["id"], "task ID", 256)
        parent = node["parent_id"]
        if tid.startswith("$") or (parent is not None and not row(db, "SELECT 1 FROM tasks WHERE task_id=?", parent)):
            raise ValueError("bad seed task or parent")
        db.execute("INSERT INTO tasks VALUES (?,?,?,?,1,?)",
                   (tid, project, parent, string(node["title"], "title", 512), node.get("container_key")))
        source = node.get("source")
        src = row(db, "SELECT * FROM messages WHERE platform=? AND scope=? AND ori_id=?", platform, scope, source)
        if src and first_wake is not None and src["visible_pos"] >= first_wake:
            raise ValueError("future evidence in seed")
        append_event(db, task_id=tid, revision=0, kind="seed", body=node.get("summary") or node["title"],
                     actor="snapshot", source_ids=[src["message_id"]] if src else [],
                     refs=[{"kind":"seed_source", "key":source}] if source and not src else [])
    if len(col(db, "SELECT task_id FROM tasks WHERE parent_id IS NULL")) != 1:
        raise ValueError("exactly one project root is required")


def protect_append_only(db, table):
    """Reject replacement before SQLite resolves any of this table's uniqueness conflicts."""
    # REPLACE can delete conflicting rows without firing DELETE triggers. Cover the
    # rowid (including INTEGER PRIMARY KEY aliases) and every declared UNIQUE key.
    collisions = ["rowid = NEW.rowid"]
    for index in db.execute(f"PRAGMA index_list({table})"):
        if index["unique"]:
            columns = db.execute(f"PRAGMA index_info({index['name']})").fetchall()
            if index["partial"] or any(column["name"] is None for column in columns):
                raise ValueError(f"unsupported partial or expression key on append-only table {table}")
            collisions.append("(" + " AND ".join(f"{c['name']} = NEW.{c['name']}" for c in columns) + ")")
    db.execute(f"""CREATE TRIGGER immutable_{table}_insert BEFORE INSERT ON {table}
                   WHEN EXISTS (SELECT 1 FROM {table} WHERE {" OR ".join(collisions)})
                   BEGIN SELECT RAISE(ABORT,'cannot replace an append-only record'); END""")
    # Generated rowids are positive. Reserve SQLite's provisional (unassigned)
    # rowid so a direct insert cannot make later automatic appends ambiguous.
    db.execute(f"""CREATE TRIGGER immutable_{table}_rowid AFTER INSERT ON {table}
                   WHEN NEW.rowid <= 0 BEGIN SELECT RAISE(ABORT,'expected positive rowid'); END""")
    for operation in ("UPDATE", "DELETE"):
        db.execute(f"""CREATE TRIGGER immutable_{table}_{operation} BEFORE {operation} ON {table}
                       BEGIN SELECT RAISE(ABORT,'append-only record'); END""")


class Store:
    def __init__(self, run_dir):
        self.run_dir = directory(run_dir)
        self.path = self.run_dir / "dispatcher-v2.sqlite3"
        with self.transaction() as db:
            self.config = row(db, "SELECT * FROM config")

    @classmethod
    def initialize(cls, run_dir, *, tracking_start, scope, platform="feishu", dispatcher="dispatcher", binding=None):
        path = directory(run_dir)
        target = path / "dispatcher-v2.sqlite3"
        if target.exists() or target.is_symlink():
            raise ValueError("initialize requires a new run database")
        inputs = directory(path / "inputs")
        files = {}
        for name in INPUTS:
            f = inputs / name
            if f.is_symlink() or not f.is_file():
                raise ValueError(f"invalid input {name}")
            files[name] = f.read_bytes()
        fd, tmp = tempfile.mkstemp(prefix=".v2-init-", dir=path)
        os.close(fd)
        try:
            with closing(sqlite3.connect(tmp)) as db, db:
                db.row_factory = sqlite3.Row
                db.executescript(Path(__file__).with_name("dispatcher_v2_schema.sql").read_text())
                db.execute(f"PRAGMA application_id={APP_ID}")
                for table in ("task_events", "event_messages", "event_relations", "task_versions", "message_receipts",
                              "event_refs", "messages", "batch_messages", "outbox"):
                    protect_append_only(db, table)
                import_snapshot(db, files, tracking_start=tracking_start, platform=string(platform,"platform",80),
                                scope=string(scope,"scope",256), dispatcher=string(dispatcher,"dispatcher",128), binding=binding)
            os.link(tmp, target)
        finally:
            os.unlink(tmp)
        return cls(path)

    @contextmanager
    def transaction(self, write=False):
        if not self.path.is_file() or self.path.is_symlink() or self.path.stat().st_nlink != 1:
            raise ValueError("unsafe V2 database location")
        for suffix in ("-journal","-wal","-shm"):
            side = Path(str(self.path)+suffix)
            if side.is_symlink() or (side.exists() and (not side.is_file() or side.stat().st_nlink != 1)):
                raise ValueError("unsafe SQLite sidecar")
        mode = "rw" if write else "ro"
        with closing(sqlite3.connect(self.path.as_uri()+"?mode="+mode, uri=True, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            if db.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
                raise ValueError("not a V2 experiment database")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def _wake(self, db, anchor_ori_id):
        return row(db, """SELECT m.*,w.visible_through FROM wakeups w JOIN messages m ON w.anchor_id=m.message_id
                          WHERE m.ori_id=? AND m.scope=? AND m.platform=? AND w.dispatcher_scope=?""",
                   anchor_ori_id, self.config["scope"], self.config["platform"], self.config["dispatcher_scope"])

    def result(self, anchor_ori_id):
        with self.transaction() as db:
            anchor = self._wake(db, anchor_ori_id)
            if anchor:
                batch = row(db, "SELECT receipt FROM dispatch_batches WHERE anchor_id=? AND dispatcher_scope=?",
                            anchor["message_id"], self.config["dispatcher_scope"])
                if batch and batch["receipt"]:
                    return json.loads(batch["receipt"])
        return None

    def claim(self, anchor_ori_id, session_id, *, runtime="pi", metadata=None):
        string(session_id,"session ID",256)
        with self.transaction(True) as db:
            anchor = self._wake(db, anchor_ori_id)
            if not anchor:
                raise ValueError("unknown or unauthorized wake")
            scope = self.config["dispatcher_scope"]
            mid = anchor["message_id"]
            upper = anchor["visible_through"]
            bid = "b-"+mid
            b = row(db, "SELECT * FROM dispatch_batches WHERE batch_id=?", bid)
            if b and b["receipt"]:
                return BoundBatch(self,bid,b["session_id"])
            missing = row(db, """SELECT w.anchor_id FROM wakeups w LEFT JOIN dispatch_batches d
                                   ON d.anchor_id=w.anchor_id AND d.dispatcher_scope=w.dispatcher_scope
                                   WHERE w.dispatcher_scope=? AND w.visible_through<?
                                   AND (d.status IS NULL OR d.status<>'completed') ORDER BY w.visible_through LIMIT 1""",
                          scope,upper)
            if missing:
                raise ValueError(f"earlier wake requires recovery: {missing['anchor_id']}")
            earlier = row(db, """SELECT batch_id,status FROM dispatch_batches WHERE batch_id<>?
                                 AND (status<>'completed' OR visible_through>?) LIMIT 1""", bid, upper)
            if earlier:
                raise ValueError(f"sequential replay conflict with {earlier['batch_id']} {earlier['status']}")
            rev = db.execute("SELECT revision FROM config").fetchone()[0]
            if not b:
                db.execute("""INSERT INTO dispatch_batches(batch_id,dispatcher_scope,anchor_id,visible_through,
                              thread_id,base_revision,status,generation) VALUES (?,?,?,?,?,?,'pending',0)""",
                           (bid,scope,mid,upper,anchor["thread_id"],rev))
                members = col(db, """SELECT m.message_id FROM messages m WHERE m.platform=? AND m.scope=?
                    AND m.chat_id=? AND ((m.thread_id=? AND m.visible_pos>=?) OR m.message_id=?)
                    AND m.visible_pos<=? AND NOT EXISTS(SELECT 1 FROM message_receipts r
                    WHERE r.message_id=m.message_id AND r.dispatcher_scope=?) ORDER BY m.visible_pos""",
                              anchor["platform"],anchor["scope"],anchor["chat_id"],anchor["thread_id"],
                              self.config["tracking_start"],mid,upper,scope)
                # Another bot can first observe a qualifying mention after this message
                # was handled as background. Keep its original receipt and freeze just
                # the remaining same-thread increment, including a genuinely empty one.
                db.executemany("INSERT INTO batch_messages VALUES (?,?,?)",[(bid,m,i) for i,m in enumerate(members)])
            elif b["session_id"] == session_id:
                if b["status"] != "running":
                    raise ValueError("failed attempt needs a fresh session ID")
                return BoundBatch(self,bid,session_id)
            else:
                db.execute("""UPDATE attempts SET status='superseded',ended_at=? WHERE session_id=?
                              AND status='running'""",(now(),b["session_id"]))
            gen = (b["generation"] if b else 0)+1
            db.execute("INSERT INTO agent_sessions VALUES (?,?,?,?)",(session_id,runtime,"dispatcher",encode(metadata or {})))
            db.execute("""UPDATE dispatch_batches SET session_id=?,generation=?,base_revision=?,status='running'
                          WHERE batch_id=?""",(session_id,gen,rev,bid))
            db.execute("INSERT INTO attempts VALUES (?,?,?,'running',NULL,?,NULL)",(session_id,bid,gen,now()))
        return BoundBatch(self,bid,session_id)

    def resume(self, anchor_ori_id, session_id):
        with self.transaction() as db:
            anchor = self._wake(db, anchor_ori_id)
            if not anchor:
                raise ValueError("unknown wake")
            b = row(db, "SELECT * FROM dispatch_batches WHERE anchor_id=? AND session_id=?",
                    anchor["message_id"],session_id)
            if not b or b["status"] not in ("running","completed"):
                raise ValueError("no active bound session")
        return BoundBatch(self,b["batch_id"],session_id)

    def append_observation(self, task_id, body, actor_or_session, refs, request_key):
        """Trusted local operator/agent surface. No dispatcher MCP registration."""
        string(actor_or_session,"actor or session",256)
        string(request_key,"request key",256)
        req = digest([task_id,body,actor_or_session,refs])
        with self.transaction(True) as db:
            prior = row(db,"SELECT * FROM observation_requests WHERE request_key=?",request_key)
            if prior:
                if prior["request_hash"] != req:
                    raise ValueError("observation key already used")
                return {"event_id":prior["event_id"],"task_id":task_id}
            if not row(db,"SELECT task_id FROM tasks WHERE task_id=?",task_id):
                raise ValueError("unknown task")
            db.execute("UPDATE config SET revision=revision+1")
            rev = db.execute("SELECT revision FROM config").fetchone()[0]
            db.execute("UPDATE tasks SET version=version+1 WHERE task_id=?",(task_id,))
            sid = row(db,"SELECT session_id FROM agent_sessions WHERE session_id=?",actor_or_session)
            eid = append_event(db, task_id=task_id,revision=rev,kind="observation",body=body,actor=actor_or_session,
                               refs=refs,session_id=sid["session_id"] if sid else None)
            db.execute("INSERT INTO observation_requests VALUES (?,?,?)",(request_key,req,eid))
        return {"event_id":eid,"task_id":task_id}

    def lookup_ref(self, kind, key):
        with self.transaction() as db:
            return records(db,"""SELECT e.event_id,e.task_id FROM event_refs r JOIN task_events e USING(event_id)
                                 WHERE r.kind=? AND r.key=? ORDER BY e.seq""",kind,key)


class BoundBatch:
    def __init__(self, store, batch_id, session_id):
        self.store = store
        self.batch_id = batch_id
        self.session_id = session_id

    def _batch(self, db):
        b = row(db,"SELECT * FROM dispatch_batches WHERE batch_id=?",self.batch_id)
        if not b or b["session_id"] != self.session_id or b["status"] not in ("running","completed"):
            raise ValueError("stale session; recover with the current attempt")
        return b

    def _mark(self, db, *items):
        db.executemany("INSERT OR IGNORE INTO session_reads VALUES (?,?)",[(self.session_id,i) for i in items])

    def _members(self, db):
        return col(db,"SELECT message_id FROM batch_messages WHERE batch_id=? ORDER BY position",self.batch_id)

    def _offset(self, cursor, binding):
        if cursor is None:
            return 0
        parts = cursor.split(".",1)
        if len(parts)!=2 or not parts[0].isdigit() or not hmac.compare_digest(cursor,self._cursor(int(parts[0]),binding)):
            raise ValueError("cursor does not belong to the requested view")
        return int(parts[0])

    def _cursor(self, offset, binding):
        key = bytes.fromhex(self.store.config["cursor_secret"])
        tag = hmac.new(key,encode([self.batch_id,self.session_id,binding,offset]).encode(),"sha256").hexdigest()[:24]
        return f"{offset}.{tag}"

    def _page(self, values, cursor, limit, binding, maximum=60):
        if type(limit) is not int or not 1 <= limit <= maximum:
            raise ValueError(f"page limit must be 1..{maximum}")
        offset = self._offset(cursor,binding)
        end = offset + limit
        return values[offset:end], self._cursor(end,binding) if end < len(values) else None

    def project_context(self):
        with self.store.transaction(True) as db:
            self._batch(db)
            self._mark(db,"project")
            return json.loads(self.store.config["material"])

    def _message(self, db, b, mid):
        return row(db,"""SELECT m.* FROM messages m JOIN messages a ON a.message_id=?
                         WHERE m.message_id=? AND m.visible_pos<=? AND m.project_id=a.project_id
                         AND m.platform=a.platform AND m.scope=a.scope AND m.chat_id=a.chat_id""",
                   b["anchor_id"],mid,b["visible_through"])

    def _record(self, db, m, upper):
        result = {k:v for k,v in m.items() if k != "payload"}
        result.update(json.loads(m["payload"]))
        reply = row(db,"""SELECT message_id FROM messages WHERE platform=? AND scope=? AND ori_id=? AND chat_id=?
                          AND visible_pos<=?""",m["platform"],m["scope"],m["reply_ori_id"],m["chat_id"],upper)
        result["reply_to"] = reply["message_id"] if reply else None
        return result

    def batch_context(self, cursor=None, limit=40):
        with self.store.transaction(True) as db:
            b = self._batch(db)
            members = self._members(db)
            page,nxt = self._page(members,cursor,limit,"batch",50)
            self._mark(db,"batch",*("member:"+mid for mid in page))
            read_count = db.execute("""SELECT count(*) FROM session_reads
                                       WHERE session_id=? AND item LIKE 'member:%'""", (self.session_id,)).fetchone()[0]
            offset = self._offset(cursor,"batch")
            trigger = row(db, """SELECT pos,bot,notification,trigger FROM observations
                                  WHERE pos=? AND message_id=?""",b["visible_through"],b["anchor_id"])
            matches = row(db,"SELECT recipients FROM wake_matches WHERE pos=?", b["visible_through"])
            if matches:
                accounts = json.loads(matches["recipients"])
                trigger["matched_dispatcher_accounts"] = accounts
                role_labels = {"self": "调度器受托跟进的本人账号", "bot": "调度器的机器人账号"}
                trigger["matched_account_role_meanings"] = {a["role"]: role_labels[a["role"]] for a in accounts}
            prior = row(db, """SELECT r.batch_id,r.outcome,r.reason FROM message_receipts r
                                JOIN dispatch_batches past ON past.batch_id=r.batch_id
                                WHERE r.message_id=? AND r.dispatcher_scope=? AND past.final_revision<=?""",
                        b["anchor_id"],b["dispatcher_scope"],b["base_revision"])
            anchor_context = None if prior is None else self._record(
                db,self._message(db,b,b["anchor_id"]),b["visible_through"])

            return {"batch_id":self.batch_id,"anchor_id":b["anchor_id"],"visible_through":b["visible_through"],
                    "tracking_start":self.store.config["tracking_start"],"trigger_reason":"authorized archived mention",
                    "trigger_observation":trigger,"previous_anchor_receipt":prior,"already_handled_anchor":anchor_context,
                    "member_ids":members, "page_start":offset, "page_end_exclusive":offset+len(page),
                    "read_count":read_count, "all_members_read":read_count==len(members),
                    "total":len(members),"members":[self._record(db,self._message(db,b,m),b["visible_through"]) for m in page],
                    "next_cursor":nxt}

    def _history_remaining(self, db):
        return HISTORY_LIMIT - db.execute("SELECT coalesce(sum(count),0) FROM history_reads WHERE session_id=?",
                                          (self.session_id,)).fetchone()[0]

    def _add_prior_dispatch(self, db, batch, history):
        """Annotate only originals already selected and charged on this same-thread history page."""
        if not history or not batch["thread_id"]:
            return
        by_id = {m["message_id"]:m for m in history}
        slots = ",".join("?" for _ in by_id)
        revision = batch["base_revision"]
        receipts = records(db, f"""SELECT r.message_id,r.outcome,r.batch_id,d.visible_through
            FROM message_receipts r JOIN dispatch_batches d USING(batch_id)
            WHERE r.message_id IN ({slots}) AND r.dispatcher_scope=? AND d.thread_id=?
              AND d.final_revision<=? AND d.visible_through<=?""",
            *by_id, batch["dispatcher_scope"], batch["thread_id"], revision, batch["visible_through"])
        if not receipts:
            return
        for receipt in receipts:
            by_id[receipt["message_id"]]["prior_dispatch"] = {
                "outcome":receipt["outcome"], "batch_id":receipt["batch_id"],
                "disposed_at_visible_pos":receipt["visible_through"], "targets":[], "more_targets":False}
        # Only the original disposition's event edges, still valid at this read boundary.
        # Later incidental evidence links do not imply that the old message was reassigned.
        handled_ids = [receipt["message_id"] for receipt in receipts]
        handled_slots = ",".join("?" for _ in handled_ids)
        links = records(db, f"""SELECT x.message_id,e.event_id,e.task_id
            FROM event_messages x JOIN task_events e USING(event_id)
            JOIN message_receipts r ON r.message_id=x.message_id AND r.batch_id=e.batch_id
            WHERE r.dispatcher_scope=? AND x.message_id IN ({handled_slots}) AND e.revision<=?
              AND NOT EXISTS (SELECT 1 FROM event_relations rel JOIN task_events fix USING(event_id)
                  WHERE rel.target_event_id=e.event_id AND fix.revision<=?
                    AND (rel.kind IN ('correct','replace') OR rel.target_message_id=x.message_id))
            ORDER BY e.seq""", batch["dispatcher_scope"], *handled_ids, revision, revision)
        if not links:
            return
        tree = {t["task_id"]:t for t in self._tree_at(db,revision)}
        for link in links:
            receipt = by_id[link["message_id"]]["prior_dispatch"]
            if len(receipt["targets"]) >= 4:
                receipt["more_targets"] = True
                continue
            task = tree[link["task_id"]]
            receipt["targets"].append({"event_id":link["event_id"], "task_id":task["task_id"],
                "title":task["title"], "version":task["version"],
                "ancestors":[{"task_id":key, "title":tree[key]["title"]} for key in task["ancestors"]]})

    def message_context(self, message_id, cursor=None, limit=8):
        started = time.monotonic()
        with self.store.transaction(True) as db:
            b = self._batch(db)
            m = self._message(db,b,message_id)
            anchor = self._message(db,b,b["anchor_id"])
            if not m or (message_id!=b["anchor_id"] and (not anchor["thread_id"] or m["thread_id"]!=anchor["thread_id"])):
                raise ValueError("message outside bound thread")
            member_set = set(self._members(db))
            previous = records(db,"""SELECT m.* FROM messages m WHERE m.platform=? AND m.scope=? AND m.chat_id=?
                AND m.thread_id=? AND m.visible_pos<? AND NOT EXISTS (SELECT 1 FROM batch_messages bm
                WHERE bm.batch_id=? AND bm.message_id=m.message_id) ORDER BY m.visible_pos DESC""",
                               m["platform"],m["scope"],m["chat_id"],m["thread_id"],m["visible_pos"],self.batch_id)
            main = self._record(db,m,b["visible_through"])
            reply = self._message(db,b,main["reply_to"]) if main["reply_to"] else None
            remaining = self._history_remaining(db)
            mandatory = set()
            if m["message_id"] not in member_set:
                mandatory.add(m["message_id"])
            if reply and reply["message_id"] not in member_set:
                mandatory.add(reply["message_id"])
            if len(mandatory)>remaining:
                raise ValueError("history budget exhausted")
            if reply:
                previous = [p for p in previous if p["message_id"]!=reply["message_id"]]
            if type(limit) is not int or not 1<=limit<=24:
                raise ValueError("history limit must be 1..24")
            binding = ["history",message_id]
            offset = self._offset(cursor,binding)
            n = min(limit,remaining-len(mandatory))
            page = previous[offset:offset+n]
            end = offset+len(page)
            charged = sorted(mandatory.union(p["message_id"] for p in page))
            rest = remaining-len(charged)
            db.execute("INSERT INTO history_reads(session_id,message_ids,count,elapsed_ms) VALUES (?,?,?,?)",
                       (self.session_id,encode(charged),len(charged),int((time.monotonic()-started)*1000)))
            history = [self._record(db,item,b["visible_through"]) for item in page]
            reply_record = self._record(db,reply,b["visible_through"]) if reply else None
            selected = [*history, main]
            if reply_record:
                selected.append(reply_record)
            self._add_prior_dispatch(db,b,[item for item in selected if item["message_id"] in charged
                                          and item["thread_id"] == b["thread_id"]])
            return {"message":main,"reply":reply_record,
                    "history":history,
                    "visible_through":b["visible_through"],"history_total":len(previous),"remaining_budget":rest,
                    "budget_exhausted":end<len(previous) and rest==0,
                    "next_cursor":self._cursor(end,binding) if end<len(previous) and rest>0 else None}

    def _revision(self,b):
        return b["final_revision"] if b["status"]=="completed" else b["base_revision"]

    def _tree_at(self,db,revision):
        items = records(db,"""SELECT t.task_id,t.project_id,v.parent_id,v.title,v.version
                          FROM task_versions v JOIN tasks t USING(task_id) WHERE v.revision<=?
                          AND v.version=(SELECT max(v2.version) FROM task_versions v2
                              WHERE v2.task_id=v.task_id AND v2.revision<=?) ORDER BY t.rowid""",
                        revision,revision)
        lookup = {t["task_id"]:t for t in items}
        for t in items:
            parents = []
            pid = t["parent_id"]
            while pid:
                parents.append(pid)
                pid = lookup[pid]["parent_id"]
            t["ancestors"] = parents[::-1]
        return items

    def task_tree(self, task_id=None, query="", cursor=None, limit=60):
        with self.store.transaction(True) as db:
            b = self._batch(db)
            tasks = self._tree_at(db,self._revision(b))
            if task_id is not None and not any(t["task_id"]==task_id for t in tasks):
                raise ValueError("unknown subtree")
            selected = [t for t in tasks if (task_id is None or task_id==t["task_id"] or task_id in t["ancestors"])
                        and query.casefold() in t["title"].casefold()]
            binding = ["tree",task_id,query,self._revision(b)]
            page,nxt = self._page(selected,cursor,limit,binding,200)
            if task_id is None and not query and cursor is None:
                self._mark(db,"tree")
            return {"tasks":page,"total":len(selected),"revision":self._revision(b),"next_cursor":nxt}

    def _event(self, db, b, event, *, original_reader=None):
        rev = self._revision(b)
        links = records(db,"""SELECT r.* FROM event_relations r JOIN task_events e USING(event_id)
                              WHERE target_event_id=? AND e.revision<=? ORDER BY e.seq""",event["event_id"],rev)
        valid = not any(r["kind"] in ("correct","replace") for r in links)
        invalid = {r["target_message_id"] for r in links if r["kind"]=="invalidate_source"}
        sources = []
        for mid in col(db,"SELECT message_id FROM event_messages WHERE event_id=? ORDER BY rowid",event["event_id"]):
            msg = self._message(db,b,mid)
            if msg:
                src = {"message_id":mid,"valid":valid and mid not in invalid}
                if original_reader:
                    original = original_reader(msg)
                    if original is not None:
                        src["original"] = original
                    else:
                        src["original_omitted"] = "history budget exhausted"
                sources.append(src)
        relation = row(db,"SELECT * FROM event_relations WHERE event_id=?",event["event_id"])
        return {**event,"refs":json.loads(event["refs"]),"valid":valid,"sources":sources,
                "corrections":links,"relation":relation}

    def get_message_tasks(self,message_id=None,ori_id=None,im_platform=None,cursor=None):
        with self.store.transaction() as db:
            b = self._batch(db)
            if (message_id is None)==(ori_id is None) or (message_id is not None and im_platform is not None):
                raise ValueError("provide message_id or ori_id plus platform")
            if ori_id is not None:
                anchor = self._message(db,b,b["anchor_id"])
                ids = col(db,"""SELECT message_id FROM messages WHERE ori_id=? AND platform=? AND scope=?
                                AND chat_id=? AND visible_pos<=?""",ori_id,im_platform or anchor["platform"],
                          anchor["scope"],anchor["chat_id"],b["visible_through"])
                message_id = ids[0] if ids else None
            m = self._message(db,b,message_id)
            if not m:
                return {"status":"unknown_or_invisible","events":[],"tasks":[]}
            receipt = row(db,"""SELECT r.* FROM message_receipts r JOIN dispatch_batches d USING(batch_id)
                                WHERE r.message_id=? AND r.dispatcher_scope=? AND d.final_revision<=?""",
                          message_id,b["dispatcher_scope"],self._revision(b))
            events = records(db,"""SELECT e.* FROM event_messages x JOIN task_events e USING(event_id)
                                    WHERE x.message_id=? AND e.revision<=? ORDER BY e.seq""",message_id,self._revision(b))
            page,nxt = self._page(events,cursor,12,["links",message_id,self._revision(b)])
            found = [self._event(db,b,e) for e in page]
            valid = [e["task_id"] for e in found if any(s["message_id"]==message_id and s["valid"] for s in e["sources"])]
            return {"message_id":message_id,"status":receipt["outcome"] if receipt else "pending",
                    "receipt":receipt,"events":found,"tasks":list(dict.fromkeys(valid)),"total":len(events),"next_cursor":nxt}

    def task_detail(self, task_id,cursor=None,limit=5):
        started = time.monotonic()
        with self.store.transaction(True) as db:
            b = self._batch(db)
            tree = self._tree_at(db,self._revision(b))
            task = next((t for t in tree if t["task_id"]==task_id),None)
            if not task:
                raise ValueError("unknown task")
            events = records(db,"SELECT * FROM task_events WHERE task_id=? AND revision<=? ORDER BY seq DESC",
                             task_id,self._revision(b))
            page,nxt = self._page(events,cursor,limit,["events",task_id,self._revision(b)],12)
            remaining = self._history_remaining(db)
            members = set(self._members(db))
            charged = []
            def read_original(msg):
                if msg["message_id"] not in members:
                    if len(charged)>=remaining:
                        return None
                    charged.append(msg["message_id"])
                return self._record(db,msg,b["visible_through"])
            details = [self._event(db,b,e,original_reader=read_original) for e in page]
            db.execute("INSERT INTO history_reads(session_id,message_ids,count,elapsed_ms) VALUES (?,?,?,?)",
                       (self.session_id,encode(charged),len(charged),int((time.monotonic()-started)*1000)))
            return {"remaining_budget":remaining-len(charged),"task":task,"children":[t["task_id"] for t in tree if t["parent_id"]==task_id],
                    "total":len(events),"next_cursor":nxt,"events":details}

    def dispatch_result(self):
        with self.store.transaction() as db:
            b = self._batch(db)
            return {"batch_id":self.batch_id,"status":b["status"],"member_ids":self._members(db),
                    "attempts":records(db,"SELECT * FROM attempts WHERE batch_id=? ORDER BY generation",self.batch_id),
                    "receipt":json.loads(b["receipt"]) if b["receipt"] else None}

    def fail(self,reason):
        with self.store.transaction(True) as db:
            b = self._batch(db)
            if not b["receipt"]:
                db.execute("UPDATE attempts SET status='failed',reason=?,ended_at=? WHERE session_id=?",
                           (str(reason)[:8000],now(),self.session_id))
                db.execute("UPDATE dispatch_batches SET status='failed' WHERE batch_id=?",(self.batch_id,))


    def apply_decision(self,request_key,actions,dispositions):
        string(request_key,"request_key",256)
        string(request_key,"request key",256)
        request = [actions,dispositions]
        if len(encode(request).encode())>1024*1024:
            raise ValueError("submission exceeds 1 MiB")
        fingerprint = digest(request)
        with self.store.transaction(True) as db:
            existing = row(db,"SELECT * FROM dispatch_batches WHERE batch_id=?",self.batch_id)
            if existing and existing["receipt"]:
                if (request_key,fingerprint)!=(existing["request_key"],existing["request_hash"]):
                    raise ValueError("completed batch has a different request key or content")
                return json.loads(existing["receipt"])
            b = self._batch(db)
            revision = db.execute("SELECT revision FROM config").fetchone()[0]
            if revision!=b["base_revision"]:
                raise ValueError("tree revision changed; reclaim and reread the batch")
            members = self._members(db)
            if not isinstance(actions,list) or len(actions)>128:
                raise ValueError("maximum 128 actions")
            if not isinstance(dispositions,list) or len(dispositions)!=len(members):
                raise ValueError("one disposition is required for each frozen member")
            seen = set(col(db,"SELECT item FROM session_reads WHERE session_id=?",self.session_id))
            required = {"project","tree","batch"} | {"member:"+m for m in members}
            if required-seen:
                raise ValueError(f"read project_context, unfiltered task_tree and all batch_context pages; {len(required-seen)} reads missing")
            rev = revision+1
            by_member = {mid:[] for mid in members}
            targets = {}
            versions = {t["task_id"]:t["version"] for t in self._tree_at(db,self._revision(b))}
            writes = []
            edge_count = 0
            for action in actions:
                if not isinstance(action,dict):
                    raise ValueError("each action must be an object")
                key = string(action.get("key"),"action key",80)
                if key.startswith("$") or key in targets:
                    raise ValueError("duplicate or reserved action key")
                ids = action.get("source_ids")
                if not isinstance(ids,list) or not ids or not all(isinstance(i,str) for i in ids) or len(set(ids))!=len(ids):
                    raise ValueError("source_ids must be a nonempty list of unique internal IDs")
                if not any(i in by_member for i in ids):
                    raise ValueError("every dispatcher action needs at least one current batch source")
                edge_count += len(ids)
                if edge_count>4096:
                    raise ValueError("batch exceeds 4096 source links")
                for mid in ids:
                    if not self._message(db,b,mid):
                        raise ValueError("unknown or invisible source")
                    if mid in by_member:
                        by_member[mid].append(key)
                write = self._action(db,b,rev,action,targets,versions)
                writes.append(write)
                targets[key] = write
            done = {}
            mismatches = {}
            for d in dispositions:
                strict_keys(d,{"message_id","outcome","action_keys","reason"})
                mid = d.get("message_id")
                if mid not in by_member or mid in done or mid in mismatches:
                    raise ValueError("duplicate or out-of-batch disposition")
                keys = d.get("action_keys",[])
                if not isinstance(keys,list) or not all(isinstance(k,str) for k in keys) or len(set(keys))!=len(keys):
                    raise ValueError("action_keys must be a list of unique keys")
                expected = by_member[mid]
                if set(expected)!=set(keys) or d.get("outcome")!=("acted" if expected else "noop"):
                    mismatches[mid] = {"declared":keys, "citing_actions":expected,
                                       "required_outcome":"acted" if expected else "noop"}
                    continue
                reason = d.get("reason")
                if not expected or reason is not None:
                    string(reason,"disposition reason",4096)
                db.execute("INSERT INTO message_receipts VALUES (?,?,?,?,?)",
                           (b["dispatcher_scope"],mid,self.batch_id,d["outcome"],reason))
                done[mid] = {"message_id":mid,"outcome":d["outcome"],"reason":reason,"action_keys":keys,
                             "event_ids":[targets[k]["event_id"] for k in keys],
                             "task_ids":list(dict.fromkeys(targets[k]["task_id"] for k in keys))}
            if mismatches:
                raise ValueError("disposition disagrees with action source edges for these members: "
                                 + encode(mismatches) + ". Correct sources or dispositions and submit the full batch.")
            out = None
            if writes:
                out = "out-"+self.batch_id
                db.execute("INSERT INTO outbox VALUES (?,?,?,?)",
                           (out,self.batch_id,"dispatch_receipt",encode({"transport":"recording","actions":writes})))
            receipt = {"batch_id":self.batch_id,"anchor_id":b["anchor_id"],"session_id":self.session_id,
                       "request_key":request_key,"status":"completed","revision":rev,"actions":writes,
                       "dispositions":[done[m] for m in members],"outbox_id":out}
            db.execute("UPDATE config SET revision=?",(rev,))
            db.execute("""UPDATE dispatch_batches SET status='completed',request_key=?,request_hash=?,receipt=?,
                          final_revision=? WHERE batch_id=?""",(request_key,fingerprint,encode(receipt),rev,self.batch_id))
            db.execute("UPDATE attempts SET status='completed',ended_at=? WHERE session_id=?",(now(),self.session_id))
            return receipt

    def _action(self,db,b,rev,a,targets,versions):
        def task_id(value):
            value = string(value,"task reference",256)
            if value.startswith("$"):
                prev = targets.get(value[1:])
                if not prev or prev["kind"]!="create":
                    raise ValueError("reference must name a preceding create key")
                return prev["task_id"]
            if value in targets and targets[value]["kind"] == "create":
                if not row(db, "SELECT 1 FROM tasks WHERE task_id=?", value):
                    raise ValueError(
                        f"动作 {value!r} 是本批先前的创建动作。请使用 ${value} 引用它产生的任务。"
                    )
            return value

        kind = a.get("kind")
        fields = {"key","kind","body","source_ids","refs"}
        extra = {"create":{"parent_id","title","container_key"}, "follow":set(), "rename":{"title"},
                 "move":{"parent_id"}, "correct":{"target_event_id"}, "replace":{"target_event_id"},
                 "invalidate_source":{"target_event_id","target_message_id"}}
        if kind not in extra:
            raise ValueError("unknown action kind")
        strict_keys(a,fields|extra[kind]|({"task_id","expected_version"} if kind!="create" else set()))
        project = self.store.config["project_id"]
        if kind=="create":
            pid = task_id(a.get("parent_id"))
            if not row(db,"SELECT task_id FROM tasks WHERE project_id=? AND task_id=?",project,pid):
                raise ValueError(f"无法在当前项目定位父任务 {pid!r}。请按 task_tree 中的 task_id 或本批先前创建动作的 $key 引用。")
            tid = "t-"+uuid.uuid4().hex[:16]
            ckey = a.get("container_key")
            if ckey is not None:
                string(ckey,"container key",128)
            db.execute("INSERT INTO tasks VALUES (?,?,?,?,1,?)",
                       (tid,project,pid,string(a.get("title"),"title",512),ckey))
            versions[tid] = 1
        else:
            tid = task_id(a.get("task_id"))
            existing = row(db,"SELECT * FROM tasks WHERE project_id=? AND task_id=?",project,tid)
            if not existing or type(a.get("expected_version")) is not int or a["expected_version"]!=versions[tid]:
                raise ValueError(f"unknown task or stale expected_version for {tid}; use version at batch start")
            if kind=="rename":
                db.execute("UPDATE tasks SET title=? WHERE task_id=?",(string(a.get("title"),"title",512),tid))
            if kind=="move":
                pid = task_id(a.get("parent_id"))
                parent = row(db,"SELECT * FROM tasks WHERE project_id=? AND task_id=?",project,pid)
                if existing["parent_id"] is None or not parent:
                    raise ValueError("cannot move root or use foreign parent")
                while parent:
                    if parent["task_id"]==tid:
                        raise ValueError("move would create a cycle")
                    parent = row(db,"SELECT * FROM tasks WHERE task_id=?",parent["parent_id"])
                db.execute("UPDATE tasks SET parent_id=? WHERE task_id=?",(pid,tid))
            db.execute("UPDATE tasks SET version=version+1 WHERE task_id=?",(tid,))
        relation = None
        if kind in ("correct","replace","invalidate_source"):
            target = row(db,"SELECT * FROM task_events WHERE event_id=? AND revision<=?",
                         a.get("target_event_id"),b["base_revision"])
            if not target or (kind!="replace" and target["task_id"]!=tid):
                raise ValueError("unknown correction target or wrong task")
            mid = a.get("target_message_id")
            if kind=="invalidate_source":
                if not self._message(db,b,mid) or not row(db,
                    "SELECT 1 FROM event_messages WHERE event_id=? AND message_id=?",target["event_id"],mid):
                    raise ValueError("source correction must target an existing visible edge")
                if mid in a["source_ids"]:
                    raise ValueError("invalidated source cannot support its own correction")
            relation = (kind, target["event_id"], mid)
        eid = append_event(db,task_id=tid,revision=rev,kind=kind,body=a.get("body"),actor="dispatcher",
                           source_ids=a["source_ids"],refs=a.get("refs",[]),session_id=self.session_id,
                           batch_id=self.batch_id,key=a["key"],relation=relation)
        task = row(db,"SELECT * FROM tasks WHERE task_id=?",tid)
        return {"key":a["key"],"kind":kind,"task_id":tid,"event_id":eid,"version":task["version"]}
