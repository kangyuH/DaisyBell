# Pi dispatcher entry

This command runs one isolated Pi session. It receives a v1 (local file) or v2 (remote MCP resource) JSON request on stdin, loads the SHA-256 verified dispatcher skill and exposes only the scoped Daisy MCP tools by default. The daemon checks the durable receipt separately.

## Installation

Install Node 20.6+ on the agent machine. Copy `package.json` and `package-lock.json` into a private dependency directory and run `npm ci --ignore-scripts --no-audit --no-fund` there. The entry checks the installed SDK version against the adapter version before loading the profile.

Use absolute paths for the command, the script, the dependency directory and the private profile. The arguments below are one example of a fixed command.

```text
/opt/node/bin/node /opt/entries/pi/session.mjs --prefix /opt/pi/deps --profile /opt/pi/private/profile.mjs
```

A local wrapper may supply these arguments. Keep credentials and model options out of command arguments and the daemon environment. Each invocation starts with a new workspace and temporary `HOME`. Resolve private files relative to the profile or by absolute path.

## Private profile

The profile is trusted executable code running as the agent. Keep it and its credentials outside the repository and restrict write access. Its default export receives the pinned SDK module. It returns an object or a promise of an object with `authStorage`, `modelRegistry`, `model`, `thinkingLevel` and `settingsManager`. Configure all five explicitly. The entry supplies the session manager, skill, tool list and prompt. Avoid writing to stdout or stderr.

This example reads Pi's own `auth.json`, `models.json` and `settings.json` beside the profile. Provide `defaultProvider`, `defaultModel` and `defaultThinkingLevel` in the private settings. The selected model must exist in the registry.

```js
import path from "node:path";
import { fileURLToPath } from "node:url";

export default function configure(sdk) {
  const dir = path.dirname(fileURLToPath(import.meta.url));
  const authStorage = sdk.AuthStorage.create(path.join(dir, "auth.json"));
  const modelRegistry = new sdk.ModelRegistry(authStorage, path.join(dir, "models.json"));
  const settingsManager = sdk.SettingsManager.create(process.cwd(), dir);
  const model = modelRegistry.find(
    settingsManager.getDefaultProvider(), settingsManager.getDefaultModel());
  const thinkingLevel = settingsManager.getDefaultThinkingLevel();
  return { authStorage, modelRegistry, model, thinkingLevel, settingsManager };
}
```

A profile can also register a provider programmatically and use Pi's in-memory settings. The provider endpoint, credentials, headers, model capabilities, token limits, thinking, compaction and SDK retry settings all belong to the Pi installation. Check the effective limit on the provider request when changing models. The SDK or provider can impose its own cap.

## Optional context access

A local operator may append one of these options immediately after the profile path in a trusted entry. A message, a run instruction and an MCP tool list cannot enable them.

- `--context-tools=live` enables Pi's native Bash and Read. The dispatcher skill limits their use to reading the bound Feishu chat through `lark-cli` and viewing temporary message images. **Bash can run arbitrary commands** and these instructions are behavioral. Use a dedicated runtime with the intended bot identity, filesystem and network access. The daemon creates a fresh HOME and a minimal PATH. Provision the CLI in that runtime separately. A personal login in the daemon user's home is unavailable.
- `--context-tools=archive /absolute/path/to/batch` enables Read within one trusted, immutable batch directory. Prepare `index.md` with relative paths to the messages, quotations and images available at the cutoff. Exclude other groups, later messages, later edits and credentials. Use one directory per batch and a model that accepts images. No shell or live CLI is enabled.

## Reporting

The entry returns one JSON object on stdout. Successful sessions report `status` of `ok` and exit zero. Errors report `status` of `error`, a stage and a short reason, with exit code one. After session creation, the report includes a session UUID and Pi usage counters. Input tokens include cache reads and writes. `request_retries` counts Pi auto-retry events. HTTP client retries and daemon attempts are separate. The session result omits model replies, credentials and raw error messages.

## Controlled acceptance

Run the following from the repository root with the pinned SDK installed. It uses a temporary loopback MCP service, SQLite ledger and synthetic model stream. It checks the actual output limit sent by Pi. The first attempt ends with `model_length` and no receipt. Updating only the local test profile allows the same runner to reclaim the run and record exactly one receipt. The same test covers default tools, native Bash and an archive with a readable image and rejected traversal and symlink reads.

```sh
PYTHONPATH=. python3 tests/daisy_agent/pi_profile_acceptance.py \
  --node /opt/node/bin/node --pi-prefix /opt/pi/deps
```
