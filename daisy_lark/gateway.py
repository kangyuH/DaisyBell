"""Explicit, project-bound calls to the installed Feishu CLI."""

import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import tempfile
from contextlib import closing, nullcontext
from datetime import datetime
from functools import partial
from pathlib import Path

from daisy_v2.store import OUTBOX_SCHEMA

from .diagnostics import failure, run_json
from .outbound import LarkError, message_content, stage_uploads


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


def member_routes():
    """Build routes only for identities that opted into member lookups."""
    path = os.getenv("DAISY_LARK_CONFIG")
    if not path:
        return {}
    routes = {}
    try:
        identities = json.loads(Path(path).read_text(encoding="utf-8"))["identities"]
        for identity, binding in identities.items():
            if not isinstance(binding, dict) or not isinstance(binding.get("chats"), list):
                continue
            executable = binding.get("members_executable")
            if not isinstance(executable, str) or not executable or binding.get("as", "bot") != "bot":
                continue
            for chat in binding["chats"]:
                if isinstance(chat, str) and chat:
                    routes[identity, chat] = partial(chat_member_names, executable, binding, chat)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        logging.warning("Feishu member lookup configuration unavailable")
    return routes


def chat_member_names(executable, binding, chat, *, users_only=False):
    args = ["im", "+chat-members-list", "--chat-id", chat, "--page-all", "--page-limit", "0",
            "--member-id-type", "open_id", "--format", "json"]
    response = run_json("members", command(executable, binding, "bot", args),
                        stdin=subprocess.DEVNULL, timeout=60)
    data = response.get("data")
    if (response.get("ok") is not True or not isinstance(data, dict)
            or data.get("chat_id") != chat or data.get("has_more") or data.get("truncations")
            or not isinstance(data.get("users"), list) or not isinstance(data.get("bots"), list)):
        raise failure("members", "invalid_response")
    names = {}
    members = data["users"] if users_only else data["users"] + data["bots"]
    for member in members:
        if not isinstance(member, dict):
            raise failure("members", "invalid_response")
        name = member.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        for field in (("member_id",) if users_only else ("member_id", "app_id")):
            identifier = member.get(field)
            if isinstance(identifier, str) and identifier:
                names[identifier] = name.strip()
    return names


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


def check_reply_target(executable, binding, identity_type, chat_id, message_id):
    args = ["api", "GET", f"/open-apis/im/v1/messages/{message_id}", "--format", "json"]
    payload = run_json("verify_reply", command(executable, binding, identity_type, args),
                       stdin=subprocess.DEVNULL, timeout=15)
    data = payload.get("data")
    rows = data.get("items") if isinstance(data, dict) else None
    if payload.get("ok") is not True or not isinstance(rows, list):
        raise failure("verify_reply", "invalid_response")
    if not any(
        isinstance(row, dict) and row.get("message_id") == message_id
        and row.get("chat_id") == chat_id and not row.get("deleted")
        for row in rows
    ):
        raise failure("verify_reply", "target_unavailable")


def reply_mentions(binding, chat_id, source, notify):
    """Mention the source user once and resolve extras in this bot's complete chat roster."""
    people = {}
    sender = source["sender"]
    if isinstance(sender, str) and re.fullmatch(r"ou_[A-Za-z0-9_-]{1,128}", sender):
        people[sender] = source["name"] or "Message sender"
    if notify:
        if not all(isinstance(name, str) and name.strip() for name in notify):
            raise LarkError(422, "notify requires nonempty display names")
        executable = binding.get("members_executable")
        if not executable:
            raise LarkError(403, "Group member lookup is disabled. Cannot resolve notify safely")
        roster = chat_member_names(executable, binding, chat_id, users_only=True)
        for index, name in enumerate(notify):
            matches = [uid for uid, label in roster.items() if label == name.strip()]
            if len(matches) != 1:
                reason = "ambiguous" if matches else "not found"
                raise LarkError(422, f"notify[{index}] {reason} in the source chat. Confirm the exact display name")
            if not re.fullmatch(r"ou_[A-Za-z0-9_-]{1,128}", matches[0]):
                raise failure("members", "invalid_response")
            people[matches[0]] = name.strip()
    return people


