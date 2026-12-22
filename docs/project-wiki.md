# Project Wiki

A project can opt into a private library in the existing Daisy workbench. A reader can follow a task back to the edition used for that decision. Editors can keep changing the draft. Publishing a release and selecting it for future runs are separate human decisions. Neither creates a task.

## Try a private example

Use Python 3.11+, Git with `init --initial-branch` on the system path, and a virtual environment. The exercise binds a random loopback port, takes commands on stdin and removes its temporary directory on exit. It uses fictional messages and a scripted reviewer. No model or platform account is required.

```sh
python3 -m pip install -r daisy_wiki/requirements.txt
python3 -m acceptance.wiki_preview --manual
```

1. Open the printed address. Sign in using the temporary file shown in the terminal. Choose the first task, expand its Wiki evidence and open **页码**. This task cites V1. Copy the page link.
2. Select **编辑**, change the sentence, replace the red sample with the blue `proof-2.png` shown in the terminal if desired and enter a change note. When renaming the page keep **页码** as an alias so the incoming link still resolves. Save the draft. Select text to add a comment and try resolving it.
3. In **审阅与发布** choose the independent reviewer. Give the intended reader and topic, then the actual requirement and its source. Submit. In the terminal type `review` to simulate the return path for this fictional draft. Refresh the review dialog, inspect the receipt and agree. Confirm that the edition may be used for dispatch, add a release note and publish.
4. Check that **采用 V1** is unchanged. In the version menu adopt the new edition. Type `next` in the terminal, switch to **任务** and refresh. Open the second task. Compare its evidence with the V1 link and check the image on each. The Wiki shows related tasks with their original versions.
5. Choose V1 and adopt it again. The second task still opens the newer edition. Type `quit` to end the exercise.

