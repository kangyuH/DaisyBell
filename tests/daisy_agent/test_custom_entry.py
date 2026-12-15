"""A separately installed entry can complete real batches without a built-in agent type."""
from contextlib import redirect_stdout
from io import StringIO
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
assert set(request) == {"version", "project", "batch_id", "run_id", "reason", "instruction",
                        "skill_file", "skill_sha256", "mcp_url", "session_token"}
assert request["version"] == 1
assert hashlib.sha256(Path(request["skill_file"]).read_bytes()).hexdigest() == request["skill_sha256"]
profile = json.loads(Path(sys.argv[2]).read_text())
client = Client(request["mcp_url"], request["session_token"])
client.connect()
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
            with server(config) as http:
                thread = threading.Thread(target=http.serve_forever, daemon=True)
                thread.start()
                try:
                    url = f"http://127.0.0.1:{http.server_port}/mcp"
                    scheduler = Client(url, token)
                    scheduler.connect()
                    cfg = parser().parse_args(["--project", "demo", "--registry", str(registry), "--url", url])
                    runner = Runner(cfg, scheduler, threading.Event())
                    logs = StringIO()
                    for mid, prefix in (("m1", "First profile "), ("m2", "Second profile ")):
                        profile.write_text(json.dumps({"prefix": prefix}))
                        ids = http.app.store.ingest({
                            "identity": "fixture", "chat_id": "group", "message_id": mid,
                            "text": "Example " + mid, "mentions": ["bot"]}, ["demo"])
                        with patch.dict(os.environ, DAISY_DAEMON_TOKEN=token, DAISY_AGENT_REGISTRY=str(registry),
                                        PROVIDER_SECRET="local secret"), redirect_stdout(logs):
                            self.assertEqual(runner.once(), "completed")
                        result = scheduler.call("dispatch_result", project="demo", run_id=ids["run_id"])
                        self.assertEqual(result["state"], "done")
                        self.assertTrue(result["receipt"])
                        self.assertNotIn(prefix, logs.getvalue())
                    self.assertNotIn(token, logs.getvalue())
                    self.assertNotIn(str(profile), logs.getvalue())
                    self.assertEqual(scheduler.call("queue_list", project="demo")["items"], [])
                    data = http.app.store.snapshot("demo")
                    self.assertEqual([t["title"] for t in data["tasks"]],
                                     ["First profile Example m1", "Second profile Example m2"])
                    self.assertEqual([(a["product"], a["exit_code"], a["outcome"]) for a in data["attempts"]],
                                     [("custom", 7, "completed")] * 2)
                finally:
                    http.shutdown()
                    thread.join()
