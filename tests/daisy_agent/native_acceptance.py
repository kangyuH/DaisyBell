"""Run a native product against a new synthetic project and its real HTTP MCP/SQLite service.

PYTHONPATH=. python3 tests/daisy_agent/native_acceptance.py --registry /private/entries.json --case split
Use --controlled-model with Pi for deterministic tool calls. The controlled test
replaces only the provider's response stream. The Pi SDK and MCP stay live.
"""
import argparse
import hashlib
import json
import shutil
from pathlib import Path
import re
import secrets
import tempfile
import threading
from urllib.request import Request, urlopen

from daisy_agent import products
from daisy_agent.daemon import parser as daemon_parser, Runner
from daisy_agent.mcp import Client
from daisy_v2.server import server

PROJECT = "synthetic"


def scenario(case):
    if case == "review":
        tasks = [{"id": "release", "title": "发布示例站点"}]
        knowledge = "本话题讨论示例站点发布前的准备工作。"
        messages = [("m1", "失效链接清单 https://example.org/checklist"),
                    ("m2", "请逐项核查清单里的失效链接，反馈核查结果。")]
        return tasks, knowledge, messages
    if case != "create":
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
        if case == "rewrite":
            messages = [("shared", "第六期样品盘点和盘点表模板维护可能都要延期到下周五。")]
        elif case == "negative":
            messages = [
                ("reference", "第六期样品盘点按盘点表模板维护上次的方案处理。"),
                ("uncertain", "另有一件事可能和这两项都有关，具体还不清楚。"),
            ]
        elif case == "confirm":
            messages = [
                ("checked", "第六期样品盘点已重新核对过了。"),
                ("result", "结果没问题。"),
                ("close", "那就按这个收口。"),
            ]
        return tasks, knowledge, messages
    return [], "这是独立虚构项目。交付物独立建项，正文和标题使用简体中文。", [
        ("synthetic-source", "@助手 请新增一项独立任务“清点样品盒”，记录需要完成样品盒清点。")]


def expected_sources(case, messages):
    if case == "split":
        return {
            "p6": {"sample-note": "第六期的蓝色托盘需要逐盘复点", "sample-request": "蓝色托盘复点明天下午交数"},
            "form": {"sample-note": "以后每期盘点表都要记录复核人姓名", "sample-request": "模板里的复核人栏下期也要保留"},
        }
    if case == "rewrite":
        return {
            "p6": {"shared": "第六期样品盘点可能要延期到下周五"},
            "form": {"shared": "盘点表模板维护可能要延期到下周五"},
        }
    if case == "negative":
        return {"p6": {"reference": dict(messages)["reference"]}}
    if case == "confirm":
        return {"p6": dict(messages)}
    return {}


def controlled_decision(case, messages, child_id=None):
    if case == "review":
        action = dict(ref="review", sources=[mid for mid, _ in messages])
        if child_id:
            action.update(kind="follow", task_id=child_id, version=1, body="已核查一半。")
        else:
            action.update(kind="create", parent_id="release", title="失效链接核查",
                          body="逐项核查清单中的失效链接并反馈结果。")
        return dict(actions=[action], dispositions=[dict(message_id=mid, actions=["review"]) for mid, _ in messages])
    if case == "create":
        return dict(actions=[dict(ref="check", kind="create", title="清点样品盒", body="需要完成样品盒清点。",
                                  sources=["synthetic-source"])],
                    dispositions=[dict(message_id="synthetic-source", actions=["check"])])
    actions = []
    refs = {mid: [] for mid, _ in messages}
    for tid, excerpts in expected_sources(case, messages).items():
        sources = []
        for mid, text in excerpts.items():
            source = dict(message_id=mid, mode="original")
            if case == "split":
                source.update(mode="extract", text=text)
            elif case == "rewrite":
                source.update(mode="rewrite", text=text, group="deadline", original=dict(messages)[mid])
            sources.append(source)
            refs[mid].append(tid)
        actions.append(dict(ref=tid, kind="follow", task_id=tid, version=1, sources=sources,
                            body="".join(excerpts.values())))
    dispositions = [dict(message_id=mid, actions=links) if links else
                    dict(message_id=mid, noop="未说明新的变化及归属。") for mid, links in refs.items()]
    return dict(actions=actions, dispositions=dispositions)


