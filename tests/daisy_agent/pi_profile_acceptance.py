"""Retry one synthetic run in the same daemon after changing only Pi's local token limit."""
import argparse
import base64
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import secrets
import tempfile
import threading

from daisy_agent.daemon import Runner, parser
from daisy_agent.mcp import Client
from daisy_agent.products import SKILL
from daisy_v2.server import server
from tests.daisy_agent.native_acceptance import PROJECT, controlled_decision, scenario


def attempt(runner):
    stream = StringIO()
    with redirect_stdout(stream):
        state = runner.once()
    report, = (row for row in map(json.loads, stream.getvalue().splitlines()) if row["event"] == "product_exit")
    assert report["request_retries"] == 0
    return state, report


def check(root, node, prefix, context=None):
    tasks, knowledge, messages = scenario("create")
    profile = root / "profile.json"
    fixture = Path(__file__).resolve().with_name("pi_provider_fixture.mjs")
    command = [str(node.resolve()), str(SKILL.parents[2] / "pi" / "session.mjs"),
               "--prefix", str(prefix.resolve()), "--profile", str(fixture)]
    if context:
        command.append(f"--context-tools={context}")
    if context == "archive":
        archive = root / "archive"
        archive.mkdir()
        (archive / "index.md").write_text("frozen picture.png")
        (archive / "next.md").symlink_to(profile)
        (archive / "picture.png").write_bytes(base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        ))
        command.append(str(archive))
    command.append(str(profile))
    registry = root / "registry.json"
    registry.write_text(json.dumps({"default": "pi", "entries": {"pi": command}}))
    registry.chmod(0o600)
    token = secrets.token_urlsafe(32)
    config = {"db": str(root / "test.sqlite3"), "host": "127.0.0.1", "port": 0,
              "projects": {PROJECT: {"identity": "fixture", "chat_id": "group", "mentions": ["bot"],
                                     "knowledge": knowledge, "seed_tasks": tasks}},
              "tokens": {token: {"role": "daemon", "projects": [PROJECT]}}}
    with server(config) as http:
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            (mid, text), = messages
            ids = http.app.store.ingest({"identity": "fixture", "chat_id": "group", "mentions": ["bot"],
                                         "message_id": mid, "text": text}, [PROJECT])
            url = f"http://127.0.0.1:{http.server_port}/mcp"
            mcp = Client(url, token)
            mcp.connect()
            cfg = parser().parse_args(["--url", url, "--project", PROJECT, "--registry", str(registry),
                                       "--temp-root", str(root), "--session-timeout", "60"])
            runner = Runner(cfg, mcp, threading.Event())
            settings = {"context": context, "decision": controlled_decision("create", messages), "gateway": True, "maxTokens": 1}
            profile.write_text(json.dumps(settings))
            state, failure = attempt(runner)
            assert state == "released" and failure["cause"] == "model_length", failure
            assert failure["stage"] == "model_session" and failure["output_tokens"] == 1
            first = mcp.call("dispatch_result", project=PROJECT, run_id=ids["run_id"])
            assert first["state"] == "ready" and first.get("receipt") is None
            assert not http.app.store.snapshot(PROJECT)["tasks"]

            settings["maxTokens"] = 16384
            profile.write_text(json.dumps(settings))
            state, success = attempt(runner)
            assert state == "completed" and success["exit_code"] == 0, success
            turns = 6 + {None: 0, "live": 1, "archive": 4}[context]
            assert success["input_tokens"] == 17 * turns and success["output_tokens"] == 3 * turns
            final = mcp.call("dispatch_result", project=PROJECT, run_id=ids["run_id"])
            assert final["state"] == "done" and len(final["receipt"]["actions"]) == 1
            snapshot = http.app.store.snapshot(PROJECT)
            assert len(snapshot["tasks"]) == len(snapshot["events"]) == len(snapshot["receipts"]) == 1
            attempts = snapshot["attempts"]
            assert [a["outcome"] for a in attempts] == ["failed", "completed"]
            assert all(a["run_id"] == ids["run_id"] for a in attempts)
            assert attempts[0]["skill_version"] == attempts[1]["skill_version"]
            assert attempts[0]["session_id"] != attempts[1]["session_id"]
            print(json.dumps({"result": "passed", "context": context, "max_tokens": [1, 16384],
                              "outcomes": [failure["cause"], state], "receipts": 1}))
        finally:
            http.shutdown()
            thread.join()


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--node", type=Path, required=True)
    cli.add_argument("--pi-prefix", type=Path, required=True)
    args = cli.parse_args()
    for context in (None, "archive", "live"):
        with tempfile.TemporaryDirectory() as work:
            check(Path(work), args.node, args.pi_prefix, context)
