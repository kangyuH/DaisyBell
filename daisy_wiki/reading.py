"""Published-only tools and bounded reading suggestions for a developer task."""

import json
import math
import re
import unicodedata
from collections import Counter

from .content import check
from .editions import selection
from .release import verify_index

LIMIT = 4


def preferred(session):
    current = selection(session)
    if current["version"] is not None:
        return current["version"], "adopted"
    return session.published, "published"


def read_page_tool(session, name, args):
    check(name in {"overview", "read", "search", "image"}, "未知的阅读操作", 403)
    if name == "overview" and "version" not in args:
        args["version"], _ = preferred(session)
    check(type(args.get("version")) is int and args["version"] > 0, "请指定发布版本")
    result = getattr(session, name)(**args)
    if name == "read":
        result["page"].pop("actor", None)
    if name == "overview":
        result["releases"] = [dict(seq=r["seq"]) for r in result["releases"]]
        for page in result["pages"]:
            page.pop("actor", None)
    return result


def task_context(session, task, refs):
    if refs:
        version, source = refs[0]["version"], "dispatch"
    else:
        version, source = preferred(session)
        if not version:
            return dict(status="unpublished")
    release = session.one("SELECT * FROM releases WHERE lib=? AND seq=?", version)
    manifest = verify_index(session, release)
    context = dict(
        status="ready",
        version=version,
        source=source,
        snapshot=release["snapshot"],
        sha256=manifest["sha256"],
    )
    if refs:
        # A matching page ID or release number alone is not enough to identify a dispatch source.
        for ref in refs:
            check(
                ref["role"] in {"citation", "domain"}
                and ref["library"] == session.lib
                and ref["version"] == version
                and ref["sha256"] == manifest["sha256"]
                and ref["node_id"] in manifest["pages"],
                "分发引用与知识库不符",
                409,
            )
        context["dispatch"] = dict(
            event_id=refs[0]["event_id"],
            wiki_refs=[r["node_id"] for r in refs if r["role"] == "citation"],
            knowledge_ids=[r["node_id"] for r in refs if r["role"] == "domain"],
        )
    context["recommendations"] = suggest(task, session._files(version), refs)
    return context


def _fold(text):
    return unicodedata.normalize("NFKC", text).casefold()


# Combine short Chinese terms with longer phrases. Count each match once per page.
_WORD = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")
_STOP = set("the for and with from this that task 任务 需要 完成 处理 问题 修改 相关 进行 确认 检查".split())


def _terms(text):
    for word in _WORD.findall(text):
        if len(word) < 2:
            continue
        if word.isascii():
            if not word.isdecimal():
                yield word
        else:
            for width in (2, 4):
                for pos in range(len(word) - width + 1):
                    yield word[pos : pos + width]


def _query(task):
    parts = [task.get(field) or "" for field in ("title", "goal", "acceptance")]
    for event in task["events"]:
        if not event["superseded_by"] and event["origin"] in ("dispatch", "correction"):
            parts.append(event["body"] or "")
            if len(parts) == 5:
                break
    return _fold("\n".join(part[:600] for part in parts))


def _preview(text, terms):
    lower = _fold(text)
    positions = [lower.find(term) for term in terms]
    start = max(0, min((pos for pos in positions if pos >= 0), default=0) - 36)
    return " ".join(text[start : start + 128].split())


def suggest(task, files, refs):
    """Citations precede domains, then label matches and uncommon terms in the frozen index."""
    query = _query(task)
    terms = set(_terms(query)) - _STOP
    pinned = {}
    for ref in refs:
        pinned.setdefault(ref["node_id"], ref["role"])
    if not terms and not pinned:
        return []
    ascii_terms = {t for t in terms if t.isascii()}
    chinese_terms = terms - ascii_terms
    frequency = Counter()
    candidates = []
    for page, row in files.items():
        meta = json.loads(row["meta"])
        labels = [_fold(label) for label in (meta["title"], *meta["aliases"])]
        names = terms.intersection(_terms(" ".join(labels)))
        body = _fold(row["plain"])
        # Look up short query terms instead of tokenizing the whole corpus per request.
        if len(terms) > 64:
            matches = names | terms.intersection(_terms(body))
        else:
            matches = names | {t for t in chinese_terms if t in body}
            if ascii_terms:
                matches.update(ascii_terms.intersection(re.findall(r"[a-z0-9]+", body)))
        if not matches and page not in pinned:
            continue
        exact = any(label in query and terms.intersection(_terms(label)) for label in labels)
        frequency.update(matches)
        candidates.append((page, meta["title"], exact, names, matches))

    weights = {t: math.log((len(files) + 1) / df) for t, df in frequency.items()}
    ranked = []
    for page, title, exact, names, matches in candidates:
        score = sum(weights[t] * (2 if t in names else 1) for t in sorted(matches))
        if page in pinned:
            reason = pinned[page]
            priority = 4 if reason == "citation" else 3
        elif names:
            reason, priority = "label", int(exact)
            if exact:
                score += 2 * len(names)
        elif len(matches) > 1 or any(frequency[t] == 1 for t in matches):
            reason, priority = "text", 0
        else:
            continue
        ranked.append((-priority, -score, page, title, reason, matches))
    return [
        dict(page=page, title=title, match=reason, snippet=_preview(files[page]["plain"], matches))
        for _, _, page, title, reason, matches in sorted(ranked)[:LIMIT]
    ]
