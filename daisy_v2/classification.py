"""Index the effective dispatch events. A label never owns a task or creates a second timeline."""

import json

from . import wiki

SCHEMA = """
CREATE TABLE IF NOT EXISTS event_classification(
 event_id TEXT PRIMARY KEY, project TEXT NOT NULL, library TEXT NOT NULL, version INTEGER NOT NULL,
 delivery_period TEXT, knowledge_gap TEXT,
 UNIQUE(event_id,project,library,version),
 FOREIGN KEY(project,event_id) REFERENCES events(project,id),
 FOREIGN KEY(project,library,version) REFERENCES wiki_releases(project,library,version));
CREATE TABLE IF NOT EXISTS event_topics(
 event_id TEXT NOT NULL, project TEXT NOT NULL, library TEXT NOT NULL, version INTEGER NOT NULL, node_id TEXT NOT NULL,
 role TEXT NOT NULL CHECK(role IN ('domain','citation')),
 PRIMARY KEY(event_id,node_id,role),
 FOREIGN KEY(event_id,project,library,version) REFERENCES event_classification(event_id,project,library,version),
 FOREIGN KEY(project,library,version,node_id) REFERENCES wiki_nodes(project,library,version,id));
CREATE INDEX IF NOT EXISTS classified_period ON event_classification(project,delivery_period);
CREATE INDEX IF NOT EXISTS classified_node ON event_topics(project,library,node_id);
CREATE VIEW IF NOT EXISTS current_classification AS
 SELECT e.project,e.task_id,c.event_id,c.library,c.version,c.delivery_period,n.node_id
 FROM events e JOIN event_classification c ON c.project=e.project AND c.event_id=e.id
 LEFT JOIN event_topics n ON n.event_id=e.id AND n.role='domain'
 WHERE NOT EXISTS(SELECT 1 FROM events newer WHERE newer.supersedes=e.id);
"""

FIELDS = ("knowledge_ids", "wiki_refs", "delivery_period", "knowledge_gap", "basis")


def check_period(period):
    from .store import fail

    if (not isinstance(period, str) or not 1 <= len(period) <= 80
            or period != period.strip() or not period.isprintable()):
        fail("invalid_input", "supply a short, exact delivery period")


def link_pages(db, event, scope, role, nodes):
    from .store import fail

    if (not isinstance(nodes, list) or len(nodes) > 12
            or not all(wiki.key(n) for n in nodes) or len(nodes) != len(set(nodes))):
        fail("invalid_input", "supply up to 12 distinct page IDs per role")
    for node in nodes:
        if not db.execute(
            "SELECT 1 FROM wiki_nodes WHERE project=? AND library=? AND version=? AND id=?",
            (*scope, node),
        ).fetchone():
            fail("invalid_input", f"unknown knowledge ID in this release: {node}")
        db.execute("INSERT INTO event_topics VALUES(?,?,?,?,?,?)", (event, *scope, node, role))


def save(db, project, rid, actions, results):
    from .store import fail

    release = wiki.pinned(db, project, rid)
    for action, result in zip(actions, results, strict=True):
        values = {k: action[k] for k in FIELDS if k in action}
        if not values:
            continue
        if not release or action["kind"] == "reuse":
            fail("invalid_input", "labels require a new event and a pinned Wiki")
        if "delivery_period" in values:
            check_period(values["delivery_period"])
        for key in ("basis", "knowledge_gap"):
            value = values.get(key)
            if key in values and (not isinstance(value, str) or not value.strip() or len(value) > 400):
                fail("invalid_input", f"briefly state {key}")
        gap = values.get("knowledge_gap")
        scope = (project, release["library"], release["version"])
        event = result["event_id"]
        db.execute(
            "INSERT INTO event_classification VALUES(?,?,?,?,?,?)",
            (event, *scope, values.get("delivery_period"), gap),
        )
        link_pages(db, event, scope, "domain", values.get("knowledge_ids", []))
        link_pages(db, event, scope, "citation", values.get("wiki_refs", []))
        result.update(values)


def enrich(db, project, tasks):
    if not tasks:
        return
    targets = {t["id"]: t for t in tasks}
    sql = """SELECT DISTINCT c.task_id,c.library,c.node_id,c.delivery_period,n.title,n.aliases
             FROM current_classification c LEFT JOIN wiki_nodes n
               ON n.project=c.project AND n.library=c.library AND n.version=c.version AND n.id=c.node_id
             WHERE c.project=? AND NOT EXISTS(
                SELECT 1 FROM wiki_workspaces w WHERE w.project=c.project AND w.library<>c.library)"""
    args = [project]
    if len(targets) <= 100:
        sql += " AND task_id IN (" + ",".join("?" for _ in targets) + ")"
        args.extend(targets)
    for tid, lib, node, period, title, aliases in db.execute(
        sql + " ORDER BY c.library,c.node_id,c.delivery_period,n.title,n.aliases", args
    ):
        t = targets.get(tid)
        if t is None:
            continue
        if node:
            link = dict(library=lib, id=node, title=title, aliases=json.loads(aliases))
            if link not in t.setdefault("knowledge_nodes", []):
                t["knowledge_nodes"].append(link)
        if period and period not in t.setdefault("delivery_periods", []):
            t["delivery_periods"].append(period)


def referenced_pages(db, project):
    """Human labels come from the release actually cited, including replaced events."""
    from .store import allrows

    return allrows(db, """SELECT DISTINCT e.library,e.version,e.node_id,n.title
                          FROM event_topics e JOIN wiki_nodes n
                            ON n.project=e.project AND n.library=e.library
                            AND n.version=e.version AND n.id=e.node_id
                          WHERE e.project=? AND NOT EXISTS(
                            SELECT 1 FROM wiki_workspaces w WHERE w.project=e.project AND w.library<>e.library)
                          ORDER BY e.library,e.version,e.node_id""", (project,))


def filters(args, params):
    """Apply each facet at task scope. They can be evidenced by different active events."""
    from .store import fail

    sql = ""
    exists = """ AND EXISTS(SELECT 1 FROM current_classification x
                    WHERE x.project=t.project AND x.task_id=t.id AND """
    if "delivery_period" in args:
        check_period(args["delivery_period"])
        sql += exists + "x.delivery_period=?)"
        params.append(args["delivery_period"])
    if "node_id" in args or "library" in args:
        if not wiki.key(args.get("library")) or not wiki.key(args.get("node_id")):
            fail("invalid_input", "supply library and node_id together")
        sql += exists + "x.library=? AND x.node_id=?)"
        params.extend((args["library"], args["node_id"]))
    return sql


def candidates(db, project, run, args):
    from .store import allrows, fail, need

    release = wiki.pinned(db, project, run["id"])
    if not release:
        fail("not_found", "run has no Wiki release", 404)
    offset, limit = args.get("offset", 0), args.get("limit", 10)
    if (
        type(offset) is not int
        or not 0 <= offset < 2**31
        or type(limit) is not int
        or not 1 <= limit <= 20
    ):
        fail("invalid_input", "invalid candidate page")
    if "node_id" in args:
        args = dict(args, library=release["library"])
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
    sql += filters(args, params)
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
    enrich(db, project, tasks)
    return dict(tasks=tasks, next_offset=offset + limit if len(rows) > limit else None)
