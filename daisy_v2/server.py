"""Daisy HTTP service. External agents use stateless Streamable HTTP MCP."""

import argparse
import gzip
import hmac
import json
import logging
import os
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import developer_protocol as protocol
from . import task_tree, workspaces
from .deliveries import Deliveries, issue
from .delivery_tools import delivery_tools
from .sender_names import SenderNames
from .store import ENTRY_PATTERN, MAX_ENTRIES, Problem, Store, digest, fail, need, packed

STRING = {"type": "string"}
INTEGER = {"type": "integer"}
BOOLEAN = {"type": "boolean"}
STRINGS = {"type": "array", "items": STRING}
ENTRIES = {
    "type": "array", "items": {**STRING, "pattern": ENTRY_PATTERN},
    "minItems": 1, "maxItems": MAX_ENTRIES, "uniqueItems": True,
    "description": "Local entry aliases for this project. When claiming, set product to the default alias.",
}
SOURCE_START = {
    **INTEGER, "minimum": 0,
    "description": "Zero-based Unicode code point offset of text (extract) or original (rewrite) if ambiguous.",
}
DISPATCH_SOURCE = {
    "oneOf": [
        {**STRING, "description": "A whole member ID, or an existing source ID for reuse or transfer."},
        {
            "type": "object", "additionalProperties": False,
            "properties": {"message_id": STRING, "mode": {"enum": ["original"]}},
            "required": ["message_id", "mode"],
        },
        {
            "type": "object", "additionalProperties": False,
            "properties": {"message_id": STRING, "mode": {"enum": ["extract"]},
                           "text": STRING, "start": SOURCE_START},
            "required": ["message_id", "mode", "text"],
        },
        {
            "type": "object", "additionalProperties": False,
            "properties": {"message_id": STRING, "mode": {"enum": ["rewrite"]},
                           "text": STRING, "original": STRING, "group": STRING, "start": SOURCE_START},
            "required": ["message_id", "mode", "text", "original", "group"],
        },
    ],
}
ACTION = {
    "type": "object",
    "properties": {
        "ref": STRING,
        "kind": {"enum": ["create", "follow", "reuse", "correct"]},
        "body": STRING,
        "sources": {"type": "array", "minItems": 1, "items": DISPATCH_SOURCE},
        "title": STRING,
        "task_id": STRING,
        "version": INTEGER,
        "parent_id": {"type": ["string", "null"]},
        "status": STRING,
        "parent_ref": STRING,
        "event_id": STRING,
        "supersedes": {
            **STRING,
            "description": "Rerun create only. Active batch event ID on parent_id to move intact to this new child.",
        },
    },
    "additionalProperties": False,
    "required": ["ref", "kind", "sources"],
}
DISPOSITION = {
    "type": "object",
    "properties": {"message_id": STRING, "actions": STRINGS, "noop": STRING},
    "required": ["message_id"],
}
MEDIA_SOURCE = {
    "type": "object",
    "properties": {
        "key": {**STRING, "description": "Existing Feishu resource key."},
        "url": {**STRING, "description": "Public HTTP or HTTPS URL for the media file."},
        "filename": STRING,
        "data_base64": {**STRING, "description": "Inline file content. Requires filename."},
    },
    "additionalProperties": False,
    "oneOf": [
        {"required": ["key"]},
        {"required": ["url"]},
        {"required": ["filename", "data_base64"]},
    ],
}
SEND_FIELDS = {
    "key": STRING,
    "text": {**STRING, "description": "Text body. Use text, content, or media."},
    "task_id": STRING,
    "reply_to": STRING,
    "binding_chat_id": STRING,
    "binding_identity": STRING,
    "markdown": {**BOOLEAN, "description": "Render text as Feishu Markdown when true."},
    "mention_open_ids": {**STRINGS, "description": "Feishu user open IDs to @mention."},
    "msg_type": {
        **STRING,
        "enum": ["text", "post", "image", "file", "audio", "media", "interactive", "share_chat", "share_user"],
        "description": "Native Feishu message type for content or media.",
    },
    "content": {"type": "object", "description": "Native Feishu content JSON for msg_type."},
    "media": MEDIA_SOURCE,
    "video_cover": {**MEDIA_SOURCE, "description": "Cover image source for a video sent via media."},
    "attachment_keys": {**STRINGS, "description": "Feishu file keys for a post's attachment area."},
    "reply_in_thread": {**BOOLEAN, "description": "With reply_to, request a reply in the target thread."},
    "dry_run": {**BOOLEAN, "description": "Preview the bound request without uploads, delivery or outbox writes."},
}


def spec(roles, description, required, **props):
    return (
        roles.split(),
        {
            "description": description,
            "inputSchema": {
                "type": "object",
                "properties": {"project": STRING, **props},
                "required": ["project", *required.split()],
                "additionalProperties": False,
            },
        },
    )


