"""Synthetic project for exercising the knowledge and ledger interfaces."""

PROJECT = "atlas"
BINDING = {"identity": "inbox", "chat_id": "studio", "mentions": ["desk"]}

# Each row starts one new batch. The last column is a reply target, if any.
HISTORY = [
    ("may", "五月图册单独交付，月底提交印刷版 PDF 供签收。", None),
    (
        "may",
        "五月图册的文字识别漏了页码，请补齐并逐页核对。另做一套可复用的 OCR 回归集，交付样本和预期结果。",
        None,
    ),
    ("may", "页码已核对一半。", 2),
    ("may", "排版可以借鉴 OCR 的做法，仅供参考。", None),
    ("june", "六月图册单独交付，月底提交印刷版 PDF 供签收。", None),
    ("june", "六月图册也要做文字识别页码修复，请补齐并给出逐页核对清单。", 5),
    ("verification", "五月图册页码已全部核完，复核清单已交。", None),
    ("may", "那个也一样吧？", 2),
    ("chat", "青线现在怎么样了？", None),
]

PAGES = [
    (
        "atlas",
        "图册交付",
        [],
        "图册按月份分别验收，以交付月份为准。可复用工具和基准可单独验收。",
    ),
    (
        "read",
        "OCR",
        ["文字识别", "识字"],
        "图中文字及页码提取，包括漏识别修复和回归验证。",
    ),
    ("layout", "版式", ["排版"], "字号、栏宽与对齐，不含图片中的字符提取。"),
]
# Extra unrelated material is deliberate to measure context volume.
PAGES.extend(
    (f"paper-{i}", f"纸样 {i}", [], f"样本 {i} 的材质、耐折性和装订标准。" * 24)
    for i in range(32)
)


def release():
    pages = []
    for key, title, aliases, body in PAGES:
        node = dict(
            id=key,
            title=title,
            aliases=aliases,
            parent=None if key == "atlas" else "atlas",
            revision=1,
            refs=[],
        )
        pages.append(dict(page=node, body=body, version=1))
    return dict(library=PROJECT, version=1, published=1, pages=pages)


def messages():
    for i, (topic, text, reply) in enumerate(HISTORY, 1):
        yield dict(
            BINDING,
            message_id=f"m{i}",
            text=text,
            sender="author",
            platform_ts=str(1780300800000 + i * 10000),
            topic_id=topic,
            reply_to=f"m{reply}" if reply else None,
        )
