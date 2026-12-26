"""Loopback exercises the real event stream and device API without a Docker socket."""

import base64
import http.client
import json
import os
import secrets
import tempfile
import threading
import unittest
from pathlib import Path

from daisy_runner.client import AgentLink, Client
from daisy_runner.docker import base_options, data_options
from daisy_runner.policy import Policy, write_uploads
from daisy_v2.server import server
from daisy_v2.store import digest, packed
from tests.daisy_interfaces.session_fixture import config


class Loopback(Client):
    def _open(self, timeout):
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)


class FakeDocker:
    def __init__(self):
        self.started = threading.Event()
        self.commands = []

    def run(self, command, progress):
        self.commands.append(command)
        op = command["op"]
        if op == "probe":
            return "online"
        if op == "prepare":
            return True
        if op == "files":
            return ["plan.md"]
        progress.bind(command["thread"] or "logical-1")
        progress.output("partial")
        if command["prompt"] == "hold":
            self.started.set()
            if progress.stop.wait(5):
                return "interrupted"
            return "failed"
        progress.output("partial answer")
        progress.usage(12, 1000)
        return "completed"


class DeviceAPI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = config(tmp.name)
        self.key = secrets.token_urlsafe(32)
        desk = self.cfg["task_sessions"]["devices"]["desk"]
        for k in ("codex", "profile", "bwrap"):
            desk.pop(k)
        desk["runner_sha256"] = digest(self.key)
        self.http = server(self.cfg)
        self.sessions = self.http.app.sessions
        self.hub = self.sessions.runners
        self.addr = self.http.server_address
        self.origin = "https://%s:%d" % self.addr
        self.client = Loopback(self.origin, self.key)
        self.agent = FakeDocker()
        self.link = AgentLink(self.client, self.agent)
        self.user = self.http.app.auth("operator")
        self.settings = dict(device="desk", agent="codex", model="model-a", effort="high")
        self.ready = threading.Event()
        threading.Thread(target=self.http.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.addCleanup(self.hub.close)

    def connect(self):
        stream = self.client.events

        def events():
            for event in stream():
                self.ready.set()
                yield event

        self.client.events = events

        def run():
            try:
                self.link.connect()
            except ConnectionError:
                pass

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.hub.close)
        self.assertTrue(self.ready.wait(3))

    def api(self, action, **kwargs):
        return self.sessions.call("paper", self.user, action, {"task_id": "T-12", **kwargs})

    def send(self, prompt):
        sid = self.api("create", request_key="create", **self.settings)["session_id"]
        args = dict(
            request_key=prompt,
            prompt=prompt,
            revision=0,
            session_id=sid,
            files=[dict(name="note", data=base64.b64encode(b"example").decode())],
        )
        return self.api("send", **args, **self.settings)["turn_id"]

    def test_full_turn_stream_resume_and_interrupt(self):
        self.assertEqual(self.api("catalog", probe=True)["devices"][0]["status"], "unavailable")
        self.connect()
        self.assertEqual(self.api("catalog", probe=True)["devices"][0]["status"], "online")
        turn = self.send("ask")
        result = list(self.api("watch", turn_id=turn))[-1]
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["usage"]["used"], 12)
        self.assertEqual(self.send("ask"), turn)
        self.assertEqual(self.api("files", device="desk")["files"], ["plan.md"])
        second = self.send("hold")
        self.assertTrue(self.agent.started.wait(2))
        self.assertTrue(self.api("interrupt", turn_id=second)["requested"])
        self.assertEqual(list(self.api("watch", turn_id=second))[-1]["status"], "interrupted")
        runs = [c for c in self.agent.commands if c["op"] == "turn"]
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[1]["thread"], "logical-1")
        self.assertNotIn(self.key, json.dumps(runs))
        self.assertNotIn("argv", runs[0])
        self.assertEqual(runs[0]["context"]["title"], "复核纸灯展开放日安排")

    def test_device_access_and_claim_only_once(self):
        for token, path, status in [
            ("operator", "/api/runner/events", 401),
            (self.key, "/api/projects", 401),
            (self.key, "/api/runner/events?token=x", 403),
        ]:
            conn = http.client.HTTPConnection(*self.addr, timeout=4)
            conn.request("GET", path, headers={"Authorization": "Bearer " + token})
            with conn.getresponse() as response:
                self.assertEqual(status, response.status)
                response.read()
            conn.close()
        events = self.client.events()
        self.addCleanup(events.close)
        self.assertIsNone(next(events))
        with self.assertRaises(ConnectionError):
            next(self.client.events())
        result = []
        thread = threading.Thread(target=lambda: result.append(self.api("catalog", probe=True)))
        thread.start()
        event = next(events)
        self.assertEqual(set(event), {"kind", "ticket"})
        ticket = event["ticket"]
        self.assertEqual(self.client.post("claim", ticket=ticket)["op"], "probe")
        with self.assertRaises(ConnectionError):
            self.client.post("claim", ticket=ticket)
        self.client.post("report", ticket=ticket, kind="end", seq=0, value="online")
        thread.join(3)
        self.assertEqual(result[0]["devices"][0]["status"], "online")
        with self.assertRaises(ConnectionError):
            self.client.post("report", ticket=ticket, kind="end", seq=0, value="online")

    def test_read_only_source_view_holds_even_with_write_role(self):
        projects = self.sessions.registry.projects
        projects["paper"]["source_only"] = ["desk"]
        projects["paper"]["external"] = {}
        self.connect()
        self.api("create", request_key="source", **self.settings)
        self.assertTrue(self.api("catalog")["devices"][0]["source_only"])
        from daisy_v2.store import Problem

        with self.assertRaises(Problem) as caught:
            self.api("access", device="desk", readonly=False, confirmed=True, revision=0)
        self.assertEqual(caught.exception.status, 403)
        self.assertTrue(self.api("catalog")["devices"][0]["readonly"])

    def test_disconnect_does_not_replay(self):
        self.connect()
        turn = self.send("hold")
        self.assertTrue(self.agent.started.wait(3))
        self.hub.close()
        self.assertEqual(list(self.api("watch", turn_id=turn))[-1]["status"], "lost")
        self.assertEqual(self.send("hold"), turn)
        self.assertEqual(len([x for x in self.agent.commands if x["op"] == "turn"]), 1)


class DevicePolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        root = self.base / "root"
        root.mkdir(mode=0o700)
        self.src = self.base / "project"
        self.src.mkdir()
        self.spec = dict(mounts=[str(self.src)], sources=["lib"])
        self.config = dict(
            device="desk", roots=[str(root)], models={"example": ["low"]}, projects={"paper": self.spec}
        )
        self.policy = Policy(self.config)
        key = "task-" + digest(packed(["desk", "paper", "T-12"]))
        self.cmd = dict(
            device="desk",
            project="paper",
            task="T-12",
            root=str(root),
            mounts=[str(self.src)],
            space=key,
            op="prepare",
            existing=False,
            model="example",
            effort="low",
            thread=None,
            readonly=True,
            session="session_" + "a" * 64,
            turn="turn_" + "b" * 64,
        )
        self.space = self.policy.space(self.cmd, root)
        self.cmd.update(op="turn")

    def test_host_paths_never_come_from_request(self):
        self.policy.validate_turn({**self.cmd, "prompt": "test"}, self.spec)
        for bad in [
            dict(readonly=False),
            dict(task="T-13"),
            dict(thread="../../t"),
            dict(session="../"),
            dict(turn="other"),
            dict(effort="max"),
        ]:
            with self.assertRaises(ValueError):
                self.policy.validate_turn({**self.cmd, "prompt": "test", **bad}, self.spec)
        for bad in [dict(root="/"), dict(mounts=["/"]), dict(device="other")]:
            with self.assertRaises(ValueError):
                self.policy.binding({**self.cmd, **bad})
        with self.assertRaises(ValueError):
            self.policy.space(dict(self.cmd, space="../bad"), self.base)
        self.spec["allow_write"] = True
        with self.assertRaises(ValueError):
            Policy(self.config)

    def test_project_filter_and_docker_mount_modes(self):
        src = self.src / "lib"
        src.mkdir()
        (src / "notes.md").write_text("visible")
        (src / "hidden.py").write_text("password='synthetic'")
        (src / ".env").write_text("omitted")
        (src / "link.py").symlink_to(src / "notes.md")
        (src / "data").mkdir()
        (src / "data" / "input.sql").write_text("omitted")
        (src / "pipe.py").touch()
        (src / "pipe.py").unlink()
        os.mkfifo(src / "pipe.py")
        args = data_options(self.cmd, self.spec, self.space, self.base)
        self.assertEqual(["notes.md"], os.listdir(self.base / "source" / "lib"))
        self.assertEqual(2, len([x for x in args if "source,dst=" in x and x.endswith(",readonly")]))
        self.assertTrue(any("dst=/agent/sessions" in x and "readonly" not in x for x in args))
        self.assertTrue(any("dst=/workspace" in x and "readonly" not in x for x in args))
        self.assertNotIn("/var/run/docker.sock", " ".join(args))
        self.assertNotIn("credential", " ".join(args))
        flags = base_options(1000, 1000, "/opt/bin/codex")
        for flag in ("--network=none", "--cap-drop=ALL", "--read-only", "--security-opt=no-new-privileges"):
            self.assertIn(flag, flags)
        writable = dict(mounts=self.spec["mounts"], allow_write=True)
        args = data_options(dict(self.cmd, readonly=False), writable, self.space, self.base)
        self.assertTrue(all(",readonly" not in x for x in args))
        self.assertTrue(any("dst=/project," in x for x in args))

    def test_source_view_must_match_controller(self):
        with self.assertRaises(ValueError):
            self.policy.binding(self.cmd)
        self.policy.binding(dict(self.cmd, source_only=True))
        with self.assertRaises(ValueError):
            data_options(dict(self.cmd, readonly=False), self.spec, self.space, self.base)

    def test_unsafe_attachment_and_conflicting_file(self):
        workspace = self.space / "workspace"
        name = "b" * 16 + "-0-data"
        victim = self.base / "victim"
        victim.write_text("unchanged")
        (workspace / name).symlink_to(victim)
        with self.assertRaises(FileExistsError):
            write_uploads(workspace, dict(self.cmd, files=[[name, "aGk="]]))
        self.assertEqual(victim.read_text(), "unchanged")
        with self.assertRaises(ValueError):
            write_uploads(workspace, dict(self.cmd, files=[[name + "/../target", "aGk="]]))

    def test_runner_origin_and_credential_constraints(self):
        for host in ("http://test.invalid", "https://abc@example.invalid", "https://test.invalid/path"):
            with self.assertRaises(ValueError):
                Client(host, secrets.token_urlsafe(32))
        with self.assertRaises(ValueError):
            Client("https://test.invalid", "unsafe")

    def test_execution_keeps_runtime_separate_from_workspace(self):
        from contextlib import nullcontext
        from unittest.mock import Mock, patch

        from daisy_runner.docker import Docker

        test = Docker.__new__(Docker)
        test.image = "sha256:" + "a" * 64
        test.base = base_options(1000, 1000, "/opt/bin/codex")
        test.catalog = self.base / "catalog.json"
        test.catalog.write_text(json.dumps({"models": [{"slug": "example"}]}))
        test.url = "https://example.invalid/v1"
        test.credential = self.base / "unmounted-key"
        spec = dict(mounts=self.spec["mounts"])
        progress = Mock()
        progress.stop.is_set.return_value = False
        cmd = dict(self.cmd, prompt="sample", files=[])
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("daisy_runner.docker.codex.execute", return_value="completed") as execute,
            patch("daisy_runner.docker.proxy", return_value=nullcontext()),
        ):
            scratch = Path(tmp)
            self.assertEqual(test.execute(cmd, spec, self.space, scratch, progress), "completed")
            self.assertTrue((scratch / "runtime" / "relay.py").is_file())
            argv = execute.call_args.args[0]
            self.assertNotIn("unmounted-key", " ".join(argv))
            self.assertNotIn("example.invalid", " ".join(argv))
            self.assertNotIn("sample", argv)
            self.assertTrue((scratch / "runtime" / "config.toml").is_file())
        self.assertFalse((self.space / "workspace" / "config.toml").exists())


