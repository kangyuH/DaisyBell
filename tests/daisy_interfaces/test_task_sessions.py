"""Task workspace and turn invariants across the same HTTP surface used by the browser."""

import base64
import json
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from unittest.mock import patch

from daisy_v2.server import server
from daisy_v2.sessions.device import Device, Unavailable, sandbox
from daisy_v2.sessions.domain import Registry

from .session_fixture import FixtureDevice, config

SETTINGS = dict(agent="codex", model="model-a", effort="high")


class SessionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = config(temp.name)
        self.device = FixtureDevice()
        self.start()

    def start(self):
        with patch("daisy_v2.sessions.service.Device", return_value=self.device):
            self.http = server(self.config)
        thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)

    def api(self, op, *, project="paper", task="T-12", token="operator", status=200, **args):
        conn = HTTPConnection(*self.http.server_address, timeout=5)
        self.addCleanup(conn.close)
        path = f"/api/projects/{project}/sessions/{op}"
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        if op == "snapshot":
            conn.request("GET", f"/api/projects/{project}/snapshot", headers=headers)
        else:
            conn.request("POST", path, json.dumps(dict(task_id=task, **args)), headers=headers)
        response = conn.getresponse()
        if response.status != status:
            self.fail((op, status, response.status, response.read()[:200]))
        if op == "watch" and status == 200:
            self.addCleanup(response.close)
            return response
        return json.loads(response.read())

    def create(self, key="one", device="desk", **kwargs):
        return self.api("create", request_key=key, device=device, **SETTINGS, **kwargs).get("session_id")

    def send(self, sid, prompt="go", key="first", revision=0, **kwargs):
        return self.api(
            "send", request_key=key, session_id=sid, prompt=prompt, revision=revision, **SETTINGS, **kwargs
        ).get("turn_id")

    def finish(self, turn, **kwargs):
        events = self.api("watch", turn_id=turn, **kwargs)
        return [json.loads(line) for line in events][-1]["status"]

    def test_optional_disabled_registration_and_roles(self):
        self.assertNotIn("session_counts", self.api("snapshot", token="reader"))
        for token in ("reader", "helper"):
            self.api("catalog", token=token, status=403)
        self.api("catalog", project="glass", token="member", status=403)
        self.api("catalog", task="other", status=404)
        self.api("root", token="member", device="desk", root="/tmp", status=403)
        self.api("root", device="desk", root="/tmp", status=403)
        self.api("defaults", device="desk", agent="other", status=400)
        self.api(
            "create", device="desk", agent="codex", model="unknown", effort="low", request_key="k", status=400
        )
        self.create(device="absent", status=403)
        self.create(set_default=True, token="member", status=403)
        self.assertEqual([], self.api("catalog")["sessions"])
        self.device.online = False
        self.create(status=503)
        self.assertFalse(self.api("catalog", probe=True)["devices"][0]["exists"])
        self.assertEqual("unavailable", self.api("catalog", probe=True)["devices"][0]["status"])

    def test_roots_are_device_settings_defaults_are_project_settings(self):
        self.create()
        second_root = self.api("catalog")["devices"][0]["roots"][1]
        self.api("root", device="desk", root=second_root)
        self.create("two")
        self.create("three", task="T-13")
        self.create("four", project="glass")
        self.create("other", device="lab", set_default=True)
        catalog = self.api("catalog")
        self.assertEqual("lab", catalog["default_device"])
        self.assertEqual("desk", self.api("catalog", project="glass")["default_device"])
        self.assertNotIn(second_root, catalog["devices"][0]["workspace"])
        for args in (dict(task="T-13"), dict(project="glass")):
            self.assertIn(second_root, self.api("catalog", **args)["devices"][0]["workspace"])
        self.assertEqual(4, len(self.device.roots))
        self.assertEqual({"T-12": 3, "T-13": 1}, self.api("snapshot")["session_counts"])

    def test_files_and_transcripts_have_different_scopes(self):
        one, two, three = self.create(), self.create("two"), self.create("three", "lab")
        data = [dict(name="清单.txt", data=base64.b64encode(b"alpha").decode())]
        turn = self.send(one, files=data)
        self.assertEqual("completed", self.finish(turn))
        self.assertEqual(turn, self.send(one, files=data))
        self.send(one, "again", status=409)
        self.assertEqual(1, len(self.device.jobs))
        self.assertEqual("completed", self.finish(self.send(two, key="second")))
        self.assertEqual(self.device.jobs[0].directory, self.device.jobs[1].directory)
        self.assertIsNone(self.device.jobs[1].thread)
        self.assertEqual(1, len(self.api("files", device="desk")["files"]))
        self.assertEqual([], self.api("files", device="lab")["files"])
        self.assertEqual([], self.api("history", session_id=three)["turns"])
        self.api("history", session_id=one, task="T-13", status=404)
        self.api("watch", turn_id=turn, project="glass", status=404)
        self.api("interrupt", turn_id=turn, task="T-13", status=404)
        row = self.api("history", session_id=one)["turns"][0]
        self.assertEqual(2600, row["usage"]["used"])
        self.assertNotIn("data", row["files"][0])
        for name in ("..", "../x", "a\\b", "a\0b", "x/y"):
            self.send(two, key="bad", files=[dict(name=name, data="YQ==")], status=400)

    def test_permission_revision_and_shared_workspace_lock(self):
        one, two, three = self.create(), self.create("two"), self.create("three", "lab")
        access = dict(device="desk", revision=0, readonly=False, confirmed=True)
        self.api("access", token="member", status=403, **access)
        self.api("access", status=400, **dict(access, confirmed=False))
        self.api("access", **access)
        self.send(one, status=409)
        self.send(one, revision=1, token="member", status=403)
        turn = self.send(one, "wait", revision=1)
        self.assertTrue(self.device.started.wait(3))
        self.assertFalse(self.device.jobs[0].readonly)
        self.api("access", status=409, device="desk", revision=1, readonly=True)
        self.send(two, key="blocked", revision=1, status=409)
        other = self.send(three, key="other")
        self.assertEqual("completed", self.finish(other))
        self.assertTrue(self.device.jobs[-1].readonly)
        stream = self.api("watch", turn_id=turn)
        self.assertIn("处理中", json.loads(stream.readline())["delta"])
        stream.close()
        self.assertEqual(turn, next(c["running"] for c in self.api("catalog")["sessions"] if c["id"] == one))
        self.api("interrupt", turn_id=turn)
        self.assertEqual("interrupted", self.finish(turn))
        self.api("access", device="desk", revision=1, readonly=True)
        self.assertEqual("completed", self.finish(self.send(two, key="now", revision=2)))
        self.assertTrue(self.device.jobs[-1].readonly)

    def test_confirmed_handoff_and_resume_failure_do_not_copy_history(self):
        one = self.create()
        first = self.send(one, "private text")
        self.assertEqual("completed", self.finish(first))
        self.api("handoff", turn_id=first, summary="confirmed", status=400)
        self.api("handoff", turn_id=first, summary="confirmed", confirmed=True, task="T-13", status=404)
        self.api("handoff", turn_id=first, summary="confirmed", confirmed=True)
        self.assertEqual("resume_failed", self.finish(self.send(one, "missing", "next")))
        self.assertTrue(self.device.jobs[-1].thread)
        self.assertEqual(1, len(self.api("catalog")["sessions"]))
        self.assertEqual("completed", self.finish(self.send(self.create("new", "lab"), key="third")))
        job = self.device.jobs[-1]
        self.assertIsNone(job.thread)
        self.assertEqual("confirmed", job.context["handoffs"][0]["summary"])
        self.assertEqual("desk", job.context["handoffs"][0]["device"])
        self.assertNotIn("private text", str(job.context))
        self.assertEqual([], self.api("catalog", task="T-13")["handoffs"])

    def test_retries_races_and_recovery(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = set(pool.map(lambda i: self.create(), range(4)))
        self.assertEqual(1, len(ids))
        sid = ids.pop()
        self.create(device="lab", status=409)
        with ThreadPoolExecutor(max_workers=4) as pool:
            turns = set(pool.map(lambda i: self.send(sid, "wait"), range(4)))
        self.assertEqual(1, len(turns))
        turn = turns.pop()
        self.api("interrupt", turn_id=turn)
        self.assertEqual("interrupted", self.finish(turn))
        self.http.shutdown()
        self.http.server_close()
        with self.http.app.store.connection(True) as db:
            db.execute("UPDATE task_turns SET status='running',ended=NULL WHERE id=?", (turn,))
        self.start()
        self.assertEqual("lost", self.finish(turn))
        self.assertEqual(turn, self.send(sid, "wait"))
        self.assertEqual("completed", self.finish(self.send(sid, "new", "new")))

    def test_runtime_is_disabled_without_transport_and_has_no_native_fallback(self):
        spec = self.config["task_sessions"]
        binding = Registry(spec, self.config["projects"]).binding("paper", "desk")
        device = Device()
        self.assertEqual("registered", device.probe(binding, "/some"))
        with self.assertRaises(Unavailable):
            device.prepare(binding, "/some", "/some/task", existing=False)
        binding.spec["transport"] = []
        with (
            patch.object(device, "_canonical"),
            patch(
                "subprocess.run",
                side_effect=[subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 0), OSError],
            ) as run,
        ):
            self.assertEqual("unavailable", device.probe(binding, "/some"))
            self.assertEqual(3, run.call_count)
            self.assertEqual("/usr/bin/bwrap", run.call_args.args[0][0])
        for readonly in (True, False):
            argv = sandbox(binding, "/root/test", "chat", readonly=readonly)
            for mount in binding.mounts:
                self.assertEqual("--ro-bind" if readonly else "--bind", argv[argv.index(mount) - 1])
            self.assertIn("--disable-userns", argv)
            self.assertNotIn("--share-net", argv)
            self.assertEqual("--bind", argv[argv.index("/root/test/workspace") - 1])
        self.assertIn("/data/reference", binding.mounts)
        self.assertNotIn(
            "/data/reference", Registry(spec, self.config["projects"]).binding("glass", "desk").mounts
        )
        spec["projects"]["paper"]["external"]["desk"] = ["/"]
        with self.assertRaises(ValueError):
            Registry(spec, self.config["projects"])
