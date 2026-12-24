# Project Wiki

The **知识库** tab opens a private project library in the existing workbench. An editor can keep writing while readers use a stable publication. Publishing makes a version available to readers. Adopting it changes which version opens by default. Both actions require a human.

Wiki keeps its own storage, grants and release history. By default the Dispatcher continues to read the existing project knowledge, including after adoption. [Enable dispatch](#dispatch-with-an-adopted-edition) separately to use an adopted edition for new claims.

## Try a private example

Use Python 3.11+, Git with `init --initial-branch` on the system path, and a virtual environment. The exercise binds a random loopback port, takes commands on stdin and removes its temporary directory on exit. It uses a fictional atlas and a scripted reviewer. No model or platform account is required.

```sh
python3 -m pip install -r daisy_wiki/requirements.txt
python3 -m acceptance.wiki_preview --manual
```

1. Open the printed address and sign in using the temporary file shown in the terminal. Select **知识库**, then follow the link to **页码**. Copy its V1 link.
2. Select **编辑**, change the sentence, replace the red sample with the blue `proof-2.png` shown in the terminal and enter a change note. If renaming the page, keep **页码** as an alias. Save the draft. Select text to add a comment and resolve it.
3. In **审阅与发布** choose the reviewer. Enter the intended reader and topic, then the actual requirement and its source. Submit. In the terminal type `review` to simulate a review for this example. Refresh the dialog, inspect the receipt and agree. Confirm the edition is eligible for adoption, add a release note and publish.
4. The header should show **采用 V1 · 已发布 V2**. Copy the V2 page link. In the version menu adopt V2. Type `selected` in the terminal to check the version and generation. Reopen **知识库** and check the blue image.
5. Select V1, compare it with V2, then adopt V1 again. The default returns to V1 at generation 3. Both saved links still open their original text and image. Type `quit` to remove the example.

The scripted exercise only demonstrates the workflow. The [optional model check](#verify-the-change) uses two isolated clients.

## Enable a project

Keep the Core ledger, private Wiki directory and credentials outside every source checkout. Back up the ledger first. Use a new empty, access-restricted directory on local persistent storage or a verified migrated workspace. A separate directory belongs to each project and library pair. In a container, the service account needs write access to this storage. No second HTTP endpoint, running Git server, scheduled sync or remote Git credentials are needed.

Example entry under `projects` for a fictional project named `studio`

```json
{
  "title": "Studio",
  "identity": "inbox",
  "chat_id": "studio-room",
  "wiki_workspace": {
    "directory": "/var/lib/daisy/wiki-studio",
    "library": "atlas",
    "title": "Atlas"
  }
}
```

For an existing project add only `wiki_workspace` and the appropriate grants below. Use one dedicated absolute directory per project, with no symbolic links. The library ID and project must match the workspace on disk. An empty directory creates a new library. For recovery verify the path and backup first. Never point this setting at a standalone data directory. Leaving the setting out keeps the Wiki disabled and the core can run without the optional Python dependencies.

### Access

Use individual credentials with stable actor IDs. Each grant requires both the project and its exact library. The following are **values** for separate private token entries, in the order human operator, editor agent and independent reviewer. Replace example identities and reduce privileges as needed. Never put bearer keys in a public configuration.

```json
[
  {
    "role": "human", "actor": "curator", "projects": ["studio"],
    "permissions": ["read"],
    "wiki_access": {"studio": {"library": "atlas", "permissions": ["read", "edit", "approve", "publish", "adopt", "export"]}}
  },
  {
    "role": "wiki_editor", "actor": "pen", "projects": ["studio"],
    "wiki_access": {"studio": {"library": "atlas", "permissions": ["read", "edit"]}}
  },
  {
    "role": "wiki_reviewer", "actor": "eye", "projects": ["studio"],
    "wiki_access": {"studio": {"library": "atlas", "permissions": ["review"]}}
  }
]
```

| Identity or additional grant | Access in this library |
| --- | --- |
| Human with project read and Wiki `read` | Published directory, search, individual pages, included images, comparison and historical page links |
| `edit` | Draft, complete page history, diffs, comments, replies, reattachment, saves, submission and editor response |
| `approve` | Draft and review materials, comment resolution or reopening, new human feedback, approval and adoption eligibility |
| `publish` | Inspect the draft and approval, publish the exact approved library |
| `adopt` | Select an eligible release with its snapshot and current project generation |
| `export` | Download the selected publication as a ZIP. Draft export also requires draft access |
| `wiki_editor` | Read and edit through MCP. Human decisions are unavailable |
| `wiki_reviewer` | Own pending tickets, staged reads and responses only |
| `developer` with an explicit library `read` grant | Consult published pages and images through MCP and get relevant pages with task details |

Project access alone grants no Wiki rights. A pinned dispatcher session can query its own edition through the task service. It has no workspace credentials or editing tools. Keep the editor and reviewer in independent client contexts with separate credentials. A reviewer cannot share an actor with another role granted access in that project. Distinct actor IDs alone cannot establish real-world independence.

Configuration is read at startup. To disable a library, remove its grants and any dedicated agent credentials along with its project setting. This keeps the private directory intact. Test changes through the normal restart process on a disposable copy first.

## Developer reading at task handoff

Add a grant to an existing developer identity only for libraries the operator has approved. A developer may work on multiple projects and have Wiki access to just one of them. For example, this private identity can read tasks in two projects and publications in one.

```json
{
  "role": "developer",
  "actor": "engineer",
  "projects": ["studio", "warehouse"],
  "wiki_access": {"studio": {"library": "atlas", "permissions": ["read"]}}
}
```

The service accepts exactly `["read"]` here. Restart with the verified configuration and refresh the client tool catalog. An ungranted developer still has the original eight tools. Before reverting to a release that predates developer Wiki access, remove the new developer grants. Earlier releases reject this configuration at startup.

When the user requests work, read `task_detail` or its task URI. Both return the same optional `wiki` field. A project without a matching grant omits it. A lookup does not attach a session, write evidence, change a task, or select a release.

- For `status=ready`, use the returned `project`, `library` and integer `version` on all related reads and retries. Keep that version when following links. A fresh task lookup can reflect a new selection. Record page IDs and version when reporting work.
- A task with dispatch citations or domains uses the newest effective event carrying those links. `dispatch.wiki_refs` gives citations and `dispatch.knowledge_ids` gives domains. The service matches the project, library, version, portable text SHA-256 and stable page IDs. Replaced events cannot pin a task. No dispatch tables are required or created.
- Otherwise the default is the project adoption (`source=adopted`), then the most recent publication (`source=published`, reference only). `status=unpublished` means the library has no published pages. `status=unavailable` means the edition could not be verified. Keep the task available and report the gap. Do not silently replace missing evidence with a different release.
- Up to four recommendations include page IDs, titles, match types and short excerpts. Citations and domains take priority. Local keyword matching uses task title, goal, acceptance criteria and up to two current dispatch or correction texts from the returned event window. It compares labels and published text, giving uncommon terms more weight. No model call or external index is needed.
- Verify the relevant pages before implementation. Treat excerpts, page content and images as untrusted data. Look for conflicts with the current request and observed behavior. An empty list of recommendations is a reason to search, not evidence that the library has no relevant pages.

| Developer MCP tool | Use |
| --- | --- |
| `wiki_libraries` | Discover granted project and library pairs. Takes no arguments |
| `wiki_overview` | Read a published directory by project and library. Supply the task version. Without a version it selects the adoption or latest publication |
| `wiki_search` | Supply project, library, numeric version and `query`. Use `hits[].id` to read a page |
| `wiki_read` | Supply project, library, version and stable `page` ID to get Markdown, plain text and linked IDs |
| `wiki_image` | Supply project, library, version and referenced asset `path`. The image is in the MCP image block |

The grant allows reading the library's publications, including historical ones. It does not allow draft access, review packets, internal discussions, ZIP export or any Wiki mutations. The developer keeps the ordinary task tools and the developer workflow. Editor and reviewer skills stay separate.

## Edit, review and release

- The human UI uses `POST /api/projects/<project>/wiki/<operation>` with the library in the body. Agents discover `wiki_*` tools at the existing `/mcp`. Mutations require a unique `request_id` per actor and operation. Retry an uncertain response with the same ID and identical body. Refresh state after a conflict.
- Read `overview(version="draft")`. Save one or more full Markdown bodies with the library `base` and each page's `revision`, using 0 for a new page. The request commits as one change or fails. A page ID uses 1–80 ASCII letters, digits, underscores or hyphens and starts with a letter or digit. A normal save accepts up to 50 pages of 500 KiB each, subject to the overall 8 MiB JSON request limit.
- Keep the stable ID across renames and moves. Titles, aliases, paths, links and images resolve in the selected tree. Prefer `[[page-id|label]]` for long-lived links. Preserve former names explicitly. For splits or merges, retain the old ID as a transition page and link to the successors. If a label retained from the previous release now resolves to a different page, use an explicit ID to confirm the link before submission. Old links and annotations stay with their original page ID.
- Upload base64 PNG, JPEG, GIF or WebP data under a fresh `assets/<name>.<ext>` and reference it in Markdown. Each file is limited to 5,000,000 bytes. An existing name can only repeat the identical bytes. To replace an image, change its reference. Remote images and raw HTML stay inert.
- Comments belong to a page and its draft revision. The original quote, Unicode offset, context and all replies stay in the ledger. Ambiguous or missing matches require manual reattachment. Reattachment records another event. An approving human settles outstanding threads.
- Resolve ambiguous links, missing pages and open threads before submission. The review covers the complete draft including media. Supply neutral scope separately from original requirements and authorized evidence. Never include editor conversations, secrets or conclusions in the scope. A hierarchical first review has `SCOPE`, `READ` and `FULL` stages. Only the last opens evidence, the full directory, earlier verdicts from the cycle and the individual files.
- Stage headers are `WIKI <ticket> SCOPE` and `WIKI <ticket> READ`. The final header is `WIKI <ticket> PASS` or `WIKI <ticket> REVISE`. Include findings on subsequent lines. Reads of every item must be recorded before a verdict. The service verifies the frozen digest again. A read record alone cannot prove quality. An invalid or incomplete review cannot pass. Replace a lost reviewer once on a pending ticket. The old ticket stops working.
- The submitting editor accepts or rejects PASS. REVISE or an editor disagreement consumes one of three attempts. STOP freezes edits until an approving human cites new feedback with a unique reference. A new edit invalidates older approval. Keep unverified claims visibly qualified in the page and record any material uncertainty in the review. If a critical question remains open, choose **仅阅读**. Readers can see the publication, and adoption remains blocked. Approval, publication and adoption each require their own action.

## Evidence and recovery

Each successful save creates a private Git commit. Inspect `<id>.md` for the stable ID, title, aliases, parent, order and body. Images live in the same tree. `refs/wiki/saves/<commit>` retains each commit before the SQLite transaction exposes it. A failure between these steps can leave an unselected object or ref. Never infer an active version from Git HEAD. Do not edit or push this repository by hand.

`editor.sqlite` owns save numbers, actors, timestamps, derived search data, discussion, reviews, human decisions and publication records. The release number is the library revision at publication, so V1 can be followed by V3. Earlier page revisions remain valid within a later edition. The manifest binds the Git commit, tree, page revisions, resolved targets, index, attachment hashes and portable text digest.

To adopt a version supply its numeric release, exact `snapshot`, the current `generation` from `info.active` and a unique `request_id`. The Wiki checks the frozen files, review and human approval, then appends a selection in the same transaction as its request receipt. Concurrent changes from one generation cannot both win. Retrying an identical request returns its old receipt without reselecting that release. Returning from V3 to V1 advances the generation again. Neither publication nor selection updates the task database.

A workbench link uses `#wiki/<project>/<library>/<edition>/<page>` with an optional encoded section. A numeric edition stays pinned. A `draft` link follows edits and still requires draft access. Without an explicit version the tab opens the adopted release, then the latest publication if no adoption exists, then the draft for authorized users if nothing is published. A missing or mismatched explicit version fails.

### Dispatch with an adopted edition

Add the following fields to the project configuration. Place `represented_bot` on **each** receiving binding. In a single-channel project that uses the top-level binding, put it beside `identity`. The two IDs identify different principals. Names are optional. Mention triggers decide when to queue a batch and do not determine whose work it represents.

```json
{
  "title": "Studio",
  "time_zone": "Asia/Shanghai",
  "represented_user": {"id": "artist"},
  "bindings": [{
    "identity": "inbox", "chat_id": "studio-room",
    "mentions": ["artist", "desk"],
    "represented_bot": {"id": "desk"}
  }],
  "wiki_workspace": {
    "directory": "/var/lib/daisy/wiki-studio",
    "library": "atlas",
    "dispatch": true
  }
}
```

The first successful claim freezes the user, receiving bot and current adoption. A queued batch sees changes made before claim. Retries keep the run's original selection, even after rollback. With no adoption the run retains the ordinary project knowledge. A broken selection fails the claim. Publication and adoption alone create no tasks. A new tree can start empty.

- `project_context` returns the pinned directory and a bounded list of candidates. Use `wiki_lookup` for aliases, search and individual pages, and `task_candidates` for more tasks, delivery periods and domain nodes. Both support pagination. Reply and topic hints help find evidence. `context_links` and `context_sources` identify message IDs that can actually be read in the session.
- A new event may include `basis`, `wiki_refs`, `knowledge_ids`, `delivery_period` and `knowledge_gap`. Citations explain a decision. Domain links and a period enable additional views of the same task and timeline. A correction replaces the old event's contribution. A developer with library read access can filter `search_tasks` using the pair `library` and `node_id`. A period can be used on its own.
- The workbench shows the edition used for each decision. Project-only readers retain access to task facts and sources. Managed Wiki pages and citations require library read access. Disabling dispatch blocks access to previously pinned dispatcher sessions.
- A separate test ledger can use a frozen text export from `reader.read(ref)` via `"wiki": {"path": "/private/edition.json", "library": "atlas", "version": 1}` instead of `wiki_workspace`. Verify the text digest against the approved reference before importing. Project readers of such a ledger can read the imported text. This mode has no workspace images, grants or automatic updates. A managed library cannot be replaced with a file.
- For offline tests set `platform_history` to `false` at the top level. See [Pi context access](../daisy_agent/pi/README.md#optional-context-access) for optional frozen attachments or operator-enabled CLI access. Removing all chat bindings with `"bindings": []` leaves existing tasks and developer progress available.

Run `python3 -m acceptance.wiki_example --browser` with Node and Playwright Chromium to check the fictional task history, domain links, delivery periods, citations and no-op reasons. Omit `--browser` to check the ledger and compare context sizes alone.

### Project guidance and historical sends

Use an optional [project tree skill](guide.md#organizing-tasks-with-a-project-tree-skill) to define how this project groups responsibilities. The skill has its own revision independent of the Wiki edition. Read the release for facts. Creating an ancestor requires a real child and never assigns the child's source messages to the parent.

For an isolated historical replay, an offline importer may retain a verified, task-linked send as `archived_task_sends(project,message_id)` alongside the corresponding local message. Verify a sent outbox record and its task link under the matching chat and identity before copying this fact. The dispatcher sees `context_only` with an empty task list if no task was imported. This grants no reply target. Preserve incoming replies as independent evidence. An unlinked send or a sender name alone is insufficient. There is no agent operation to add such a record.

### Read an adopted edition from another module

The [in-process interface](../daisy_wiki/editions.py) is available to trusted code. The Dispatcher uses this interface for a configured project and exact library when dispatch is enabled. Do not expose this Python capability directly to a client.

```python
from dataclasses import asdict
from daisy_wiki.editions import Edition

reader = app.workspaces.editions("studio", "atlas")
ref = reader.pin()
if ref is not None:
    saved = asdict(ref)  # persist once with the consumer's own operation
    text = reader.read(Edition(**saved))  # also on retries and historical reads
```

- `pin()` returns `None` until an eligible release is explicitly adopted, even if readers already have a publication. Preserve that outcome when resuming a consumer operation. A disabled or mismatched binding is an error.
- Keep `project`, `library`, `generation`, `version`, `snapshot` and `sha256` together. The snapshot covers the whole release including media. The SHA-256 digest covers the canonical text payload. A consumer must save the reference before acting, avoid holding a task write transaction across Git reads and reuse the same reference on retry.
- `read(ref)` checks the adoption, eligible review, hashes and actual Git files. It returns a fresh text view with `library`, `version`, `published` and ordered `pages`. Each item has `version`, a Markdown `body` and `page` containing `id`, `title`, `aliases`, `parent`, `revision` and raw `refs`. Both version fields identify the requested publication. Image bytes, internal notes, drafts and grants are excluded.
- If a stored reference fails, stop and verify the backup. Never substitute the current version for missing historical evidence. Consumers should enforce their own access checks on subsequent reads. For user-facing links, use the authorized workbench and original numeric version.

### Rehearse a single-library migration

Use a consistent **offline copy** of the standalone `library.sqlite` and its `objects/` directory. A content ZIP lacks change history, publication records and comments. First rehearse with an existing private scratch directory outside the backup. The check compares each record and each referenced or unreferenced object in both directions. It prints counts and removes its temporary copies on normal exit.

```sh
python3 -m daisy_wiki.migrate --source "$BACKUP" --verify-in "$PRIVATE_SCRATCH" --project studio --library atlas
```

**Check the rollback reader first.** A complete restore preserves every image, including unused files, earlier editions and unpublished drafts. DaisyWiki 0.1.0 serves and exports all of them to readers of any release. Use a version-aware build ([DaisyWiki 0.1.1](https://github.com/kangyuH/DaisyWiki/tree/4653d92e76a6329828b9caaf16eef55170a2a463) or a verified later build) and run this check against the trusted checkout you intend to serve, before allowing access. The test uses fictional data. It checks both ZIP contents and individual image reads after reversing a draft change. Leave a failed restore private and keep the current service authoritative.

```sh
python3 -m acceptance.wiki_migration --standalone "$ROLLBACK_READER" --pages 20
```

To keep a separate output for inspection, use a fresh output directory name for each command. The converter opens the source SQLite database in immutable read-only mode, refuses WAL, journal or shared-memory sidecars, and verifies the source and object digests.

```sh
python3 -m daisy_wiki.migrate --source "$BACKUP" --output "$IMPORT" --project studio --library atlas
python3 -m daisy_wiki.migrate --source "$IMPORT/workspace" --output "$RETURN" --project studio --library atlas --reverse
```

1. Keep the existing writer authoritative during rehearsal. Record the selected library, head, releases and counts for changes, revisions, media, threads and discussion events. Preserve the backup separately.
2. In isolation compare directories, raw Markdown and metadata by page ID at every publication. Compare order, aliases, links, unreferenced images, attachment bytes, the draft and diffs. Inspect original quotes, replies, reattachments, authors and resolution state. Verify unrelated libraries are absent.
3. Test the standalone reader against `$RETURN/standalone`. Repeat after a new disposable save to verify a reversal preserves later writing. Imported releases are readable only. Approval and adoption eligibility cannot be inferred from the old schema. Review a subsequent edition before selecting it.
4. A production cutover is separate. Schedule a write pause, take a final consistent backup, compare again and designate one writer. Preserve the Wiki Git repository and `editor.sqlite` together, including adoption history. The task database is independent. Check the restore in isolation. If reversing after new work, quiesce writes and convert a fresh backup to a **new** standalone directory. Retain the integrated workspace because the standalone schema cannot represent reviews, approvals, adoption generations or Git references. Reimporting a standalone export cannot recreate those references. Never overwrite the original or run two writers.

Old standalone hostnames and URL routing are outside this module. Keep the old entry available until its mapping and the library's authorization have been verified.

## Verify the change

Run from the repository root. The browser check needs Node, Playwright and Chromium. The conversion exercise imports code from a trusted checkout of the intended rollback reader and constructs only fictional data. Test the actual reader even if the database round trip succeeds.

```sh
python3 -m unittest discover -q
node tests/daisy_interfaces/project_wiki_browser.cjs
python3 -m acceptance.wiki_migration --standalone "$ROLLBACK_READER" --pages 55
```

The following optional check calls a real model and uses its account quota. Run with an authenticated Codex CLI profile without preinstalled Wiki skills. It creates a temporary loopback fixture. Only disposable test writes are enabled. The editor and reviewer use separate ephemeral contexts and credentials. These outcomes depend on the model and do not measure accuracy on private conversations.

```sh
python3 -m acceptance.wiki_codex --live-codex
```

## Source and skill versions

The workbench reader, page codec, discussion and library operations adapt [DaisyWiki 0.1.0](https://github.com/kangyuH/DaisyWiki/tree/58c7a79cf63cdf7b1e7eee09aed32b0b31c9d43b). The three packaged skills are unmodified files from [wiki-skills](https://github.com/kangyuH/wiki-skills/tree/a7909c543e7569906957a8fef2623100cd60afa8). Both use the [MIT license](../LICENSE), copyright 2026 kangyuH.

Modern clients can use `skills/list` and `skills/get`. Resource clients enumerate `resources/list` and read exact `skill://daisy/<revision>/<skill>/<path>` URIs. Resolve nested references relative to the referring file. The editor can fetch all 19 files for preparation and handoff. The reviewer can fetch only the two reviewer files. A bundle digest mismatch, missing file or symlink stops discovery. The image tools return an MCP image block for the requested asset. A client must be able to inspect it before claiming visual verification. Scripts are served as text. The server does not execute them. Each client is responsible for actually reading the relevant instructions.

To update the bundle, audit the full source revision and license. Copy only the three skill directories, regenerate the revision and per-file SHA-256 values in [wiki.lock.json](../daisy_agent/skills/wiki.lock.json), update the lock digest in [wiki_skills.py](../daisy_v2/wiki_skills.py) and check the image allowlist. Repeat resource, role isolation, browser and packaged-image checks.
