"""Project-scoped task reads and atomic, attributed developer writes."""

import json
from urllib.parse import quote

from . import classification
from .events import PUBLIC_EVENTS
from .fragments import read_fragments
from .store import Problem, allrows, digest, fail, ident, need, one, packed


def task_uri(project, task_id):
    return f"daisy://projects/{quote(project, safe='')}/tasks/{quote(task_id, safe='')}"


def _task(db, project, task_id):
    return one(
        db, "SELECT * FROM tasks WHERE project=? AND id=?",
        (project, need(task_id, "task_id")), "task",
    )


def _source_rows(db, project, task_id=None):
    sql = """SELECT a.task_id,d.source_agent,d.session_id,d.id AS daisy_session_id,
                    d.actor,a.created
             FROM task_agent_sources a JOIN developer_sources d
               ON d.project=a.project AND d.id=a.source_id
             WHERE a.project=?"""
    args = [project]
    if task_id is not None:
        sql += " AND a.task_id=?"
        args.append(task_id)
    return allrows(db, sql + " ORDER BY a.rowid", args)


def enrich_snapshot(db, project, data):
    """Add developer metadata to the existing workbench projection in one read transaction."""
    specs = {
        row["task_id"]: row for row in db.execute(
            "SELECT task_id,goal,acceptance FROM developer_task_specs WHERE project=?", (project,)
        )
    }
    tasks = {t["id"]: t for t in data["tasks"]}
    for tid, task in tasks.items():
        spec = specs.get(tid)
        task.update(goal=spec["goal"] if spec else None,
                    acceptance=spec["acceptance"] if spec else None, agent_sources=[])
    for source in _source_rows(db, project):
        tasks[source.pop("task_id")]["agent_sources"].append(source)


def _page(a, scope):
    size = a.get("limit", 25)
    if type(size) is not int or not 1 <= size <= 100:
        fail("invalid_input", "limit must be between 1 and 100")
    prefix = digest(packed(scope))[:20] + "."
    cursor = a.get("cursor")
    if cursor is None:
        return size, None, prefix
    if not isinstance(cursor, str) or not cursor.startswith(prefix):
        fail("invalid_input", "cursor belongs to a different query")
    suffix = cursor[len(prefix):]
    if not suffix.isascii() or not suffix.isdecimal() or len(suffix) > 19:
        fail("invalid_input", "invalid cursor")
    position = int(suffix)
    if not 0 < position <= 2**63 - 1:
        fail("invalid_input", "invalid cursor")
    return size, position, prefix


def _window(rows, limit, prefix):
    page = rows[:limit]
    cursor = prefix + str(page[-1]["position"]) if len(rows) > limit else None
    for row in page:
        del row["position"]
    return page, cursor


def _ref(project, row):
    return dict(id=row["id"], title=row["title"], uri=task_uri(project, row["id"]))


def _path(db, project, parent):
    rows = db.execute(
        """WITH RECURSIVE lineage(id,title,parent_id,depth) AS (
             SELECT id,title,parent_id,1 FROM tasks WHERE project=? AND id=?
             UNION ALL SELECT t.id,t.title,t.parent_id,l.depth+1
             FROM tasks t JOIN lineage l ON t.id=l.parent_id WHERE t.project=?
           ) SELECT id,title FROM lineage ORDER BY depth DESC""",
        (project, parent, project),
    )
    return [_ref(project, row) for row in rows]


def _search(db, a, actor):
    project = a["project"]
    filters = {key: need(a[key], key) for key in ("query", "source_agent", "session_id",
                                                            "library", "node_id", "delivery_period") if key in a}
    limit, after, prefix = _page(a, ["search", project, actor, filters])
    sql = "SELECT t.rowid AS position,t.* FROM tasks t WHERE t.project=? AND t.rowid>?"
    params = [project, after or 0]
    sql += classification.filters(filters, params)
    if "query" in filters:
        sql += " AND (instr(lower(t.title),lower(?))>0 OR t.id=?)"
        params.extend([filters["query"]] * 2)
    if "session_id" in filters or "source_agent" in filters:
        sql += """ AND EXISTS (SELECT 1 FROM task_agent_sources a JOIN developer_sources d
                    ON a.project=d.project AND a.source_id=d.id
                    WHERE a.project=t.project AND a.task_id=t.id AND d.actor=?"""
        params.append(actor)
        for key in ("source_agent", "session_id"):
            if key in filters:
                sql += f" AND d.{key}=?"
                params.append(filters[key])
        sql += ")"
    rows = allrows(db, sql + " ORDER BY t.rowid LIMIT ?", (*params, limit + 1))
    tasks, cursor = _window(rows, limit, prefix)
    classification.enrich(db, project, tasks)
    for task in tasks:
        task.update(uri=task_uri(project, task["id"]), parent_path=_path(db, project, task["parent_id"]))
    return dict(tasks=tasks, next_cursor=cursor)


