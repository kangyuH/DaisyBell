"""Developer MCP contracts for file replies. Transfer bytes outside JSON-RPC."""

from .deliveries import MAX_FILES

_TEXT = {"type": "string", "minLength": 1}


def _list(item, description):
    return {
        "type": "array", "items": item, "minItems": 1, "maxItems": MAX_FILES,
        "description": description,
    }


def delivery_tools(spec):
    """Expose all fields to clients. Deliveries enforces mutually exclusive modes."""
    prepare = spec(
        "developer",
        "Preview a file reply with project, task_id, numeric reply_to, text, ordered files and "
        "dry_run=true. Daisy selects routing and mentions. After authorization omit dry_run "
        "to issue upload tickets. See skill://daisy-developer/SKILL.md for upload instructions. "
        "For replacement tickets check task_detail.deliveries and supply only project, task_id, "
        "delivery_id and retry_slots. Never retry incomplete arguments.",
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
