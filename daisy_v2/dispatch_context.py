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


def sent(db, project, identity, chat, mid):
    return db.execute(
        """SELECT 1 FROM lark_outbox WHERE project=? AND identity=? AND chat_id=?
                         AND message_id=? AND status='sent'""",
        (project, identity, chat, mid),
    ).fetchone()


def groups(ids):
    ids = list(ids)
    for i in range(0, len(ids), 400):
        part = ids[i : i + 400]
        yield ",".join("?" for _ in part), part


def echoes(db, run, ids):
    # Delivery can be acknowledged after sealing. Recheck at read and
    # commit. Never infer authorship from a mention, sender or message text.
    result = set()
    if not db.execute("SELECT 1 FROM run_bots WHERE run_id=?", (run["id"],)).fetchone():
        return result
    for slots, part in groups(ids):
        rows = db.execute(
            f"""SELECT m.id FROM messages m
            JOIN platform_messages p ON p.project=m.project AND p.canonical_id=m.id AND p.identity=m.identity
            JOIN lark_outbox o ON o.project=m.project AND o.identity=m.identity AND o.chat_id=m.chat_id
                               AND o.message_id=p.platform_id AND o.status='sent'
            WHERE m.project=? AND m.id IN ({slots})""",
            (run["project"], *part),
        )
        result.update(r[0] for r in rows)
    return result


def flag_echoes(db, run, messages):
    known = echoes(db, run, {m["id"] for m in messages})
    for message in messages:
        if message["id"] in known:
            message["outbound_echo"] = True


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