def decision_spec(*, has_wiki=False, has_tree_skill=False):
    props = dict(ACTION["properties"])
    if has_tree_skill:
        props["parent_path"] = {
            **STRINGS, "minItems": 1, "maxItems": task_tree.MAX_DEPTH,
            "description": "For create only, use exact ancestor titles from root to parent in place of "
                           "parent_id or parent_ref. Omit the new task. Missing ancestors initialize "
                           "without claiming messages. Existing ancestors are reused.",
        }
    if has_wiki:
        props["wiki_refs"] = {**STRINGS, "maxItems": 12, "uniqueItems": True,
                              "description": "IDs of pages in the pinned Wiki used as evidence."}
        props["basis"] = {**STRING, "description": "Briefly explain the decision and any missing facts."}
    return spec(
        "dispatcher",
        "Atomically commit a complete batch decision. Each action uses local ref, kind, body, sources. "
        "Never add a context_only member as a new source. "
        "Use original for a whole message, extract for exact non-overlapping text, or rewrite only to split "
        "a shared instruction. Give each output the same local group and exact original plus its own text. "
        "For create supply a title and at most one parent selector. For follow supply task_id and version. "
        "On rerun, reuse an existing event with event_id or correct it using target task_id/version and original event_id. "
        "To move an entire event into a new child on rerun, use one create with parent_id, supersedes "
        "and all original source IDs exactly once. It inherits the existing ranges and rewrites. "
        "Each member must declare its linked refs or a nonempty noop reason.",
        "run_id key actions dispositions",
        run_id=STRING,
        key=STRING,
        actions={"type": "array", "items": dict(ACTION, properties=props)},
        dispositions={"type": "array", "items": DISPOSITION},
    )


def send_spec(role, description, required):
    roles, tool = spec(role, description, required, **SEND_FIELDS)
    if role == "developer":
        schema = tool["inputSchema"]
        schema["properties"].update(
            reply_to={"type": ["integer", "string"], "description":
                      "Use the integer events[].messages[].seq from task_detail. Daisy selects the "
                      "source bot, chat, reply mode and sender mention. String IDs are legacy."},
            notify={**STRINGS, "description": "Extra people explicitly requested, by exact chat display name."},
            key={**STRING, "description": "Optional for integer replies. Reuse for retries."},
        )
        # Some clients render only the fields inside a union. Keep every developer
        # input visible, including the nested media fields. send() and the gateway
        # still validate each combination before it can be delivered.
        for name in ("media", "video_cover"):
            source = schema["properties"][name].copy()
            del source["oneOf"]
            source["description"] = (
                ("Video cover. " if name == "video_cover" else "") +
                "Choose exactly one source: key, url, or data_base64 with filename."
            )
            schema["properties"][name] = source
    else:
        tool["inputSchema"]["oneOf"] = [
            {"required": ["text"]},
            {"required": ["msg_type", "content"]},
            {"required": ["msg_type", "media"]},
        ]
    return roles, tool


