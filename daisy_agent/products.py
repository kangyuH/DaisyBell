"""Native product startup only; scheduling and business writes belong to their owners."""
import json
import os
from pathlib import Path
import shlex
import sys
import signal
import subprocess
import tempfile
from urllib.parse import urlsplit

PACKAGE = Path(__file__).resolve().parent
SKILL = PACKAGE / "skills" / "dispatcher" / "SKILL.md"


def private_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path,"x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as handle:
        handle.write(text)


def prompt_for(claim):
    context = {field: claim.get(field) for field in
               ("project", "batch_id", "run_id", "reason", "instruction")}
    return ("按 dispatcher skill 完成这次运行，先读取全部批次成员，最后提交并取得回执。"
            "以下 JSON 是本轮输入与业务说明。\n" + json.dumps(context, ensure_ascii=False))


def product_environment():
    # Scheduling credentials, Feishu credentials and service paths stay outside both products.
    names = ("PATH", "LANG", "LC_ALL", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
             "https_proxy", "http_proxy", "no_proxy", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS")
    return {k: os.environ[k] for k in names if k in os.environ}


def pi_environment():
    # Never forward a direct provider key to a configured gateway.
    if "DAISY_PI_BASE_URL" not in os.environ and "DAISY_PI_API_KEY" not in os.environ:
        key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        if not key:
            raise ValueError("missing_model_key")
        return {"DEEPSEEK_API_KEY": key}

    base_url = os.environ.get("DAISY_PI_BASE_URL", "").strip().rstrip("/")
    key = os.environ.get("DAISY_PI_API_KEY", "").strip()
    if not key:
        raise ValueError("missing_model_key")
    try:
        parsed = urlsplit(base_url)
        local = parsed.hostname in ("127.0.0.1", "::1", "localhost")
        if (not parsed.hostname or parsed.username is not None or parsed.port == 0
                or "?" in base_url or "#" in base_url or "\\" in base_url
                or any(ch.isspace() or not ch.isprintable() for ch in base_url)
                or not (parsed.scheme == "https" or (parsed.scheme == "http" and local))):
            raise ValueError
    except ValueError:
        raise ValueError("invalid_model_endpoint") from None
    return {"DAISY_PI_BASE_URL": base_url, "DAISY_PI_API_KEY": key}


def prepare(work, runtime, config, url, claim):
    prompt = prompt_for(claim)
    env = product_environment()
    env["HOME"] = str(work / "home")
    Path(env["HOME"]).mkdir(mode=0o700, parents=True, exist_ok=True)
    cwd = work / "workspace"
    cwd.mkdir(mode=0o700)
    if runtime == "pi":
        env.update(pi_environment())
        request = {"url":url, "token":claim["session_token"], "prefix":str(Path(config.pi_prefix).expanduser().resolve()),
                   "skillFile":str(SKILL), "model":config.pi_model, "prompt":prompt}
        return [config.node, str(PACKAGE / "pi" / "session.mjs")], env, cwd, json.dumps(request).encode()
    if runtime != "cursor-cli":
        raise ValueError("unknown runtime")
    # Keep native login in its normal XDG auth directory. Global skills, MCP and CLI state use the temporary home.
    env["XDG_CONFIG_HOME"] = os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
    env["CURSOR_CONFIG_DIR"] = str(work / "cursor-config")
    env["CURSOR_LOGIN_SHELL"] = "0"
    env["DAISY_SESSION_TOKEN"] = claim["session_token"]
    if os.environ.get("CURSOR_API_KEY"):
        env["CURSOR_API_KEY"] = os.environ["CURSOR_API_KEY"]
    project = cwd / ".cursor"
    private_write(project / "skills/dispatcher/SKILL.md", SKILL.read_text(encoding="utf-8"))
    private_write(project / "rules/dispatch-run.mdc", "---\nalwaysApply: true\n---\n" + prompt)
    private_write(project / "mcp.json", json.dumps({"mcpServers":{"daisy":{"url":url,
        "headers":{"Authorization":"Bearer ${env:DAISY_SESSION_TOKEN}"}}}}))
    private_write(project / "cli.json", json.dumps({"permissions":{"allow":["Mcp(daisy:*)"],
        "deny":["Shell(*)","Write(**)","WebFetch(*)"]}}))
    private_write(project / "sandbox.json", json.dumps({"readBoundary":"workspace"}))
    hook = shlex.join([sys.executable, str(PACKAGE / "cursor_hook.py"), str(cwd)])
    private_write(project / "hooks.json", json.dumps({"version":1, "hooks":{
        "preToolUse":[{"command":hook,"failClosed":True}],
        "beforeMCPExecution":[{"command":hook,"failClosed":True}]}}))
    argv = [config.cursor_binary, "--workspace", str(cwd), "--print", "--output-format", "json",
            "--approve-mcps", "--trust"]
    if config.cursor_model:
        argv += ["--model", config.cursor_model]
    # Include role and immutable identifiers even on product releases that defer loading workspace rules.
    argv.append("使用 workspace 的 dispatcher skill 和 dispatch-run 规则，经 daisy MCP "
                "完成 project=" + claim["project"] + " batch_id=" + claim["batch_id"]
                + " run_id=" + claim["run_id"] + "，收到服务端回执后结束。")
    return argv, env, cwd, b""


class Product:
    def __init__(self, runtime, config, url, claim):
        self.runtime = runtime
        self.tmp = tempfile.TemporaryDirectory(prefix="daisy-session-", dir=config.temp_root)
        work = Path(self.tmp.name)
        self.proc = None
        self.output = None
        try:
            argv, env, cwd, payload = prepare(work, runtime, config, url, claim)
            self.output = tempfile.TemporaryFile(dir=work)
            with tempfile.TemporaryFile(dir=work) as input_data:
                input_data.write(payload)
                input_data.seek(0)
                self.proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=input_data, stdout=self.output,
                                             stderr=subprocess.STDOUT, start_new_session=True)
        except BaseException:
            self.close()
            raise

    def poll(self):
        return self.proc.poll()

    def result(self):
        self.output.seek(0)
        text = self.output.read(262144).decode(errors="replace")
        failed = self.proc.returncode != 0
        status = {"product":self.runtime, "exit_code":self.proc.returncode}
        if failed:
            status["cause"] = "product_exit"
            for marker,cause in (("unauthorized","authentication"),("401","authentication"),
                                 ("not authenticated","authentication"),("not logged in","authentication"),
                                 ("connection","connection"),("rate limit","rate_limit")):
                if marker in text.lower():
                    status["cause"] = cause
                    break
        for line in text.splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                sid = obj.get("session_id")
                if isinstance(sid, str) and len(sid) < 100 and all(c.isalnum() or c in "-_" for c in sid):
                    status["session_id"] = sid
                if self.runtime == "pi" and obj.get("stage") in ("configuration","connect_tools","load_skill","model_session"):
                    status["stage"] = obj["stage"]
                    cause = obj.get("reason", "")
                    if len(cause) < 50 and all(c.isalnum() or c in "_ " for c in cause):
                        status["cause"] = cause
        return status

    def close(self):
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
            except ProcessLookupError:
                self.proc.wait()
        if self.output:
            self.output.close()
        self.tmp.cleanup()
