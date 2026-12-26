# Run Codex on a paired Docker device

A Runner represents one trusted Linux device. It opens an outbound HTTPS event stream to one Core origin. A browser subscribes to Core independently. An idle device has one Runner and no per-conversation container. A new manual instruction starts a container, resumes the recorded thread when present and removes the container at the end.

## Before pairing

- Use a trusted operator account with Docker access. Anyone controlling the Docker daemon can affect the host. Never expose its socket, SSH keys or the host login directory to the container.
- Provision an immutable local Linux image with Python 3, a usable shell and the commands needed by the project. Select it by local image ID. The Runner never pulls an image. Verify the standalone Codex executable, the model catalog and a Responses provider that accepts a bearer credential from a file on the host. The Runner supports SSE responses, not a browser login or interactive OAuth.
- Provision a separate private directory for task spaces, owned by the executing user with mode 0700. Keep it outside every project path. The task files, uploaded attachments and per-session native history are persistent. Arrange storage limits and retention on the host.
- Use a dedicated random device credential with 256 bits of entropy encoded as unpadded base64url (43 characters). Put only its lowercase SHA-256 hex digest in Core. Keep the credential in the Runner's private config. Keep human, model, device and developer credentials separate. To revoke a device, remove its digest and close the previous Core process and device connection.
- The device and selected model receive task context. Review the allowed project files and applicable data policy before sending an instruction. External read-only protects against writes. It does not prevent the model from reading mounted files.

## Core registration

Add a device to the private [task session registry](task-sessions.md). The following placeholders need local values.

```json
{
  "task_sessions": {
    "devices": {
      "desk": {
        "label": "Example workstation",
        "roots": ["/srv/task-files"],
        "runner_sha256": "<digest of the separate device credential>",
        "models": {"example-model": ["high", "low"]}
      }
    },
    "projects": {
      "paper": {
        "directories": {"desk": "/srv/projects/paper"},
        "default_device": "desk",
        "default_agent": "codex",
        "source_only": ["desk"]
      }
    }
  }
}
```

The project must already exist in Core. Omit local executable settings, network flags and transport argv for this device. Give a human operator only the projects they need and the permissions `read` and `task_sessions`. Use `session_admin` separately to edit defaults. Neither a developer MCP token nor a device token grants access to a human conversation.

## Device configuration

Build from the reviewed checkout with `python3 -m deployment.build_runner /private/build/runner.pyz`. Verify the artifact hash during transfer. The zipapp contains the Runner, the shared Codex stdio adapter and the license. The device requires Python 3.11 or newer. Install the following as an operator-owned mode 0600 file. Keep all runtime files outside task and project directories.

```json
{
  "origin": "https://example.invalid",
  "credential": "<device credential>",
  "device": "desk",
  "roots": ["/srv/task-files"],
  "image": "sha256:<local image ID>",
  "codex": "/opt/agent/bin/codex",
  "models": {"example-model": ["high", "low"]},
  "catalog": "/opt/agent/runtime/models.json",
  "provider_url": "https://model.example.invalid/v1",
  "provider_credential": "/opt/agent/private/model-token",
  "projects": {
    "paper": {
      "mounts": ["/srv/projects/paper"],
      "sources": ["lib", "tools"],
      "allow_write": false
    }
  }
}
```

The Runner compares device, project, root, ordered mount list and source-view selection on every command. Models and reasoning levels must be approved locally. When using `sources`, list existing top-level directories. The Runner projects selected regular Python, SQL and Markdown files into a temporary view for each turn. Hidden paths, links, oversized files, selected data directories and common credential patterns are excluded. This filter cannot detect every secret. Review the source roots independently. Only the filtered view is mounted at both `/project` and the original path. The device refuses writable source views, including for a Core operator with write privileges.

For an explicitly approved full directory, omit both `sources` on the device and its entry in `source_only` on Core. The first mount is the project. Further mounts must match the project's ordered external list. Writes require local `allow_write: true`, the human `session_write` permission and a confirmed workspace change while idle. Keep all sockets, private data and credentials out of direct mounts. Never reuse an existing device ID for a different machine.

```sh
python3 -IB runner.pyz --config /private/runner.json --check
python3 -IB runner.pyz --config /private/runner.json
```

The first command checks the executable and mounts locally without a model call. The second runs in the foreground. Stop it with Ctrl+C or SIGTERM. No boot installation is performed.

## Transport and containment

1. Route authenticated `GET /api/runner/events` and `POST /api/runner/claim` and `/api/runner/report` to the same Core process. Preserve Authorization, restrict ingress to TLS and avoid response buffering. A single SSE connection carries only opaque offers and cancellation notices. Heartbeat comments keep the connection observable. Reconnects back off to 60 seconds.
2. An offer can be claimed once. Core releases only the selected operation and its inputs, including turn files if present. Reports are ordered and scoped to that connection and ticket. There is no general command or Docker argument interface. A lost connection invalidates its offers. Check the workspace after an uncertain turn. No automatic replay occurs.
3. Allow the separate human session POST routes and their streaming `watch` response. Permit requests up to 8 MiB for the encoded attachments. Configure the reverse proxy to close upstream connections after rejected requests with unread bodies. Do not log tokens, prompts, reports or file contents.
4. Docker runs as the device user's UID/GID with no added groups, no capabilities, no host network and a read-only image. The workspace and native session directory persist. Temporary home, config and source view are rebuilt per turn. A turn-local relay on container loopback uses a Unix socket for the fixed Responses route. The host injects the provider credential. Prefer a TLS provider on a trusted network. Other network destinations are unavailable to the container.
5. Validate with a synthetic task first. Check file uploads, same-thread resume, sharing files across distinct conversations, rejected writes, interruption, reconnect and final container cleanup. A successful online probe checks the executable but cannot guarantee model availability.
