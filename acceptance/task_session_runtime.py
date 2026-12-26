"""Opt-in Linux test with real bwrap + Codex and a loopback-only simulated Responses provider.

Run on an isolated test machine without an external network, using a standalone
Codex executable and bubblewrap with unprivileged user namespaces enabled.
No account, API key, remote device, production ledger or model service is used.
"""

import argparse
import base64
import json
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from daisy_v2.sessions.device import Unavailable, sandbox
from daisy_v2.sessions.service import TaskSessions
from daisy_v2.store import Store


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        n = len(self.server.requests)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()

        def event(kind, **fields):
            packet = dict(type="response." + kind, **fields)
            self.wfile.write(("data: " + json.dumps(packet) + "\n\n").encode())
            self.wfile.flush()

        rid = f"resp_{n}"
        event("created", response=dict(id=rid, status="in_progress"))
        if n == 1:
            item = dict(
                type="function_call", name="daisy_task_detail", arguments="{}", call_id="call_1", id="fc_1"
            )
        else:
            text = f"Paper answer {n}"
            item = dict(
                type="message",
                role="assistant",
                status="completed",
                id=f"m_{n}",
                content=[dict(type="output_text", text=text)],
            )
        event("output_item.added", output_index=0, item=item if n == 1 else dict(item, content=[]))
        if n > 1:
            event("output_text.delta", output_index=0, content_index=0, item_id=item["id"], delta=text)
        event("output_item.done", output_index=0, item=item)
        event(
            "completed",
            response=dict(
                id=rid, status="completed", usage=dict(input_tokens=23, output_tokens=8, total_tokens=31)
            ),
        )


def verify(root, provider, codex, bwrap):
    project = root / "project"
    work = root / "work"
    reference = root / "reference"
    for directory in (project, work, reference):
        directory.mkdir(mode=0o700)
    profile = root / "test.toml"
    profile.write_text(f"""
model_provider = "fixture"
check_for_update_on_startup = false
[analytics]
enabled = false
[model_providers.fixture]
name = "Offline fixture"
base_url = "http://127.0.0.1:{provider.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
""")
    store = Store(
        root / "fixture.db",
        {"paper": {"chat_id": "c", "identity": "sample", "seed_tasks": [dict(id="T", title="Paper lamp")]}},
    )
    spec = dict(
        roots=[str(work)],
        bwrap=bwrap,
        codex=codex,
        profile=str(profile),
        transport=[],
        network=True,
        models={"gpt-5.3-codex": ["medium"]},
    )
    project_spec = dict(
        directories={"desk": str(project)}, default_device="desk", external={"desk": [str(reference)]}
    )
    sessions = TaskSessions(store, dict(devices={"desk": spec}, projects={"paper": project_spec}))
    auth = dict(
        role="human", actor="tester", projects=["paper"], permissions=["read", "task_sessions", "session_write"]
    )

    def call(action, **kwargs):
        return sessions.call("paper", auth, action, dict(task_id="T", **kwargs))

    def run(key, revision):
        response = call(
            "send",
            prompt="Review this task",
            session_id=sid,
            request_key=key,
            revision=revision,
            files=[dict(name="sample.txt", data=base64.b64encode(b"demo").decode())],
            **model,
        )
        packets = list(call("watch", turn_id=response["turn_id"]))
        assert packets[-1]["status"] == "completed", packets[-1]["status"]
        history = call("history", session_id=sid)
        assert history["turns"][-1]["usage"]["used"] == 31
        return history["thread"]

    def check_mounts(readonly):
        binding = sessions.registry.binding("paper", "desk")
        for mount in ("/project", str(project), str(reference)):
            command = [*sandbox(binding, readonly=readonly), "/usr/bin/touch", mount + "/marker"]
            try:
                sessions.device._run(binding, command)
            except Unavailable:
                if not readonly:
                    raise
            else:
                assert not readonly

    try:
        model = dict(agent="codex", model="gpt-5.3-codex", effort="medium")
        sid = call("create", device="desk", request_key="first", **model)["session_id"]
        check_mounts(True)
        assert not (project / "marker").exists()
        native = run("one", 0)
        assert native and len(call("files", device="desk")["files"]) == 1
        call("access", device="desk", revision=0, readonly=False, confirmed=True)
        check_mounts(False)
        assert (project / "marker").exists() and (reference / "marker").exists()
        assert run("two", 1) == native
        call("access", device="desk", revision=1, readonly=True)
        check_mounts(True)
        assert len(provider.requests) == 3
        assert "daisy_task_detail" in str(provider.requests[0]["tools"])
        assert "daisy://projects/paper/tasks/T" in str(provider.requests[1]["input"])
        assert "function_call_output" in str(provider.requests[1]["input"])
        assert "Paper answer 2" in str(provider.requests[2]["input"])
        print("PASS: sandbox, upload, project and external mounts, task tool, native resume and usage")
    finally:
        sessions.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True)
    parser.add_argument("--bwrap", required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as root, ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as provider:
        provider.requests = []
        thread = threading.Thread(target=provider.serve_forever, daemon=True)
        thread.start()
        try:
            verify(
                Path(root).resolve(), provider, str(Path(args.codex).resolve()), str(Path(args.bwrap).resolve())
            )
        finally:
            provider.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
