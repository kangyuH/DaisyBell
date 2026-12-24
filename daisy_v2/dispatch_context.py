"""Freeze the receiving bot and describe exactly what this batch may reread."""


def principal(value, field):
    if (
        not isinstance(value, dict)
        or "id" not in value
        or value.keys() - {"id", "name"}
        or not all(
            isinstance(v, str) and v.strip() and v == v.strip() and v.isprintable() and len(v) <= 256
            for v in value.values()
        )
    ):
        raise ValueError(f"{field} needs an id and optional display name")
    return dict(value)


def batch_scope(db, bid):
    from .store import one

    return one(
        db,
        """SELECT b.*,m.identity FROM batches b
                      JOIN messages m ON b.project=m.project AND b.anchor=m.id
                      WHERE b.id=?""",
        (bid,),
    )


def pin_bot(db, project, run, bindings, *, required):
    from .store import fail

    batch = batch_scope(db, run["batch_id"])
    bound = bindings.get((batch["identity"], batch["chat_id"]))
    bot = bound[1].get("represented_bot") if bound and bound[0] == project else None
    if bot:
        db.execute("INSERT INTO run_bots VALUES(?,?,?)", (run["id"], bot["id"], bot.get("name")))
    elif required:
        fail("forbidden", "the receiving bot must be explicitly bound", 403)


def groups(ids):
    ids = list(ids)
    for i in range(0, len(ids), 400):
        part = ids[i : i + 400]
        yield ",".join("?" for _ in part), part


def visible(batch, db, ids, *, history_before=None):
    """Use the same predicate for actual reads and for read hints."""
    from .store import allrows, one

    params = [
        batch["project"],
        batch["chat_id"],
        batch["identity"],
        batch["cutoff"],
        batch["topic_id"],
        batch["anchor"],
    ]
    scope = """ FROM messages WHERE project=? AND chat_id=? AND identity=? AND seq<=?
                  AND (topic_id=? OR id=?)"""
    if history_before is not None:
        return allrows(
            db, "SELECT *" + scope + " AND seq<? ORDER BY seq DESC LIMIT 51", (*params, history_before)
        )
    if isinstance(ids, str):
        return one(db, "SELECT *" + scope + " AND id=?", (*params, ids), "visible message")
    result = set()
    for slots, part in groups(ids):
        result.update(
            r[0] for r in db.execute("SELECT id" + scope + f" AND id IN ({slots})", (*params, *part))
        )
    return result


def annotate_sources(db, run, events):
    refs = {mid for event in events for mid in event["sources"]}
    allowed = visible(batch_scope(db, run["batch_id"]), db, refs)
    for event in events:
        event["context_sources"] = [mid for mid in event["sources"] if mid in allowed]


def annotate_messages(db, run, messages):
    batch = batch_scope(db, run["batch_id"])
    roots = {}
    for slots, part in groups({m["root_id"] for m in messages if m["root_id"]}):
        roots.update(
            db.execute(
                f"""SELECT platform_id,canonical_id FROM platform_messages
                    WHERE project=? AND identity=? AND platform_id IN ({slots})""",
                (batch["project"], batch["identity"], *part),
            )
        )
    refs = {}
    for msg in messages:
        targets = {}
        if msg["reply_to"]:
            targets["reply_to"] = msg["reply_to"]
        if msg["root_id"] in roots:
            targets["root_id"] = roots[msg["root_id"]]
        refs[msg["id"]] = targets
    allowed = visible(batch, db, {mid for links in refs.values() for mid in links.values()})
    for msg in messages:
        if msg["reply_to"] or msg["root_id"]:
            msg["context_links"] = {k: mid for k, mid in refs[msg["id"]].items() if mid in allowed}


def candidates(db, project, run, args):
    from . import wiki
    from .store import allrows, fail, need

    if not wiki.pinned(db, project, run["id"]):
        fail("not_found", "run has no Wiki release", 404)
    offset, limit = args.get("offset", 0), args.get("limit", 10)
    if (
        type(offset) is not int
        or not 0 <= offset < 2**31
        or type(limit) is not int
        or not 1 <= limit <= 20
    ):
        fail("invalid_input", "invalid candidate page")
    # Direct replies outrank same-topic evidence. A topic is only a search hint.
    sql = """WITH batch AS (
              SELECT b.topic_id,b.chat_id,b.cutoff,m.identity FROM batches b
              JOIN messages m ON m.project=b.project AND m.id=b.anchor WHERE b.project=? AND b.id=?
           ), replies AS (
              SELECT m.reply_to FROM members x JOIN messages m ON m.project=x.project AND m.id=x.message_id
              WHERE x.project=? AND x.batch_id=? AND m.reply_to IS NOT NULL
           ), related AS (
              SELECT e.task_id,max(CASE WHEN m.id IN replies THEN 2 WHEN m.topic_id=b.topic_id THEN 1 ELSE 0 END) strength,
                     max(e.seq) recent
              FROM batch b JOIN messages m ON m.identity=b.identity AND m.chat_id=b.chat_id AND m.seq<=b.cutoff
              JOIN sources s ON m.project=s.project AND m.id=s.message_id JOIN events e ON s.event_id=e.id
              WHERE m.project=? AND NOT EXISTS(SELECT 1 FROM events newer WHERE newer.supersedes=e.id)
              GROUP BY e.task_id
           )
           SELECT t.*,p.title parent_title,coalesce(r.strength,0) relationship,
                  (SELECT substr(a.body,1,96) FROM events e
                   JOIN dispatch_actions a ON a.event_id=e.id AND a.kind!='reuse'
                   WHERE e.project=t.project AND e.task_id=t.id
                     AND NOT EXISTS(SELECT 1 FROM events newer WHERE newer.supersedes=e.id)
                   ORDER BY e.seq DESC LIMIT 1) last_dispatch
           FROM tasks t LEFT JOIN tasks p ON p.project=t.project AND p.id=t.parent_id
           LEFT JOIN related r ON r.task_id=t.id WHERE t.project=?"""
    params = [project, run["batch_id"], project, run["batch_id"], project, project]
    if "query" in args:
        term = need(args["query"], "query")
        if len(term) > 160:
            fail("invalid_input", "use a short task search term")
        sql += """ AND (instr(lower(t.title),lower(?)) OR t.id=? OR EXISTS(
                  SELECT 1 FROM events e JOIN dispatch_actions a ON a.event_id=e.id AND a.kind!='reuse'
                  WHERE e.project=t.project AND e.task_id=t.id AND instr(lower(a.body),lower(?))
                  AND NOT EXISTS(SELECT 1 FROM events newer WHERE newer.supersedes=e.id)))"""
        params.extend([term] * 3)
    rows = allrows(
        db,
        sql + " ORDER BY relationship DESC,r.recent DESC,t.rowid DESC LIMIT ? OFFSET ?",
        (*params, limit + 1, offset),
    )
    tasks = rows[:limit]
    for task in tasks:
        task["relationship"] = ("other", "topic", "reply")[task["relationship"]]
    return dict(tasks=tasks, next_offset=offset + limit if len(rows) > limit else None)
