"""One outbound event stream per device. Never retry an ambiguous execution."""

import base64
import hmac
import queue
import re
import secrets
import select
import socket
import threading

from ..store import digest, fail, packed
from .device import Unavailable


class Pending:
    """Offers contain no task data. Only a one-time claim releases the payload."""

    def __init__(self, payload, progress):
        self.expected_thread = payload.get("thread")
        self.payload = payload
        self.progress = progress
        self.reader, self.writer = socket.socketpair()
        self.value = None
        self.done = False
        self.done_with_error = False
        self.bound = False
        self.sequence = 0

    def finish(self, value):
        if not self.done:
            self.done = True
            self.value = value
            self.writer.send(b"x")

    def report(self, data):
        if self.done or self.payload is not None or data.get("seq") != self.sequence:
            fail("stale", "Unexpected runner event.", 409)
        kind, value = data.get("kind"), data.get("value")
        if kind == "end":
            self.done_with_error = value is None and not self.bound
            self.finish(value)
        elif self.progress is None:
            fail("invalid_input", "Unexpected progress.")
        elif (
            kind == "thread"
            and not self.bound
            and isinstance(value, str)
            and (self.expected_thread is None or self.expected_thread == value)
            and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value)
        ):
            self.progress.bind(value)
            self.bound = True
        elif kind == "output" and self.bound and isinstance(value, str) and len(value) <= 256000:
            self.progress.output(value)
        elif kind == "usage" and self.bound and isinstance(value, dict):
            self.progress.usage(value.get("used"), value.get("window"))
        else:
            fail("invalid_input", "Invalid runner event.")
        self.sequence += 1

    def wait(self, cancel):
        watch = [self.reader]
        if self.progress:
            watch.append(self.progress.stop)
        ready = select.select(watch, [], [], 1840 if self.progress else 30)[0]
        if self.reader not in ready:
            cancel()
            if self.progress:
                select.select([self.reader], [], [], 15)
        if self.value is None:
            if self.progress and self.payload is None and not self.done_with_error:
                return "lost"
            raise Unavailable()
        return self.value


class Link:
    def __init__(self):
        self.lock = threading.Lock()
        self.events = queue.Queue(maxsize=32)
        self.pending = {}
        self.closed = False

    def close(self):
        with self.lock:
            self.closed = True
            for request in self.pending.values():
                request.finish(None)
            if not self.events.full():
                self.events.put_nowait(None)

    def stream(self):
        yield b": connected\n\n"
        while not self.closed:
            try:
                event = self.events.get(timeout=10)
            except queue.Empty:
                yield b": keepalive\n\n"
                continue
            if event is None:
                return
            yield b"data: " + packed(event).encode() + b"\n\n"

    def call(self, payload, progress=None):
        ticket = secrets.token_hex(24)
        with self.lock:
            if self.closed or len(self.pending) >= 8 or self.events.full():
                raise Unavailable()
            request = self.pending[ticket] = Pending(payload, progress)
            self.events.put_nowait(dict(kind="offer", ticket=ticket))

        def cancel():
            with self.lock:
                if not self.closed and not self.events.full():
                    self.events.put_nowait(dict(kind="cancel", ticket=ticket))

        try:
            value = request.wait(cancel)
            if progress and value == "completed" and not request.bound:
                raise Unavailable()
            return value
        finally:
            with self.lock:
                self.pending.pop(ticket)
                request.reader.close()
                request.writer.close()

    def accept(self, action, data):
        with self.lock:
            ticket = data.get("ticket")
            request = self.pending.get(ticket) if isinstance(ticket, str) else None
            if self.closed or request is None or request.done:
                fail("stale", "Unknown or expired offer.", 409)
            if action == "claim":
                if request.payload is None:
                    fail("stale", "Offer already claimed.", 409)
                if request.progress and request.progress.stop.is_set():
                    request.finish(None)
                    fail("stale", "Offer unavailable.", 409)
                payload, request.payload = request.payload, None
                return payload
            request.report(data)
            return {"ok": True}


class Runners:
    def __init__(self, devices):
        self.keys = {k: v["runner_sha256"] for k, v in devices.items() if "runner_sha256" in v}
        self.links = {}
        self.mutex = threading.Lock()
        self.closed = False

    def authenticate(self, headers):
        auth = headers.get_all("Authorization", [])
        match = re.fullmatch(r"Bearer ([a-zA-Z0-9_-]{43})", auth[0]) if len(auth) == 1 else None
        if match:
            key = digest(match[1])
            for device, expected in self.keys.items():
                if hmac.compare_digest(key, expected):
                    return device
        fail("unauthorized", "Device credential required.", 401)

    def close(self):
        with self.mutex:
            self.closed = True
            for link in self.links.values():
                link.close()

    def listen(self, device, write_stream):
        with self.mutex:
            if device in self.links or self.closed:
                fail("busy", "Device already connected or disabled.", 409)
            link = self.links[device] = Link()
        try:
            write_stream(link.stream())
        finally:
            with self.mutex:
                self.links.pop(device)
                link.close()

    def link(self, device):
        with self.mutex:
            link = self.links.get(device)
            if self.closed or not link:
                raise Unavailable()
            return link

    def accept(self, device, action, data):
        try:
            return self.link(device).accept(action, data)
        except Unavailable:
            fail("stale", "Device disconnected.", 409)

    def call(self, binding, op, *, root=None, directory=None, progress=None, **args):
        if directory:
            root, args["space"] = directory.rsplit("/", 1)
        payload = dict(
            op=op,
            device=binding.device,
            project=binding.project,
            root=root,
            mounts=list(binding.mounts),
            source_only=binding.source_only,
            **args,
        )
        return self.link(binding.device).call(payload, progress)

    def probe(self, binding, root):
        try:
            if self.call(binding, "probe", root=root) == "online":
                return "online"
        except Unavailable:
            pass
        return "unavailable"

    def prepare(self, binding, root, directory, *, existing):
        if self.call(binding, "prepare", directory=directory, existing=existing) is not True:
            raise Unavailable()

    def files(self, binding, directory):
        names = self.call(binding, "files", directory=directory)
        if (
            not isinstance(names, list)
            or len(names) > 100
            or any(not isinstance(x, str) or "/" in x or len(x) > 255 for x in names)
        ):
            raise Unavailable()
        return names

    def execute(self, job, progress):
        value = self.call(
            job.binding,
            "turn",
            directory=job.directory,
            progress=progress,
            task=job.task.task_id,
            session=job.session,
            thread=job.thread,
            turn=job.turn,
            model=job.model,
            effort=job.effort,
            prompt=job.prompt,
            readonly=job.readonly,
            context=job.context,
            files=[[n, base64.b64encode(b).decode()] for n, b in job.files],
        )
        if value not in ("completed", "failed", "interrupted", "resume_failed", "unavailable", "lost"):
            raise Unavailable()
        return value
