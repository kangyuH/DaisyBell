"""A foreground, outbound-only Runner. A disconnected stream never resumes old work."""

import http.client
import json
import logging
import re
import signal
import ssl
import threading
import time
import traceback
from urllib.parse import urlsplit

from daisy_v2.sessions import codex


class Client:
    def __init__(self, origin, credential):
        url = urlsplit(origin)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.path not in ("", "/")
            or url.query
            or url.fragment
        ):
            raise ValueError("expected a dedicated HTTPS origin")
        if not re.fullmatch("[a-zA-Z0-9_-]{43}", credential):
            raise ValueError("invalid device credential")
        self.host = url.hostname
        self.port = url.port
        self.tls = ssl.create_default_context()
        self.headers = {"Authorization": "Bearer " + credential, "Content-Type": "application/json"}

    def _open(self, timeout):
        return http.client.HTTPSConnection(self.host, self.port, timeout=timeout, context=self.tls)

    def post(self, action, **data):
        conn = self._open(15)
        try:
            conn.request("POST", "/api/runner/" + action, codex.packed(data).encode(), self.headers)
            response = conn.getresponse()
            if response.status != 200:
                response.read(4096)
                raise ConnectionError(response.status)
            return json.loads(response.read(8 * 1024 * 1024 + 1))
        finally:
            conn.close()

    def events(self):
        conn = self._open(40)
        try:
            conn.request("GET", "/api/runner/events", headers=self.headers)
            response = conn.getresponse()
            if response.status != 200 or response.getheader("Content-Type") != "text/event-stream":
                response.read(4096)
                raise ConnectionError(response.status)
            logging.info("Device connected")
            while True:
                line = response.readline(1024)
                if not line or not line.endswith(b"\n"):
                    raise ConnectionError("stream closed")
                if line.startswith(b"data: "):
                    yield json.loads(line[6:])
                elif line.startswith(b":"):
                    yield None
        finally:
            conn.close()


class Progress:
    def __init__(self, client, ticket):
        self.client = client
        self.ticket = ticket
        self.stop = codex.Interrupt()
        self.seq = 0
        self.answer = None
        self.tokens = None
        self.last = 0

    def report(self, kind, value):
        self.client.post("report", ticket=self.ticket, seq=self.seq, kind=kind, value=value)
        self.seq += 1

    def bind(self, thread):
        self.report("thread", thread)

    def usage(self, used, window):
        self.tokens = dict(used=used, window=window)
        self.flush()

    def output(self, text):
        if len(text) > 256000:
            raise ValueError("answer too long")
        self.answer = text
        self.flush()

    def flush(self, force=False):
        if force or time.monotonic() - self.last > 0.35:
            if self.answer is not None:
                self.report("output", self.answer)
                self.answer = None
            if self.tokens:
                self.report("usage", self.tokens)
                self.tokens = None
            self.last = time.monotonic()


class AgentLink:
    def __init__(self, client, executor):
        self.client = client
        self.executor = executor
        self.lock = threading.Lock()
        self.active = {}
        self.broken = threading.Event()

    def _work(self, progress):
        try:
            job = self.client.post("claim", ticket=progress.ticket)
            result = None
            try:
                if not progress.stop.is_set():
                    result = self.executor.run(job, progress)
            except codex.HistoryMissing:
                result = "resume_failed"
            except Exception as exc:
                frame = traceback.extract_tb(exc.__traceback__)[-1]
                logging.warning(
                    "Execution unavailable (%s, %s:%d)", type(exc).__name__, frame.name, frame.lineno
                )
            progress.flush(force=True)
            progress.report("end", result)
        except Exception as exc:
            # A failed POST can leave a healthy SSE socket. End that generation on
            # its next frame so the controller never waits a whole turn for lost work.
            self.broken.set()
            logging.info("Device exchange ended (%s)", type(exc).__name__)
        finally:
            with self.lock:
                self.active.pop(progress.ticket)
                progress.stop.close()

    def connect(self):
        self.broken.clear()
        try:
            for event in self.client.events():
                if self.broken.is_set():
                    raise ConnectionError("result channel unavailable")
                if event is None:
                    continue
                ticket = event["ticket"]
                if not re.fullmatch(r"[a-f0-9]{48}", ticket):
                    raise ValueError("invalid offer")
                with self.lock:
                    if event["kind"] == "cancel":
                        if ticket in self.active:
                            self.active[ticket][0].stop.set()
                    elif event["kind"] == "offer" and ticket not in self.active:
                        if len(self.active) >= 8:
                            raise ValueError("too many offers")
                        progress = Progress(self.client, ticket)
                        worker = threading.Thread(target=self._work, args=(progress,))
                        self.active[ticket] = (progress, worker)
                        worker.start()
        finally:
            with self.lock:
                workers = list(self.active.values())
                for progress, _ in workers:
                    progress.stop.set()
            for _, worker in workers:
                worker.join()

    def serve(self):
        def interrupt(*_):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, interrupt)
        delay = 2
        try:
            while True:
                start = time.monotonic()
                try:
                    self.connect()
                except Exception as exc:
                    logging.warning("Connection closed (%s)", type(exc).__name__)
                delay = 2 if time.monotonic() - start >= 30 else min(delay * 2, 60)
                time.sleep(delay)
        except KeyboardInterrupt:
            logging.info("Runner stopped")
