"""Device-owned Docker policy and one disposable container per manual turn."""

import fcntl
import json
import logging
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace

from daisy_v2.sessions import codex

from .policy import Policy, private_dir, project_view, require, write_uploads
from .proxy import proxy

ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/nonexistent"}
DOCKER = ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]


def mount(source, target, readonly=True):
    require(not any(c in str(source) + str(target) for c in (",", '"', "\n", "\r")))
    mode = ",readonly" if readonly else ""
    return ["--mount", f"type=bind,src={source},dst={target},bind-recursive=disabled{mode}"]


def base_options(uid, gid, binary):
    flags = [
        "--rm",
        "--init",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--log-driver=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--cpus=2",
        "--memory=4g",
        "--pids-limit=256",
        "--user",
        f"{uid}:{gid}",
        "--env",
        "HOME=/home/task",
        "--env",
        "CODEX_HOME=/agent",
        "--env",
        "LANG=C.UTF-8",
    ]
    for path in ("/tmp", "/home/task", "/agent"):
        flags.extend(["--tmpfs", f"{path}:rw,nosuid,nodev,size=128m,mode=700,uid={uid},gid={gid}"])
    return [*flags, *mount(binary, "/opt/codex")]


def data_options(command, spec, space, scratch):
    flags = ["--workdir", "/workspace", *mount(space / "workspace", "/workspace", False)]
    history = private_dir(space / command["session"], create=not command["thread"])
    flags.extend(mount(history, "/agent/sessions", False))
    return flags + project_options(spec, scratch, command["readonly"])


def project_options(spec, scratch, readonly):
    require(readonly or (spec.get("allow_write") is True and "sources" not in spec))
    flags = []
    for i, target in enumerate(spec["mounts"]):
        src = project_view(spec, scratch / "source") if "sources" in spec else target
        flags.extend(mount(src, target, readonly))
        if i == 0:
            flags.extend(mount(src, "/project", readonly))
    return flags


@contextmanager
def container(scratch, options, image, name):
    cidfile = scratch / "cid"
    try:
        yield [*DOCKER, "run", "-i", "--name", name, "--cidfile", str(cidfile), *options, image]
    finally:
        if cidfile.is_file():
            cid = cidfile.read_text().strip()
            if re.fullmatch("[0-9a-f]{64}", cid):
                # Remove only this invocation, including when the Docker CLI was killed.
                subprocess.run([*DOCKER, "rm", "-f", cid], env=ENV, capture_output=True, timeout=12)


class Docker:
    def __init__(self, config):
        require(os.getuid() != 0)
        self.policy = Policy(config)
        self.image = config["image"]
        require(re.fullmatch("sha256:[0-9a-f]{64}", self.image))
        self.binary = Path(config["codex"]).resolve(strict=True)
        require(self.binary.is_file() and os.access(self.binary, os.X_OK))
        self.url = config["provider_url"]
        self.credential = Path(config["provider_credential"]).resolve(strict=True)
        self.catalog = Path(config["catalog"]).resolve(strict=True)
        for project in self.policy.projects.values():
            for directory in project["mounts"]:
                for path in (self.credential, self.catalog, self.binary):
                    require(not path.is_relative_to(directory))
        self.base = base_options(os.getuid(), os.getgid(), self.binary)

    def check(self):
        """Mount the actual views read-only, without a session, model access or task content."""
        self.probe()
        for spec in self.policy.projects.values():
            with tempfile.TemporaryDirectory(dir="/dev/shm") as temp:
                scratch = Path(temp)
                flags = self.base + project_options(spec, scratch, True)
                check = (
                    "import os, sys; "
                    "assert os.getuid() and os.path.samefile('/project', sys.argv[1]); "
                    "assert all(os.statvfs(p).f_flag & os.ST_RDONLY for p in ['/project', *sys.argv[1:]]); "
                    "assert not os.path.exists('/var/run/docker.sock'); "
                    "assert not os.path.exists('/project/.env'); "
                    "print(sum(len(fs) for _,_,fs in os.walk('/project')))"
                )
                with container(scratch, flags, self.image, "daisy-check-" + os.urandom(8).hex()) as argv:
                    result = subprocess.run(
                        [*argv, "python3", "-IB", "-c", check, *spec["mounts"]],
                        env=ENV,
                        capture_output=True,
                        timeout=30,
                        check=True,
                    )
                print("Verified read-only project aliases. Visible files", int(result.stdout))

    def probe(self):
        with tempfile.TemporaryDirectory(dir="/dev/shm") as temp:
            name = "daisy-probe-" + os.urandom(8).hex()
            with container(Path(temp), self.base, self.image, name) as argv:
                result = subprocess.run(
                    [*argv, "/opt/codex", "--version"],
                    cwd="/",
                    env=ENV,
                    capture_output=True,
                    timeout=15,
                    check=True,
                )
                require(result.stdout.startswith(b"codex-cli "))
        return "online"

    def run(self, command, progress):
        spec, root = self.policy.binding(command)
        op = command["op"]
        if op == "probe":
            return self.probe()
        require(op in ("prepare", "files", "turn"))
        if op == "prepare":
            self.probe()
        space = self.policy.space(command, root)
        if op == "prepare":
            return True
        if op == "files":
            names = []
            with os.scandir(space / "workspace") as entries:
                for e in entries:
                    if e.is_file(follow_symlinks=False):
                        names.append(os.fsencode(e.name).decode("utf-8", "replace"))
                        if len(names) >= 100:
                            break
            return sorted(names)
        self.policy.validate_turn(command, spec)
        with (space / "turn.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with tempfile.TemporaryDirectory(dir="/dev/shm") as temp:
                return self.execute(command, spec, space, Path(temp), progress)

    def execute(self, command, spec, space, scratch, progress):
        options = [*self.base, *data_options(command, spec, space, scratch)]
        runtime = scratch / "runtime"
        runtime.mkdir(mode=0o700)
        model = command["model"]
        catalog = json.loads(self.catalog.read_text())
        item = next(m for m in catalog["models"] if m["slug"] == model)
        (runtime / "catalog.json").write_text(json.dumps({"models": [item]}))
        (runtime / "relay.py").write_bytes(files("daisy_runner").joinpath("relay.py").read_bytes())
        (runtime / "config.toml").write_text(
            f"model = {json.dumps(model)}\n"
            'model_provider = "local_gateway"\n'
            'model_catalog_json = "/opt/runtime/catalog.json"\n'
            'web_search = "disabled"\n'
            "[features]\nmulti_agent = false\n"
            "[model_providers.local_gateway]\n"
            'name = "Device model gateway"\nbase_url = "http://127.0.0.1:8765/v1"\n'
            'wire_api = "responses"\nrequires_openai_auth = false\nsupports_websockets = false\n'
        )
        options.extend(mount(runtime, "/opt/runtime"))
        options.extend(mount(runtime / "config.toml", "/agent/config.toml"))
        job = SimpleNamespace(**command, binding=SimpleNamespace(spec={"network": False}))
        if progress.stop.is_set():
            return "interrupted"
        write_uploads(space / "workspace", command)
        name = "daisy-" + space.name
        with proxy(runtime / "responses.sock", self.url, self.credential, model):
            with container(scratch, options, self.image, name) as argv:
                result = codex.execute([*argv, "python3", "-IB", "/opt/runtime/relay.py"], ENV, job, progress)
                logging.info("Turn ended (%s)", result)
                return result
