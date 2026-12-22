"""A frozen whole-library review. Reviewers never inherit editor credentials."""

import base64
import json
import time
import uuid

from .content import IMAGE, check, key, label, standalone_text
from .release import canonical, fingerprint, freeze

REVIEW_SCHEMA = """
CREATE TABLE reviews(
 lib TEXT, ticket TEXT, seq INTEGER, actor TEXT, reviewer TEXT, cycle INTEGER,
 attempt INTEGER, scope TEXT, evidence TEXT, digest TEXT, stage TEXT, at INTEGER,
 scope_note TEXT, reading TEXT, verdict TEXT, receipt TEXT, replaced TEXT, manifest TEXT NOT NULL,
 PRIMARY KEY(lib,ticket));
CREATE TABLE review_reads(
 lib TEXT, ticket TEXT, part TEXT, PRIMARY KEY(lib,ticket,part));
CREATE TABLE feedback(
 lib TEXT, ticket TEXT, actor TEXT, ref TEXT, at INTEGER,
 PRIMARY KEY(lib,ticket), UNIQUE(lib,ref));
CREATE TABLE approvals(
 lib TEXT, ticket TEXT, actor TEXT, eligible INTEGER, at INTEGER,
 PRIMARY KEY(lib,ticket));
CREATE TABLE requests(
 lib TEXT, actor TEXT, operation TEXT, nonce TEXT, digest TEXT, response TEXT,
 PRIMARY KEY(lib,actor,operation,nonce));
"""


def message(value):
    check(
        isinstance(value, str) and 0 < len(value.strip()) <= 32000 and "\0" not in value,
        "请提供审阅材料或核验意见",
    )
    return value.strip()


def envelope(manifest, scope, evidence):
    return fingerprint(dict(manifest=manifest, scope=scope, evidence=evidence))


