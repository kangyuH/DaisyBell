"""Serve only the known frontend assets. No user-supplied filesystem paths."""

from pathlib import Path

FILES = {
    "/": ("text/html; charset=utf-8", "index.html"),
    "/ui/app.js": ("text/javascript; charset=utf-8", "app.js"),
    "/ui/app.css": ("text/css; charset=utf-8", "app.css"),
}


def asset(path):
    target = FILES.get(path)
    if target is not None:
        mime, name = target
        return mime, Path(__file__).with_name(name).read_bytes()
    return None
