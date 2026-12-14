"""Replay a private frozen projection over the live HTTP/MCP contracts without a model.

The caller supplies the reference outside the repository. No original text, task title,
external identifier or bearer is included in the public result. A disposable local
service is used so that the input cannot affect a deployed project.
"""
import argparse
from contextlib import nullcontext
import os
from collections import Counter, defaultdict
import json
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def request(base, path, token=None, payload=None):
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    try:
        with urlopen(Request(base + path, data=data, headers=headers), timeout=12) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"{path.split('?')[0]} returned HTTP {exc.code}") from None


def call(base, token, name, **args):
    result = request(base, "/mcp", token, {"jsonrpc":"2.0","id":1,"method":"tools/call",
                     "params":{"name":name,"arguments":{"project":"sample", **args}}})
    if "error" in result or result.get("result", {}).get("isError"):
        # Server error messages may include a project task or message identifier.
        raise RuntimeError(f"{name} rejected the replay operation")
    out = result["result"]
    if "structuredContent" in out:
        return out["structuredContent"]
    return json.loads(out["content"][0]["text"])


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def source_ids(action):
    # One message may provide multiple fragments to the same event.
    return list(dict.fromkeys(
        source if isinstance(source, str) else source["message_id"] for source in action["sources"]
    ))


def run_batch(base, daemon, record, task_ids, totals, expected_events, expected_receipts):
    queue = call(base, daemon, "queue_list", queue="messages")["items"]
    require(len(queue) == 1, "unexpected candidate count")
    run_id = queue[0]["run_id"]
    claim = call(base, daemon, "queue_claim", run_id=run_id, owner="reference-reader")
    role = claim["session_token"]
    members = []
    offset = 0
    while offset is not None:
        page = call(base, role, "batch_context", batch_id=claim["batch_id"], offset=offset, limit=50)
        members.extend(row["id"] for row in page["messages"])
        offset = page.get("next_offset")
    require(members == record["members"], "sealed member list or order differs")
    call(base, role, "project_context")
    versions = {t["id"]:t["version"] for t in call(base, role, "task_tree")["tasks"]}
    new_refs = {}
    sources = defaultdict(list)
    actions = []
    for idx, (event, task) in enumerate(zip(record["events"], record["changes"], strict=True)):
        ref = f"action-{idx}"
        action = dict(ref=ref,kind=event["kind"],body=event["body"],sources=event["sources"])
        if event["kind"] == "create":
            action["title"] = task["title"]
            parent = task["parent_id"]
            if parent in new_refs:
                action["parent_ref"] = new_refs[parent]
            else:
                action["parent_id"] = task_ids.get(parent)
            new_refs[task["id"]] = ref
        else:
            target = task_ids[task["id"]]
            action.update(task_id=target, version=versions[target])
        actions.append(action)
        for source in source_ids(action):
            sources[source].append(ref)
    whole = [s if isinstance(s, str) else s["message_id"]
             for action in actions for s in action["sources"]
             if isinstance(s, str) or s.get("mode") == "original"]
    require(all(len(sources[mid]) == 1 for mid in whole),
            "overlapping whole-message claims require reviewed source fragments")
    dispositions = []
    for mid in members:
        old = record["dispositions"][mid]
        if old["kind"] == "noop":
            dispositions.append({"message_id":mid, "noop":old["reason"]})
        else:
            require(sources[mid], "acted message has no source event")
            dispositions.append({"message_id":mid, "actions":sources[mid]})
        totals[old["kind"]] += 1
    command = dict(run_id=run_id, key="reference-submit", actions=actions, dispositions=dispositions)
    result = call(base, role, "apply_decision", **command)["receipt"]
    stored = call(base, daemon, "dispatch_result", run_id=run_id)["receipt"]
    require(stored == result, "durable result differs from commit response")
    require(result["dispositions"] == dispositions, "durable per-member dispositions differ")
    require(len(result["actions"]) == len(actions), "business receipt lost an event")
    expected_receipts[run_id] = (claim["batch_id"], members, dispositions)
    private_events = {}
    for tid in {saved["task_id"] for saved in result["actions"]}:
        detail = call(base, role, "task_detail", task_id=tid)
        private_events.update((event["id"], event) for event in detail["events"])
    for saved, sent in zip(result["actions"], actions, strict=True):
        require(saved["ref"] == sent["ref"], "action reference or order differs")
        event = private_events[saved["event_id"]]
        expected_events[event["id"]] = (saved["task_id"], sent["kind"], set(source_ids(sent)))
        require((event["run_id"], event["body"]) == (run_id, sent["body"]) and
                (event["task_id"], event["kind"], set(event["sources"])) == expected_events[event["id"]],
                "dispatcher task history differs from submitted action")
    mapped = {a["ref"]:a["task_id"] for a in result["actions"]}
    for old, ref in new_refs.items():
        task_ids[old] = mapped[ref]
    for action, change in zip(actions, record["changes"], strict=True):
        require(mapped[action["ref"]] == task_ids[change["id"]], "action resolved to wrong task")
    totals["events"] += len(actions)
    totals["edges"] += sum(len(source_ids(a)) for a in actions)
    totals["members"] += len(members)
    totals["batches"] += 1
    call(base, daemon, "queue_finish", run_id=run_id, lease_token=claim["lease_token"])
    return role


