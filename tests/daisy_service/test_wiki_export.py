"""The exporter only follows immutable, published pages and never replaces an archive."""

import json
import tempfile
import unittest
from pathlib import Path

from acceptance.knowledge_fixture import release
from daisy_v2.export_wiki import NoRedirect, client, published_snapshot, save


class WikiExportTests(unittest.TestCase):
    def test_one_pointer_read_then_only_pinned_documents(self):
        data = release()
        calls = []

        def call(name, **args):
            self.assertEqual(args["library"], "atlas")
            calls.append(name)
            if name == "wiki_overview":
                self.assertEqual(args["version"], "published")
                return dict(data, pages=[d["page"] for d in data["pages"]])
            self.assertEqual(name, "wiki_read")
            self.assertEqual(args["version"], 1)
            return next(
                doc for doc in data["pages"] if doc["page"]["id"] == args["page"]
            )

        actual = published_snapshot(call, "atlas", 1)
        self.assertEqual(actual, data)
        self.assertEqual(calls.count("wiki_overview"), 1)
        self.assertEqual(calls.count("wiki_read"), len(data["pages"]))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "frozen.json"
            save(actual, path)
            with self.assertRaises(FileExistsError):
                save({}, path)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), data)

    def test_reject_wrong_release_and_disagreeing_page(self):
        with self.assertRaises(ValueError):
            published_snapshot(lambda *a, **kw: release(), "atlas", 2)
        data = release()

        def mixed(name, **args):
            if name == "wiki_overview":
                return dict(data, pages=[data["pages"][0]["page"]])
            return data["pages"][1]

        with self.assertRaises(ValueError):
            published_snapshot(mixed, "atlas", 1)

    def test_no_forwarding_credentials(self):
        for endpoint in (
            "http://example.invalid/mcp",
            "https://user@example.invalid/mcp",
            "https://example.invalid/mcp?q=s",
        ):
            with self.assertRaises(ValueError):
                client(endpoint, "example")
        with self.assertRaises(ValueError):
            NoRedirect().redirect_request()