def verify(case, db, snapshot, receipt, messages, developer, child_id=None):
    actions = receipt["actions"]
    expected = expected_sources(case, messages)
    versions = {task["id"]: task["version"] for task in snapshot["tasks"]}
    if case == "review":
        action, = actions
        assert action["kind"] == ("follow" if child_id else "create"), actions
        child = child_id or action["task_id"]
        assert action["task_id"] == child and child != "release", actions
        assert versions == {"release": 1, child: 2 if child_id else 1}, versions
        assert next(t for t in snapshot["tasks"] if t["id"] == child)["parent_id"] == "release"
    elif expected:
        assert len(actions) == len(expected) and {a["task_id"] for a in actions} == set(expected), actions
        assert all(a["kind"] == "follow" for a in actions), actions
        assert versions == {tid: 1 + (tid in expected) for tid in ("periods", "standards", "p6", "form")}, versions
    else:
        assert len(actions) == 1 and actions[0]["kind"] == "create", actions
        assert "样品盒" in snapshot["tasks"][0]["title"]
    evidence = []
    refs_by_message = {mid: set() for mid, _ in messages}
    groups = set()
    originals = dict(messages)
    for action in actions:
        tid, eid = action["task_id"], action["event_id"]
        owner = db.execute(
            """SELECT e.task_id, d.body FROM events e JOIN dispatch_actions d ON d.event_id=e.id
               WHERE e.id=? AND d.run_id=? AND d.ref=?""", (eid, receipt["run_id"], action["ref"]),
        ).fetchone()
        assert owner and owner["task_id"] == tid and owner["body"]
        if case == "split":
            assert {"p6": "托盘", "form": "复核人"}[tid] in owner["body"], owner["body"]
        detail = developer.call("task_detail", project=PROJECT, task_id=tid)
        assert len(detail["events"]) == (2 if child_id else 1)
        event, = (e for e in detail["events"] if e["id"] == eid)
        shown = {msg["id"]: msg["text"] for msg in event["messages"]}
        assert event["body"] == "\n".join(shown.values())
        assert all("original_text" not in msg for msg in event["messages"])
        assert set(event["sources"]) == set(shown) == set(expected.get(tid, originals)), event
        assert {link["message_id"] for link in snapshot["sources"] if link["event_id"] == eid} == set(shown)
        if case == "review":
            assert shown == originals and all(m["source_type"] == "original" for m in event["messages"]), event
        if expected and case != "rewrite":
            for mid, text in expected[tid].items():
                # A model may include edge punctuation or the introductory request.
                assert text.rstrip("。") in shown[mid], (tid, mid, shown[mid])
        if case in ("split", "rewrite"):
            mode = "extract" if case == "split" else "rewrite"
            assert all(m["source_type"] == mode for m in event["messages"]), (tid, mode, shown)
            parts = [f for f in snapshot["fragments"] if f["event_id"] == eid]
            assert len(parts) == len(shown)
            for f in parts:
                mid, text = f["message_id"], f["text"]
                assert text == shown[mid]
                original = originals[mid][f["start"]:f["end"]]
                if case == "split":
                    assert f["mode"] == "extract" and text == original
                    assert ("复核人" if tid == "p6" else "托盘") not in text
                else:
                    assert f["mode"] == "rewrite" and original.rstrip("。") == originals[mid].rstrip("。")
                    # Keep the subject, uncertainty and deadline, allowing equivalent phrasing.
                    title = {"p6": "第六期样品盘点", "form": "盘点表模板维护"}[tid]
                    assert re.fullmatch(title + r"也?可能也?(?:要|需要|会)?延期[到至]下周五[。.]?", text), (tid, text)
                    groups.add(f["group_id"])
            full = developer.call("task_detail", project=PROJECT, task_id=tid, include_original=True)
            assert {m["id"]: m["original_text"] for m in full["events"][0]["messages"]} == originals
        for mid in shown:
            refs_by_message[mid].add(action["ref"])
        evidence.append(dict(task_id=tid, kind=action["kind"], sources=sorted(shown)))
    if case == "rewrite":
        assert len(groups) == 1 and None not in groups
    declared = {row["message_id"]: set(row.get("actions", [])) for row in receipt["dispositions"]}
    assert declared == refs_by_message, (declared, refs_by_message)
    if case == "negative":
        assert any(row["message_id"] == "uncertain" and row.get("noop") for row in receipt["dispositions"])
    return evidence


