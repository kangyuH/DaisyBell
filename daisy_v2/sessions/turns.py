"""Own one bounded foreground turn per workspace. Browsers only subscribe."""

import fcntl
import json
import logging
import socket
import threading
from dataclasses import dataclass

from .. import developer
from ..store import allrows, fail, one, packed
from .codex import HistoryMissing
from .device import Unavailable


@dataclass
class Job:
    binding: object
    task: object
    directory: str
    session: str
    thread: str | None
    turn: str
    model: str
    effort: str
    prompt: str
    files: list
    readonly: bool
    actor: str
    context: dict | None = None


class Interrupt(threading.Event):
    """Wake a blocking app-server read without command polling."""

    def __init__(self):
        super().__init__()
        self.reader, self.writer = socket.socketpair()

    def fileno(self):
        return self.reader.fileno()

    def set(self):
        if not self.is_set():
            super().set()
            self.writer.send(b"x")

    def consume(self):
        self.reader.recv(1)

    def close(self):
        self.reader.close()
        self.writer.close()


class Progress:
    def __init__(self, bind):
        self.bind = bind
        self.stop = Interrupt()
        self.changed = threading.Condition()
        self.sequence = 0
        self.value = dict(status="running", answer="", usage=None)

    def update(self, **fields):
        with self.changed:
            self.value.update(fields)
            self.sequence += 1
            self.changed.notify_all()

    def usage(self, used, window):
        if type(used) is int and used >= 0:
            self.update(usage=dict(used=used, window=window if type(window) is int and window > 0 else None))

    def output(self, text):
        if len(text) > 256000:
            raise ValueError("answer too long")
        self.update(answer=text)

    def stream(self):
        cursor = -1
        sent = ""
        while True:
            with self.changed:
                self.changed.wait_for(lambda: cursor != self.sequence)
                cursor = self.sequence
                packet = self.value.copy()
            answer = packet["answer"]
            if answer.startswith(sent):
                packet["delta"] = packet.pop("answer")[len(sent) :]
            sent = answer
            yield packet
            if packet["status"] != "running":
                return


def context(store, job):
    data = developer.call(
        store, "task_detail", dict(project=job.task.project, task_id=job.task.task_id, limit=12), job.actor
    )
    # Do not forward other session IDs, credentials, routing metadata or raw transcripts.
    detail = {k: data[k] for k in ("uri", "title", "goal", "acceptance", "status")}
    detail["events"] = [
        dict(id=e["id"], body=e["body"][:3000], sources=e.get("sources", [])[:24]) for e in data["events"]
    ]
    with store.connection() as db:
        detail["handoffs"] = handoffs(db, job.task)
    return detail


def handoffs(db, task):
    return allrows(
        db,
        """SELECT h.summary,h.turn_id,h.actor,h.created,t.device,t.session_id
        FROM task_handoffs h JOIN task_turns t ON t.id=h.turn_id
        WHERE t.project=? AND t.task_id=? ORDER BY h.rowid DESC LIMIT 8""",
        task.key,
    )


def unpack(row):
    for name in ("usage", "files"):
        row[name] = json.loads(row[name]) if row[name] else None
    return row


class Turns:
    def __init__(self, store, device, schema):
        self.store, self.device = store, device
        self.mutex = threading.RLock()
        self.active = {}
        self.closed = False
        # Never reclassify a live owner's turns as abandoned.
        self.owner = open(store.path + ".sessions-lock", "a")
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with store.connection(True) as db:
                for sql in schema.split(";"):
                    if sql.strip():
                        db.execute(sql)
                db.execute("UPDATE task_turns SET status='lost',ended=? WHERE status='running'", (store.clock(),))
        except BaseException:
            self.owner.close()
            raise

    def close(self):
        with self.mutex:
            self.closed = True
            workers = list(self.active.values())
            for progress, _ in workers:
                progress.stop.set()
        for _, worker in workers:
            worker.join()
        self.owner.close()

    def start(self, job):
        def bind(thread):
            with self.store.connection(True) as db:
                db.execute("UPDATE task_sessions SET thread_id=? WHERE id=?", (thread, job.session))

        progress = Progress(bind)
        worker = threading.Thread(target=self._run, args=(job, progress), daemon=True)
        self.active[job.turn] = (progress, worker)
        try:
            worker.start()
        except RuntimeError:
            self._finish(job, progress, "failed")
            fail("launch_failed", "无法启动执行。", 503)

    def _run(self, job, progress):
        status = "failed"
        try:
            job.context = context(self.store, job)
            if not progress.stop.is_set():
                status = self.device.execute(job, progress)
        except HistoryMissing:
            status = "resume_failed"
        except Unavailable:
            status = "unavailable"
        except Exception as exc:
            # Transport exceptions may contain prompts, mount paths or credential-bearing output.
            logging.warning("task turn failed (%s)", type(exc).__name__)
        finally:
            if progress.stop.is_set() and status != "completed":
                status = "interrupted"
            self._finish(job, progress, status)

    def _finish(self, job, progress, status):
        with self.mutex:
            try:
                with self.store.connection(True) as db:
                    db.execute(
                        """UPDATE task_turns SET status=?,answer=?,usage=?,ended=?
                               WHERE id=? AND status='running'""",
                        (
                            status,
                            progress.value["answer"],
                            packed(progress.value["usage"]),
                            self.store.clock(),
                            job.turn,
                        ),
                    )
            except Exception:
                status = "lost"
                logging.error("could not finalize task turn")
            finally:
                progress.update(status=status)
                self.active.pop(job.turn, None)
                progress.stop.close()

    def observe(self, task, turn, interrupt=False):
        with self.mutex, self.store.connection() as db:
            row = one(
                db,
                """SELECT status,answer,usage,files FROM task_turns
                       WHERE project=? AND task_id=? AND id=?""",
                (*task.key, turn),
            )
            live = self.active.get(turn)
            if interrupt:
                if live:
                    live[0].stop.set()
                return {"requested": bool(live)}
            if live:
                return live[0].stream()
            if row["status"] == "running":
                row["status"] = "lost"
            return iter([unpack(row)])
