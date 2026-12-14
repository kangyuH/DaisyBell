"""Exercise a packaged relay using synthetic, local-only traffic."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
from http.client import HTTPConnection
import json
import shutil
import socket
import subprocess
import time
from urllib.parse import urlsplit


UPLOAD = "/delivery/upload"


def wait_for(path):
    for _ in range(250):
        if path.exists():
            return
        time.sleep(0.02)
    raise AssertionError(f"Upload stalled waiting for {path.name}")


@contextmanager
def entrypoint(root, core):
    """Use an isolated, loopback-only Caddy fixture when the binary is installed."""
    caddy = shutil.which("caddy")
    if not caddy:
        print("Caddy unavailable; testing the core HTTP endpoint directly.")
        yield core
        return
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        address = f"127.0.0.1:{sock.getsockname()[1]}"
    path = root / "Caddyfile"
    path.write_text(
        "{\n\tadmin off\n\tauto_https off\n\tpersist_config off\n}\n"
        f"http://{address} {{\n\tbind 127.0.0.1\n"
        f"\t@upload {{\n\t\tpath {UPLOAD}\n\t\tmethod PUT\n\t}}\n"
        f"\thandle @upload {{\n\t\treverse_proxy {urlsplit(core).netloc}\n\t}}\n"
        "\thandle {\n\t\trespond 404\n\t}\n}\n"
    )
    with subprocess.Popen([caddy, "run", "--config", str(path)], cwd=root,
                          env={"HOME": str(root)}, stderr=subprocess.DEVNULL) as process:
        try:
            for _ in range(100):
                if process.poll() is not None:
                    raise RuntimeError("Isolated Caddy fixture did not start")
                try:
                    with closing(HTTPConnection(address, timeout=1)) as conn:
                        conn.request("GET", UPLOAD)
                        assert conn.getresponse().status == 404
                    break
                except OSError:
                    time.sleep(0.03)
            else:
                raise RuntimeError("Caddy did not become ready")
            print("Testing PUT through the temporary loopback Caddy fixture.")
            yield "http://" + address
        finally:
            process.terminate()


def upload(url, path, ticket, *, expected=200):
    # Only curl is used for a regular file. The one-use ticket is read on stdin.
    response = subprocess.run(
        ["curl", "-q", "--silent", "--show-error", "--globoff", "--noproxy", "*",
         "--header", "@-", "--header", "Content-Type: application/octet-stream",
         "--upload-file", str(path), "--write-out", "\n%{http_code}", url + UPLOAD],
        input=f"Authorization: Bearer {ticket}\n", text=True, capture_output=True,
        check=True, timeout=30,
    )
    payload, status = response.stdout.rsplit("\n", 1)
    value = json.loads(payload)
    assert int(status) == expected, (status, value.get("error"))
    return value


def check_progress(url, data, ticket):
    # A controlled half-written request tests ordering independently of timing.
    block = bytes(range(256)) * 2048
    with closing(HTTPConnection(urlsplit(url).netloc, timeout=10)) as conn:
        conn.request("PUT", UPLOAD, headers={
            "Authorization": "Bearer " + ticket,
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(block) * 2),
        })
        conn.send(block)
        wait_for(data / "first-block")
        conn.send(block)
        response = conn.getresponse()
        assert response.status == 200
        assert json.load(response)["sha256"] == hashlib.sha256(block * 2).hexdigest()


def check_capacity(url, data, large, tickets, while_held):
    third = large.with_name("later.zip")
    third.write_bytes(b"third")
    with ThreadPoolExecutor(max_workers=2) as pool:
        held = [pool.submit(upload, url, large, ticket) for ticket in tickets[:2]]
        try:
            for name in ("slow-a.zip", "slow-b.zip"):
                wait_for(data / (name + ".started"))
            while_held()
            assert all(not future.done() for future in held)
            assert "error" in upload(url, third, tickets[2], expected=429)
        finally:
            (data / "release").touch()
        for future in held:
            assert future.result()["receipt"]
    # Busy responses must not consume the third ticket.
    assert upload(url, third, tickets[2])["receipt"]


def exercise(root, task, seq, mcp, url, restart, peak_kib, check_storage):
    data = root / "data"

    def call(name, **args):
        result = mcp("tools/call", {"name": name, "arguments": {**task, **args}})
        assert not result.get("isError"), result["structuredContent"].get("error")
        return result["structuredContent"]

    def prepare(names):
        value = call("prepare_delivery", reply_to=seq, text="Attached", files=names)
        assert [u["name"] for u in value["uploads"]] == names
        return value["delivery_id"], [u["ticket"] for u in value["uploads"]]

    def records():
        return [json.loads(row) for row in (data / "uploaded").read_text().splitlines()]

    small = root / "汇总 [1].xlsx"
    large = root / "details.zip"
    small.write_bytes(bytes(range(256)) * 4096)
    large.write_bytes((b"example\0binary" * 2_100_000)[:29_000_000])
    expected = [dict(name=f.name, size_bytes=f.stat().st_size, sha256=hashlib.sha256(f.read_bytes()).hexdigest())
                for f in (small, large)]
    names = [e["name"] for e in expected]
    with entrypoint(root, url) as endpoint:
        _, (probe,) = prepare(["probe.bin"])
        check_progress(endpoint, data, probe)
        preview = call("prepare_delivery", reply_to=seq, text="Attached", files=names, dry_run=True)
        assert "ticket" not in json.dumps(preview)
        delivery_id, tickets = prepare(names)
        first = upload(endpoint, small, tickets[0])
        baseline = peak_kib()
        # Discard the second receipt, as if the response was lost after upload.
        upload(endpoint, large, tickets[1])
        peak = peak_kib()
        print(f"Container high-water RSS at 1 MiB / 29 MB: {baseline} / {peak} KiB")
        assert peak - baseline <= 8192
        _, busy = prepare(["slow-a.zip", "slow-b.zip", "later.zip"])

        def while_held():
            check_storage()
            assert call("send_message", reply_to=seq, text="Still available", dry_run=True)["status"] == "preview"

        check_capacity(endpoint, data, large, busy, while_held)
    assert not (data / "attachment-calls").exists()

    url = restart()
    retry = call("prepare_delivery", delivery_id=delivery_id, retry_slots=[2])
    replacement, = retry["uploads"]
    assert replacement["slot"] == 2 and replacement["ticket"] != tickets[1]
    second = upload(url, large, replacement["ticket"])
    observed = [r for r in records() if r["name"] in names]
    assert [{k: row[k] for k in expected[0]} for row in observed] == [*expected, expected[1]]
    assert not (data / "attachment-calls").exists()
    args = dict(delivery_id=delivery_id, receipts=[first["receipt"], second["receipt"]])
    sent = call("commit_delivery", **args)
    assert sent["status"] == "sent" and sent["message_id"] == "example-attachments"
    restart()
    replay = call("commit_delivery", **args)
    assert replay["message_id"] == sent["message_id"]
    history = call("task_detail")["deliveries"]
    record, = [item for item in history if item["delivery_id"] == delivery_id]
    assert record["message_id"] == sent["message_id"]
    assert [{k: row[k] for k in expected[0]} for row in record["files"]] == expected
    assert not any(s in json.dumps(history) for s in [*tickets, *args["receipts"], "file_key"])
    message, = (data / "attachment-calls").read_text().splitlines()
    assert json.loads(message) == [{"key": observed[i]["key"]} for i in (0, 2)]
    check_storage()
