"""Serve a fresh loopback-only fixture and verify a two-principal task handoff.

Run as python -m acceptance.developer_handoff. The serve command requires a
new directory. wire drives both clients over HTTP. verify checks the resulting
human workbench snapshot and the initiating agent's view after handoff.
"""
import argparse
import json
import os
from pathlib import Path
from urllib.request import Request, urlopen

from daisy_agent.mcp import Client
from daisy_v2.server import server
from deployment.init_instance import build

PROJECT = "sample"
PARENT = "handoff"
CHILD = "Check month boundary"
PROOF = "tests/month-boundary"
FINISHED = "Month boundary verified"


def serve(directory):
    directory = directory.resolve()
    config_path = build(directory, PROJECT, "fixture-chat", "fixture-bot", ["fixture-bot"],
                        "", 8090, ["workstation-a", "workstation-b"])
    config = json.loads(config_path.read_text())
    for principal in config["tokens"].values():
        if principal["role"] == "human":
            principal["permissions"] = ["read"]
    config["port"] = 0
    config["projects"][PROJECT]["seed_tasks"] = [{"id": PARENT, "title": "Monthly report"}]
    with server(config) as http:
        (directory / "port").write_text(str(http.server_port))
        print(f"Fixture listening on 127.0.0.1:{http.server_port}", flush=True)
        http.serve_forever()


def address(directory):
    return "http://127.0.0.1:" + (directory / "port").read_text().strip()


def client(directory, actor):
    token = (directory / f"developer-{actor}.token").read_text().strip()
    conn = Client(address(directory) + "/mcp", token)
    conn.connect()
    return conn


def wire(directory):
    a = client(directory, "workstation-a")
    b = client(directory, "workstation-b")
    start = dict(project=PROJECT, task_id=PARENT)
    a.call("task_detail", **start)
    src = dict(source_agent="codex", session_id="fixture-origin")
    a.call("attach_task_source", **start, **src, request_key="start")
    change = dict(**start, **src, request_key="reproduce", kind="progress",
                  body="Reproduced the boundary", evidence=[{"kind": "test", "ref": PROOF}])
    receipt = a.call("append_task_event", **change)
    assert a.call("append_task_event", **change) == receipt
    split = dict(project=PROJECT, parent_id=PARENT, **src, request_key="split",
                 title=CHILD, goal="Handle month-end", acceptance="Month-end check passes")
    child = a.call("create_subtask", **split)
    assert a.call("create_subtask", **split) == child
    target = dict(project=PROJECT, task_id=child["task_id"])
    read = b.rpc("resources/read", {"uri": child["uri"]})
    assert json.loads(read["contents"][0]["text"])["id"] == child["task_id"]
    assert b.call("task_detail", **target)["parent_id"] == PARENT
    worker = dict(source_agent="cursor", session_id="fixture-verifier")
    b.call("attach_task_source", **target, **worker, request_key="start")
    b.call("append_task_event", **target, **worker, request_key="verify",
           kind="verification", body=FINISHED)
    verify(directory)


def verify(directory):
    a = client(directory, "workstation-a")
    matches = a.call("search_tasks", project=PROJECT, query=CHILD)["tasks"]
    assert len(matches) == 1, "expected exactly one handoff child"
    child = a.call("task_detail", project=PROJECT, task_id=matches[0]["id"])
    assert child["parent_id"] == PARENT and child["goal"] and child["acceptance"]
    assert any(row["source_agent"].lower() == "cursor" for row in child["agent_sources"])
    assert any(ev["actor"] == "workstation-b" and FINISHED in ev["body"] for ev in child["events"])
    parent = a.call("task_detail", project=PROJECT, task_id=PARENT)
    assert any(row["source_agent"].lower() == "codex" for row in parent["agent_sources"])
    assert any(item["ref"] == PROOF for ev in parent["events"] for item in ev.get("evidence", []))
    human = (directory / "human.token").read_text().strip()
    req = Request(address(directory) + "/api/projects/sample/snapshot",
                  headers={"Authorization": "Bearer " + human})
    with urlopen(req, timeout=5) as response:
        snapshot = json.load(response)
    ui_child = next(row for row in snapshot["tasks"] if row["id"] == child["id"])
    assert ui_child["parent_id"] == PARENT and ui_child["version"] == child["version"]
    assert any(row["source_agent"].lower() == "cursor" for row in ui_child["agent_sources"])
    work = [ev for ev in snapshot["events"] if ev["origin"] == "work"]
    assert any(ev["task_id"] == child["id"] and FINISHED in ev["body"] for ev in work)
    assert any(item["ref"] == PROOF for ev in work if ev["task_id"] == PARENT for item in ev["evidence"])
    print(f"Verified parent {PARENT}, child {child['id']}, version {child['version']}, both actors and workbench evidence")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["serve", "wire", "verify"])
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    {"serve": serve, "wire": wire, "verify": verify}[args.command](args.directory)


if __name__ == "__main__":
    main()