def fragment_index(fragments):
    """Collect task-specific outputs without changing the original message index."""
    index = {}
    for part in fragments:
        index.setdefault((part["event_id"], part["message_id"]), []).append(part)
    return index


def source_message(message, parts, include_original=False):
    """One reply target per source message, even when it supplies multiple excerpts."""
    result = dict(message)
    if include_original:
        result["original_text"] = message["text"]
    if parts:
        ordered = sorted(parts, key=lambda part: part["start"])
        result["text"] = "\n".join(part["text"] for part in ordered)
        result["source_type"] = parts[0]["mode"]
        if any(part["mode"] == "rewrite" for part in parts):
            result["source_type"] = "rewrite"
    else:
        # Older V3 decisions linked the entire message.
        result["source_type"] = "original"
    return result


def _detail(db, a, actor, now):
    from .deliveries import history

    project = a["project"]
    task = _task(db, project, a.get("task_id"))
    tid = task["id"]
    spec = db.execute(
        "SELECT goal,acceptance FROM developer_task_specs WHERE project=? AND task_id=?", (project, tid)
    ).fetchone()
    task.update(dict(spec) if spec else dict(goal=None, acceptance=None))
    task["uri"] = task_uri(project, tid)
    classification.enrich(db, project, [task])
    task["parent"] = _ref(project, _task(db, project, task["parent_id"])) if task["parent_id"] else None
    task["children"] = [_ref(project, row) for row in db.execute(
        "SELECT id,title FROM tasks WHERE project=? AND parent_id=? ORDER BY rowid", (project, tid)
    )]
    task["agent_sources"] = _source_rows(db, project, tid)
    for source in task["agent_sources"]:
        del source["task_id"]
    include_history = a.get("include_history", False)
    scope = ["events", project, tid]
    if include_history:
        scope.append("history")
    limit, before, prefix = _page(a, scope)
    sql = f"""SELECT e.seq AS position,e.*,newer.id AS superseded_by FROM ({PUBLIC_EVENTS}) e
              LEFT JOIN events newer ON newer.supersedes=e.id WHERE e.project=? AND e.task_id=?"""
    params = [project, tid]
    if not include_history:
        sql += " AND newer.id IS NULL"
    if before is not None:
        sql += " AND e.seq<?"
        params.append(before)
    rows = allrows(db, sql + " ORDER BY e.seq DESC LIMIT ?", (*params, limit + 1))
    events, cursor = _window(rows, limit, prefix)
    for event in events:
        event["evidence"] = json.loads(event["evidence"]) if event["evidence"] else []
        messages = allrows(
            db, """SELECT m.id,m.seq,m.sender,m.platform_ts,m.received,m.text
                   FROM sources s JOIN messages m ON m.project=s.project AND m.id=s.message_id
                   WHERE s.project=? AND s.event_id=? ORDER BY s.rowid""",
            (project, event["id"]),
        )
        event["sources"] = [message["id"] for message in messages]
        if messages and event["origin"] in {"dispatch", "correction"}:
            parts = fragment_index(read_fragments(db, project, event["id"]))
            messages = [
                source_message(m, parts.get((event["id"], m["id"])), a.get("include_original", False))
                for m in messages
            ]
        if event["child_task_id"] is None:
            del event["child_task_id"]
        if messages or event["origin"] == "dispatch":
            event["messages"] = messages
        if event["origin"] == "dispatch" and event["kind"] != "initialize":
            event["body"] = "\n".join(message["text"] for message in messages)
    outbound_messages = allrows(
        db,
        """SELECT outbox.message_id,outbox.chat_id,outbox.reply_to,outbox.actor,outbox.created_at
           FROM lark_outbox_tasks link JOIN lark_outbox outbox
             ON outbox.project=link.project AND outbox.request_key=link.request_key
           WHERE link.project=? AND link.task_id=? AND outbox.status='sent'
           ORDER BY outbox.rowid DESC""",
        (project, tid),
    )
    return dict(task, events=events, outbound_messages=outbound_messages, next_cursor=cursor,
                deliveries=history(db, project, tid, actor, now))


