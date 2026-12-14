"""Exercise the packaged core through its normal HTTP and CLI entry points."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.error import URLError
from urllib.request import Request, urlopen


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


def exercise(image, root):
    data = root / "data"
    data.mkdir()
    config = root / "config"
    config.mkdir()
    project = "example"
    service = {
        "db": "/var/lib/daisy/ledger.sqlite3", "host": "0.0.0.0", "port": 8090,
        "projects": {project: {"identity": "example-bot", "chat_id": "room",
                               "mentions": ["example-bot"],
                               "seed_tasks": [{"id": "T-1", "title": "Example task"}]}},
        "tokens": {
            "operator": {"role": "human", "projects": [project]},
            "ingress": {"role": "ingress", "projects": [project]},
            "developer": {"role": "developer", "actor": "tester", "projects": [project]},
        },
    }
    (config / "service.json").write_text(json.dumps(service))
    (config / "platform.json").write_text(json.dumps({
        "executable": "/run/daisy/platform",
        "identities": {"example-bot": {"as": "bot", "chats": ["room"], "send": True,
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
        "assert json.load(sys.stdin)['zh_cn']['content'][0] == [{'tag':'at','user_id':'ou_writer'}]\n"
        "with open('/var/lib/daisy/calls', 'a') as calls: print('reply', file=calls)\n"
        "print(json.dumps({'ok': True, 'data': {'message_id': 'example-reply'}}))\n"
    )
    transport.chmod(0o755)
    container = docker(
        "run", "--detach", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--user", f"{os.getuid()}:{os.getgid()}",
        "--tmpfs", "/tmp", "--publish", "127.0.0.1::8090",
        "--mount", f"type=bind,src={config},dst=/run/daisy,readonly",
        "--mount", f"type=bind,src={data},dst=/var/lib/daisy",
        "--env", "DAISY_LARK_CONFIG=/run/daisy/platform.json", image,
    )
    try:
        url = ready(container)

        def mcp(method, params):
            return request(url, "/mcp", "developer", {
                "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
            })["result"]

        for path in ("/", "/ui/app.js", "/ui/app.css"):
            assert request(url, path)
        assert [p["id"] for p in request(url, "/api/projects", "operator")["projects"]] == [project]
        resource = mcp("resources/read", {"uri": "skill://daisy-developer/SKILL.md"})
        assert "name: daisy-developer" in resource["contents"][0]["text"]
        event = {"identity": "example-bot", "chat_id": "room", "topic_id": "topic",
                 "sender": "ou_writer", "message_id": "example-parent", "text": "Example", "mentions": ["example-bot"]}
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
        linked = mcp("tools/call", {"name": "append_task_event", "arguments": {
            **task, "kind": "progress", "body": "Review example", "request_key": "link",
            "source_agent": "test", "session_id": "sample",
            "evidence": [{"kind": "message", "ref": event["message_id"]}],
        }})
        assert not linked["isError"]
        detail = mcp("tools/call", {"name": "task_detail", "arguments": task})["structuredContent"]
        seq = detail["events"][0]["messages"][0]["seq"]
        send = {"name": "send_message", "arguments": dict(task, reply_to=seq, text="Example reply")}
        preview = mcp("tools/call", dict(send, arguments=dict(send["arguments"], dry_run=True)))
        assert preview["structuredContent"]["mentions"] == ["Example sender"]
        assert not (data / "calls").exists()
        result = mcp("tools/call", send)
        assert not result.get("isError") and "example-reply" in result["content"][0]["text"]
        docker("restart", container)
        url = ready(container)
        assert request(url, "/api/events", "ingress", event)["run_id"] == run_id
        assert mcp("tools/call", send) == result
        assert request(url, directory, "operator")["entries"] == expected
        assert (data / "member-calls").read_text().splitlines() == ["lookup"]
        assert (data / "calls").read_text().splitlines() == ["reply"]
    finally:
        docker("rm", "--force", container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    with tempfile.TemporaryDirectory() as working:
        exercise(parser.parse_args().image, Path(working))
    print("Packaged core passed HTTP, MCP, simulated reply and restart checks.")
