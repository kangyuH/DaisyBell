"""Private Git objects. The SQLite ledger selects commits, never a moving ref."""

import hashlib
import os
import re
import subprocess
from pathlib import Path

from .content import IMAGE, Problem, check, key

OID = re.compile(r"[0-9a-f]{40}")
ADDRESS = "wiki@daisy.invalid"


class History:
    def __init__(self, root, *, create):
        self.path = Path(root) / "content.git"
        # Never inherit a caller's repo, config, hooks, credentials or author.
        self.env = {
            "PATH": os.defpath,
            "HOME": str(root),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_AUTHOR_NAME": "Daisy Wiki",
            "GIT_AUTHOR_EMAIL": ADDRESS,
            "GIT_COMMITTER_NAME": "Daisy Wiki",
            "GIT_COMMITTER_EMAIL": ADDRESS,
        }
        if create:
            self.path.mkdir(mode=0o700)
            self.git("init", "--bare", "--quiet", "--template=", "--initial-branch=draft")
        check(
            not self.path.is_symlink() and self.git("rev-parse", "--is-bare-repository") == "true",
            "知识库历史不可用",
            503,
        )

    def git(self, *args, data=b"", raw=False):
        try:
            p = subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0", *args],
                cwd=self.path,
                input=data,
                env=self.env,
                timeout=20,
                check=True,
                capture_output=True,
            )
        except (OSError, subprocess.SubprocessError):
            raise Problem("知识库历史不可用，请检查 Git 与备份", 503) from None
        return p.stdout if raw else p.stdout.decode("ascii").strip()

    def blob(self, data):
        return self.git("hash-object", "-w", "--stdin", data=data)

    def read(self, oid, expected):
        check(OID.fullmatch(oid), "版本对象无效", 503)
        data = self.git("cat-file", "blob", oid, raw=True)
        check(hashlib.sha256(data).hexdigest() == expected, "内容校验失败", 503)
        return data

    def blobs(self, files):
        # Limit captured subprocess output even if many large images are linked.
        from itertools import islice

        entries = iter(files.items())
        while batch := dict(islice(entries, 8)):
            yield from self._blobs(batch)

    def _blobs(self, files):
        from io import BytesIO

        ids = [row["blob"] for row in files.values()]
        check(all(OID.fullmatch(oid) for oid in ids), "版本对象无效", 503)
        stream = BytesIO(
            self.git("cat-file", "--batch", data="".join(oid + "\n" for oid in ids).encode(), raw=True)
        )
        for path, row in files.items():
            header = stream.readline().decode("ascii").split()
            check(len(header) == 3 and header[:2] == [row["blob"], "blob"], "文件不可用", 503)
            data = stream.read(int(header[2]))
            check(
                stream.read(1) == b"\n" and hashlib.sha256(data).hexdigest() == row["sha256"],
                "文件校验失败",
                503,
            )
            yield path, data

    def _tree(self, entries):
        return self.git("mktree", data="".join(entries).encode("ascii"))

    def retain_import(self, blobs):
        """Keep even unreferenced standalone media reachable for a reverse conversion."""
        if blobs:
            oid = self._tree([f"100644 blob {blob}\t{blob}\n" for blob in sorted(set(blobs))])
            self.git("update-ref", "refs/wiki/import/media", oid)

    def save(self, seq, parent, pages, images):
        lines = [f"100644 blob {oid}\t{key(page)}.md\n" for page, oid in pages.items()]
        if images:
            assets = []
            for path, oid in images.items():
                check(IMAGE.fullmatch(path), "图片路径无效")
                assets.append(f"100644 blob {oid}\t{path[7:]}\n")
            lines.append(f"040000 tree {self._tree(assets)}\tassets\n")
        tree = self._tree(lines)
        parents = ["-p", parent] if parent else []
        commit = self.git("commit-tree", tree, *parents, "-m", f"Save revision {seq}")
        # Protect the commit before the SQL transaction can expose it. A crash
        # may leave an unselected ref, never an edition pointing at a later save.
        self.git("update-ref", f"refs/wiki/saves/{commit}", commit)
        return commit, tree

    def verify(self, commit, tree, expected):
        check(OID.fullmatch(commit) and OID.fullmatch(tree), "版本标识无效", 503)
        ref = f"refs/wiki/saves/{commit}"
        check(
            self.git("rev-parse", "--verify", ref) == commit
            and self.git("rev-parse", "--verify", commit + "^{tree}") == tree,
            "版本历史不一致",
            503,
        )
        files = {}
        for entry in self.git("ls-tree", "-r", tree).splitlines():
            mode, kind, oid, name = entry.split(maxsplit=3)
            check((mode, kind) == ("100644", "blob"), "不支持的 Git 文件类型", 503)
            files[name] = oid
        check(files == expected, "目录与内容树不一致", 503)
