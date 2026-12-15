"""Process boundary for trusted, locally registered dispatcher entries."""
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import tempfile
import time
import uuid

from .mcp import DISPATCHER_SKILL_URI

SKILL = Path(__file__).resolve().parent / "skills" / "dispatcher" / "SKILL.md"
ALIAS = re.compile(r"[a-z][a-z0-9_-]{0,31}")
MAX_REPORT = 8192


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field")
    return obj


def registry(path, *, check=False):
    """Take one complete snapshot per queue iteration. Replace the file atomically."""
    if not path:
        raise ValueError("missing registry")
    with open(path, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_uid not in (os.getuid(), 0):
            raise ValueError("unsafe registry")
        data = source.read(65537)
    if len(data) > 65536:
        raise ValueError("oversized registry")
    cfg = json.loads(data, object_pairs_hook=unique_object)
    if type(cfg) is not dict or set(cfg) != {"default", "entries"}:
        raise ValueError("invalid registry")
    entries, default = cfg["entries"], cfg["default"]
    if (type(entries) is not dict or not 1 <= len(entries) <= 32 or
            type(default) is not str or default not in entries):
        raise ValueError("invalid default or entry count")
    for name, argv in entries.items():
        if (not ALIAS.fullmatch(name) or type(argv) is not list or not argv or
                any(type(arg) is not str or not arg or not arg.isprintable() for arg in argv)
                or not os.path.isabs(argv[0])):
            raise ValueError("invalid entry")
        if check and not (os.path.isfile(argv[0]) and os.access(argv[0], os.X_OK)):
            raise ValueError("unavailable executable")
    return default, entries


def parse_report(data):
    """Only known diagnostic codes and bounded metrics may reach the journal."""
    invalid = {"cause": "invalid_response"}
    if len(data) > MAX_REPORT:
        return invalid
    try:
        obj = json.loads(data, object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return invalid
    if (type(obj) is not dict or type(obj.get("version")) is not int or obj["version"] != 1
            or obj.get("status") not in ("ok", "error")):
        return invalid
    out = {}
    if obj.get("stage") in ("configuration", "load_skill", "connect_tools", "model_session"):
        out["stage"] = obj["stage"]
    if type(obj.get("session_id")) is str:
        try:
            out["session_id"] = str(uuid.UUID(obj["session_id"]))
        except ValueError:
            pass
    for key in ("input_tokens", "output_tokens", "request_retries"):
        if type(obj.get(key)) is int and 0 <= obj[key] < 2**31:
            out[key] = obj[key]
    if obj["status"] == "error":
        code = obj.get("reason")
        known = ("invalid_input", "invalid_profile", "unexpected_session_tools", "skill_mismatch", "skill_load", "mcp_request",
                 "product_start_failed", "product_exit", "invalid_response", "authentication",
                 "model_error", "model_length", "model_aborted", "model_incomplete")
        http = isinstance(code, str) and re.fullmatch(r"(model|mcp_http)_[45][0-9]{2}", code)
        out["cause"] = code if code in known or http else "runtime_failure"
    return out


class Product:
    def __init__(self, runtime, argv, cfg, claim, skill_hash):
        self.runtime = runtime
        payload = {key: claim.get(key) for key in ("batch_id", "run_id", "reason", "instruction")}
        payload.update(instruction=payload["instruction"] or "", project=cfg.project,
                       session_token=claim["session_token"], mcp_url=cfg.url, skill_sha256=skill_hash)
        if cfg.remote_skill:
            payload.update(version=2, skill_uri=DISPATCHER_SKILL_URI, skill_size=claim["skill_size"])
        else:
            payload.update(version=1, skill_file=str(SKILL))
        self.input = memoryview(json.dumps(payload, ensure_ascii=False).encode())
        self.output = bytearray()
        self.temp = tempfile.TemporaryDirectory(dir=cfg.temp_root, prefix="dispatch-")
        try:
            work = Path(self.temp.name).resolve()
            home = work / "home"
            home.mkdir(mode=0o700)
            workspace = work / "workspace"
            workspace.mkdir(mode=0o700)
            env = {"HOME": str(home), "LANG": "C.UTF-8", "PATH": "/usr/local/bin:/usr/bin:/bin"}
            self.proc = subprocess.Popen(argv, cwd=workspace, env=env, start_new_session=True, bufsize=0,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL)
            os.set_blocking(self.proc.stdin.fileno(), False)
            os.set_blocking(self.proc.stdout.fileno(), False)
            self.poll()
        except BaseException:
            self.close()
            raise

    def poll(self):
        # Neither a reader that stalls nor an endless writer may block lease renewal.
        if not self.proc.stdin.closed:
            try:
                n = self.proc.stdin.write(self.input)
                if n:
                    self.input = self.input[n:]
            except BrokenPipeError:
                self.input = b""
            if not self.input:
                self.proc.stdin.close()
        status = self.proc.poll()
        for _ in range(16):
            chunk = self.proc.stdout.read(65536)
            if not chunk:
                break
            if len(self.output) <= MAX_REPORT:
                self.output.extend(chunk[:MAX_REPORT + 1 - len(self.output)])
        return status

    def result(self):
        report = parse_report(bytes(self.output))
        if self.proc.returncode:
            report.setdefault("cause", "product_exit")
        return dict(report, product=self.runtime, exit_code=self.proc.returncode)

    def close(self):
        if hasattr(self, "proc"):
            # The entry may already have exited while a child still holds a session token.
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                time.sleep(0.1)
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.proc.wait()
            self.proc.stdin.close()
            self.proc.stdout.close()
        self.temp.cleanup()
