"""No production files. Exercise valid and incomplete conversion paths."""

import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path

from acceptance.wiki_fixture import BLUE, RED, Fixture
from daisy_wiki.content import Problem
from daisy_wiki.migrate import convert, verify_round_trip
from daisy_wiki.store import Identity, Store


class ConversionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        fixture = Fixture(self.root)
        fixture.first()
        fixture.publish(1)
        fixture.request("writer", "comment", page="proof", revision=1, quote="按页检查", body="核对顺序")
        fixture.request(
            "editor",
            "save",
            base=1,
            note="添加封面",
            pages=[dict(id="proof", revision=1, body="从封面开始按页检查。")],
        )
        self.report = convert(self.root / "private", self.root / "legacy", "p", "atlas", reverse=True)
        self.source = self.root / "legacy" / "standalone"
        self.target = self.root / "new"

    def convert(self):
        return convert(self.source, self.target, "p", "atlas")

    def test_reverse_keeps_draft_media_and_warns_about_legacy_readers(self):
        workspace = self.root / "private"
        store = Store(workspace, "p", "atlas", "Atlas")
        with store.session(Identity("writer", "editor"), True) as session:
            session.save(
                2,
                [dict(id="proof", revision=2, body="![draft](assets/blue.png)")],
                "Draft image",
                images={"assets/blue.png": BLUE},
            )
        back = self.root / "return"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "daisy_wiki.migrate",
                "--source",
                str(workspace),
                "--output",
                str(back),
                "--project",
                "p",
                "--library",
                "atlas",
                "--reverse",
            ],
            check=True,
            text=True,
            capture_output=True,
        )
        self.assertEqual(json.loads(result.stdout)["media"], 2)
        self.assertIn("DaisyWiki 0.1.1", result.stderr)
        self.assertEqual(convert(back / "standalone", self.target, "p", "atlas")["media"], 2)
        restored = Store(self.target / "workspace", "p", "atlas", "Atlas")
        with restored.session(Identity("check", "editor")) as session:
            for version, image, hidden in [(1, "red", "blue"), ("draft", "blue", "red")]:
                with zipfile.ZipFile(io.BytesIO(session.export(version))) as archive:
                    self.assertCountEqual(archive.namelist(), ["book.md", "proof.md", f"assets/{image}.png"])
                with self.assertRaises(Problem) as error:
                    session.image(version, f"assets/{hidden}.png")
                self.assertEqual(error.exception.status, 404)

    def test_private_rehearsal_keeps_only_counts_on_success_and_no_copies_on_failure(self):
        scratch = self.root / "scratch"
        scratch.mkdir()
        summary = verify_round_trip(self.source, scratch, "p", "atlas")
        self.assertEqual(summary, dict(self.report, round_trip=True))
        self.assertEqual(list(scratch.iterdir()), [])
        next((self.source / "objects").glob("*.img")).write_bytes(b"incomplete")
        with self.assertRaises(Problem):
            verify_round_trip(self.source, scratch, "p", "atlas")
        self.assertEqual(list(scratch.iterdir()), [])

    def test_standalone_restore_preserves_draft_published_pages_image_and_anchor(self):
        self.assertEqual(self.report, self.convert())
        store = Store(self.target / "workspace", "p", "atlas", "Atlas")
        with store.session(Identity("checker", "editor")) as view:
            self.assertEqual((view.head, view.published), (2, 1))
            self.assertEqual(view.read("proof", "draft")["body"], "从封面开始按页检查。")
            (thread,) = view.comments()["items"]
            self.assertEqual(thread["anchor_revision"], 1)
            self.assertEqual(thread["start"], 5)
            self.assertFalse(thread["resolved"])
            self.assertEqual(view.read("proof", 1)["page"]["aliases"], ["校对"])
            self.assertEqual(view.overview()["releases"][0]["eligible"], 0)
            import base64

            self.assertEqual(view.image(1, "assets/red.png"), base64.b64decode(RED))
            with self.assertRaises(Problem):
                view.image("draft", "assets/red.png")
        with self.assertRaises(FileExistsError):
            self.convert()

    def test_conversion_never_follows_a_link_or_writes_under_the_source(self):
        with self.assertRaises(Problem):
            convert(self.source, self.source / "nested", "p", "atlas")
        self.assertFalse((self.source / "nested").exists())
        alias = self.root / "linked"
        alias.symlink_to(self.source, target_is_directory=True)
        with self.assertRaises(Problem):
            convert(alias, self.target, "p", "atlas")
        self.assertFalse(self.target.exists())

    def test_missing_objects_block_selection_and_leave_source_untouched(self):
        path = self.source / "library.sqlite"
        expected = path.read_bytes()
        next((self.source / "objects").glob("*.img")).unlink()
        with self.assertRaises(Problem):
            self.convert()
        self.assertFalse((self.target / "workspace").exists())
        self.assertEqual(expected, path.read_bytes())

    def test_invalid_discussion_does_not_become_a_current_anchor(self):
        with closing(sqlite3.connect(self.source / "library.sqlite")) as db, db:
            data = json.loads(db.execute("SELECT anchor FROM discussion").fetchone()[0])
            db.execute("UPDATE discussion SET anchor=?", (json.dumps(dict(data, start=1)),))
        with self.assertRaises(Problem):
            self.convert()
        self.assertFalse((self.target / "workspace").exists())

    def test_incomplete_database_or_output_in_source_rejected(self):
        with self.assertRaises(Problem):
            convert(self.source, self.source / "sub", "p", "atlas")
        (self.source / "library.sqlite-wal").touch()
        with self.assertRaises(Problem):
            self.convert()
        self.assertFalse((self.target / "workspace").exists())
