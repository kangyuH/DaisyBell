import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory
import unittest

from daisy_agent.developer_start import context
from daisy_v2.server import server
from deployment.install_developer_client import PACKAGE, install


class ProjectSetupTest(unittest.TestCase):
    def test_cli_defaults_to_only_mcp_for_clean_clients(self):
        for client, name in [("codex", ".codex/config.toml"), ("cursor", ".cursor/mcp.json")]:
            with self.subTest(client=client), TemporaryDirectory() as tmp:
                root = Path(tmp)
                cmd = [sys.executable, "-m", "deployment.install_developer_client", "--workspace", tmp,
                       "--client", client, "--url", "https://example.org/mcp"]
                result = subprocess.run(cmd, check=True, capture_output=True, text=True)
                self.assertNotIn("hook", result.stdout)
                self.assertEqual([p for p in root.rglob("*") if p.is_file()], [root / name])
                text = (root / name).read_text()
                self.assertIn("https://example.org/mcp", text)
                self.assertIn("DAISY_DEVELOPER_TOKEN", text)
                self.assertNotIn("enabled_tools", text)
                self.assertNotIn("developer_instructions", text)
                install(root, client, url="https://example.org/mcp")
                self.assertEqual((root / name).read_text(), text)

    def test_mcp_only_preserves_existing_alias_policies_and_hook_files(self):
        url = "https://example.org/mcp"
        for client in ("cursor", "codex"):
            with self.subTest(client=client), TemporaryDirectory() as tmp:
                root = Path(tmp)
                folder = root / ("." + client)
                folder.mkdir()
                if client == "codex":
                    (folder / "config.toml").write_text(
                        '[mcp_servers.daisy]\nurl = "https://example.org/mcp"\n'
                        'bearer_token_env_var = "DAISY_DEVELOPER_TOKEN"\nenabled_tools = ["task_detail"]\n')
                else:
                    (folder / "mcp.json").write_text(json.dumps({"mcpServers": {"custom": {
                        "url": url, "headers": {"Authorization": "Bearer ${env:DAISY_DEVELOPER_TOKEN}"}
                    }}}))
                (folder / "hooks.json").write_text("unrelated host-managed content")
                before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
                install(root, client, url=url)
                self.assertEqual(before, {p: p.read_bytes() for p in root.rglob("*") if p.is_file()})

    def test_default_reinstall_leaves_legacy_files_intact(self):
        for client in ("cursor", "codex"):
            with self.subTest(client=client), TemporaryDirectory() as tmp:
                root = Path(tmp)
                url = "https://example.org/mcp"
                install(root, client, "example", url)
                skill = next(root.rglob("SKILL.md"))
                skill.write_text("existing local instructions")
                before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
                install(root, client, url=url)
                self.assertEqual(before, {p: p.read_bytes() for p in root.rglob("*") if p.is_file()})

    def test_mcp_only_rejects_conflicting_auth_without_changes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            conf = root / ".codex/config.toml"
            conf.parent.mkdir()
            existing = '[mcp_servers.other]\nurl = "https://example.org/mcp"\nbearer_token_env_var = "OTHER"\n'
            conf.write_text(existing)
            with self.assertRaisesRegex(ValueError, "authentication"):
                install(root, "codex", url="https://example.org/mcp")
            self.assertEqual(conf.read_text(), existing)

    def test_project_install_preserves_existing_hooks_and_servers_and_is_repeatable(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for client in ("cursor", "codex"):
                folder = root / ("." + client)
                folder.mkdir()
                hooks = {"hooks": {"aDifferentEvent": [{"command": "other"}]}}
                (folder / "hooks.json").write_text(json.dumps(hooks))
                if client == "codex":
                    conf = folder / "config.toml"
                    conf.write_text('[mcp_servers.another]\nurl = "https://example.org/mcp"\n')
                else:
                    conf = folder / "mcp.json"
                    conf.write_text(json.dumps({"mcpServers": {"another": {"url": "https://example.org/mcp"}}}))
                for _ in range(2):
                    install(root, client, "example", "http://127.0.0.1:8080/mcp")
                self.assertIn("another", conf.read_text())
                self.assertIn("DAISY_DEVELOPER_TOKEN", conf.read_text())
                merged = json.loads((folder / "hooks.json").read_text())["hooks"]
                self.assertEqual(merged["aDifferentEvent"], hooks["hooks"]["aDifferentEvent"])
                self.assertEqual(len(merged["SessionStart" if client == "codex" else "sessionStart"]), 1)
                skill_root = (root / ".agents") if client == "codex" else folder
                self.assertEqual((skill_root / "skills/daisy-developer/SKILL.md").read_bytes(),
                                 (PACKAGE / "skills/daisy-developer/SKILL.md").read_bytes())
                cmd = merged["SessionStart"][0]["hooks"][0] if client == "codex" else merged["sessionStart"][0]
                event = {"session_id": "native-one", "conversation_id": "native-two"}
                env = {"PATH": os.environ["PATH"]}
                result = subprocess.run(cmd["command"], shell=True, check=True, input=json.dumps(event),
                                        capture_output=True, text=True, cwd=root, env=env)
                obj = json.loads(result.stdout)
                ctx = obj["hookSpecificOutput"]["additionalContext"] if client == "codex" else obj["additional_context"]
                self.assertIn("native-one" if client == "codex" else "native-two", ctx)
                self.assertIn("pending", ctx)

    def test_conflicting_existing_connection_is_preserved(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            install(root, "codex", "one", "https://example.org/mcp")
            before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
            with self.assertRaises(ValueError):
                install(root, "codex", "two", "https://different.example/mcp")
            self.assertEqual(before, {p: p.read_bytes() for p in root.rglob("*") if p.is_file()})


class StartupTest(unittest.TestCase):
    def scenarios(self, target=None, candidates=(), pending=False, cursor=None):
        calls = []
        def read(_url, _token, name, args):
            calls.append((name, args))
            if pending:
                raise OSError()
            if name == "task_detail":
                return {"id": args["task_id"], "title": "Inspect this item", "version": 1}
            return {"tasks": [{"id": tid} for tid in candidates], "next_cursor": cursor}
        env = {"DAISY_DEVELOPER_TOKEN": "synthetic"}
        if target:
            env["DAISY_TASK_ID"] = target
        text = context("cursor", {"conversation_id": "cursor-id", "generation_id": "turn"},
                       {"url": "http://localhost/mcp", "project": "example"}, env, read)
        return text, calls

    def test_explicit_task_wins_and_resume_reads_only_one_unambiguous_match(self):
        text, calls = self.scenarios("explicit", ["other"])
        self.assertIn("Inspect this item", text)
        self.assertEqual(calls, [("task_detail", {"project": "example", "task_id": "explicit"})])
        text, calls = self.scenarios(candidates=["known"])
        self.assertEqual(calls[0][1], {"project": "example", "source_agent": "cursor",
                                       "session_id": "cursor-id", "limit": 2})
        self.assertEqual(calls[1][1]["task_id"], "known")
        for candidates, cursor in [([], None), (["one","two"], None), (["one"], "more")]:
            _, calls = self.scenarios(candidates=candidates, cursor=cursor)
            self.assertEqual([c[0] for c in calls], ["search_tasks"])

    def test_deferred_lookup_keeps_identity_and_explicit_task(self):
        text, _ = self.scenarios("target", pending=True)
        self.assertIn("pending", text)
        self.assertIn("cursor-id", text)
        self.assertIn("target", text)
        self.assertNotIn("synthetic", text)

    def test_explicit_and_restored_task_through_real_mcp(self):
        with TemporaryDirectory() as tmp:
            cfg = {"db": str(Path(tmp) / "fixture.db"), "port": 0,
                   "projects": {"example": {"identity": "test-bot", "chat_id": "test-chat",
                       "seed_tasks": [{"id": "t-1", "title": "Inspect stage"}]}},
                   "tokens": {"test-developer": {"role": "developer", "actor": "fixture",
                                                 "projects": ["example"]}}}
            with server(cfg) as http:
                worker = threading.Thread(target=http.serve_forever, daemon=True)
                worker.start()
                try:
                    config = {"url": f"http://127.0.0.1:{http.server_port}/mcp", "project": "example"}
                    env = {"DAISY_DEVELOPER_TOKEN": "test-developer"}
                    host = {"session_id": "new-chat"}
                    direct = context("codex", host, config, {**env, "DAISY_TASK_ID": "t-1"})
                    self.assertIn("Inspect stage", direct)
                    self.assertIn("No task is attached", context("codex", host, config, env))
                    http.app.call(http.app.auth("test-developer"), "test-developer", "attach_task_source",
                                  {"project": "example", "task_id": "t-1", "source_agent": "codex",
                                   "session_id": "new-chat", "request_key": "attach"})
                    self.assertIn("Inspect stage", context("codex", host, config, env))
                finally:
                    http.shutdown()
                    worker.join(timeout=3)
