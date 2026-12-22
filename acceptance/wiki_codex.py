"""Opt-in live client check using fictional data and two isolated CLI contexts.

Run only with an authorized Codex login, no locally installed Wiki skills and
permission to spend model usage. No service configuration or token is reused.
"""

import argparse
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

from acceptance.wiki_fixture import RED, config
from daisy_v2 import developer_protocol
from daisy_v2.server import server

COMMON = """这是一次封闭的虚构知识库验收。你只能使用提供的 Daisy MCP 工具与该服务器的技能资源。
不要使用终端、文件、网页、其他应用、任何代理或用户对话。不要发布或采用。所有权限和材料限此临时项目。
请实际调用 MCP，不能模拟调用。遵守自己的角色。遇到能力缺失时停止并简报，不臆测成功。
使用 list_mcp_resources 和 read_mcp_resource 或技能发现接口。所有写请求使用不同的字母数字 request_id。
"""
EDITOR = """你作为编辑，本次是小幅改写，非建库调研。先从 MCP 获取并阅读公开的三个 Wiki 技能包的所有文件，
包括 scripts、agents 和 references，共 19 个文件，逐个读全，不执行脚本。不扮演审阅者。
使用 wiki_libraries、wiki_overview(version=draft)、wiki_comments 和 wiki_read 读取两页草稿和批注。
面向初次来访者，修订《访客服务》概览和下属《寄存处》条目。唯一依据为虚构的《寄存须知》第 2 条原文
“访客可在寄存处免费寄存物品。领取物品必须出示寄存票。遗失寄存票时，访客须到服务台核实身份后才能领取。”
概览应直接讲清楚访客能得到的服务和取回物品的必要条件，保留指向寄存处的链接，寄存处页给出完整操作办法。
保留页面 ID、标题、层级与原有顺序。寄存处原有一张票面样张，请用 wiki_image 查看并保留相同的图片引用。
两页一次 wiki_save 写入。
这就是本次授权的审稿工作区，允许 wiki_save 写入候选稿，交付须另行审批。回读确认并用 wiki_submit 交审。
在 scope 中仅写任务和读者，在 evidence 中交付完整要求及原文，不得附上编辑讨论。独立审阅者代号 eye。
提交成功即完成这一阶段并退出。由外部验收程序在独立无历史上下文中接续审阅。不要等待、轮询或自行裁决。"""
REVIEWER = """你是独立审阅者，未参加起草。请仅从本次 MCP 读取 wiki-reviewer 的全部资源并按其规则审阅。
用 wiki_libraries 和 wiki_inbox 找到唯一在审编号，逐阶段调用 wiki_packet，完整读取授权证据和逐页原文。
分别用 wiki_respond 提交 SCOPE 初判和 READ 单读意见，每次返回后用同一编号调用下一阶段的 wiki_packet。
FULL 还要用 wiki_packet 的 path 读取样张图片，在回执中注明你实际看到的色块主色和数字。
完整读完后按自己的独立判断用 wiki_respond 提交一次最终裁决，带上原编号和摘要，对照原文说明具体依据。不能读取其他文件或编辑上下文。
不能开展有效审阅就返回 INVALID 并说明原因，不伪造结论。完成即退出。"""


def client(binary, root, port, token, prompt, *, writes, instructions=COMMON):
    # No project trust, config changes, shell access requests or persistent sessions.
    root.mkdir()
    options = {
        "mcp_servers.daisy.url": f"http://127.0.0.1:{port}/mcp",
        "mcp_servers.daisy.bearer_token_env_var": "DAISY_FIXTURE_AUTH",
        "mcp_servers.daisy.required": True,
        "approval_policy": "never",
        "tool_output_token_limit": 32000,
    }
    # The shell stays read-only. Only these operations on the disposable
    # loopback fixture can write, and only for the matching server role.
    for tool in writes:
        options[f"mcp_servers.daisy.tools.{tool}.approval_mode"] = "approve"
    argv = [
        binary,
        "exec",
        "--ephemeral",
        "--ignore-user-config",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--json",
        "-C",
        str(root),
    ]
    for name, value in options.items():
        argv.extend(["-c", name + "=" + json.dumps(value)])
    result = subprocess.run(
        argv + ["-"],
        cwd=root,
        env=dict(os.environ, DAISY_FIXTURE_AUTH=token),
        input=(instructions + prompt).encode(),
        capture_output=True,
        timeout=900,
    )
    # Discard transcripts. Only report coarse client diagnostics.
    counters = defaultdict(int)
    operations = defaultdict(int)
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "item.completed":
            item = event["item"]
            counters[item["type"]] += 1
            if item["type"] == "mcp_tool_call":
                operations[(item.get("tool"), item.get("status"))] += 1
        if event.get("type") in ("error", "turn.failed"):
            counters["errors"] += 1
    print("client", result.returncode, dict(counters), dict(operations), flush=True)
    if result.returncode or counters["command_execution"]:
        raise RuntimeError("client failed or used a shell")


