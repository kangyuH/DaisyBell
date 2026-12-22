"""Version references for trusted, in-process consumers of one configured library."""

import time
from dataclasses import asdict, dataclass

from .content import check
from .release import approved_manifest, fingerprint, published_copy
from .store import Identity, number


@dataclass(frozen=True)
class Edition:
    """Persist all six fields together. Generation belongs to this project and library."""

    project: str
    library: str
    generation: int
    version: int
    snapshot: str
    sha256: str


def _reference(session, row):
    return Edition(
        session.store.project, session.lib, row["generation"], row["seq"], row["snapshot"], row["sha256"]
    )


def _current(session):
    row = session.sql("SELECT * FROM adoptions WHERE lib=? ORDER BY generation DESC LIMIT 1").fetchone()
    if not row:
        return None
    ref = _reference(session, row)
    release = session.one("SELECT * FROM releases WHERE lib=? AND seq=?", ref.version)
    check(
        release["snapshot"] == ref.snapshot and approved_manifest(session, release)["sha256"] == ref.sha256,
        "项目采用记录与发布清单不符",
        503,
    )
    return ref


def selection(session):
    ref = _current(session)
    return asdict(ref) if ref else dict(generation=0, version=None, snapshot=None)


def adopt(session, generation, version, snapshot):
    """Called inside the same writer transaction as the request receipt."""
    check(session.who.adopter, "未授权项目采用", 403)
    version = number(version)
    current = _current(session)
    check(number(generation) == (current.generation if current else 0), "项目采用版本已变化，请刷新", 409)
    check(not current or current.version != version, "项目已采用此版本", 409)
    data = published_copy(session, version, snapshot)
    ref = Edition(
        session.store.project, session.lib, number(generation + 1), version, snapshot, fingerprint(data)
    )
    session.sql(
        "INSERT INTO adoptions VALUES(?,?,?,?,?,?,?)",
        ref.generation,
        ref.version,
        ref.snapshot,
        ref.sha256,
        session.who.name,
        int(time.time()),
    )
    return asdict(ref)


class EditionReader:
    """Read-only boundary. No Dispatcher registration, credentials or task-side writes."""

    def __init__(self, store):
        self._store = store

    def pin(self):
        """Capture the current selection, or None. Never select the latest release implicitly."""
        with self._store.session(Identity("consumer", "reader")) as session:
            return _current(session)

    def read(self, ref: Edition):
        """Return fresh portable text only for the exact recorded adoption, including after rollback."""
        check(isinstance(ref, Edition), "请提供完整的项目采用记录")
        check(ref.project == self._store.project and ref.library == self._store.library, "项目或库不符", 403)
        with self._store.session(Identity("consumer", "reader")) as session:
            row = session.one("SELECT * FROM adoptions WHERE lib=? AND generation=?", number(ref.generation))
            check(number(ref.version) > 0 and _reference(session, row) == ref, "版本引用不匹配", 409)
            data = published_copy(session, ref.version, ref.snapshot)
            check(fingerprint(data) == ref.sha256, "原文校验失败", 503)
            return data