def reply_target(store, project, task_id, seq):
    """Resolve only a current source of this task, under its original binding."""
    if not 0 < seq < 2**63:
        fail("invalid_input", "reply_to must be a positive message seq from task_detail")
    with store.connection() as db:
        row = one(db, """
            SELECT m.identity,m.chat_id,m.topic_id,m.sender,p.platform_id,d.root_id,n.name
            FROM messages m
            JOIN platform_messages p ON p.project=m.project AND p.identity=m.identity
                                    AND p.canonical_id=m.id
            LEFT JOIN message_details d ON d.project=m.project AND d.id=m.id
            LEFT JOIN sender_names n ON n.project=m.project AND n.identity=m.identity
                                    AND n.chat_id=m.chat_id AND n.id=m.sender
            WHERE m.project=? AND m.seq=? AND EXISTS (
                SELECT 1 FROM sources s JOIN events e ON e.project=s.project AND e.id=s.event_id
                WHERE s.project=m.project AND s.message_id=m.id AND e.task_id=?
                AND NOT EXISTS (SELECT 1 FROM events newer WHERE newer.supersedes=e.id)
            )""", (project, seq, task_id), "Active source message seq for this task (refresh task_detail)")
    identity, chat = row["identity"], row["chat_id"]
    match = store.bindings.get((identity, chat))
    if not match or match[0] != project:
        fail("invalid_binding", "Source chat and bot are no longer bound to this project")
    # Ingress also groups ordinary quoted replies under root_id when there is no thread_id.
    topic = row["topic_id"]
    threaded = bool(topic and topic != row["root_id"] and not topic.startswith("om_"))
    sender = row["sender"]
    if sender in match[1].get("mentions", []) or sender == identity:
        sender = None
    return dict(identity=identity, chat_id=chat, reply_to=row["platform_id"],
                reply_in_thread=threaded, source=dict(seq=seq, sender=sender, name=row["name"]))


def _source(db, project, actor, a):
    """The native pair lives in the authenticated principal's project namespace."""
    if "daisy_session_id" in a:
        if "source_agent" in a or "session_id" in a:
            fail("invalid_input", "use a Daisy source ID or the native pair")
        return one(
            db, """SELECT id,source_agent,session_id FROM developer_sources
                   WHERE id=? AND project=? AND actor=?""",
            (need(a["daisy_session_id"], "daisy_session_id"), project, actor), "source",
        )
    agent = need(a.get("source_agent"), "source_agent")
    session = need(a.get("session_id"), "session_id")
    row = db.execute(
        """SELECT id,source_agent,session_id FROM developer_sources
           WHERE project=? AND actor=? AND source_agent=? AND session_id=?""",
        (project, actor, agent, session),
    ).fetchone()
    if row:
        return dict(row)
    source_id = ident("src")
    db.execute("INSERT INTO developer_sources VALUES(?,?,?,?,?)", (source_id, project, actor, agent, session))
    return dict(id=source_id, source_agent=agent, session_id=session)


def _attach(db, project, tid, source_id, now):
    db.execute(
        """INSERT INTO task_agent_sources VALUES(?,?,?,?)
           ON CONFLICT(project,task_id,source_id) DO NOTHING""", (project, tid, source_id, now)
    )


def _version(task, expected):
    if type(expected) is not int or expected < 1:
        fail("invalid_input", "expected task version must be a positive integer")
    if expected != task["version"]:
        error = Problem("version_conflict", f"reread task {task['id']} at version {task['version']}", 409)
        error.details = {"task_id": task["id"], "current_version": task["version"]}
        raise error