TOOLS = {
    "queue_list": spec(
        "daemon",
        "List eligible candidates in the specified project and queue.",
        "",
        queue=STRING,
        entries=ENTRIES,
    ),
    "queue_claim": spec(
        "daemon",
        "Claim the candidate selected by the caller; starts a bounded lease.",
        "run_id owner",
        run_id=STRING,
        owner=STRING,
        entries=ENTRIES,
        product=STRING,
        skill_version=STRING,
    ),
    "queue_attempt": spec(
        "daemon",
        "Record safe metadata for the current leased runtime attempt. "
        "Do not send raw host output, credentials or exception text.",
        "run_id lease_token phase",
        run_id=STRING,
        lease_token=STRING,
        phase=STRING,
        product=STRING,
        skill_version=STRING,
        session_id=STRING,
        outcome=STRING,
        exit_code=INTEGER,
    ),
    "queue_renew": spec(
        "daemon",
        "Renew your current lease.",
        "run_id lease_token",
        run_id=STRING,
        lease_token=STRING,
    ),
    "queue_release": spec(
        "daemon",
        "Release for retry or mark terminal failure.",
        "run_id lease_token",
        run_id=STRING,
        lease_token=STRING,
        error=STRING,
        terminal=BOOLEAN,
    ),
    "queue_finish": spec(
        "daemon",
        "Confirm the queue item after durable business commit.",
        "run_id lease_token",
        run_id=STRING,
        lease_token=STRING,
    ),
    "dispatch_result": spec(
        "daemon dispatcher",
        "Read durable business receipt or null and queue state.",
        "run_id",
        run_id=STRING,
    ),
    "batch_context": spec(
        "dispatcher",
        "Read all frozen members page by page before deciding. "
        "A context_only member is a verified task send. Archived sends may omit old task IDs. Use noop and "
        "cite only new messages. Direct replies to registered sends include reply_to_task_id.",
        "batch_id",
        batch_id=STRING,
        offset=INTEGER,
        limit=INTEGER,
    ),
    "run_context": spec(
        "dispatcher",
        "Read invocation, pinned represented user and receiving bot when configured, operator request and previous receipt.",
        "run_id",
        run_id=STRING,
    ),
    "project_context": spec(
        "dispatcher",
        "Read project knowledge, optional pinned tree_skill and branches, Wiki and initial candidates.",
        "",
    ),
    "wiki_lookup": spec(
        "dispatcher",
        "Search this run's pinned Wiki by term or alias (query), read a page (node_id), "
        "or page through its directory. Follow next_offset when needed.",
        "", query=STRING, node_id=STRING, offset=INTEGER,
    ),
    "task_candidates": spec(
        "dispatcher",
        "Search by title or effective event text. Direct replies and the current topic rank first. "
        "Follow next_offset. At most 20.",
        "", query=STRING, limit=INTEGER, offset=INTEGER,
    ),
    "task_tree": spec(
        "dispatcher", "Read tasks, hierarchy and optimistic concurrency versions.", ""
    ),
    "task_detail": spec(
        "dispatcher",
        "Read task and source IDs. For Wiki runs use only context_sources for message_context. Optional limit returns the last 1–50 events.",
        "task_id",
        task_id=STRING, limit=INTEGER,
    ),
    "message_context": spec(
        "dispatcher",
        "Read a visible message and earlier same-topic history, including context_only sends "
        "and any reply_to_task_id. For Wiki runs use context_sources or context_links, not arbitrary task sources.",
        "message_id",
        message_id=STRING,
        before_seq=INTEGER,
    ),
    "topic_history": spec(
        "dispatcher",
        "Request platform history for this sealed topic up to the originally observed cutoff.",
        "batch_id",
        batch_id=STRING,
        page_token=STRING,
    ),
    "apply_decision": decision_spec(),
    "send_message": send_spec(
        "sender",
        "Send, reply or preview a Feishu message using a project binding. "
        "Supply task_id to register delivery to a task. Reuse key on retry.",
        "key",
    ),
}


# Developer tools retain the shared task_detail name while exposing a distinct
# live task view and cursor. Dispatcher reads remain batch- and lease-scoped.
PAGE = {"cursor": STRING, "limit": INTEGER}
SOURCE = {"source_agent": STRING, "session_id": STRING, "daisy_session_id": STRING}
EVIDENCE = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"kind": STRING, "ref": STRING, "label": STRING},
        "required": ["kind", "ref"],
        "additionalProperties": False,
    },
}
DEVELOPER_TOOLS = {
    "search_tasks": spec(
        "developer", "Find project tasks by title or by native source agent and session.", "",
        query=STRING, source_agent=STRING, session_id=STRING, **PAGE,
    ),
    "task_detail": spec(
        "developer", "Read current task events. Dispatch messages show task-specific text. "
        "Check source_type before quoting and use events[].messages[].seq to reply to the original message.",
        "task_id", task_id=STRING,
        include_original={**BOOLEAN, "description": "Include full dispatch sources as messages[].original_text."},
        include_history={**BOOLEAN, "description": "Also show replaced events, marked with superseded_by."},
        **PAGE,
    ),
    "attach_task_source": spec(
        "developer", "Attach a native source_agent and session_id or reuse their "
        "previously registered daisy_session_id for this task.",
        "task_id request_key", task_id=STRING, request_key=STRING, **SOURCE,
    ),
    "append_task_event": spec(
        "developer", "Append a sourced task event. Provide source_agent and session_id "
        "or their daisy_session_id. Changing status requires expected_version.",
        "task_id kind body request_key", task_id=STRING, kind=STRING, body=STRING,
        evidence=EVIDENCE, status=STRING, expected_version=INTEGER, request_key=STRING, **SOURCE,
    ),
    "create_subtask": spec(
        "developer", "Create a child under the explicit parent. Provide source_agent and "
        "session_id or their daisy_session_id. Reuse the request key for retries.",
        "parent_id title goal acceptance request_key", parent_id=STRING, title=STRING,
        goal=STRING, acceptance=STRING, expected_parent_version=INTEGER, request_key=STRING, **SOURCE,
    ),
    "send_message": send_spec(
        "developer",
        "Preview a task reply with project, task_id, numeric reply_to, text and dry_run=true. "
        "For numeric replies omit routing and open IDs. Only add notify for requested extra people. "
        "Choose text, msg_type with media, or (for new or legacy sends only) msg_type with content. "
        "New messages and legacy sends require key. For local files use prepare_delivery and "
        "commit_delivery together. If unavailable, stop before sending. Never retry incomplete arguments.",
        "task_id",
    ),
}
# Advertise only scoped ledger reads as read-only. A read receipt for
# batch_context never marks a task, changes a lease or makes a decision.
for tool_name in ("run_context", "project_context", "batch_context", "task_tree", "task_detail",
                  "message_context", "wiki_lookup", "task_candidates", "dispatch_result"):
    TOOLS[tool_name][1]["annotations"] = {
        "readOnlyHint": True, "idempotentHint": True, "openWorldHint": False,
    }

