import io
import json
import sys
import subprocess
import time
from contextlib import redirect_stdout
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from daisy_agent.cursor_hook import decision
from daisy_agent.daemon import main, parser, Runner
from daisy_agent.mcp import Client, MCPError
from daisy_agent.products import registry, parse_report


class Queue:
    def __init__(self, receipts=()):
        self.receipts = iter(receipts)
        self.calls = []
        self.claim = {"project":"demo","batch_id":"b","run_id":"r","lease_token":"lease","session_token":"scoped"}
        self.items = [{"run_id":"r","attempts":0}]

    def call(self, name, **kw):
        self.calls.append((name,kw))
        if name == "dispatch_result":
            value = next(self.receipts)
            if isinstance(value, Exception):
                raise value
            return {"receipt":value}
        return {"queue_list":{"items":self.items},"queue_claim":self.claim,
                "queue_finish":{},"queue_release":{},"queue_renew":{},"queue_attempt":{}}[name]


class ProductExit:
    def __init__(self, *args):
        self.closed = False

    def poll(self):
        return 1

    def result(self):
        return {"product":"test", "exit_code":1, "cause":"product_exit"}

    def close(self):
        self.closed = True


class DispatcherTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "entries.json"
        self.configure({"sample":[sys.executable], "other":[sys.executable]})
        self.cfg = parser().parse_args(["--project","demo","--once","--registry",str(self.path)])
        self.stop=threading.Event()

    def configure(self, commands):
        self.path.write_text(json.dumps({"default":"sample", "entries":commands}))
        self.path.chmod(0o600)

    def test_empty_skips_product(self):
        q=Queue(); q.items=[]
        def unwanted(*args):
            self.fail("started a product")
        self.assertEqual(Runner(self.cfg,q,self.stop,unwanted).once(),"idle")

    def test_recovered_commit_skips_product(self):
        q=Queue([{"run":"r"}])
        def unwanted(*args):
            self.fail("started another product")
        self.assertEqual(Runner(self.cfg,q,self.stop,unwanted).once(),"completed")
        self.assertEqual(q.calls[-1],("queue_finish",{"project":"demo","run_id":"r","lease_token":"lease"}))

    def test_remote_check_needs_neither_bundled_skill_nor_connection(self):
        args = ["daisy", "--project", "demo", "--check", "--remote-skill", "--registry", str(self.path)]
        output = io.StringIO()
        with patch.object(sys, "argv", args), patch("daisy_agent.daemon.SKILL", self.root / "missing"), \
                patch("daisy_agent.daemon.Client") as client, redirect_stdout(output):
            self.assertEqual(main(), 0)
        client.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["skill_uri"], "skill://dispatcher/SKILL.md")

    def test_remote_recovered_commit_skips_manifest_and_entry(self):
        q = Queue([{"run": "r"}])
        self.cfg.remote_skill = True
        with patch("daisy_agent.daemon.SKILL", self.root / "missing"), patch("daisy_agent.daemon.Client") as client:
            self.assertEqual(Runner(self.cfg, q, self.stop, lambda *a: self.fail("launched")).once(), "completed")
        client.assert_not_called()
        self.assertNotIn("skill_version", q.calls[1][1])
        self.assertEqual(q.calls[-1][0], "queue_finish")

    def test_remote_manifest_validated_and_only_scoped_metadata_requested(self):
        self.cfg.remote_skill = True
        self.cfg.renew_interval = 3
        valid = {"uri": "skill://dispatcher/SKILL.md", "_meta": {"daisy_sha256": "a"*64, "daisy_size": 789}}
        for bad in [None, {}, {"resources": [valid, valid]}, {"resources": [dict(valid, uri="file:///tmp/x")]},
                    {"resources": [dict(valid, _meta={})]},
                    *({"resources": [dict(valid, _meta=dict(valid["_meta"], daisy_size=x))]}
                      for x in (0, True, 2**20 + 1)),
                    {"resources": [dict(valid, _meta=dict(valid["_meta"], daisy_sha256="x"*64))]}]:
            q = Queue([None, None])
            with self.subTest(listing=bad), patch.object(Client, "connect"), \
                    patch.object(Client, "rpc", autospec=True, return_value=bad) as rpc:
                self.assertEqual(Runner(self.cfg, q, self.stop, lambda *a: self.fail("launched")).once(), "released")
                client, method, params = rpc.call_args.args
                rpc.assert_called_once()
                self.assertEqual((client.token, client.url), ("scoped", self.cfg.url))
                self.assertLessEqual(client.timeout, 1)
                self.assertEqual((method, params), ("resources/list", {}))
                self.assertEqual(q.calls[-1][1]["error"], "startup_failed")
                self.assertEqual(q.calls[-2][1]["outcome"], "startup_failed")

    def test_remote_manifest_transport_error_checks_receipt_before_releasing(self):
        q = Queue([None, {"run": "r"}])
        self.cfg.remote_skill = True
        output = io.StringIO()
        with patch.object(Client, "connect", side_effect=MCPError("transport", "private")), redirect_stdout(output):
            self.assertEqual(Runner(self.cfg, q, self.stop, lambda *a: self.fail("launched")).once(), "completed")
        self.assertEqual(q.calls[-1][0], "queue_finish")
        self.assertNotIn("private", output.getvalue())

    def test_process_error_after_commit_confirms_durable_receipt(self):
        q=Queue([None,{"run":"r"}])
        self.assertEqual(Runner(self.cfg,q,self.stop,ProductExit).once(),"completed")

    def test_claim_selects_native_runtime_without_changing_daemon_default(self):
        choices = []
        def capture(runtime, *args):
            choices.append(runtime)
            return ProductExit()
        for override in ("other", None):
            q = Queue([None, {"run": "r"}])
            if override:
                q.claim["runtime"] = override
            self.assertEqual(Runner(self.cfg, q, self.stop, capture).once(), "completed")
            claim_args = next(args for name, args in q.calls if name == "queue_claim")
            self.assertEqual(claim_args["product"], "sample")
            self.assertEqual(claim_args["entries"], ["sample","other"])
            self.assertEqual(q.calls[0][1]["entries"], claim_args["entries"])
        self.assertEqual(choices, ["other", "sample"])

    def test_no_receipt_releases_the_same_run(self):
        q=Queue([None,None])
        self.assertEqual(Runner(self.cfg,q,self.stop,ProductExit).once(),"released")
        self.assertEqual(q.calls[-1],("queue_release",{"project":"demo","run_id":"r",
            "lease_token":"lease","terminal":False,"error":"product_exit"}))

    def test_unknown_commit_does_not_release_or_confirm(self):
        q=Queue([None,MCPError("transport")])
        with self.assertRaises(MCPError):
            Runner(self.cfg,q,self.stop,ProductExit).once()
        self.assertEqual(q.calls[-1][0],"dispatch_result")

    def test_unknown_selection_never_becomes_a_command(self):
        for invalid in ("sample --evil", "/bin/sh", "custom", "", None, [], "sample\n"):
            q = Queue([None, None])
            q.claim["runtime"] = invalid
            with self.subTest(invalid=invalid):
                result = Runner(self.cfg, q, self.stop, lambda *args: self.fail("launched")).once()
                self.assertEqual(result, "released")
                self.assertEqual(q.calls[-2][1]["outcome"], "startup_failed")

    def test_snapshot_survives_registry_replacement_while_claiming(self):
        class QueueWithReload(Queue):
            def call(inner, name, **kw):
                if name == "queue_claim":
                    self.configure({"sample":[sys.executable, "new"]})
                return super().call(name, **kw)
        commands = []
        def capture(runtime, argv, *args):
            commands.append(argv)
            return ProductExit()
        for _ in range(2):
            Runner(self.cfg, QueueWithReload([None, None]), self.stop, capture).once()
        self.assertEqual(commands, [[sys.executable],[sys.executable, "new"]])

    def test_check_never_installs_polls_or_launches(self):
        marker = self.root / "marker"
        self.configure({"sample":[sys.executable,"-c",f"open({str(marker)!r},'w').close()"]})
        env_file = self.root / "empty.env"
        env_file.touch()
        install = Path(__file__).resolve().parents[2] / "deployment" / "install_unit.py"
        command = [sys.executable, "-B", str(install), "dispatcher", "--project", "demo", "--check",
                   "--registry", str(self.path), "--env-file", str(env_file)]
        proc = subprocess.run(command, env={"XDG_CONFIG_HOME":str(self.root)}, capture_output=True,
                              text=True, timeout=10, check=True)
        self.assertEqual(json.loads(proc.stdout)["entries"], ["sample"])
        self.assertFalse(marker.exists())
        self.assertFalse((self.root / "systemd").exists())
        self.configure({"sample":[str(self.root / "missing")]})
        self.assertNotEqual(subprocess.run(command, capture_output=True, timeout=10).returncode, 0)

    def test_oversized_output_cannot_forge_a_receipt(self):
        self.configure({"sample":[sys.executable, "-c", "print('x'*9000)"]})
        q = Queue([None, None])
        self.assertEqual(Runner(self.cfg, q, self.stop).once(), "released")
        self.assertEqual(q.calls[-1][1]["error"], "invalid_response")

    def test_invalid_registry_does_not_claim(self):
        for bad in ([], ["relative"], ["/bin/echo", "x\n"], ["/bin/echo", None], "a string"):
            self.configure({"sample":bad})
            with self.assertRaises(ValueError):
                registry(self.path)
        for name in ("a"*33, "Sample", "../a", "$(whoami)", "app ", "a\n"):
            self.configure({"sample":[sys.executable],name:[sys.executable]})
            with self.assertRaises(ValueError):
                registry(self.path)
        self.configure({"sample":[sys.executable]})
        self.path.chmod(0o666)
        q = Queue()
        with self.assertRaises(ValueError):
            Runner(self.cfg, q, self.stop).once()
        self.assertFalse(q.calls)
        self.path.chmod(0o600)
        self.path.write_text('{"default":"sample","entries":{"sample":["/a"],"sample":["/b"]}}')
        with self.assertRaises(ValueError):
            registry(self.path)

    def test_scoped_stdin_no_shell_no_credential_inheritance_or_raw_diagnostics(self):
        q = Queue([None, None])
        q.claim.update(reason="rerun", instruction="Line\n$(touch should-not-run)", messages=["private"])
        dump = self.root / "dump"
        code = ("import json,sys,os; req=json.load(sys.stdin); "
                "json.dump([req,dict(os.environ),sys.argv,os.getcwd()],open(sys.argv[1],'w')); "
                "print('secret',file=sys.stderr); "
                "print(json.dumps(dict(version=1,status='ok',receipt='secret',session_id='secret')))")
        self.configure({"sample":[sys.executable,"-c",code,str(dump)]})
        output = io.StringIO()
        with patch.dict(os.environ, {"DAISY_DAEMON_TOKEN":"secret", "PROVIDER_KEY":"secret",
                                     "DAISY_DAEMON_TOKEN_FILE":"secret"}), redirect_stdout(output):
            self.assertEqual(Runner(self.cfg, q, self.stop).once(), "released")
        req, env, argv, cwd = json.loads(dump.read_text())
        self.assertEqual(set(req), {"version","run_id","batch_id","project","reason","instruction",
                                    "skill_file","skill_sha256","session_token","mcp_url"})
        self.assertEqual(req["session_token"], "scoped")
        self.assertEqual(req["instruction"], q.claim["instruction"])
        self.assertFalse(Path(cwd).exists())
        self.assertNotIn("secret", json.dumps(env) + output.getvalue())
        self.assertNotIn("scoped", json.dumps([env,argv]) + output.getvalue())
        self.assertEqual(q.calls[-1][1]["error"], "session_ended_without_receipt")

    def test_report_is_bounded_and_redacted(self):
        for raw in (b"x"*100000, b"[]", b"{}{}", b'{"version":1,"status":"ok","status":"error"}'):
            self.assertEqual(parse_report(raw), {"cause":"invalid_response"})
        data = dict(version=1,status="error",stage="model_session",reason="model_length",
                    session_id="secret",details="secret",input_tokens=-1,request_retries=0)
        self.assertEqual(parse_report(json.dumps(data).encode()),
                         {"cause":"model_length","stage":"model_session","request_retries":0})
        data.update(stage="secret",reason="secret",output_tokens=True)
        self.assertEqual(parse_report(json.dumps(data).encode()), {"cause":"runtime_failure","request_retries":0})

    def test_renew_failure_closes_product_without_releasing(self):
        class LostQueue(Queue):
            def call(inner, name, **kw):
                if name == "queue_renew":
                    raise MCPError("lease_conflict")
                return super().call(name, **kw)
        class Hanging(ProductExit):
            def poll(self):
                return None
        q = LostQueue([None])
        self.cfg.renew_interval = 0.01
        proc = Hanging()
        with self.assertRaises(MCPError):
            Runner(self.cfg, q, self.stop, lambda *args: proc).once()
        self.assertTrue(proc.closed)
        self.assertFalse(any(n in ("queue_finish","queue_release") for n,_ in q.calls))

    def test_timeout_kills_process_group_and_removes_workspace(self):
        q = Queue([None, None])
        marker = self.root / "child"
        code = ("import os,sys,time,signal; "
                "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                "pid=os.fork(); pid and open(sys.argv[1],'w').write(str(pid)); time.sleep(30)")
        self.configure({"sample":[sys.executable,"-c",code,str(marker)]})
        self.cfg.temp_root = str(self.root)
        self.cfg.session_timeout = 0.8
        self.assertEqual(Runner(self.cfg, q, self.stop).once(), "released")
        self.assertEqual(q.calls[-1][1]["error"],"session_timeout")
        self.assertFalse(list(self.root.glob("dispatch-*")))
        proc = Path("/proc") / marker.read_text() / "stat"
        for _ in range(50):
            try:
                if proc.read_text().split()[2] == "Z":
                    break
            except FileNotFoundError:
                break
            time.sleep(0.01)
        else:
            self.fail("child still running")

    def test_hook_accepts_only_dispatcher_inputs(self):
        w=Path("/tmp/example")
        self.assertTrue(decision({"hook_event_name":"beforeMCPExecution","mcp_server_name":"daisy"},w))
        self.assertFalse(decision({"hook_event_name":"beforeMCPExecution","mcp_server_name":"other"},w))
        self.assertFalse(decision({"tool_name":"Shell"},w))
        self.assertFalse(decision({"tool_name":"Read","tool_input":{"path":"/outside/file"}},w))
        self.assertTrue(decision({"tool_name":"Read","tool_input":{"path":".cursor/skills/dispatcher/SKILL.md"}},w))

    def test_cleartext_rejected_off_host(self):
        with self.assertRaises(ValueError):
            Client("http://192.0.2.1/mcp","test")