def _check_evidence(db, project, evidence):
    if not isinstance(evidence, list):
        fail("invalid_input", "evidence must be an array")
    messages = set()
    domain_refs = {"message": "messages", "task": "tasks", "event": "events"}
    for item in evidence:
        if not isinstance(item, dict) or set(item) - {"kind", "ref", "label"}:
            fail("invalid_input", "evidence entries require kind and ref, with optional label")
        kind = need(item.get("kind"), "evidence.kind")
        ref = need(item.get("ref"), "evidence.ref")
        if "label" in item:
            need(item["label"], "evidence.label")
        if kind in domain_refs:
            one(db, f"SELECT id FROM {domain_refs[kind]} WHERE project=? AND id=?", (project, ref), kind)
        if kind == "message":
            messages.add(ref)
    return messages


def _write(store, db, name, a, actor):
    project = a["project"]
    now = store.clock()
    if name == "create_subtask":
        parent = _task(db, project, a.get("parent_id"))
        if "expected_parent_version" in a:
            _version(parent, a["expected_parent_version"])
        title, goal, acceptance = [need(a.get(key), key) for key in ("title", "goal", "acceptance")]
        tid = ident("task")
        source = _source(db, project, actor, a)
        db.execute("INSERT INTO tasks VALUES(?,?,?,?,1,'open')", (tid, project, title, parent["id"]))
        db.execute("INSERT INTO developer_task_specs VALUES(?,?,?,?)", (project, tid, goal, acceptance))
        _attach(db, project, tid, source["id"], now)
        eid = store.log_event(db, project, tid, "subtask", actor, now)
        db.execute(
            "INSERT INTO work_records VALUES(?,?,'create',NULL,'[]')", (eid, source["id"])
        )
        return dict(task_id=tid, uri=task_uri(project, tid), parent_id=parent["id"], event_id=eid, version=1)

    task = _task(db, project, a.get("task_id"))
    tid = task["id"]
    source = _source(db, project, actor, a)
    _attach(db, project, tid, source["id"], now)
    if name == "attach_task_source":
        return dict(task_id=tid, source_agent=source["source_agent"],
                    session_id=source["session_id"], daisy_session_id=source["id"])

    kind = need(a.get("kind"), "kind")
    body = need(a.get("body"), "body")
    if kind in {"create", "reuse", "correct", "correction"}:
        fail("invalid_input", "choose a developer event kind such as progress, blocker or delivery")
    if "status" in a or "expected_version" in a:
        _version(task, a.get("expected_version"))
    evidence = a.get("evidence", [])
    messages = _check_evidence(db, project, evidence)
    changes = {"status": a["status"]} if "status" in a else {}
    store.update_task(db, project, task, changes)
    eid = store.log_event(db, project, tid, "work", actor, now)
    db.execute(
        "INSERT INTO work_records VALUES(?,?,?,?,?)", (eid, source["id"], kind, body, packed(evidence))
    )
    db.executemany("INSERT INTO sources VALUES(?,?,?)", ((eid, project, mid) for mid in sorted(messages)))
    return dict(task_id=tid, event_id=eid, version=task["version"] + 1)


def call(store, name, args, actor, *, wiki=None):
    """Apply an already-authorized developer tool call; scope every lookup to its project."""
    project = need(args.get("project"), "project")
    need(actor, "actor")
    if project not in store.projects:
        fail("forbidden", "project is outside authorization", 403)
    if name in ("search_tasks", "task_detail"):
        with store.connection() as db:
            if name == "search_tasks":
                return _search(db, args, actor)
            detail = _detail(db, args, actor, store.clock())
            if wiki is None:
                return detail
            from . import developer_wiki

            refs = developer_wiki.dispatch_refs(db, project, detail["id"])
        # Release the task snapshot before opening the independent Wiki snapshot.
        detail["wiki"] = developer_wiki.context(wiki, actor, detail, refs)
        return detail
    if name not in ("attach_task_source", "append_task_event", "create_subtask"):
        fail("invalid_input", "unknown developer tool")
    key = need(args.get("request_key"), "request_key")
    fingerprint = digest(packed(args))
    scope = (project, actor, name, key)
    with store.connection(True) as db:
        previous = db.execute(
            """SELECT fingerprint,response FROM developer_requests
               WHERE project=? AND actor=? AND tool=? AND request_key=?""", scope
        ).fetchone()
        if previous:
            if fingerprint != previous["fingerprint"]:
                fail("conflict", "request key already used with different arguments", 409)
            return json.loads(previous["response"])
        response = _write(store, db, name, args, actor)
        db.execute("INSERT INTO developer_requests VALUES(?,?,?,?,?,?)", (*scope, fingerprint, packed(response)))
        return response