for tool_name, (_, definition) in DEVELOPER_TOOLS.items():
    definition["annotations"] = {
        "readOnlyHint": tool_name in {"search_tasks", "task_detail"},
        "idempotentHint": True,
        "openWorldHint": tool_name == "send_message",
    }

DEVELOPER_TOOLS.update(delivery_tools(spec))


def tools_for(role):
    if role in workspaces.AGENTS:
        return workspaces.tools_for(role)
    if role == "developer":
        return DEVELOPER_TOOLS
    return {n: tool for n, tool in TOOLS.items() if n not in {"wiki_lookup", "task_candidates"}}


def authorized_tools(auth):
    role = auth["role"]
    if role == "dispatcher":
        has_wiki = auth.get("has_wiki", False)
        tools = {n: tool for n, tool in TOOLS.items() if n != "task_tree"} if has_wiki else tools_for(role)
        tools["apply_decision"] = decision_spec(has_wiki=has_wiki, has_tree_skill=auth.get("has_tree_skill", False))
        return tools
    if role == "developer" and auth.get("wiki_access"):
        roles, detail = DEVELOPER_TOOLS["task_detail"]
        hint = (" If wiki.status is ready, verify relevant recommendations with wiki_read at "
                "wiki.version before implementation. Use wiki_search if more context is needed.")
        return {
            **DEVELOPER_TOOLS,
            "task_detail": (roles, dict(detail, description=detail["description"] + hint)),
            **workspaces.tools_for(role),
        }
    return tools_for(role)


def verify_args(schema, args):
    if not isinstance(args, dict):
        fail("invalid_input", "tool arguments must be an object")
    missing = [field for field in schema["required"] if field not in args]
    if missing or args.keys() - schema["properties"].keys():
        # Only schema-defined field names are safe to echo, never unexpected keys or values.
        message = "Missing required arguments: " + ", ".join(missing) if missing else "Unexpected tool arguments"
        action = "Check tools/list. Stop if you cannot supply all fields or the same error repeats."
        error = Problem("invalid_input", f"{message}. {action}")
        error.details = dict(stage="arguments", reason="invalid_input", missing=missing,
                             action=action, retryable=False)
        raise error
    types = {"string": str, "integer": int, "boolean": bool, "array": list, "object": dict}
    for name, value in args.items():
        kind = schema["properties"][name]["type"]
        choices = kind if isinstance(kind, list) else [kind]
        if not any(type(value) is types[option] for option in choices):
            fail("invalid_input", f"{name}: expected {kind}")