class ModelBoundary(unittest.TestCase):
    def test_only_fixed_model_route_receives_host_auth(self):
        import socket
        from unittest.mock import patch

        from daisy_runner.proxy import proxy

        with tempfile.TemporaryDirectory() as temp:
            key = Path(temp) / "token"
            key.write_text(secrets.token_urlsafe(32))
            sock = Path(temp) / "gateway"

            def post(path, payload):
                body = json.dumps(payload).encode()
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(3)
                    client.connect(str(sock))
                    client.sendall(
                        f"POST {path} HTTP/1.0\r\nContent-Length: {len(body)}\r\nX-Other: disallowed\r\n\r\n".encode()
                        + body
                    )
                    return client.makefile("rb").read()

            with patch("daisy_runner.proxy.http.client.HTTPSConnection") as upstream:
                response = upstream.return_value.getresponse.return_value
                response.status = 200
                response.read1.side_effect = [b"data: done\n\n", b""]
                with proxy(sock, "https://provider.invalid/api/v1", key, "model-a"):
                    with self.assertLogs(level="WARNING"):
                        for path, body in [
                            ("/other", {"model": "model-a"}),
                            ("/v1/responses", {"model": "model-b"}),
                            ("/v1/responses", {"model": "model-a", "tools": [{"type": "web_search"}]}),
                        ]:
                            self.assertIn(b"403", post(path, body))
                    upstream.assert_not_called()
                    output = post("/v1/responses", {"model": "model-a", "stream": True})
                    self.assertIn(b"data: done", output)
                    self.assertNotIn(key.read_bytes(), output)
                    upstream.assert_called_once_with("provider.invalid", None, timeout=240)
                    args = upstream.return_value.request.call_args.args
                    self.assertEqual(args[:2], ("POST", "/api/v1/responses"))
                    self.assertNotIn("X-Other", args[3])
                    self.assertEqual(args[3]["Authorization"], "Bearer " + key.read_text())
