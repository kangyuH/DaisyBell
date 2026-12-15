"""Exercise actual daemon takeover against the HTTP service and persisted SQLite ledger."""
from pathlib import Path
import json
import sys
import secrets
import tempfile
import threading
import unittest

from daisy_agent.daemon import Runner, parser
from daisy_agent.mcp import Client
from daisy_v2.server import server


class LeaseRecoveryTest(unittest.TestCase):
    def test_new_daemon_confirms_committed_batch_without_starting_an_agent(self):
        with tempfile.TemporaryDirectory() as root:
            token=secrets.token_urlsafe(32)
            config={"db":str(Path(root)/"test.sqlite3"),"port":0,"lease_seconds":30,
                    "projects":{"demo":{"identity":"fixture","chat_id":"group","mentions":["bot"]}},
                    "tokens":{token:{"role":"daemon","projects":["demo"]}}}
            with server(config) as http:
                now=[100.]
                http.app.store.clock=lambda:now[0]
                thread=threading.Thread(target=http.serve_forever,daemon=True)
                thread.start()
                try:
                    ids=http.app.store.ingest({"identity":"fixture","chat_id":"group","message_id":"m1",
                        "text":"Please count the sample boxes.","mentions":["bot"]},["demo"])
                    url=f"http://127.0.0.1:{http.server_port}/mcp"
                    scheduler=Client(url,token)
                    scheduler.connect()
                    claim=scheduler.call("queue_claim",project="demo",run_id=ids["run_id"],owner="first")
                    dispatcher=Client(url,claim["session_token"])
                    dispatcher.connect()
                    dispatcher.call("batch_context",project="demo",batch_id=ids["batch_id"])
                    receipt=dispatcher.call("apply_decision",project="demo",run_id=ids["run_id"],key="first",
                        actions=[{"ref":"box","kind":"create","title":"Count sample boxes",
                                  "body":"Count the synthetic sample boxes.","sources":["m1"]}],
                        dispositions=[{"message_id":"m1","actions":["box"]}])["receipt"]
                    self.assertEqual(scheduler.call("queue_list",project="demo")["items"],[])
                    # Machine A never confirms. Machine B uses a separate initialized connection.
                    now[0]+=31
                    second=Client(url,token)
                    second.connect()
                    registry=Path(root)/"entries.json"
                    registry.write_text(json.dumps({"default":"sample","entries":{"sample":[sys.executable]}}))
                    registry.chmod(0o600)
                    cfg=parser().parse_args(["--url",url,"--registry",str(registry),"--owner","second","--project","demo"])
                    def unexpected_product(*args):
                        self.fail("takeover attempted to run a second model session")
                    self.assertEqual(Runner(cfg,second,threading.Event(),unexpected_product).once(),"completed")
                    self.assertEqual(second.call("dispatch_result",project="demo",run_id=ids["run_id"]),
                                     {"receipt":receipt,"state":"done"})
                    records=http.app.store.snapshot("demo")["attempts"]
                    self.assertEqual([attempt["outcome"] for attempt in records],["lease_expired","recovered"])
                    self.assertEqual(records[1]["product"],"sample")
                    with http.app.store.connection() as db:
                        self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0],1)
                        self.assertEqual(db.execute("SELECT count(*) FROM lease_history").fetchone()[0],2)
                finally:
                    http.shutdown()
                    thread.join()
