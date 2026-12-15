"""Pi entry checks that run with just Node, without an SDK installation or network."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


NODE = shutil.which("node")


@unittest.skipUnless(NODE, "requires Node")
class PiEntryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="pi entry ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.script = self.root / "session.mjs"
        source = Path(__file__).resolve().parents[2] / "daisy_agent"
        shutil.copyfile(source / "pi" / "session.mjs", self.script)
        self.skill = source / "skills" / "dispatcher" / "SKILL.md"
        self.request = {
            "version": 1, "project": "demo", "batch_id": "batch_1", "run_id": "run_1",
            "reason": "rerun", "instruction": "核对最新回复", "session_token": "only-this-run",
            "mcp_url": "https://example.invalid/mcp", "skill_file": str(self.skill),
            "skill_sha256": hashlib.sha256(self.skill.read_bytes()).hexdigest(),
        }
        self.profile = self.root / "profile.mjs"
        self.profile.write_text('export default () => { throw Error("private credential"); };')
        self.sdk = self.root / "node_modules" / "@mariozechner" / "pi-coding-agent"
        (self.sdk / "dist").mkdir(parents=True)
        (self.sdk / "dist" / "index.js").write_text("")
        self.package = self.sdk / "package.json"
        self.package.write_text('{"version":"0.60.0"}')

    def check_error(self, stage, reason, **overrides):
        cwd = Path(tempfile.mkdtemp(dir=self.root))
        proc = subprocess.run(
            [NODE, self.script, "--prefix", self.root, "--profile", self.profile],
            cwd=cwd, env={"HOME": str(self.home), "PATH": os.environ["PATH"]},
            input=json.dumps({**self.request, **overrides}), text=True, capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(len(proc.stdout.splitlines()), 1)
        self.assertEqual(json.loads(proc.stdout), {
            "version": 1, "status": "error", "stage": stage, "reason": reason,
        })

    def test_scope_and_credentials(self):
        for invalid in ({"version": 2}, {"session_token": ""}, {"model": "forbidden"},
                        {"mcp_url": "http://example.invalid/mcp"},
                        {"mcp_url": "https://example-user@example.invalid/mcp"}):
            with self.subTest(invalid=invalid):
                self.check_error("configuration", "invalid_input", **invalid)

    def test_skill_digest(self):
        self.check_error("load_skill", "skill_mismatch", skill_sha256="0" * 64)

    def test_pinned_sdk(self):
        self.package.write_text('{"version":"0.0.0"}')
        self.check_error("configuration", "invalid_profile")

    def test_profile_errors_are_private(self):
        self.check_error("configuration", "invalid_profile")
        self.profile.write_text("export default () => ({});")
        self.check_error("configuration", "invalid_profile")
