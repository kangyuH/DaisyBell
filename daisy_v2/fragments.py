"""Attribute exact message ranges, keeping derived text separate from the ledger's originals."""

from dataclasses import dataclass
from uuid import uuid4


SCHEMA = """
CREATE TABLE IF NOT EXISTS dispatch_source_groups(
 id TEXT PRIMARY KEY, project TEXT NOT NULL, message_id TEXT NOT NULL,
 start INTEGER NOT NULL, end INTEGER NOT NULL CHECK(start>=0 AND end>=start),
 FOREIGN KEY(project,message_id) REFERENCES messages(project,id));
CREATE INDEX IF NOT EXISTS groups_by_message ON dispatch_source_groups(project,message_id);
CREATE TABLE IF NOT EXISTS dispatch_fragments(
 event_id TEXT NOT NULL REFERENCES events(id), group_id TEXT NOT NULL REFERENCES dispatch_source_groups(id),
 original_start INTEGER, original_end INTEGER, rewritten TEXT,
 PRIMARY KEY(event_id,group_id),
 CHECK((rewritten IS NULL AND original_start IS NOT NULL AND original_end IS NOT NULL)
    OR (rewritten IS NOT NULL AND original_start IS NULL AND original_end IS NULL)));
CREATE INDEX IF NOT EXISTS fragments_by_group ON dispatch_fragments(group_id);
CREATE INDEX IF NOT EXISTS sources_by_message ON sources(project,message_id);
"""


def invalid(message):
    from .store import fail
    fail("invalid_sources", message)


def read_fragments(db, project, event_id=None):
    sql = """SELECT f.event_id,g.message_id,f.group_id,g.start,g.end,
                    f.original_start,f.original_end,f.rewritten,m.text
             FROM dispatch_fragments f JOIN dispatch_source_groups g ON g.id=f.group_id
             JOIN messages m ON m.project=g.project AND m.id=g.message_id
             WHERE g.project=?"""
    args = [project]
    if event_id is not None:
        sql += " AND f.event_id=?"
        args.append(event_id)
    rows = []
    for row in db.execute(sql + " ORDER BY f.rowid", args):
        data = dict(row)
        original, rewritten = data.pop("text"), data.pop("rewritten")
        start, end = data["original_start"], data["original_end"]
        if rewritten is not None:
            data.update(mode="rewrite", text=rewritten)
        else:
            whole = start == 0 and end == len(original)
            data.update(mode="original" if whole else "extract", text=original[start:end])
        rows.append(data)
    return rows


def locate(text, quote, start):
    if not isinstance(quote, str) or not quote.strip():
        invalid("a nonempty exact quote is required")
    if start is None:
        start = text.find(quote)
        if start >= 0 and text.find(quote, start + 1) >= 0:
            invalid("ambiguous quote: supply start in Unicode code points")
    if type(start) is not int or start < 0 or not text.startswith(quote, start):
        invalid("quote must match the original exactly; use rewrite only for a necessary split")
    return start, start + len(quote)


@dataclass(frozen=True)
class Part:
    ref: str
    mid: str
    start: int
    end: int
    original_start: int | None
    original_end: int | None
    rewritten: str | None


