"""A separately installed entry can complete real batches without a built-in agent type."""
from contextlib import redirect_stdout
from io import StringIO
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from daisy_agent.daemon import Runner, parser
from daisy_agent.mcp import Client
from daisy_v2.server import server


ENTRY = """
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from daisy_agent.mcp import Client

assert not {"DAISY_DAEMON_TOKEN", "DAISY_AGENT_REGISTRY", "PROVIDER_SECRET"} & os.environ.keys()
assert not Path.home().is_relative_to(Path.cwd())
assert not Path.cwd().is_relative_to(Path.home())
request = json.load(sys.stdin)
profile = json.loads(Path(sys.argv[2]).read_text())
client = Client(request["mcp_url"], request["session_token"])
client.connect()
required = {"version", "project", "batch_id", "run_id", "reason", "instruction",
            "skill_sha256", "mcp_url", "session_token"}
assert request["version"] == profile["version"]
if request["version"] == 2:
    assert set(request) == required | {"skill_uri", "skill_size"}
    assert request["skill_uri"] == "skill://dispatcher/SKILL.md"
    content, = client.rpc("resources/read", {"uri": request["skill_uri"]})["contents"]
    skill = content["text"].encode()
    assert len(skill) == request["skill_size"]
else:
    assert set(request) == required | {"skill_file"}
    skill = Path(request["skill_file"]).read_bytes()
assert hashlib.sha256(skill).hexdigest() == request["skill_sha256"]
project = request["project"]
batch = client.call("batch_context", project=project, batch_id=request["batch_id"])
message, = batch["messages"]
receipt = client.call("apply_decision", project=project, run_id=request["run_id"], key="example",
    actions=[{"ref": "a", "kind": "create", "title": profile["prefix"] + message["text"],
              "body": "An example task.", "sources": [message["id"]]}],
    dispositions=[{"message_id": message["id"], "actions": ["a"]}])["receipt"]
assert receipt
print(json.dumps({"version": 1, "status": "error", "stage": "model_session", "reason": "product_exit"}))
sys.exit(7)
"""


class CustomEntryTest(unittest.TestCase):
    def test_local_config_reloads_and_receipt_survives_nonzero_exit(self):
        self.run_batches(remote=False)

    def test_remote_skill_changes_between_batches_without_reconfiguring_entry(self):
        with patch("daisy_agent.daemon.SKILL", None), patch("daisy_agent.products.SKILL", None):
            self.run_batches(remote=True)

    def run_batches(self, remote):
        with tempfile.TemporaryDirectory(prefix="custom entry ") as temp:
            root = Path(temp)
            script = root / "entry.py"
            script.write_text(ENTRY)
            profile = root / "local options.json"
            registry = root / "registry.json"
            command = [sys.executable, "-B", str(script), str(Path(__file__).resolve().parents[2]), str(profile)]
            registry.write_text(json.dumps({"default": "custom", "entries": {"custom": command}}))
            registry.chmod(0o600)
            token = secrets.token_urlsafe(32)
            config = {
                "db": str(root / "example.sqlite3"), "port": 0, "lease_seconds": 30,
                "projects": {"demo": {"identity": "fixture", "chat_id": "group", "mentions": ["bot"]}},
                "tokens": {token: {"role": "daemon", "projects": ["demo"]}},
            }
            skill = root / "dispatcher" / "SKILL.md"
            skill.parent.mkdir()
            hashes = []
            with patch("daisy_v2.developer_protocol.SKILL_ROOT", root), server(config) as http:
                thread = threading.Thread(target=http.serve_forever, daemon=True)
                thread.start()
                try:
                    url = f"http://127.0.0.1:{http.server_port}/mcp"
                    scheduler = Client(url, token)
                    scheduler.connect()
                    args = ["--project", "demo", "--registry", str(registry), "--url", url]
                    cfg = parser().parse_args(args + (["--remote-skill"] if remote else []))
                    runner = Runner(cfg, scheduler, threading.Event())
                    logs = StringIO()
                    if remote:
                        profile.write_text(json.dumps({"prefix": "Same profile ", "version": 2}))
                    for mid, prefix in (("m1", "First profile "), ("m2", "Second profile ")):
                        if remote:
                            text = ('---\nname: dispatcher\ndescription: Sample skill\nmetadata:\n'
                                    f'  version: "{mid}"\n---\nExample {mid}.')
                            skill.write_bytes(text.encode())
                            hashes.append(hashlib.sha256(text.encode()).hexdigest())
                        else:
                            profile.write_text(json.dumps({"prefix": prefix, "version": 1}))
                        ids = http.app.store.ingest({
                            "identity": "fixture", "chat_id": "group", "message_id": mid,
                            "text": "Example " + mid, "mentions": ["bot"]}, ["demo"])
                        with patch.dict(os.environ, DAISY_DAEMON_TOKEN=token, DAISY_AGENT_REGISTRY=str(registry),
                                        PROVIDER_SECRET="local secret"), redirect_stdout(logs):
                            self.assertEqual(runner.once(), "completed")
                        result = scheduler.call("dispatch_result", project="demo", run_id=ids["run_id"])
                        self.assertEqual(result["state"], "done")
                        self.assertTrue(result["receipt"])
                        self.assertNotIn("Same profile " if remote else prefix, logs.getvalue())
                    self.assertNotIn(token, logs.getvalue())
                    self.assertNotIn(str(profile), logs.getvalue())
                    self.assertEqual(scheduler.call("queue_list", project="demo")["items"], [])
                    data = http.app.store.snapshot("demo")
                    if remote:
                        self.assertCountEqual([a["skill_version"] for a in data["attempts"]], hashes)
                    titles = (["Same profile Example m1", "Same profile Example m2"] if remote else
                              ["First profile Example m1", "Second profile Example m2"])
                    self.assertEqual([t["title"] for t in data["tasks"]], titles)
                    self.assertEqual([(a["product"], a["exit_code"], a["outcome"]) for a in data["attempts"]],
                                     [("custom", 7, "completed")] * 2)
                finally:
                    http.shutdown()
                    thread.join()
