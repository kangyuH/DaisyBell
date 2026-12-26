"""Exercise the packaged core through its normal HTTP and CLI entry points."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

import relay_image


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def request(url, path, token=None, payload=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = None if payload is None else json.dumps(payload).encode()
    with urlopen(Request(url + path, data=body, headers=headers), timeout=4) as response:
        if response.headers.get_content_type() == "application/json":
            return json.load(response)
        return response.read()


def ready(container):
    for _ in range(60):
        endpoint = "http://" + docker("port", container, "8090/tcp")
        try:
            if request(endpoint, "/healthz")["status"] == "ok":
                return endpoint
        except (URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(0.25)
    raise RuntimeError("Core did not become healthy")


def check_skill(url, token, name):
    def rpc(method, **params):
        return request(url, "/mcp", token, {
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
        })["result"]

    uri = f"skill://{name}/SKILL.md"
    handshake = rpc("initialize", protocolVersion="2025-03-26")
    assert uri in handshake["instructions"]
    resource, = rpc("resources/list")["resources"]
    assert resource["uri"] == uri
    content, = rpc("resources/read", uri=uri)["contents"]
    data = content["text"].encode("utf-8")
    skill = Path(__file__).resolve().parents[1] / "daisy_agent" / "skills" / name / "SKILL.md"
    assert data == skill.read_bytes()
    assert resource["_meta"] == {"daisy_sha256": hashlib.sha256(data).hexdigest(), "daisy_size": len(data)}


def check_project_wiki(url, *, initial):
    def rpc(method, **params):
        return request(url, "/mcp", "wiki-agent", {
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
        })["result"]

    def call(name, **fields):
        result = rpc("tools/call", name="wiki_" + name,
                     arguments=dict(project="example", library="atlas", **fields))
        assert not result.get("isError"), name
        return result["structuredContent"]

    if initial:
        for asset in ("index.html", "app.js", "app.css", "reader.js"):
            assert request(url, "/ui/wiki/" + asset)
        lock = Path(__file__).resolve().parents[1] / "daisy_agent" / "skills" / "wiki.lock.json"
        expected = json.loads(lock.read_bytes())
        resources = rpc("resources/list")["resources"]
        assert {entry["name"] for entry in resources} == set(expected["files"])
        for entry in resources:
            content, = rpc("resources/read", uri=entry["uri"])["contents"]
            digest = hashlib.sha256(content["text"].encode()).hexdigest()
            assert digest == expected["files"][entry["name"]]
        call("save", base=0, note="Example draft", request_id="first",
             pages=[dict(id="desk", title="Desk", body="Use a ticket.", revision=0)])
    assert call("read", page="desk", version="draft")["body"] == "Use a ticket."


def dispatch_deadline(url, run_id, message):
    def call(token, name, **fields):
        result = request(url, "/mcp", token, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": {"project": "example", **fields}},
        })["result"]
        assert not result.get("isError"), name
        return result["structuredContent"]

    claim = call("worker", "queue_claim", run_id=run_id, owner="image-check")
    session = claim["session_token"]
    check_skill(url, session, "dispatcher")
    call(session, "batch_context", batch_id=claim["batch_id"])
    mid = message["message_id"]
    actions = [
        dict(ref=label, kind="follow", task_id=f"T-{i}", version=1, body="Private update",
             sources=[dict(message_id=mid, mode="rewrite", original=message["text"],
                           group="due", text=f"{label} is due Friday")])
        for i, label in enumerate(("A", "B"), 1)
    ]
    call(session, "apply_decision", run_id=run_id, key="deadline", actions=actions,
         dispositions=[dict(message_id=mid, actions=["A", "B"])])
    call("worker", "queue_finish", run_id=run_id, lease_token=claim["lease_token"])
    snapshot = request(url, "/api/projects/example/snapshot", "operator")
    assert len(snapshot["fragments"]) == 2
    assert len({part["group_id"] for part in snapshot["fragments"]}) == 1
    assert "Private update" not in json.dumps(snapshot)


def exercise(image, root):
    data = root / "data"
    data.mkdir()
    config = root / "config"
    config.mkdir()
    shutil.copyfile(Path(__file__).with_name("relay_platform.py"), config / "sitecustomize.py")
    (config / "token").write_text("example-token")
    project = "example"
    service = {
        "delivery": {"enabled": True},
        "db": "/var/lib/daisy/ledger.sqlite3", "host": "0.0.0.0", "port": 8090,
        "projects": {project: {"identity": "example-bot", "chat_id": "room",
                               "mentions": ["example-bot"],
                               "wiki_workspace": {"library": "atlas", "directory": "/var/lib/daisy/wiki"},
                               "seed_tasks": [{"id": "T-1", "title": "A"}, {"id": "T-2", "title": "B"}]}},
        "tokens": {
            "wiki-agent": {"role": "wiki_editor", "actor": "test-writer", "projects": [project],
                           "wiki_access": {project: {"library": "atlas", "permissions": ["read", "edit"]}}},
            "worker": {"role": "daemon", "projects": [project]},
            "operator": {"role": "human", "projects": [project]},
            "ingress": {"role": "ingress", "projects": [project]},
            "developer": {"role": "developer", "actor": "tester", "projects": [project]},
        },
    }
    (config / "service.json").write_text(json.dumps(service))
    (config / "platform.json").write_text(json.dumps({
        "executable": "/run/daisy/platform",
        "identities": {"example-bot": {"as": "bot", "chats": ["room"], "send": True,
                                      "upload": {"app_id": "example", "tenant_id": "test",
                                                 "token_file": "/run/daisy/token"},
                                      "profile": "example", "members_executable": "/run/daisy/members"}},
    }))
    members = config / "members"
    members.write_text(
        "#!/usr/bin/python3 -B\n"
        "import json, sys\n"
        "assert '+chat-members-list' in sys.argv and sys.argv[sys.argv.index('--profile') + 1] == 'example'\n"
        "with open('/var/lib/daisy/member-calls', 'a') as log: print('lookup', file=log)\n"
        "print(json.dumps({'ok': True, 'data': {'chat_id': 'room', 'bots': [], "
        "'users': [{'member_id': 'ou_writer', 'name': 'Example sender'}]}}))\n"
    )
    members.chmod(0o755)
    transport = config / "platform"
    transport.write_text(
        "#!/usr/bin/python3 -B\n"
        "import json, sys\n"
        "assert '+messages-reply' in sys.argv and '--reply-in-thread' in sys.argv\n"
        "assert sys.argv[sys.argv.index('--message-id')+1] == 'example-parent'\n"
        "post = json.load(sys.stdin)\n"
        "assert post['zh_cn']['content'][0] == [{'tag':'at','user_id':'ou_writer'}]\n"
        "if 'files' in post:\n"
        "    log, row, mid = 'attachment-calls', json.dumps(post['files']), 'example-attachments'\n"
        "else:\n"
        "    log, row, mid = 'calls', 'reply', 'example-reply'\n"
        "with open('/var/lib/daisy/' + log, 'a') as calls: print(row, file=calls)\n"
        "print(json.dumps({'ok': True, 'data': {'message_id': mid}}))\n"
    )
    transport.chmod(0o755)
    container = docker(
        "run", "--detach", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--user", f"{os.getuid()}:{os.getgid()}",
        "--tmpfs", "/tmp", "--publish", "127.0.0.1::8090",
        "--mount", f"type=bind,src={config},dst=/run/daisy,readonly",
        "--mount", f"type=bind,src={data},dst=/var/lib/daisy",
        "--add-host", "open.feishu.cn:127.0.0.1", "--add-host", "accounts.feishu.cn:127.0.0.1",
        "--env", "PYTHONPATH=/opt/daisy:/run/daisy",
        "--env", "DAISY_LARK_CONFIG=/run/daisy/platform.json", image,
    )
    try:
        url = ready(container)

        def restart():
            nonlocal url
            docker("restart", container)
            url = ready(container)
            return url

        def check_storage():
            docker("exec", container, "python3", "-B", "-c", "import os; assert not os.listdir('/tmp')")
            logs = subprocess.check_output(["docker", "logs", container], stderr=subprocess.STDOUT)
            payloads = [logs] + [f.read_bytes() for f in data.iterdir() if f.is_file()]
            for marker in (b"example\0binary" * 4, bytes(range(256)), b"example-token"):
                assert all(marker not in payload for payload in payloads)

        def peak_kib():
            status = docker("exec", container, "cat", "/proc/1/status")
            return int(next(row for row in status.splitlines() if row.startswith("VmHWM:")).split()[1])

        def mcp(method, params):
            return request(url, "/mcp", "developer", {
                "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
            })["result"]

        docker("exec", container, "python3", "-B", "-c", "from daisy_v2.sessions.service import TaskSessions")
        for path in ("/", "/ui/app.js", "/ui/app.css", "/ui/sessions.js", "/ui/sessions.css"):
            assert request(url, path)
        assert [p["id"] for p in request(url, "/api/projects", "operator")["projects"]] == [project]
        check_skill(url, "developer", "daisy-developer")
        check_project_wiki(url, initial=True)
        event = {"identity": "example-bot", "chat_id": "room", "topic_id": "topic",
                 "sender": "ou_writer", "message_id": "example-parent", "text": "A and B are due Friday", "mentions": ["example-bot"]}
        run_id = request(url, "/api/events", "ingress", event)["run_id"]
        assert run_id
        directory = "/api/projects/example/display-names"
        expected = [{"identity": "example-bot", "chat_id": "room", "id": "ou_writer", "name": "Example sender"}]
        for _ in range(60):
            if request(url, directory, "operator")["entries"] == expected:
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("Packaged member lookup did not persist the sender name")
        task = {"project": project, "task_id": "T-1"}
        dispatch_deadline(url, run_id, event)
        first = mcp("tools/call", {"name": "task_detail", "arguments": task})["structuredContent"]
        message, = first["events"][0]["messages"]
        assert message["text"] == "A is due Friday" and message["source_type"] == "rewrite"
        assert "original_text" not in message
        linked = mcp("tools/call", {"name": "append_task_event", "arguments": {
            **task, "kind": "progress", "body": "Review example", "request_key": "link",
            "source_agent": "test", "session_id": "sample",
            "evidence": [{"kind": "message", "ref": event["message_id"]}],
        }})
        assert not linked["isError"]
        detail = mcp("tools/call", {"name": "task_detail", "arguments": task})["structuredContent"]
        seq = detail["events"][0]["messages"][0]["seq"]
        assert message["seq"] == seq
        send = {"name": "send_message", "arguments": dict(task, reply_to=seq, text="Example reply")}
        preview = mcp("tools/call", dict(send, arguments=dict(send["arguments"], dry_run=True)))
        assert preview["structuredContent"]["mentions"] == ["Example sender"]
        assert not (data / "calls").exists()
        result = mcp("tools/call", send)
        assert not result.get("isError") and "example-reply" in result["content"][0]["text"]
        restart()
        check_project_wiki(url, initial=False)
        assert request(url, "/api/events", "ingress", event)["run_id"] == run_id
        second = mcp("tools/call", {"name": "task_detail", "arguments":
                     dict(task, task_id="T-2", include_original=True)})["structuredContent"]
        other, = second["events"][0]["messages"]
        assert other["text"] == "B is due Friday" and other["original_text"] == event["text"]
        assert other["seq"] == seq
        assert mcp("tools/call", send) == result
        assert request(url, directory, "operator")["entries"] == expected
        assert (data / "member-calls").read_text().splitlines() == ["lookup"]
        relay_image.exercise(root, task, seq, mcp, url, restart, peak_kib, check_storage)
        assert (data / "calls").read_text().splitlines() == ["reply"]
    finally:
        docker("rm", "--force", container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    with tempfile.TemporaryDirectory() as working:
        exercise(parser.parse_args().image, Path(working))
    print("Packaged core passed HTTP, MCP, project Wiki, streaming attachment, simulated reply and restart checks.")
