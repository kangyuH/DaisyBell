import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid


class CursorEntryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="cursor entry ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        source = Path(__file__).resolve().parents[2] / "daisy_agent"
        # The entry and hook must run outside an installed Daisy package.
        for name in ("cursor_entry.py", "cursor_hook.py", "mcp.py"):
            shutil.copyfile(source / name, self.root / name)
        self.executable = self.root / "local cursor"
        self.skill = self.root / "SKILL.md"
        self.skill.write_bytes(b"# Dispatcher\n")
        self.request = {
            "version": 1, "project": "demo", "batch_id": "batch_1", "run_id": "run_1",
            "reason": "rerun", "instruction": "核对最新回复", "session_token": "only-this-run",
            "mcp_url": "http://127.0.0.1:8080/mcp", "skill_file": str(self.skill),
            "skill_sha256": hashlib.sha256(self.skill.read_bytes()).hexdigest(),
        }

    def invoke(self, script=None, **changes):
        if script is not None:
            self.executable.write_text(f"#!{sys.executable}\nimport json, os, sys\n" + script)
            self.executable.chmod(0o700)
        self.cwd = Path(tempfile.mkdtemp(dir=self.root))
        env = dict(os.environ, HOME=str(self.home), DAISY_DAEMON_TOKEN="daemon-secret",
                   CURSOR_API_KEY="provider-secret", XDG_CONFIG_HOME="private-config")
        proc = subprocess.run(
            [sys.executable, "-B", str(self.root / "cursor_entry.py"), "--executable", str(self.executable)],
            input=json.dumps({**self.request, **changes}), text=True, capture_output=True,
            cwd=self.cwd, env=env, timeout=10)
        self.assertEqual(proc.stderr, "")
        self.assertLess(len(proc.stdout), 512)
        self.assertEqual(len(proc.stdout.splitlines()), 1)
        report = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 0 if report["status"] == "ok" else 1)
        return report

    def test_isolated_command_and_scoped_workspace(self):
        sid = str(uuid.uuid4())
        report = self.invoke("""
from pathlib import Path
assert sys.stdin.read() == ""
assert os.environ["DAISY_SESSION_TOKEN"] == "only-this-run"
assert os.environ["CURSOR_LOGIN_SHELL"] == "0"
assert Path(os.environ["CURSOR_CONFIG_DIR"]) == Path.home() / "cursor-config"
assert not {"DAISY_DAEMON_TOKEN", "CURSOR_API_KEY", "XDG_CONFIG_HOME"} & os.environ.keys()
Path("args.json").write_text(json.dumps(sys.argv[1:]))
print(json.dumps({"type": "result", "is_error": False, "session_id": %r,
                  "result": "native text"}))
""" % sid)
        self.assertEqual(report, {"version": 1, "status": "ok", "session_id": sid})
        argv = json.loads((self.cwd / "args.json").read_text())
        self.assertEqual(argv[:-1], ["--workspace", str(self.cwd), "--print", "--output-format",
                                     "json", "--approve-mcps", "--trust"])
        self.assertIn("project=demo batch_id=batch_1 run_id=run_1", argv[-1])
        self.assertNotIn(self.request["instruction"], argv[-1])
        project = self.cwd / ".cursor"
        for path in self.cwd.rglob("*"):
            if path.is_file():
                self.assertNotIn(self.request["session_token"], path.read_text())
                self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertEqual((project / "skills/dispatcher/SKILL.md").read_bytes(), self.skill.read_bytes())
        rules = (project / "rules/dispatch-run.mdc").read_text()
        self.assertEqual(json.loads(rules.splitlines()[-1]),
                         {key: self.request[key] for key in ("project", "batch_id", "run_id",
                                                             "reason", "instruction")})
        self.assertEqual(json.loads((project / "mcp.json").read_text()), {"mcpServers": {"daisy": {
            "url": self.request["mcp_url"], "headers": {"Authorization": "Bearer ${env:DAISY_SESSION_TOKEN}"}}}})
        self.assertEqual(json.loads((project / "cli.json").read_text()), {"permissions": {
            "allow": ["Mcp(daisy:*)"], "deny": ["Shell(*)", "Write(**)", "WebFetch(*)"]}})
        self.assertEqual(json.loads((project / "sandbox.json").read_text()), {"readBoundary": "workspace"})
        hooks = json.loads((project / "hooks.json").read_text())["hooks"]
        for event, data, expected in (
                ("preToolUse", {"tool_name": "Shell"}, "deny"),
                ("beforeMCPExecution", {"mcp_server_name": "other"}, "deny"),
                ("beforeMCPExecution", {"mcp_server_name": "daisy"}, "allow")):
            hook, = hooks[event]
            self.assertIs(hook["failClosed"], True)
            result = subprocess.run(shlex.split(hook["command"]), cwd=self.cwd, check=True,
                                    input=json.dumps({"hook_event_name": event, **data}),
                                    capture_output=True, text=True, timeout=5)
            self.assertEqual(json.loads(result.stdout)["permission"], expected)

    def test_rejects_unexpected_or_invalid_requests_before_launch(self):
        for changes in ({"version": True}, {"version": 2}, {"lease_token": "unrelated"},
                        {"model": "unrelated"}, {"mcp_url": "http://example.invalid/mcp"},
                        {"mcp_url": "https://example-user@example.invalid/mcp"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.invoke(**changes), {
                    "version": 1, "status": "error", "stage": "configuration", "reason": "invalid_input"})
                self.assertFalse((self.cwd / ".cursor").exists())

    def test_relative_executable_fails_before_launch(self):
        self.executable = Path("agent")
        self.assertEqual(self.invoke(), {
            "version": 1, "status": "error", "stage": "configuration", "reason": "invalid_input"})

    def test_changed_skill_fails_before_launch(self):
        self.skill.write_bytes(b"changed after claim")
        self.assertEqual(self.invoke(), {
            "version": 1, "status": "error", "stage": "load_skill", "reason": "skill_load"})
        self.assertFalse((self.cwd / ".cursor").exists())

    def test_native_failures_never_relay_details(self):
        self.assertEqual(self.invoke(), {
            "version": 1, "status": "error", "stage": "configuration", "reason": "product_start_failed"})
        for script, reason in (
                ("print('secret' * 1000000)\nprint('secret', file=sys.stderr)\nsys.exit(2)", "product_exit"),
                ('print(json.dumps({"is_error": True, "session_id": "secret"}))', "product_exit"),
                ('print(json.dumps({"status": "error"}))', "invalid_response"),
                ("print('secret')", "invalid_response")):
            with self.subTest(reason=reason):
                self.assertEqual(self.invoke(script), {
                    "version": 1, "status": "error", "stage": "model_session", "reason": reason})
