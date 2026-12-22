"""One disposable browser exercise. Exit with quit or by closing stdin."""

import argparse
import base64
import json
import os
import secrets
import sys
import tempfile
import threading
from pathlib import Path

from acceptance.wiki_fixture import BLUE, Fixture
from daisy_v2.server import server
from daisy_v2.store import Problem


def prepare(folder):
    f = Fixture(folder)
    f.config.update(port=0, host="127.0.0.1", platform_history=False)
    projects = f.config["projects"]
    projects["empty"] = dict(
        title="空白项目",
        identity="example",
        chat_id="empty",
        wiki_workspace=dict(library="blank", title="空白资料", directory=str(folder / "blank")),
    )
    projects["other"] = dict(title="无知识库项目", identity="example", chat_id="other")
    operator = f.config["tokens"]["operator"]
    operator["projects"].extend(["empty", "other"])
    operator["wiki_access"]["empty"] = dict(library="blank", permissions=["read", "edit"])
    f.first()
    f.adopt(f.publish(1), 0)
    f.enqueue()
    f.lease()
    task = f.task("m1")
    return f, task


def preview(folder, manual):
    fixture, first = prepare(folder)
    # Only temporary random credentials in the HTTP test. Scripted review and
    # dispatch use the in-process fixture with the same private database.
    keys = {k: secrets.token_urlsafe(32) for k in ("operator", "reader", "project-only")}
    tokens = {key: fixture.config["tokens"][k] for k, key in keys.items()}
    tokens[secrets.token_urlsafe(32)] = fixture.config["tokens"]["reviewer"]
    with server(dict(fixture.config, tokens=tokens)) as http:
        if manual:
            credential = folder / "human.token"
            credential.write_text(keys["operator"], encoding="ascii")
            (folder / "proof-2.png").write_bytes(base64.b64decode(BLUE))
            print(f"虚构图册工作台 http://127.0.0.1:{http.server_port}/")
            print(f"本次演示的登录令牌保存在 {credential}")
            print(f"替换示例图可使用 {folder / 'proof-2.png'}")
            print(
                "送审后输入 review 模拟独立回执。发布并采用后输入 next 生成新任务。输入 quit 结束并清理。",
                flush=True,
            )
        else:
            print(json.dumps(dict(port=http.server_port, task=first, image=BLUE, access=keys)), flush=True)
        thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        index = 1
        try:
            for line in sys.stdin:
                action = line.strip()
                try:
                    if action == "quit":
                        break
                    if action == "review":
                        status = fixture.request("editor", "review")
                        if status["stage"] not in {"SCOPE", "READ", "FULL"}:
                            raise ValueError("请先送审新的草稿")
                        result = fixture.check({k: status[k] for k in ("ticket", "digest")})
                    elif action == "next":
                        fixture.enqueue()
                        index += 1
                        fixture.lease()
                        result = dict(task=fixture.task(f"m{index}"))
                    else:
                        raise ValueError("可用命令为 review、next、quit")
                except (ValueError, Problem) as exc:
                    result = dict(error=str(exc))
                except StopIteration:
                    result = dict(error="本次演示的虚构消息已用完")
                print(json.dumps(result, ensure_ascii=False), flush=True)
        finally:
            http.shutdown()
            thread.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--manual", action="store_true")
    mode.add_argument("--browser", action="store_true")
    options = parser.parse_args()
    os.umask(0o077)
    os.environ.pop("DAISY_LARK_CONFIG", None)
    try:
        with tempfile.TemporaryDirectory() as folder:
            preview(Path(folder), options.manual)
    except KeyboardInterrupt:
        pass
