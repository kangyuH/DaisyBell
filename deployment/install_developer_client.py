"""Connect a workspace to Daisy MCP. Opt in to legacy local files with --project."""
import argparse
import base64
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import tempfile
from urllib.parse import urlsplit

PACKAGE = Path(__file__).resolve().parents[1] / "daisy_agent"
SERVER = "daisy_developer"
TOKEN_ENV = "DAISY_DEVELOPER_TOKEN"


def as_json(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def has_connection(servers, expected):
    """Leave host policies and local server names intact. Never replace credentials."""
    if SERVER in servers and servers[SERVER].get("url") != expected["url"]:
        raise ValueError("Existing daisy_developer MCP configuration differs")
    for server in servers.values():
        if server.get("url") == expected["url"]:
            if all(server.get(key) == value for key, value in expected.items()):
                return True
            raise ValueError("Endpoint already configured with different authentication")
    return False


def codex_config(existing, url):
    if existing.strip():
        try:
            import tomllib
        except ImportError:
            import tomli as tomllib  # Python 3.10
        servers = tomllib.loads(existing).get("mcp_servers", {})
        if has_connection(servers, {"url": url, "bearer_token_env_var": TOKEN_ENV}):
            return existing
    return (existing + ("\n" if existing else "") + "[mcp_servers." + SERVER + "]\nurl = "
            + json.dumps(url) + '\nbearer_token_env_var = "' + TOKEN_ENV + '"\n')


def hook_command(script):
    args = [sys.executable, str(script)]
    if os.name == "nt":
        # Codex may use cmd.exe or PowerShell. Cursor desktop uses PowerShell.
        # EncodedCommand keeps literal paths valid under both outer shells.
        script = "& " + " ".join("'" + part.replace("'", "''") + "'" for part in args)
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        return "powershell.exe -NoProfile -NonInteractive -EncodedCommand " + encoded
    return shlex.join(args)


def cursor_config(existing, url):
    config = json.loads(existing or "{}")
    servers = config.setdefault("mcpServers", {})
    server = {"url": url, "headers": {"Authorization": "Bearer ${env:DAISY_DEVELOPER_TOKEN}"}}
    if has_connection(servers, server):
        return existing
    servers[SERVER] = server
    return as_json(config)


def check_paths(*paths):
    for path in paths:
        if path.resolve() != path:
            raise ValueError("Refusing to follow a symlink in project setup: " + str(path))


def legacy_files(workspace, client, project, url):
    folder = workspace / ("." + client)
    support = folder / "daisy-developer"
    skill_dir = workspace / (".agents" if client == "codex" else ".cursor") / "skills"
    skill = skill_dir / "daisy-developer/SKILL.md"
    hook = support / "start.py"
    hook_config = folder / "hooks.json"
    check_paths(skill, hook, support / "developer.json", hook_config)
    hooks = json.loads(hook_config.read_text(encoding="utf-8")) if hook_config.exists() else {}
    entry = {"command": hook_command(hook), "timeout": 6}
    if client == "codex":
        entry = {"hooks": [{"type": "command", **entry}]}
        event = "SessionStart"
    else:
        hooks.setdefault("version", 1)
        event = "sessionStart"
    entries = hooks.setdefault("hooks", {}).setdefault(event, [])
    if entry not in entries:
        entries.append(entry)
    return {
        skill: (PACKAGE / "skills/daisy-developer/SKILL.md").read_bytes(),
        hook: (PACKAGE / "developer_start.py").read_bytes(),
        support / "developer.json": as_json({"url": url, "client": client, "project": project}).encode(),
        hook_config: as_json(hooks).encode(),
    }


def install(workspace, client, project=None, url=None):
    """Retain the previous four-argument form for projects using the startup hook."""
    workspace = Path(workspace).resolve(strict=True)
    if not workspace.is_dir() or workspace == Path.home().resolve():
        raise ValueError("Select a project workspace directory")
    if client not in ("codex", "cursor"):
        raise ValueError("Specify a supported client")
    endpoint = urlsplit(url)
    if not endpoint.hostname or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment:
        raise ValueError("Specify a developer MCP endpoint URL without credentials, query or fragment")
    if endpoint.scheme != "https" and not (endpoint.scheme == "http" and endpoint.hostname in
                                          {"localhost", "127.0.0.1", "::1"}):
        raise ValueError("Use HTTPS for remote MCP or HTTP through a loopback tunnel")
    if project is not None and not project.strip():
        raise ValueError("Specify a project or omit --project for MCP only")
    mcp_config = workspace / (".codex/config.toml" if client == "codex" else ".cursor/mcp.json")
    check_paths(mcp_config)
    existing = mcp_config.read_bytes().decode("utf-8") if mcp_config.exists() else ""
    config = codex_config(existing, url) if client == "codex" else cursor_config(existing, url)
    contents = {mcp_config: config.encode()}
    if project is not None:
        contents.update(legacy_files(workspace, client, project, url))
    for path, data in contents.items():
        if path.exists() and path.read_bytes() == data:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(dir=path.parent)
        pending = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as out:
                out.write(data)
            if path.exists():
                pending.chmod(stat.S_IMODE(path.stat().st_mode))
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--client", required=True, choices=("codex", "cursor"))
    parser.add_argument("--url", required=True)
    parser.add_argument("--project", help="Opt in to the legacy project skill and read-only startup hook")
    args = parser.parse_args()
    try:
        install(args.workspace, args.client, args.project, args.url)
    except (OSError, ValueError, ImportError) as exc:
        parser.exit(1, "Setup failed: " + str(exc) + "\n")
    print(f"{args.client} workspace configured for Daisy MCP. "
          f"Set {TOKEN_ENV} in the host environment and open the trusted workspace.")
    if args.project is not None:
        print("Legacy project skill and read-only startup hook installed.")
    if args.project is not None and args.client == "codex":
        print("Review the SessionStart hook in /hooks on first use.")


if __name__ == "__main__":
    main()
