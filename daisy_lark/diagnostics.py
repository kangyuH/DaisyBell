"""Expose fixed, actionable diagnostics without forwarding raw CLI output."""

import json
import re
import subprocess

from .outbound import LarkError


_ACTIONS = {
    "invalid_message_id": "Refresh task_detail and choose the source message seq again.",
    "not_in_chat": "Check that the project bot belongs to the source chat.",
    "permission_denied": "Check the bound bot's permission for this operation.",
    "timeout": "The platform did not respond in time.",
    "transport_unavailable": "Check the configured Feishu executable and its permissions.",
    "transport_error": "Check connectivity and the configured Feishu transport.",
    "invalid_response": "Check the Feishu transport response format.",
    "platform_rejected": "Check the Feishu error code for this operation.",
    "target_unavailable": "Refresh task_detail and select a message in the bound chat.",
}


def failure(stage, reason, payload=None):
    error = (payload or {}).get("error")
    if not isinstance(error, dict):
        error = payload or {}
    details = {"stage": stage}
    code = str(error.get("code", ""))
    if re.fullmatch(r"[1-9][0-9]{0,9}", code):
        details["platform_code"] = int(code)
        reason = {
            "99992354": "invalid_message_id", "230002": "not_in_chat",
            "99991672": "permission_denied", "403": "permission_denied",
        }.get(code, "platform_rejected")
    if error.get("type") in ("permission", "forbidden", "permission_denied"):
        reason = "permission_denied"
    log_id = error.get("log_id")
    if isinstance(log_id, str) and re.fullmatch(r"[0-9]{14}[A-Fa-f0-9]{10,32}", log_id):
        details["log_id"] = log_id
    details.update(reason=reason, action=_ACTIONS[reason])
    label = f"Feishu {stage} {reason}"
    if "platform_code" in details:
        label += f" ({code})"
    status = 404 if reason == "target_unavailable" else 502
    return LarkError(status, f"{label}. {details['action']}", details)


def run_json(stage, argv, **kwargs):
    try:
        result = subprocess.run(argv, capture_output=True, check=True, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise failure(stage, "timeout") from exc
    except (FileNotFoundError, PermissionError) as exc:
        raise failure(stage, "transport_unavailable") from exc
    except subprocess.CalledProcessError as exc:
        for stream in (exc.stdout, exc.stderr):
            if not stream:
                continue
            try:
                payload = json.loads(stream)
            except (ValueError, TypeError):
                continue
            if isinstance(payload, dict) and ("error" in payload or "code" in payload):
                raise failure(stage, "platform_rejected", payload) from exc
        raise failure(stage, "transport_error") from exc
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise failure(stage, "transport_error") from exc
    try:
        payload = json.loads(result.stdout)
    except (ValueError, TypeError) as exc:
        raise failure(stage, "invalid_response") from exc
    if not isinstance(payload, dict):
        raise failure(stage, "invalid_response")
    if payload.get("ok") is False or payload.get("error") or payload.get("code") not in (None, 0, "0"):
        raise failure(stage, "platform_rejected", payload)
    return payload
