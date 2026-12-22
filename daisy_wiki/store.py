"""Transactional library operations shared by the workbench, CLI and MCP."""

from __future__ import annotations

import base64
import binascii
import difflib
import io
import json
import sqlite3
import time
import uuid
import zipfile
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import discussion
from .content import (
    IMAGE,
    Catalog,
    Problem,
    check,
    digest,
    key,
    label,
    pack,
    render,
    unpack,
)
from .history import History
from .release import verify_index
from .review import REVIEW_SCHEMA, Review

SCHEMA = """
CREATE TABLE IF NOT EXISTS libraries(
    id TEXT PRIMARY KEY, project TEXT NOT NULL, name TEXT NOT NULL, head INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS changes(
    lib TEXT, seq INTEGER, actor TEXT, at INTEGER, note TEXT,
    commit_id TEXT NOT NULL, tree_id TEXT NOT NULL,
    PRIMARY KEY(lib,seq));
CREATE TABLE IF NOT EXISTS revisions(
    lib TEXT, page TEXT, seq INTEGER, meta TEXT NOT NULL, blob TEXT NOT NULL,
    plain TEXT NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(lib,page,seq));
CREATE TABLE IF NOT EXISTS releases(
    lib TEXT, seq INTEGER, actor TEXT, at INTEGER, note TEXT,
    ticket TEXT, manifest TEXT NOT NULL, snapshot TEXT NOT NULL, eligible INTEGER NOT NULL,
    PRIMARY KEY(lib,seq));
CREATE TABLE adoptions(
    lib TEXT NOT NULL, generation INTEGER NOT NULL, seq INTEGER NOT NULL, snapshot TEXT NOT NULL,
    sha256 TEXT NOT NULL, actor TEXT NOT NULL, at INTEGER NOT NULL,
    PRIMARY KEY(lib,generation));
CREATE TABLE IF NOT EXISTS threads(
    lib TEXT, id TEXT, page TEXT, rev INTEGER, anchor TEXT, resolved INTEGER NOT NULL,
    PRIMARY KEY(lib,id));
CREATE INDEX IF NOT EXISTS by_page ON threads(lib,page);
CREATE TABLE IF NOT EXISTS discussion(
    lib TEXT, thread TEXT, id INTEGER PRIMARY KEY, actor TEXT, at INTEGER,
    kind TEXT, body TEXT, rev INTEGER, anchor TEXT);
CREATE INDEX IF NOT EXISTS by_thread ON discussion(lib,thread,id);
CREATE TABLE IF NOT EXISTS media(
    lib TEXT, path TEXT, blob TEXT, sha256 TEXT NOT NULL, PRIMARY KEY(lib,path));
"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def number(value):
    check(type(value) is int and 0 <= value < 2**53, "无效版本或序号")
    return value


@dataclass(frozen=True)
class Identity:
    name: str
    role: str
    manager: bool = False
    adopter: bool = False

    def require(self, *roles):
        check(self.role in roles or (self.manager and "publisher" in roles), "当前身份不能执行此操作", 403)


class Store:
    def __init__(self, root, project, library, title):
        if Path(root).is_symlink():
            raise ValueError("A Wiki workspace cannot be a symlink")
        self.root = Path(root).resolve()
        self.library, self.project = key(library), project
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.database = self.root / "editor.sqlite"
        if any(
            (self.root / name).is_symlink()
            for name in ("editor.sqlite", "editor.sqlite-wal", "editor.sqlite-shm", "editor.sqlite-journal")
        ):
            raise ValueError("Use a dedicated Wiki ledger")
        fresh = not self.database.exists()
        # In particular, never initialize against a standalone Wiki instance.
        if (fresh and any(self.root.iterdir())) or (self.root / "library.sqlite").exists():
            raise ValueError("Use a new, dedicated directory for the project Wiki")
        self.git = History(self.root, create=fresh)
        with closing(sqlite3.connect(self.database)) as db, db:
            if fresh:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(SCHEMA + REVIEW_SCHEMA)
                db.execute(
                    "INSERT INTO libraries(id,project,name) VALUES(?,?,?)",
                    (library, project, label(title)),
                )
            if db.execute("SELECT id,project FROM libraries").fetchall() != [(library, project)]:
                raise ValueError("Wiki workspace belongs to another project or library")
            # Never silently rebuild an adoption history from release order.
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='adoptions'"
            ).fetchone():
                raise ValueError("Restore a complete independent project Wiki workspace")

    @contextmanager
    def connect(self, write=False):
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            if not write:
                db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @contextmanager
    def session(self, who, write=False):
        with self.connect(write) as db:
            yield Session(self, db, who, self.library)


class Session(Review):
    def __init__(self, store, db, who, library):
        self.store, self.db, self.who, self.lib = store, db, who, library
        info = self.one("SELECT * FROM libraries WHERE id=?")
        self.head = info["head"]
        self.name = info["name"]
        self.published = self.one("SELECT coalesce(MAX(seq),0) as seq FROM releases WHERE lib=?")["seq"]

    def sql(self, sql, *args):
        return self.db.execute(sql, (self.lib, *args))

    def one(self, sql, *args):
        row = self.sql(sql, *args).fetchone()
        check(row is not None, "未找到指定内容", 404)
        return row

    def version(self, version):
        if version == "draft":
            self.who.require("editor", "publisher")
            return self.head
        if version == "published":
            check(self.published, "尚未发布", 404)
            version = self.published
        record = self.one("SELECT * FROM releases WHERE lib=? AND seq=?", number(version))
        verify_index(self, record)
        return record["seq"]

    def adopt(self, generation, version, snapshot):
        from .editions import adopt

        return adopt(self, generation, version, snapshot)

    def _pages(self, seq):
        rows = self.sql(
            """SELECT r.page,r.seq,r.meta,c.actor,c.at FROM revisions r
            JOIN changes c ON c.lib=r.lib AND c.seq=r.seq
            JOIN (SELECT page,MAX(seq) seq FROM revisions WHERE lib=? AND seq<=? GROUP BY page) latest
            ON latest.page=r.page AND latest.seq=r.seq
            WHERE r.lib=? ORDER BY r.page""",
            seq,
            self.lib,
        )
        return {
            r["page"]: dict(json.loads(r["meta"]), revision=r["seq"], actor=r["actor"], at=r["at"])
            for r in rows
        }

    def _row(self, page, revision):
        return self.one(
            "SELECT * FROM revisions WHERE lib=? AND page=? AND seq=?", key(page), number(revision)
        )

    def _bytes(self, row):
        return self.store.git.read(row["blob"], row["sha256"])

    def _body(self, row):
        return unpack(self._bytes(row))[1]

    def _images(self, seq):
        return self._media_for(self._files(seq))

    def image(self, version, path):
        check(isinstance(path, str) and IMAGE.fullmatch(path), "找不到图片", 404)
        media = self._images(self.version(version))
        check(path in media, "此版本没有该图片", 404)
        return self._bytes(media[path])

    def _add_images(self, images):
        check(isinstance(images, dict) and len(images) <= 20, "请提供图片清单")
        for path, encoded in images.items():
            check(
                isinstance(path, str)
                and IMAGE.fullmatch(path)
                and path.startswith("assets/")
                and isinstance(encoded, str)
                and len(encoded) <= 7_000_000,
                "无效图片",
            )
            try:
                data = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                raise Problem("图片编码无效") from None
            suffix = path.rsplit(".", 1)[1].lower()
            valid = {
                "png": data.startswith(b"\x89PNG\r\n\x1a\n"),
                "jpg": data.startswith(b"\xff\xd8\xff"),
                "jpeg": data.startswith(b"\xff\xd8\xff"),
                "webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP",
                "gif": data.startswith((b"GIF87a", b"GIF89a")),
            }
            check(valid[suffix] and len(data) <= 5_000_000, "图片格式或大小不受支持")
            prior = self.sql("SELECT sha256 FROM media WHERE lib=? AND path=?", path).fetchone()
            if prior:
                check(prior["sha256"] == digest(data), "已有图片不能覆盖，请使用新路径", 409)
            else:
                self.sql("INSERT INTO media VALUES(?,?,?,?)", path, self.store.git.blob(data), digest(data))

    def overview(self, version="published"):
        seq = self.version(version)
        pages = self._pages(seq)
        releases = [
            dict(row)
            for row in self.sql(
                "SELECT r.seq,r.at,r.actor,r.note,r.snapshot,r.eligible,c.commit_id FROM releases r JOIN changes c USING(lib,seq) WHERE r.lib=? ORDER BY r.seq DESC"
            )
        ]
        result = dict(
            version=seq,
            library=self.lib,
            published=self.published,
            releases=releases,
            pages=sorted(pages.values(), key=lambda p: (p["order"], p["title"])),
        )
        if self.who.role in ("editor", "publisher"):
            result["head"] = self.head
            result["open"] = {
                row["page"]: row["n"]
                for row in self.sql(
                    "SELECT page,count(*) n FROM threads WHERE lib=? AND resolved=0 GROUP BY page"
                )
            }
        return result

    def read(self, page, version="published", web=False):
        seq = self.version(version)
        pages = self._pages(seq)
        check(key(page) in pages, "此版本没有该页面", 404)
        catalog = Catalog(pages)
        p = pages[page]
        row = self._row(page, p["revision"])
        body = self._body(row)
        result = dict(
            version=seq,
            page=p,
            body=body,
            backlinks=catalog.incoming(page),
            related=[i for i in dict.fromkeys(catalog.resolve(r) for r in p["refs"]) if i],
        )
        if web:
            result.update(render(body, catalog, page))
        else:
            result["plain"] = row["plain"]
        return result

    def search(self, query, version="published"):
        seq = self.version(version)
        query = label(query, 120).lower()
        hits = []
        for page, p in self._pages(seq).items():
            text = self._row(page, p["revision"])["plain"]
            pos = text.lower().find(query)
            names = [s.lower() for s in [p["title"], *p["aliases"]]]
            score = 0 if query in names else 1 if any(query in s for s in names) else 2
            if score < 2 or pos >= 0:
                start = max(0, pos - 48)
                hits.append(
                    dict(
                        id=page,
                        title=p["title"],
                        score=score,
                        snippet=text[start : start + 145].strip(),
                    )
                )
        hits.sort(key=lambda h: (h["score"], h["title"]))
        return dict(version=seq, total=len(hits), hits=hits[:80])

    def _check_base(self, base):
        check(number(base) == self.head, "草稿已更新，请刷新目录，核对新版本后再提交", 409)

    def save(self, base, pages, note, images=None, *, importing=False):
        self.who.require("editor")
        self._check_base(base)
        self.check_editable()
        check(
            isinstance(pages, list) and 0 < len(pages) <= (5000 if importing else 50),
            "请指定修改的页面",
        )
        current = self._pages(self.head)
        touched = set()
        pending = []
        seq = self.head + 1
        for item in pages:
            check(
                isinstance(item, dict)
                and set(item) <= {"id", "title", "body", "parent", "aliases", "order", "revision"},
                "页面字段不正确",
            )
            page = key(item.get("id"))
            check(page not in touched, "同一页只能提交一次")
            touched.add(page)
            old = current.get(page)
            check(
                number(item.get("revision")) == (old["revision"] if old else 0),
                "页面版本已改变，请重新读取",
                409,
            )
            source = {**(old or {}), **item}
            parent = source.get("parent")
            if parent is not None:
                key(parent)
            aliases = source.get("aliases", [])
            check(isinstance(aliases, list) and len(aliases) <= 100, "别名应为列表")
            meta = dict(
                id=page,
                title=label(source.get("title")),
                parent=parent,
                aliases=list(dict.fromkeys(label(a) for a in aliases)),
                order=number(source.get("order", len(current) + 1)),
            )
            body = source.get("body")
            check(
                isinstance(body, str) and len(body.encode()) <= 512000 and "\x00" not in body,
                "请提供不超过 500 KiB 的 Markdown",
            )
            body = body.replace("\r\n", "\n").replace("\r", "\n")
            blob = pack(meta, body)
            if old and self._row(page, old["revision"])["sha256"] == digest(blob):
                continue
            view = render(body)
            meta["refs"] = view["refs"]
            meta["images"] = view["images"]
            current[page] = meta
            pending.append(
                (self.lib, page, seq, encode(meta), self.store.git.blob(blob), view["plain"], digest(blob))
            )
        check(pending, "没有内容变化", 409)
        Catalog(current)
        if images is not None:
            self._add_images(images)
            paths = {path for p in current.values() for path in p["images"]}
            check(set(images) <= paths, "未引用的图片不能随稿件上传")
        self.db.executemany("INSERT INTO revisions VALUES(?,?,?,?,?,?,?)", pending)
        pages_by_id = self._files(seq)
        media = {path: row["blob"] for path, row in self._media_for(pages_by_id).items()}
        parent = self._change(self.head)["commit_id"] if self.head else None
        commit, tree = self.store.git.save(seq, parent, {k: v["blob"] for k, v in pages_by_id.items()}, media)
        self.sql(
            "INSERT INTO changes VALUES(?,?,?,?,?,?,?)",
            seq,
            self.who.name,
            int(time.time()),
            label(note, 320),
            commit,
            tree,
        )
        self.db.execute("UPDATE libraries SET head=? WHERE id=?", (seq, self.lib))
        self.head = seq
        return dict(head=seq, changed=[row[1] for row in pending], commit_id=commit)

    def _change(self, seq):
        return self.one("SELECT * FROM changes WHERE lib=? AND seq=?", seq)

    def _files(self, seq):
        return {
            r["page"]: r
            for r in self.sql(
                """SELECT r.* FROM revisions r JOIN
                 (SELECT lib,page,MAX(seq) AS seq FROM revisions
                  WHERE lib=? AND seq<=? GROUP BY lib,page)
                 USING(lib,page,seq) ORDER BY page""",
                seq,
            )
        }

    def _media_for(self, files):
        paths = {name for row in files.values() for name in json.loads(row["meta"])["images"]}
        return {path: self.one("SELECT * FROM media WHERE lib=? AND path=?", path) for path in sorted(paths)}

    def review(self):
        self.who.require("editor", "publisher")
        pages = self._pages(self.head)
        prior = self._pages(self.published)
        catalog = Catalog(pages)
        changes = [
            dict(
                id=k,
                title=p["title"],
                revision=p["revision"],
                before=prior.get(k, {}).get("revision", 0),
            )
            for k, p in pages.items()
            if p["revision"] > self.published
        ]
        missing = [
            {"page": k, "target": ref}
            for k, p in pages.items()
            for ref in p["refs"]
            if not catalog.resolve(ref)
        ]
        # A rename can silently redirect an unchanged label to a different
        # document without creating a broken link. Require an explicit target.
        previous = Catalog(prior)
        redirected = []
        for page, current in pages.items():
            retained = set(prior.get(page, {}).get("refs", ()))
            for target in current["refs"]:
                if target in retained:
                    old, new = previous.resolve(target), catalog.resolve(target)
                    if old and new and old != new:
                        redirected.append(dict(page=page, target=target, before=old, after=new))
        return dict(
            head=self.head,
            published=self.published,
            changes=changes,
            missing=missing,
            redirected=redirected,
            **self.review_status(),
        )

    def history(self, page):
        self.who.require("editor", "publisher")
        rows = self.sql(
            """SELECT r.seq,c.at,c.actor,c.note FROM revisions r JOIN changes c
          ON r.lib=c.lib AND r.seq=c.seq WHERE r.lib=? AND r.page=? ORDER BY r.seq DESC""",
            key(page),
        )
        return dict(items=[dict(row) for row in rows])

    def diff(self, page, before, after):
        self.who.require("editor", "publisher")

        def lines(rev):
            if number(rev) == 0:
                return []
            return self._bytes(self._row(page, rev)).decode().splitlines()

        return dict(
            lines=list(
                difflib.unified_diff(lines(before), lines(after), f"v{before}", f"v{after}", lineterm="")
            )
        )

    def compare(self, page, before, after):
        """Readers may compare two actual publications. Never accept draft revisions."""

        def lines(version):
            seq = self.version(number(version))
            node = self._pages(seq).get(key(page))
            if not node:
                return []
            return self._bytes(self._row(page, node["revision"])).decode().splitlines()

        return dict(
            lines=list(
                difflib.unified_diff(lines(before), lines(after), f"v{before}", f"v{after}", lineterm="")
            )
        )

    def export(self, version="published"):
        seq = self.version(version)
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
            for page, p in self._pages(seq).items():
                archive.writestr(page + ".md", self._bytes(self._row(page, p["revision"])))
            for path, row in self._images(seq).items():
                archive.writestr(path, self._bytes(row))
        return out.getvalue()

    def _position(self, page, revision, quote, start):
        pages = self._pages(self.head)
        check(
            key(page) in pages and pages[page]["revision"] == number(revision),
            "页面已修改，请重新选择",
            409,
        )
        return discussion.anchor(self._row(page, revision)["plain"], quote, start)

    def _event(self, thread, kind, body="", rev=None, position=None):
        check(
            isinstance(body, str) and len(body.strip()) <= 8000 and "\x00" not in body,
            "批注过长或包含无效字符",
        )
        if kind in ("comment", "reply"):
            check(body.strip(), "请填写批注或回复")
        self.sql(
            """INSERT INTO discussion(lib,thread,actor,at,kind,body,rev,anchor)
                 VALUES(?,?,?,?,?,?,?,?)""",
            thread,
            self.who.name,
            int(time.time()),
            kind,
            body.strip(),
            rev,
            encode(position) if position else None,
        )
        return dict(thread=thread, action=kind)

    def comment(self, page, revision, quote, body, start=None):
        self.who.require("editor", "publisher")
        position = self._position(page, revision, quote, start)
        thread = uuid.uuid4().hex
        self.sql("INSERT INTO threads VALUES(?,?,?,?,?,0)", thread, page, revision, encode(position))
        return self._event(thread, "comment", body, revision, position)

    def reply(self, thread, body):
        self.who.require("editor", "publisher")
        self.one("SELECT id FROM threads WHERE lib=? AND id=?", key(thread))
        return self._event(thread, "reply", body)

    def resolve(self, thread, resolved):
        self.who.require("publisher")
        row = self.one("SELECT resolved FROM threads WHERE lib=? AND id=?", key(thread))
        check(type(resolved) is bool, "请指定讨论状态")
        check(row["resolved"] != resolved, "批注状态已变化，请刷新", 409)
        self.db.execute("UPDATE threads SET resolved=? WHERE lib=? AND id=?", (resolved, self.lib, thread))
        return self._event(thread, "resolve" if resolved else "reopen")

    def reanchor(self, thread, revision, quote, start=None):
        self.who.require("editor", "publisher")
        row = self.one("SELECT * FROM threads WHERE lib=? AND id=?", key(thread))
        position = self._position(row["page"], revision, quote, start)
        self.db.execute(
            "UPDATE threads SET rev=?,anchor=? WHERE lib=? AND id=?",
            (revision, encode(position), self.lib, thread),
        )
        return self._event(thread, "reanchor", "", revision, position)

    def comments(self, page=None, open_only=False):
        self.who.require("editor", "publisher")
        check(type(open_only) is bool, "无效筛选条件")
        pages = self._pages(self.head)
        if page is not None:
            check(key(page) in pages, "页面不存在", 404)
        items = []
        cache = {}
        for row in self.sql(
            """SELECT * FROM threads WHERE lib=? AND (? IS NULL OR page=?)
              AND (?=0 OR resolved=0) ORDER BY rowid DESC""",
            page,
            page,
            int(open_only),
        ):
            p = pages[row["page"]]
            if p["id"] not in cache:
                cache[p["id"]] = self._row(p["id"], p["revision"])["plain"]
            pos = json.loads(row["anchor"])
            start = pos["start"] if row["rev"] == p["revision"] else discussion.locate(cache[p["id"]], pos)
            events = []
            for event in self.sql(
                "SELECT actor,at,kind,body,rev,anchor FROM discussion WHERE lib=? AND thread=? ORDER BY id",
                row["id"],
            ):
                events.append(dict(event, anchor=json.loads(event["anchor"]) if event["anchor"] else None))
            items.append(
                dict(
                    id=row["id"],
                    page=p["id"],
                    title=p["title"],
                    revision=p["revision"],
                    anchor=pos,
                    anchor_revision=row["rev"],
                    start=start,
                    resolved=bool(row["resolved"]),
                    events=events,
                )
            )
        return dict(head=self.head, items=items)
