"""Deterministic ledger checks and context-size comparison. No model calls."""

import argparse
import json
from pathlib import Path
import subprocess
import tempfile

from daisy_v2.store import packed
from .knowledge_fixture import messages, release
from .wiki_replay import check, isolated, seal, skills


def example(directory, extra_pages=0, extra_tasks=0, browser=False):
    book = release()
    book["pages"] = book["pages"][:3]
    book["pages"][1]["body"] += " <b>逐页</b> " + "核验印刷字符，保留缺漏清单。" * 350
    for i in range(extra_pages):
        page = dict(id=f"extra-{i}", title=f"纸张 {i}", aliases=[], refs=[], parent="atlas", revision=1)
        book["pages"].append(dict(page=page, body="纸张耐折性与装订规范。" * 128, version=1))
    inputs = list(messages())
    case = dict(represented_user={"id": "reader", "name": "编辑"}, wiki=book,
                batches=[dict(messages=[m], members=[m["message_id"]]) for m in inputs])
    with isolated(case, directory, skills()["A"]) as (http, _):
        app = http.app
        store = app.store
        with store.connection(True) as db:
            db.executemany("INSERT INTO tasks VALUES(?,'atlas',?,NULL,1,'open')",
                           [(f"paper-{i}", f"纸张批次检查 {i}") for i in range(extra_tasks)])
        results = []
        for step in range(1, len(inputs) + 1):
            batch = case["batches"][step - 1]
            run = seal(store, "atlas", batch)
            claim = store.queue("queue_claim", dict(project="atlas", run_id=run, product="pi", owner="qa"), "qa")
            token = claim["session_token"]
            reads = {}

            def call(name, **args):
                data = app.call(app.auth(token), token, name, dict(args, project="atlas"))
                if name != "apply_decision":
                    reads[name] = reads.get(name, 0) + len(packed(data).encode())
                return data

            call("run_context", run_id=run)
            project = call("project_context")
            call("batch_context", batch_id=claim["batch_id"])
            msg = inputs[step - 1]
            mid = msg["message_id"]
            actions, noop = [], ""

            def create(title, period=None, domain="atlas", parent=None, fragment=None):
                source = mid if fragment is None else dict(message_id=mid, mode="extract", text=fragment)
                item = dict(kind="create", ref=f"r{len(actions)}", title=title, body=title,
                            knowledge_ids=[domain], wiki_refs=[domain], sources=[source],
                            basis="按交付对象分别核验，原始分句见事件来源。")
                if period:
                    item["delivery_period"] = period
                if parent:
                    item["parent_id"] = parent
                actions.append(item)

            def follow(tid):
                detail = call("task_detail", task_id=tid)
                actions.append(dict(kind="follow", ref="progress", task_id=tid,
                                    version=detail["version"], body=msg["text"], sources=[mid]))

            if step == 1:
                create("五月图册交付", "2026-05")
            elif step == 2:
                node = call("wiki_lookup", query="文字识别")["nodes"][0]
                check(node["id"] == "read", "unknown domain")
                call("wiki_lookup", node_id=node["id"])
                candidates = call("task_candidates", delivery_period="2026-05")["tasks"]
                check([t["id"] for t in candidates] == [may], "wrong period")
                first, second = msg["text"].split("。")[:2]
                create("补齐并核对页码", "2026-05", "read", may, first)
                create("制作可复用回归集", domain="read", fragment=second)
                comparison = dict(
                    extra_pages=extra_pages, extra_tasks=extra_tasks, read_bytes=sum(reads.values()),
                    by_tool=reads, all_knowledge_and_tasks_bytes=len(packed(dict(
                        wiki=book, tasks=store.snapshot("atlas")["tasks"])).encode()))
            elif step == 3:
                check(project["candidates"]["tasks"][0]["relationship"] == "reply", "lost reply hint")
                check({t["id"] for t in call("task_candidates", node_id="read")["tasks"]} == {fix, corpus},
                      "two candidates must survive one shared source")
                follow(fix)
            elif step == 4:
                noop = "只借鉴方法，未改变识别或回归集。"
            elif step == 5:
                create("六月图册交付", "2026-06")
            elif step == 6:
                create("补齐并核对页码", "2026-06", "read", june)
            elif step == 7:
                matches = call("task_candidates", query="补齐并核对页码", delivery_period="2026-05")["tasks"]
                check([t["id"] for t in matches] == [fix], "mixed months")
                follow(fix)
            elif step == 8:
                targets = {t["id"] for t in project["candidates"]["tasks"] if t["relationship"] == "reply"}
                check(targets == {fix, corpus}, "reply lost a possible target")
                noop = "回复同时指向页码修复和回归集，未说明指的是哪项，也没有明确变化。"
            else:
                check(not call("wiki_lookup", query="青线")["nodes"], "invented alias")
                noop = "当前 Wiki 没有青线这一别名，未能确认询问的对象。"

            disposition = dict(message_id=mid)
            if noop:
                disposition["noop"] = noop
            else:
                disposition["actions"] = [a["ref"] for a in actions]
            args = dict(run_id=run, key="submit", actions=actions, dispositions=[disposition])
            result = call("apply_decision", **args)
            check(result == call("apply_decision", **args), "duplicate submission")
            store.queue("queue_finish", dict(project="atlas", run_id=run, lease_token=claim["lease_token"]), "qa")
            ids = [a["task_id"] for a in result["receipt"]["actions"]]
            results.append(ids)
            if step == 1:
                may, = ids
            elif step == 2:
                fix, corpus = ids
            elif step == 5:
                june, = ids
        snapshot = store.snapshot("atlas")
        check(len(snapshot["events"]) == 7 and len(snapshot["tasks"]) == 5 + extra_tasks, "duplicate row")
        check(len(snapshot["receipts"]) == len(inputs), "a batch was lost")
        by_id = {t["id"]: t for t in snapshot["tasks"]}
        check(by_id[fix]["parent_id"] == may and by_id[corpus]["parent_id"] is None, "wrong parent")
        check(by_id[fix]["version"] == 3 and by_id[corpus]["version"] == 1, "misdirected progress")
        if browser:
            auth = dict(role="human", projects=["atlas"], permissions=["read"])
            snapshot = app.api("GET", ["projects", "atlas", "snapshot"], auth, {})
            archive = [store.historical_wiki("atlas", rid, "read", offset)
                       for rid in [snapshot["runs"][1]["id"]] for offset in (0, 4096)]
            script = Path(__file__).resolve().parents[1] / "tests/daisy_interfaces/wiki_browser.cjs"
            subprocess.run(["node", str(script)], input=json.dumps(dict(data=snapshot, pages=archive, ids=results)),
                           text=True, check=True)
        return comparison


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", action="store_true")
    args = parser.parse_args()
    for n in (0, 40, 400):
        with tempfile.TemporaryDirectory() as tmp:
            print(packed(example(Path(tmp), n, n, args.browser and not n)))


if __name__ == "__main__":
    main()
