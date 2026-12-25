"""Real Git in private temporary directories. No service or platform connection."""

import base64
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from acceptance.wiki_fixture import BLUE, PAGES, RED, Fixture
from daisy_v2.server import Application, tools_for
from daisy_v2.store import Problem, packed
from daisy_wiki.content import Problem as WikiProblem
from daisy_wiki.content import digest as digest_bytes
from daisy_wiki.editions import Edition
from daisy_wiki.release import fingerprint


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.f = Fixture(self.root)
        self.ask = self.f.request
        self.store = self.f.app.workspaces.stores["p"]
        self.f.first()

    def save(self, base, text, **args):
        return self.ask(
            "editor",
            "save",
            base=base,
            note="校订",
            pages=[dict(id="proof", revision=base, body=text)],
            **args,
        )

    def editions(self):
        return self.f.app.workspaces.editions("p", "atlas")

    def test_pinned_editions_images_threads_across_rollback(self):
        f = self.f
        v1 = f.publish(1)
        self.assertFalse(self.ask("reader", "info")["active"]["version"])
        self.assertIsNone(self.editions().pin())
        receipt = f.adopt(v1, 0, request_id="once")
        first = self.editions().pin()
        self.assertEqual(asdict(first), receipt)
        self.assertEqual(first.generation, 1)
        note = self.ask(
            "approver", "comment", page="proof", revision=1, quote="按页检查", body="注明检查顺序"
        )
        self.ask(
            "writer",
            "save",
            base=1,
            note="改名、移动、换图",
            pages=[
                dict(
                    id="proof",
                    title="逐页复核",
                    parent="rules",
                    aliases=["页码", "校对"],
                    revision=1,
                    body="按页检查。\n\n![新图](assets/blue.png)",
                ),
                dict(
                    id="rules",
                    revision=0,
                    parent="book",
                    title="验收规则",
                    body="图册逐月签收。按页复核，详见 [[proof]]。",
                ),
            ],
            images={"assets/blue.png": BLUE},
        )
        self.assertEqual(self.ask("editor", "comments")["items"][0]["start"], 0)
        self.save(2, "先检查封面，再逐页核对。\n\n![新图](assets/blue.png)")
        thread = note["thread"]
        self.assertIsNone(self.ask("editor", "comments")["items"][0]["start"])
        self.ask("editor", "reanchor", thread=thread, revision=3, quote="逐页核对")
        self.ask("editor", "reply", thread=thread, body="已注明检查顺序")
        with self.assertRaises(Problem):
            f.submit(3)
        self.ask("approver", "resolve", thread=thread, resolved=True)
        v3 = f.publish(3)
        self.assertEqual(self.ask("reader", "info")["active"]["version"], 1)
        with self.assertRaises(Problem):
            self.ask("reader", "overview", version=2)
        self.assertEqual(f.adopt(v3, 1)["generation"], 2)
        second = self.editions().pin()
        self.assertEqual(second.version, 3)
        pinned = json.dumps(asdict(second))
        self.assertEqual(f.adopt(v1, 2, request_id="back")["generation"], 3)
        f.app = Application(f.config)
        self.assertEqual(self.editions().pin(), replace(first, generation=3))
        self.assertEqual(f.adopt(v1, 0, request_id="once"), receipt)
        with self.assertRaises(Problem):
            f.adopt(v3, 3, request_id="once")
        self.assertEqual(self.editions().pin().generation, 3)
        for ref, v, title, img, data in (
            (first, 1, "页码", "red", RED),
            (Edition(**json.loads(pinned)), 3, "逐页复核", "blue", BLUE),
        ):
            exported = self.editions().read(ref)
            self.assertEqual(ref.sha256, fingerprint(exported))
            self.assertEqual((exported["version"], exported["published"]), (v, v))
            self.assertEqual(set(exported), {"version", "published", "pages", "library"})
            page = self.ask("reader", "read", version=v, page="proof")
            self.assertEqual(page["page"]["title"], title)
            self.assertIn("book", page["backlinks"])
            self.assertEqual(self.ask("reader", "image", version=v, path=f"assets/{img}.png")["data"], data)
            portable = next(doc for doc in exported["pages"] if doc["page"]["id"] == "proof")
            self.assertEqual(portable["body"], page["body"])
            self.assertEqual(portable["page"]["aliases"], page["page"]["aliases"])
            portable["body"] = "local changes"
            self.assertEqual(fingerprint(self.editions().read(ref)), ref.sha256)
        with self.assertRaises(Problem):
            self.ask("reader", "image", version=1, path="assets/blue.png")
        self.assertTrue(self.ask("reader", "compare", page="proof", before=1, after=3)["lines"])
        self.assertEqual(self.ask("reader", "info")["active"]["generation"], 3)
        c = self.ask("editor", "comments")["items"][0]
        self.assertEqual(c["events"][0]["anchor"]["quote"], "按页检查")
        self.assertEqual(c["anchor"]["quote"], "逐页核对")
        self.assertTrue(c["resolved"])
        self.assertEqual([e["kind"] for e in c["events"]], ["comment", "reanchor", "reply", "resolve"])
        self.assertEqual([r["seq"] for r in self.ask("editor", "history", page="proof")["items"]], [3, 2, 1])
        self.assertTrue(self.ask("editor", "diff", page="proof", before=2, after=3)["lines"])
        self.assertEqual(self.store.git.git("rev-list", "--all", "--count"), "3")

    def test_renaming_cannot_silently_redirect_an_existing_label(self):
        f = self.f
        f.publish(1)
        self.ask(
            "editor",
            "save",
            base=1,
            note="调整名称",
            pages=[
                dict(id="proof", title="复核", body="检查页码。", revision=1),
                dict(id="numbers", title="页码", body="页码的定义。", revision=0),
            ],
        )
        report = self.ask("editor", "review")
        self.assertEqual(report["reviewers"], ["eye"])
        self.assertFalse(report["missing"])
        self.assertEqual(
            report["redirected"], [dict(page="book", target="页码", before="proof", after="numbers")]
        )
        with self.assertRaises(Problem):
            f.submit(2)
        self.ask(
            "editor",
            "save",
            base=2,
            note="明确原引用",
            pages=[dict(id="book", revision=1, body="核对 [[proof|页码]]，数字定义见 [[numbers]]。")],
        )
        f.publish(3)
        self.assertEqual(self.ask("reader", "read", page="book", version=1)["related"], ["proof"])
        self.assertEqual(self.ask("reader", "read", page="book", version=3)["related"], ["proof", "numbers"])

    def test_split_and_merge_retain_original_pages_and_comment_history(self):
        f = self.f
        v1 = f.publish(1)
        f.adopt(v1, 0)
        first = self.editions().pin()
        thread = self.ask("writer", "comment", page="proof", revision=1, quote="按页检查", body="分开检查")
        self.ask("approver", "resolve", thread=thread["thread"], resolved=True)
        self.ask(
            "editor",
            "save",
            base=1,
            note="拆页",
            pages=[
                dict(id="proof", revision=1, body="分别检查 [[cover]]、[[inside]]。"),
                dict(id="cover", title="封面", parent="proof", revision=0, body="检查封面。"),
                dict(id="inside", title="内页", parent="proof", revision=0, body="检查内页。"),
            ],
        )
        f.publish(2)
        self.ask(
            "editor",
            "save",
            base=2,
            note="合并检查说明",
            pages=[
                dict(id="proof", revision=2, body="先看封面，再逐页核查。"),
                dict(id="cover", revision=2, body="详见 [[proof]]。"),
                dict(id="inside", revision=2, body="详见 [[proof]]。"),
            ],
        )
        f.adopt(f.publish(3), 1)
        self.assertEqual(self.editions().read(first)["version"], 1)
        self.assertEqual(self.ask("reader", "read", page="proof", version=1)["body"], PAGES[1]["body"])
        self.assertEqual(self.ask("reader", "read", page="proof", version=2)["related"], ["cover", "inside"])
        self.assertEqual(self.ask("reader", "read", page="inside", version=3)["related"], ["proof"])
        self.assertEqual(
            self.ask("editor", "comments", page="proof")["items"][0]["anchor"]["quote"], "按页检查"
        )

    def test_editor_cannot_review_or_publish_and_reviewer_has_only_staged_packet(self):
        ticket = self.f.submit(1)
        ref = ticket["ticket"]
        self.assertEqual(self.ask("reviewer", "inbox")["items"][0]["ticket"], ref)
        packet = self.ask("reviewer", "packet", ticket=ref)
        self.assertEqual(packet["topics"], [{"title": "图册"}])
        self.assertNotIn("evidence", packet)
        for who, name, args in (
            ("reviewer", "read", dict(page="proof", version="draft")),
            ("reviewer", "comments", {}),
            ("reviewer", "history", dict(page="proof")),
            ("reviewer", "packet", dict(ticket=ref, page="proof")),
            ("reviewer", "packet", dict(ticket=ref, path="assets/red.png")),
            ("editor", "packet", dict(ticket=ref)),
            ("editor", "publish", dict(**ticket, note="no")),
            ("reader", "read", dict(page="proof", version="draft")),
            ("reader", "compare", dict(page="proof", before=1, after=1)),
            ("editor", "resolve", dict(thread="t", resolved=True)),
            ("writer", "approve", dict(**ticket, eligible=True)),
            ("reviewer", "respond", dict(**ticket, stage="FULL", receipt="PASS")),
            ("reviewer", "respond", dict(**ticket, stage="SCOPE", receipt="INVALID broken")),
        ):
            with self.subTest(name=name, who=who), self.assertRaises(Problem):
                self.ask(who, name, **args)
        with self.assertRaises(Problem):
            self.save(1, "在审时换稿")
        self.ask("reviewer", "respond", **ticket, stage="SCOPE", receipt=f"WIKI {ref} SCOPE\n签收和复核")
        single = self.ask("reviewer", "packet", ticket=ref)
        self.assertIn("按月签收", single["topics"][0]["text"])
        self.assertNotIn("assets/", packed(single))
        self.ask("reviewer", "respond", **ticket, stage="READ", receipt=f"WIKI {ref} READ\n已说明周期")
        self.ask("reviewer", "packet", ticket=ref)
        with self.assertRaises(Problem):
            self.ask("reviewer", "respond", **ticket, stage="FULL", receipt=f"WIKI {ref} PASS\n未读全")
        self.f.check(ticket)
        with self.assertRaises(Problem):
            self.ask("reviewer", "packet", ticket=ref)
        with self.assertRaises(Problem):
            self.ask("approver", "approve", **ticket, eligible=True)
        with self.assertRaises(Problem):
            self.ask("writer", "decide", **ticket, agree=True)
        self.ask("editor", "decide", **ticket, agree=True)
        self.ask("approver", "approve", **ticket, eligible=True)
        approval = self.ask("publisher", "review")["approval"]
        self.assertEqual(approval["actor"], "judge")
        self.assertTrue(approval["eligible"])
        with self.assertRaises(Problem):
            self.ask("approver", "publish", **ticket, note="仅确认人员")
        self.save(1, "改过正文")
        with self.assertRaises(Problem):
            self.ask("publisher", "publish", **ticket, note="不能套用旧回执")

    def test_replacement_restarts_blind_phases_but_keeps_prior_verdicts_and_limit(self):
        f = self.f
        tokens = f.config["tokens"]
        tokens["other-reviewer"] = dict(tokens["reviewer"], actor="second")
        f.app = Application(f.config)
        first = f.submit(1)
        f.check(first, "REVISE")
        self.ask(
            "editor",
            "save",
            base=1,
            note="核对上层",
            pages=[
                dict(
                    id="book",
                    revision=1,
                    body="## 签收\n每月看 [[proof|校样]]。\n\n项目 | 周期\n---|---\n图册 | 每月",
                )
            ],
        )
        second = f.submit(2)
        ref = second["ticket"]
        self.ask("reviewer", "packet", ticket=ref)
        self.ask("reviewer", "packet", ticket=ref, page="book")
        result = self.ask("editor", "replace", ticket=ref, reviewer="second")
        self.assertTrue(result["replaced"])
        self.assertEqual(result["disputes"], 1)
        self.assertEqual(result["digest"], second["digest"])
        self.assertNotEqual(result["ticket"], ref)
        with self.assertRaises(Problem):
            self.ask("reviewer", "packet", ticket=ref)
        new = result["ticket"]
        with self.assertRaises(Problem):
            self.ask("editor", "replace", ticket=new, reviewer="eye")
        self.assertFalse(self.ask("reviewer", "inbox")["items"])
        for phase in ("SCOPE", "READ"):
            packet = self.ask("other-reviewer", "packet", ticket=new)
            self.assertNotIn("previous", packet)
            self.assertNotIn("evidence", packet)
            if phase == "READ":
                text = packet["topics"][0]["text"]
                self.assertIn("## 签收", text)
                self.assertIn("图册 | 每月", text)
                self.assertIn("校样", text)
                self.assertNotIn("proof", text)
            self.ask(
                "other-reviewer",
                "respond",
                ticket=new,
                digest=packet["digest"],
                stage=phase,
                receipt=f"WIKI {new} {phase}\n检查周期",
            )
            self.assertNotIn("scope_note", self.ask("editor", "review"))
        packet = self.ask("other-reviewer", "packet", ticket=new)
        (prior,) = packet["previous"]
        self.assertEqual(prior["ticket"], first["ticket"])
        self.assertIn("REVISE", prior["receipt"])
        self.ask("other-reviewer", "packet", ticket=new, page="proof")
        self.ask("other-reviewer", "packet", ticket=new, path="assets/red.png")
        args = dict(
            ticket=new,
            digest=packet["digest"],
            stage="FULL",
            receipt=f"WIKI {new} PASS\n上层已说明每月签收。",
        )
        with self.assertRaises(Problem):
            self.ask("other-reviewer", "respond", **args)
        self.ask("other-reviewer", "packet", ticket=new, page="book")
        self.ask("other-reviewer", "respond", **args)
        status = self.ask("editor", "review")
        self.assertIn("SCOPE", status["scope_note"])
        self.assertIn("READ", status["reading"])

    def test_three_disagreements_stop_until_new_human_feedback(self):
        for n in range(1, 4):
            if n > 1:
                self.save(n - 1, "按页检查 " + str(n))
            ticket = self.f.submit(n)
            self.assertTrue(ticket["ticket"].startswith(f"R{n}-"))
            self.f.check(ticket, "PASS" if n == 2 else "REVISE")
            if n == 2:
                self.ask("editor", "decide", **ticket, agree=False)
            status = self.ask("editor", "review")
            self.assertEqual(status["disputes"], n)
        self.assertEqual(status["stage"], "STOP")
        with self.assertRaises(Problem):
            self.save(3, "绕过上限")
        with self.assertRaises(Problem):
            self.ask("editor", "feedback", ticket=ticket["ticket"], ref="new")
        self.ask("approver", "feedback", ticket=ticket["ticket"], ref="new")
        self.save(3, "收到新反馈，重新逐页检查。")
        self.assertTrue(self.f.submit(4)["ticket"].startswith("R1-"))
        self.assertEqual(self.ask("editor", "review")["cycle"], 2)

    def test_idempotency_CAS_and_concurrent_writers(self):
        result = self.save(1, "修改", request_id="req1")
        self.assertEqual(result, self.save(1, "修改", request_id="req1"))
        with self.assertRaises(Problem):
            self.save(1, "不同", request_id="req1")

        def writer(n):
            try:
                return self.save(2, f"编辑 {n}")["head"]
            except Problem as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(writer, [1, 2])), [3, 409])
        release = self.f.publish(3)
        self.f.adopt(release, 0, request_id="select")
        self.assertEqual(self.f.adopt(release, 0, request_id="select")["generation"], 1)
        with self.assertRaises(Problem):
            self.f.adopt(release, 1, request_id="select")
        with self.assertRaises(Problem):
            self.f.adopt(release, 0)
        with self.assertRaises(Problem):
            self.f.adopt(dict(release, snapshot="invalid"), 1)
        self.assertEqual(self.ask("reader", "info")["active"]["generation"], 1)

    def test_critical_unknown_is_readable_but_ineligible_for_adoption(self):
        release = self.f.publish(1, eligible=False)
        self.assertEqual(self.ask("reader", "overview")["published"], 1)
        with self.assertRaises(Problem):
            self.f.adopt(release, 0)
        self.assertIsNone(self.ask("reader", "info")["active"]["version"])

    def test_restore_is_required_after_corrupt_attachment_or_missing_ref(self):
        v = self.f.publish(1)
        with self.store.connect(True) as db:
            db.execute("UPDATE media SET sha256='invalid'")
        with self.assertRaises(Problem):
            self.f.adopt(v, 0)
        self.assertIsNone(self.ask("reader", "info")["active"]["version"])
        with self.store.connect(True) as db:
            db.execute("UPDATE media SET sha256=?", (digest_bytes(base64.b64decode(RED)),))
            oid = db.execute("SELECT commit_id FROM changes").fetchone()[0]
        self.store.git.git("update-ref", "-d", "refs/wiki/saves/" + oid)
        with self.assertRaises(Problem):
            self.f.adopt(v, 0)

    def test_modified_adoption_or_index_is_rejected(self):
        f = self.f
        f.adopt(f.publish(1), 0)
        ref = self.editions().pin()
        with self.store.connect(True) as db:
            db.execute("UPDATE adoptions SET sha256='invalid'")
        with self.assertRaises(WikiProblem):
            Application(f.config)
        with self.assertRaises(WikiProblem):
            self.editions().read(ref)
        with self.store.connect(True) as db:
            db.execute("UPDATE adoptions SET sha256=?", (ref.sha256,))
        f.app = Application(f.config)
        with self.store.connect(True) as db:
            db.execute("UPDATE revisions SET plain='changed search text' WHERE page='proof'")
        for op, args in (
            ("search", dict(query="changed")),
            ("read", dict(page="proof")),
            ("image", dict(path="assets/red.png")),
            ("overview", {}),
        ):
            with self.subTest(op=op), self.assertRaises(Problem):
                self.ask("reader", op, version=1, **args)
        with self.assertRaises(WikiProblem):
            Application(f.config)

    def test_disable_then_restore_keeps_the_private_selection_only(self):
        f = self.f
        f.adopt(f.publish(1), 0)
        ref = self.editions().pin()
        disabled = Application(
            dict(
                f.config,
                projects={"p": dict(identity="example", chat_id="room")},
                tokens={"project-only": f.config["tokens"]["project-only"]},
            )
        )
        auth = disabled.auth("project-only")
        with self.assertRaises(Problem):
            disabled.workspaces.editions("p", "atlas")
        self.assertEqual(disabled.workspaces.stores, {})
        self.assertNotIn("wiki_workspace", disabled.api("GET", ["projects"], auth, {})["projects"][0])
        f.config["db"] = str(self.root / "another.sqlite")
        f.app = Application(f.config)
        self.assertEqual(self.editions().pin(), ref)
        self.assertEqual(self.editions().read(ref)["version"], 1)

    def test_invalid_workspace_and_grants_are_rejected(self):
        f = self.f
        f.config["db"] = str(self.root / "upgrade.sqlite")
        tokens = f.config["tokens"]
        for bad in (
            dict(permissions="read", library="atlas"),
            dict(permissions=["read"]),
            dict(permissions=["read"], library="elsewhere"),
            dict(permissions=["read", "review"], library="atlas"),
        ):
            spec = dict(tokens["reader"], wiki_access={"p": bad})
            with self.assertRaises(ValueError):
                Application(dict(f.config, tokens=dict(tokens, reader=spec)))
        with self.assertRaises(ValueError):
            Application(dict(f.config, tokens=dict(tokens, reviewer=dict(tokens["reviewer"], actor="pen"))))
        f.config["projects"]["p"]["wiki_workspace"]["unknown"] = True
        with self.assertRaises(ValueError):
            Application(f.config)
        f.config["projects"]["p"].pop("wiki_workspace")
        restored = Application(dict(f.config, tokens={}))
        self.assertFalse(restored.workspaces.stores)

    def test_invalid_write_or_crash_does_not_expose_a_partial_save(self):
        for updates in (
            dict(importing=True),
            dict(images={"assets/red.png": BLUE}),
            dict(images={"assets/../x.png": BLUE}),
            dict(images={"assets/blue.png": "invalid"}),
        ):
            with self.assertRaises(Problem):
                self.save(1, "![图](assets/blue.png)", **updates)
        with self.assertRaises(Problem):
            self.save(1, "![图](assets/missing.png)")
        real_save = self.store.git.save

        def failed(*args):
            real_save(*args)
            raise WikiProblem("simulated interruption", 503)

        with patch.object(self.store.git, "save", side_effect=failed), self.assertRaises(Problem):
            self.save(1, "中断稿")
        self.assertEqual(self.ask("editor", "overview", version="draft")["head"], 1)
        self.assertEqual(self.ask("editor", "read", page="proof", version="draft")["body"], PAGES[1]["body"])
        self.save(1, "参阅 [[不存在]]")
        with self.assertRaises(Problem):
            self.f.submit(2)

    def test_project_read_is_not_wiki_read(self):
        f = self.f
        v = f.publish(1)
        f.adopt(v, 0)
        app = f.app
        auth = app.auth("project-only")
        self.assertNotIn("wiki_workspace", app.api("GET", ["projects"], auth, {})["projects"][0])
        self.assertEqual(
            app.api("GET", ["projects"], app.auth("reader"), {})["projects"][0]["wiki_workspace"], "atlas"
        )
        for role in ("developer", "dispatcher", "daemon", "human"):
            self.assertFalse(any(name.startswith("wiki_") for name in tools_for(role)))
        for role in (
            "reader",
            "writer",
            "publisher",
            "approver",
            "editor",
            "reviewer",
            "developer",
            "project-only",
        ):
            with self.subTest(role=role), self.assertRaises(Problem):
                self.ask(role, "adopt", generation=1, version=v["version"], snapshot=v["snapshot"])
        for operation, args in (
            ("image", dict(path="assets/red.png", version=1)),
            ("search", dict(query="校对")),
            ("info", {}),
            ("read", dict(page="proof")),
        ):
            with self.assertRaises(Problem):
                self.ask("project-only", operation, **args)
        with self.assertRaises(Problem):
            self.ask("reader", "export", version=1)
        with self.assertRaises(Problem):
            self.ask("reader", "info", library="another")
        with self.assertRaises(Problem):
            self.ask("editor", "overview", project="another")
        with zipfile.ZipFile(
            io.BytesIO(base64.b64decode(self.ask("operator", "export", version=1)["data"]))
        ) as z:
            self.assertEqual(sorted(z.namelist()), ["assets/red.png", "book.md", "proof.md"])
        app.tokens["reader"].pop("wiki_access")
        with self.assertRaises(Problem):
            self.ask("reader", "read", page="proof", version=1)

    def test_reference_must_match_the_exact_project_library_generation_and_hashes(self):
        f = self.f
        v1 = f.publish(1)
        for override in (
            {"version": "draft"},
            {"version": True},
            {"version": "published"},
            {"snapshot": "wrong"},
        ):
            with self.subTest(override=override), self.assertRaises(Problem):
                f.adopt(dict(v1, **override), 0)
        with self.assertRaises(Problem):
            f.adopt(v1, False)
        self.assertIsNone(self.editions().pin())
        f.adopt(v1, 0)
        ref = self.editions().pin()
        self.save(1, "下一版")
        v2 = f.publish(2)
        f.adopt(v2, 1)
        for change in (
            dict(project="q"),
            dict(library="other"),
            dict(generation=0),
            dict(generation=True),
            dict(generation=2),
            dict(version=2),
            dict(version=True),
            dict(snapshot=v2["snapshot"]),
            dict(sha256="wrong"),
        ):
            with self.subTest(change=change), self.assertRaises(WikiProblem):
                self.editions().read(replace(ref, **change))
        for p, lib in (("q", "atlas"), ("p", "other")):
            with self.assertRaises(Problem):
                f.app.workspaces.editions(p, lib)
        with self.assertRaises(Problem):
            f.adopt(v1, 1)
        with self.assertRaises(Problem):
            f.adopt(v2, 2)
        with self.store.connect(True) as db:
            db.execute("DELETE FROM approvals WHERE ticket=(SELECT ticket FROM releases WHERE seq=1)")
        with self.assertRaises(WikiProblem):
            self.editions().read(ref)
        self.assertEqual(self.editions().pin().version, 2)

    def test_adoption_without_dispatch_opt_in_does_not_populate_task_ledger(self):
        f = self.f
        f.adopt(f.publish(1), 0)
        app = f.app
        store = app.store
        with store.connection() as db:
            for table in ("wiki_nodes", "wiki_releases", "run_wiki", "event_topics"):
                self.assertEqual(db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)
        self.assertEqual(store.snapshot("p")["tasks"], [])
        store.projects["p"]["mentions"] = ["example"]
        msg = dict(
            identity="example",
            chat_id="room",
            message_id="m1",
            sender="sender",
            text="sample",
            mentions=["example"],
        )
        rid = store.ingest(msg, ["p"])["run_id"]
        claim = store.queue(
            "queue_claim", dict(project="p", run_id=rid, owner="worker", product="pi"), "worker"
        )
        token = claim["session_token"]
        auth = app.auth(token)
        self.assertEqual(
            app.call(auth, token, "project_context", {"project": "p"}),
            dict(project="p", knowledge="original", knowledge_version="1"),
        )
        with self.assertRaises(Problem):
            app.call(auth, token, "wiki_read", dict(project="p", library="atlas", page="proof"))
        self.assertNotIn("atlas", packed(store.snapshot("p")))
        with self.assertRaises(Problem):
            app.call(auth, token, "wiki_lookup", dict(project="p", node_id="proof"))

    def test_adoption_writers_cannot_both_win(self):
        first = self.f.publish(1)
        self.save(1, "按顺序逐页检查。")
        second = self.f.publish(2)

        def writer(release):
            try:
                return self.f.adopt(release, 0)["generation"]
            except Problem as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(writer, [first, second])), [1, 409])
        chosen = self.ask("reader", "info")["active"]
        self.assertEqual(chosen["generation"], 1)
        self.assertEqual(asdict(self.editions().pin()), chosen)
        self.assertEqual(self.editions().read(self.editions().pin())["version"], chosen["version"])

    def test_legacy_database_and_unrelated_workspace_are_never_initialized(self):
        root = self.root / "standalone"
        root.mkdir()
        (root / "library.sqlite").touch()
        self.f.config["projects"]["p"]["wiki_workspace"]["directory"] = str(root)
        with self.assertRaises(ValueError):
            Application(self.f.config)
        self.assertEqual(list(root.iterdir()), [root / "library.sqlite"])

    def test_missing_approval_prevents_new_pins_and_use_of_prior_reference(self):
        self.f.adopt(self.f.publish(1), 0)
        reader = self.editions()
        ref = reader.pin()
        with self.store.connect(True) as db:
            db.execute("DELETE FROM approvals")
        with self.assertRaises(WikiProblem):
            reader.pin()
        with self.assertRaises(WikiProblem):
            reader.read(ref)
        with self.assertRaises(Problem):
            self.ask("reader", "info")

    def test_nested_libraries_and_unrelated_role_grants_are_rejected_before_opening(self):
        config = self.f.config
        projects = config["projects"]
        other = self.store.root / "inside"
        extra = dict(
            identity="other", chat_id="extra", wiki_workspace=dict(directory=str(other), library="book")
        )
        with self.assertRaises(ValueError):
            Application(dict(config, projects=dict(projects, q=extra)))
        self.assertFalse(other.exists())
        human = config["tokens"]["reader"]
        for actor in (
            dict(human, permissions="read"),
            dict(human, role="daemon"),
            dict(config["tokens"]["writer"], role="developer"),
        ):
            with self.assertRaises(ValueError):
                Application(dict(config, tokens={"bad": actor}))
        app = Application(dict(config, tokens={"none": dict(human, permissions=[])}))
        auth = app.auth("none")
        self.assertNotIn("wiki_workspace", app.api("GET", ["projects"], auth, {})["projects"][0])
        with self.assertRaises(Problem):
            app.api("POST", ["projects", "p", "wiki", "info"], auth, dict(library="atlas"))

    def test_read_transactions_cannot_write_to_the_library(self):
        self.f.adopt(self.f.publish(1), 0)
        with self.store.connect() as db, self.assertRaises(sqlite3.OperationalError):
            db.execute("DELETE FROM adoptions")
        self.assertEqual(self.editions().pin().generation, 1)

    def test_incomplete_restore_never_reconstructs_the_selection(self):
        self.f.adopt(self.f.publish(1), 0)
        with self.store.connect(True) as db:
            db.execute("DROP TABLE adoptions")
        with self.assertRaises(ValueError):
            Application(self.f.config)
