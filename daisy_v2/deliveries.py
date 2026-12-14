"""Task-bound attachment deliveries. Only commit may enter the message outbox."""

import hmac
import json
import secrets
import threading

from .developer import reply_target
from .store import Problem, allrows, digest, fail, ident, need, one, packed

TICKET_TTL = 300
DRAFT_TTL = 86400
UPLOAD_LEASE = 360
MAX_FILES = 10


def issue(stage, reason, action, status=409, *, retryable=False, **fields):
    err = Problem(reason, action, status)
    err.details = dict(stage=stage, reason=reason, action=action, retryable=retryable, **fields)
    return err


def platform_error(exc, stage):
    details = dict(exc.details or {})
    details.setdefault("stage", stage)
    details.setdefault("reason", "platform_error")
    details.setdefault("action", str(exc))
    details.setdefault("retryable", False)
    err = Problem("platform_error", str(exc), exc.status)
    err.details = details
    return err


def files(db, did):
    return allrows(db, "SELECT * FROM delivery_files WHERE delivery_id=? ORDER BY slot", (did,))


def manifest(rows):
    return [dict(name=r["name"], size_bytes=r["size_bytes"], sha256=r["sha256"]) for r in rows]


# The outbox is authoritative, even if the process died before cleaning up the draft.
RECORD = """SELECT d.*, o.status, o.message_id, o.created_at AS sent_at, e.diagnostic
 FROM deliveries d LEFT JOIN lark_outbox o
 ON o.project=d.project AND o.request_key=d.request_key
 LEFT JOIN lark_outbox_errors e ON e.project=o.project AND e.request_key=o.request_key"""


def scoped(db, args, actor):
    return one(db, RECORD + " WHERE d.project=? AND d.task_id=? AND d.actor=? AND d.id=?",
               (args["project"], args["task_id"], actor, args["delivery_id"]), "delivery")


def result(row, items):
    status = row["status"]
    out = dict(delivery_id=row["id"], source_seq=row["source_seq"], status=status,
               message_id=row["message_id"], files=manifest(items))
    if status == "sent":
        out["sent_at"] = row["sent_at"]
    else:
        if row["diagnostic"]:
            error = json.loads(row["diagnostic"])
        else:
            error = dict(code="delivery_unknown", message="Check the original reply before retrying.",
                         details=dict(stage="send", reason="unconfirmed", status=status,
                                      action="Verify delivery. Do not resend or change identity."))
        error["details"]["retryable"] = False
        out["error"] = error
    return out


def history(db, project, tid, actor, now):
    deliveries = []
    for row in db.execute(RECORD + """
        WHERE d.project=? AND d.task_id=? AND d.duplicate_of IS NULL AND
        (o.status='sent' OR (d.actor=? AND (o.status IS NOT NULL OR d.expires>?)))
        ORDER BY d.created DESC""", (project, tid, actor, now)):
        items = files(db, row["id"])
        if row["status"]:
            deliveries.append(result(row, items))
            continue
        public = []
        for item in items:
            state = item["state"]
            if state in ("issued", "uploading") and now >= item["deadline"]:
                state = "expired"
            file = dict(slot=item["slot"], name=item["name"], status=state,
                        size_bytes=item["size_bytes"], sha256=item["sha256"])
            if item["diagnostic"]:
                file["error"] = json.loads(item["diagnostic"])
            public.append(file)
        status = "frozen" if row["request_key"] else (
            "ready" if all(f["status"] == "ready" for f in public) else "pending")
        deliveries.append(dict(delivery_id=row["id"], source_seq=row["source_seq"],
                               status=status, files=public, created_at=row["created"]))
    return deliveries


def release(db, did):
    db.execute("UPDATE deliveries SET draft=NULL WHERE id=?", (did,))
    db.execute("""UPDATE delivery_files SET ticket_hash=NULL, issuer=NULL, receipt_hash=NULL,
                  file_key=NULL, deadline=NULL WHERE delivery_id=?""", (did,))


