"""Import explicitly published pages once. Reads are scoped to a run, never to a moving head."""

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SCHEMA = """
CREATE TABLE IF NOT EXISTS wiki_releases(
 project TEXT NOT NULL, library TEXT NOT NULL, version INTEGER NOT NULL, sha256 TEXT NOT NULL,
 PRIMARY KEY(project,library,version));
CREATE TABLE IF NOT EXISTS wiki_nodes(
 project TEXT NOT NULL, library TEXT NOT NULL, version INTEGER NOT NULL, id TEXT NOT NULL,
 title TEXT NOT NULL, parent TEXT, aliases TEXT NOT NULL, refs TEXT NOT NULL,
 revision INTEGER NOT NULL, body TEXT NOT NULL, position INTEGER NOT NULL,
 PRIMARY KEY(project,library,version,id),
 FOREIGN KEY(project,library,version) REFERENCES wiki_releases(project,library,version));
CREATE INDEX IF NOT EXISTS wiki_directory ON wiki_nodes(project,library,version,position);
CREATE TABLE IF NOT EXISTS wiki_workspaces(
 project TEXT PRIMARY KEY, library TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wiki_adoptions(
 project TEXT, generation INTEGER, library TEXT NOT NULL, version INTEGER NOT NULL,
 snapshot TEXT NOT NULL, actor TEXT NOT NULL, nonce TEXT NOT NULL, at INTEGER NOT NULL,
 PRIMARY KEY(project,generation), UNIQUE(project,actor,nonce),
 FOREIGN KEY(project,library,version) REFERENCES wiki_releases(project,library,version));
CREATE TABLE IF NOT EXISTS run_wiki(
 run_id TEXT PRIMARY KEY, project TEXT NOT NULL, library TEXT NOT NULL, version INTEGER NOT NULL,
 FOREIGN KEY(project,run_id) REFERENCES runs(project,id),
 FOREIGN KEY(project,library,version) REFERENCES wiki_releases(project,library,version));
CREATE TABLE IF NOT EXISTS run_wiki_adoptions(
 run_id TEXT PRIMARY KEY REFERENCES run_wiki(run_id), project TEXT NOT NULL, generation INTEGER NOT NULL,
 FOREIGN KEY(project,run_id) REFERENCES runs(project,id),
 FOREIGN KEY(project,generation) REFERENCES wiki_adoptions(project,generation));
"""

DIRECTORY_SIZE = 24
PAGE_CHARS = 4096
KEY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")


def check_time_zone(name):
    if name == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (TypeError, ZoneInfoNotFoundError) as exc:
        raise ValueError("invalid project time zone") from exc


def add_sent_at(messages, name):
    """Only interpret platform timestamps in milliseconds. Never use replay/arrival time."""
    zone = check_time_zone(name)
    for message in messages:
        stamp = str(message.get("platform_ts", ""))
        if re.fullmatch("[0-9]{13}", stamp):
            message["sent_at"] = datetime.fromtimestamp(
                int(stamp) / 1000, zone
            ).isoformat()


def key(value):
    return isinstance(value, str) and KEY.fullmatch(value)


def positive(n):
    return type(n) is int and n > 0


def strings(items):
    return isinstance(items, list) and all(
        isinstance(x, str) and x.strip() for x in items
    )


def validate(data, library, version):
    if (
        not key(library)
        or not positive(version)
        or not isinstance(data, dict)
        or data.get("library") != library
        or not positive(data.get("version"))
        or not positive(data.get("published"))
        or data["version"] != version
        or data["published"] != version
        or not isinstance(data.get("pages"), list)
        or not data["pages"]
    ):
        raise ValueError("expected a pinned published Wiki release")
    parents = {}
    for doc in data["pages"]:
        if (
            not isinstance(doc, dict)
            or not positive(doc.get("version"))
            or doc["version"] != version
            or not isinstance(doc.get("page"), dict)
            or not isinstance(doc.get("body"), str)
        ):
            raise ValueError("invalid or mixed-version Wiki document")
        page = doc["page"]
        node, parent = page.get("id"), page.get("parent")
        if (
            not key(node)
            or node in parents
            or (parent is not None and not key(parent))
            or not positive(page.get("revision"))
            or page["revision"] > version
            or not strings([page.get("title")])
            or not strings(page.get("aliases"))
            or not strings(page.get("refs"))
        ):
            raise ValueError("invalid or duplicate Wiki page")
        parents[node] = parent
    checked = set()
    for node in parents:
        chain = set()
        while node is not None and node not in checked:
            if node not in parents or node in chain:
                raise ValueError("unknown or cyclic Wiki parent")
            chain.add(node)
            node = parents[node]
        checked.update(chain)


def install(db, project, binding):
    data = json.loads(Path(binding["path"]).read_text(encoding="utf-8"))
    return install_data(db, project, binding["library"], binding["version"], data)


def install_data(db, project, library, version, data, *, integrated=False):
    from .store import packed

    validate(data, library, version)
    fingerprint = hashlib.sha256(packed(data).encode()).hexdigest()
    scope = (project, library, version)
    old = db.execute(
        "SELECT sha256 FROM wiki_releases WHERE project=? AND library=? AND version=?",
        scope,
    ).fetchone()
    if old:
        if old[0] != fingerprint:
            raise ValueError("a published Wiki version cannot be replaced")
        if integrated:
            check_projection(db, *scope, fingerprint)
    else:
        db.execute("INSERT INTO wiki_releases VALUES(?,?,?,?)", (*scope, fingerprint))
        for i, doc in enumerate(data["pages"]):
            p = doc["page"]
            db.execute(
                "INSERT INTO wiki_nodes VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    *scope,
                    p["id"],
                    p["title"],
                    p.get("parent"),
                    packed(p["aliases"]),
                    packed(p["refs"]),
                    p["revision"],
                    doc["body"],
                    i,
                ),
            )
    return (library, version)


