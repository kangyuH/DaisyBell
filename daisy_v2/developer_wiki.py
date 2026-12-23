"""Read task-scoped Wiki evidence without making dispatch tables a prerequisite."""

import sqlite3

from daisy_wiki.content import Problem
from daisy_wiki.reading import task_context
from daisy_wiki.store import Identity


def dispatch_refs(db, project, task):
    """Use the newest effective event carrying citations or domains, never a task-wide union."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_topics'").fetchone():
        return []
    try:
        rows = db.execute(
            """SELECT t.event_id,t.library,t.version,r.sha256,t.role,t.node_id
               FROM events e JOIN event_topics t ON t.project=e.project AND t.event_id=e.id
               LEFT JOIN wiki_releases r ON r.project=t.project AND r.library=t.library AND r.version=t.version
               WHERE e.project=? AND e.task_id=?
               AND NOT EXISTS (SELECT 1 FROM events newer WHERE newer.supersedes=e.id)
               ORDER BY e.seq DESC,t.role,t.node_id LIMIT 24""",
            (project, task),
        ).fetchall()
    except sqlite3.DatabaseError:
        # A partial upgrade must not silently redirect a task to the current edition.
        return None
    if not rows:
        return []
    latest = rows[0]["event_id"]
    return [dict(row) for row in rows if row["event_id"] == latest]


def context(store, actor, task, refs):
    scope = dict(project=store.project, library=store.library)
    if refs is not None:
        try:
            with store.session(Identity(actor, "reader")) as session:
                return dict(scope, **task_context(session, task, refs))
        except (Problem, sqlite3.DatabaseError, OSError, ValueError, KeyError, TypeError):
            # Keep the task usable. Don't return private paths, partial results or a newer edition.
            pass
    return dict(scope, status="unavailable")