def cleanup(db, now):
    db.execute("""DELETE FROM deliveries WHERE id IN (
        SELECT id FROM deliveries WHERE expires<=? AND request_key IS NULL LIMIT 50)""", (now,))
    # A change of binding or a crash can leave a frozen draft with no send attempt.
    # Never drop a canonical record once the outbox has reserved its key.
    db.execute("""DELETE FROM deliveries WHERE id IN (
        SELECT d.id FROM deliveries d WHERE d.expires<=? AND d.request_key IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM lark_outbox o WHERE o.project=d.project AND o.request_key=d.request_key)
        AND NOT EXISTS (SELECT 1 FROM deliveries alias WHERE alias.duplicate_of=d.id)
        LIMIT 50)""", (now,))
    for row in db.execute("""SELECT d.id FROM deliveries d JOIN lark_outbox o
            ON d.project=o.project AND d.request_key=o.request_key
            WHERE d.draft IS NOT NULL AND (o.status IN ('sent','failed') OR d.expires<=?)
            LIMIT 20""", (now,)).fetchall():
        release(db, row["id"])


def grant(db, did, slots, issuer, now):
    uploads = []
    for slot in slots:
        item = one(db, "SELECT * FROM delivery_files WHERE delivery_id=? AND slot=?",
                   (did, slot), "attachment slot")
        if item["state"] == "uploading" and item["deadline"] > now:
            raise issue("upload", "upload_in_progress", "Wait for the active upload.", retryable=True, slot=slot)
        if item["state"] == "changed":
            raise issue("upload", "file_changed", "Prepare a new delivery for the revised version.", slot=slot)
        ticket = secrets.token_urlsafe(32)
        deadline = now + TICKET_TTL
        db.execute("""UPDATE delivery_files SET generation=generation+1,state='issued',deadline=?,
                      ticket_hash=?,issuer=?,receipt_hash=NULL,file_key=NULL,diagnostic=NULL
                      WHERE delivery_id=? AND slot=?""", (deadline, digest(ticket), issuer, did, slot))
        uploads.append(dict(slot=slot, name=item["name"], ticket=ticket, expires_at=deadline))
    return dict(delivery_id=did, uploads=uploads)


def route(target, executable, binding):
    from daisy_lark.stream_upload import validate

    app, tenant = validate(binding)
    return dict(identity=target["identity"], chat=target["chat_id"], original=target["reply_to"],
                thread=target["reply_in_thread"], sender=target["source"]["sender"],
                app=app, tenant=tenant, profile=binding.get("profile"), executable=executable)


def resolve(store, project, tid, seq, expected=None):
    from daisy_lark import gateway

    target = reply_target(store, project, tid, seq)
    executable, binding, role = gateway.settings(target["identity"], target["chat_id"], "send")
    if role != "bot":
        raise issue("binding", "bot_required", "Use the original bot.", 403)
    snapshot = route(target, executable, binding)
    if expected is not None and packed(snapshot) != expected:
        raise issue("binding", "binding_changed", "Refresh the task and confirm the source binding.")
    return target, binding, snapshot


def validate_slots(slots):
    if (not 1 <= len(slots) <= MAX_FILES or
            any(type(i) is not int or not 1 <= i <= MAX_FILES for i in slots) or
            len(set(slots)) != len(slots)):
        fail("invalid_input", "Specify distinct attachment positions starting at 1.")


