# Dispatch from a reviewed Wiki release

A project can bind a published [DaisyWiki](https://github.com/kangyuH/DaisyWiki) release. A task still has one direct parent and one timeline. Delivery periods and domain pages give readers other ways to find it. Importing a publication creates no tasks.

## Bind a project

An editor reviews the vocabulary, the knowledge tree and the Wiki before publication. Use a private copy of the approved release with its original text and page metadata. Keep the export, service configuration and credentials outside the checkout. To export the current publication once, select its numeric version explicitly and use an existing read credential for that library.

```sh
python3 -m daisy_v2.export_wiki \
  --endpoint "$WIKI_MCP_URL" --token-file "$WIKI_READER_FILE" \
  --library atlas --version 1 --output "$PRIVATE_DIR/atlas-1.json"
```

The exporter checks the published directory, verifies the publication record again on the numeric directory for a historical edition, requests that same numeric version for each page and refuses redirects, inconsistent versions and existing output paths. The Core needs the exported file at startup. In a container, mount it read-only at the configured path. It does not need a Wiki token or a background synchronizer.

Example project configuration for a fictional studio

```json
{
  "bindings": [{"identity": "inbox", "chat_id": "studio", "mentions": ["desk", "editor"],
                "represented_bot": {"id": "desk", "name": "Desk"}}],
  "represented_user": {"id": "editor", "name": "Editor"},
  "time_zone": "Asia/Shanghai",
  "wiki": {"library": "atlas", "version": 1, "path": "/run/books/atlas-1.json"}
}
```

For Wiki dispatch, the project must configure `represented_user.id`. Use the person's Feishu user ID in the same namespace as the source messages. The optional name helps disambiguate the person. Bindings determine which messages trigger a batch. The represented user determines whose obligations the dispatcher should track. The two settings are independent.

Projects without a Wiki can also supply this identity. The first claim pins the identity and publication. A retry retains both, including their absence. A new claim of a previously unclaimed request uses the configuration then active. A manual rerun creates a new request. To adopt another release, select its exported file and version for the next service startup. A different payload for an installed version is rejected. Keep earlier exports for recovery. Historical pages stay in the ledger. For integrated workspaces see [project Wiki](project-wiki.md). Projects without either binding retain their existing knowledge and task-tree reads.

The optional `represented_bot` on a receiving binding identifies a second principal. Each binding on an integrated project with dispatch enabled needs an explicit bot ID. A mention list still controls wake-ups. Include both IDs there to trigger on either one. First claim freezes the chosen bot alongside the user. Neither is inferred from the channel or today's trigger settings. The same assignment addressed to both counts once. Ordinary triggers and batch membership still apply. A matching successful outbound send linked to a task appears with `context_only` and `outbound_task_ids`. Give that member a no-op and attribute the follow-up only to the new incoming request. The submission transaction rechecks delivery proof. See [the sending contract](guide.md#send-or-reply-from-a-task).

## Read and record evidence

- Read `run_context`, `project_context` and every page of `batch_context`. The Wiki context contains a short directory and up to eight task candidates. `complete` applies to the candidate list. Interpret platform milliseconds in the project's time zone (UTC by default).
- `wiki_lookup` accepts a short `query`, a `node_id`, or neither for the directory. Exact labels and aliases rank before partial and body matches. Directory and search pages contain up to 24 entries. A page read returns up to 4,096 characters of original text. Use the returned `next_offset` to continue.
- `task_candidates` accepts `query`, `delivery_period` and `node_id`. Filters intersect. Replies precede topic matches. Candidates can come from other topics. Inspect a candidate's events and sources with `task_detail`. A positive `limit` up to 50 shows recent events. Omit it for the full history.
- In a Dispatcher session, `message_context` is limited to the assigned topic or its anchor, in the same chat and identity, up to the batch cutoff. On Wiki runs, read only current members and references listed by `context_links` on messages or `context_sources` on task events. The latter is a subset of the event's historical sources. A cross-topic candidate, a root without a topic, or a later message may be outside that scope. Use visible task evidence and report missing evidence honestly. These hints do not extend read or attribution rights. `dispatch_result` accepts only the current run ID. For a manual rerun, check `run_context.previous_receipt` for the earlier decision.
- A new dispatch event can carry `knowledge_ids` for actual domains, `wiki_refs` for evidence, a short `basis` for reviewers, a `delivery_period` in the project's vocabulary and a `knowledge_gap`. Both page lists accept up to 12 unique IDs from the same pinned release. A deadline alone gives no period. A reference alone gives no domain. A reader can check the actual source clauses independently of the model's interpretation.
- Use `parent_id` for an existing parent or `parent_ref` for one created in this decision. Each parent needs its own accountable result. The general Skill forbids moving existing tasks in ordinary dispatch. The server continues to support existing correction and manual rerun paths.
- Labels from active events accumulate at task scope. Corrections remove superseded events from the indexes. A corrected dispatch event should state its applicable links again. A reused event keeps its original links and version. A task can match a period and a domain evidenced by separate active events. Developer `search_tasks` accepts `delivery_period` and the pair `library` + `node_id`.
- An unchanged library and page ID preserve discoverability across releases. Give a new concept a fresh ID. A split or merge does not remap old evidence automatically. Keep the old node available for review and resolve ambiguous mappings with the editor.

In the reader, select **按交付** or **按领域** when the snapshot has those associations. The task ID, parent, source excerpts and events are shared across views. Search also matches period labels and domain aliases. Expand **建项依据** or **分发依据** for the originating batch, cited pages and that run's Wiki directory. Review skipped work under **消息**. The read-only historical endpoint is `GET /api/projects/{project}/runs/{run}/wiki/{node}/{offset}`. Use `$directory` as the node for the directory.

## Reproduce the checks

Run the deterministic service and browser example from the repository root. The second command needs Node, Playwright and Chromium. The fixture uses synthetic decisions to check data integrity. Its output measures the byte size of a fixed series of reads. These numbers do not measure model accuracy or model token use.

```sh
python3 -m acceptance.wiki_example
python3 -m acceptance.wiki_example --browser
```

For a real paired trial, use a separate private output directory and a reviewed native registry with exactly one entry supporting remote Skills. Pin the executable, model, parameters, SDK and external profile separately. A registry digest alone cannot detect changes behind its paths. Keep the model process isolated from production storage, other runs, platform integrations, answer keys and operator notes. No platform configuration is needed. This command can consume model quota.

```sh
python3 -m acceptance.wiki_replay --registry "$REGISTRY" --output "$TRIAL" check 1
python3 -m acceptance.wiki_replay --registry "$REGISTRY" --output "$TRIAL" S01 1
```

Review the [gate criteria](../acceptance/wiki_review.md) before continuing. Each command runs **one pair**, in alternating order and separate ledgers. Inspect the two sides of `$TRIAL/<case>/<step>.blind.json` and record the judgment before revealing `key.json`, the per-arm subdirectories or the native logs. Redirect native logs to a private file when blinding. The base Skill is loaded by both sides. B receives [one Markdown supplement](../acceptance/periodic.md). The Core image does not include this supplement.

Start at step 1 in each [scenario](../acceptance/wiki_cases.py). Within a scenario, each side sees only its own earlier decisions and the input through that batch. The harness restores observed batch membership independently of mention triggers. It stores receipts, source spans, read sizes, call errors and parent changes. The output contains private operational records. Never commit it. A new experiment requires a separate directory. The operator evaluates the stop conditions before issuing another command.

The synthetic checks cannot establish performance on held-out conversations. Plan and evaluate any authorized historical windows separately. See [the trial report](wiki-trial.md) for the scope of the current evidence.
