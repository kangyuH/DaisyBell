"""Validate every host path locally. The controller cannot supply a mount or a command."""

import base64
import hashlib
import json
import os
import re
import stat
from pathlib import Path

NAME = re.compile(r"[A-Za-z0-9_.-]{1,80}")
HEX = r"[a-f0-9]{64}"
SENSITIVE = re.compile(
    rb"(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY|(?:api[_-]?key|auth[_-]?token|password|passwd|"
    rb"client[_-]?secret|access[_-]?key|secret[_-]?key|app[_-]?secret|private[_-]?key)"
    rb"""['"]?\s*[:=]\s*['"][^'"\n]{4,}|://[^\s/:]+:[^/\s]+@|bearer\s+[a-z0-9_.+-]{12,}|"""
    rb"(?:sk-|ghp_|github_pat_|xox[baprs]-)[a-z0-9_-]{12,})"
)


def require(condition):
    if not condition:
        raise ValueError("device policy rejected request")


def checked(value, *, private=False):
    path = Path(value)
    require(path.is_absolute() and str(path.resolve(strict=True)) == str(value))
    require(len(path.parts) >= 3 and path.parts[1] not in ("proc", "dev", "sys", "run", "etc", "root", "usr"))
    require(not any(c in str(path) for c in (",", "\n", "\r", '"')) and path.is_dir())
    if private:
        st = path.stat()
        require(st.st_uid == os.getuid() and st.st_mode & 0o077 == 0)
    return path


def private_dir(path, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    return checked(path, private=True)


class Policy:
    def __init__(self, config):
        self.device = config["device"]
        require(NAME.fullmatch(self.device))
        self.roots = [checked(p, private=True) for p in config["roots"]]
        self.projects = config["projects"]
        self.models = config["models"]
        directories = list(self.roots)
        for spec in self.projects.values():
            paths = [checked(p) for p in spec["mounts"]]
            require(paths and all(p != Path.home() for p in paths))
            if "sources" in spec:
                require(len(paths) == 1 and not spec.get("allow_write") and spec["sources"])
                require(all(NAME.fullmatch(s) and not s.startswith(".") for s in spec["sources"]))
            for path in paths:
                require(path.parts[1] not in ("opt", "project", "workspace", "agent", "bin", "sbin", "lib"))
                require(not Path("/home/task").is_relative_to(path) and not path.is_relative_to("/home/task"))
            directories.extend(paths)
        for i, path in enumerate(directories):
            require(all(not path.is_relative_to(p) and not p.is_relative_to(path) for p in directories[:i]))

    def binding(self, command):
        require(command["device"] == self.device)
        spec = self.projects[command["project"]]
        root = checked(command["root"], private=True)
        require(command["mounts"] == spec["mounts"] and root in self.roots)
        require(command.get("source_only", False) is ("sources" in spec))
        for mount in spec["mounts"]:
            checked(mount)
        return spec, root

    def space(self, command, root):
        require(re.fullmatch("task-" + HEX, command["space"]))
        create = command["op"] == "prepare" and command["existing"] is False
        path = private_dir(root / command["space"], create)
        private_dir(path / "workspace", create)
        return path

    def validate_turn(self, command, spec):
        identity = [self.device, command["project"], command["task"]]
        key = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()
        require(command["space"] == "task-" + hashlib.sha256(key).hexdigest())
        require(
            command["readonly"] is True or (command["readonly"] is False and spec.get("allow_write") is True)
        )
        require(re.fullmatch("session_" + HEX, command["session"]))
        require(re.fullmatch("turn_" + HEX, command["turn"]))
        require(command["thread"] is None or re.fullmatch("[a-zA-Z0-9_-]{1,128}", command["thread"]))
        require(command["effort"] in self.models[command["model"]])
        require(isinstance(command["prompt"], str) and 0 < len(command["prompt"]) <= 32000)


def write_uploads(workspace, command):
    items = command["files"]
    require(isinstance(items, list) and len(items) <= 5)
    pending = []
    total = 0
    for index, (name, encoded) in enumerate(items):
        require(name.startswith(f"{command['turn'][5:21]}-{index}-"))
        require(not re.search(r"[/\\\x00-\x1f\x7f]", name) and len(name.encode()) <= 200)
        data = base64.b64decode(encoded, validate=True)
        total += len(data)
        require(0 < len(data) and total <= 4 * 1024 * 1024)
        pending.append((name, data))
    for name, data in pending:
        with (workspace / name).open("xb") as target:
            target.write(data)


def project_view(spec, target):
    """Build an ephemeral source-only view. Never walk links or read devices, data or dotfiles."""
    source = Path(spec["mounts"][0])
    target.mkdir(mode=0o700)
    total = count = 0
    for name in spec["sources"]:
        directory = source / name
        require(directory.resolve(strict=True) == directory and directory.is_dir())
        for base, dirs, files, fd in os.fwalk(directory, follow_symlinks=False):
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(".")
                and d
                not in ("__pycache__", "node_modules", "secrets", "credentials", "data", "logs", "output")
            ]
            for filename in files:
                if (
                    filename.startswith(".")
                    or Path(filename).suffix.lower() not in (".py", ".sql", ".md")
                    or re.search(
                        r"(?i)(secret|credential|passwd|password|token|auth|private|\.env)", filename
                    )
                ):
                    continue
                info = os.stat(filename, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_size > 512 * 1024 or info.st_nlink != 1:
                    continue
                with os.fdopen(
                    os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb"
                ) as f:
                    require(os.path.samestat(info, os.fstat(f.fileno())))
                    data = f.read(512 * 1024 + 1)
                if len(data) > 512 * 1024 or b"\0" in data or SENSITIVE.search(data):
                    continue
                total += len(data)
                count += 1
                require(total <= 32 * 1024 * 1024 and count <= 4000)
                dest = target / Path(base).relative_to(source) / filename
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as out:
                    out.write(data)
    require(count)
    return target
