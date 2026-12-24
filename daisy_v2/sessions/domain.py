"""Device policy, project bindings and durable workspace identity. No I/O."""

import base64
import binascii
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from ..store import digest, fail, need, packed

IDENT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}")
EFFORTS = {"minimal", "low", "medium", "high", "xhigh"}
MAX_BYTES = 4 * 1024 * 1024


def path(value):
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value.startswith("//")
        or str(PurePosixPath(value)) != value
        or ".." in value.split("/")
        or value == "/"
        or any(ord(c) < 32 for c in value)
    ):
        raise ValueError("expected a dedicated absolute device path")
    return value


def disjoint(paths):
    seen = []
    for location in paths:
        current = PurePosixPath(path(location))
        if any(current.is_relative_to(p) or p.is_relative_to(current) for p in seen):
            raise ValueError("overlapping device paths")
        seen.append(current)


@dataclass(frozen=True)
class Task:
    project: str
    task_id: str

    @property
    def key(self):
        return self.project, self.task_id

    def directory(self, device, root):
        # Task IDs are project-local and can contain slashes.
        return f"{root}/task-{digest(packed([device, *self.key]))}"


@dataclass(frozen=True)
class Binding:
    device: str
    directory: str
    spec: dict
    external: tuple = ()

    @property
    def mounts(self):
        return [self.directory, *self.external]

    @property
    def fingerprint(self):
        return digest(packed(self.mounts))

    def check(self, space):
        if space["root"] not in self.spec["roots"] or space["mounts"] != self.fingerprint:
            fail("binding_changed", "设备或挂载配置已变更，请先核对原工作区。", 409)

    def selection(self, a):
        if a.get("agent") != "codex":
            fail("invalid_agent", "请选择 Codex。")
        model = need(a.get("model"), "model")
        effort = need(a.get("effort"), "effort")
        if effort not in self.spec["models"].get(model, []):
            fail("invalid_model", "当前设备不支持这个模型或推理强度。")
        return model, effort


class Registry:
    """Only private instance configuration can introduce executable paths or mounts."""

    def __init__(self, config, projects):
        self.devices = config.get("devices", {})
        self.projects = config.get("projects", {})
        if not self.projects.keys() <= projects.keys():
            raise ValueError("unknown task session project")
        for name, spec in self.devices.items():
            if not IDENT.fullmatch(name):
                raise ValueError("invalid device identifier")
            for key in ("codex", "bwrap", "profile"):
                path(spec[key])
            if type(spec.get("network", False)) is not bool:
                raise ValueError("invalid network policy")
            if "transport" in spec:
                argv = spec["transport"]
                if not isinstance(argv, list) or not all(isinstance(x, str) and x for x in argv):
                    raise ValueError("expected an explicit transport argv")
                if argv:
                    path(argv[0])
            if not isinstance(spec["roots"], list) or not spec["roots"]:
                raise ValueError("no approved workspace roots")
            if not isinstance(spec["models"], dict) or not spec["models"]:
                raise ValueError("no models configured")
            for model, efforts in spec["models"].items():
                if (
                    not IDENT.fullmatch(model)
                    or not isinstance(efforts, list)
                    or not efforts
                    or not set(efforts) <= EFFORTS
                ):
                    raise ValueError("invalid model configuration")
            dirs = [p["directories"][name] for p in self.projects.values() if name in p["directories"]]
            if "external" in spec:
                raise ValueError("external directories must be bound to a project")
            extra = [p.get("external", {}).get(name, []) for p in self.projects.values()]
            if not all(isinstance(items, list) for items in extra):
                raise ValueError("expected project mount lists")
            external = set(item for items in extra for item in items)
            for location in [*spec["roots"], *external, *dirs]:
                if path(location).split("/")[1] in {
                    "usr",
                    "etc",
                    "sys",
                    "dev",
                    "proc",
                    "run",
                    "boot",
                    "bin",
                    "sbin",
                    "lib",
                    "lib64",
                }:
                    raise ValueError("runtime directories cannot be workspaces or external data mounts")
            disjoint([*spec["roots"], *external, *dirs, spec["profile"], spec["codex"], spec["bwrap"]])
            disjoint([*external, *dirs, "/workspace", "/home/task", "/agent", "/opt/codex", "/host", "/project"])
        for project in self.projects.values():
            if (
                not project["directories"].keys() <= self.devices.keys()
                or not project.get("external", {}).keys() <= project["directories"].keys()
                or project["default_device"] not in project["directories"]
                or project.get("default_agent", "codex") != "codex"
            ):
                raise ValueError("unknown project device or agent")

    def binding(self, project, device):
        locations = self.projects.get(project, {}).get("directories", {})
        if not isinstance(device, str) or device not in locations:
            fail("unavailable", "该项目没有绑定所选设备。", 403)
        external = self.projects[project].get("external", {}).get(device, [])
        return Binding(device, locations[device], self.devices[device], tuple(dict.fromkeys(external)))

    def administered(self, projects, device):
        return all(p in projects for p, spec in self.projects.items() if device in spec["directories"])


def attachments(items):
    if not isinstance(items, list) or len(items) > 5:
        fail("invalid_files", "一次最多附加 5 个文件。")
    result = []
    total = 0
    for item in items:
        if not isinstance(item, dict):
            fail("invalid_files", "附件格式错误。")
        name = need(item.get("name"), "name")
        if name in (".", "..") or len(name.encode()) > 160 or re.search(r"[/\\\x00-\x1f\x7f]", name):
            fail("invalid_files", "文件名不可用。")
        try:
            data = base64.b64decode(need(item.get("data"), "data"), validate=True)
        except (binascii.Error, ValueError):
            fail("invalid_files", "附件编码错误。")
        total += len(data)
        if total > MAX_BYTES:
            fail("invalid_files", "附件总计不能超过 4 MiB。")
        result.append((name, data))
    return result
