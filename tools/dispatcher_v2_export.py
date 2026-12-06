"""Build a private replay projection from one V2 run without opening writable SQLite."""
import argparse
import json
from collections import defaultdict
from contextlib import closing
from pathlib import Path

try:
    import sqlite3
except ModuleNotFoundError:
    import pysqlite3 as sqlite3


def rows(db, sql):
    return [dict(r) for r in db.execute(sql)]


def read_lines(file):
    if file.is_file():
        with file.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue  # An interrupted append may leave a partial final record.


def attempt_view(root, attempt):
    sid = attempt["session_id"]
    folder = (root / "sessions" / sid).resolve()
    if folder.parent != root / "sessions":
        raise ValueError("Invalid session path")
    view = dict(attempt)
    outcome = folder / "outcome.json"
    if outcome.is_file():
        record = json.loads(outcome.read_bytes())
        view.update({k: record[k] for k in ("commit_witness", "elapsed_s", "usage", "model_requests",
                                            "mcp_calls", "model_termination", "error") if k in record})
    view["model_responses"] = list(read_lines(folder / "responses.jsonl"))
    calls = {}
    for rpc in read_lines(folder / "mcp.jsonl"):
        if rpc.get("method") == "tools/call":
            name = rpc["params"]["name"]
            args = rpc["params"].get("arguments") or {}
            calls[rpc["id"]] = {"name": name, "arguments": args}
        elif rpc.get("direction") == "response" and rpc.get("id") in calls:
            call = calls[rpc["id"]]
            response = rpc.get("result") or {}
            call["ok"] = not (rpc.get("error") or response.get("isError"))
            if call["name"] in {"batch_context", "message_context", "task_detail", "task_tree", "get_message_tasks"}:
                for part in response.get("content", []):
                    try:
                        value = json.loads(part.get("text", ""))
                    except ValueError:
                        continue
                    if isinstance(value, dict):
                        for key in ("tasks", "members", "messages", "events", "history", "items"):
                            if isinstance(value.get(key), list):
                                call[key] = [next((item[k] for k in ("message_id", "task_id", "event_id", "id")
                                                   if k in item), None) if isinstance(item, dict) else item
                                             for item in value[key]]
    view["tools"] = list(calls.values())
    return view


def project(root):
    path = root / "dispatcher-v2.sqlite3"
    if root.resolve() != root or path.is_symlink() or not path.is_file():
        raise ValueError("Expected an existing canonical V2 run")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if db.execute("PRAGMA application_id").fetchone()[0] != 0x44535932:
            raise ValueError("Expected a V2 ledger")
        start = db.execute("SELECT tracking_start FROM config").fetchone()[0]
        archive = rows(db, "SELECT * FROM messages ORDER BY visible_pos")
        external = {(r["platform"], r["scope"], r["chat_id"], r["ori_id"]):r for r in archive}
        messages = []
        for m in archive:
            a = json.loads(m["payload"])
            reply = external.get((m["platform"], m["scope"], m["chat_id"], m["reply_ori_id"]))
            messages.append(dict(id=m["message_id"], ori_id=m["ori_id"], position=m["visible_pos"], text=a["text"],
                                 sender=a.get("sender"), sender_name=(a.get("sender_identity") or {}).get("name"),
                                 ts=m["sent_at"], created_at_ms=a.get("created_at_ms"), sender_type=a.get("sender_type"),
                                 thread=m["thread_id"], reply=reply["message_id"] if reply else None,
                                 trigger=bool(a.get("trigger"))))
        batches = {}
        for b in rows(db, "SELECT * FROM dispatch_batches ORDER BY visible_through"):
            bid = b["batch_id"]
            batches[bid] = dict(id=bid, position=b["visible_through"], status=b["status"], anchor=b["anchor_id"],
                                members=[], dispositions={}, changes=[], events=[],
                                baseRevision=b["base_revision"], finalRevision=b["final_revision"],
                                audit=dict(attempts=[], historyReads=[], receipt=json.loads(b["receipt"]) if b["receipt"] else None))
        for r in rows(db, "SELECT * FROM batch_messages ORDER BY position"):
            batches[r["batch_id"]]["members"].append(r["message_id"])
        for r in rows(db, "SELECT * FROM message_receipts"):
            batches[r["batch_id"]]["dispositions"][r["message_id"]] = dict(kind=r["outcome"],reason=r["reason"])
        sources = defaultdict(list)
        for r in rows(db, "SELECT em.* FROM event_messages em JOIN messages m USING(message_id) ORDER BY m.visible_pos"):
            sources[r["event_id"]].append(r["message_id"])
        relations = defaultdict(list)
        for r in rows(db, "SELECT * FROM event_relations"):
            relations[r["event_id"]].append(dict(kind=r["kind"], target_event_id=r["target_event_id"], message_id=r["target_message_id"]))
        seed, initial, observations = [], [], []
        for evt in rows(db, """SELECT e.*,v.version,v.title,v.parent_id FROM task_events e
                               JOIN task_versions v ON e.event_id=v.event_id ORDER BY seq"""):
            eid = evt["event_id"]
            e = dict(id=eid, task_id=evt["task_id"], kind=evt["kind"], body=evt["body"], sources=sources[eid],
                     relations=relations[eid], refs=json.loads(evt["refs"]), actor=evt["recorded_by"],
                     recorded_at=evt["recorded_at"], session=evt["session_id"], seq=evt["seq"], revision=evt["revision"])
            t = dict(id=e["task_id"], parent_id=evt["parent_id"], title=evt["title"], version=evt["version"])
            if evt["batch_id"]:
                b = batches[evt["batch_id"]]
                b["events"].append(e)
                b["changes"].append(t)
            elif evt["revision"] == 0:
                initial.append(e)
                seed.append(t)
            else:
                observations.append(dict(event=e, task=t, revision=evt["revision"]))
        for attempt in rows(db, "SELECT * FROM attempts ORDER BY started_at"):
            batches[attempt["batch_id"]]["audit"]["attempts"].append(attempt_view(root, attempt))
        for r in rows(db, """SELECT a.batch_id, h.* FROM history_reads h JOIN attempts a USING(session_id) ORDER BY h.seq"""):
            batches[r["batch_id"]]["audit"]["historyReads"].append(dict(session=r["session_id"], ids=json.loads(r["message_ids"]), elapsed_ms=r["elapsed_ms"]))
        expected = rows(db, "SELECT visible_through FROM wakeups ORDER BY visible_through")
        return dict(run=root.name, trackingStart=start, messages=messages, seed=seed, initialEvents=initial,
                    expectedWakeups=len(expected), observations=observations, batches=list(batches.values()))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("run", type=Path)
    cli.add_argument("output", type=Path, help="New JSON file inside the run or a separate private export directory")
    args = cli.parse_args()
    result = project(args.run.absolute())
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, separators=(",", ":"))