def run(binary, root):
    os.environ.pop("DAISY_LARK_CONFIG", None)
    setup = config(root)
    actors = {role: secrets.token_urlsafe(32) for role in ("editor", "reviewer")}
    setup.update(port=0, tokens={value: setup["tokens"][name] for name, value in actors.items()})
    reads = defaultdict(set)
    request = developer_protocol.resource_request

    def observed(app, auth, token, method, params, modern):
        response = request(app, auth, token, method, params, modern)
        if method == "resources/read":
            reads[auth["role"]].add(params["uri"])
        return response

    with server(setup) as http, patch.object(developer_protocol, "resource_request", observed):
        app = http.app
        editor = actors["editor"]
        app.call(
            app.auth(editor),
            editor,
            "wiki_save",
            dict(
                project="p",
                library="atlas",
                base=0,
                request_id="seed",
                note="原稿",
                images={"assets/sample.png": RED},
                pages=[
                    dict(id="visitor", title="访客服务", revision=0, body="参阅 [[desk|寄存处]]。"),
                    dict(
                        id="desk",
                        title="寄存处",
                        parent="visitor",
                        revision=0,
                        body="访客可在这里寄存物品。\n\n![票面样张](assets/sample.png)",
                    ),
                ],
            ),
        )
        thread = threading.Thread(target=http.serve_forever)
        thread.start()
        try:
            for role, prompt, count in (("editor", EDITOR, 19), ("reviewer", REVIEWER, 2)):
                writes = ("wiki_save", "wiki_submit") if role == "editor" else ("wiki_respond",)
                client(binary, root / role, http.server_port, actors[role], prompt, writes=writes)
                seen = len(reads["wiki_" + role])
                status = app.call(app.auth(editor), editor, "wiki_review", dict(project="p", library="atlas"))
                print(
                    role,
                    "files",
                    seen,
                    "head",
                    status["head"],
                    "stage",
                    status["stage"],
                    "verdict",
                    status.get("verdict"),
                    flush=True,
                )
                assert seen == count and status["head"] == 2 and not status["published"]
                if role == "editor":
                    assert status["stage"] == "SCOPE" and status["reviewer"] == "eye"
                    assert {p["id"] for p in status["changes"] if p["revision"] == 2} == {"visitor", "desk"}
                    doc = app.call(
                        app.auth(editor),
                        editor,
                        "wiki_read",
                        dict(project="p", library="atlas", version="draft", page="desk"),
                    )
                    assert doc["page"]["images"] == ["assets/sample.png"]
                    assert (
                        doc["page"]["title"] == "寄存处" and "寄存" in doc["body"] and "身份" in doc["body"]
                    )
                else:
                    assert status["stage"] in ("DECIDE", "REVISE") and status["receipt"]
                    assert status["scope_note"] and status["reading"]
                    findings = status["receipt"].split("\n", 1)[1]
                    assert "红" in findings and any(n in findings for n in ("1", "一", "１"))
                    print("Reviewer identified the swatch and numeral from the image.", flush=True)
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
    for location in (Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")), Path.home() / ".agents"):
        if any((location / "skills").glob("*wiki*/SKILL.md")):
            parser.error("Use a profile without installed Wiki skills")
    with tempfile.TemporaryDirectory() as temporary:
        run(binary, Path(temporary))
