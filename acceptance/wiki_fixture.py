"""Fictional atlas project. Temporary, private, without real transport."""

import base64
import struct
import uuid
import zlib

from daisy_v2.server import Application
from daisy_wiki.protocol import MUTATIONS


def png(color, numeral):
    """A small proof card with a distinct page number and swatch in each edition."""

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    width, height = 288, 128
    rows = [bytearray(bytes((244, 244, 241)) * width) for _ in range(height)]

    def box(x, y, w, h, rgb):
        for row in rows[y : y + h]:
            row[x * 3 : (x + w) * 3] = bytes(rgb) * w

    ink = (70, 73, 78)
    box(18, 15, 76, 98, color)
    box(110, 25, 44, 5, ink)
    box(110, 38, 149, 2, ink)
    for n, length in enumerate([138, 116, 146, 106]):
        box(110, 56 + 9 * n, length, 3, (177, 178, 172))
    for n in range(5):
        box(110 + n * 14, 100, 10, 8, tuple(255 - (255 - c) * (n + 1) // 5 for c in color))
    for y, line in enumerate(numeral):
        for x, value in enumerate(line):
            if value == "1":
                box(41 + x * 10, 39 + y * 10, 10, 10, (255, 255, 255))
    pixels = b"".join(b"\0" + row for row in rows)
    data = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">2I5B", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(pixels))
        + chunk(b"IEND", b"")
    )
    return base64.b64encode(data).decode()


RED = png((171, 62, 39), ["010", "110", "010", "010", "111"])
BLUE = png((31, 91, 155), ["111", "001", "111", "100", "111"])
PAGES = [
    dict(id="book", revision=0, title="图册", body="按月签收图册。校对规则见 [[页码]]。"),
    dict(
        id="proof",
        revision=0,
        title="页码",
        parent="book",
        aliases=["校对"],
        body="按页检查。\n\n![示意图](assets/red.png)",
    ),
]


def config(root, *, dispatch=False):
    def identity(actor, *permissions, role="human"):
        return dict(
            actor=actor,
            role=role,
            projects=["p"],
            wiki_access=dict(p=dict(library="atlas", permissions=list(permissions))),
        )

    tokens = {
        "reader": identity("reader", "read"),
        "writer": identity("writer", "read", "edit"),
        "editor": identity("pen", "read", "edit", role="wiki_editor"),
        "reviewer": identity("eye", "review", role="wiki_reviewer"),
        "approver": identity("judge", "read", "approve"),
        "publisher": identity("press", "read", "publish"),
        "owner": identity("desk", "read", "adopt"),
        "operator": identity("operator", "read", "edit", "approve", "publish", "adopt", "export"),
        "project-only": dict(role="human", actor="observer", projects=["p"]),
        "developer": dict(role="developer", actor="dev", projects=["p"]),
    }
    workspace = dict(library="atlas", title="图册资料", directory=str(root / "private"))
    project = dict(
        title="图册项目",
        identity="example",
        chat_id="room",
        knowledge="original",
        wiki_workspace=workspace,
    )
    if dispatch:
        from .knowledge_fixture import BINDING
        workspace["dispatch"] = True
        del project["identity"], project["chat_id"]
        project.update(bindings=[dict(BINDING, represented_bot=dict(id="desk", name="Desk"))],
                       represented_user={"id": "writer"})
    return dict(db=str(root / "core.sqlite"), projects={"p": project}, tokens=tokens)


class Fixture:
    def __init__(self, root, *, dispatch=False):
        self.config = config(root, dispatch=dispatch)
        if dispatch:
            from .knowledge_fixture import messages
            self.inputs = iter(messages())
        self.app = Application(self.config)

    def request(self, token, name, **args):
        auth = self.app.auth(token)
        args.setdefault("library", "atlas")
        if name in MUTATIONS:
            args.setdefault("request_id", uuid.uuid4().hex)
        if auth["role"] == "human":
            return self.app.api("POST", ["projects", "p", "wiki", name], auth, args)
        args.setdefault("project", "p")
        return self.app.call(auth, token, "wiki_" + name, args)

    def first(self):
        return self.request(
            "editor", "save", base=0, note="初稿", pages=PAGES, images={"assets/red.png": RED}
        )

    def submit(self, base):
        result = self.request(
            "editor",
            "submit",
            base=base,
            reviewer="eye",
            scope="向新校对员解释图册的交付和检查",
            evidence="约定单第 2 条规定按月签收、逐页核对。",
        )
        return {k: result[k] for k in ("ticket", "digest")}

    def check(self, ticket, verdict="PASS"):
        result = self.request("reviewer", "packet", ticket=ticket["ticket"])
        for stage in ("SCOPE", "READ"):
            if result["stage"] == stage:
                self.request(
                    "reviewer",
                    "respond",
                    **ticket,
                    stage=stage,
                    receipt=f"WIKI {ticket['ticket']} {stage}\n图册交付和校对责任",
                )
                result = self.request("reviewer", "packet", ticket=ticket["ticket"])
        for p in result["pages"]:
            self.request("reviewer", "packet", ticket=ticket["ticket"], page=p["id"])
        for path in result["manifest"]["files"]:
            if path.startswith("assets/"):
                self.request("reviewer", "packet", ticket=ticket["ticket"], path=path)
        return self.request(
            "reviewer",
            "respond",
            **ticket,
            stage="FULL",
            receipt=f"WIKI {ticket['ticket']} {verdict}\n图册页和校对页对照约定单第 2 条。",
        )

    def publish(self, base, eligible=True):
        ticket = self.submit(base)
        self.check(ticket)
        self.request("editor", "decide", **ticket, agree=True)
        self.request("approver", "approve", **ticket, eligible=eligible)
        return self.request("publisher", "publish", **ticket, note="发布图册说明")

    def adopt(self, release, generation, **kw):
        return self.request(
            "owner",
            "adopt",
            generation=generation,
            version=release["version"],
            snapshot=release["snapshot"],
            **kw,
        )

    def enqueue(self):
        self.run_id = self.app.store.ingest(next(self.inputs), ["p"])["run_id"]
        return self.run_id

    def queue(self, name, **args):
        return self.app.store.queue("queue_" + name, dict(project="p", run_id=self.run_id, **args), "worker")

    def lease(self):
        claim = self.queue("claim", owner="worker", product="pi")
        self.session = claim["session_token"]
        self.lease_token = claim["lease_token"]
        self.batch = claim["batch_id"]
        return self.dispatch("batch_context", batch_id=self.batch)["messages"]

    def dispatch(self, name, **args):
        return self.app.call(self.app.auth(self.session), self.session, name, dict(project="p", **args))

    def task(self, message):
        action = dict(
            kind="create",
            ref="a",
            title="图册核验 " + message,
            body="逐页核验",
            sources=[message],
            knowledge_ids=["proof"],
            wiki_refs=["book", "proof"],
            basis="交付前逐页核对",
        )
        result = self.dispatch(
            "apply_decision",
            run_id=self.run_id,
            key="once",
            actions=[action],
            dispositions=[dict(message_id=message, actions=["a"])],
        )
        self.queue("finish", lease_token=self.lease_token)
        return result["receipt"]["actions"][0]["task_id"]
