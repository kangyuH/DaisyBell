"""Round-trip a synthetic backup with a trusted pinned DaisyWiki checkout."""

import argparse
import base64
import hashlib
import io
import json
import sys
import tempfile
import zipfile
from pathlib import Path

from acceptance.wiki_fixture import BLUE, PAGES, RED
from daisy_wiki.release import freeze
from daisy_wiki.migrate import convert, verify_round_trip
from daisy_wiki.store import Identity, Store


def check_images(store, *, added_draft_image=False):
    """Test the intended rollback reader, including the files a reader must not see."""
    from wiki.content import Problem
    from wiki.store import Identity as User

    samples = {
        "assets/red.png": base64.b64decode(RED),
        "assets/blue.png": base64.b64decode(BLUE),
        "assets/unused.png": base64.b64decode(BLUE),
    }
    if not added_draft_image:
        del samples["assets/blue.png"]
    with store.connect() as db:
        rows = db.execute("SELECT path,blob FROM media WHERE lib='atlas'")
        assert {path: store.load(blob, ".img") for path, blob in rows} == samples

    for version, visible in [
        (1, {"assets/red.png"}),
        (3, set()),
        ("published", set()),
        ("draft", {"assets/blue.png"} if added_draft_image else set()),
    ]:
        role = "editor" if version == "draft" else "reader"
        with store.session(User("offline", role, ("atlas",)), "atlas") as session:
            with zipfile.ZipFile(io.BytesIO(session.export(version))) as archive:
                media = [name for name in archive.namelist() if name.startswith("assets/")]
                assert sorted(media) == sorted(visible), "Rollback reader exports images from other versions"
                for name in media:
                    assert archive.read(name) == samples[name]
            for path, data in samples.items():
                if path in visible:
                    assert session.image(version, path) == data
                    continue
                try:
                    session.image(version, path)
                except Problem as error:
                    assert error.status == 404
                else:
                    raise AssertionError("Rollback reader serves images from other versions")


def exercise(root, size=20):
    from wiki.store import Identity as LegacyUser
    from wiki.store import Store as Standalone

    old = root / "source"
    source = Standalone(old)
    admin = LegacyUser("admin", "admin", ("atlas",))
    extra = [
        dict(id=f"sample-{n}", parent="book", title=f"纸样 {n}", revision=0, body="图册的纸张示例。")
        for n in range(size - len(PAGES))
    ]
    source.create(
        "atlas",
        "图册",
        PAGES + extra,
        media={"assets/red.png": base64.b64decode(RED), "assets/unused.png": base64.b64decode(BLUE)},
        publish=True,
    )
    source.create(
        "neighbor", "邻库", [dict(id="book", title="孤立页", revision=0, body="不可导入")], publish=True
    )
    with source.session(admin, "atlas", True) as session:
        thread = session.comment("proof", 1, "按页检查", "按哪一页开始？")["thread"]
        session.save(
            1,
            [
                dict(
                    id="proof",
                    revision=1,
                    title="逐页复核",
                    aliases=["页码", "校对"],
                    body="先检查封面，再逐页核对。",
                )
            ],
            "更名",
        )
        session.reanchor(thread, 2, "检查封面")
        session.reply(thread, "从封面开始。")
        session.resolve(thread, True)
        session.save(
            2, [dict(id="proof", revision=2, body="先检查封面，再逐页核对。详见 [[book]]。")], "增加反链"
        )
        session.publish(3, "新规则")
        session.save(3, [dict(id="book", revision=1, body="按月签收。详见 [[proof]]。")], "尚未发布")
        session.comment("book", 4, "按月签收", "按自然月吗？")

    def published_text(session, version):
        overview = session.overview(version)
        assert version in {r["seq"] for r in overview["releases"]}
        pages = []
        for page in overview["pages"]:
            doc = session.read(page["id"], version)
            meta = {k: doc["page"][k] for k in ("id", "title", "aliases", "refs", "parent", "revision")}
            pages.append(dict(page=meta, body=doc["body"], version=version))
        return dict(library="atlas", version=version, published=version, pages=pages)

    def exports(instance):
        with instance.session(admin, "atlas") as session:
            return (
                [published_text(session, n) for n in (1, 3)],
                session.overview("draft"),
                session.comments(),
                session.history("proof"),
                session.diff("proof", 1, 3),
                session.image(1, "assets/red.png"),
            )

    expected = exports(source)

    def original():
        return {
            p.relative_to(old): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in old.rglob("*")
            if p.is_file()
        }

    before = original()
    report = convert(old, root / "import", "p", "atlas")
    assert verify_round_trip(old, root, "p", "atlas") == dict(report, round_trip=True)
    assert before == original()
    assert report == dict(changes=4, releases=2, revisions=size + 3, media=2, threads=2, discussion=5)
    workspace = root / "import" / "workspace"
    target = Store(workspace, "p", "atlas", "图册")
    with target.session(Identity("check", "editor")) as session:
        assert [freeze(session, n)[1] for n in (1, 3)] == expected[0]
        assert session.comments() == expected[2]
        assert session.history("proof") == expected[3]
        assert session.diff("proof", 1, 3) == expected[4]
        assert not any(r["eligible"] for r in session.overview()["releases"])
        assert session.overview("draft")["head"] == 4
    assert convert(workspace, root / "undo", "p", "atlas", reverse=True) == report
    restored = Standalone(root / "undo" / "standalone")
    assert exports(restored) == expected
    check_images(restored)
    with restored.connect() as db:
        assert db.execute("SELECT id FROM libraries").fetchall()[0][0] == "atlas"
        assert db.execute("SELECT count(*) FROM libraries").fetchone()[0] == 1
    with target.session(Identity("new-editor", "editor"), True) as session:
        text = "撤回迁移前补充的草稿。\n\n![演练样张](assets/blue.png)"
        session.save(
            4, [dict(id="proof", revision=3, body=text)], "新增修订", images={"assets/blue.png": BLUE}
        )
    convert(workspace, root / "after", "p", "atlas", reverse=True)
    after = Standalone(root / "after" / "standalone")
    check_images(after, added_draft_image=True)
    with after.session(admin, "atlas") as session:
        assert session.read("proof", "draft")["body"] == text
        assert session.published == 3 and session.head == 5
    assert before == original()
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--standalone", required=True, type=Path)
    parser.add_argument("--pages", type=int, default=20)
    args = parser.parse_args()
    if not __debug__:
        parser.error("enable Python assertions for rollback verification")
    if args.pages < 2 or not (args.standalone / "wiki/store.py").is_file():
        parser.error("supply a trusted standalone checkout and at least two pages")
    sys.path.insert(0, str(args.standalone.resolve()))
    with tempfile.TemporaryDirectory() as tmp:
        print(json.dumps(exercise(Path(tmp), args.pages), sort_keys=True))
