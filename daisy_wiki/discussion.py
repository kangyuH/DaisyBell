"""Keep original quotes even if a later revision cannot locate them unambiguously."""

from .content import check

CONTEXT = 44


def anchor(text, quote, start):
    check(isinstance(quote, str) and quote.strip() and len(quote) <= 2000, "请选取 1 至 2000 个字符")
    if start is None:
        start = text.find(quote)
        check(start >= 0 and text.find(quote, start + 1) < 0, "引文没有唯一位置，请指定 start")
    check(
        type(start) is int and start >= 0 and text.startswith(quote, start),
        "原文位置已变化，请刷新后重新选择",
        409,
    )
    end = start + len(quote)
    return dict(
        quote=quote,
        repeated=text.find(quote) != start or text.find(quote, start + 1) != -1,
        start=start,
        before=text[max(0, start - CONTEXT) : start],
        after=text[end : end + CONTEXT],
    )


def locate(text, position):
    quote = position["quote"]
    before, after = position["before"], position["after"]
    start = text.find(quote)
    candidates = []
    while start >= 0:
        end = start + len(quote)
        left = text[max(0, start - len(before)) : start]
        right = text[end : end + len(after)]
        score = 0
        for a, b in ((left[::-1], before[::-1]), (right, after)):
            for x, y in zip(a, b, strict=False):
                if x != y:
                    break
                score += 1
        candidates.append((score, start))
        if len(candidates) > 1000:
            return None
        start = text.find(quote, start + 1)
    candidates.sort(reverse=True)
    if len(candidates) == 1 and position.get("repeated"):
        # Never silently transfer discussion to a surviving duplicate.
        return None
    if len(candidates) == 1 or (
        len(candidates) > 1 and candidates[0][0] > candidates[1][0] and candidates[0][0] >= 4
    ):
        return candidates[0][1]
    return None
