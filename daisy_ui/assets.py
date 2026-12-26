"""Serve only the known frontend assets. No user-supplied filesystem paths."""

from pathlib import Path

FILES = {
    "/": ("text/html; charset=utf-8", "index.html"),
    "/ui/wiki/index.html": ("text/html; charset=utf-8", "wiki/index.html"),
    "/ui/wiki/app.js": ("text/javascript; charset=utf-8", "wiki/app.js"),
    "/ui/wiki/reader.js": ("text/javascript; charset=utf-8", "wiki/reader.js"),
    "/ui/wiki/app.css": ("text/css; charset=utf-8", "wiki/app.css"),
    "/ui/sessions.js": ("text/javascript; charset=utf-8", "sessions.js"),
    "/ui/sessions.css": ("text/css; charset=utf-8", "sessions.css"),
    "/ui/app.js": ("text/javascript; charset=utf-8", "app.js"),
    "/ui/app.css": ("text/css; charset=utf-8", "app.css"),
}


def asset(path):
    target = FILES.get(path)
    if target is not None:
        mime, name = target
        return mime, (Path(__file__).parent / name).read_bytes()
    return None
