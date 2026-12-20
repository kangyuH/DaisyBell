"""Run the synthetic examples without a network provider."""

from pathlib import Path
import tempfile
import unittest

from acceptance.wiki_cases import scenarios
from acceptance.wiki_example import example
from acceptance.wiki_replay import freeze, isolated, seal, skills
from daisy_v2.store import packed


class ReplayTest(unittest.TestCase):
    def test_sole_differences_and_bounds(self):
        versions = skills()
        extra = Path(__file__).resolve().parents[2] / "acceptance" / "periodic.md"
        self.assertEqual(versions["B"], versions["A"] + b"\n" + extra.read_bytes())
        cases = scenarios()
        self.assertEqual(cases["S02a"]["batches"][0], cases["S02b"]["batches"][0])
        self.assertEqual(cases["S02a"]["wiki"], cases["S02b"]["wiki"])
        self.assertNotEqual(cases["S02a"]["represented_user"], cases["S02b"]["represented_user"])
        self.assertEqual(packed(cases["S08a"]).replace("上月", "当月"), packed(cases["S08b"]))
        counts = [len(case["batches"]) for k, case in cases.items() if k != "check"]
        self.assertEqual((len(counts), sum(counts[:5]), sum(counts[5:])), (12, 9, 14))

    def test_frozen_manifest_rejects_drift(self):
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "pairs"
            folder.mkdir()
            config = root / "registry.json"
            config.write_text(packed(dict(default="test", entries=dict(test=[sys.executable]))))
            config.chmod(0o600)
            cases = scenarios()
            pin = freeze(folder, config, cases)
            self.assertEqual(freeze(folder, config, cases), pin)
            cases["S01"]["represented_user"]["id"] = "different"
            with self.assertRaisesRegex(ValueError, "frozen inputs"):
                freeze(folder, config, cases)

    def test_visible_cut_preserves_mentions_and_replies_without_injecting_trigger(self):
        case = scenarios()["S02a"]
        with tempfile.TemporaryDirectory() as tmp, isolated(case, Path(tmp), skills()["A"]) as (http, _):
            store = http.app.store
            seal(store, "folio", case["batches"][0])
            first = store.snapshot("folio")
            self.assertEqual(first["tasks"], [])
            self.assertEqual([m["mentions"] for m in first["messages"]], [["甲", "乙"]])
            seal(store, "folio", case["batches"][1])
            second = store.snapshot("folio")
            self.assertEqual(second["batches"][1]["predecessor"], first["batches"][0]["id"])
            self.assertEqual(second["messages"][1]["reply_to"], "m1")
            self.assertEqual(second["messages"][1]["mentions"], [])
            self.assertEqual(second["messages"][1]["sender"], "乙")
            self.assertEqual([m["message_id"] for m in second["members"]], ["m1", "m2"])

    def test_context_bounded_as_unrelated_material_grows(self):
        def measure(n):
            with tempfile.TemporaryDirectory() as tmp:
                return example(Path(tmp), n, n)

        small, large = measure(40), measure(400)
        self.assertGreater(large["all_knowledge_and_tasks_bytes"], 8 * small["all_knowledge_and_tasks_bytes"])
        # Both reads are past the first page. Allow offsets, IDs and float timestamp jitter.
        self.assertLessEqual(large["read_bytes"], small["read_bytes"] + 256)
        self.assertLess(large["read_bytes"], large["all_knowledge_and_tasks_bytes"] // 10)
