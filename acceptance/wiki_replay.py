"""Run exactly one paired batch in two isolated ledgers with a real native entry."""

import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
from unittest.mock import patch

from daisy_agent import daemon, products
from daisy_agent.mcp import Client
from daisy_v2 import developer_protocol
from daisy_v2.server import server
from daisy_v2.store import Problem, ident, packed

from .wiki_cases import scenarios


def check(ok, message):
    if not ok:
        raise ValueError(message)


def save(path, data):
    with path.open("x", encoding="utf-8") as f:
        f.write(packed(data))


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def skills():
    base = products.SKILL.read_bytes()
    supplement = Path(__file__).with_name("periodic.md").read_bytes()
    return {"A": base, "B": base + b"\n" + supplement}


def freeze(root, registry, cases):
    """Seal the input set once. The registry must point at a separately pinned model/profile."""
    alias, commands = products.registry(registry, check=True)
    check(list(commands) == [alias], "use one isolated entry")
    code = Path(__file__).resolve().parents[1]
    files = [Path(__file__), Path(__file__).with_name("wiki_cases.py")]
    for module in ("daisy_v2", "daisy_agent"):
        files.extend((code / module).rglob("*.py"))
    files.append(code / "daisy_agent/pi/session.mjs")
    manifest = dict(
        files={str(f.relative_to(code)): sha(f.read_bytes()) for f in files},
        skills={arm: sha(text) for arm, text in skills().items()},
        inputs={name: sha(packed(case).encode()) for name, case in cases.items()},
        registry=sha(registry.read_bytes()), entry=alias,
    )
    path = root / "manifest.json"
    if not path.exists():
        check(not any(root.iterdir()), "choose an empty output directory")
        save(path, manifest)
    check(json.loads(path.read_text()) == manifest, "frozen inputs changed")
    return sha(path.read_bytes())


def seal(store, project, batch):
    """Reproduce an observed cut independently of mentions. No change to the message payload."""
    for message in batch["messages"]:
        saved = store.ingest(message, [project])
        check(not saved["batch_id"] and saved["message_id"] == message["message_id"],
              "unexpected trigger or message collision")
    members = batch["members"]
    anchor = batch["messages"][-1]
    check(members and members[-1] == anchor["message_id"], "missing anchor")
    bid, rid, now = ident("batch"), ident("run"), store.clock()
    with store.connection(True) as db:
        cutoff = db.execute("SELECT max(seq) FROM messages WHERE project=?", (project,)).fetchone()[0]
        rows = db.execute(
            """SELECT id FROM messages WHERE project=? AND chat_id=? AND identity=?
               AND (topic_id=? OR id=?) ORDER BY seq""",
            (project, anchor["chat_id"], anchor["identity"], anchor.get("topic_id"), members[-1]),
        )
        selected = set(members)
        check([r[0] for r in rows if r[0] in selected] == members, "wrong member order or scope")
        previous = db.execute(
            "SELECT id FROM batches WHERE project=? AND chat_id=? AND topic_id=? ORDER BY cutoff DESC LIMIT 1",
            (project, anchor["chat_id"], anchor.get("topic_id")),
        ).fetchone()
        db.execute("INSERT INTO batches VALUES(?,?,?,?,?,?,?,?)",
                   (bid, project, members[-1], anchor.get("topic_id"), anchor["chat_id"],
                    cutoff, previous[0] if previous else None, now))
        db.executemany("INSERT INTO members VALUES(?,?,?,?)",
                       ((project, bid, mid, i) for i, mid in enumerate(members)))
        db.execute("""INSERT INTO runs(id,project,batch_id,reason,instruction,actor,created,updated)
                      VALUES(?,?,?,'mention','','ingress',?,?)""", (rid, project, bid, now, now))
    return rid


@contextmanager
def isolated(case, directory, skill):
    book = case["wiki"]
    user = case["represented_user"]
    check(user.get("id") and not os.getenv("DAISY_LARK_CONFIG"), "need identity and offline platform")
    key = secrets.token_urlsafe(32)
    project = book["library"]
    first = case["batches"][0]["messages"][0]
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        root = Path(tmp)
        save(root / "book.json", book)
        (root / "dispatcher").mkdir()
        (root / "dispatcher/SKILL.md").write_bytes(skill)
        config = dict(
            host="127.0.0.1", port=0, db=str(directory / "ledger.sqlite3"), platform_history=False,
            projects={project: dict(
                identity=first["identity"], chat_id=first["chat_id"], mentions=[],
                represented_user=user, time_zone="Asia/Shanghai",
                wiki=dict(library=project, path=str(root / "book.json"), version=book["version"]))},
            tokens={key: dict(role="daemon", projects=[project], actor="replay")},
        )
        with patch.object(developer_protocol, "SKILL_ROOT", root), server(config) as http:
            def unavailable(*_a, **_kw):
                raise RuntimeError("external messaging is disabled")

            http.app.gateway_call = unavailable
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            try:
                yield http, key
            finally:
                http.shutdown()
                thread.join()


def observe(app, calls):
    original = app.call

    def record(auth, token, name, args):
        if auth["role"] != "dispatcher":
            return original(auth, token, name, args)
        item = {"tool": name, "args": args}
        calls.append(item)
        try:
            result = original(auth, token, name, args)
        except Problem as exc:
            item["error"] = exc.code
            raise
        raw = packed(result).encode()
        item.update(size=len(raw), digest=sha(raw))
        if name == "batch_context":
            item["members"] = [m["id"] for m in result["messages"]]
        if name == "run_context":
            item["represented_user"] = result.get("represented_user")
        if name == "project_context":
            item["release"] = result["wiki"]["sha256"]
        return result

    app.call = record