class Attribution:
    """Collect one batch's claims and check the final active set inside the writer transaction."""

    def __init__(self, db, project, batch):
        self.project = project
        self.messages = dict(db.execute(
            """SELECT m.id,m.text FROM messages m JOIN members b
               ON b.message_id=m.id AND b.project=m.project WHERE b.batch_id=? AND m.project=?""",
            (batch, project)))
        self.groups = {}
        self.touched = set()

    def add(self, action):
        ref, sources = action["ref"], action.get("sources")
        if not isinstance(sources, list) or not sources:
            invalid("each action needs a nonempty sources array")
        reuse = action.get("kind") == "reuse"
        ids = {}
        for source in sources:
            if isinstance(source, str):
                source = {"message_id": source, "mode": "original"}
            if not isinstance(source, dict):
                invalid("invalid source")
            mid, mode = source.get("message_id"), source.get("mode")
            if not isinstance(mid, str) or mid not in self.messages:
                invalid("source must be a member of this batch")
            if reuse or "supersedes" in action:
                if set(source) != {"message_id", "mode"} or mode != "original" or mid in ids:
                    invalid("reuse and transfer need just the original unique message IDs")
            else:
                self._part(ref, mid, mode, source)
            ids[mid] = None
        # Include transfers even though they inherit groups instead of adding new ones.
        if not reuse:
            self.touched.update(ids)
        return list(ids)

    def _part(self, ref, mid, mode, source):
        text = self.messages[mid]
        fields = {"message_id", "mode"}
        group = None
        start, end = 0, len(text)
        a, b, rewritten = start, end, None
        if mode == "extract":
            fields.update(("text", "start"))
            start, end = a, b = locate(text, source.get("text"), source.get("start"))
        elif mode == "rewrite":
            fields.update(("original", "group", "text", "start"))
            quote, result, group = (source.get(k) for k in ("original", "text", "group"))
            if not all(isinstance(v, str) and v.strip() for v in (group, result)):
                invalid("rewrite requires group and text")
            start, end = locate(text, quote, source.get("start"))
            if result == quote or result == text:
                invalid("cannot pass the entire shared sentence to a target")
            if result in quote:
                a, b = locate(quote, result, None)
                a, b = start + a, start + b
            else:
                a, b, rewritten = None, None, result
        elif mode != "original":
            invalid("choose original, extract or rewrite")
        if set(source) - fields:
            invalid("unexpected fields for source mode")
        # Only explicitly grouped rewrites can share a claim. Integer keys
        # are local to individual sources and cannot collide with string labels.
        key = group if group is not None else len(self.groups)
        self.groups.setdefault(key, []).append(
            Part(ref, mid, start, end, a, b, rewritten))

    def save(self, db, results):
        targets = {row["ref"]: row for row in results}
        for label, parts in self.groups.items():
            first = parts[0]
            if isinstance(label, str):
                if len(parts) < 2 or len({targets[p.ref]["task_id"] for p in parts}) != len(parts):
                    invalid("a rewrite group needs at least two distinct targets")
                if len({(p.mid, p.start, p.end) for p in parts}) != 1:
                    invalid("a rewrite group must split the same original range")
                if not any(p.rewritten is not None for p in parts):
                    invalid("all outputs are exact fragments; use extract separately")
                if len({(p.original_start, p.original_end, p.rewritten) for p in parts}) != len(parts):
                    invalid("duplicate output in a rewrite group")
            gid = "group_" + uuid4().hex
            db.execute("INSERT INTO dispatch_source_groups VALUES(?,?,?,?,?)",
                       (gid, self.project, first.mid, first.start, first.end))
            db.executemany("INSERT INTO dispatch_fragments VALUES(?,?,?,?,?)", (
                (targets[p.ref]["event_id"], gid, p.original_start, p.original_end, p.rewritten)
                for p in parts))
        for mid in self.touched:
            self._check_active(db, mid)

    def _check_active(self, db, mid):
        # Older dispatches claimed a whole message. Work evidence never owns a range.
        rows = db.execute("""
            WITH RECURSIVE owners(id) AS (
                SELECT s.event_id FROM sources s JOIN events e ON e.id=s.event_id
                WHERE s.project=? AND s.message_id=? AND e.origin='dispatch'
                UNION
                SELECT e.id FROM events e JOIN owners o ON e.supersedes=o.id
                WHERE e.origin='correction'
            )
            SELECT DISTINCT coalesce(g.id,e.id),coalesce(g.start,0),coalesce(g.end,?)
            FROM sources s JOIN events e ON e.id=s.event_id
            LEFT JOIN dispatch_fragments f ON f.event_id=e.id
            LEFT JOIN dispatch_source_groups g ON g.id=f.group_id
            WHERE s.project=? AND s.message_id=?
              AND (g.message_id=s.message_id OR (f.event_id IS NULL AND e.id IN owners))
              AND NOT EXISTS(SELECT 1 FROM events newer WHERE newer.supersedes=e.id)
            ORDER BY 2,3""", (self.project, mid, len(self.messages[mid]), self.project, mid))
        previous = None
        for _, start, end in rows:
            if previous is not None and (start < previous or start == end):
                invalid(f"overlapping active sources in {mid}; assign each range once or correct its owner")
            previous = end


def inherit(db, project, prior, eid, tid, sources):
    """Reassignment carries the exact same evidence, including shared ranges."""
    fragments = read_fragments(db, project, prior)
    if not fragments:
        return sources
    ids = list(dict.fromkeys(f["message_id"] for f in fragments))
    if sources is not None and set(ids) != set(sources):
        invalid("a reassignment must preserve the original source messages")
    if db.execute("""SELECT 1 FROM dispatch_fragments old JOIN dispatch_fragments f USING(group_id)
                     JOIN events e ON e.id=f.event_id WHERE old.event_id=? AND e.task_id=?
                     AND NOT EXISTS(SELECT 1 FROM events newer WHERE newer.supersedes=e.id)""",
                  (prior, tid)).fetchone():
        invalid("task already belongs to the rewrite group")
    db.execute("""INSERT INTO dispatch_fragments
                  SELECT ?,group_id,original_start,original_end,rewritten
                  FROM dispatch_fragments WHERE event_id=? ORDER BY rowid""", (eid, prior))
    return ids
