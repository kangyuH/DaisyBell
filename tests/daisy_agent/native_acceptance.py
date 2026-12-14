"""Run a native product against a new synthetic project and its real HTTP MCP/SQLite service.

PYTHONPATH=. python3 tests/daisy_agent/native_acceptance.py --runtime cursor-cli --case split
Use --controlled-model only with Pi's single-create case. The controlled test
replaces only the provider's response stream. The Pi SDK and MCP stay live.
"""
import argparse
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
from urllib.request import Request, urlopen
from unittest.mock import patch

from daisy_agent import products
from daisy_agent.daemon import parser as daemon_parser, Runner
from daisy_agent.mcp import Client
from daisy_v2.server import server

PROJECT = "synthetic"


def scenario(case):
    if case == "split":
        tasks = [
            {"id":"periods","title":"各期盘点交付"},
            {"id":"p6","title":"第六期样品盘点","parent_id":"periods"},
            {"id":"standards","title":"跨期工作规范"},
            {"id":"form","title":"盘点表模板维护","parent_id":"standards"},
        ]
        knowledge = ("这是虚构的收纳工作室。各期的实物清点和复点计入该期盘点任务。"
                     "跨期沿用的盘点表单规则计入模板维护任务。同一交付已有事项时追加进展。")
        messages = [
            ("sample-note", "第六期的蓝色托盘需要逐盘复点。另外以后每期盘点表都要记录复核人姓名。"),
            ("sample-request", "@助手 请登记上面两件事：蓝色托盘复点明天下午交数，模板里的复核人栏下期也要保留。"),
        ]
        return tasks, knowledge, messages
    return [], "这是独立虚构项目。交付物独立建项，正文和标题使用简体中文。", [
        ("synthetic-source", "@助手 请新增一项独立任务“清点样品盒”，记录需要完成样品盒清点。")]


def verify(case, db, receipt, messages):
    actions = receipt["actions"]
    member_ids = {m for m,_ in messages}
    expected = {"p6":"托盘","form":"复核人"} if case == "split" else None
    if expected is not None:
        assert len(actions) == 2 and {a["task_id"] for a in actions} == set(expected), actions
        assert all(a["kind"] == "follow" for a in actions), actions
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 4
    else:
        assert len(actions) == 1 and actions[0]["kind"] == "create", actions
    evidence = []
    refs_by_message = {m:set() for m in member_ids}
    for a in actions:
        event = db.execute(
            """SELECT e.task_id,d.body FROM events e JOIN dispatch_actions d ON d.event_id=e.id
               WHERE e.id=? AND d.run_id=? AND d.ref=?""", (a["event_id"], receipt["run_id"], a["ref"]),
        ).fetchone()
        assert event and event["task_id"] == a["task_id"]
        if expected is not None:
            assert expected[a["task_id"]] in event["body"], (a["task_id"],event["body"])
        else:
            task = db.execute("SELECT title FROM tasks WHERE id=?", (a["task_id"],)).fetchone()
            assert "样品盒" in task[0], task[0]
        source_ids = {row[0] for row in db.execute("SELECT message_id FROM sources WHERE event_id=?", (a["event_id"],))}
        assert source_ids == member_ids, (a["task_id"],source_ids)
        evidence.append({"task_id":a["task_id"],"kind":a["kind"],"sources":sorted(source_ids)})
        for mid in source_ids:
            refs_by_message[mid].add(a["ref"])
    declared = {row["message_id"]:set(row.get("actions",[])) for row in receipt["dispositions"]}
    assert declared == refs_by_message, (declared,refs_by_message)
    return evidence


