"""Convert ONE library from a quiescent offline backup, never a service directory."""

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing, contextmanager
from itertools import zip_longest
from pathlib import Path
from types import SimpleNamespace

from yaml import YAMLError

from .content import IMAGE, Problem, check, digest, key, unpack
from .discussion import anchor
from .history import History
from .release import canonical, fingerprint, freeze
from .store import Identity, Session, Store, encode, number

# Frozen DaisyWiki 0.1 schema. No credentials, authorization tables or server settings.
LEGACY = """
CREATE TABLE libraries(id TEXT PRIMARY KEY, name TEXT NOT NULL, head INTEGER NOT NULL DEFAULT 0);
CREATE TABLE changes(lib TEXT, seq INTEGER, actor TEXT, at INTEGER, note TEXT, PRIMARY KEY(lib,seq));
CREATE TABLE revisions(lib TEXT,page TEXT,seq INTEGER,meta TEXT NOT NULL,blob TEXT NOT NULL,
 plain TEXT NOT NULL, PRIMARY KEY(lib,page,seq));
CREATE TABLE releases(lib TEXT,seq INTEGER,actor TEXT,at INTEGER,note TEXT,PRIMARY KEY(lib,seq));
CREATE TABLE threads(lib TEXT,id TEXT,page TEXT,rev INTEGER,anchor TEXT,resolved INTEGER NOT NULL,
 PRIMARY KEY(lib,id));
CREATE INDEX by_page ON threads(lib,page);
CREATE TABLE discussion(lib TEXT,thread TEXT,id INTEGER PRIMARY KEY,actor TEXT,at INTEGER,
 kind TEXT,body TEXT,rev INTEGER,anchor TEXT);
CREATE INDEX by_thread ON discussion(lib,thread,id);
CREATE TABLE media(lib TEXT,path TEXT,blob TEXT,PRIMARY KEY(lib,path));
"""
THREADS = {
    "threads": "lib,id,page,rev,anchor,resolved",
    "discussion": "lib,thread,id,actor,at,kind,body,rev,anchor",
}


@contextmanager
def offline(path):
    def checked():
        check(path.is_file() and not path.is_symlink(), "需要独立数据库备份")
        for suffix in ("-wal", "-journal", "-shm"):
            check(not Path(str(path) + suffix).exists(), "请使用已离线合并日志的数据库副本")
        state = path.stat()
        return state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns

    before = checked()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        check(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "备份完整性检查未通过")
        yield db
    check(checked() == before, "源备份已变化")


def read_object(root, sha, ext):
    check(re.fullmatch("[a-f0-9]{64}", sha), "对象名不合法")
    path = root / "objects" / (sha + ext)
    check(path.resolve() == path and path.is_file(), "备份缺少原文件")
    data = path.read_bytes()
    check(digest(data) == sha, "原文件摘要不符")
    return data


def copy_threads(src, dest, lib):
    for table, names in THREADS.items():
        fields = ",".join("?" for _ in names.split(","))
        rows = src.execute(f"SELECT {names} FROM {table} WHERE lib=? ORDER BY rowid", (lib,))
        dest.executemany(f"INSERT INTO {table}({names}) VALUES({fields})", rows)


def verify_threads(session):
    threads = {row["id"]: row for row in session.sql("SELECT * FROM threads WHERE lib=?")}
    state = {}
    for event in session.sql("SELECT * FROM discussion WHERE lib=? ORDER BY id"):
        thread, kind = event["thread"], event["kind"]
        check(thread in threads and (kind == "comment") == (thread not in state), "批注事件不完整")
        if kind in ("comment", "reanchor"):
            revision = event["rev"]
            raw = session._row(threads[thread]["page"], revision)["plain"]
            data = json.loads(event["anchor"])
            check(anchor(raw, data["quote"], data["start"]) == data, "旧批注锚点与原文不符")
            state[thread] = [revision, event["anchor"], state.get(thread, [0, "", 0])[2]]
        elif kind in ("resolve", "reopen"):
            state[thread][2] = int(kind == "resolve")
        else:
            check(kind == "reply", "未知批注类型")
    check(
        {k: [v["rev"], v["anchor"], v["resolved"]] for k, v in threads.items()} == state,
        "批注事件与当前状态不符",
    )


def counts(db, lib):
    return {
        table: db.execute(f"SELECT count(*) FROM {table} WHERE lib=?", (lib,)).fetchone()[0]
        for table in ("changes", "revisions", "media", "threads", "discussion", "releases")
    }


