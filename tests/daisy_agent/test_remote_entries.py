"""Exercise standalone v2 entry programs with a local MCP fixture and no native product."""
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

NODE = shutil.which("node")
URI = "skill://dispatcher/SKILL.md"
SKILL = "---\nname: dispatcher\n---\n核对本批数据。"
DIGEST = hashlib.sha256(SKILL.encode()).hexdigest()


class MCPFixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = data["method"]
        self.server.calls.append(method)
        if self.path != "/mcp" or self.headers.get("Authorization") != "Bearer scoped-test-token":
            return self.send_error(403)
        if method == "initialize":
            result = {"protocolVersion": data["params"]["protocolVersion"]}
        elif method == "notifications/initialized":
            self.send_response(202)
            self.end_headers()
            return
        elif method == "resources/read" and data["params"] == {"uri": URI}:
            result = {"contents": [{"uri": URI, "mimeType": "text/markdown", "text": SKILL}]}
        elif method == "tools/list":
            result = {"tools": [{"name": n, "description": n, "inputSchema": {"type": "object"}}
                                for n in self.server.names]}
        else:
            return self.send_error(400)
        raw = json.dumps({"jsonrpc": "2.0", "id": data["id"], "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


CURSOR = r"""
import hashlib, json, os, sys
from pathlib import Path
prompt = sys.stdin.read()
assert hashlib.sha256(prompt.split("\n\n", 1)[0].encode()).hexdigest() == "%s"
assert json.loads(prompt.splitlines()[-1])["run_id"] == "run_1"
assert os.environ["DAISY_SESSION_TOKEN"] == "scoped-test-token"
assert sys.argv[-1] == "--trust"
assert not Path(".cursor/skills").exists() and not Path(".cursor/rules").exists()
print(json.dumps({"type": "result", "is_error": False}))
"""

SDK = """
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
export const SessionManager = { inMemory: () => ({}) };
export async function createAgentSession({ tools, customTools, resourceLoader }) {
  assert.deepEqual(tools, []);
  assert.deepEqual(resourceLoader.getSkills().skills, []);
  const [workflow] = resourceLoader.getAppendSystemPrompt();
  assert.equal(createHash("sha256").update(workflow).digest("hex"), "%s");
  assert.ok(customTools.some(t => t.name === "new_lookup"));
  return { session: {
    subscribe() {}, dispose() {},
    messages: [{ role: "assistant", stopReason: "stop" }],
    async prompt(text) {
      assert.ok(!text.startsWith("/skill:"));
      assert.equal(JSON.parse(text.split("\\n").at(-1)).run_id, "run_1");
    }
  }};
}
"""


class RemoteEntryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="remote entries ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        source = Path(__file__).resolve().parents[2] / "daisy_agent"
        for path in ("cursor_entry.py", "cursor_hook.py", "mcp.py", "pi/session.mjs"):
            shutil.copyfile(source / path, self.root / Path(path).name)
        self.http = HTTPServer(("127.0.0.1", 0), MCPFixture)
        self.http.calls = []
        self.http.names = ["apply_decision", "new_lookup"]
        thread = threading.Thread(target=self.http.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.http.shutdown)

    def invoke(self, command, **changes):
        request = dict(version=2, project="demo", batch_id="batch_1", run_id="run_1",
                       reason="rerun", session_token="scoped-test-token",
                       mcp_url=f"http://127.0.0.1:{self.http.server_port}/mcp",
                       skill_uri=URI, skill_sha256=DIGEST, skill_size=len(SKILL.encode()))
        request.update(changes)
        cwd = Path(tempfile.mkdtemp(dir=self.root))
        self.http.calls.clear()
        proc = subprocess.run(command, cwd=cwd, env={"HOME": str(self.home), "PATH": os.environ["PATH"]},
                              input=json.dumps(request), text=True, capture_output=True, timeout=10)
        self.assertEqual(proc.stderr, "")
        self.assertNotIn(SKILL, proc.stdout)
        self.assertNotIn(request["session_token"], proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 0 if report["status"] == "ok" else 1)
        self.assertEqual(self.http.calls.count("resources/read"), 1)
        for folder in (cwd, self.home):
            for path in folder.rglob("*"):
                if path.is_file():
                    self.assertNotEqual(path.name, "SKILL.md")
                    data = path.read_bytes()
                    self.assertNotIn(SKILL.encode(), data)
                    self.assertNotIn(request["session_token"].encode(), data)
        return report

    def test_cursor_verified_workflow_goes_to_stdin_only(self):
        exe = self.root / "cursor stub"
        exe.write_text(f"#!{sys.executable}\n" + CURSOR % DIGEST)
        exe.chmod(0o700)
        command = [sys.executable, "-B", self.root / "cursor_entry.py", "--executable", exe]
        self.assertEqual(self.invoke(command)["status"], "ok")
        report = self.invoke(command, skill_sha256="0"*64)
        self.assertEqual((report["status"], report["reason"]), ("error", "skill_load"))

    def pi(self):
        sdk = self.root / "node_modules" / "@mariozechner" / "pi-coding-agent"
        (sdk / "dist").mkdir(parents=True)
        (sdk / "package.json").write_text('{"version":"0.60.0","type":"module"}')
        (sdk / "dist/index.js").write_text(SDK % DIGEST)
        profile = self.root / "profile.mjs"
        profile.write_text("export default () => ({ authStorage: {}, modelRegistry: {}, model: {}, "
                           "thinkingLevel: 'off', settingsManager: {} });")
        return [NODE, self.root / "session.mjs", "--prefix", self.root, "--profile", profile]

    @unittest.skipUnless(NODE, "requires Node")
    def test_pi_verified_workflow_and_new_remote_tool(self):
        command = self.pi()
        self.assertEqual(self.invoke(command)["status"], "ok")
        report = self.invoke(command, skill_sha256="0"*64)
        self.assertEqual((report["status"], report["reason"]), ("error", "skill_mismatch"))
        self.assertNotIn("tools/list", self.http.calls)

    @unittest.skipUnless(NODE, "requires Node")
    def test_pi_rejects_duplicate_and_reserved_names(self):
        command = self.pi()
        for name in ("new_lookup", "bash", "Read"):
            with self.subTest(name=name):
                self.http.names = ["apply_decision", "new_lookup", name]
                report = self.invoke(command)
                self.assertEqual((report["status"], report["reason"]), ("error", "unexpected_session_tools"))