def saved_receipt(db, project_id, key, fingerprint, receipt):
    previous = db.execute(
        "SELECT fingerprint,status,message_id FROM lark_outbox "
        "WHERE project=? AND request_key=?",
        (project_id, key),
    ).fetchone()
    if previous:
        if previous[0] != fingerprint:
            raise LarkError(409, "Outbound key was used for different content")
        result = dict(receipt, status=previous[1], message_id=previous[2])
        if previous[1] != "sent":
            diagnostic = db.execute(
                "SELECT diagnostic FROM lark_outbox_errors WHERE project=? AND request_key=?",
                (project_id, key),
            ).fetchone()
            if diagnostic:
                result["error"] = json.loads(diagnostic[0])
        return result
    return None


def send(
    db_path, *, project_id, identity, chat_id, actor, key, text=None, reply_to=None,
    task_id=None, markdown=False, mention_open_ids=None, msg_type=None, content=None,
    media=None, video_cover=None, attachment_keys=None, reply_in_thread=False,
    dry_run=False, verify_reply=False, source=None, notify=None, delivery_guard=None,
):
    executable, binding, identity_type = settings(identity, chat_id, "send")
    if not all(
        isinstance(value, str) and value.strip()
        for value in (project_id, actor, key, chat_id)
    ):
        raise LarkError(422, "Project, actor, key and chat are required")
    if any(type(flag) is not bool for flag in (markdown, reply_in_thread, dry_run)):
        raise LarkError(422, "markdown, reply_in_thread and dry_run must be booleans")
    if reply_in_thread and not reply_to:
        raise LarkError(422, "reply_in_thread requires reply_to")
    if verify_reply:
        if not isinstance(reply_to, str) or not re.fullmatch(r"om_[A-Za-z0-9_-]{1,128}", reply_to):
            raise LarkError(422, "Reply target must be a Feishu message ID")
        if binding.get("read_reply") is not True:
            raise LarkError(403, "Feishu reply lookup is disabled for this identity")
    open_ids = [] if mention_open_ids is None else mention_open_ids
    if not isinstance(open_ids, list) or not all(
        isinstance(user_id, str) and re.fullmatch(r"ou_[A-Za-z0-9_-]+", user_id)
        for user_id in open_ids
    ):
        raise LarkError(422, "mention_open_ids must be an array of Feishu open IDs")
    mentions = list(dict.fromkeys(open_ids))
    request_id = hashlib.sha256(
        json.dumps([project_id, key], separators=(",", ":")).encode()
    ).hexdigest()[:40]
    receipt = {"request_id": request_id}
    if task_id is not None:
        receipt["task_id"] = task_id
    payload = [actor, identity, chat_id, reply_to, text]
    # Preserve fingerprints from the original send API.
    if task_id is not None or markdown or mentions:
        payload.append([task_id, markdown, mentions])
    extensions = [msg_type, content, media, video_cover, attachment_keys or None, reply_in_thread]
    if any(extensions):
        payload.append(extensions)
    if source is not None:
        # Bind retries to the requested people, independent of changes to the live roster.
        payload.append({"source_seq": source["seq"], "notify": notify})
    fingerprint = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()
    if source is not None:
        if identity_type != "bot":
            raise LarkError(403, "A task reply requires the source bot. Do not switch identities")
        if text is None and notify:
            raise LarkError(422, "Send notify with the text reply, not a separate media upload")
        if notify and not dry_run:
            with closing(sqlite3.connect(db_path, timeout=15)) as db:
                previous = saved_receipt(db, project_id, key, fingerprint, receipt)
            if previous is not None:
                return previous
        people = reply_mentions(binding, chat_id, source, notify) if text is not None else {}
        mentions = list(people)
        if delivery_guard is not None:
            delivery_guard(executable, binding, mentions)
    outbound = message_content(
        text=text, markdown=markdown, mentions=mentions, msg_type=msg_type, content=content,
        media=media, video_cover=video_cover, attachment_keys=attachment_keys,
    )
    if dry_run:
        preview = dict(
            receipt, status="preview", chat_id=chat_id, binding_identity=identity,
            msg_type=outbound.msg_type, content=outbound.content,
        )
        if reply_to:
            preview.update(reply_to=reply_to, reply_in_thread=reply_in_thread, reply_verified=not verify_reply)
        if source is not None:
            preview.update(source_seq=source["seq"], mentions=list(people.values()))
        if outbound.uploads:
            preview["uploads"] = [
                {"filename": Path(upload.path).name, "source": "url" if upload.url else "inline"}
                for upload in outbound.uploads
            ]
        return preview

    args = (
        ["im", "+messages-reply", "--message-id", reply_to]
        if reply_to
        else ["im", "+messages-send", "--chat-id", chat_id]
    )
    if reply_in_thread:
        args.append("--reply-in-thread")
    args += [*outbound.args, "--format", "json", "--idempotency-key", request_id]
    temp = tempfile.TemporaryDirectory(prefix="daisy-send-") if outbound.uploads else nullcontext(None)
    with closing(sqlite3.connect(db_path, timeout=15)) as db, temp as directory:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(OUTBOX_SCHEMA)
        if verify_reply or outbound.uploads:
            previous = saved_receipt(db, project_id, key, fingerprint, receipt)
            if previous is not None:
                return previous
            if verify_reply:
                check_reply_target(executable, binding, identity_type, chat_id, reply_to)
            if outbound.uploads:
                stage_uploads(outbound.uploads, directory)
                if "/" in executable:
                    executable = os.path.abspath(executable)

        # Preparation can make read-only requests. Reserve atomically before any upload or send.
        db.execute("BEGIN IMMEDIATE")
        previous = saved_receipt(db, project_id, key, fingerprint, receipt)
        if previous is not None:
            return previous
        db.execute(
            "INSERT INTO lark_outbox(project,request_key,fingerprint,actor,identity,chat_id,"
            "reply_to,status) VALUES(?,?,?,?,?,?,?,'unknown')",
            (project_id, key, fingerprint, actor, identity, chat_id, reply_to),
        )
        if task_id is not None:
            db.execute(
                "INSERT INTO lark_outbox_tasks (project,request_key,task_id) VALUES (?,?,?)",
                (project_id, key, task_id),
            )
        db.commit()
        message_id = None
        try:
            raw = run_json(
                "send", command(executable, binding, identity_type, args),
                input=outbound.stdin,
                stdin=subprocess.DEVNULL if outbound.stdin is None else None,
                cwd=directory, encoding="utf-8", timeout=45,
            )
            data = raw.get("data", raw)
            message = (data.get("message") or data) if isinstance(data, dict) else None
            platform_id = message.get("message_id") if isinstance(message, dict) else None
            if not isinstance(platform_id, str) or not platform_id.strip():
                raise failure("send", "invalid_response")
            message_id = platform_id
            status = "sent"
        except LarkError as exc:
            details = exc.details
            rejected = details["reason"] in {
                "invalid_message_id", "not_in_chat", "permission_denied", "transport_unavailable",
            }
            status = "failed" if rejected else "unknown"
            details.update(status=status, request_id=request_id)
            message = str(exc)
            if status == "unknown":
                details["action"] = "Verify delivery before retrying. Do not switch identity or use a new key."
                message += " " + details["action"]
            receipt["error"] = dict(code="platform_error", message=message, details=details)
            db.execute(
                "INSERT INTO lark_outbox_errors(project,request_key,diagnostic) VALUES(?,?,?)",
                (project_id, key, json.dumps(receipt["error"])),
            )
        db.execute(
            "UPDATE lark_outbox SET status=?,message_id=? WHERE project=? AND request_key=?",
            (status, message_id, project_id, key),
        )
        db.commit()
        return dict(receipt, status=status, message_id=message_id)