def run(args):
    case, controlled = args.case, args.controlled_model
    tasks, knowledge, messages = scenario(case)
    initial = {"seed_tasks":tasks,"knowledge":knowledge,"messages":messages}
    if case == "review":
        initial["progress"] = [("m3", "已核查一半。")]
    digest = hashlib.sha256(json.dumps(initial,sort_keys=True).encode()).hexdigest()
    ingress,token,reader = (secrets.token_urlsafe(24) for _ in range(3))
    with tempfile.TemporaryDirectory(prefix="daisy-native-test-") as work:
        config={"db":str(Path(work)/"db.sqlite3"),"host":"127.0.0.1","port":0,
            "lease_seconds":24,"projects":{PROJECT:{"identity":"fixture","chat_id":"test-chat",
            "mentions":["test-bot"],"knowledge":knowledge,"seed_tasks":tasks}},
            "tokens":{ingress:{"role":"ingress","projects":[PROJECT]},
                      reader:{"role":"developer","actor":"tester","projects":[PROJECT]},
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

            def dispatch(messages, child_id=None):
                tools.clear()
                for i,(mid,text) in enumerate(messages):
                    event={"identity":"fixture","chat_id":"test-chat","topic_id":"topic",
                        "message_id":mid,"mentions":["test-bot"] if i==len(messages)-1 else [],"text":text}
                    req=Request(root+"/api/events",data=json.dumps(event).encode(),headers={
                        "Authorization":"Bearer "+ingress,"Content-Type":"application/json"})
                    with urlopen(req,timeout=10) as reply:
                        identifiers=json.load(reply)
                url=root+"/mcp"
                registry = args.registry
                if controlled:
                    registry = Path(work) / "registry.json"
                    fixture = Path(work) / "profile.json"
                    fixture.write_text(json.dumps({"decision":controlled_decision(case, messages, child_id),
                                                   "gateway":args.gateway,"maxTokens":args.max_tokens}))
                    command = [str(Path(args.node).resolve()),
                               str(products.SKILL.parents[2]/"pi"/"session.mjs"),
                               "--prefix",str(args.pi_prefix.resolve()),"--profile",
                               str(Path(__file__).resolve().with_name("pi_provider_fixture.mjs")),str(fixture)]
                    registry.write_text(json.dumps({"default":"pi","entries":{"pi":command}}))
                    registry.chmod(0o600)
                runtime, _ = products.registry(registry, check=True)
                cfg=daemon_parser().parse_args(["--url",url,"--project",PROJECT,"--registry",str(registry),
                    "--session-timeout",str(args.timeout),"--renew-interval","5","--once"])
                cfg.remote_skill = getattr(args, "remote_skill", False)
                cfg.temp_root=work
                mcp=Client(url,token)
                mcp.connect()
                outcome=Runner(cfg,mcp,threading.Event()).once()
                run_id=identifiers["run_id"]
                final=mcp.call("dispatch_result",project=PROJECT,run_id=run_id)
                assert outcome=="completed" and final["state"]=="done", (outcome,tools)
                receipt=final["receipt"]
                developer = Client(url, reader)
                developer.connect()
                snapshot = http.app.store.snapshot(PROJECT)
                with http.app.store.connection() as db:
                    evidence = verify(case, db, snapshot, receipt, messages, developer, child_id)
                attempts=[a for a in snapshot["attempts"] if a["run_id"]==run_id]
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
                return receipt

            try:
                receipt = dispatch(messages)
                if case == "review":
                    dispatch(initial["progress"], receipt["actions"][0]["task_id"])
            finally:
                http.shutdown()
                thread.join()


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    source=p.add_mutually_exclusive_group(required=True)
    source.add_argument("--registry", type=Path)
    source.add_argument("--controlled-model",action="store_true")
    p.add_argument("--node",default=shutil.which("node"))
    p.add_argument("--pi-prefix",type=Path)
    p.add_argument("--gateway",action="store_true")
    p.add_argument("--max-tokens",type=int,default=4096)
    p.add_argument("--case",choices=["create","split","rewrite","negative","confirm","review"],default="create")
    p.add_argument("--remote-skill", action="store_true")
    p.add_argument("--timeout",type=float,default=160)
    args=p.parse_args()
    if args.controlled_model and not (args.node and args.pi_prefix):
        p.error("controlled model requires Node and --pi-prefix")
    run(args)