class Deliveries:
    def __init__(self, app):
        self.app = app
        self.store = app.store
        self.capacity = threading.BoundedSemaphore(2)

    def check_enabled(self):
        if self.app.config.get("delivery", {}).get("enabled") is not True:
            raise issue("authorization", "delivery_disabled", "Attachment delivery is disabled.", 503)

    def call(self, actor, token, name, a):
        self.check_enabled()
        from daisy_lark.gateway import LarkError

        try:
            need(a["task_id"], "task_id")
            if name == "commit_delivery":
                return self.commit(actor, a)
            if "retry_slots" in a or "delivery_id" in a:
                return self.retry(actor, digest(token), a)
            return self.prepare(actor, digest(token), a)
        except LarkError as exc:
            raise platform_error(exc, name) from exc
        except Problem as exc:
            if not getattr(exc, "details", None):
                exc.details = dict(stage=name, reason=exc.code, action=str(exc), retryable=False)
            raise

    def prepare(self, actor, issuer, a):
        from daisy_lark import gateway, stream_upload

        if not {"reply_to", "text", "files"} <= a.keys():
            fail("invalid_input", "Provide reply_to, text and files.")
        text = need(a["text"], "text")
        names = a["files"]
        if not 1 <= len(names) <= MAX_FILES or not all(isinstance(n, str) for n in names):
            fail("invalid_input", "Provide one to ten attachment names.")
        for name in names:
            stream_upload.validate_filename(name)
        project, tid, seq = a["project"], a["task_id"], a["reply_to"]
        target, binding, snapshot = resolve(self.store, project, tid, seq)
        notify = a.get("notify", [])
        people = gateway.reply_mentions(binding, target["chat_id"], target["source"], notify)
        if a.get("dry_run"):
            return dict(status="preview", source_seq=seq, binding_identity=target["identity"],
                        chat_id=target["chat_id"], reply_in_thread=target["reply_in_thread"],
                        mentions=list(people.values()), files=names, text=text, markdown=a.get("markdown", False))
        draft = dict(text=text, markdown=a.get("markdown", False), notify=notify, recipients=list(people))
        did = ident("delivery")
        now = self.store.clock()
        with self.store.connection(True) as db:
            cleanup(db, now)
            db.execute("""INSERT INTO deliveries(id,project,task_id,actor,source_seq,route,draft,created,expires)
                        VALUES(?,?,?,?,?,?,?,?,?)""",
                       (did, project, tid, actor, seq, packed(snapshot), packed(draft), now, now + DRAFT_TTL))
            db.executemany("""INSERT INTO delivery_files(delivery_id,slot,name,state)
                            VALUES(?,?,?,'pending')""", ((did, i, n) for i, n in enumerate(names, 1)))
            return grant(db, did, range(1, len(names)+1), issuer, now)

    def retry(self, actor, issuer, a):
        if set(a) != {"project", "task_id", "delivery_id", "retry_slots"}:
            fail("invalid_input", "Use only the original delivery and retry_slots.")
        validate_slots(a["retry_slots"])
        with self.store.connection(True) as db:
            now = self.store.clock()
            row = scoped(db, a, actor)
            if row["request_key"] or row["duplicate_of"] or row["expires"] <= now:
                raise issue("upload", "delivery_closed", "Use task_detail to check the original delivery.")
            resolve(self.store, row["project"], row["task_id"], row["source_seq"], row["route"])
            return grant(db, row["id"], a["retry_slots"], issuer, now)

    def claim(self, ticket):
        with self.store.connection(True) as db:
            now = self.store.clock()
            item = db.execute("""SELECT f.*,d.project,d.task_id,d.actor,d.route,d.source_seq
                    FROM delivery_files f JOIN deliveries d ON f.delivery_id=d.id
                    WHERE f.ticket_hash=? AND f.state='issued' AND f.deadline>? AND d.expires>?
                      AND d.request_key IS NULL AND d.duplicate_of IS NULL""",
                              (digest(ticket), now, now)).fetchone()
            if not item or not any(
                auth["role"] == "developer" and auth["actor"] == item["actor"]
                and item["project"] in auth["projects"] and digest(token) == item["issuer"]
                for token, auth in self.app.tokens.items()
            ):
                raise issue("authorization", "invalid_ticket",
                            "Check task_detail and request a fresh ticket for the missing file.", 401)
            db.execute("""UPDATE delivery_files SET state='uploading', ticket_hash=NULL,
                          deadline=?,issuer=NULL WHERE ticket_hash=?""", (now + UPLOAD_LEASE, digest(ticket)))
            return dict(item)

    def upload(self, ticket, stream, size, acknowledge):
        from daisy_lark import stream_upload
        from daisy_lark.gateway import LarkError

        item = self.claim(ticket)
        slot, did = item["slot"], item["delivery_id"]
        failure = None
        try:
            _, binding, _ = resolve(self.store, item["project"], item["task_id"],
                                    item["source_seq"], item["route"])
            acknowledge()
            saved = stream_upload.upload(binding, item["name"], stream, size)
            if item["sha256"] and item["sha256"] != saved["sha256"]:
                failure = issue("upload", "file_changed",
                                "The file changed. Confirm the version and prepare a new delivery.", slot=slot)
        except LarkError as exc:
            failure = platform_error(exc, "upload")
        except Problem as exc:
            failure = exc
        except OSError:
            failure = issue("upload", "disconnected", "Request a fresh ticket.", 408, retryable=True)
        # An expired upload can never supersede a later generation, even on a late response.
        with self.store.connection(True) as db:
            where = " WHERE delivery_id=? AND slot=? AND generation=? AND state='uploading' AND deadline>?"
            params = (did, slot, item["generation"], self.store.clock())
            if failure:
                detail = getattr(failure, "details", None) or dict(
                    stage="upload", reason=failure.code, retryable=False, action=str(failure))
                failure.details = dict(detail, slot=slot)
                state = "changed" if failure.code == "file_changed" else "failed"
                updated = db.execute("UPDATE delivery_files SET state=?,diagnostic=?" + where,
                                     (state, packed(failure.details), *params))
            else:
                receipt = secrets.token_urlsafe(24)
                updated = db.execute("""UPDATE delivery_files SET state='ready', deadline=NULL, file_key=?,
                                      size_bytes=?, sha256=?, receipt_hash=?""" + where,
                                     (saved["file_key"], size, saved["sha256"], digest(receipt), *params))
            if not updated.rowcount:
                raise issue("upload", "expired_upload", "Check task_detail and obtain a fresh ticket.", slot=slot)
        if failure:
            raise failure
        return dict(slot=slot, name=item["name"], size_bytes=size, sha256=saved["sha256"], receipt=receipt)

    def freeze(self, actor, a):
        """Retain the first set of file keys. An identical upload can get new keys."""
        with self.store.connection(True) as db:
            row = scoped(db, a, actor)
            if row["duplicate_of"]:
                row = scoped(db, dict(a, delivery_id=row["duplicate_of"]), actor)
                if not row["status"]:
                    raise issue("commit", "delivery_in_progress", "Check the original delivery in task_detail.",
                                delivery_id=row["id"], delivery_status="frozen")
            items = files(db, row["id"])
            if row["status"]:
                return row, items
            if self.store.clock() >= row["expires"]:
                raise issue("commit", "expired", "Prepare a new delivery.")
            proofs = a["receipts"]
            if len(proofs) != len(items):
                raise issue("commit", "missing_receipts", "Re-upload only the files with missing receipts.")
            for slot, proof in zip(items, proofs):
                if (slot["state"] != "ready" or not isinstance(proof, str) or
                        not hmac.compare_digest(slot["receipt_hash"], digest(proof))):
                    raise issue("commit", "invalid_receipt", "Check receipt order or renew the missing file.",
                                slot=slot["slot"])
            if row["request_key"]:
                return row, items
            draft = json.loads(row["draft"])
            binding = json.loads(row["route"])
            identity = [binding[k] for k in ("identity", "app", "tenant", "chat", "original", "thread")]
            fingerprint = digest(packed([row["project"], row["task_id"], actor, row["source_seq"],
                                         identity, draft["text"], draft["markdown"],
                                         sorted(draft["recipients"]), manifest(items)]))
            prior = db.execute("SELECT id FROM deliveries WHERE fingerprint=?", (fingerprint,)).fetchone()
            if prior:
                db.execute("UPDATE deliveries SET duplicate_of=? WHERE id=?", (prior["id"], row["id"]))
                release(db, row["id"])
                original = scoped(db, dict(a, delivery_id=prior["id"]), actor)
                return original, files(db, original["id"])
            row["request_key"] = ident("attachment")
            db.execute("UPDATE deliveries SET fingerprint=?, request_key=?, expires=? WHERE id=?",
                       (fingerprint, row["request_key"], self.store.clock() + DRAFT_TTL, row["id"]))
            return row, items

    def commit(self, actor, a):
        from daisy_lark import gateway

        if not 1 <= len(a["receipts"]) <= MAX_FILES or not all(
                isinstance(proof, str) and proof.strip() for proof in a["receipts"]):
            fail("invalid_input", "Specify one upload receipt per file.")
        row, items = self.freeze(actor, a)
        if row["status"]:
            return result(row, items)
        project, tid, seq = row["project"], row["task_id"], row["source_seq"]
        target, _, _ = resolve(self.store, project, tid, seq, row["route"])
        draft = json.loads(row["draft"])

        def check_binding(executable, binding, recipients):
            current = reply_target(self.store, project, tid, seq)
            if (packed(route(current, executable, binding)) != row["route"] or
                    recipients != draft["recipients"]):
                raise issue("commit", "binding_changed", "Check the bot, destination and notification list.")

        gateway.send(self.store.path, project_id=project, task_id=tid, actor=actor, key=row["request_key"],
                     text=draft["text"], markdown=draft["markdown"], notify=draft["notify"],
                     attachment_keys=[item["file_key"] for item in items], delivery_guard=check_binding,
                     **target)
        with self.store.connection(True) as db:
            final = scoped(db, dict(a, delivery_id=row["id"]), actor)
            if final["status"] in ("sent", "failed"):
                release(db, row["id"])
            return result(final, items)