def evidence(store, project, case, step, rid, calls, skill):
    data = store.snapshot(project)
    receipt = data["receipts"][-1]
    check(len(data["receipts"]) == step and receipt["run_id"] == rid, "missing receipt")
    check(len(data["attempts"]) == step and all(a["skill_version"] == sha(skill)
          for a in data["attempts"]), "skill changed or run repeated")
    check(all(r["state"] == "done" and not r["instruction"] and r["reason"] == "mention"
              for r in data["runs"]), "incomplete or assisted run")
    batch = case["batches"][step - 1]
    seen = {mid for c in calls for mid in c.get("members", [])}
    check(seen == set(batch["members"]), "unread batch")
    check(any(c.get("represented_user") == case["represented_user"] for c in calls), "missing identity")
    check(any(c.get("release") == sha(packed(case["wiki"]).encode()) for c in calls), "missing Wiki")
    expected = [m["message_id"] for b in case["batches"][:step] for m in b["messages"]]
    check([m["id"] for m in data["messages"]] == expected, "unexpected visible history")
    sizes = Counter()
    for call in calls:
        if call["tool"] not in ("apply_decision", "dispatch_result"):
            sizes[call["tool"]] += call.get("size", 0)
    events = {e["id"]: e for e in data["events"]}
    records = []
    with store.connection() as db:
        check(not db.execute("SELECT 1 FROM lark_outbox").fetchone(), "outbox must stay empty")
        check(not db.execute("PRAGMA foreign_key_check").fetchone(), "invalid ledger")
        for action in receipt["actions"]:
            eid = action["event_id"]
            check(events[eid]["task_id"] == action["task_id"], "event ownership mismatch")
            body = db.execute("SELECT body FROM dispatch_actions WHERE event_id=? AND kind!='reuse'",
                              (eid,)).fetchone()[0]
            fragments = [f for f in data["fragments"] if f["event_id"] == eid]
            check(fragments and all(f["message_id"] in seen for f in fragments), "invalid sources")
            records.append(dict(action, body=body, fragments=fragments))
    return dict(run=rid, actions=records, dispositions=receipt["dispositions"], tasks=data["tasks"],
                events=len(events), bytes_by_tool=dict(sizes), reads=sum(sizes.values()),
                errors=[c for c in calls if "error" in c],
                lookups=[c["args"] for c in calls if c["tool"] == "wiki_lookup"])


def run_step(directory, case, step, registry, skill):
    directory.mkdir(exist_ok=True)
    project = case["wiki"]["library"]
    calls = []
    start = directory / f"{step}.started"
    with isolated(case, directory, skill) as (http, key):
        store = http.app.store
        before = store.snapshot(project)
        check(len(before["runs"]) == len(before["receipts"]) == step - 1, "wrong step")
        if step == 1:
            check(not any(before[t] for t in ("tasks", "messages", "events")), "expected empty ledger")
        save(start, {"step": step, "skill": sha(skill)})
        rid = seal(store, project, case["batches"][step - 1])
        observe(http.app, calls)
        cfg = daemon.parser().parse_args([
            "--remote-skill", "--registry", str(registry), "--project", project,
            "--url", f"http://127.0.0.1:{http.server_port}/mcp",
            "--session-timeout", "720", "--max-attempts", "1", "--owner", "replay",
            "--temp-root", str(directory),
        ])
        client = Client(cfg.url, key)
        client.connect()
        try:
            state = daemon.Runner(cfg, client, threading.Event()).once()
        finally:
            save(directory / f"{step}.calls.json", calls)
        check(state == "completed", "incomplete model run")
        result = evidence(store, project, case, step, rid, calls, skill)
        old = {t["id"]: t["parent_id"] for t in before["tasks"]}
        result["moved"] = [t["id"] for t in result["tasks"]
                           if t["id"] in old and t["parent_id"] != old[t["id"]]]
        save(directory / f"{step}.json", result)
        return result


def pair(root, registry, cases, name, step):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    manifest = freeze(root, registry, cases)
    case = cases[name]
    check(1 <= step <= len(case["batches"]), "invalid batch index")
    work = root / name
    work.mkdir(exist_ok=True)
    if step > 1:
        check((work / f"{step - 1}.blind.json").is_file(), "incomplete previous pair")
    if step == 1:
        save(work / "key.json", ["A", "B"] if secrets.randbelow(2) else ["B", "A"])
    key = json.loads((work / "key.json").read_text())
    index = sum(len(cases[n]["batches"]) for n in list(cases)[:list(cases).index(name)] if n != "check")
    order = "AB" if (index + step) % 2 else "BA"
    arms = skills()
    results = {a: run_step(work / a, case, step, registry, arms[a]) for a in order}
    save(work / f"{step}.blind.json", dict(manifest=manifest, case=name, step=step,
                                           sides=[results[k] for k in key]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cases = scenarios()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--registry", required=True, type=Path)
    parser.add_argument("case", choices=list(cases))
    parser.add_argument("step", type=int)
    args = parser.parse_args()
    os.umask(0o077)
    pair(args.output.resolve(), args.registry.resolve(), cases, args.case, args.step)


if __name__ == "__main__":
    main()
