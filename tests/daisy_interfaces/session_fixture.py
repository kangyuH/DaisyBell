"""Only synthetic project bindings and a disposable device. No agent installation needed."""

import threading
from pathlib import Path

from daisy_v2.sessions.codex import HistoryMissing
from daisy_v2.sessions.device import Unavailable


def config(temp):
    def spec(name):
        base = str(Path(temp) / name)
        return dict(
            label=name,
            codex="/opt/runtime/agent",
            bwrap="/usr/bin/bwrap",
            profile="/etc/test.toml",
            roots=[base + "/work", base + "/other"],
            models={"model-a": ["low", "high"], "model-b": ["medium"]},
        )

    def project(name):
        return dict(
            directories={d: f"/src/{name}" for d in ("desk", "lab")},
            default_device="desk",
            external={"desk": ["/data/reference"]} if name == "paper" else {},
        )

    return dict(
        host="127.0.0.1",
        port=0,
        db=str(Path(temp) / "fixture.db"),
        projects={
            p: dict(
                identity=p,
                chat_id="chat",
                title=p,
                seed_tasks=[
                    dict(id="T-12", title="复核纸灯展开放日安排"),
                    dict(id="T-13", title="确认场地与路线"),
                ],
            )
            for p in ("paper", "glass")
        },
        tokens={
            "operator": dict(
                role="human",
                actor="alice",
                projects=["paper", "glass"],
                permissions=["read", "task_sessions", "session_admin", "session_write"],
            ),
            "reader": dict(role="human", projects=["paper"], permissions=["read"]),
            "member": dict(role="human", projects=["paper"], permissions=["read", "task_sessions"]),
            "helper": dict(role="developer", actor="host", projects=["paper"]),
        },
        task_sessions=dict(
            devices={d: spec(d) for d in ("desk", "lab")}, projects={p: project(p) for p in ("paper", "glass")}
        ),
    )


class FixtureDevice:
    def __init__(self):
        self.jobs = []
        self.roots = {}
        self.online = True
        self.started = threading.Event()

    def probe(self, binding, root):
        return "online" if self.online else "unavailable"

    def prepare(self, binding, root, directory, *, existing):
        if not self.online:
            raise Unavailable()
        self.roots.setdefault(directory, {})

    def files(self, binding, directory):
        return list(self.roots[directory])

    def execute(self, job, progress):
        self.jobs.append(job)
        if not self.online:
            raise Unavailable()
        if job.prompt == "missing" and job.thread:
            raise HistoryMissing()
        progress.bind(job.thread or "native-" + job.session)
        self.roots[job.directory].update(job.files)
        progress.usage(2600, 10000)
        progress.output("处理中…")
        self.started.set()
        if job.prompt == "wait":
            progress.stop.wait(15)
            return "interrupted"
        progress.output("核对完成 · " + job.prompt)
        return "completed"