def import_copy(source, target, project, lib):
    with offline(source / "library.sqlite") as old:
        info = old.execute("SELECT name,head FROM libraries WHERE id=?", (lib,)).fetchone()
        check(info is not None and number(info["head"]) > 0, "备份没有指定库")
        store = Store(target, project, lib, info["name"])
        with store.session(Identity("import", "editor"), True) as session:
            blobs = []
            for row in old.execute("SELECT * FROM media WHERE lib=?", (lib,)):
                path = row["path"]
                check(IMAGE.fullmatch(path) and path.startswith("assets/"), "图片路径需要人工处理")
                data = read_object(source, row["blob"], ".img")
                blob = store.git.blob(data)
                blobs.append(blob)
                session.sql("INSERT INTO media VALUES(?,?,?,?)", path, blob, row["blob"])
            store.git.retain_import(blobs)
            for change in old.execute("SELECT * FROM changes WHERE lib=? ORDER BY seq", (lib,)):
                seq = change["seq"]
                check(seq == session.head + 1, "修订序号不连续")
                rows = old.execute(
                    "SELECT * FROM revisions WHERE lib=? AND seq=? ORDER BY page", (lib, seq)
                ).fetchall()
                before = session._pages(seq - 1)
                edits = []
                for row in rows:
                    meta, body = unpack(read_object(source, row["blob"], ".md"))
                    check(meta["id"] == row["page"], "稳定页面编号不一致")
                    edits.append(
                        dict(meta, body=body, revision=before.get(meta["id"], {}).get("revision", 0))
                    )
                session.save(seq - 1, edits, change["note"], importing=True)
                session.db.execute(
                    "UPDATE changes SET actor=?,at=? WHERE lib=? AND seq=?",
                    (change["actor"], change["at"], lib, seq),
                )
                for row in rows:
                    result = session._row(row["page"], seq)
                    meta = json.loads(result["meta"])
                    del meta["images"]
                    check(
                        result["sha256"] == row["blob"]
                        and result["plain"] == row["plain"]
                        and meta == json.loads(row["meta"]),
                        "页面、引用或锚点文本未能原样复现",
                    )
            check(info["head"] == session.head, "库头与修改历史不一致")
            for release in old.execute("SELECT * FROM releases WHERE lib=? ORDER BY seq", (lib,)):
                manifest, _ = freeze(session, release["seq"])
                # Preserve what was published. A legacy entry has no integrated
                # approval or permission to adopt it.
                session.sql(
                    "INSERT INTO releases VALUES(?,?,?,?,?,NULL,?,?,0)",
                    release["seq"],
                    release["actor"],
                    release["at"],
                    release["note"],
                    canonical(manifest),
                    fingerprint(manifest),
                )
            copy_threads(old, session.db, lib)
            verify_threads(session)
            report = counts(old, lib)
            check(report == counts(session.db, lib), "记录数量不一致")
            return report


def reverse_copy(source, target, project, lib):
    with offline(source / "editor.sqlite") as db:
        check(
            [tuple(r) for r in db.execute("SELECT id,project FROM libraries")] == [(lib, project)],
            "项目或库不符",
        )
        store = SimpleNamespace(git=History(source, create=False), project=project)
        session = Session(store, db, Identity("export", "publisher"), lib)
        verify_threads(session)
        objects = target / "objects"
        objects.mkdir(mode=0o700, parents=True)
        with closing(sqlite3.connect(target / "library.sqlite")) as old, old:
            old.executescript(LEGACY)
            old.execute("INSERT INTO libraries VALUES(?,?,?)", (lib, session.name, session.head))
            for change in session.sql("SELECT * FROM changes WHERE lib=? ORDER BY seq"):
                manifest, _ = freeze(session, change["seq"])
                old.execute("INSERT INTO changes VALUES(?,?,?,?,?)", tuple(change)[:5])
                row = session.sql("SELECT * FROM releases WHERE lib=? AND seq=?", change["seq"]).fetchone()
                if row:
                    check(
                        row["manifest"] == canonical(manifest) and row["snapshot"] == fingerprint(manifest),
                        "已发布清单与历史不符",
                    )
                    old.execute("INSERT INTO releases VALUES(?,?,?,?,?)", tuple(row)[:5])
            for row in session.sql("SELECT * FROM revisions WHERE lib=? ORDER BY page,seq"):
                meta = json.loads(row["meta"])
                del meta["images"]
                (objects / (row["sha256"] + ".md")).write_bytes(session._bytes(row))
                old.execute(
                    "INSERT INTO revisions VALUES(?,?,?,?,?,?)",
                    (lib, row["page"], row["seq"], encode(meta), row["sha256"], row["plain"]),
                )
            for row in session.sql("SELECT * FROM media WHERE lib=?"):
                (objects / (row["sha256"] + ".img")).write_bytes(session._bytes(row))
                old.execute("INSERT INTO media VALUES(?,?,?)", (lib, row["path"], row["sha256"]))
            copy_threads(db, old, lib)
            report = counts(db, lib)
            check(report == counts(old, lib), "记录数量不一致")
            return report