class Application:
    def __init__(self, config):
        self.config = config
        self.store = Store(
            config["db"], config["projects"], config.get("lease_seconds", 90)
        )
        try:
            from daisy_lark.gateway import member_routes
        except ImportError:
            routes = {}
        else:
            routes = member_routes()
        self.sender_names = SenderNames(self.store, routes)
        self.deliveries = Deliveries(self)
        self.tokens = config["tokens"]
        if any(
            not t
            or not isinstance(v, dict)
            or not set(v["projects"]) <= config["projects"].keys()
            or v["role"] not in {"human", "daemon", "ingress", "sender", "developer", *workspaces.AGENTS}
            or (
                v["role"] == "developer"
                and (
                    not isinstance(v["projects"], list)
                    or not v["projects"]
                    or not isinstance(v.get("actor"), str)
                    or not v["actor"].strip()
                )
            )
            for t, v in self.tokens.items()
        ):
            raise ValueError("invalid credentials configuration")
        self.workspaces = workspaces.Workspaces(config["projects"], self.tokens)
        self.workspaces.connect_dispatch(self.store)
        self.sessions = None
        if config.get("task_sessions"):
            from .sessions.service import TaskSessions

            self.sessions = TaskSessions(self.store, config["task_sessions"])

    def auth(self, token):
        if not token:
            fail("unauthorized", "bearer token required", 401)
        for key, specification in self.tokens.items():
            if hmac.compare_digest(key.encode(), token.encode()):
                return dict(
                    specification, actor=specification.get("actor") or digest(key)[:16]
                )
        sess = self.store.find_session(token)
        if not sess:
            fail("unauthorized", "unknown or expired credential", 401)
        return {
            "role": "dispatcher",
            "actor": "dispatcher",
            "projects": [sess["project"]],
            "has_wiki": bool(sess["has_wiki"]),
            "has_tree_skill": bool(sess["has_tree_skill"]),
        }

    @staticmethod
    def project(auth, project):
        if project not in auth["projects"]:
            fail("forbidden", "project is outside authorization", 403)

    def gateway_call(self, name, args):
        try:
            from daisy_lark import gateway
        except ImportError:
            fail("integration_unavailable", "platform transport not installed", 503)
        try:
            return getattr(gateway, name)(**args)
        except gateway.LarkError as exc:
            error = Problem("platform_error", str(exc), exc.status)
            error.details = exc.details
            raise error from exc

    def send(self, project, actor, a):
        task_id = need(a["task_id"], "task_id") if "task_id" in a else None
        if type(a.get("reply_to")) is int:
            from .developer import reply_target

            if a.keys() & {"binding_chat_id", "binding_identity", "reply_in_thread", "mention_open_ids", "content"}:
                fail("invalid_input", "Use text or media with a message seq. Daisy selects routing and mentions")
            target = reply_target(self.store, project, task_id, a["reply_to"])
            target["notify"] = a.get("notify", [])
            if "key" not in a:
                intent = {k: v for k, v in a.items() if k != "dry_run"}
                a = dict(a, key="reply-" + digest(packed([actor, intent])))
        else:
            if "notify" in a:
                fail("invalid_input", "notify requires a numeric reply_to from task_detail")
            target = self.store.send_args(
                project, a.get("binding_chat_id"), a.get("reply_to"),
                a.get("binding_identity"), task_id=task_id,
            )
            target["reply_in_thread"] = a.get("reply_in_thread", False)
        return self.gateway_call(
            "send",
            dict(
                db_path=self.store.path,
                project_id=project,
                actor=actor,
                key=need(a.get("key"), "key"),
                text=need(a["text"], "text") if "text" in a else None,
                task_id=task_id,
                markdown=a.get("markdown", False),
                mention_open_ids=a.get("mention_open_ids"),
                msg_type=a.get("msg_type"),
                content=a.get("content"),
                media=a.get("media"),
                video_cover=a.get("video_cover"),
                attachment_keys=a.get("attachment_keys"),
                dry_run=a.get("dry_run", False),
                **target,
            ),
        )

    def call(self, auth, token, name, args):
        tool = authorized_tools(auth).get(name) if isinstance(name, str) else None
        if not tool or auth["role"] not in tool[0]:
            fail("forbidden", "tool unavailable for this role", 403)
        verify_args(tool[1]["inputSchema"], args)
        if name == "wiki_libraries":
            return dict(libraries=[
                dict(project=p, library=self.workspaces.stores[p].library)
                for p in auth["projects"] if self.workspaces.grants(auth, p)
            ])
        project = args["project"]
        self.project(auth, project)
        if auth["role"] in workspaces.AGENTS or (auth["role"] == "developer" and name.startswith("wiki_")):
            payload = {k: v for k, v in args.items() if k != "project"}
            return self.workspaces.invoke(auth, project, name.removeprefix("wiki_"), payload, web=False)
        if name in ("prepare_delivery", "commit_delivery"):
            return self.deliveries.call(auth["actor"], token, name, args)
        if name == "send_message":
            return self.send(project, auth["actor"], args)
        if auth["role"] == "developer":
            from . import developer
            wiki = self.workspaces.developer_store(auth, project) if name == "task_detail" else None
            return developer.call(self.store, name, args, auth["actor"], wiki=wiki)
        if auth["role"] == "daemon":
            return self.store.queue(name, args, auth["actor"])
        if name == "topic_history":
            if not self.config.get("platform_history", True):
                fail("integration_unavailable", "platform history disabled", 403)
            data = self.store.topic_args(project, token, args["batch_id"])
            return self.gateway_call(
                "history", dict(**data, page_token=args.get("page_token"))
            )
        if name == "apply_decision":
            fields = tool[1]["inputSchema"]["properties"]["actions"]["items"]["properties"]
            if any(isinstance(a, dict) and a.keys() - fields.keys() for a in args["actions"]):
                fail("invalid_input", "unexpected action fields for this run, check tools/list")
            return self.store.apply_decision(args, token)
        return self.store.read_session(name, args, token)

    def api(self, method, parts, auth, a):
        if parts == ["events"] and method == "POST" and auth["role"] == "ingress":
            return self.store.ingest(a, auth["projects"], on_sender=self.sender_names.observe)
        if auth["role"] != "human":
            fail("forbidden", "human credential required", 403)
        if method == "GET" and parts == ["projects"]:
            return {
                "projects": [
                    {"id": p, "title": self.config["projects"][p].get("title", p),
                     **self.workspaces.project_info(auth, p)}
                    for p in auth["projects"]
                ]
            }
        if len(parts) < 3 or parts[0] != "projects":
            fail("not_found", "unknown API path", 404)
        project, resource = parts[1:3]
        self.project(auth, project)
        permissions = auth.get(
            "permissions", ["read", "notes", "reruns", "corrections", "retries"]
        )
        if method == "POST" and resource == "sessions" and len(parts) == 4 and self.sessions:
            return self.sessions.call(project, auth, parts[3], a)
        if method == "POST" and resource == "wiki" and len(parts) == 4:
            return self.workspaces.invoke(auth, project, parts[3], a, web=True)
        if method == "POST" and len(parts) == 3:
            if resource not in permissions:
                fail("forbidden", "operation not permitted", 403)
            if resource == "dispatcher":
                return dict(self.store.dispatcher(project, a), can_write=True)
            if resource == "send":
                return self.send(project, auth["actor"], a)
            return self.store.human_write(resource, project, a, auth["actor"])
        if method != "GET" or "read" not in permissions:
            fail("forbidden", "read permission required", 403)

        def visible_dispatcher(status):
            status["can_write"] = "dispatcher" in permissions
            if not status["can_write"]:
                status.pop("entries")
                status.pop("runtime")
            return status

        if resource == "runs" and len(parts) in (5, 6, 7) and parts[4] == "wiki":
            node = parts[5] if len(parts) > 5 and parts[5] != "$directory" else None
            if len(parts) == 7 and (len(parts[6]) > 10 or not parts[6].isdecimal()):
                fail("invalid_input", "invalid Wiki page offset")
            offset = int(parts[6]) if len(parts) == 7 else 0
            return self.workspaces.historical(auth, project, parts[3], node, offset)
        if len(parts) == 3 and resource == "dispatcher":
            return visible_dispatcher(self.store.dispatcher(project))
        if len(parts) == 3 and resource == "snapshot":
            data = self.workspaces.project_snapshot(auth, project, include_dispatcher=True)
            data["dispatcher"] = visible_dispatcher(data["dispatcher"])
            if self.sessions and self.sessions.available(project, auth):
                data["session_counts"] = self.sessions.counts(project)
            return dict(data, permissions=permissions)
        if len(parts) == 3 and resource == "display-names":
            with self.store.connection() as db:
                return {"entries": self.store.display_name_entries(db, project)}
        data = self.workspaces.project_snapshot(auth, project)
        if resource not in {"tasks", "messages", "batches", "runs", "events", "notes"}:
            fail("not_found", "unknown resource", 404)
        if len(parts) == 3:
            return {resource: data[resource]}
        if len(parts) == 4:
            oid = parts[3]
            for item in data[resource]:
                if item["id"] == oid:
                    if resource in {"tasks", "events"}:
                        from .developer import fragment_index, source_message

                        # A replacement can belong to a different task.
                        replaced = {e["supersedes"]: e["id"] for e in data["events"] if e["supersedes"]}
                        selected = [item] if resource == "events" else [
                            e for e in data["events"] if e["task_id"] == oid and e["id"] not in replaced
                        ]
                        events = {e["id"]: dict(e, sources=[], evidence=e.get("evidence", []))
                                  for e in selected}
                        messages = {m["id"]: m for m in data["messages"]}
                        fragments = fragment_index(p for p in data["fragments"] if p["event_id"] in events)
                        for source in data["sources"]:
                            event = events.get(source["event_id"])
                            if event is None:
                                continue
                            mid = source["message_id"]
                            event["sources"].append(mid)
                            parts = fragments.get((event["id"], mid))
                            if event["origin"] == "dispatch" or parts:
                                event.setdefault("messages", []).append(source_message(messages[mid], parts))
                        if resource == "events":
                            return dict(events[oid], superseded_by=replaced.get(oid))
                        return dict(item, events=list(events.values()))
                    return item
        fail("not_found", "resource not found", 404)


