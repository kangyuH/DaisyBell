# Manual task conversations

Select a task in the reader, then open **关联会话**. Existing developer references keep their copy action. A managed conversation opens a dialog where you can send a turn, interrupt it, or close the window and return later. Creating a conversation allocates a workspace if needed. Codex runs only after a person sends an instruction.

## Ownership

| Owner | Scope and decisions |
| --- | --- |
| Device | Available agents (currently Codex), approved storage roots, executable locations, model choices, runtime profile and network policy. A root change applies to future spaces. |
| Project | Directory per device, optional additional mounts on that device, preferred device and agent. Defaults preselect the form. Each session pins the selected device. |
| Task | Existing ledger identity, evidence and human-confirmed handoffs. Task IDs are project-local, so the full task reference always includes the project. |
| Workspace | One per device and full task reference. Shared task files, external read-only setting, access revision and at most one active turn. No cross-device file transfer. |
| Session | Its own transcript, model/effort choices and native thread. Several sessions may share the workspace. |
| Turn | One prompt, uploaded files, resolved settings, streaming output and final result. A closed browser leaves the turn alone. |

The module lives under `daisy_v2/sessions`. The project Wiki and the dispatcher keep their existing stores and permissions. Manual turns do not create dispatch requests, claim leases, mutate task status, deliver messages or import legacy transcripts. The task tool reads through the developer task projection. It takes no caller-selected project, task or credential.

## Private configuration

The feature is off by default. Add the following optional section to a **private** instance configuration with a matching existing project. The example registers a disconnected device. Never put real registrations, access tokens, host settings or model credentials in this repository.

```json
{
  "task_sessions": {
    "devices": {
      "desk": {
        "label": "Example workstation",
        "roots": ["/srv/task-files", "/mnt/task-files"],
        "codex": "/opt/agent/bin/codex",
        "bwrap": "/usr/bin/bwrap",
        "profile": "/opt/agent/profiles/example.toml",
        "network": false,
        "models": {"gpt-5.3-codex": ["low", "medium", "high"]}
      }
    },
    "projects": {
      "paper": {
        "directories": {"desk": "/srv/projects/paper"},
        "external": {"desk": ["/srv/reference/paper"]},
        "default_device": "desk",
        "default_agent": "codex"
      }
    }
  }
}
```

Grant only trusted human operators the following explicit permissions, scoped to their authorized projects.

| Grant | Capability |
| --- | --- |
| `read` and `task_sessions` | View managed conversations, start and interrupt turns, upload files, confirm handoffs and restore external read-only. This includes running code in the workspace. |
| `session_write` in addition | After confirmation, allow writes to every configured external mount of this workspace. This grant is also required to send a turn while writable. |
| `session_admin` in addition | Change project defaults. Selecting a device root from the approved list also requires access to every project bound to the device. |

Changing a root never moves an existing workspace. Removing its approved root or changing the mount set blocks further use until an operator reconciles the binding. Do not repurpose a device ID for another machine. Keep workspace parents private to the executor, outside the mounted project, reference and runtime paths. Use real pre-existing directories without symbolic links, nested private filesystems, secrets or control sockets. Do not point a mount at an entire home directory.

## Execution options

Choose one executor per device. The [HTTPS Runner](runner.md) uses an outbound connection and disposable Docker containers. It can present a filtered read-only source view. A disconnected Runner never falls back to the Core host.

### Local or operator-provided argv transport

- Missing `transport` means registered only. An explicit empty argv (`"transport": []`) runs locally on a suitably isolated Linux executor. An operator-provided nonempty argv prefixes each absolute command. It must preserve argv and binary stdin/stdout verbatim, wait for completion, propagate exit codes and terminate the remote process group on disconnect. A shell command string or raw SSH command line does not provide this contract. This transport does not start a Runner or provision credentials.
- The Bubblewrap executor needs an unprivileged user, a merged `/usr` layout, standard Linux utilities including `flock`, `find`, `realpath` and `dd`, a standalone Codex executable, and Bubblewrap with `--disable-userns`. The stock Core image serves the UI and API. It does not include these execution dependencies. A registry alone cannot launch a model.
- On explicit discovery, the service verifies the paths and performs a short sandboxed version check. Online reports this preflight only. It does not assert provider access or model availability. Missing isolation fails closed. There is no unsandboxed fallback.
- The sandbox starts in writable `/workspace`. `/project` and the original configured paths resolve to the selected mounts. Runtime files remain read-only. A private session directory holds native rollouts. Temporary home, process and device namespaces are recreated each turn. The read-only switch covers **external data mounts**, including writes through their aliases. It cannot retract completed writes, prevent reads or grant network access.
- The runtime profile is mounted read-only as `/agent/config.toml`. Use a dedicated credential-free profile and a separately controlled model endpoint. Do not expose a personal login, unrelated MCP connections, tokens, arbitrary hooks or private gateway configuration. `network: false` isolates networking. Explicitly enabling it shares the device network with the process and its tools, so arrange separate egress controls first. File permissions never replace egress controls.
### Both executors

- One Codex app-server speaks stdio per turn. The adapter starts or resumes only the recorded thread and supplies a read-only `daisy_task_detail` dynamic tool. Its bounded task view includes recent events with source IDs and up to eight confirmed summaries with provenance. No personal MCP credential enters the runtime. Unrecognized server requests, including approval requests, are denied. Missing native history is visible and never silently replaced. A person can start another conversation in the workspace.
- The first upload is part of a turn. Up to five nonempty files totaling 4 MiB are named with an opaque turn prefix to prevent overwrites. Top-level file discovery is limited to 100 names. The ledger retains prompts, responses, file manifests, handoffs and setting changes. Workspace contents and native history remain on the device. Treat both as private records and arrange retention separately.

## Failure handling and verification

Human commands use `POST /api/projects/{project}/sessions/{action}`. All require the full task scope. Creation and send use actor-scoped request keys. Retry an ambiguous request with the same key and identical body. A stale permission revision or busy workspace returns a conflict. To change access during a turn, explicitly interrupt it and wait for termination first.

A browser reads authenticated NDJSON from `watch`. A new subscription gets the current text and subsequent changes. Disable proxy buffering for this route and allow a long response. No session tokens are placed in URLs. The service has one execution owner per ledger. On restart it records unfinished turns as indeterminate and never resends them. Check files before retrying. Running work has a 30-minute protocol deadline. Close and reap the child on errors or timeout.

Run the unit suite and either optional acceptance check in a disposable environment with fictitious data.

```sh
python3 -m unittest discover -q
# Requires Node, Playwright and Chromium. Uses a simulated device.
python3 -m acceptance.task_sessions
# Isolated Linux with only loopback available. Uses a simulated provider and real local executables.
python3 -m acceptance.task_session_runtime --codex /opt/agent/bin/codex --bwrap /usr/bin/bwrap
```

The adapter targets the [Codex app-server protocol](https://developers.openai.com/codex/app-server/) and the [Bubblewrap command interface](https://manpages.debian.org/unstable/bubblewrap/bwrap.1.en.html). Recheck dynamic tools, resume, token usage, cancellation and mount enforcement before adopting a different runtime version.
