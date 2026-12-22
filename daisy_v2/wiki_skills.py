"""Read the fixed upstream package as data. No client supplied path reaches disk."""

import hashlib
import json
import re

LOCK_SHA256 = "e6f341ffcf83915d82dd066442bdd7f90c9f41314bf002822f3e4ee7d14e0bb8"
ROLES = {
    "wiki_editor": ("project-wiki", "wiki-editor", "wiki-reviewer"),
    "wiki_reviewer": ("wiki-reviewer",),
}
TYPES = {"md": "text/markdown", "py": "text/plain", "yaml": "application/yaml"}


def verified(path, expected, root):
    if path.is_symlink() or path.resolve() != path or not path.is_relative_to(root):
        raise ValueError
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError
    return raw


def catalog(root, role):
    lock = json.loads(verified(root / "wiki.lock.json", LOCK_SHA256, root))
    prefix = "skill://daisy/" + lock["commit"] + "/"
    entries, files = {}, {}
    for name in ROLES[role]:
        resources = []
        uri = prefix + name + "/SKILL.md"
        for path, expected in lock["files"].items():
            if not path.startswith(name + "/"):
                continue
            data = verified(root / path, expected, root)
            address = prefix + path
            resources.append(dict(uri=address, digest="sha256:" + expected, size=len(data)))
            files[address] = dict(
                uri=address,
                name=path,
                mimeType=TYPES[path.rsplit(".", 1)[1]],
                text=data.decode("utf-8"),
                _meta=dict(daisy_sha256=expected, daisy_size=len(data), daisy_bundle=lock["commit"]),
            )
        # Match this pinned upstream's name/description exactly. The package
        # revision belongs to the URI, not to invented upstream frontmatter.
        header = re.match(r"---\nname: (.+)\ndescription: (.+)\n---\n", files[uri]["text"])
        if not header or header[1] != name:
            raise ValueError
        entries[uri] = dict(uri=uri, frontmatter=dict(name=name, description=header[2]), resources=resources)
    return entries, files


def request(root, role, method, params):
    from .developer_protocol import RPCError

    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    try:
        entries, files = catalog(root, role)
    except (ValueError, KeyError, OSError, RuntimeError):
        raise RPCError(-32603, "Pinned Wiki skills unavailable", 500) from None
    if method == "skills/list":
        return {"skills": list(entries.values())}
    if method == "resources/list":
        return {"resources": [{k: v for k, v in file.items() if k != "text"} for file in files.values()]}
    uri = params.get("uri")
    if isinstance(uri, str):
        if method == "skills/get" and uri in entries:
            return {"skill": entries[uri]}
        if method == "resources/read" and uri in files:
            return {"contents": [{k: files[uri][k] for k in ("uri", "mimeType", "text")}]}
    raise RPCError(-32602, "Unknown Wiki skill or resource URI")
