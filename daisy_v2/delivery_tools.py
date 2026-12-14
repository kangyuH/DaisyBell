"""Developer MCP contracts for file replies. Transfer bytes outside JSON-RPC."""

from .deliveries import MAX_FILES

_TEXT = {"type": "string", "minLength": 1}


def _list(item, description):
    return {
        "type": "array", "items": item, "minItems": 1, "maxItems": MAX_FILES,
        "description": description,
    }


def _mode(required, excluded):
    return {
        "required": required,
        "not": {"anyOf": [{"required": [field]} for field in excluded]},
    }


def delivery_tools(spec):
    """Keep new deliveries and replacement tickets mutually exclusive."""
    prepare = spec(
        "developer",
        "Preview or prepare one reply with local files. Use the original task message seq, "
        "text and ordered filenames. Daisy selects routing and mentions. After authorization, "
        "upload each file with curl as described in skill://daisy-developer/SKILL.md. "
        "Check task_detail.deliveries before replacing lost tickets with delivery_id and retry_slots.",
        "task_id",
        task_id=_TEXT,
        reply_to={"type": "integer", "minimum": 1, "description": "Original events[].messages[].seq."},
        text={**_TEXT, "description": "Nonblank reply body."},
        files=_list(_TEXT, "Ordered filenames only. No paths, URLs, keys or file contents."),
        notify={"type": "array", "items": _TEXT,
                "description": "Only extra people explicitly requested, by exact chat display name."},
        markdown={"type": "boolean", "description": "Render the reply body as Feishu Markdown."},
        dry_run={"type": "boolean", "description": "Preview the destination and files without issuing tickets."},
        delivery_id={**_TEXT, "description": "Existing unsent delivery for replacement tickets only."},
        retry_slots={**_list({"type": "integer", "minimum": 1, "maximum": MAX_FILES},
                             "One-based positions to re-upload. Invalidates their old tickets and receipts."),
                     "uniqueItems": True},
    )
    new = ["reply_to", "text", "files"]
    retry = ["delivery_id", "retry_slots"]
    prepare[1]["inputSchema"]["oneOf"] = [
        _mode(new, retry),
        _mode(retry, [*new, "notify", "markdown", "dry_run"]),
    ]
    commit = spec(
        "developer",
        "Send the prepared reply once all upload receipts are available. "
        "After an uncertain send, check task_detail.deliveries before any further action.",
        "task_id delivery_id receipts",
        task_id=_TEXT,
        delivery_id=_TEXT,
        receipts=_list(_TEXT, "One receipt from each successful PUT in original file order. Never pass tickets."),
    )
    for tool, idempotent in ((prepare, False), (commit, True)):
        tool[1]["annotations"] = {
            "readOnlyHint": False, "idempotentHint": idempotent, "openWorldHint": True,
        }
    return {"prepare_delivery": prepare, "commit_delivery": commit}