def replay(private_dir, keep=None, listen_port=None):
    data = json.loads((private_dir / "reference.json").read_text())
    expected = json.loads((private_dir / "expected.json").read_text())
    wakes = {x["anchor"]:x for x in data["batches"]}
    tokens = {role:secrets.token_urlsafe(32) for role in ("daemon","ingress","human")}
    totals = Counter()
    seed = data["seed"]
    task_ids = {x["id"]:x["id"] for x in seed}
    expected_events = {}
    expected_receipts = {}
    if keep is not None:
        keep = keep.expanduser().resolve()
        keep.mkdir(mode=0o700, parents=False, exist_ok=False)
    workspace = nullcontext(keep) if keep is not None else tempfile.TemporaryDirectory(prefix="daisy-parity-")
    with workspace as name:
        scratch = Path(name)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port = listen_port or sock.getsockname()[1]
        config = {"db":str(scratch/"data.sqlite3"),"host":"127.0.0.1","port":port,
            "projects":{"sample":{"chat_id":"sample-room","identity":"sample-bot","mentions":["sample-bot"],
                    "knowledge":"Reference contract verification.","knowledge_version":"1","seed_tasks":seed}},
            "tokens":{key:{"role":role,"projects":["sample"]} for role,key in tokens.items()}}
        if keep is not None:
            # Persist a reviewable offline project in a caller-designated private instance.
            config["projects"]["sample"]["title"] = "回放验收"
            config["projects"]["sample"]["knowledge"] = (private_dir / "handbook.md").read_text()
            for role, key in tokens.items():
                (scratch / (role + ".token")).write_text(key + "\n")
        conf = scratch / "config.json"
        conf.write_text(json.dumps(config))
        base = f"http://127.0.0.1:{port}"
        server = subprocess.Popen([sys.executable,"-m","daisy_v2.server","--config",str(conf)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for i in range(80):
                if server.poll() is not None:
                    raise RuntimeError("disposable server startup failed")
                try:
                    request(base,"/healthz")
                    break
                except URLError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("service did not become ready")
            for msg in data["messages"]:
                if msg["position"] < data["trackingStart"]:
                    continue
                wake = wakes.get(msg["id"])
                event = {"identity":"sample-bot","chat_id":"sample-room","message_id":msg["id"],
                     "text":msg["text"],"sender":str(msg.get("sender") or "member"),
                     "topic_id":msg["thread"], "mentions":["sample-bot"] if wake else [],
                     "reply_to":msg["reply"], "platform_ts":msg["ts"]}
                request(base, "/api/events", tokens["ingress"], event)
                totals["input_messages"] += 1
                if wake:
                    try:
                        run_batch(base,tokens["daemon"],wake,task_ids,totals,expected_events,expected_receipts)
                    except Exception as exc:
                        raise RuntimeError(f"batch ordinal {totals['batches'] + 1}: {exc}") from None
            snapshot = request(base, "/api/projects/sample/snapshot", tokens["human"])
            actual = snapshot["tasks"]
            edges = defaultdict(set)
            for source in snapshot["sources"]:
                edges[source["event_id"]].add(source["message_id"])
            require(all(e["origin"] == "dispatch" and "body" not in e and "run_id" not in e
                        for e in snapshot["events"]), "public event index contains private fields")
            actual_events = {e["id"]:(e["task_id"],e["kind"],edges[e["id"]]) for e in snapshot["events"]}
            require(actual_events == expected_events, "persisted event, source or task mapping differs")
            require(len(snapshot["sources"]) == totals["edges"], "persisted source count differs")
            require(len(snapshot["receipts"]) == len(expected_receipts), "persisted receipt count differs")
            require(all(r["state"]=="done" for r in snapshot["runs"]), "some queue items were not completed")
            require(len(snapshot["batches"])==len(wakes), "persisted batch count differs")
            for receipt in snapshot["receipts"]:
                bid, members, dispositions = expected_receipts[receipt["run_id"]]
                require(receipt["batch_id"]==bid and receipt["dispositions"]==dispositions,
                        "final disposition or run reference differs")
            wanted = {x["id"]:x for x in seed}
            for old in data["batches"]:
                for change in old["changes"]:
                    wanted[change["id"]] = change
            tree = {x["id"]:x for x in actual}
            require(len(tree)==len(wanted)==expected["task_count"],"final task count differs")
            for old, item in wanted.items():
                current=tree[task_ids[old]]
                require(current["version"]==item["version"] and current["title"]==item["title"] and current.get("parent_id")==task_ids.get(item["parent_id"]),
                        "final task title or parent differs")
            totals["tasks"] = len(tree)
            for metric in ("noop","acted","events","edges"):
                require(totals[metric] == expected["ledger_counts"][metric], metric+" differs")
            require(totals["batches"] == expected["completed"] and totals["members"] == expected["in_scope_source_count"],
                    "batch or member count differs")
            return dict(totals)
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


if __name__ == "__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("private_dir", type=Path)
    cli.add_argument("--keep-instance",type=Path,help="new private directory, must not already exist")
    cli.add_argument("--port",type=int,help="loopback listening port for an exported private instance")
    args=cli.parse_args()
    os.umask(0o077)
    print(json.dumps(replay(args.private_dir,args.keep_instance,args.port),sort_keys=True))