def accepts_gzip(encodings):
    for item in encodings.split(","):
        match = re.fullmatch(
            r"gzip(?:\s*;\s*q\s*=\s*(0(?:\.\d{0,3})?|1(?:\.0{0,3})?))?", item.strip(), re.I
        )
        if match:
            return match[1] is None or float(match[1]) > 0
    return False


class Handler(BaseHTTPRequestHandler):
    server_version = "Daisy/2"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Do not log paths, bearer tokens, operator text or platform payloads.
        pass

    def reply(self, status, body=None, ctype="application/json; charset=utf-8", *, compress=False):
        if body is None:
            raw = b""
        elif isinstance(body, bytes):
            raw = body
        else:
            raw = packed(body).encode()
        use_gzip = compress and len(raw) >= 4096 and accepts_gzip(
            ",".join(self.headers.get_all("Accept-Encoding", []))
        )
        if use_gzip:
            raw = gzip.compress(raw, compresslevel=1)
        self.send_response(status)
        if compress:
            self.send_header("Vary", "Accept-Encoding")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        if self.command == "PUT":
            self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def mcp(self, auth, token, req):
        if req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str):
            return self.reply(
                400,
                {
                    "jsonrpc": "2.0",
                    "id": req.get("id"),
                    "error": {"code": -32600, "message": "invalid request"},
                },
            )
        method = req["method"]
        if "id" not in req:
            return self.reply(202)
        params = req.get("params", {})
        if not isinstance(params, dict):
            return self.rpc_error(req, -32602, "invalid parameters")
        try:
            modern = protocol.checked_modern_request(self.headers, method, params)
        except protocol.RPCError as exc:
            return self.rpc_error(req, exc.code, str(exc), exc.status, exc.data)
        if method == "server/discover" and modern:
            result = {
                "supportedVersions": protocol.VERSIONS,
                "capabilities": protocol.capabilities(auth["role"], True),
            }
        elif method == "initialize" and not modern:
            v = params.get("protocolVersion")
            result = {
                "protocolVersion": v if v in protocol.LEGACY else "2025-06-18",
                "capabilities": protocol.capabilities(auth["role"], False),
                "serverInfo": protocol.SERVER_INFO,
            }
        elif method in {"resources/list", "resources/templates/list", "resources/read", "skills/list", "skills/get"}:
            try:
                result = protocol.resource_request(self.server.app, auth, token, method, params, modern)
            except protocol.RPCError as exc:
                return self.rpc_error(req, exc.code, str(exc), exc.status, exc.data)
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {
                "tools": [
                    dict(name=n, **tool)
                    for n, (roles, tool) in authorized_tools(auth).items()
                    if auth["role"] in roles
                    and (n != "topic_history" or self.server.app.config.get("platform_history", True))
                ]
            }
        elif method == "tools/call":
            try:
                out = self.server.app.call(
                    auth, token, params.get("name"), params.get("arguments", {})
                )
                error = params.get("name") in (
                    "send_message", "prepare_delivery", "commit_delivery",
                ) and "error" in out
            except Problem as ex:
                detail = {"code": ex.code, "message": str(ex)}
                if getattr(ex, "details", None):
                    detail["details"] = ex.details
                out = {"error": detail}
                error = True
            content = []
            if not error and params.get("name") in ("wiki_image", "wiki_packet") and "data" in out:
                # Present the actual image to a multimodal client. Avoid a second
                # base64 copy in textual context or in the structured metadata.
                path = params["arguments"]["path"]
                suffix = path.rsplit(".", 1)[1].lower()
                mime = "image/" + ("jpeg" if suffix == "jpg" else suffix)
                content.append(dict(type="image", data=out.pop("data"), mimeType=mime))
                out.update(path=path, mimeType=mime)
            result = {
                "isError": error,
                "structuredContent": out,
                "content": [{"type": "text", "text": packed(out)}, *content],
            }
        else:
            return self.rpc_error(req, -32601, "method not found", 404 if modern else 200)
        if method in ("initialize", "server/discover") and auth["role"] in protocol.INSTRUCTIONS:
            result["instructions"] = protocol.INSTRUCTIONS[auth["role"]]
        if modern:
            result = protocol.modern_result(method, result)
        return self.reply(200, {"jsonrpc": "2.0", "id": req["id"], "result": result})

    def rpc_error(self, req, code, message, status=200, data=None):
        error = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return self.reply(status, {"jsonrpc": "2.0", "id": req.get("id"), "error": error})

    def handle_expect_100(self):
        if self.command == "PUT":
            # Defer the interim response until the ticket is claimed.
            return True
        return super().handle_expect_100()

    def put_attachment(self):
        uploads = self.server.app.deliveries
        uploads.check_enabled()
        from daisy_lark.stream_upload import MAX_FILE_SIZE

        auth = self.headers.get_all("Authorization", [])
        match = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{43})", auth[0]) if len(auth) == 1 else None
        if not match:
            raise issue("authorization", "invalid_ticket", "Provide an upload ticket.", 401)
        lengths = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or "Content-Encoding" in self.headers
                or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,18}", lengths[0])):
            raise issue("upload", "invalid_length", "Provide one known-length regular file.", 400)
        size = int(lengths[0])
        if not 0 < size <= MAX_FILE_SIZE:
            raise issue("upload", "invalid_size", f"File size must be 1 to {MAX_FILE_SIZE} bytes.", 413)
        types = self.headers.get_all("Content-Type", [])
        if len(types) != 1 or types[0].lower() != "application/octet-stream":
            raise issue("upload", "invalid_type", "Send application/octet-stream.", 415)
        if self.headers.get("Expect", "").lower() not in ("", "100-continue"):
            raise issue("upload", "invalid_expect", "Unsupported expectation.", 417)

        def acknowledge():
            if self.headers.get("Expect", "").lower() == "100-continue":
                self.send_response_only(100)
                self.end_headers()

        if not uploads.capacity.acquire(blocking=False):
            raise issue("upload", "busy", "Wait and retry this upload.", 429, retryable=True)
        try:
            self.connection.settimeout(30)
            response = uploads.upload(match[1], self.rfile, size, acknowledge)
        finally:
            uploads.capacity.release()
        return self.reply(200, response)

    def serve(self):
        app = self.server.app
        path = unquote(urlsplit(self.path).path)
        origin = self.headers.get("Origin")
        if origin:
            allowed = app.config.get("origins", [])
            parsed = urlsplit(origin)
            loopback = (
                parsed.scheme in {"http", "https"}
                and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
                and parsed.netloc == self.headers.get("Host")
            )
            if origin not in allowed and not loopback:
                fail("forbidden", "untrusted origin", 403)
        if self.command == "PUT":
            # A rejected body must never be treated as a subsequent request.
            self.close_connection = True
            if self.path != "/delivery/upload":
                fail("not_found", "resource not found", 404)
            return self.put_attachment()
        if self.command == "GET" and path == "/healthz":
            return self.reply(200, {"status": "ok"})
        if path != "/mcp" and not path.startswith("/api/"):
            if self.command == "GET":
                try:
                    from daisy_ui.assets import asset
                except ImportError:
                    fail("not_found", "UI unavailable", 404)
                found = asset(path)
                if found:
                    ctype, body = found
                    return self.reply(200, body, ctype)
            fail("not_found", "resource not found", 404)
        if path.startswith("/api/runner/") and app.sessions and app.sessions.runners.keys:
            return self.runner_request(app.sessions.runners, path)
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        auth = app.auth(token if scheme.lower() == "bearer" else "")
        if path == "/mcp" and self.command != "POST":
            return self.reply(405, {"error": {"code": "method_not_allowed"}})
        req = {}
        if self.command == "POST":
            if self.headers.get_content_type() != "application/json":
                fail("invalid_input", "expected application/json", 415)
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                fail("invalid_input", "invalid content length")
            if not 0 < size <= 8 * 1024 * 1024:
                fail("invalid_input", "invalid JSON body length", 413)
            try:
                req = json.loads(self.rfile.read(size))
            except (UnicodeError, ValueError):
                fail("invalid_input", "invalid JSON")
            if not isinstance(req, dict):
                fail("invalid_input", "expected JSON object")
        if path == "/mcp":
            return self.mcp(auth, token, req)
        parts = path[5:].strip("/").split("/")
        result = app.api(self.command, parts, auth, req)
        if len(parts) == 4 and parts[2:] == ["sessions", "watch"] and self.command == "POST":
            return self.stream_turn(result)
        snapshot = self.command == "GET" and len(parts) == 3 and parts[2] == "snapshot"
        return self.reply(200, result, compress=snapshot)

    def runner_request(self, runners, path):
        self.close_connection = True
        if self.headers.get("Origin") or self.path != path:
            fail("forbidden", "Device clients only.", 403)
        device = runners.authenticate(self.headers)
        self.connection.settimeout(30)
        if self.command == "GET" and path == "/api/runner/events":
            return runners.listen(device, self.stream_runner)
        if self.command != "POST" or path not in ("/api/runner/claim", "/api/runner/report"):
            fail("not_found", "Unknown device operation.", 404)
        lengths = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or self.headers.get_content_type() != "application/json"
                or len(lengths) != 1 or not re.fullmatch("[0-9]{1,7}", lengths[0])
                or not 0 < int(lengths[0]) <= 2 * 1024 * 1024):
            fail("invalid_input", "Expected a bounded JSON event.", 400)
        data = json.loads(self.rfile.read(int(lengths[0])))
        if not isinstance(data, dict):
            fail("invalid_input", "Expected an object.")
        return self.reply(200, runners.accept(device, path.rsplit("/", 1)[-1], data))

    def stream_runner(self, events):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            for event in events:
                self.wfile.write(event)
                self.wfile.flush()
        except OSError:
            pass

    def stream_turn(self, events):
        # Disconnecting ends only this subscription. A new one starts with the full active reply.
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.connection.settimeout(15)
        try:
            for event in events:
                self.wfile.write((packed(event) + "\n").encode())
                self.wfile.flush()
        except OSError:
            pass

    def handle_method(self):
        try:
            self.serve()
        except Problem as ex:
            error = dict(code=ex.code, message=str(ex))
            if getattr(ex, "details", None):
                error["details"] = ex.details
            self.reply(ex.status, {"error": error})
        except (TypeError, ValueError, OverflowError, sqlite3.IntegrityError):
            self.reply(
                400,
                {
                    "error": {
                        "code": "invalid_input",
                        "message": "invalid input or conflicting record",
                    }
                },
            )
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            logging.exception("service request failed")
            self.reply(
                500,
                {
                    "error": {
                        "code": "internal_error",
                        "message": "request could not be completed",
                    }
                },
            )

    do_GET = do_POST = do_DELETE = do_PUT = handle_method


class HTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_close(self):
        super().server_close()
        if getattr(self, "app", None) and self.app.sessions:
            self.app.sessions.close()


def server(config):
    app = Application(config)
    http = HTTPServer(
        (config.get("host", "127.0.0.1"), int(config.get("port", 8090))), Handler
    )
    http.app = app
    return http


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    with Path(args.config).open(encoding="utf-8") as f:
        config = json.load(f)
    with server(config) as http:
        http.serve_forever()


if __name__ == "__main__":
    main()
