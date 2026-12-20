"""Synthetic coverage of the Wiki boundary, timeline and both task indexes."""

import tempfile
import unittest
from pathlib import Path

from acceptance.knowledge_fixture import BINDING, messages, release
from daisy_v2.server import Application
from daisy_v2.store import Problem, packed
from daisy_v2.wiki import validate


class WikiDispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.path = root / "release.json"
        self.path.write_text(packed(release()), encoding="utf-8")
        self.project = dict(
            bindings=[BINDING],
            represented_user={"id": "editor"},
            knowledge="legacy",
            knowledge_version="old",
            wiki=dict(path=str(self.path), library="atlas", version=1),
        )
        self.config = dict(
            db=str(root / "store.db"),
            projects={
                "p": self.project,
                "other": dict(identity="other", chat_id="room"),
            },
            tokens={},
        )
        self.start()
        self.inputs = list(messages())

    def start(self):
        self.app = Application(self.config)
        self.store = self.app.store

    def queue(self, name, **args):
        return self.store.queue(
            "queue_" + name, dict(project="p", run_id=self.run_id, **args), "worker"
        )

    def lease(self, idx=None):
        if idx:
            self.run_id = self.store.ingest(self.inputs[idx - 1], ["p"])["run_id"]
        claim = self.queue("claim", owner="worker", product="pi")
        self.lease_token = claim["lease_token"]
        self.token = claim["session_token"]
        self.batch = claim["batch_id"]
        self.members = self.call("batch_context", batch_id=self.batch)["messages"]

    def call(self, name, **args):
        return self.app.call(
            self.app.auth(self.token), self.token, name, dict(project="p", **args)
        )

    def search(self, **args):
        auth = dict(role="developer", actor="reader", projects=["p"])
        return self.app.call(auth, None, "search_tasks", dict(project="p", **args))

    def submit(self, *actions):
        args = dict(
            run_id=self.run_id,
            key="once",
            actions=list(actions),
            dispositions=[
                dict(
                    message_id=self.members[0]["id"],
                    actions=[a["ref"] for a in actions],
                )
            ],
        )
        result = self.call("apply_decision", **args)
        self.assertEqual(self.call("apply_decision", **args), result)
        self.queue("finish", lease_token=self.lease_token)
        return result["receipt"]["actions"]

    def test_pinned_on_first_claim_including_retry_and_historical_access(self):
        self.lease(1)
        old_id = self.run_id
        data = release()
        data["version"] = data["published"] = 2
        for doc in data["pages"]:
            doc["version"] = 2
        data["pages"][1]["body"] = "new rules"
        self.project["wiki"]["version"] = 2
        self.path.write_text(packed(data), encoding="utf-8")
        self.start()
        self.assertNotEqual(
            self.call("wiki_lookup", node_id="read")["page"]["body"], "new rules"
        )
        self.queue("release", lease_token=self.lease_token)
        self.lease()
        self.assertEqual(self.call("project_context")["knowledge_version"], "atlas@1")
        self.assertEqual(
            self.call("wiki_lookup", query="识字")["nodes"][0]["id"], "read"
        )
        self.submit(
            dict(
                kind="create",
                ref="a",
                title="May",
                body="May",
                sources=["m1"],
                knowledge_ids=["atlas"],
            )
        )
        self.lease(2)
        self.assertEqual(
            self.call("wiki_lookup", node_id="read")["page"]["body"], "new rules"
        )
        self.path.unlink()
        parts = ["projects", "p", "runs", old_id, "wiki", "read"]
        user = dict(role="human", projects=["p"], permissions=["read"])
        self.assertEqual(self.app.api("GET", parts, user, {})["version"], 1)
        with self.assertRaises(Problem):
            self.app.api("GET", parts, dict(user, projects=["other"]), {})
        with self.assertRaises(Problem):
            self.app.api("GET", parts, dict(user, permissions=[]), {})
        with self.assertRaises(Problem):
            self.store.historical_wiki("other", old_id)
        with self.assertRaises(Problem):
            self.call("wiki_lookup", node_id="read", run_id=old_id)

    def test_inconsistent_publication_rejected_and_ledger_unchanged(self):
        for edit in ("version", "published", "parent", "aliases", "duplicate", "mixed"):
            data = release()
            first = data["pages"][0]
            if edit in ("version", "published"):
                data[edit] = True
            elif edit == "mixed":
                first["version"] = 2
            elif edit == "duplicate":
                data["pages"].append(first)
            elif edit == "aliases":
                first["page"]["aliases"] = "bad"
            else:
                first["page"]["parent"] = "read"
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                validate(data, "atlas", 1)
        data = release()
        data["pages"][0]["body"] = "changed"
        self.path.write_text(packed(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "cannot be replaced"):
            self.start()
        self.lease(1)
        self.assertNotEqual(
            self.call("wiki_lookup", node_id="atlas")["page"]["body"], "changed"
        )

    def test_unbound_retry_is_not_silently_upgraded(self):
        binding = self.project.pop("wiki")
        self.start()
        self.lease(1)
        self.queue("release", lease_token=self.lease_token)
        self.project["wiki"] = binding
        self.start()
        self.lease()
        self.assertEqual(
            self.call("project_context"),
            dict(project="p", knowledge="legacy", knowledge_version="old"),
        )
        self.assertEqual(self.call("task_tree"), dict(tasks=[]))
        with self.assertRaises(Problem):
            self.call("wiki_lookup", node_id="atlas")
        with self.assertRaises(Problem):
            self.submit(
                dict(
                    kind="create",
                    ref="a",
                    title="A",
                    body="B",
                    sources=["m1"],
                    knowledge_ids=["atlas"],
                )
            )

    def test_paged_context_bounds_alias_search_and_reply_precedence(self):
        self.lease(1)
        first = self.call("project_context")
        self.assertNotIn("body", packed(first["wiki"]))
        self.assertLess(len(packed(first)), len(packed(release())) // 3)
        self.assertIsNotNone(first["wiki"]["next_offset"])
        second = self.call("wiki_lookup", offset=first["wiki"]["next_offset"])
        self.assertIsNone(second["next_offset"])
        self.assertEqual(
            self.call("wiki_lookup", query="ocr")["nodes"][0]["id"], "read"
        )
        self.assertEqual(
            self.call("wiki_lookup", query="页码")["nodes"][0]["id"], "read"
        )
        self.assertFalse(self.call("wiki_lookup", query="青线")["nodes"])
        with self.assertRaises(Problem):
            self.call("wiki_lookup", node_id="unknown")
        (anchor,) = self.submit(
            dict(kind="create", ref="may", body="PDF", title="May", sources=["m1"])
        )
        with self.store.connection(True) as db:
            db.executemany(
                "INSERT INTO tasks VALUES(?,'p',?,NULL,1,'open')",
                [(str(i), f"other {i}") for i in range(250)],
            )
        self.inputs[1]["reply_to"] = "m1"
        self.lease(2)
        result = self.call("project_context")["candidates"]
        self.assertEqual(len(result["tasks"]), 8)
        self.assertEqual(result["tasks"][0]["id"], anchor["task_id"])
        self.assertEqual(result["tasks"][0]["relationship"], "reply")
        self.assertEqual(result["tasks"][0]["last_dispatch"], "PDF")
        self.assertNotIn("last_dispatch", self.search(query="May")["tasks"][0])
        self.assertEqual(
            self.call("task_candidates", query="pdf")["tasks"][0]["id"],
            anchor["task_id"],
        )
        self.assertEqual(
            len(self.call("task_candidates", offset=8, limit=20)["tasks"]), 20
        )
        with self.assertRaises(Problem):
            self.call("task_candidates", limit=21)

    def test_same_timeline_in_both_indexes_and_correction(self):
        self.lease(1)
        (may,) = self.submit(
            dict(
                kind="create",
                ref="may",
                body="PDF",
                title="五月图册",
                sources=["m1"],
                knowledge_ids=["atlas"],
                delivery_period="2026-05",
            )
        )
        self.lease(2)
        part1, part2 = self.members[0]["text"].split("。")[:2]

        def source(text):
            return [dict(mode="extract", message_id="m2", text=text)]

        repair, corpus = self.submit(
            dict(
                kind="create",
                ref="fix",
                body="补齐",
                title="页码",
                parent_id=may["task_id"],
                sources=source(part1),
                knowledge_ids=["read", "atlas"],
                delivery_period="2026-05",
            ),
            dict(
                kind="create",
                ref="test",
                body="样本",
                title="回归集",
                sources=source(part2),
                knowledge_ids=["read"],
            ),
        )
        previous = self.batch
        self.lease(3)
        tasks = self.call("task_candidates", node_id="read")["tasks"]
        self.assertEqual(
            {t["id"] for t in tasks}, {repair["task_id"], corpus["task_id"]}
        )
        (task,) = self.call(
            "task_candidates", node_id="read", delivery_period="2026-05"
        )["tasks"]
        self.assertEqual(
            (task["id"], task["parent_id"]), (repair["task_id"], may["task_id"])
        )
        detail = self.call("task_detail", task_id=task["id"])
        (event,) = detail["events"]
        self.assertEqual(event["fragments"][0]["text"], part1)
        self.submit(
            dict(
                kind="follow",
                ref="check",
                task_id=task["id"],
                version=task["version"],
                body="核对一半",
                sources=["m3"],
            )
        )
        filters = dict(library="atlas", node_id="read")
        result = self.search(**filters, limit=1)
        self.assertTrue(result["next_cursor"])
        with self.assertRaises(Problem):
            self.search(
                **filters, delivery_period="2026-05", cursor=result["next_cursor"]
            )
        self.assertEqual(
            len(self.search(**filters, delivery_period="2026-05")["tasks"]), 1
        )
        before = self.store.snapshot("p")
        self.assertEqual(len(before["events"]), 4)
        self.run_id = self.store.rerun(
            "p", dict(batch_id=previous, key="recheck", instruction="check"), "review"
        )["run_id"]
        self.lease()
        self.submit(
            dict(kind="reuse", ref="keep", event_id=repair["event_id"], sources=["m2"]),
            dict(
                kind="correct",
                ref="fix",
                event_id=corpus["event_id"],
                sources=source(part2),
                body="reclassification",
                task_id=corpus["task_id"],
                version=1,
                knowledge_ids=["layout"],
            ),
        )
        self.assertEqual(
            [t["id"] for t in self.search(**filters)["tasks"]], [repair["task_id"]]
        )
        self.assertEqual(len(self.store.snapshot("p")["events"]), 5)
        with self.store.connection() as db:
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_invalid_metadata_rolls_back_whole_decision(self):
        self.lease(1)
        for extra in (
            dict(knowledge_ids=["ghost"]),
            dict(knowledge_ids=["atlas", "atlas"]),
            dict(knowledge_ids="read"),
            dict(delivery_period=" "),
            dict(delivery_period="x" * 81),
            dict(wiki_refs=["unknown"]),
            dict(knowledge_gap=" "),
        ):
            with self.subTest(extra=extra), self.assertRaises(Problem):
                self.submit(
                    dict(
                        kind="create",
                        ref="a",
                        body="b",
                        title="T",
                        sources=["m1"],
                        **extra,
                    )
                )
        snapshot = self.store.snapshot("p")
        for field in ("tasks", "events", "receipts", "fragments"):
            self.assertEqual(snapshot[field], [])
        (a,) = self.submit(
            dict(
                kind="create",
                ref="a",
                body="b",
                title="T",
                sources=["m1"],
                knowledge_gap="term",
            )
        )
        self.assertEqual(a["knowledge_gap"], "term")

    def test_platform_time_and_recent_event_window(self):
        self.project["time_zone"] = "Asia/Shanghai"
        self.start()
        self.inputs[0]["platform_ts"] = (
            "1780243200000"  # June 1 at midnight in Shanghai
        )
        self.lease(1)
        self.assertTrue(self.members[0]["sent_at"].startswith("2026-06-01T00:00:00+08"))
        self.assertTrue(self.call("project_context")["candidates"]["complete"])
        (task,) = self.submit(
            dict(kind="create", ref="may", body="PDF", title="May", sources=["m1"])
        )
        self.lease(2)
        self.submit(
            dict(
                kind="follow",
                ref="late",
                task_id=task["task_id"],
                version=1,
                body="updated",
                sources=["m2"],
            )
        )
        self.lease(3)
        short = self.call("task_detail", task_id=task["task_id"], limit=1)
        self.assertTrue(short["has_earlier_events"])
        self.assertEqual([e["body"] for e in short["events"]], ["updated"])
        self.assertEqual(
            len(self.call("task_detail", task_id=task["task_id"])["events"]), 2
        )

    def test_no_offline_platform_calls(self):
        self.config["platform_history"] = False
        self.start()
        self.lease(1)
        with self.assertRaises(Problem) as error:
            self.call("topic_history", batch_id=self.batch)
        self.assertEqual(error.exception.status, 403)

    def test_long_node_and_history_page_through_same_pinned_bytes(self):
        data = release()
        data["published"] = data["version"] = 2
        for p in data["pages"]:
            p["version"] = 2
        text = "😀例" * 2500
        data["pages"][1]["body"] = text
        self.project["wiki"]["version"] = 2
        self.path.write_text(packed(data), encoding="utf-8")
        self.start()
        self.lease(1)
        first = self.call("wiki_lookup", node_id="read")
        rest = self.store.historical_wiki(
            "p", self.run_id, "read", first["next_offset"]
        )
        self.assertEqual(first["page"]["body"] + rest["page"]["body"], text)
        self.assertIsNone(rest["next_offset"])

    def test_only_bound_sessions_advertise_directory_instead_of_tree(self):
        import threading

        from daisy_agent.mcp import Client
        from daisy_v2.server import server

        self.config.update(port=0, host="127.0.0.1", platform_history=False)
        self.start()
        self.lease(1)

        def listing():
            with server(self.config) as http:
                thread = threading.Thread(target=http.serve_forever, daemon=True)
                thread.start()
                try:
                    cli = Client(f"http://127.0.0.1:{http.server_port}/mcp", self.token)
                    cli.connect()
                    return {x["name"] for x in cli.rpc("tools/list", {})["tools"]}
                finally:
                    http.shutdown()
                    thread.join()

        tools = listing()
        self.assertTrue({"wiki_lookup", "task_candidates"} <= tools)
        self.assertFalse({"task_tree", "topic_history"} & tools)
        self.submit(dict(kind="create", ref="a", title="A", body="A", sources=["m1"]))
        self.project.pop("wiki")
        self.start()
        self.lease(2)
        tools = listing()
        self.assertIn("task_tree", tools)
        self.assertFalse({"wiki_lookup", "task_candidates"} & tools)

    def test_term_links_stay_in_their_original_library(self):
        self.lease(1)
        (result,) = self.submit(
            dict(
                kind="create",
                ref="a",
                title="May",
                body="PDF",
                sources=["m1"],
                knowledge_ids=["read"],
                delivery_period="2026-05",
            )
        )
        data = release()
        data["library"] = "another"
        self.path.write_text(packed(data), encoding="utf-8")
        self.project["wiki"]["library"] = "another"
        self.start()
        self.lease(2)
        self.assertFalse(self.call("task_candidates", node_id="read")["tasks"])
        (found,) = self.search(library="atlas", node_id="read")["tasks"]
        self.assertEqual(found["id"], result["task_id"])
        self.assertEqual(found["knowledge_nodes"], [{"library": "atlas", "id": "read", "title": "OCR", "aliases": ["文字识别", "识字"]}])
        with self.assertRaises(Problem):
            self.search(node_id="read")

    def test_represented_user_pinned_separately_from_channel_and_trigger(self):
        self.project["represented_user"] = {"id": "writer", "name": "Editor"}
        self.inputs[0]["mentions"] = ["proof", "writer", *BINDING["mentions"]]
        self.start()
        self.lease(1)
        self.assertEqual(self.members[0]["mentions"], self.inputs[0]["mentions"])
        self.assertEqual(self.call("run_context", run_id=self.run_id)["represented_user"]["id"], "writer")
        first = self.run_id
        self.queue("release", lease_token=self.lease_token)
        self.project["represented_user"] = {"id": "proof"}
        self.start()
        self.lease()
        self.assertEqual(self.call("run_context", run_id=self.run_id)["represented_user"]["id"], "writer")
        self.submit(dict(kind="create", ref="a", title="A", body="A", sources=["m1"]))
        self.lease(2)
        self.assertEqual(self.call("run_context", run_id=self.run_id)["represented_user"], {"id": "proof"})
        old = next(r for r in self.store.snapshot("p")["runs"] if r["id"] == first)
        self.assertEqual(old["represented_user"], dict(id="writer", name="Editor"))
        self.assertEqual(old["wiki"], dict(library="atlas", version=1))
        self.assertNotIn("knowledge", old)

    def test_wiki_binding_requires_explicit_identity_even_with_a_mention_trigger(self):
        self.project.pop("represented_user")
        with self.assertRaisesRegex(ValueError, "represented_user"):
            self.start()
        self.project.pop("wiki")
        self.start()
        self.lease(1)
        self.assertNotIn("represented_user", self.call("run_context", run_id=self.run_id))
        self.queue("release", lease_token=self.lease_token)
        self.project["represented_user"] = {"id": "editor"}
        self.start()
        self.lease()
        self.assertNotIn("represented_user", self.call("run_context", run_id=self.run_id))

    def test_legacy_project_keeps_its_context_and_can_configure_a_user(self):
        self.project.pop("wiki")
        self.project["represented_user"] = {"id": "writer"}
        self.start()
        self.lease(1)
        self.assertEqual(self.call("run_context", run_id=self.run_id)["represented_user"], {"id": "writer"})
        self.assertEqual(self.call("project_context")["knowledge"], "legacy")
        self.assertNotIn("wiki", self.call("run_context", run_id=self.run_id))
        for bad in ([], {}, {"id": " "}, {"id": "a", "other": "b"}, {"id": 1}, {"id": "a", "name": None}):
            self.project["represented_user"] = bad
            with self.subTest(user=bad), self.assertRaises(ValueError):
                self.start()

    def test_edition_and_evidence_are_independent_of_domain(self):
        self.lease(1)
        action = dict(kind="create", ref="proof", title="Review", body="Review pages",
                      sources=["m1"], delivery_period="第 12 期", knowledge_ids=["read"],
                      wiki_refs=["read", "layout"], basis="按页码逐项验收")
        (made,) = self.submit(action)
        self.assertEqual(made["wiki_refs"], action["wiki_refs"])
        self.assertEqual(made["basis"], action["basis"])
        self.lease(2)
        def matches(**filters):
            return [x["id"] for x in self.call("task_candidates", **filters)["tasks"]]
        self.assertEqual(matches(node_id="layout"), [])
        self.assertEqual(matches(node_id="read", delivery_period="第 12 期"), [made["task_id"]])
        self.assertEqual(matches(delivery_period="第 13 期"), [])
        self.assertEqual(self.search(library="atlas", node_id="layout")["tasks"], [])
        task = self.store.snapshot("p")["tasks"][0]
        self.assertEqual([n["id"] for n in task["knowledge_nodes"]], ["read"])
        self.assertEqual(task["delivery_periods"], ["第 12 期"])
        with self.assertRaises(Problem):
            self.app.api("GET", ["projects", "p", "runs", self.run_id, "wiki", "read", "oops"],
                         dict(role="human", projects=["p"]), {})

    def test_claim_pins_the_publication_not_an_earlier_enqueue(self):
        self.run_id = self.store.ingest(self.inputs[0], ["p"])["run_id"]
        self.assertFalse(self.store.snapshot("p")["tasks"])
        data = release()
        data["version"] = data["published"] = 2
        for doc in data["pages"]:
            doc["version"] = 2
        self.path.write_text(packed(data), encoding="utf-8")
        self.project["wiki"]["version"] = 2
        self.start()
        self.lease()
        self.assertEqual(self.call("project_context")["wiki"]["version"], 2)
        self.assertFalse(self.store.snapshot("p")["tasks"])
