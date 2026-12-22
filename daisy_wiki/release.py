"""Verify portable files against one Git tree and derive immutable release views."""

import json

from .content import Catalog, check, digest, render, unpack


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def fingerprint(value):
    return digest(canonical(value).encode())


def files_at(session, seq):
    pages = session._files(seq)
    files = {page + ".md": row for page, row in pages.items()}
    files.update(session._media_for(pages))
    return files


def index_digest(files):
    # The directory, search text and image selectors are derived indices.
    # Check even a read that can be answered without opening any Markdown.
    return fingerprint({path: dict(row) for path, row in files.items()})


def verify_index(session, row):
    manifest = json.loads(row["manifest"])
    seq = row["seq"]
    change = session._change(seq)
    check(
        fingerprint(manifest) == row["snapshot"]
        and manifest["project"] == session.store.project
        and manifest["library"] == session.lib
        and manifest["version"] == seq
        and manifest["commit"] == change["commit_id"]
        and manifest["tree"] == change["tree_id"]
        and manifest["index"] == index_digest(files_at(session, seq)),
        "发布目录与冻结清单不符",
        503,
    )
    return manifest


def freeze(session, seq):
    """Rebuild, never trust a second editable copy of a published document."""
    change = session._change(seq)
    pages = session._pages(seq)
    catalog = Catalog(pages)
    files = files_at(session, seq)
    history = session.store.git
    history.verify(change["commit_id"], change["tree_id"], {k: v["blob"] for k, v in files.items()})
    bodies = {}
    targets = {}
    for path, data in history.blobs(files):
        if path.startswith("assets/"):
            continue
        node = path[:-3]
        meta, body = unpack(data)
        view = render(body)
        p = pages[node]
        check(
            meta == {k: p[k] for k in ("id", "title", "aliases", "parent", "order")}
            and node == p["id"]
            and 0 < p["revision"] <= seq
            and all(p[k] == view[k] for k in ("refs", "images"))
            and files[path]["plain"] == view["plain"],
            "页面索引与 Git 原文不符",
            503,
        )
        targets[node] = [catalog.resolve(ref) for ref in p["refs"]]
        bodies[node] = body

    # A portable text view with raw references, independent of Git object IDs.
    # The enclosing manifest also authenticates the tree, media and resolved targets.
    docs = [
        dict(
            page={k: p[k] for k in ("id", "title", "aliases", "refs", "parent", "revision")},
            body=bodies[p["id"]],
            version=seq,
        )
        for p in sorted(pages.values(), key=lambda p: (p["order"], p["title"]))
    ]
    data = dict(library=session.lib, version=seq, published=seq, pages=docs)
    manifest = dict(
        format=1,
        project=session.store.project,
        library=session.lib,
        version=seq,
        commit=change["commit_id"],
        tree=change["tree_id"],
        index=index_digest(files),
        files={path: row["sha256"] for path, row in files.items()},
        pages={d["page"]["id"]: d["page"] for d in docs},
        targets=targets,
        sha256=fingerprint(data),
    )
    return manifest, data


def approved_manifest(session, row):
    """Require an independent PASS and matching human confirmation even when pinning."""
    check(row["eligible"], "此发布版仅供阅读，不能采用", 409)
    check(
        session.sql(
            """SELECT 1 FROM approvals a JOIN reviews r USING(lib,ticket)
                        WHERE a.lib=? AND a.ticket=? AND a.eligible=1 AND r.seq=?
                          AND r.stage='PUBLISHED' AND r.verdict='PASS' AND r.manifest=?""",
            row["ticket"],
            row["seq"],
            row["manifest"],
        ).fetchone(),
        "未找到与该版一致的审阅和确认记录",
        409,
    )
    return verify_index(session, row)


def published_copy(session, version, snapshot):
    """Verify every file before selection or historical reuse."""
    check(type(version) is int and 0 < version < 2**53, "请提供已发布的版本号")
    row = session.one("SELECT * FROM releases WHERE lib=? AND seq=?", version)
    approved_manifest(session, row)
    check(snapshot == row["snapshot"], "发布清单已变化", 409)
    manifest, data = freeze(session, version)
    check(
        snapshot == fingerprint(manifest) and row["manifest"] == canonical(manifest),
        "发布清单已变化",
        409,
    )
    return data
