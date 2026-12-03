# Daisy V2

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
| Native adapters | Start the chosen native product with a scoped workspace, skill and remote tools | Cursor CLI uses its own account. Pi uses the pinned SDK and agent-side DeepSeek key. The product owns its model/tool loop. |
| Dispatcher skill and project knowledge | Common processing procedure and independently supplied versioned business rules | The agent reads the full batch and current task tree, submits source-backed actions or a reason for each no-op. |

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

## Run a dispatcher on an agent machine

Provision a daemon token restricted to its project. For a remote service use HTTPS or a loopback SSH tunnel. Configure `DAISY_MCP_URL`, `DAISY_DAEMON_TOKEN_FILE` and `DAISY_DISPATCHER_RUNTIME` in this daemon's private environment file. Runtime options are `pi` and `cursor-cli`. Configure the following only on the agent machine.

- Pi requires Node 20.6+ and the pinned Pi package. Create a private dependency prefix, copy `daisy_agent/pi/package.json` and its lockfile there and run `npm ci --ignore-scripts --no-audit --no-fund`. Set `DAISY_NODE`, `DAISY_PI_PREFIX` and `DEEPSEEK_API_KEY`.
- Cursor CLI requires an authenticated native installation. Set `DAISY_CURSOR` to the executable and optionally `DAISY_CURSOR_MODEL`. The adapter creates a scoped workspace and makes the run's MCP tools available to the product.

```bash
python3 -m daisy_agent.daemon --project sample --runtime cursor-cli --once
python3 deployment/install_unit.py service --config "$HOME/daisy-state/example/config.json"
python3 deployment/install_unit.py dispatcher --project sample --env-file "$HOME/daisy-state/dispatcher.env"
```

Add `--provider-env-file /private/provider.env` to the dispatcher unit to load a dedicated model key. The service and dispatcher units can live on different machines. The install command enables and starts one user unit. For an unattended deployment the user service manager must survive logout. Check `systemctl --user status daisy-v2-service daisy-v2-dispatcher` and `loginctl show-user "$USER" -p Linger`. Restart the dispatcher after changing its runtime or credentials.

## Control the dispatcher from the workbench

The project operator can enable Debug in the WebUI and confirm the prompt to expose the dispatcher controls. The human token requires the explicit `dispatcher` permission. The instance builder grants this to the initial operator. For an existing instance, add the permission to the intended operator's configuration and reload the service.

The executor menu selects Pi or Cursor CLI for the next claim in the selected project. Before an operator chooses one, the daemon's startup setting applies. Both products must be available on the agent machine. An active session keeps its executor until it finishes.

Pause prevents new claims while the current work finishes. Play resumes automatic claims. While paused, Next batch grants one eligible request to the project's daemon and leaves the queue paused afterwards. The control is disabled while work is in flight or the queue is empty. Pausing preserves the operator's browsing position. Play, Next batch and executor changes bring the workbench to the end of the timeline and show the current ledger. The original timeline arrows still browse history.

Dispatcher settings survive a service restart. Closing Debug leaves both the selected executor and the queue state in place. Run a project-scoped daemon for each project that accepts work.

## Connect an authorized Feishu chat

Set `DAISY_LARK_CONFIG` to a private JSON file for the ingress process and for the service when enabling live history or sending. The top-level `identities` map contains an entry per configured identity, with `chats` (allowed chat IDs), optional `profile`, `as`, `read_history` and `send`. Specify `executable` at the top level if the CLI is outside the usual user installation. Use the trusted structured mention identity in the service configuration. Real sending requires both a sender permission and an enabled Feishu binding.

```bash
python3 -m daisy_lark.consumer --service http://127.0.0.1:8090 \
  --identity sample-bot --token-file "$HOME/daisy-state/example/ingress.token" \
  --spool "$HOME/daisy-state/ingress-spool.sqlite3"
```

The CLI subscribes to event pushes. The consumer persists incoming envelopes in a local spool and forwards them in order. To run unattended, use `deployment/install_unit.py ingress` with the same `--identity`, `--token-file`, `--spool`, a `--url` and the private `--env-file`. The daemon polls Daisy's queue independently of Feishu.

## Delivery and acceptance

1. Verify the selected frozen reference and the synthetic domain tests. Exchange private reference material out of band and keep it outside the checkout.
2. Exercise ingress, scoped reads/writes, task versions, lease competition, failed/cancelled attempts, manual corrections and reruns through the service contracts. Browsers and agents use the same database-backed domain rules.
3. Exercise the native runtimes on separate clean ledgers using synthetic input. Verify event sources, per-message receipts and final queue confirmation. For a private frozen projection, the replay driver resubmits recorded decisions and compares the durable result. This tests service parity independently of model judgement.

```bash
python3 -B -m unittest discover
PYTHONPATH=. python3 tests/daisy_agent/native_acceptance.py --runtime pi --controlled-model
PYTHONPATH=. python3 tests/daisy_agent/native_acceptance.py --runtime cursor-cli
PYTHONPATH=. python3 tests/daisy_agent/native_acceptance.py --runtime pi
PYTHONPATH=. python3 tests/daisy_agent/native_acceptance.py --runtime cursor-cli --case split
PYTHONPATH=. python3 tests/daisy_agent/native_acceptance.py --runtime pi --case split
python3 acceptance/replay_reference.py /path/to/private/reference-input
```

The controlled-model Pi run uses the real SDK, MCP and SQLite with deterministic responses. The other two product runs require their respective live accounts. The reference driver reads `reference.json` (the frozen exporter projection without private attempt traces) and `expected.json` (the independent aggregate acceptance record). It uses a fresh temporary instance by default. Supply `--keep-instance` with a new private directory and `--port` to retain a reviewable local instance. Keep customer records, account identifiers, credentials, provider transcripts, databases and fixture projections outside the Git history.
