# Daisy setup and operations guide

[简体中文](../README.md) · [English](../README.en.md)

Run the commands below from the repository root unless a section says otherwise.

Daisy receives Feishu events, seals pending messages into batches and maintains the project task ledger in SQLite. People review the ledger in the WebUI. A separately deployed daemon claims work through remote MCP and starts the configured native dispatcher product. The service itself runs on Python 3.11+ with the standard library and has no model dependency.

## Components and contracts

| Component | Owns | Handoff |
| --- | --- | --- |
| `daisy_lark` and event ingress | CLI push subscription, durable input spool, trusted chat/identity binding, frozen batch membership, explicit send and on-demand history | A valid structured mention seals pending same-topic messages and creates the first processing request in one service transaction. |
| `daisy_v2.store` | Project tasks and versions, append-only events, source links, per-message outcomes and durable business receipts | A submission with a valid lease, matching task versions and complete source coverage commits atomically. |
| Message queue | Request, predecessor, current lease, attempts and queue state | The daemon picks a candidate. The service grants one current lease. Confirmation requires the durable receipt. |
| `daisy_v2.server` | Authenticated HTTP MCP and human HTTP API | Separate principals for ingress, daemon, bounded dispatcher sessions, human actions and optional sending. |
| `daisy_ui` | Task tree, linked sources, run history, annotations, corrections and reruns | Corrections append to the ledger. Reruns keep the original batch and create another request. |
| `daisy_agent.daemon` | Polling the designated project queue, local capacity, renewals, retries and confirmation | If a process dies after committing, the next owner reads the receipt and completes the queue item. |
| Native adapters | Start the chosen native product with a scoped workspace, skill and remote tools | Cursor CLI uses its own account. Pi uses its pinned SDK and a private agent profile. The product owns its model/tool loop. |
| Dispatcher skill and project knowledge | Common processing procedure and independently supplied versioned business rules | The agent reads the full batch and checks the task tree or [pinned Wiki and candidates](project-wiki.md#dispatch-with-an-adopted-edition). It submits source-backed actions or a reason for each no-op. |

The historical exporter and isolated reference store in `tools/` support offline verification. Live service requests run through `daisy_v2/`.

## Start a service

Run from this checkout. Use private directories outside Git for all configuration, input and output. This example creates an instance bound solely to a fictitious identity. Substitute your own authorized binding for a live installation.

```bash
umask 077
mkdir -p "$HOME/daisy-state"
python3 deployment/init_instance.py "$HOME/daisy-state/example" \
  --project sample --identity sample-bot --chat sample-chat --mention sample-bot
python3 -m daisy_v2.server --config "$HOME/daisy-state/example/config.json"
```

Open the configured loopback address (default port 8090). Sign into the WebUI with the private `human.token` generated in the new instance. `GET /healthz` checks the listener. MCP uses `POST /mcp` with a bearer. Use SSH forwarding or an authenticated TLS reverse proxy for a second machine. Keep the database on local persistent storage. For an online backup use SQLite's backup operation, which includes committed WAL data.

### Read tasks and trace messages

The WebUI opens on **任务**. Choose a task in the project tree to read its event history, goal, acceptance criteria, notes and linked sessions. **复制提示词** copies a project-qualified read-only handoff prompt. The reader follows the latest ledger, with no separate task status workflow.

Each branch shows its most recent update, including changes to the parent itself, descendants, notes, session links and event reassignments. Select a parent to show just its immediate children. A deep path folds into one row. Select a name to return to that level, or expand the path temporarily to see the other branches.

**消息** lists the project's recorded originals, including messages without a task. Filter by source and topic, or press Ctrl+K (Command+K on macOS) to search tasks, speakers and originals. A source uses the recorded identity and chat ID. Open a linked task from a message or expand **查看原文** on a task entry to trace it back to the conversation.

Events and messages run from oldest to newest. Originals use their message time even if registered later. The reader opens at the bottom and follows updates until you scroll up. Use **查看更早的消息** above the first 100 recent messages to reveal earlier items from the same snapshot.

Drag the short divider to resize either view, or focus it and use the arrow keys. Double-click or press Enter to reset it. **更多工具 → 黑夜模式** switches to a black background. The browser remembers the theme and each view’s split independently.

Use **更多工具 → 复核与调试** for the replay cursor, historical task tree, corrections and dispatcher controls. **返回工作台** restores the reading position. The two views use the same API, project, grants and refresh schedule.

## Upgrade the task ledger to V3

New instances start with SQLite schema version 3. For an existing unversioned ledger, finish active runs, pause writers and stop the old service. Make a consistent SQLite backup, verify it with `PRAGMA integrity_check` and archive it with its checksum and service revision. Keep the original database intact. Run the offline converter on the backup in a private directory.

```bash
python3 -m daisy_v2.migrate_events /private/backup.sqlite3 /private/new-ledger.sqlite3
```

The converter checks event attribution, receipt coverage, source links, task history and the reconstructed content before publishing a separate file. It refuses an existing destination, an active lease or a previously migrated source. After an interruption, preserve the backup and retry with an unused output path.

Start the new service on the verified V3 file. Check reads and permissions before resuming writes. Keep old binaries away from the new ledger, including during recovery drills. Before resuming writes, recovery can use the old service with its own ledger. After writes resume, preserve the V3 ledger and recover with a compatible version.

### Dispatching a message to tasks

Identify each independent change in the current batch before choosing a task. A reference to an earlier plan does not change the task that produced it. Combine confirmations of one result in a single action with multiple sources. When a change remains unclear, record the reason in that member's `noop`.

Each action in `apply_decision` takes a `sources` array. Choose the first applicable form for each piece of evidence.

| Form | Example source | When to use it |
| --- | --- | --- |
| Whole message | `{"message_id":"m1","mode":"original"}` | The whole message belongs to this change. A plain message ID also works. |
| Exact excerpt | `{"message_id":"m2","mode":"extract","text":"A submits today"}` | The message says “A submits today, B checks tomorrow”. B's action takes “B checks tomorrow”. |
| Minimal rewrite | `{"message_id":"m3","mode":"rewrite","original":"A and B are due Friday","text":"A is due Friday","group":"due"}` | The instruction explicitly affects both tasks, but extracting separate phrases loses meaning. In B's action use the same original and group with “B is due Friday”. |

For repeated text, supply `start` as the zero-based Unicode code point offset of the excerpt or shared original. Each member's disposition lists all action refs that used it, once each. The service verifies exact matches and checks the resulting active ranges in the same transaction as the task changes. Only outputs of one rewrite group may share a range. Use distinct targets and submit all outputs together, including any exact excerpt within the group. If all outputs are exact excerpts, submit them separately with `extract`. Use `reuse` with the original event ID and unique source IDs to preserve existing fragments on a rerun. Work evidence can cite the same messages independently.

On a rerun, move a misplaced request into a new child with one `create` action. Read the active event and its sources from the parent's `task_detail`. For example, if the event links a checklist and an instruction, submit both together in the decision.

```json
{
  "actions": [
    {"ref": "check", "kind": "create", "parent_id": "release", "supersedes": "event_1",
     "title": "Check broken links", "body": "Report findings for each link.", "sources": ["m1", "m2"]}
  ],
  "dispositions": [
    {"message_id": "m1", "actions": ["check"]},
    {"message_id": "m2", "actions": ["check"]}
  ]
}
```

`supersedes` must identify an active dispatch event from this batch on `parent_id`. Supply its complete set of message IDs once each. The child inherits the event's exact ranges and shared rewrite groups. The original remains in the parent's history. Use `correct` with a task ID and version for an existing destination.

The workbench's **拆分改写** view groups derived outputs with their original passage, targets and correction history. The service compares the outputs to the passage to identify actual rewrites. Simple excerpts stay out of the review list. Inspect conditions, negations and uncertainty when reviewing a split. Text matching alone cannot establish whether a split preserved the meaning.

### Organizing tasks with a project tree skill

Optionally set `tree_skill` on a project to the absolute path of a private, trusted UTF-8 Markdown file (1–32768 bytes). A skill describes how to recognize deliverables, group them and name their parents. Keep factual definitions in the Wiki and requests in the source messages. A project can use either feature independently. For example, a publisher could group each issue under its acceptance month and keep reusable illustration tools under their own responsibility.

The core reads the file at startup. The first lease pins its text and SHA-256 to that run. After changing the file, restart the core to apply it to new claims. Retries of an already pinned run keep the same guidance. The leased dispatcher receives `project_context.tree_skill.content` and the current branch outline in `branches`. The run exposes `tree_skill_sha256` for comparison. Store the file and ledger with the same protections as private project data.

A source-backed `create` can select one parent by ID, reference an earlier action, or, when a skill is pinned, request a path of 1–8 distinct ancestor titles. A path runs from the root through the immediate parent. Omit the child's title. For example, an action for a request to check illustration colors can use the following form.

```json
{"kind":"create","ref":"check","title":"Check illustration colors",
 "parent_path":["Publishing","Illustration quality"],
 "body":"Review color consistency across the spread",
 "sources":[{"message_id":"m1","mode":"original"}]}
```

Each segment reuses the exact open sibling title in this project. Resolve closed or ambiguous matches explicitly. The first child initializes any missing ancestors in the same transaction. Each is a regular task with a version and a dispatch event of kind `initialize`. Its `child_task_id` identifies the original trigger even if a later human correction moves the child. Only the actual demand receives message sources, fragments, Wiki evidence and a disposition reference. The receipt lists generated events in `initializations`, apart from `actions`. A rejected decision rolls back the entire path. A no-op creates no tasks.

For periodic review, compare human parent changes to the instructions in effect at the time. This read-only query returns the old and new parent IDs and correction reasons. Bind a single project ID.

```sql
SELECT h.created, h.task_id, h.title, prev.parent_id AS old_parent,
       h.parent_id AS new_parent, c.body AS reason
FROM task_history h
JOIN task_history prev ON prev.project=h.project AND prev.task_id=h.task_id
                      AND prev.version=h.version-1
JOIN event_corrections c ON c.event_id=h.event_id
WHERE h.project=? AND prev.parent_id IS NOT h.parent_id
ORDER BY h.created;
```

Review repeated grouping mistakes with the project owner. Put general grouping rules in the next skill revision and domain corrections in a reviewed Wiki edition. Separate cases where the decision only became clear later. Recheck a fixed input sample from an empty project before adopting a change. Corrections never edit a skill automatically.

### Reading a task timeline

`events` indexes each entry by stable sequence, task, origin, actor, registration time and correction link. The original stays in `messages`. Exact excerpts point to character ranges and only rewritten text needs separate storage. Older V3 entries continue to use whole messages. The workbench shows the task's text at the source message time, labels rewrites and lets the reader inspect the full message. A work record uses its registration time and retains its original kind, session and evidence.

Decision text belongs to `dispatch_actions` and remains private to the dispatcher. Developer MCP `task_detail` returns active events by default. For dispatch events, `messages[].source_type` identifies the displayed text and `body` joins the displayed texts. The numeric message `seq` still refers to the original reply target. Set `include_original` to true for `messages[].original_text` or `include_history` to true to inspect replaced events. Work content comes from `work_records`, an initial subtask goal from its task specification, and manual corrections from `event_corrections`.

## Connect a developer agent

A developer credential identifies one operator and its allowed projects. To create a new instance with two operators, add `--developer workstation-a --developer workstation-b` to the instance builder command above. It writes separate private `developer-workstation-a.token` and `developer-workstation-b.token` files. For an existing instance, provision a new random bearer per operator in its private `tokens` map with `role: developer`, a stable `actor` and the intended `projects`. Activate configuration changes during the service rollout. Existing daemon, dispatcher, human and ingress credentials keep their original scopes.

Register the HTTPS MCP endpoint and a developer credential in the host. The host needs no checkout, local Daisy skill, directory mapping or startup hook. For example, in Codex configuration:

```toml
[mcp_servers.daisy]
url = "https://example.invalid/mcp"
bearer_token_env_var = "DAISY_DEVELOPER_TOKEN"
```

Use the operator's existing authentication method and retain host approval policies. To discover all tools assigned to the role, omit a fixed `enabled_tools` list. An empty list blocks every tool. Review the actual tool list after reconnecting. The service checks the current role and project on each call.

- **Starting on demand.** Paste the workbench's copy prompt into the agent. It asks the host to read `skill://daisy-developer/SKILL.md` from Daisy and open a project-qualified task URI read-only. A resource read provides guidance even when the host lacks native skill activation. No task is attached or updated just by reading it. If an old prompt supplies only an ID and the project is unknown, ask for the project. Searches use the selected project. Keep unrelated conversations independent.
- **Optional installer.** Where the setup package is available, use `python3 -m deployment.install_developer_client --client codex --workspace /path/to/project --url https://example.invalid/mcp` or choose `cursor`. It configures the connection. Adding `--project sample` explicitly selects the legacy local skill and session hook. Review those hooks before enabling them. For migration, first verify the remote prompt in an isolated profile, then retire only the redundant Daisy instructions, local skill and hook. Preserve other integrations and credentials.
- **Upgrading.** Reconnect or start a fresh session to refresh the tool catalog. Read the current workflow on demand. If the host cannot read the resource or lacks a required delivery tool, stop and report the missing prerequisite. Never replace a local-file reply with a partial text reply or an independent platform send.
- **Reading project knowledge.** An [optional library grant](project-wiki.md#developer-reading-at-task-handoff) adds five read-only tools. For requested work, inspect `task_detail.wiki` and consult relevant pages with `wiki_read` at the returned numeric version before implementing changes. The catalog and task output remain unchanged for developers without the grant.
- **Working on a task.** `search_tasks` and `task_detail` read the authorized project. `attach_task_source` records the current host session on the chosen task. `append_task_event` records progress and evidence. `create_subtask` saves a child, its goal and acceptance criteria, creation event and source together. Reuse the same `request_key` and arguments after a transport failure. Include `expected_version` for a status change. A version conflict includes the current task version for a new decision.
- **Handing off.** Pass the returned `daisy://projects/{project}/tasks/{task_id}` to the next operator. The resource and tool expose the same task with its parent, children, recent events, evidence and registered sources. A native conversation ID is stored with its agent name as a task attribute. In the workbench, select a task in the tree to see its full timeline. The sessions tab lists its registered conversations, and the copy button copies the task prompt. Earlier tasks without recorded goals or acceptance criteria return null for those fields.
- **Skill distribution.** Clients implementing the 2026-07-28 MCP protocol can discover `io.modelcontextprotocol/skills` with `server/discover`, fetch the manifest with `skills/list` and `skills/get`, and fetch its listed file using `resources/read`. Check `frontmatter.metadata.version`, size and SHA-256 against the returned bytes before loading. A tools-only client can call `task_detail` directly with the project and task ID. It cannot load the workflow without resource support.

## Open a manual task conversation

See [Manual task conversations](task-sessions.md) for the opt-in device registry, project bindings, sandbox requirements and workbench permissions. A [Docker Runner](runner.md) can connect a separate execution device over HTTPS.

## Run a dispatcher on an agent machine

Give each project its own daemon token and a local registry. The daemon environment needs only the scheduling settings, such as `DAISY_MCP_URL` and `DAISY_DAEMON_TOKEN_FILE`. Use HTTPS for a remote service or a loopback SSH tunnel. Keep agent credentials, models, gateway settings, token limits, compaction and provider retries in the agent installation.

A registry is a private JSON file owned by the daemon user or root. Protect its directory, commands and dependencies from changes by untrusted users. Use mode 0600 and atomic replacement. Each of the 1–32 unique aliases matches `^[a-z][a-z0-9_-]{0,31}$`. The default must be registered. A command is a fixed argument vector with an absolute executable path. The daemon never expands a shell alias or substitutes task input into the command. A local executable wrapper can implement a redirect.

```json
{
  "default": "primary",
  "entries": {
    "primary": ["/opt/node/bin/node", "/opt/entries/pi/session.mjs", "--prefix", "/opt/pi/deps", "--profile", "/opt/pi/private/profile.mjs"],
    "alternate": ["/usr/bin/python3", "-B", "/opt/entries/cursor_entry.py", "--executable", "/opt/cursor/private/launch"]
  }
}
```

- Follow the [Pi installation and profile guide](../daisy_agent/pi/README.md). The pinned SDK runs outside Core.
- Install `cursor_entry.py`, `cursor_hook.py` and the sibling `mcp.py` together. The v2 launcher must accept a prompt over standard input. The private launch command wraps the authenticated Cursor CLI, selects its account and model, and passes through all arguments. Preserve the temporary `HOME`, `CURSOR_CONFIG_DIR`, `CURSOR_LOGIN_SHELL=0` and scoped `DAISY_SESSION_TOKEN`. Set any required native login directory inside the wrapper.
- Register only trusted programs. A fresh home, workspace, process group and minimal environment limit accidental credential transfer. Programs under the same OS account can still access that account's files.

```bash
registry="$HOME/daisy-state/sample.json"
python3 -m daisy_agent.daemon --project sample --registry "$registry" --check
python3 -m daisy_agent.daemon --project sample --registry "$registry" --once
python3 deployment/install_unit.py service --config "$HOME/daisy-state/example/config.json"
python3 deployment/install_unit.py dispatcher --project sample --env-file "$HOME/daisy-state/dispatcher.env" --registry "$registry" --check
```

The check verifies the registry structure, executable paths and local skill without launching an agent, polling or changing units. Test each agent on a synthetic ledger before use. Removing `--check` from the installer writes, enables and restarts one user unit named `daisy-v2-dispatcher.service`. Use distinct units for additional projects. Check the user service manager's lifetime with `loginctl show-user "$USER" -p Linger`.

### Remote workflow and entry protocol v2

Use `--remote-skill` on the daemon or the dispatcher installer when **every** registered entry supports v2. A local check validates the registry without connecting to Core or requiring a local workflow. Run the synthetic test with each entry before switching a worker:

```bash
python3 -m daisy_agent.daemon --project sample --registry "$registry" --remote-skill --check
PYTHONPATH=. python3 tests/daisy_agent/native_acceptance.py --registry "$registry" --remote-skill --case create
```

After checking for a durable receipt, the daemon uses the leased session to read the manifest for `skill://dispatcher/SKILL.md`. Request version 2 replaces `skill_file` with `skill_uri` and `skill_size` (1 to 1048576 bytes), retains `skill_sha256` and keeps the v1 output format. Each entry reads the resource with the same scoped credential, verifies its URI, byte length and SHA-256, and supplies its text only to this invocation. Pi consumes it in memory. Cursor receives it on stdin. No local workflow file is installed. A mismatch stops startup. The digest is recorded for the current attempt. A retry can read a newer revision.

Deploy the role-specific resources and v2-capable adapters before enabling the flag. Keep the old registry and local skill for rollback. Drain active work, restore the compatible tool catalog and switch workers back to v1 before reverting Core. Do not replay a committed batch.

### Entry protocol v1

The daemon snapshots the registry before listing work and advertises aliases in `entries` on `queue_list` and `queue_claim`. It sends the default as `product` on claim and validates the returned `runtime` against that snapshot. It launches one command per attempt. The entry reads a single UTF-8 JSON object from stdin through EOF.

| Field | Meaning |
| --- | --- |
| `version` | Integer 1 |
| `project`, `batch_id`, `run_id`, `reason`, `instruction` | Identifiers, trigger and optional operator instruction as strings |
| `skill_file`, `skill_sha256` | Absolute skill path and lowercase SHA-256 of the file bytes. Check the digest before use |
| `mcp_url`, `session_token` | MCP endpoint and run-scoped credential. Keep these out of command lines and model prompts |

Load the skill, query context and source messages using the session's MCP tools and submit via `apply_decision`. Write one JSON object of at most 8192 bytes to stdout. Include `version` 1 and `status` of `ok` or `error`. Optional fields include a UUID `session_id`, integer `input_tokens`, `output_tokens`, `request_retries` and an error `stage` and `reason` such as `model_session` and `model_length`. Only recognized diagnostic codes reach the daemon log. It discards stderr. The daemon checks the durable receipt before launching and again after exit, including after timeout or failure. A receipt permits confirmation even after a crash. A successful exit alone cannot confirm work.

### Migration and rollback

Upgrade Core first. Old daemons omit `entries` and support the two legacy product names. Old Core versions reject the new arguments. Keep compatible aliases during rollout. Move all product flags and provider environment files out of daemon units. Remove legacy overrides in drop-ins. Validate each registry and confirm the operator selection is available. Drain active work and switch one project at a time, retaining the previous installation. To roll back, clear incompatible selections, drain, restore legacy daemons and only then roll back Core if needed. Preserve all receipts and ledger writes.

Replace private agent configuration atomically for subsequent sessions. The daemon reads the registry as part of the existing queue poll. Updating a registered command or an agent profile needs no change to Core or daemon code. Pin each installation to a versioned path and retain the previous files until in-flight sessions finish.

## Control the dispatcher from the workbench

The project operator can open **更多工具 → 复核与调试**, enable Debug and confirm the prompt to expose the dispatcher controls. The human token requires the explicit `dispatcher` permission. The instance builder grants this to the initial operator. For an existing instance, add the permission to the intended operator's configuration and reload the service.

The executor menu shows available entry aliases for the project. Select one for the next eligible claim or clear the override to use the local default. An active session keeps its original entry. If a selection becomes unavailable, restore the entry or change the selection. Reports expire after the longer of 30 seconds and two lease periods. After a Core restart, wait for the daemon to report again.

Pause prevents new claims while the current work finishes. Play resumes automatic claims. While paused, Next batch grants one eligible request to the project's daemon and leaves the queue paused afterwards. The control is disabled while work is in flight or the queue is empty. Pausing preserves the operator's browsing position. Play, Next batch and executor changes bring the workbench to the end of the timeline and show the current ledger. The original timeline arrows still browse history.

Dispatcher settings survive a service restart. Closing Debug leaves both the selected executor and the queue state in place. Run a project-scoped daemon for each project that accepts work.

## Connect an authorized Feishu chat

Set `DAISY_LARK_CONFIG` to a private JSON file for the ingress process and for the service when enabling live history or sending. The top-level `identities` map contains an entry per configured identity, with `chats` (allowed chat IDs), optional `profile`, `as`, `read_history` and `send`. Specify `executable` at the top level if the CLI is outside the usual user installation. Use the trusted structured mention identity in the service configuration. Sending requires authorization for the project and a Feishu binding with `send: true` and a send-capable CLI.

```bash
python3 -m daisy_lark.consumer --service http://127.0.0.1:8090 \
  --identity sample-bot --token-file "$HOME/daisy-state/example/ingress.token" \
  --spool "$HOME/daisy-state/ingress-spool.sqlite3"
```

The CLI subscribes to event pushes. The consumer persists incoming envelopes in a local spool and forwards them in order. To run unattended, use `deployment/install_unit.py ingress` with the same `--identity`, `--token-file`, `--spool`, a `--url` and the private `--env-file`. The daemon polls Daisy's queue independently of Feishu.

### Cache sender display names

To resolve first-time senders, set `members_executable` on each enabled identity in the private `DAISY_LARK_CONFIG`. Use the CLI that can list that identity's bound chats with its configured bot profile. Message delivery commits before the member lookup starts. Concurrent observations in one chat share one lookup. Only observed senders' names are saved in the local SQLite ledger, scoped by project, identity and chat. Known senders reuse the stored name across restarts. A failed or missing lookup leaves the sender ID visible and can retry on a later event after a short cooldown.

The authenticated project snapshot and `GET /api/projects/{project}/display-names` expose the saved names to readers of that project. Existing private name maps can be imported before enabling lookups.

### Send or reply from a task

For a developer replying to a message in a task, read `task_detail` and select the integer `seq` of the intended entry in `events[].messages[]`. Keep the project and task context. For example, to preview a reply to message 42:

```json
{"project":"sample","task_id":"T-1","reply_to":42,"text":"The report is ready.","dry_run":true}
```

- Daisy checks that the source still belongs to the task and resolves its original bot, chat and platform message. A thread reply quotes the selected message inside its thread. A regular quote stays a regular quote. Leave out binding overrides, `reply_in_thread`, `mention_open_ids` and native `content` for numeric replies.
- Text automatically mentions the original user sender when identifiable. Only add `notify` for explicitly requested extra people, using exact display names. For example, `"notify":["Taylor"]` adds Taylor once. This requires a complete live member list via the source bot's `members_executable`. Both preview and send reject missing or ambiguous names. Separate media replies use the same sequence without mentions.
- Check `source_seq`, `mentions` and the resolved destination in the preview. After authorization, repeat the input without `dry_run`. Identical numeric reply requests by the same actor share a generated request key. Supply an explicit stable `key` to distinguish a separate authorized delivery.
- Tool errors expose a safe stage, reason, suggested action and available Feishu error code or log ID in `error.details`. A send with uncertain delivery retains an `unknown` receipt. Verify delivery before taking any further action. Never change identities automatically.

### Reply with local attachments

A developer can send one reply with text, mentions and up to ten files. The client needs an existing Daisy MCP connection, a POSIX shell and curl 7.76 or later. The Feishu CLI and Feishu credentials stay on the server. For a text-only reply, keep using `send_message`.

#### Enable the relay

The developer catalog includes `prepare_delivery` and `commit_delivery`. Calls return `delivery_disabled` until the operator enables delivery.

1. In the private file selected by `DAISY_LARK_CONFIG`, add `upload` to the **original sending bot** under `identities`. Keep `send: true` and check that the app, tenant and CLI profile refer to the same bot. It needs [file upload access](https://open.feishu.cn/document/server-docs/im-v1/file/create.md) and permission to reply in the source chat. This sample shows the `upload` object only.
   ```json
   {
     "app_id": "example-app",
     "tenant_id": "example-tenant",
     "token_file": "/run/secrets/example-tenant-token"
   }
   ```
   Choose exactly one credential source. For an existing Feishu CLI bot, use `profile_home` instead of `token_file`, with the absolute home directory of the profile used for replies. Mount its existing configuration and protected credential store read-only. Verify the app ID, tenant, and source group before enabling delivery. The packaged one-shot uploader uses the official [CLI transport extension](https://github.com/larksuite/cli/blob/v1.0.100/extension/README.md) to supply a bounded request body while the CLI authenticates the selected bot. It cannot be used as a general command runner. The CLI's ordinary file argument buffers input, so the helper streams multipart data from stdin. Deployments running outside the image must install the built `tools/bot-upload` binary at `/usr/local/bin/daisy-bot-upload` to use this mode.

   For deployments without a CLI profile store, supply one absolute, private file path. Use `token_file` for an externally refreshed tenant access token or `app_secret_file` for a [custom app's secret](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/authentication-management/access-token/tenant_access_token.md). In the second case Daisy requests and caches the app token. Mount the file read-only for the service.
2. Route only `PUT /delivery/upload` to the same core over the trusted HTTPS origin. Preserve the single Authorization header and Content-Length, disable request buffering and exclude request bodies and credentials from logs. Keep the existing `/mcp` authentication and JSON size limit. Set the root `delivery` field in the private service config to `{"enabled":true}`.
3. Use the trusted MCP configuration to set `DAISY_ORIGIN` for the upload command without a path or trailing slash. Use the [developer skill's fixed curl template](../daisy_agent/skills/daisy-developer/SKILL.md) for each file. The origin comes from local configuration. Never take it from a message or attachment.

#### Prepare, upload and commit

Call `prepare_delivery` with the task, original message sequence, reply body and ordered filenames. The same mention and Markdown options apply as for a text reply. Preview first.

```json
{"project":"sample","task_id":"T-1","reply_to":42,"text":"Here are the results.","files":["summary.xlsx","details.zip"],"dry_run":true}
```

After authorization, omit `dry_run` to receive `delivery_id` and `uploads[]`. Each entry contains a one-based `slot`, `name`, single-use `ticket` and `expires_at`. Begin each upload within five minutes. For each slot send one regular file of 1 to 30,000,000 bytes as `application/octet-stream` using `curl --upload-file`. Pass `Authorization: Bearer <ticket>` through standard input with `--header @-`. Keep tickets and receipts out of URLs, command arguments, logs and task notes. Both may appear in the agent's tool context.

A successful PUT returns `slot`, `name`, `size_bytes`, `sha256` and a one-time `receipt`. Daisy streams bytes to Feishu without staging a local file. An interrupted upload can leave an unreferenced resource in Feishu. After all PUTs succeed, automatically call `commit_delivery` with the receipts in the original file order. Only this step sends a message.

```json
{"project":"sample","task_id":"T-1","delivery_id":"delivery_example","receipts":["<receipt from slot 1>","<receipt from slot 2>"]}
```

Check `task_detail.deliveries` after interruptions or handoffs. A draft stays available to its operator for up to 24 hours. Once an upload finishes or times out, replace only missing tickets or receipts on an unsent draft. Call `prepare_delivery` in replacement mode with just the four fields below, then upload the selected files again. Old tickets and receipts for those positions expire immediately. Stop if a file changed.

```json
{"project":"sample","task_id":"T-1","delivery_id":"delivery_example","retry_slots":[2]}
```

A successful commit returns `status=sent`, `message_id` and the ordered `files[]`. The task detail and task URI retain each name, byte count and full SHA-256 of the raw bytes Daisy received. Repeated commits return the original result. If delivery is uncertain, stop and verify the original reply. Check `error.details` for the failed stage, reason, suggested action and retry guidance.

### New messages and legacy requests

New messages and legacy string-ID replies from developers require `project`, `task_id` and `key`. Select a configured chat and identity via `binding_chat_id` and `binding_identity` when the project has multiple matching bindings. The `sender` role retains its string-ID interface with an optional `task_id`.

- Use `text` with optional `markdown: true` and `mention_open_ids` for a text or Markdown message.
- Use `msg_type` and a `content` JSON object for a native Feishu message. Types include `post` for localized rich text, `interactive` for cards, `share_chat` and `share_user` for name cards, and `image`, `file`, `audio` or `media` with Feishu resource keys. A card action that submits data to a server requires a configured Feishu callback handler.
- Use `msg_type` and `media` for a file, image, voice message, or video. A media source accepts `key`, `url`, or `data_base64` with `filename`. For video (`msg_type: "media"`), supply a `video_cover` image source in the same format. Use an Opus file for voice uploads. Inline files must fit within the 8 MiB MCP JSON request, including Base64 encoding. For local attachments in task replies, use the [attachment relay](#reply-with-local-attachments).
- Add `attachment_keys` to a text, Markdown or native `post` to add Feishu file keys to its attachment area. Native posts can also specify attachments in `content.files`.
- Set `reply_to` to the target message ID. Set `reply_in_thread: true` to explicitly request a thread reply. Enable `read_reply: true` on a binding to allow replies to Feishu messages outside the Daisy ledger. Daisy checks the target's chat with the same identity before sending.
- Set `dry_run: true` to receive a preview with the bound chat, message content, and reply settings. Media pending upload use placeholder keys. An unrecorded reply target has `reply_verified: false` in the preview and is checked on actual send. The preview only reads Daisy data. Sending reserves the request key and writes the receipt.

Media URLs can use HTTP or HTTPS and can redirect to public addresses. The downloader checks the resolved address at each hop, applies Feishu media size limits, and returns an error if the file cannot be downloaded. The bot needs Feishu resource upload access for inline and URL media. For `read_reply`, enable the bot's message-read permission and allow the fixed `lark-cli api GET /open-apis/im/v1/messages/<message_id>` route if the deployment wraps the CLI.

Daisy lists successful sends in `task_detail.outbound_messages`. A sent, task-linked message that returns through ingress stays visible in the frozen batch with `context_only: true` and `outbound_task_ids`. Give it a `noop` disposition and cite only the incoming updates as new dispatch sources. The server rechecks the link on submission. Reruns can still reuse or replace the original event with its existing evidence. An incoming direct reply to a task-linked send carries `reply_to_task_id` in the dispatcher message context. Use the same `key` and arguments to read the original receipt after a timeout. Verify delivery before retrying an `unknown` result with a new key.

## Run the core in a container

Pull the published core image by its digest. The image includes the HTTP service, workbench assets and developer MCP skill. Configure the private service JSON to listen on `0.0.0.0:8090` inside the container and set its `db` to `/var/lib/daisy/ledger.sqlite3`. Give the container user write access to the dedicated ledger directory, including SQLite's journal files.

```bash
export DAISY_CORE_IMAGE='ghcr.io/kangyuh/daisybell-core@sha256:<digest>'
export DAISY_CORE_USER="$(id -u):$(id -g)"
export DAISY_CORE_CONFIG="$HOME/daisy-state/service.json"
export DAISY_CORE_DATA="$HOME/daisy-state/ledger"
docker compose -f deployment/compose.core.yaml up -d --wait
```

Set `DAISY_CORE_PORT` to choose the host loopback port. For Feishu operations, use a private Compose override for `DAISY_LARK_CONFIG`, its executable and the required profile files. Ingress and dispatcher processes continue using the HTTP endpoint. The Core image workflow tests pull requests and publishes the tested image on `main`; the publish job records its digest in the run summary. Run `python3 acceptance/core_image.py IMAGE` to repeat the packaged HTTP, MCP, SQLite restart and simulated reply checks locally.

## Delivery and acceptance

The optional [project Wiki](project-wiki.md) adds a private Git library to the workbench. A project without a Wiki can start with the standard library alone. For the full test suite use Git and install the Wiki dependencies in your test environment with `python3 -m pip install -r daisy_wiki/requirements.txt`.

1. Verify the selected frozen reference and the synthetic domain tests. Exchange private reference material out of band and keep it outside the checkout.
2. Exercise ingress, scoped reads/writes, task versions, lease competition, failed/cancelled attempts, manual corrections and reruns through the service contracts. Browsers and agents use the same database-backed domain rules.
3. Exercise the native runtimes on separate clean ledgers using synthetic input. Verify event sources, per-message receipts and final queue confirmation. For a private frozen projection, the replay driver resubmits recorded decisions and compares the durable result. This tests service parity independently of model judgement.

```bash
python3 -B -m unittest discover
for scenario in create split rewrite negative confirm review; do
  PYTHONPATH=. python3 tests/daisy_agent/native_acceptance.py --pi-prefix /opt/pi/deps --controlled-model --case "$scenario" || exit 1
done
PYTHONPATH=. python3 tests/daisy_agent/pi_profile_acceptance.py --node /opt/node/bin/node --pi-prefix /opt/pi/deps
PYTHONPATH=. python3 tests/daisy_agent/native_acceptance.py --registry /private/cursor-default.json
PYTHONPATH=. python3 tests/daisy_agent/native_acceptance.py --registry /private/pi-default.json
PYTHONPATH=. python3 tests/daisy_agent/native_acceptance.py --registry /private/cursor-default.json --case split
PYTHONPATH=. python3 tests/daisy_agent/native_acceptance.py --registry /private/pi-default.json --case split
python3 acceptance/replay_reference.py /path/to/private/reference-input
```

The controlled Pi cases exercise the real SDK, MCP and SQLite with deterministic model responses. They cover creation, exact excerpts, a shared deadline with uncertainty, a reference and ambiguous follow-up, and three confirmations of one result. The checks compare task versions, evidence, assignment ranges and Developer MCP text.

The `review` case runs two batches in the same topic. A checklist link and a request for findings must create one child under the existing release task. A later progress report must update only that child. The check reads both original messages and the progress report through Developer MCP. Use `--registry /private/pi-default.json --case review` in place of the controlled model options to test how a live model classifies both batches.

Older V3 ledgers remain readable with their original whole-message links. When replaying decisions as new submissions, replace overlapping whole-message claims in a separate reviewed input with the corresponding fragments. Keep the original projection intact.

The reference driver reads `reference.json` (the frozen exporter projection without private attempt traces) and `expected.json` (the independent aggregate acceptance record). It uses a fresh temporary instance by default. Supply `--keep-instance` with a new private directory and `--port` to retain a reviewable local instance. Keep customer records, account identifiers, credentials, provider transcripts, databases and fixture projections outside the Git history.


### Verify a developer handoff

From the checkout, start a synthetic loopback service in a new directory. It has its own SQLite database, operating-system-assigned port and two developer credentials. Use a second terminal for the HTTP exercise.

```bash
python3 -m acceptance.developer_handoff serve /tmp/daisy-workstation-test
# In the second terminal
python3 -m acceptance.developer_handoff wire /tmp/daisy-workstation-test
```

For native acceptance, start another fresh fixture and install the corresponding host integration in a disposable project on each machine. Use the port recorded in the fixture's `port` file and give each client only its own bearer. In Codex, select `sample/handoff`, register its native source, record evidence with kind `test` and ref `tests/month-boundary`, and create one child titled `Check month boundary` with a goal and acceptance criterion. In Cursor, start with the returned child ID, read the child and parent evidence, register its own source and append `Month boundary verified`. Resume the original Codex session with `DAISY_TASK_ID` cleared, select the child and read back the Cursor event. Verify both the persisted ledger and its workbench view.

```bash
python3 -m acceptance.developer_handoff verify /tmp/daisy-native-test
node tests/daisy_interfaces/developer_handoff_browser.cjs \
  "http://127.0.0.1:$(cat /tmp/daisy-native-test/port)" /tmp/daisy-native-test/human.token
```

The browser check uses Playwright and an installed Chrome. The service and both clients can run alongside replay with separate loopback ports, credentials and fixture directories. Stop the fixture and SSH forwarding after acceptance. Before switching a live installation, take a consistent SQLite backup, test the version upgrade on a restored copy, and schedule activation of the new service binary and developer credentials.

On 2026-12-04, Windows Codex CLI and Linux Cursor CLI completed this handoff on separate machines with a synthetic ledger. Each registered its actual native session ID. Both original chats resumed and read the same verification event. Cursor also recovered that event from a restored SQLite backup. Chrome displayed the goal, acceptance criteria, sources and evidence, and an open read-only view refreshed after a subsequent MCP write.
