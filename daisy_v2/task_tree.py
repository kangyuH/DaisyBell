"""Project-specific dispatch guidance and transactional initialization of missing ancestors."""

from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS run_tree_skills(
 run_id TEXT PRIMARY KEY,project TEXT NOT NULL,sha256 TEXT NOT NULL,content TEXT NOT NULL,
 FOREIGN KEY(project,run_id) REFERENCES runs(project,id));
CREATE TABLE IF NOT EXISTS task_initializations(
 event_id TEXT PRIMARY KEY,project TEXT NOT NULL,run_id TEXT NOT NULL,
 child_task_id TEXT NOT NULL,body TEXT NOT NULL,
 FOREIGN KEY(project,event_id) REFERENCES events(project,id),
 FOREIGN KEY(project,run_id) REFERENCES runs(project,id),
 FOREIGN KEY(project,child_task_id) REFERENCES tasks(project,id));
CREATE INDEX IF NOT EXISTS initializations_by_project ON task_initializations(project,run_id);
"""

MAX_DEPTH = 8


def load(path):
    """Read a trusted project file once at startup. Its path stays outside the ledger."""
    from .store import digest

    if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_file():
        raise ValueError("tree_skill requires an absolute Markdown file path")
    with Path(path).open("rb") as stream:
        content = stream.read(32769)
    if not content.strip() or len(content) > 32768 or b"\x00" in content:
        raise ValueError("tree_skill requires 1 to 32768 bytes of nonempty UTF-8 text")
    text = content.decode("utf-8")
    return digest(text), text


def context(db, project, rid):
    from .store import allrows

    skill = db.execute(
        "SELECT sha256,content FROM run_tree_skills WHERE project=? AND run_id=?", (project, rid)
    ).fetchone()
    if not skill:
        return None
    # The outline remains available even if no current candidate belongs to a given branch.
    branches = allrows(db, """SELECT t.id,t.title,t.parent_id,t.status FROM tasks t
        WHERE t.project=? AND t.id IN (
           SELECT parent_id FROM tasks WHERE project=? AND parent_id IS NOT NULL
           UNION SELECT e.task_id FROM events e JOIN task_initializations i ON e.id=i.event_id
           WHERE i.project=?)
        ORDER BY t.rowid""", (project, project, project))
    return dict(skill, branches=branches)


def resolve(db, project, rid, action, tid, now):
    """An ordinary source-backed create is the only way to request a new ancestor."""
    from .store import Store, fail, ident, need

    path = action["parent_path"]
    if (action.get("kind") != "create" or action.get("parent_id") is not None
            or {"parent_ref", "supersedes"} & action.keys()):
        fail("invalid_parent", "parent_path is exclusive to a new create without another parent selector")
    if not db.execute(
        "SELECT 1 FROM run_tree_skills WHERE project=? AND run_id=?", (project, rid)
    ).fetchone():
        fail("invalid_parent", "parent_path requires a project tree skill pinned at claim")
    if not isinstance(path, list) or not 1 <= len(path) <= MAX_DEPTH:
        fail("invalid_parent", f"supply 1 to {MAX_DEPTH} parent titles from the root")
    title = need(action.get("title"), "title")
    if (any(not isinstance(s, str) or not s or s.strip() != s or not s.isprintable() or len(s) > 160
            for s in path) or len(set(path)) != len(path) or title.strip() in path):
        fail("invalid_parent", "use distinct, concise parent titles and omit the new task itself")

    parent = None
    created = []
    for name in path:
        matches = db.execute("""SELECT id,status FROM tasks
            WHERE project=? AND parent_id IS ? AND title=? LIMIT 2""", (project, parent, name)).fetchall()
        if matches:
            if len(matches) != 1 or matches[0]["status"] != "open":
                fail("invalid_parent", "ambiguous or closed branch, verify the exact parent with task_detail")
            parent = matches[0]["id"]
            continue
        node = ident("task")
        db.execute("INSERT INTO tasks VALUES(?,?,?,?,1,'open')", (node, project, name, parent))
        created.append((node, name))
        parent = node

    if db.execute("SELECT 1 FROM tasks WHERE project=? AND parent_id=? AND title=? AND status='open'",
                  (project, parent, title)).fetchone():
        fail("invalid_parent", "open task with this title exists under this parent, check whether to follow it")
    # Both endpoints exist before the link is inserted. Parent events precede the demand event.
    db.execute("INSERT INTO tasks VALUES(?,?,?,?,1,'open')", (tid, project, title, parent))
    if not created:
        return []
    initialized = []
    children = created[1:] + [(tid, title)]
    for (node, _), (child, child_title) in zip(created, children, strict=True):
        eid = Store.log_event(db, project, node, "dispatch", "dispatcher", now, None)
        body = f"由首个子任务「{child_title}」触发初始化。"
        db.execute("INSERT INTO task_initializations VALUES(?,?,?,?,?)", (eid, project, rid, child, body))
        initialized.append(dict(kind="initialize", task_id=node, event_id=eid, child_task_id=child))
    return initialized