def convert(source, output, project, library, *, reverse=False):
    key(library)
    check(isinstance(project, str) and project.strip(), "请指定项目")
    check(source.is_dir() and not source.is_symlink(), "请使用单独的离线备份目录")
    source, output = source.resolve(strict=True), output.absolute()
    check(not output.resolve().is_relative_to(source), "输出须在备份之外")
    output.mkdir(mode=0o700, exist_ok=False)
    name = "standalone" if reverse else "workspace"
    # Only a complete, verified conversion acquires the final path.
    with tempfile.TemporaryDirectory(dir=output) as temp:
        target = Path(temp) / name
        operation = reverse_copy if reverse else import_copy
        report = operation(source, target, project, library)
        target.rename(output / name)
    return report


def verify_round_trip(source, scratch, project, library):
    """Rehearse conversion with no persistent copy. Return aggregate counts only."""
    check(
        scratch.is_dir() and not scratch.resolve().is_relative_to(source.resolve()),
        "临时验证目录须在备份之外",
    )
    with tempfile.TemporaryDirectory(dir=scratch) as temporary:
        work = Path(temporary)
        result = convert(source, work / "forward", project, library)
        back = convert(work / "forward" / "workspace", work / "reverse", project, library, reverse=True)
        check(result == back, "反向迁移数量不一致")
        restored = work / "reverse" / "standalone"
        tables = {
            "libraries": ("id", "id"),
            "changes": ("lib", "seq"),
            "revisions": ("lib", "page,seq"),
            "media": ("lib", "path"),
            "releases": ("lib", "seq"),
            "threads": ("lib", "id"),
            "discussion": ("lib", "id"),
        }

        def values(row):
            return {k: json.loads(v) if v and k in ("meta", "anchor") else v for k, v in dict(row).items()}

        origin = source.resolve()
        with offline(origin / "library.sqlite") as before, offline(restored / "library.sqlite") as after:
            for table, (field, order) in tables.items():
                prev = before.execute(f"SELECT * FROM {table} WHERE {field}=? ORDER BY {order}", (library,))
                rows = after.execute(f"SELECT * FROM {table} ORDER BY {order}")
                for old, new in zip_longest(prev, rows):
                    check(
                        old is not None and new is not None and values(old) == values(new),
                        "反向迁移记录不一致",
                    )
                    if table in ("revisions", "media"):
                        ext = ".md" if table == "revisions" else ".img"
                        check(
                            read_object(origin, old["blob"], ext) == read_object(restored, new["blob"], ext),
                            "反向迁移内容不一致",
                        )
        return dict(result, round_trip=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument(
        "--verify-in",
        type=Path,
        metavar="SCRATCH",
        help="check both directions in private temporary storage and keep no copy",
    )
    parser.add_argument("--project", required=True)
    parser.add_argument("--library", required=True)
    parser.add_argument(
        "--reverse",
        action="store_true",
        help="Restore all objects. Use a version-aware reader (DaisyWiki 0.1.1 or later) for images.",
    )
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.verify_in:
            if args.reverse:
                parser.error("--verify-in checks both directions from a standalone backup")
            result = verify_round_trip(args.source, args.verify_in, args.project, args.library)
        else:
            result = convert(args.source, args.output, args.project, args.library, reverse=args.reverse)
        if args.reverse and result["media"]:
            print(
                "Restored all library images. Before serving, verify image and ZIP access with "
                "DaisyWiki 0.1.1 or later. Version 0.1.0 exposes every image to published readers.",
                file=sys.stderr,
            )
        print(canonical(result))
    except (Problem, OSError, ValueError, KeyError, TypeError, sqlite3.Error, YAMLError):
        parser.error("Wiki conversion failed. Check the offline backup, project, library and unused output.")


if __name__ == "__main__":
    main()
