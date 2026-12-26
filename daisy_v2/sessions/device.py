"""A device is an argv transport, never a shell or a background agent."""

import os
import select
import subprocess
import time

from . import codex

ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}


class Unavailable(Exception):
    pass


def sandbox(binding, directory=None, session=None, *, readonly=True):
    """Build the outer namespace. There is deliberately no native fallback."""
    spec = binding.spec
    args = [
        spec["bwrap"],
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--setenv",
        "PATH",
        ENV["PATH"],
        "--setenv",
        "LANG",
        ENV["LANG"],
        "--setenv",
        "HOME",
        "/home/task",
        "--setenv",
        "CODEX_HOME",
        "/agent",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/home/task",
        "--dir",
        "/agent",
        "--ro-bind",
        spec["codex"],
        "/opt/codex",
        "--ro-bind",
        spec["profile"],
        "/agent/config.toml",
    ]
    if session and spec.get("network", False):
        args.append("--share-net")
        for name in ("hosts", "resolv.conf", "nsswitch.conf", "ssl/certs"):
            args.extend(("--ro-bind", "/etc/" + name, "/etc/" + name))
    for source in binding.mounts:
        args.extend(("--ro-bind" if readonly else "--bind", source, "/host" + source))
        # Preserve absolute project paths used by existing tools.
        args.extend(("--symlink", "/host" + source, source))
    args.extend(("--symlink", "/host" + binding.directory, "/project"))
    if directory:
        args.extend(("--bind", directory + "/workspace", "/workspace", "--chdir", "/workspace"))
    if session:
        # Only the native rollouts persist. Never mount a user's login home.
        args.extend(("--bind", directory + "/" + session, "/agent/sessions"))
    return args + ["--"]


class Device:
    def _command(self, binding, argv):
        prefix = binding.spec.get("transport")
        if prefix is None:
            raise Unavailable()
        return [*prefix, *argv]

    def _run(self, binding, argv, data=b""):
        try:
            return subprocess.run(
                self._command(binding, argv),
                check=True,
                input=data,
                capture_output=True,
                env=ENV,
                cwd="/",
                timeout=8,
                start_new_session=True,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            raise Unavailable() from None

    def probe(self, binding, root):
        if "transport" not in binding.spec:
            return "registered"
        try:
            self._canonical(binding, [root, *binding.mounts])
            for check in ("-d", "-w"):
                self._run(binding, ["/usr/bin/test", check, root])
            result = self._run(binding, [*sandbox(binding), "/opt/codex", "--version"])
        except Unavailable:
            return "unavailable"
        return "online" if result.startswith(b"codex-cli ") else "unavailable"

    def _canonical(self, binding, paths):
        actual = self._run(binding, ["/usr/bin/realpath", "-e", "-z", "--", *paths])
        if actual != b"".join(os.fsencode(p) + b"\0" for p in paths):
            raise Unavailable()

    def prepare(self, binding, root, directory, *, existing):
        if self.probe(binding, root) != "online":
            raise Unavailable()
        # The root must be operator-owned, dedicated and inaccessible from the sandbox.
        if existing:
            self._canonical(binding, [directory, directory + "/workspace"])
            return
        self._run(binding, ["/usr/bin/mkdir", "-p", "-m", "700", "--", directory])
        self._canonical(binding, [directory])
        self._run(binding, ["/usr/bin/mkdir", "-p", "-m", "700", "--", directory + "/workspace"])
        self._canonical(binding, [directory + "/workspace"])

    def files(self, binding, directory):
        self._canonical(binding, [directory, directory + "/workspace"])
        argv = self._command(
            binding,
            [
                *sandbox(binding, directory),
                "/usr/bin/find",
                ".",
                "-maxdepth",
                "1",
                "-type",
                "f",
                "-printf",
                r"%f\0",
            ],
        )
        # Stop reading once there are enough complete basenames for the picker.
        output = bytearray()
        deadline = time.monotonic() + 8
        try:
            with subprocess.Popen(
                argv,
                env=ENV,
                cwd="/",
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            ) as proc:
                try:
                    while output.count(0) < 100:
                        timeout = deadline - time.monotonic()
                        if timeout <= 0 or not select.select([proc.stdout], [], [], timeout)[0]:
                            raise Unavailable()
                        chunk = os.read(proc.stdout.fileno(), 8192)
                        if not chunk:
                            if proc.wait(timeout=1):
                                raise Unavailable()
                            break
                        output.extend(chunk)
                        if len(output) > 65536:
                            raise Unavailable()
                finally:
                    if proc.poll() is None:
                        proc.kill()
        except (OSError, subprocess.SubprocessError):
            raise Unavailable() from None
        return sorted(name.decode("utf-8", "replace") for name in output.split(b"\0")[:100] if name)

    def execute(self, job, progress):
        binding, directory = job.binding, job.directory
        self._canonical(binding, [directory, directory + "/workspace", *binding.mounts])
        history = directory + "/" + job.session
        if not job.thread:
            self._run(binding, ["/usr/bin/mkdir", "-p", "-m", "700", "--", history])
        self._canonical(binding, [history])
        for name, data in job.files:
            if progress.stop.is_set():
                return "interrupted"
            self._run(
                binding,
                [
                    *sandbox(binding, directory),
                    "/usr/bin/dd",
                    "of=/workspace/" + name,
                    "conv=excl",
                    "oflag=nofollow",
                    "status=none",
                ],
                data,
            )
        argv = [
            "/usr/bin/flock",
            "--nonblock",
            "--no-fork",
            directory + "/turn.lock",
            *sandbox(binding, directory, job.session, readonly=job.readonly),
            "/opt/codex",
            "app-server",
            "--listen",
            "stdio://",
        ]
        return codex.execute(self._command(binding, argv), ENV, job, progress)