The example deliberately separates simulation from an independent content review. The [opt-in client check](#verify-the-change) uses two clean Codex invocations for that review.

## Enable a project

Keep the Core ledger, private Wiki directory and credentials outside every source checkout. Back up the ledger first. Use a new empty, access-restricted directory on local persistent storage or a verified migrated workspace. A separate directory belongs to each project and library pair. In a container, the service account needs write access to this storage. No second HTTP endpoint, running Git server, scheduled sync or remote Git credentials are needed.

Example entry under `projects` for a fictional project named `studio`

```json
{
  "title": "Studio",
  "bindings": [{
    "identity": "inbox",
    "chat_id": "studio-room",
    "mentions": ["writer", "desk"],
    "represented_bot": {"id": "desk", "name": "Desk"}
  }],
  "represented_user": {"id": "writer", "name": "Writer"},
  "time_zone": "Asia/Shanghai",
  "wiki_workspace": {
    "directory": "/var/lib/daisy/wiki-studio",
    "library": "atlas",
    "title": "Atlas",
    "dispatch": true
  }
}
```

Omit `dispatch` to run only the editorial workflow. When enabling dispatch, give each receiving binding an explicit bot ID distinct from the represented user. The mention list controls wake-ups. See [dispatch from a release](wiki-dispatch.md) for identity, echo suppression and context limits. Until the first adoption, a new project uses its existing knowledge. An existing `wiki` file binding can bootstrap the same library. After an adoption the ledger owns the selection. A disabled managed binding with a selected release denies new claims and Wiki session operations until access is restored.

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
| Human with project read and Wiki `read` | Published directory, search, individual pages, included images, comparison and historical task links |
| `edit` | Draft, complete page history, diffs, comments, replies, reattachment, saves, submission and editor response |
| `approve` | Draft and review materials, comment resolution or reopening, new human feedback, approval and dispatch eligibility |
| `publish` | Inspect the draft and approval, publish the exact approved library |
| `adopt` | Select an eligible release with its snapshot and current project generation |
| `export` | Download the selected publication as a ZIP. Draft export also requires draft access |
| `wiki_editor` | Read and edit through MCP. Human decisions are unavailable |
| `wiki_reviewer` | Own pending tickets, staged reads and responses only |
| Developer with explicit `read` | Task labels and library filters. No editing tools |
| Dispatcher with a lease | Frozen text, scoped task and message evidence. No draft, images or publication tools |

For a managed library the project grant alone exposes no Wiki joins, citation fields, titles or aliases. Existing task text, messages, delivery periods and human notes remain project data. Keep their audience in mind when writing a task. Use separate credentials and independent client contexts for the two agents. Server checks on actor IDs cannot establish the real identity of a credential holder or erase information a client has already seen.

The service reads its private configuration at startup. Revoke grants in the configuration and restart through the normal change process. Remove agent tokens when disabling a workspace. The ledger remembers that library's access boundary. Removing the switch cannot re-enable implicit access through the legacy reader.

## Edit, review and release

- The human UI uses `POST /api/projects/<project>/wiki/<operation>` with the library in the body. Agents discover `wiki_*` tools at the existing `/mcp`. Mutations require a unique `request_id` per actor and operation. Retry an uncertain response with the same ID and identical body. Refresh state after a conflict.
- Read `overview(version="draft")`. Save one or more full Markdown bodies with the library `base` and each page's `revision`, using 0 for a new page. The request commits as one change or fails. A page ID uses 1–80 ASCII letters, digits, underscores or hyphens and starts with a letter or digit. A normal save accepts up to 50 pages of 500 KiB each, subject to the overall 8 MiB JSON request limit.
- Keep the stable ID across renames and moves. Titles, aliases, paths, links and images resolve in the selected tree. Prefer `[[page-id|label]]` for long-lived links. Preserve former names explicitly. For splits or merges, retain the old ID as a transition page and link to the successors. If a label retained from the previous release now resolves to a different page, use an explicit ID to confirm the link before submission. There is no automatic reassignment of historical tasks, anchors or citations.
- Upload base64 PNG, JPEG, GIF or WebP data under a fresh `assets/<name>.<ext>` and reference it in Markdown. Each file is limited to 5,000,000 bytes. An existing name can only repeat the identical bytes. To replace an image, change its reference. Remote images and raw HTML stay inert.
- Comments belong to a page and its draft revision. The original quote, Unicode offset, context and all replies stay in the ledger. Ambiguous or missing matches require manual reattachment. Reattachment records another event. An approving human settles outstanding threads.
- Resolve ambiguous links, missing pages and open threads before submission. The review covers the complete draft including media. Supply neutral scope separately from original requirements and authorized evidence. Never include editor conversations, secrets or conclusions in the scope. A hierarchical first review has `SCOPE`, `READ` and `FULL` stages. Only the last opens evidence, the full directory, earlier verdicts from the cycle and the individual files.
- Stage headers are `WIKI <ticket> SCOPE` and `WIKI <ticket> READ`. The final header is `WIKI <ticket> PASS` or `WIKI <ticket> REVISE`. Include findings on subsequent lines. Reads of every item must be recorded before a verdict. The service verifies the frozen digest again. A read record alone cannot prove quality. An invalid or incomplete review cannot pass. Replace a lost reviewer once on a pending ticket. The old ticket stops working.
- The submitting editor accepts or rejects PASS. REVISE or an editor disagreement consumes one of three attempts. STOP freezes edits until an approving human cites new feedback with a unique reference. A new edit invalidates older approval. Keep unverified claims visibly qualified in the page and record any material uncertainty in the review. Choose reading only if it could affect dispatch. Approval, publication and adoption each require their own action.

## Evidence and recovery

Each successful save creates a private Git commit. Inspect `<id>.md` for the stable ID, title, aliases, parent, order and body. Images live in the same tree. `refs/wiki/saves/<commit>` retains each commit before the SQLite transaction exposes it. A failure between these steps can leave an unselected object or ref. Never infer an active version from Git HEAD. Do not edit or push this repository by hand.

`editor.sqlite` owns the selected saves, original actors and timestamps, derived search index, discussion, review, human decisions and publication records. The release number is the library revision at publication, so V1 can be followed by V3. Earlier page revisions are valid within a later edition. The release manifest binds the commit, tree, page revisions, resolved targets, index, attachment hashes and the compatible text fingerprint. The Core ledger installs a frozen read copy, records each adoption and binds the run to that generation at first claim. It never writes Wiki content. A retry retains its original assignment and knowledge. Returning to V1 increments the generation and preserves V3.

A workbench link uses `#wiki/<project>/<library>/<edition>/<page>` with an optional encoded section. A numeric edition stays pinned. A `draft` link follows edits. Tasks from a legacy text import keep their text reader even if matching text is adopted later. They have no original media fingerprint. A mismatched restore or unavailable version is an error. Never substitute today's page for missing evidence.

### Rehearse a single-library migration

Use a consistent **offline copy** of the standalone `library.sqlite` and its `objects/` directory. A content ZIP lacks change history, publication records and comments. First rehearse with an existing private scratch directory outside the backup. The check compares each record and each referenced or unreferenced object in both directions. It prints counts and removes its temporary copies on normal exit.

```sh
python3 -m daisy_wiki.migrate --source "$BACKUP" --verify-in "$PRIVATE_SCRATCH" --project studio --library atlas
```

**Check the rollback reader first.** A complete restore preserves every image, including unused files, earlier editions and unpublished drafts. DaisyWiki 0.1.0 serves and exports all of them to readers of any release. Use a version-aware build (DaisyWiki 0.1.1 or later) and run this check against the trusted checkout you intend to serve, before allowing access. The test uses fictional data. It checks both ZIP contents and individual image reads after reversing a draft change. Leave a failed restore private and keep the current service authoritative.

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
3. Test the standalone reader against `$RETURN/standalone`. Repeat after a new disposable save to verify a reversal preserves later writing. Imported releases are readable only. Approval and dispatch eligibility cannot be inferred from the old schema. Review a subsequent edition before selecting it.
4. A production cutover is separate. Schedule a write pause, take a final consistent backup, compare again and designate one writer. Preserve the Git repository and both SQLite ledgers together, including the adoption history. Check the restore in isolation. If reversing after new work, quiesce writes and convert a fresh backup to a **new** standalone directory. Preserve the integrated review and adoption ledgers separately because the old format cannot represent them. Never overwrite the original or run two writers.

Old standalone hostnames and URL routing are outside this module. Keep the old entry available until its mapping and the library's authorization have been verified.

## Verify the change

Run from the repository root. The browser check needs Node, Playwright and Chromium. The conversion exercise imports code from a trusted checkout of the intended rollback reader and constructs only fictional data. Test the actual reader even if the database round trip succeeds.

```sh
python3 -m unittest discover -q
node tests/daisy_interfaces/project_wiki_browser.cjs
python3 -m acceptance.wiki_migration --standalone "$ROLLBACK_READER" --pages 55
```

The following optional checks call a real model and use its account quota. Run with an authenticated Codex CLI profile without preinstalled Wiki skills. Each check creates its own temporary loopback fixture. Only disposable test writes are enabled. The editor and reviewer use separate ephemeral contexts and credentials. The Dispatcher check covers five synthetic assignments. These outcomes depend on the model and do not measure accuracy on private conversations.

```sh
python3 -m acceptance.wiki_codex --live-codex
python3 -m acceptance.wiki_bot --live-codex
```

## Source and skill versions

The workbench reader, page codec, discussion and library operations adapt [DaisyWiki 0.1.0](https://github.com/kangyuH/DaisyWiki/tree/58c7a79cf63cdf7b1e7eee09aed32b0b31c9d43b). The three packaged skills are unmodified files from [wiki-skills](https://github.com/kangyuH/wiki-skills/tree/a7909c543e7569906957a8fef2623100cd60afa8). Both use the [MIT license](../LICENSE), copyright 2026 kangyuH.

Modern clients can use `skills/list` and `skills/get`. Resource clients enumerate `resources/list` and read exact `skill://daisy/<revision>/<skill>/<path>` URIs. Resolve nested references relative to the referring file. The editor can fetch all 19 files for preparation and handoff. The reviewer can fetch only the two reviewer files. A bundle digest mismatch, missing file or symlink stops discovery. The image tools return an MCP image block for the requested asset. A client must be able to inspect it before claiming visual verification. Scripts are served as text. The server does not execute them. Each client is responsible for actually reading the relevant instructions.

To update the bundle, audit the full source revision and license. Copy only the three skill directories, regenerate the revision and per-file SHA-256 values in [wiki.lock.json](../daisy_agent/skills/wiki.lock.json), update the lock digest in [wiki_skills.py](../daisy_v2/wiki_skills.py) and check the image allowlist. Repeat resource, role isolation, browser and packaged-image checks.
