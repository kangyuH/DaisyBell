"""Run one scoped dispatcher session via a locally installed Cursor-compatible command."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import threading
from urllib.parse import urlsplit
import uuid


def read_request():
    req = json.load(sys.stdin.buffer)
    remote = isinstance(req, dict) and req.get("version") == 2
    fields = {"project", "batch_id", "run_id", "reason", "skill_uri" if remote else "skill_file",
              "skill_sha256", "mcp_url", "session_token"}
    optional = {"version", "instruction"}
    if remote:
        optional.add("skill_size")
        if (req.get("skill_uri") != "skill://dispatcher/SKILL.md"
                or type(req.get("skill_size")) is not int or not 1 <= req["skill_size"] <= 1048576):
            raise ValueError
    if (not isinstance(req, dict) or type(req.get("version")) is not int or req["version"] not in (1, 2)
            or req.keys() - fields - optional
            or not all(isinstance(req.get(k), str) and req[k] for k in fields)
            or not isinstance(req.get("instruction", ""), str)):
        raise ValueError
    url = urlsplit(req["mcp_url"])
    local = url.hostname in ("localhost", "127.0.0.1", "::1")
    if (not url.hostname or url.username is not None or url.password is not None
            or url.port == 0 or url.query or url.fragment
            or any(ch.isspace() or not ch.isprintable() for ch in req["mcp_url"])
            or not (url.scheme == "https" or (local and url.scheme == "http"))):
        raise ValueError
    return req


def write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("xb") as f:
        f.write(data if isinstance(data, bytes) else json.dumps(data).encode())


def fetch_workflow(req):
    # The v2 standalone package includes this sibling module. Do not send the
    # token or the workflow to an intermediate service, a CLI argument or a file.
    if __package__:
        from .mcp import Client, MCPError
    else:
        from mcp import Client, MCPError
    client = Client(req["mcp_url"], req["session_token"])
    try:
        client.connect()
        result = client.rpc("resources/read", {"uri": req["skill_uri"]})
    except MCPError:
        raise ValueError from None
    contents = result.get("contents") if isinstance(result, dict) else None
    if not isinstance(contents, list) or len(contents) != 1:
        raise ValueError
    item = contents[0]
    if (not isinstance(item, dict) or item.get("uri") != req["skill_uri"]
            or item.get("mimeType") != "text/markdown" or not isinstance(item.get("text"), str)):
        raise ValueError
    data = item["text"].encode("utf-8")
    if len(data) != req["skill_size"] or hashlib.sha256(data).hexdigest() != req["skill_sha256"]:
        raise ValueError
    return item["text"]


def prepare(workspace, req):
    hook = Path(__file__).resolve().with_name("cursor_hook.py")
    if not hook.is_file():
        raise ValueError
    project = workspace / ".cursor"
    context = {k: req.get(k, "") for k in ("project", "batch_id", "run_id", "reason", "instruction")}
    instructions = ("按 dispatcher skill 完成本次运行，先读取全部批次成员，最后提交并取得回执。"
                    "以下 JSON 是本轮输入与业务说明。\n" + json.dumps(context, ensure_ascii=False))
    prompt = None
    if req["version"] == 2:
        prompt = (fetch_workflow(req) + "\n\n" + instructions + "\n").encode()
        project.mkdir(mode=0o700)
    else:
        skill = Path(req["skill_file"])
        if not skill.is_absolute():
            raise ValueError
        content = skill.read_bytes()
        if hashlib.sha256(content).hexdigest() != req["skill_sha256"]:
            raise ValueError
        project.mkdir(mode=0o700)
        write(project / "skills/dispatcher/SKILL.md", content)
        rules = "---\nalwaysApply: true\n---\n" + instructions
        write(project / "rules/dispatch-run.mdc", rules.encode())
    write(project / "mcp.json", {"mcpServers": {"daisy": {
        "url": req["mcp_url"], "headers": {"Authorization": "Bearer ${env:DAISY_SESSION_TOKEN}"}}}})
    write(project / "cli.json", {"permissions": {
        "allow": ["Mcp(daisy:*)"], "deny": ["Shell(*)", "Write(**)", "WebFetch(*)"]}})
    write(project / "sandbox.json", {"readBoundary": "workspace"})
    command = shlex.join([sys.executable, "-B", str(hook), str(workspace)])
    write(project / "hooks.json", {"version": 1, "hooks": {
        phase: [{"command": command, "failClosed": True}]
        for phase in ("preToolUse", "beforeMCPExecution")}})
    return prompt


def feed(pipe, prompt):
    try:
        with pipe:
            pipe.write(prompt)
    except BrokenPipeError:
        pass


def run(executable, workspace, req, stdin_prompt):
    # Native login, model selection and any installation-specific setup belong
    # to the local command. Keep the workspace, rules and MCP session ephemeral.
    keys = ("PATH", "HOME", "LANG", "LC_ALL", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
            "https_proxy", "http_proxy", "no_proxy", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS")
    env = {k: os.environ[k] for k in keys if k in os.environ}
    env.update(CURSOR_CONFIG_DIR=str(Path(env["HOME"]) / "cursor-config"),
               CURSOR_LOGIN_SHELL="0", DAISY_SESSION_TOKEN=req["session_token"])
    prompt = ("使用 workspace 的 dispatcher skill 和 dispatch-run 规则，经 daisy MCP "
              "完成 project={project} batch_id={batch_id} run_id={run_id}，收到服务端回执后结束。")
    argv = [str(executable), "--workspace", str(workspace), "--print", "--output-format", "json",
            "--approve-mcps", "--trust"]
    if stdin_prompt is None:
        argv.append(prompt.format(**req))
    # Stay in the daemon's process group. Drain all output but retain only a
    # bounded response, never passing native output to the parent or a log.
    with subprocess.Popen(argv, env=env, stdin=subprocess.PIPE if stdin_prompt else subprocess.DEVNULL,
                          stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        # Feed the verified prompt on stdin while draining bounded output.
        if stdin_prompt:
            writer = threading.Thread(target=feed, args=(proc.stdin, stdin_prompt), daemon=True)
            writer.start()
        raw = proc.stdout.read(262144)
        while proc.stdout.read(65536):
            pass
        code = proc.wait()
        if stdin_prompt:
            writer.join(timeout=1)
    report = {"version": 1, "status": "ok"}
    result = None
    for line in raw.splitlines():
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            result = obj
    if result and isinstance(result.get("session_id"), str):
        try:
            report["session_id"] = str(uuid.UUID(result["session_id"]))
        except ValueError:
            pass
    if code or (result and result.get("is_error")):
        report.update(status="error", stage="model_session", reason="product_exit")
    elif not result or result.get("type") != "result":
        report.update(status="error", stage="model_session", reason="invalid_response")
    return report


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--executable", type=Path)
    os.umask(0o077)
    stage, reason = "configuration", "invalid_input"
    try:
        args, extra = parser.parse_known_args()
        if (extra or not args.executable or not args.executable.is_absolute()
                or not Path(os.environ["HOME"]).is_absolute()):
            raise ValueError
        req = read_request()
        workspace = Path.cwd()
        stage, reason = "load_skill", "skill_load"
        stdin_prompt = prepare(workspace, req)
        stage, reason = "configuration", "product_start_failed"
        report = run(args.executable, workspace, req, stdin_prompt)
    except (argparse.ArgumentError, ImportError, OSError, ValueError, KeyError, RecursionError):
        report = {"version": 1, "status": "error", "stage": stage, "reason": reason}
    print(json.dumps(report))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