def run(runtime, controlled=False, timeout=160, case="create"):
    if controlled and (runtime != "pi" or case != "create"):
        raise ValueError("controlled provider is available for the Pi create case only")
    tasks, knowledge, messages = scenario(case)
    initial = {"seed_tasks":tasks,"knowledge":knowledge,"messages":messages}
    digest = hashlib.sha256(json.dumps(initial,sort_keys=True).encode()).hexdigest()
    ingress,token = secrets.token_urlsafe(24),secrets.token_urlsafe(24)
    with tempfile.TemporaryDirectory(prefix="daisy-native-test-") as work:
        config={"db":str(Path(work)/"db.sqlite3"),"host":"127.0.0.1","port":0,
            "lease_seconds":24,"projects":{PROJECT:{"identity":"fixture","chat_id":"test-chat",
            "mentions":["test-bot"],"knowledge":knowledge,"seed_tasks":tasks}},
            "tokens":{ingress:{"role":"ingress","projects":[PROJECT]},
                      token:{"role":"daemon","projects":[PROJECT]}}}
        with server(config) as http:
            thread=threading.Thread(target=http.serve_forever,daemon=True)
            thread.start()
            root="http://127.0.0.1:" + str(http.server_port)
            tools=[]
            original=http.app.call
            def audit(auth, credential, name, args):
                response=original(auth,credential,name,args)
                tools.append(name)
                return response
            http.app.call=audit
            try:
                for i,(mid,text) in enumerate(messages):
                    event={"identity":"fixture","chat_id":"test-chat","topic_id":"topic",
                        "message_id":mid,"mentions":["test-bot"] if i==len(messages)-1 else [],"text":text}
                    req=Request(root+"/api/events",data=json.dumps(event).encode(),headers={
                        "Authorization":"Bearer "+ingress,"Content-Type":"application/json"})
                    with urlopen(req,timeout=10) as reply:
                        identifiers=json.load(reply)
                url=root+"/mcp"
                cfg=daemon_parser().parse_args(["--url",url,"--project",PROJECT,"--runtime",runtime,
                    "--session-timeout",str(timeout),"--renew-interval","5","--once"])
                cfg.temp_root=work
                mcp=Client(url,token)
                mcp.connect()
                original_prepare=products.prepare
                def controlled_prepare(*args):
                    argv,env,cwd,data=original_prepare(*args)
                    argv=[argv[0],"--import",str(Path(__file__).with_name("pi_provider_fixture.mjs").resolve()),*argv[1:]]
                    return argv,env,cwd,data
                fixture_env = {"DEEPSEEK_API_KEY":"synthetic-test-value"}
                if controlled and ("DAISY_PI_BASE_URL" in os.environ or "DAISY_PI_API_KEY" in os.environ):
                    fixture_env.update(DAISY_PI_BASE_URL="https://models.example.org/v1",
                                       DAISY_PI_API_KEY="synthetic-gateway-key")
                with (patch.object(products,"prepare",controlled_prepare) if controlled else nullcontext()), (
                        patch.dict(os.environ, fixture_env) if controlled else nullcontext()):
                    outcome=Runner(cfg,mcp,threading.Event()).once()
                run_id=identifiers["run_id"]
                final=mcp.call("dispatch_result",project=PROJECT,run_id=run_id)
                assert outcome=="completed" and final["state"]=="done", (outcome,tools)
                receipt=final["receipt"]
                with http.app.store.connection() as db:
                    evidence=verify(case,db,receipt,messages)
                attempts=[a for a in http.app.store.snapshot(PROJECT)["attempts"] if a["run_id"]==run_id]
                assert len(attempts)==1
                attempt=attempts[0]
                assert attempt["product"]==runtime and attempt["outcome"]=="completed",attempt
                assert attempt["session_id"] and attempt["session_started"] and attempt["ended"] and attempt["exit_code"]==0
                assert attempt["skill_version"]==hashlib.sha256(products.SKILL.read_bytes()).hexdigest()
                assert {"queue_claim","queue_attempt","batch_context","project_context","task_tree","apply_decision","queue_finish"}<=set(tools),tools
                print(json.dumps({"product":runtime,"provider":"controlled" if controlled else "live",
                    "case":case,"initial_state_sha256":digest,"result":"passed","events":len(evidence),
                    "sources":sum(len(a["sources"]) for a in evidence),"dispositions":len(receipt["dispositions"]),
                    "evidence":evidence,"run_id":run_id,"session_id":attempt["session_id"],"tools":tools},ensure_ascii=False))
            finally:
                http.shutdown()
                thread.join()


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--runtime",choices=["pi","cursor-cli"],required=True)
    p.add_argument("--controlled-model",action="store_true")
    p.add_argument("--case",choices=["create","split"],default="create")
    p.add_argument("--timeout",type=float,default=160)
    args=p.parse_args()
    run(args.runtime,args.controlled_model,args.timeout,args.case)