class Review:
    def _last(self):
        return self.sql("SELECT * FROM reviews WHERE lib=? ORDER BY rowid DESC LIMIT 1").fetchone()

    def _pending(self, ticket, *stages):
        row = self._last()
        check(
            row and row["ticket"] == key(ticket) and row["stage"] in stages and self.head == row["seq"],
            "送审编号、版本或阶段已变化",
            409,
        )
        return row

    def _cycle(self):
        last = self._last()
        if not last:
            return 1, 0
        if self.sql("SELECT ref FROM feedback WHERE lib=? AND ticket=?", last["ticket"]).fetchone():
            return last["cycle"] + 1, 0
        return last["cycle"], last["attempt"] - 1 + (last["stage"] in ("REVISE", "STOP"))

    def review_status(self):
        last = self._last()
        cycle, disputes = self._cycle()
        result = dict(stage="DRAFT", cycle=cycle, disputes=disputes)
        if last:
            result.update(
                {
                    k: last[k]
                    for k in (
                        "ticket",
                        "actor",
                        "reviewer",
                        "digest",
                        "receipt",
                        "verdict",
                        "seq",
                        "evidence",
                        "scope",
                    )
                }
            )
            result["can_feedback"] = cycle == last["cycle"] and last["stage"] in (
                "STOP",
                "READY",
                "REVISE",
                "APPROVED",
                "PUBLISHED",
            )
            if last["seq"] == self.head and cycle == last["cycle"]:
                result["stage"] = last["stage"]
                result["replaced"] = bool(last["replaced"])
                # Expose independent observations to the editor only after a verdict.
                if last["verdict"]:
                    result.update(scope_note=last["scope_note"], reading=last["reading"])
                approval = self.sql(
                    "SELECT actor,eligible,at FROM approvals WHERE lib=? AND ticket=?", last["ticket"]
                ).fetchone()
                if approval:
                    result["approval"] = dict(approval)
        return result

    def check_editable(self):
        stage = self.review_status()["stage"]
        check(stage not in ("SCOPE", "READ", "FULL", "DECIDE"), "请先完成在审稿的裁决", 409)
        check(stage != "STOP", "分歧已达上限，需人工反馈", 409)

    def _clear(self):
        check(self.head > self.published, "没有待发布的草稿", 409)
        report = self.review()
        check(not report["missing"], "请先修复断链或歧义链接", 409)
        check(not report["redirected"], "已有链接改指其他页面，请改用明确的页面编号", 409)
        check(
            not self.sql("SELECT 1 FROM threads WHERE lib=? AND resolved=0").fetchone(),
            "请先处理未结批注",
            409,
        )

    def _independent(self, reviewer):
        label(reviewer)
        check(
            self.who.name != reviewer
            and not self.sql(
                "SELECT 1 FROM changes WHERE lib=? AND seq>? AND actor=?", self.published, reviewer
            ).fetchone(),
            "编辑不能兼任本稿审阅者",
            403,
        )

    def submit(self, base, reviewer, scope, evidence):
        self.who.require("editor")
        self._check_base(base)
        self.check_editable()
        self._clear()
        self._independent(reviewer)
        scope, evidence = label(scope, 800), message(evidence)
        manifest, data = freeze(self, base)
        cycle, disputes = self._cycle()
        ticket = f"R{disputes + 1}-{uuid.uuid4().hex}"
        last = self._last()
        same = last and last["cycle"] == cycle
        check(not same or last["reviewer"] == reviewer, "同一周期应续接原审阅者", 409)
        check(not last or last["seq"] != base, "请先根据反馈修订稿件", 409)
        layered = any(doc["page"]["parent"] for doc in data["pages"])
        stage = "SCOPE" if layered and not same else "FULL"
        self.sql(
            """INSERT INTO reviews(lib,ticket,seq,actor,reviewer,cycle,attempt,scope,evidence,
                   digest,stage,at,manifest) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ticket,
            base,
            self.who.name,
            reviewer,
            cycle,
            disputes + 1,
            scope,
            evidence,
            envelope(manifest, scope, evidence),
            stage,
            int(time.time()),
            canonical(manifest),
        )
        return self.review_status()

    def replace(self, ticket, reviewer):
        self.who.require("editor")
        row = self._pending(ticket, "SCOPE", "READ", "FULL")
        self._independent(reviewer)
        check(
            row["actor"] == self.who.name and not row["replaced"] and reviewer != row["reviewer"],
            "仅送审人可更换一次未裁决的审阅者",
            409,
        )
        stage = "SCOPE" if any(p["parent"] for p in self._pages(self.head).values()) else "FULL"
        new = f"R{row['attempt']}-{uuid.uuid4().hex}"
        self.db.execute(
            """UPDATE reviews SET ticket=?,reviewer=?,stage=?,scope_note=NULL,reading=NULL,
                         replaced=? WHERE lib=? AND ticket=?""",
            (new, reviewer, stage, canonical([ticket, row["reviewer"]]), self.lib, ticket),
        )
        return self.review_status()

    def inbox(self):
        self.who.require("reviewer")
        rows = self.sql(
            """SELECT ticket,stage,seq FROM reviews WHERE lib=? AND reviewer=?
                         AND stage IN ('SCOPE','READ','FULL')""",
            self.who.name,
        )
        return dict(items=[dict(row) for row in rows])

    def _assigned(self, ticket):
        self.who.require("reviewer")
        check(any(t["ticket"] == ticket for t in self.inbox()["items"]), "没有获派此在审稿", 403)
        return self._pending(ticket, "SCOPE", "READ", "FULL")

    def _verify(self, row):
        manifest, data = freeze(self, self.head)
        check(
            row["manifest"] == canonical(manifest)
            and envelope(manifest, row["scope"], row["evidence"]) == row["digest"],
            "送审材料已变化，回执失效",
            409,
        )
        return manifest, data

    def _read(self, ticket, part):
        self.sql("INSERT OR IGNORE INTO review_reads VALUES(?,?,?)", ticket, part)

    def packet(self, ticket, page=None, path=None):
        row = self._assigned(ticket)
        stage = row["stage"]
        result = dict(ticket=ticket, stage=stage, digest=row["digest"], scope=row["scope"])
        if path is not None or page is not None:
            check(stage == "FULL", "本阶段不开放全文或附件", 403)
            check(path is None or page is None, "请逐项读取材料")
            # Verify the requested bytes against the frozen manifest. A full
            # tree recheck is mandatory before accepting each stage or verdict.
            manifest = json.loads(row["manifest"])
            check(envelope(manifest, row["scope"], row["evidence"]) == row["digest"], "送审清单已变化", 409)
            if path is not None:
                check(
                    isinstance(path, str) and IMAGE.fullmatch(path) and path in manifest["files"],
                    "送审范围内无该图",
                    404,
                )
                media = self.one("SELECT blob FROM media WHERE lib=? AND path=?", path)
                data = self.store.git.read(media["blob"], manifest["files"][path])
                self._read(ticket, path)
                return dict(result, path=path, data=base64.b64encode(data).decode())
            check(key(page) in manifest["pages"], "送审范围内无该页", 404)
            meta = manifest["pages"][page]
            rev = self._row(page, meta["revision"])
            check(rev["sha256"] == manifest["files"][page + ".md"], "送审页面已变化", 409)
            doc = dict(page=meta, body=self._body(rev), version=manifest["version"])
            self._read(ticket, page + ".md")
            return dict(result, document=doc)
        manifest, data = self._verify(row)
        docs = data["pages"]
        if stage != "FULL":
            parents = {d["page"]["parent"] for d in docs}
            check(page is None, "本阶段不开放全文", 403)
            # No child titles, targets, raw sources, links or editor discussion.
            result["topics"] = [
                dict(
                    title=d["page"]["title"],
                    **({"text": standalone_text(d["body"])} if stage == "READ" else {}),
                )
                for d in docs
                if d["page"]["id"] in parents
            ]
            self._read(ticket, stage)
            return result
        self._read(ticket, stage)
        previous = self.sql(
            """SELECT ticket,scope_note,reading,receipt FROM reviews
                             WHERE lib=? AND cycle=? AND receipt IS NOT NULL ORDER BY rowid""",
            row["cycle"],
        )
        return dict(
            result,
            evidence=row["evidence"],
            manifest=manifest,
            pages=[doc["page"] for doc in docs],
            previous=[dict(r) for r in previous],
        )

    def respond(self, ticket, digest, stage, receipt):
        row = self._assigned(ticket)
        check(row["digest"] == digest and row["stage"] == stage, "回执版本或阶段不符", 409)
        manifest, _ = self._verify(row)
        read = {r[0] for r in self.sql("SELECT part FROM review_reads WHERE lib=? AND ticket=?", ticket)}
        check(
            stage in read and (stage != "FULL" or manifest["files"].keys() <= read),
            "本阶段的送审材料尚未读全",
            409,
        )
        text = message(receipt)
        if stage == "FULL":
            header, _, content = text.partition("\n")
            check(
                header in (f"WIKI {ticket} PASS", f"WIKI {ticket} REVISE") and content.strip(),
                "请回传带完整编号的裁决及核验依据",
            )
            verdict = header.split()[-1]
            # REVISE is already a disagreement. PASS requires the editor's explicit answer.
            step = "DECIDE" if verdict == "PASS" else self._disagree(row)
            self.db.execute(
                "UPDATE reviews SET stage=?,verdict=?,receipt=? WHERE lib=? AND ticket=?",
                (step, verdict, text, self.lib, ticket),
            )
        else:
            header, _, content = text.partition("\n")
            check(header == f"WIKI {ticket} {stage}" and content.strip(), "请返回带本轮编号的阶段意见")
            field, step = ("scope_note", "READ") if stage == "SCOPE" else ("reading", "FULL")
            self.db.execute(
                f"UPDATE reviews SET stage=?,{field}=? WHERE lib=? AND ticket=?",
                (step, text, self.lib, ticket),
            )
        return dict(ticket=ticket, stage=step)

    @staticmethod
    def _disagree(row):
        return "STOP" if row["attempt"] == 3 else "REVISE"

    def _advance(self, ticket, stage):
        self.db.execute("UPDATE reviews SET stage=? WHERE lib=? AND ticket=?", (stage, self.lib, ticket))
        return self.review_status()

    def decide(self, ticket, digest, agree):
        self.who.require("editor")
        row = self._pending(ticket, "DECIDE")
        check(row["actor"] == self.who.name, "仅送审人能确认", 403)
        check(type(agree) is bool and digest == row["digest"], "请确认本次审阅结果")
        return self._advance(ticket, "READY" if agree else self._disagree(row))

    def feedback(self, ticket, ref):
        self.who.require("publisher")
        last = self._last()
        check(
            last
            and last["ticket"] == key(ticket)
            and last["stage"] in ("STOP", "READY", "REVISE", "APPROVED", "PUBLISHED"),
            "反馈须指向上一轮已完成的裁决",
            409,
        )
        ref = label(ref, 240)
        check(
            not self.sql(
                "SELECT 1 FROM feedback WHERE lib=? AND (ticket=? OR ref=?)", ticket, ref
            ).fetchone(),
            "已记录此反馈或已重开周期",
            409,
        )
        self.sql("INSERT INTO feedback VALUES(?,?,?,?,?)", ticket, self.who.name, ref, int(time.time()))
        return self.review_status()

    def approve(self, ticket, digest, eligible):
        self.who.require("publisher")
        row = self._pending(ticket, "READY")
        check(
            type(eligible) is bool and digest == row["digest"] and row["cycle"] == self._cycle()[0],
            "请确认审定版本和项目采用范围",
            409,
        )
        self._clear()
        self._verify(row)
        self.sql(
            "INSERT INTO approvals VALUES(?,?,?,?,?)", ticket, self.who.name, int(eligible), int(time.time())
        )
        return self._advance(ticket, "APPROVED")

    def publish(self, ticket, digest, note):
        self.who.require("publisher")
        row = self._pending(ticket, "APPROVED")
        check(digest == row["digest"] and row["cycle"] == self._cycle()[0], "审定版本已更改", 409)
        self._clear()
        approval = self.one("SELECT * FROM approvals WHERE lib=? AND ticket=?", ticket)
        manifest, _ = self._verify(row)
        snapshot = fingerprint(manifest)
        self.sql(
            "INSERT INTO releases VALUES(?,?,?,?,?,?,?,?,?)",
            self.head,
            self.who.name,
            int(time.time()),
            label(note, 320),
            ticket,
            canonical(manifest),
            snapshot,
            approval["eligible"],
        )
        self._advance(ticket, "PUBLISHED")
        return dict(version=self.head, snapshot=snapshot, eligible=bool(approval["eligible"]))
