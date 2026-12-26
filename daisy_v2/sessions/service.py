"""Manual workbench commands. No queue claims, implicit agent grants or automatic dispatch."""

import hashlib

from ..store import allrows, digest, fail, need, one, packed
from .device import Device, Unavailable
from .domain import Registry, Task, attachments
from .runner import Runners
from .schema import SCHEMA
from .turns import Job, Turns, handoffs, unpack


def authorize(auth, permission):
    if auth["role"] != "human" or permission not in auth.get("permissions", []):
        fail("forbidden", "没有执行此操作的权限。", 403)


def unique_request(kind, task, actor, args):
    key = need(args.get("request_key"), "request_key")
    if len(key) > 128:
        fail("invalid_input", "请求编号过长。")
    return kind + "_" + digest(packed([*task.key, actor, key])), digest(packed(args))


def retry(db, table, identifier, fingerprint):
    row = db.execute(f"SELECT fingerprint FROM {table} WHERE id=?", (identifier,)).fetchone()
    if row and row["fingerprint"] != fingerprint:
        fail("conflict", "同一请求编号不能用于不同操作。", 409)
    return bool(row)


def revision(space, args):
    if type(args.get("revision")) is not int or space["revision"] != args["revision"]:
        fail("stale", "外部权限已变化，请重新确认。", 409)


def idle(db, task, device):
    if db.execute(
        """SELECT 1 FROM task_turns WHERE project=? AND task_id=? AND device=?
                  AND status='running'""",
        (*task.key, device),
    ).fetchone():
        fail("busy", "该工作区还有执行中的会话，请先中断或等待结束。", 409)


def session(db, task, args):
    return one(
        db,
        "SELECT * FROM task_sessions WHERE project=? AND task_id=? AND id=?",
        (*task.key, need(args.get("session_id"), "session_id")),
        "session",
    )


def space(db, task, binding):
    row = one(
        db,
        "SELECT * FROM task_spaces WHERE project=? AND task_id=? AND device=?",
        (*task.key, binding.device),
        "workspace",
    )
    binding.check(row)
    return row


def device_root(db, binding):
    row = db.execute("SELECT root FROM session_roots WHERE device=?", (binding.device,)).fetchone()
    roots = binding.spec["roots"]
    return row[0] if row and row[0] in roots else roots[0]


