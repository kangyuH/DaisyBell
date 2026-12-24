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
CREATE TABLE IF NOT EXISTS event_topics(
 event_id TEXT NOT NULL, project TEXT NOT NULL, library TEXT NOT NULL, version INTEGER NOT NULL,
 node_id TEXT NOT NULL, role TEXT NOT NULL,
 PRIMARY KEY(event_id,node_id,role),
 FOREIGN KEY(project,event_id) REFERENCES events(project,id),
 FOREIGN KEY(project,library,version,node_id) REFERENCES wiki_nodes(project,library,version,id));
CREATE TABLE IF NOT EXISTS wiki_workspaces(
 project TEXT PRIMARY KEY, library TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS run_wiki(
 run_id TEXT PRIMARY KEY, project TEXT NOT NULL, library TEXT NOT NULL, version INTEGER NOT NULL,
 FOREIGN KEY(project,run_id) REFERENCES runs(project,id),
 FOREIGN KEY(project,library,version) REFERENCES wiki_releases(project,library,version));
CREATE TABLE IF NOT EXISTS run_wiki_adoptions(
 run_id TEXT PRIMARY KEY REFERENCES run_wiki(run_id),
 generation INTEGER NOT NULL, snapshot TEXT NOT NULL);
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


def install_data(db, project, library, version, data):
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


def prepare(db, project, reader):
    """Load a missing projection from Git before acquiring the task writer."""
    from .store import fail
    from daisy_wiki.content import Problem

    try:
        ref = reader.pin()
        if ref is None:
            return None, None
        if ref.project != project:
            fail("forbidden", "edition outside project", 403)
        row = db.execute(
            "SELECT sha256 FROM wiki_releases WHERE project=? AND library=? AND version=?",
            (project, ref.library, ref.version),
        ).fetchone()
        if row and row[0] != ref.sha256:
            raise ValueError("Wiki publication digest mismatch")
        return ref, None if row else reader.read(ref)
    except (Problem, ValueError, OSError):
        fail("unavailable", "cannot verify the adopted Wiki edition", 503)


def capture(db, project, reader, prepared):
    """Recheck the selection at claim time. Pin it atomically with the lease."""
    from .store import fail
    from daisy_wiki.content import Problem

    ref, data = prepared
    try:
        if reader.pin() != ref:
            fail("not_claimable", "Wiki adoption changed during claim", 409)
        if ref is not None:
            scope = (project, ref.library, ref.version)
            if data is not None:
                install_data(db, *scope, data)
            check_projection(db, *scope, ref.sha256)
        return ref
    except (Problem, ValueError, OSError):
        fail("unavailable", "cannot verify the adopted Wiki edition", 503)


def edition(db, project, rid):
    from daisy_wiki.editions import Edition

    row = db.execute("""SELECT w.library,w.version,r.sha256,a.generation,a.snapshot
        FROM run_wiki w JOIN run_wiki_adoptions a USING(run_id)
        JOIN wiki_releases r USING(project,library,version)
        WHERE w.project=? AND w.run_id=?""", (project, rid)).fetchone()
    return Edition(project=project, **dict(row)) if row else None


def save_citations(db, project, rid, actions, results):
    """Store explicit citations against the pinned release for developer handoff."""
    from .store import fail

    release = pinned(db, project, rid)
    for action, result in zip(actions, results, strict=True):
        if "wiki_refs" not in action and "basis" not in action:
            continue
        if not release or action["kind"] == "reuse":
            fail("invalid_input", "citations require a new event and a pinned Wiki")
        if "basis" in action:
            value = action["basis"]
            if not isinstance(value, str) or not value.strip() or len(value) > 400:
                fail("invalid_input", "briefly state the basis for this decision")
            result["basis"] = value
        if "wiki_refs" not in action:
            continue
        refs = action["wiki_refs"]
        if (not isinstance(refs, list) or len(refs) > 12
                or not all(key(n) for n in refs) or len(refs) != len(set(refs))):
            fail("invalid_input", "supply up to 12 distinct Wiki page IDs")
        for node in refs:
            row = (project, release["library"], release["version"], node)
            if not db.execute("SELECT 1 FROM wiki_nodes WHERE project=? AND library=? AND version=? AND id=?",
                              row).fetchone():
                fail("invalid_input", "unknown page in the pinned Wiki")
            db.execute("INSERT INTO event_topics VALUES(?,?,?,?,?,'citation')", (result["event_id"], *row))
        result["wiki_refs"] = refs


def hide_citations(receipt):
    receipt.pop("knowledge_version", None)
    for action in receipt.get("actions", []):
        action.pop("wiki_refs", None)
        action.pop("basis", None)


def referenced_pages(db, project):
    """Human labels come from the release actually cited, including replaced events."""
    from .store import allrows

    return allrows(db, """SELECT DISTINCT e.library,e.version,e.node_id,n.title
                          FROM event_topics e JOIN wiki_nodes n
                            ON n.project=e.project AND n.library=e.library
                            AND n.version=e.version AND n.id=e.node_id
                          WHERE e.project=? AND e.role='citation' AND NOT EXISTS(
                            SELECT 1 FROM wiki_workspaces w WHERE w.project=e.project AND w.library<>e.library)
                          ORDER BY e.library,e.version,e.node_id""", (project,))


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
