"""Cold HTTP clients: no local package resolution or shared review context."""

import hashlib
import json
import posixpath
import re
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from acceptance.wiki_fixture import RED, config
from daisy_v2 import developer_protocol as protocol
from daisy_v2.server import server


class Client:
    def __init__(self, port, token, version=protocol.MODERN):
        self.url, self.token, self.version = f"http://127.0.0.1:{port}/mcp", token, version

    def rpc(self, method, **params):
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.version,
        }
        if self.version == protocol.MODERN:
            headers["Mcp-Method"] = method
            if method in ("tools/call", "resources/read"):
                headers["Mcp-Name"] = params.get("uri", params.get("name"))
            params["_meta"] = {
                protocol.NS + "protocolVersion": self.version,
                protocol.NS + "clientCapabilities": {"extensions": {protocol.SKILLS: {}}},
            }
        body = json.dumps(dict(jsonrpc="2.0", method=method, id=1, params=params)).encode()
        try:
            response = urlopen(Request(self.url, data=body, headers=headers), timeout=10)
        except HTTPError as error:
            response = error
        with response:
            return json.load(response)

    def call(self, tool, **args):
        if tool != "libraries":
            args.update(project="p", library="atlas")
        result = self.rpc("tools/call", name="wiki_" + tool, arguments=args)["result"]
        if result["isError"]:
            raise ValueError(result["structuredContent"]["error"])
        return result["structuredContent"]


class WikiProtocolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.http = server(dict(config(self.root), port=0))
        thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.http.shutdown)
        self.port = self.http.server_port

    def fetch(self, client):
        resources = client.rpc("resources/list")["result"]["resources"]
        files = {}
        for item in resources:
            uri = item["uri"]
            (data,) = client.rpc("resources/read", uri=uri)["result"]["contents"]
            body = data["text"].encode()
            self.assertEqual(item["_meta"]["daisy_size"], len(body))
            self.assertEqual(item["_meta"]["daisy_sha256"], hashlib.sha256(body).hexdigest())
            self.assertEqual(uri, "skill://daisy/" + item["_meta"]["daisy_bundle"] + "/" + item["name"])
            files[item["name"]] = data["text"]
        return files

    def test_full_package_matches_lock_references_and_legacy_fallback(self):
        editor = Client(self.port, "editor")
        desc = editor.rpc("server/discover")["result"]
        self.assertIn(protocol.SKILLS, desc["capabilities"]["extensions"])
        self.assertEqual(desc["cacheScope"], "private")
        skills = editor.rpc("skills/list")["result"]["skills"]
        self.assertEqual(
            {s["frontmatter"]["name"] for s in skills}, {"project-wiki", "wiki-editor", "wiki-reviewer"}
        )
        files = self.fetch(editor)
        self.assertEqual(len(files), 19)
        by_uri = {f["uri"]: f for skill in skills for f in skill["resources"]}
        self.assertEqual(len(by_uri), 19)
        for s in skills:
            self.assertEqual(editor.rpc("skills/get", uri=s["uri"])["result"]["skill"], s)
            name = s["frontmatter"]["name"]
            self.assertIn("description: " + s["frontmatter"]["description"], files[name + "/SKILL.md"])
        links = []
        for name, text in files.items():
            (uri,) = [u for u in by_uri if u.endswith("/" + name)]
            self.assertEqual(by_uri[uri]["digest"], "sha256:" + hashlib.sha256(text.encode()).hexdigest())
            self.assertEqual(by_uri[uri]["size"], len(text.encode()))
            if name.endswith(".md"):
                for target in re.findall(r"\]\(([^ )]+)\)", text):
                    if "://" not in target and target.split("#")[0].endswith((".md", ".py", ".yaml")):
                        link = posixpath.normpath(
                            posixpath.join(posixpath.dirname(name), target.split("#")[0])
                        )
                        self.assertIn(link, files)
                        links.append(link)
        self.assertGreaterEqual(len(links), 10)
        older = Client(self.port, "editor", "2025-11-25")
        self.assertNotIn(
            "extensions", older.rpc("initialize", protocolVersion=older.version)["result"]["capabilities"]
        )
        self.assertEqual(self.fetch(older), files)
        reviewer = Client(self.port, "reviewer")
        self.assertEqual(
            set(self.fetch(reviewer)), {"wiki-reviewer/SKILL.md", "wiki-reviewer/agents/openai.yaml"}
        )
        for role in ("reviewer", "developer", "reader"):
            denied = Client(self.port, role)
            for uri in (
                skills[0]["uri"],
                skills[0]["uri"] + "/../secret",
                "file:///etc/passwd",
                "skill://daisy/wiki-editor/SKILL.md",
            ):
                self.assertIn("error", denied.rpc("resources/read", uri=uri))
        self.assertNotIn("error", editor.rpc("resources/read", uri=skills[0]["uri"]))

    def test_changed_or_missing_file_rejects_entire_package(self):
        root = self.root / "fixture"
        shutil.copytree(protocol.SKILL_ROOT, root)
        path = root / "wiki-editor" / "references" / "review.md"
        client = Client(self.port, "editor")
        with patch.object(protocol, "SKILL_ROOT", root):
            path.write_text("changed", encoding="utf8")
            self.assertEqual(client.rpc("skills/list")["error"]["code"], -32603)
            path.unlink()
            self.assertIn("error", client.rpc("resources/list"))
            path.symlink_to(protocol.SKILL_ROOT / "wiki-editor" / "references" / "review.md")
            self.assertIn("error", client.rpc("skills/list"))

    def test_images_are_displayed_only_for_authorized_versions_and_packets(self):
        editor = Client(self.port, "editor")
        reviewer = Client(self.port, "reviewer", "2025-11-25")
        path = "assets/card.png"
        editor.call(
            "save",
            request_id="s",
            base=0,
            note="图样",
            images={path: RED},
            pages=[dict(id="card", title="样张", body="![样张](assets/card.png)", revision=0)],
        )
        ticket = editor.call(
            "submit", request_id="r", base=1, reviewer="eye", scope="核对样张", evidence="示例 1 号，红色。"
        )["ticket"]
        for client, name, args in (
            (editor, "wiki_image", dict(version="draft")),
            (reviewer, "wiki_packet", dict(ticket=ticket)),
        ):
            result = client.rpc(
                "tools/call", name=name, arguments=dict(project="p", library="atlas", path=path, **args)
            )["result"]
            self.assertFalse(result["isError"])
            info, image = result["content"]
            self.assertEqual(json.loads(info["text"]), result["structuredContent"])
            self.assertNotIn("data", result["structuredContent"])
            self.assertEqual(image, dict(type="image", mimeType="image/png", data=RED))
        with self.assertRaises(ValueError):
            reviewer.call("image", path=path, version="draft")
        with self.assertRaises(ValueError):
            editor.call("image", path=path, version=1)

    def test_isolated_roles_edit_then_review_over_http(self):
        editor, reviewer = Client(self.port, "editor"), Client(self.port, "reviewer")
        self.assertEqual(editor.call("libraries")["libraries"], [{"project": "p", "library": "atlas"}])
        self.assertEqual(
            {t["name"] for t in reviewer.rpc("tools/list")["result"]["tools"]},
            {"wiki_inbox", "wiki_libraries", "wiki_respond", "wiki_packet"},
        )
        editor.call(
            "save",
            request_id="s",
            base=0,
            note="初稿",
            pages=[dict(id="desk", title="寄存处", body="凭票领取。", revision=0)],
        )
        sent = editor.call(
            "submit",
            request_id="r",
            base=1,
            reviewer="eye",
            scope="说明领取条件",
            evidence="寄存须知第 2 条，需凭票领取。",
        )
        with self.assertRaises(ValueError):
            editor.call("respond", ticket=sent["ticket"])
        with self.assertRaises(ValueError):
            reviewer.call("read", page="desk", version="draft")
        with self.assertRaises(ValueError):
            editor.call("publish", ticket=sent["ticket"])
        ticket = reviewer.call("inbox")["items"][0]["ticket"]
        packet = reviewer.call("packet", ticket=ticket)
        self.assertNotIn("actor", packet)
        body = reviewer.call("packet", ticket=ticket, page="desk")["document"]["body"]
        self.assertEqual(body, "凭票领取。")
        reviewer.call(
            "respond",
            request_id="decision",
            digest=packet["digest"],
            stage="FULL",
            ticket=ticket,
            receipt=f"WIKI {ticket} PASS\n凭票条件与须知第 2 条相符。",
        )
        status = editor.call(
            "decide", request_id="accepted", digest=sent["digest"], ticket=ticket, agree=True
        )
        self.assertEqual(status["stage"], "READY")
        self.assertFalse(editor.call("overview", version="draft")["published"])
