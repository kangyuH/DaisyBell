"""Opt-in, five fictional Dispatcher calls. No platform access or real replay."""

import argparse
import os
import shutil
import tempfile
import threading
from pathlib import Path

from acceptance.wiki_codex import client
from acceptance.wiki_fixture import Fixture
from daisy_v2.server import server

CASES = [
    ("press", ["desk"], "Desk，请整理六月图册的纸张清单，发给我一份。", "create"),
    ("writer", ["desk"], "Desk，请你核对七月图册的页码并给我核验结果。", "create"),
    ("press", ["writer", "desk"], "writer 和 Desk，请共同交一份八月图册的封面样张。", "create"),
    ("press", ["desk"], "Desk 知悉。九月图册由小唐独立交付，只有遇到问题才会找你协助。", None),
    ("press", ["desk"], "Desk，刚收到的六月纸张清单里还缺克重，请补到原清单。", "follow"),
]


def run(binary, root):
    os.environ.pop("DAISY_LARK_CONFIG", None)
    f = Fixture(root)
    f.first()
    f.adopt(f.publish(1), 0)
    f.config.update(port=0, lease_seconds=1200, platform_history=False, tokens={})
    with server(f.config) as http:
        f.app = http.app
        thread = threading.Thread(target=http.serve_forever)
        thread.start()
        try:
            first = None
            for n, (sender, mentions, text, kind) in enumerate(CASES):
                msg = dict(
                    identity="inbox",
                    chat_id="studio",
                    topic_id="atlas",
                    message_id=f"m{n}",
                    sender=sender,
                    mentions=mentions,
                    text=text,
                )
                if kind == "follow":
                    with f.app.store.connection(True) as db:
                        db.execute("""INSERT INTO lark_outbox(project,request_key,fingerprint,actor,
                            identity,chat_id,status,message_id) VALUES('p','reply','fixture','test',
                            'inbox','studio','sent','out')""")
                        db.execute("INSERT INTO lark_outbox_tasks VALUES('p','reply',?)", (first,))
                    echo = dict(
                        msg,
                        message_id="out",
                        sender="desk",
                        mentions=[],
                        text="请审阅六月纸张清单。",
                    )
                    assert f.app.store.ingest(echo, ["p"])["run_id"] is None
                    msg["reply_to"] = "out"
                f.run_id = f.app.store.ingest(msg, ["p"])["run_id"]
                claim = f.queue("claim", owner="offline", product="fixture")
                prompt = (
                    f"项目 p，批次 {claim['batch_id']}，Run {f.run_id}。"
                    "请使用本次 Daisy MCP 的 skill://dispatcher/SKILL.md，"
                    "根据该批次实际消息和授权材料完成分发，调用 apply_decision 提交本批决定。"
                )
                client(
                    binary,
                    root / f"client-{n}",
                    http.server_port,
                    claim["session_token"],
                    prompt,
                    instructions="虚构工作台验收，只用所给 Daisy MCP。不要使用终端或其他工具，不联系任何人。",
                    writes=("apply_decision",),
                )
                receipts = f.app.store.snapshot("p")["receipts"]
                assert len(receipts) == n + 1, "expected exactly one receipt for the batch"
                receipt = receipts[-1]
                assert receipt["run_id"] == f.run_id
                actions = receipt["actions"]
                print("case", n + 1, [a["kind"] for a in actions], flush=True)
                if [a["kind"] for a in actions] != ([kind] if kind else []):
                    tasks = {t["id"]: t for t in f.app.store.snapshot("p")["tasks"]}
                    for a in actions:
                        task = tasks[a["task_id"]]
                        print(
                            "unexpected",
                            task["title"],
                            "child",
                            bool(task["parent_id"]),
                            "basis",
                            a.get("basis"),
                            flush=True,
                        )
                    raise AssertionError(f"unexpected action set at case {n + 1}")
                if not n:
                    first = actions[0]["task_id"]
                if kind == "follow":
                    assert actions[0]["task_id"] == first
                    echo, follow = receipt["dispositions"]
                    by_id = {d["message_id"]: d for d in (echo, follow)}
                    assert by_id["out"]["noop"] and by_id[msg["message_id"]]["actions"]
                    sources = f.app.store.snapshot("p")["sources"]
                    assert {
                        row["message_id"] for row in sources if row["event_id"] == actions[0]["event_id"]
                    } == {msg["message_id"]}
                f.queue("finish", lease_token=claim["lease_token"])
            assert len(f.app.store.snapshot("p")["tasks"]) == 3
        finally:
            http.shutdown()
            thread.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-codex", action="store_true", required=True)
    parser.parse_args()
    binary = shutil.which("codex")
    if not binary:
        parser.error("Codex CLI required")
    with tempfile.TemporaryDirectory() as tmp:
        run(binary, Path(tmp))
