"""Consume Feishu CLI event pushes and deliver durable observations to Daisy."""

import argparse
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .gateway import as_ms, body_text, command, settings

EVENT = "im.message.receive_v1"


def normalize(raw, identity):
    if not isinstance(raw, dict):
        return None
    header = raw.get("header") or {}
    kind = raw.get("type") or header.get("event_type")
    if kind and kind != EVENT:
        return None
    event = raw.get("event", raw)
    msg = event.get("message", event)
    chat = msg.get("chat_id")
    mid = msg.get("message_id") or msg.get("id")
    if not chat or not mid:
        return None
    ids = []
    for mention in msg.get("mentions") or []:
        if not isinstance(mention, dict):
            continue
        item = mention.get("id", mention)
        item = item.get("open_id") if isinstance(item, dict) else item
        if isinstance(item, str) and item and item not in ids:
            ids.append(item)
    sender = msg.get("sender_id") or (event.get("sender") or {}).get("sender_id")
    if isinstance(sender, dict):
        sender = sender.get("open_id")
    return {
        "identity": identity,
        "chat_id": chat,
        "message_id": mid,
        "text": body_text(msg.get("content")),
        "mentions": ids,
        "sender": sender or "",
        "topic_id": msg.get("thread_id") or msg.get("root_id") or None,
        "reply_to": msg.get("reply_to") or msg.get("parent_id") or None,
        "root_id": msg.get("root_id") or None,
        "platform_ts": as_ms(msg.get("create_time") or msg.get("timestamp")),
        "event_id": raw.get("event_id") or header.get("event_id"),
    }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Spool:
    def __init__(self, filename):
        self.filename = filename
        with closing(self.connect()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS pending
                        (seq INTEGER PRIMARY KEY, payload TEXT NOT NULL)""")
            db.commit()

    def connect(self):
        return sqlite3.connect(self.filename, timeout=15)

    def put(self, observation):
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT INTO pending(payload) VALUES(?)",
                (json.dumps(observation, ensure_ascii=False),),
            )

    def deliver_next(self, deliver):
        with closing(self.connect()) as db:
            first = db.execute(
                "SELECT seq,payload FROM pending ORDER BY seq LIMIT 1"
            ).fetchone()
            if not first:
                return False
            deliver(json.loads(first[1]))
            with db:
                db.execute("DELETE FROM pending WHERE seq=?", (first[0],))
        return True


def publish(url, token, event):
    endpoint = url.rstrip("/") + "/api/events"
    parsed = urlsplit(endpoint)
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
        raise ValueError("Invalid service URL")
    if parsed.scheme == "http" and parsed.hostname not in (
        "127.0.0.1",
        "localhost",
        "::1",
    ):
        raise ValueError("Use HTTPS or a loopback tunnel for service credentials")
    request = Request(
        endpoint,
        data=json.dumps(event).encode(),
        method="POST",
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        },
    )
    with build_opener(NoRedirect()).open(request, timeout=20) as response:
        result = json.load(response)
    if not result.get("message_id"):
        raise RuntimeError("Service returned no persisted message identifier")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--identity", required=True)
    parser.add_argument("--service", required=True)
    parser.add_argument(
        "--spool", required=True, help="Private SQLite file for this consumer"
    )
    parser.add_argument("--token-file", required=True)
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read existing NDJSON instead of starting Feishu",
    )
    options = parser.parse_args()
    os.umask(0o077)
    executable, binding, _ = settings(options.identity)
    if not binding.get("chats"):
        parser.error("At least one explicitly bound chat is required")
    token = Path(options.token_file).read_text().strip()
    spool = Spool(options.spool)
    stopping = threading.Event()
    finished = threading.Event()
    wake = threading.Event()
    stopped_by_user = False
    child = None
    delivery_errors = []

    def shutdown(*_):
        nonlocal stopped_by_user
        stopped_by_user = True
        stopping.set()
        wake.set()
        if child and child.poll() is None:
            child.terminate()

    def pump():
        delay = 1
        while not stopping.is_set():
            try:
                if spool.deliver_next(
                    lambda event: publish(options.service, token, event)
                ):
                    delay = 1
                    continue
                if finished.is_set():
                    return
                wake.wait(0.5)
                wake.clear()
            except Exception as exc:
                code = exc.code if isinstance(exc, HTTPError) else type(exc).__name__
                print(
                    f"delivery pending ({code}); spool retained",
                    file=sys.stderr,
                    flush=True,
                )
                if options.stdin and finished.is_set():
                    delivery_errors.append(code)
                    return
                stopping.wait(delay)
                delay = min(delay * 2, 30)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    worker = threading.Thread(target=pump)
    worker.start()
    try:
        if options.stdin:
            stream = sys.stdin
        else:
            argv = command(executable, binding, "bot", ["event", "consume", EVENT])
            # The CLI ends an unbounded subscription when stdin closes.
            child = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
            )
            stream = child.stdout
        for line in stream:
            if stopping.is_set():
                break
            if not line.strip():
                continue
            event = normalize(json.loads(line), options.identity)
            if event and event["chat_id"] in binding["chats"]:
                spool.put(event)
                wake.set()
        if child and child.wait() and not stopped_by_user:
            raise SystemExit("Feishu event subscription ended unexpectedly")
    finally:
        finished.set()
        wake.set()
        if child and child.poll() is None:
            child.terminate()
            child.wait()
        worker.join()
    if delivery_errors:
        raise SystemExit(
            "Daisy did not acknowledge all events; rerun with the same spool"
        )


if __name__ == "__main__":
    main()