def check_projection(db, project, library, version, expected):
    """Verify a restored dispatch ledger against the exact integrated payload."""
    from .store import digest, packed
    nodes = db.execute("""SELECT id,title,parent,aliases,refs,revision,body,position
                        FROM wiki_nodes WHERE project=? AND library=? AND version=? ORDER BY position""",
                       (project, library, version))
    pages = []
    for row in nodes:
        if row["position"] != len(pages):
            raise ValueError("incomplete Wiki directory")
        page = {key: row[key] for key in ("id", "title", "parent", "revision")}
        page.update(aliases=json.loads(row["aliases"]), refs=json.loads(row["refs"]))
        pages.append(dict(page=page, body=row["body"], version=version))
    if digest(packed(dict(library=library, version=version, published=version, pages=pages))) != expected:
        raise ValueError("Wiki dispatch copy differs from its publication")


def selection(db, project, initial=None):
    row = db.execute("""SELECT generation,library,version,snapshot FROM wiki_adoptions
                        WHERE project=? ORDER BY generation DESC LIMIT 1""", (project,)).fetchone()
    if row:
        return dict(row)
    library, version = initial or (None, None)
    return dict(generation=0, library=library, version=version, snapshot=None)


def adopt(db, project, actor, nonce, generation, data, snapshot, now):
    from .store import fail

    library, version = data["library"], data["version"]
    result = dict(generation=generation + 1, library=library, version=version, snapshot=snapshot)
    prior = db.execute("""SELECT generation,library,version,snapshot FROM wiki_adoptions
                          WHERE project=? AND actor=? AND nonce=?""", (project, actor, nonce)).fetchone()
    if prior:
        if dict(prior) != result:
            fail("conflict", "adoption request ID already used", 409)
        return result
    if selection(db, project)["generation"] != generation:
        fail("conflict", "project selection changed, read it again", 409)
    if db.execute("""SELECT 1 FROM wiki_adoptions
                     WHERE project=? AND library=? AND version=? AND snapshot<>?""",
                  (project, library, version, snapshot)).fetchone():
        fail("conflict", "cannot replace an adopted edition", 409)
    try:
        install_data(db, project, library, version, data, integrated=True)
    except ValueError as exc:
        fail("conflict", str(exc), 409)
    db.execute("INSERT INTO wiki_adoptions VALUES(?,?,?,?,?,?,?,?)",
               (project, generation + 1, library, version, snapshot, actor, nonce, int(now)))
    return result


def hide_citations(receipt):
    receipt.pop("knowledge_version", None)
    for action in receipt.get("actions", []):
        for field in ("knowledge_ids", "wiki_refs", "basis", "knowledge_gap"):
            action.pop(field, None)


def pinned(db, project, rid):
    row = db.execute(
        """SELECT library,version,sha256 FROM run_wiki
                       JOIN wiki_releases USING(project,library,version)
                       WHERE project=? AND run_id=?""",
        (project, rid),
    ).fetchone()
    return dict(row) if row else None


def lookup(db, project, rid, *, node_id=None, query=None, offset=0):
    from .store import fail

    release = pinned(db, project, rid)
    if not release:
        fail("not_found", "run has no Wiki release", 404)
    if type(offset) is not int or offset < 0 or offset > 2**31 - 1:
        fail("invalid_input", "invalid offset")
    scope = (project, release["library"], release["version"])
    where = " FROM wiki_nodes WHERE project=? AND library=? AND version=?"
    if node_id is not None:
        if not key(node_id) or query is not None:
            fail("invalid_input", "supply either a node_id or a query")
        row = db.execute(
            """SELECT id,title,parent,aliases,refs,revision,substr(body,?,?) body,length(body) total"""
            + where
            + " AND id=?",
            (offset + 1, PAGE_CHARS, *scope, node_id),
        ).fetchone()
        if row is None:
            fail("not_found", "no such page in the pinned Wiki", 404)
        page = dict(row)
        for field in ("aliases", "refs"):
            page[field] = json.loads(page[field])
        end = offset + PAGE_CHARS
        total = page.pop("total")
        return dict(release, page=page, next_offset=end if end < total else None)

    sql = "SELECT id,title,parent,aliases"
    if query is None:
        rows = db.execute(
            sql + ",substr(body,1,64) AS intro" + where + " ORDER BY position LIMIT ? OFFSET ?",
            (*scope, DIRECTORY_SIZE + 1, offset),
        )
        nodes = [dict(r, aliases=json.loads(r["aliases"])) for r in rows]
    else:
        if not strings([query]) or len(query) > 160:
            fail("invalid_input", "supply a short search term")
        term = query.strip().casefold()
        matches = []
        for row in db.execute(sql + ",body" + where + " ORDER BY position", scope):
            aliases = json.loads(row["aliases"])
            labels = [s.casefold() for s in (row["id"], row["title"], *aliases)]
            start = row["body"].casefold().find(term)
            if term in labels:
                rank = 0
            elif any(term in label for label in labels):
                rank = 1
            elif start >= 0:
                rank = 2
            else:
                continue
            entry = dict(
                id=row["id"], title=row["title"], parent=row["parent"], aliases=aliases
            )
            if start >= 0:
                entry["excerpt"] = row["body"][max(0, start - 45) : start + 100]
            matches.append((rank, entry))
        matches.sort(key=lambda item: item[0])
        nodes = [entry for _, entry in matches[offset : offset + DIRECTORY_SIZE + 1]]
    return dict(
        release,
        nodes=nodes[:DIRECTORY_SIZE],
        next_offset=offset + DIRECTORY_SIZE if len(nodes) > DIRECTORY_SIZE else None,
    )
