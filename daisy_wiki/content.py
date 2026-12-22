"""Read and write portable pages. Raw HTML and remote media are never embedded."""

import hashlib
import re
from collections import defaultdict
from html.parser import HTMLParser
from urllib.parse import quote, unquote

import yaml
from markdown_it import MarkdownIt

KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
WIKILINK = re.compile(r"\[\[([^\n\[\]|]{1,384})(?:\|([^\n\[\]]{1,500}))?\]\]")
IMAGE = re.compile(r"assets/[a-zA-Z0-9_-]+\.(?:png|jpe?g|webp|gif)\Z", re.I)


class Problem(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def check(ok, message, status=400):
    if not ok:
        raise Problem(message, status)


def key(value):
    check(isinstance(value, str) and KEY.fullmatch(value), "标识须使用字母、数字、短横线或下划线")
    return value


def label(value, limit=180):
    check(
        isinstance(value, str) and 0 < len(value.strip()) <= limit and not re.search(r"[\x00-\x1f]", value),
        "请检查标题、名称或说明的长度和换行",
    )
    return value.strip()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def pack(page, body):
    meta = {k: page[k] for k in ("id", "title", "parent", "aliases", "order")}
    return ("---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n" + body).encode()


def unpack(source):
    text = source.decode("utf-8-sig").replace("\r\n", "\n")
    if text.startswith("---\n"):
        end = text.find("\n---\n", 3)
        check(0 < end <= 262144, "页首元数据未闭合或过长")
        data = yaml.safe_load(text[4:end]) or {}
        check(isinstance(data, dict), "页首元数据应为字段表")
        return data, text[end + 5 :]
    return {}, text


class Catalog:
    """Resolve against just the selected snapshot. Ambiguity never picks the first hit."""

    def __init__(self, pages):
        self.pages = pages
        self.index = defaultdict(set)
        for page in pages.values():
            ancestors = []
            cursor = page
            while cursor["parent"]:
                parent = cursor["parent"]
                check(parent in pages, "找不到上级页面")
                check(parent not in ancestors and len(ancestors) < 32, "目录存在循环或超过 32 层")
                ancestors.append(parent)
                cursor = pages[parent]
            path = "/".join([pages[p]["title"] for p in reversed(ancestors)] + [page["title"]])
            for name in [page["title"], path, *page["aliases"]]:
                self.index[name.casefold()].add(page["id"])

    def resolve(self, target):
        name = target.strip().removesuffix(".md")
        if name in self.pages:
            return name
        matches = self.index.get(name.casefold(), ())
        return next(iter(matches)) if len(matches) == 1 else None

    def incoming(self, page):
        return [
            p["id"]
            for p in self.pages.values()
            if p["id"] != page and any(self.resolve(ref) == page for ref in p["refs"])
        ]


def _wiki(state, silent):
    if state.linkLevel or state.src[state.pos : state.pos + 2] != "[[":
        return False
    found = WIKILINK.match(state.src, state.pos)
    if not found or found.end() > state.posMax:
        return False
    if not silent:
        token = state.push("link_open", "a", 1)
        token.meta["wiki"] = found.group(1)
        state.push("text", "", 0).content = found.group(2) or found.group(1)
        state.push("link_close", "a", -1)
    state.pos = found.end()
    return True


def _engine():
    engine = MarkdownIt("commonmark", {"html": False, "maxNesting": 30}).enable(["table", "strikethrough"])
    engine.inline.ruler.before("link", "wikilink", _wiki)
    return engine


class Plain(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.chunks = []
        self.feed(source)
        self.close()

    def handle_data(self, data):
        self.chunks.append(data)


def _target(t):
    if "wiki" in t.meta:
        return t.meta["wiki"]
    url = t.attrGet("href") or ""
    if re.match(r"https?://", url, re.I):
        return None
    return unquote(url).removeprefix("./")


def standalone_text(body):
    """Show the reader's hierarchy and link labels, without leading them to targets."""
    lines, cells, heading, in_table = [], [], "", False
    for token in _engine().parse(body):
        if token.type == "heading_open":
            heading = "#" * int(token.tag[1]) + " "
        elif token.type == "tr_open":
            cells = []
        elif token.type == "tr_close":
            lines.append(" | ".join(cells))
        elif token.type in ("fence", "code_block"):
            lines.append(token.content.rstrip())
        elif token.type == "inline":
            text = "".join(
                "\n" if child.type in ("softbreak", "hardbreak") else child.content
                for child in token.children or []
            )
            if in_table:
                cells.append(text)
            else:
                lines.append(heading + text)
                heading = ""
        elif token.type == "table_open":
            in_table = True
        elif token.type == "table_close":
            in_table = False
    return "\n\n".join(lines)


def render(body, catalog=None, current=None):
    engine = _engine()
    env = {}
    tokens = engine.parse(body, env)
    headings, refs, missing, images = [], [], [], []
    for i, block in enumerate(tokens):
        if block.type == "heading_open":
            title = "".join(c.content for c in tokens[i + 1].children or [])
            anchor = "heading-" + str(len(headings) + 1)
            block.attrSet("id", anchor)
            headings.append(dict(title=title, anchor=anchor, level=int(block.tag[1])))
        broken = False
        for token in block.children or ():
            if token.type == "image":
                src = unquote(token.attrGet("src") or "")
                alt = token.content
                token.attrs = {}
                if IMAGE.fullmatch(src) and src.startswith("assets/"):
                    if src not in images:
                        images.append(src)
                    token.attrSet("data-src", src)
                    token.attrSet("alt", alt)
                else:
                    token.type, token.tag, token.content = (
                        "text",
                        "",
                        "[图片" + (" · " + alt if alt else "") + "]",
                    )
            elif token.type == "link_open":
                target = _target(token)
                if target is None:
                    token.attrSet("rel", "noreferrer noopener")
                    token.attrSet("target", "_blank")
                    continue
                name, _, section = target.partition("#")
                if name and name not in refs:
                    refs.append(name)
                page = (catalog.resolve(name) if catalog else None) if name else current
                token.attrs = {}
                if page:
                    token.attrSet("data-page", page)
                    token.attrSet("data-section", section)
                    token.attrSet("href", "#" + page + ("/" + quote(section, safe="") if section else ""))
                else:
                    broken = True
                    token.tag = "span"
                    token.attrSet("class", "unresolved")
                    token.attrSet("title", "未找到唯一页面 · " + target)
                    missing.append(target)
            elif token.type == "link_close" and broken:
                token.tag, broken = "span", False
    source = engine.renderer.render(tokens, engine.options, env)
    return dict(
        html=source,
        plain="".join(Plain(source).chunks),
        headings=headings,
        refs=refs,
        missing=missing,
        images=images,
    )
