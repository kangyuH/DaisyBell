"""Explicit, project-bound calls to the installed Feishu CLI."""

import hashlib
import json
import os
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime
from pathlib import Path


class LarkError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def settings(identity, chat_id=None, capability=None):
    path = os.getenv("DAISY_LARK_CONFIG")
    if not path:
        raise LarkError(503, "Feishu integration is not configured")
    try:
        config = json.loads(Path(path).read_text(encoding="utf-8"))
        binding = config["identities"][identity]
    except (KeyError, OSError, ValueError, TypeError) as exc:
        raise LarkError(503, "Feishu identity configuration unavailable") from exc
    if chat_id is not None and chat_id not in binding.get("chats", []):
        raise LarkError(403, "Chat is outside the configured binding")
    if capability and not binding.get(capability, False):
        raise LarkError(403, "Feishu capability is disabled for this identity")
    executable = config.get("executable", str(Path.home() / ".local/bin/lark-cli"))
    identity_type = binding.get("as", "bot")
    if identity_type not in ("bot", "user"):
        raise LarkError(400, "Invalid Feishu identity type")
    return executable, binding, identity_type


def command(executable, binding, identity_type, args):
    argv = [executable, *args, "--as", identity_type]
    if binding.get("profile"):
        argv.extend(["--profile", binding["profile"]])
    return argv


def as_ms(value):
    """Return Unix milliseconds for API and formatted CLI timestamps."""
    if value is None or isinstance(value, bool):
        return None
    raw = str(value)
    if raw.isdigit():
        number = int(raw)
        return number * 1000 if number < 100_000_000_000 else number
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        return int(stamp.timestamp() * 1000)
    except (ValueError, OverflowError):
        return None


def body_text(content):
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
        except (ValueError, TypeError):
            return content
    else:
        parsed = content
    if isinstance(parsed, dict) and isinstance(parsed.get("text"), str):
        return parsed["text"]
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False) if content is not None else ""


def history(*, identity, chat_id, topic_id, until_ms, page_token=None):
    executable, binding, identity_type = settings(identity, chat_id, "read_history")
    cutoff = as_ms(until_ms)
    if not topic_id or cutoff is None:
        raise LarkError(422, "A bound topic and wake timestamp are required")
    args = [
        "im",
        "+threads-messages-list",
        "--thread",
        topic_id,
        "--order",
        "asc",
        "--page-size",
        "50",
        "--no-reactions",
        "--format",
        "json",
    ]
    if page_token:
        args += ["--page-token", page_token]
    try:
        result = subprocess.run(
            command(executable, binding, identity_type, args),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=45,
            check=True,
        )
        payload = json.loads(result.stdout)
        if payload.get("ok") is False:
            raise ValueError("upstream refused request")
        data = payload.get("data", payload)
        rows = data.get("messages", data.get("items"))
        if not isinstance(rows, list):
            raise ValueError("unrecognized thread response")
    except (OSError, subprocess.SubprocessError, TypeError, ValueError) as exc:
        raise LarkError(502, "Feishu thread page could not be retrieved") from exc
    messages, missing, past_cutoff = [], 0, False
    for row in rows:
        if not isinstance(row, dict):
            missing += 1
            continue
        if row.get("chat_id") and row["chat_id"] != chat_id:
            raise LarkError(502, "Feishu returned a message from another chat")
        ts = as_ms(row.get("create_time", row.get("timestamp")))
        identifier = row.get("message_id") or row.get("id")
        if ts is None or not identifier:
            missing += 1
            continue
        if ts > cutoff:
            past_cutoff = True
            continue
        updated_at = as_ms(row.get("update_time"))
        if (
            row.get("deleted")
            or (row.get("updated") and updated_at is None)
            or (updated_at and updated_at > cutoff)
        ):
            missing += 1
            continue
        content = row.get(
            "content",
            row.get("body", {}).get("content")
            if isinstance(row.get("body"), dict)
            else "",
        )
        messages.append(
            {
                "message_id": identifier,
                "text": body_text(content),
                "platform_ts": ts,
                "sender": row.get("sender_id") or row.get("sender"),
                "topic_id": topic_id,
            }
        )
    meta = (payload.get("meta") or {}).get("pagination") or {}
    token = (
        data.get("page_token") or data.get("next_page_token") or meta.get("next_token")
    )
    more = bool(data.get("has_more", meta.get("complete") is False or bool(token)))
    if past_cutoff:
        more = False
    return {
        "messages": messages,
        "next_page_token": token if more else None,
        "complete": not more and not missing,
        "unreadable_count": missing,
    }


def send(db_path, *, project_id, identity, chat_id, actor, key, text, reply_to=None):
    executable, binding, identity_type = settings(identity, chat_id, "send")
    if not all(
        isinstance(x, str) and x.strip()
        for x in (project_id, actor, key, text, chat_id)
    ):
        raise LarkError(422, "Project, actor, key, chat and text are required")
    fingerprint = hashlib.sha256(
        json.dumps(
            [actor, identity, chat_id, reply_to, text],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    request_id = hashlib.sha256(
        json.dumps([project_id, key], separators=(",", ":")).encode()
    ).hexdigest()[:40]
    with closing(sqlite3.connect(db_path, timeout=15)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS lark_outbox
                   (project TEXT, request_key TEXT, fingerprint TEXT NOT NULL, actor TEXT NOT NULL,
                    identity TEXT NOT NULL, chat_id TEXT NOT NULL, reply_to TEXT,
                    status TEXT NOT NULL, message_id TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(project, request_key))""")
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute(
            "SELECT fingerprint,status,message_id FROM lark_outbox "
            "WHERE project=? AND request_key=?",
            (project_id, key),
        ).fetchone()
        if previous:
            if previous[0] != fingerprint:
                raise LarkError(409, "Outbound key was used for different content")
            return {
                "request_id": request_id,
                "status": previous[1],
                "message_id": previous[2],
            }
        # Reserve before crossing the network; a crash may leave an unknown result.
        # A retried client must inspect it instead of issuing a second real send.
        db.execute(
            "INSERT INTO lark_outbox(project,request_key,fingerprint,actor,identity,chat_id,"
            "reply_to,status) VALUES(?,?,?,?,?,?,?,'unknown')",
            (project_id, key, fingerprint, actor, identity, chat_id, reply_to),
        )
        db.commit()
        args = (
            ["im", "+messages-reply", "--message-id", reply_to]
            if reply_to
            else ["im", "+messages-send", "--chat-id", chat_id]
        )
        args += ["--text", "-", "--format", "json", "--idempotency-key", request_id]
        message_id = None
        status = "unknown"
        try:
            result = subprocess.run(
                command(executable, binding, identity_type, args),
                input=text,
                capture_output=True,
                text=True,
                timeout=45,
                check=True,
            )
            raw = json.loads(result.stdout)
            data = raw.get("data", raw)
            message = data.get("message") or data
            message_id = message.get("message_id")
            if raw.get("ok") is not False and message_id:
                status = "sent"
        except (FileNotFoundError, PermissionError):
            status = "failed"
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            pass
        db.execute(
            "UPDATE lark_outbox SET status=?,message_id=? WHERE project=? AND request_key=?",
            (status, message_id, project_id, key),
        )
        db.commit()
        return {"request_id": request_id, "status": status, "message_id": message_id}