class TaskSessions:
    def __init__(self, store, config, device=None):
        self.store = store
        self.registry = Registry(config, store.projects)
        self.device = device or Device()
        self.runners = Runners(self.registry.devices)
        self.turns = Turns(store, self, SCHEMA)

    def executor(self, binding):
        return self.runners if binding.device in self.runners.keys else self.device

    def execute(self, job, progress):
        return self.executor(job.binding).execute(job, progress)

    def close(self):
        self.runners.close()
        self.turns.close()

    def available(self, project, auth):
        return (
            project in self.registry.projects
            and auth["role"] == "human"
            and {"read", "task_sessions"} <= set(auth.get("permissions", []))
        )

    def counts(self, project):
        with self.store.connection() as db:
            return {
                row[0]: row[1]
                for row in db.execute(
                    "SELECT task_id,COUNT(*) FROM task_sessions WHERE project=? GROUP BY task_id", (project,)
                )
            }

    def call(self, project, auth, action, args):
        if project not in auth["projects"] or not self.available(project, auth):
            fail("forbidden", "没有任务会话权限。", 403)
        task = Task(project, need(args.get("task_id"), "task_id"))
        with self.store.connection() as db:
            one(db, "SELECT 1 FROM tasks WHERE project=? AND id=?", task.key, "task")
        try:
            if action == "catalog":
                return self.catalog(task, auth, probe=args.get("probe") is True)
            if action == "create":
                return self.create(task, auth, args)
            if action in {"access", "root", "defaults"}:
                return self.configure(task, auth, action, args)
            if action == "send":
                return self.send(task, auth, args)
            if action == "history":
                return self.history(task, args)
            if action == "handoff":
                return self.handoff(task, auth, args)
            if action in {"watch", "interrupt"}:
                return self.turns.observe(task, need(args.get("turn_id"), "turn_id"), action == "interrupt")
            if action == "files":
                binding = self.registry.binding(project, args.get("device"))
                with self.store.connection() as db:
                    root = space(db, task, binding)["root"]
                return dict(files=self.executor(binding).files(binding, task.directory(binding.device, root)))
        except Unavailable:
            fail("unavailable", "无法验证工作区或沙箱，请检查设备配置。未改用原生模式。", 503)
        fail("not_found", "unknown session operation", 404)

    def catalog(self, task, auth, *, probe):
        cfg = self.registry.projects[task.project]
        admin = "session_admin" in auth["permissions"]
        devices = []
        with self.store.connection() as db:
            default = db.execute(
                "SELECT device FROM session_defaults WHERE project=?", (task.project,)
            ).fetchone()
            preferred = default[0] if default and default[0] in cfg["directories"] else cfg["default_device"]
            for name in cfg["directories"]:
                binding = self.registry.binding(task.project, name)
                spec = binding.spec
                new_root = device_root(db, binding)
                can_edit = admin and self.registry.administered(auth["projects"], name)
                row = db.execute(
                    "SELECT * FROM task_spaces WHERE project=? AND task_id=? AND device=?", (*task.key, name)
                ).fetchone()
                root = row["root"] if row else new_root
                ok = not row or (root in spec["roots"] and row["mounts"] == binding.fingerprint)
                devices.append(
                    dict(
                        id=name,
                        label=spec.get("label", name),
                        agents=["codex"],
                        models=spec["models"],
                        root=new_root,
                        pinned_root=root,
                        roots=spec["roots"] if can_edit else [],
                        directory=binding.directory,
                        mounts=binding.mounts,
                        source_only=binding.source_only,
                        network=spec.get("network", False),
                        valid=ok,
                        status="registered"
                        if "transport" not in spec and name not in self.runners.keys
                        else "unknown",
                        workspace=task.directory(name, root) + "/workspace",
                        exists=bool(row),
                        readonly=bool(row["readonly"]) if row else True,
                        revision=row["revision"] if row else 0,
                    )
                )
            sessions = allrows(
                db,
                """SELECT s.id,s.actor,s.created,s.model,s.effort,s.device,s.agent,
                (SELECT substr(prompt,1,72) FROM task_turns WHERE session_id=s.id ORDER BY created,rowid LIMIT 1) AS title,
                (SELECT id FROM task_turns WHERE session_id=s.id AND status='running') AS running
                FROM task_sessions s WHERE project=? AND task_id=? ORDER BY created DESC,rowid DESC""",
                task.key,
            )
            summaries = handoffs(db, task)
        if probe:
            for entry in devices:
                binding = self.registry.binding(task.project, entry["id"])
                entry["status"] = self.executor(binding).probe(binding, entry["pinned_root"])
        return dict(
            devices=devices,
            sessions=sessions,
            default_device=preferred,
            default_agent="codex",
            admin=admin,
            can_write="session_write" in auth["permissions"],
            handoffs=summaries,
        )

    def create(self, task, auth, a):
        actor = auth["actor"]
        sid, fingerprint = unique_request("session", task, actor, a)
        binding = self.registry.binding(task.project, a.get("device"))
        model, effort = binding.selection(a)
        if a.get("set_default"):
            authorize(auth, "session_admin")
        with self.store.connection() as db:
            if retry(db, "task_sessions", sid, fingerprint):
                return dict(session_id=sid)
            row = db.execute(
                "SELECT root FROM task_spaces WHERE project=? AND task_id=? AND device=?",
                (*task.key, binding.device),
            ).fetchone()
            root = row[0] if row else device_root(db, binding)
            if row:
                space(db, task, binding)
        # No transport or filesystem work inside a SQLite write transaction.
        self.executor(binding).prepare(
            binding, root, task.directory(binding.device, root), existing=bool(row)
        )
        with self.store.connection(True) as db:
            if retry(db, "task_sessions", sid, fingerprint):
                return dict(session_id=sid)
            if not row and root != device_root(db, binding):
                fail("stale", "设备根目录已变更，请重新选择。", 409)
            db.execute(
                """INSERT OR IGNORE INTO task_spaces(project,task_id,device,root,mounts)
                       VALUES(?,?,?,?,?)""",
                (*task.key, binding.device, root, binding.fingerprint),
            )
            current = space(db, task, binding)
            if current["root"] != root:
                fail("stale", "工作区已变更，请刷新。", 409)
            db.execute(
                """INSERT INTO task_sessions(id,project,task_id,device,agent,model,effort,actor,created,fingerprint)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    sid,
                    *task.key,
                    binding.device,
                    "codex",
                    model,
                    effort,
                    actor,
                    self.store.clock(),
                    fingerprint,
                ),
            )
            if a.get("set_default"):
                self._defaults(db, task, binding, actor)
        return dict(session_id=sid)

    def _audit(self, db, task, binding, actor, action, value):
        db.execute(
            "INSERT INTO session_changes VALUES(?,?,?,?,?,?,?)",
            (*task.key, binding.device, action, packed(value), actor, self.store.clock()),
        )

    def _defaults(self, db, task, binding, actor):
        db.execute(
            "INSERT OR REPLACE INTO session_defaults VALUES(?,?,'codex')", (task.project, binding.device)
        )
        self._audit(db, task, binding, actor, "defaults", "codex")

    def configure(self, task, auth, action, a):
        binding = self.registry.binding(task.project, a.get("device"))
        actor = auth["actor"]
        with self.store.connection(True) as db:
            if action == "access":
                current = space(db, task, binding)
                revision(current, a)
                idle(db, task, binding.device)
                readonly = a.get("readonly")
                if type(readonly) is not bool:
                    fail("invalid_input", "请选择外部读写权限。")
                if not readonly:
                    if binding.source_only:
                        fail("forbidden", "项目源码视图只能读取。", 403)
                    authorize(auth, "session_write")
                    if a.get("confirmed") is not True:
                        fail("confirmation", "请确认放开全部外部挂载的写权限。")
                db.execute(
                    """UPDATE task_spaces SET readonly=?,revision=revision+1
                           WHERE project=? AND task_id=? AND device=?""",
                    (readonly, *task.key, binding.device),
                )
                self._audit(db, task, binding, actor, action, readonly)
            else:
                authorize(auth, "session_admin")
                if action == "defaults":
                    if a.get("agent") != "codex":
                        fail("invalid_agent", "请选择 Codex。")
                    self._defaults(db, task, binding, actor)
                else:
                    root = need(a.get("root"), "root")
                    if (
                        not self.registry.administered(auth["projects"], binding.device)
                        or root not in binding.spec["roots"]
                    ):
                        fail("forbidden", "请使用获准的设备根目录。", 403)
                    db.execute("INSERT OR REPLACE INTO session_roots VALUES(?,?)", (binding.device, root))
                    self._audit(db, task, binding, actor, action, root)
        return {"ok": True}

    def send(self, task, auth, a):
        actor = auth["actor"]
        tid, fingerprint = unique_request("turn", task, actor, a)
        prompt = need(a.get("prompt"), "prompt")
        if len(prompt) > 32000:
            fail("invalid_input", "指令不能超过 32000 字。")
        files = attachments(a.get("files", []))
        files = [(f"{tid[5:21]}-{index}-{name}", data) for index, (name, data) in enumerate(files)]
        manifest = [
            dict(name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest()) for name, data in files
        ]
        with self.turns.mutex:
            if self.turns.closed:
                fail("unavailable", "执行端正在关闭。", 503)
            with self.store.connection(True) as db:
                if retry(db, "task_turns", tid, fingerprint):
                    return dict(turn_id=tid)
                chat = session(db, task, a)
                binding = self.registry.binding(task.project, chat["device"])
                model, effort = binding.selection(a)
                current = space(db, task, binding)
                revision(current, a)
                if not current["readonly"]:
                    authorize(auth, "session_write")
                idle(db, task, binding.device)
                db.execute(
                    """INSERT INTO task_turns(id,project,task_id,device,session_id,fingerprint,actor,created,
                           model,effort,readonly,revision,prompt,files,status)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'running')""",
                    (
                        tid,
                        *task.key,
                        binding.device,
                        chat["id"],
                        fingerprint,
                        actor,
                        self.store.clock(),
                        model,
                        effort,
                        current["readonly"],
                        current["revision"],
                        prompt,
                        packed(manifest),
                    ),
                )
                db.execute(
                    "UPDATE task_sessions SET model=?,effort=? WHERE id=?", (model, effort, chat["id"])
                )
            self.turns.start(
                Job(
                    binding,
                    task,
                    task.directory(binding.device, current["root"]),
                    chat["id"],
                    chat["thread_id"],
                    tid,
                    model,
                    effort,
                    prompt,
                    files,
                    bool(current["readonly"]),
                    actor,
                )
            )
        return dict(turn_id=tid)

    def history(self, task, a):
        with self.store.connection() as db:
            chat = session(db, task, a)
            before = a.get("before")
            cursor = (
                one(db, "SELECT rowid FROM task_turns WHERE session_id=? AND id=?", (chat["id"], before))[
                    "rowid"
                ]
                if before
                else 2**63 - 1
            )
            rows = allrows(
                db,
                """SELECT id,actor,prompt,answer,files,usage,status,created,ended,model,effort,readonly
                           FROM task_turns WHERE session_id=? AND rowid<? ORDER BY rowid DESC LIMIT 21""",
                (chat["id"], cursor),
            )
            return dict(
                turns=[unpack(row) for row in reversed(rows[:20])],
                more=len(rows) > 20,
                thread=chat["thread_id"],
            )

    def handoff(self, task, auth, a):
        summary = need(a.get("summary"), "summary").strip()
        if a.get("confirmed") is not True or len(summary) > 1500:
            fail("invalid_input", "请确认交接，摘要上限 1500 字。")
        with self.store.connection(True) as db:
            turn = one(
                db,
                """SELECT id FROM task_turns WHERE project=? AND task_id=? AND id=?
                       AND status='completed'""",
                (*task.key, need(a.get("turn_id"), "turn_id")),
            )
            db.execute(
                "INSERT INTO task_handoffs VALUES(?,?,?,?)",
                (turn["id"], auth["actor"], summary, self.store.clock()),
            )
        return {"ok": True}
