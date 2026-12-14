import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from daisy_agent.cursor_hook import decision
from daisy_agent.daemon import parser, Runner
from daisy_agent.mcp import Client, MCPError
from daisy_agent.products import prepare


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
        self.cfg=parser().parse_args(["--project","demo","--once"])
        self.stop=threading.Event()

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

    def test_process_error_after_commit_confirms_durable_receipt(self):
        q=Queue([None,{"run":"r"}])
        self.assertEqual(Runner(self.cfg,q,self.stop,ProductExit).once(),"completed")

    def test_claim_selects_native_runtime_without_changing_daemon_default(self):
        self.cfg.runtime = "pi"
        choices = []
        def capture(runtime, *args):
            choices.append(runtime)
            return ProductExit()
        for override in ("cursor-cli", None):
            q = Queue([None, {"run": "r"}])
            if override:
                q.claim["runtime"] = override
            self.assertEqual(Runner(self.cfg, q, self.stop, capture).once(), "completed")
            claim_args = next(args for name, args in q.calls if name == "queue_claim")
            self.assertEqual(claim_args["product"], "pi")
        self.assertEqual(choices, ["cursor-cli", "pi"])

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

    def test_per_product_credentials_and_skill(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{
                "DAISY_DAEMON_TOKEN":"secret-daemon","DEEPSEEK_API_KEY":"secret-model"}):
            for runtime in ("pi","cursor-cli"):
                work=Path(d)/runtime
                work.mkdir()
                argv,env,cwd,data=prepare(work,runtime,self.cfg,"http://127.0.0.1/mcp",Queue().claim)
                self.assertNotIn("DAISY_DAEMON_TOKEN",env)
                self.assertNotIn("lease",data.decode())
                if runtime=="pi":
                    self.assertEqual(json.loads(data)["token"],"scoped")
                else:
                    self.assertNotIn("DEEPSEEK_API_KEY",env)
                    self.assertTrue((cwd/".cursor/skills/dispatcher/SKILL.md").exists())
                    self.assertNotIn("scoped",(cwd/".cursor/mcp.json").read_text())
                    self.assertNotIn("secret-daemon"," ".join(argv))

    def test_gateway_key_is_scoped_to_pi(self):
        settings = {"DAISY_PI_BASE_URL": "https://models.example.org/v1/",
                    "DAISY_PI_API_KEY": "test-gateway", "DEEPSEEK_API_KEY": "test-direct"}
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, settings, clear=True):
            os.environ["HOME"] = d
            for runtime in ("pi", "cursor-cli"):
                work = Path(d) / runtime
                work.mkdir()
                argv, env, _, payload = prepare(work, runtime, self.cfg, "http://localhost/mcp", Queue().claim)
                self.assertNotIn("DEEPSEEK_API_KEY", env)
                self.assertNotIn("test-gateway", " ".join(argv) + payload.decode())
                if runtime == "pi":
                    self.assertEqual(env["DAISY_PI_API_KEY"], "test-gateway")
                    self.assertEqual(env["DAISY_PI_BASE_URL"], "https://models.example.org/v1")
                else:
                    self.assertNotIn("DAISY_PI_API_KEY", env)
                    self.assertNotIn("DAISY_PI_BASE_URL", env)

    def test_direct_key_and_gateway_config_are_not_interchangeable(self):
        from daisy_agent.products import pi_environment
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY":"test-direct"}, clear=True):
            self.assertEqual(pi_environment(), {"DEEPSEEK_API_KEY":"test-direct"})
            os.environ["DAISY_PI_BASE_URL"] = "http://127.0.0.1:8000/v1"
            with self.assertRaisesRegex(ValueError, "missing_model_key"):
                pi_environment()
            os.environ["DAISY_PI_API_KEY"] = "test-gateway"
            self.assertEqual(pi_environment()["DAISY_PI_API_KEY"], "test-gateway")
            for invalid in ("", "http://models.example.org", "https://user@models.example.org",
                            "https://models.example.org/v1?key=demo", "https://models.example.org:bad",
                            "http://[::1", "https://example.org/#abc"):
                os.environ["DAISY_PI_BASE_URL"] = invalid
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "invalid_model_endpoint"):
                    pi_environment()
            del os.environ["DAISY_PI_BASE_URL"]
            with self.assertRaisesRegex(ValueError, "invalid_model_endpoint"):
                pi_environment()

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
