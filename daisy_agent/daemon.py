"""External polling daemon. All durable state and authority come from Daisy's MCP."""
import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import socket
import threading
import time
import uuid

from .mcp import Client, DISPATCHER_SKILL_URI, MCPError
from .products import Product, SKILL, registry


def log(event, **fields):
    print(json.dumps({"event":event, **fields}, ensure_ascii=False), flush=True)


def service_token():
    name = "DAISY_DAEMON_TOKEN"
    if os.environ.get(name):
        return os.environ[name]
    if os.environ.get(name + "_FILE"):
        return Path(os.environ[name + "_FILE"]).read_text().strip()
    raise ValueError("configure DAISY_DAEMON_TOKEN or DAISY_DAEMON_TOKEN_FILE")


class Runner:
    def __init__(self, config, mcp, stop, product=Product):
        self.cfg, self.mcp, self.stop, self.product = config, mcp, stop, product

    def call(self, name, **args):
        return self.mcp.call(name, project=self.cfg.project, **args)

    def attempt(self, claim, phase, *, outcome=None, report=None, skill_version=None):
        args = {"run_id": claim["run_id"], "lease_token": claim["lease_token"], "phase": phase}
        if skill_version is not None:
            args["skill_version"] = skill_version
        if outcome:
            args["outcome"] = outcome
        if report:
            if type(report.get("exit_code")) is int:
                args["exit_code"] = report["exit_code"]
            try:
                args["session_id"] = str(uuid.UUID(report.get("session_id") or ""))
            except ValueError:
                pass
        self.call("queue_attempt", **args)

    def settle(self, claim, failure, attempts, *, failure_outcome="failed", report=None):
        run = claim["run_id"]
        result = self.call("dispatch_result", run_id=run)
        if result.get("receipt") is not None:
            self.attempt(claim, "ended", outcome="recovered" if failure is None else "completed", report=report)
            self.call("queue_finish", run_id=run, lease_token=claim["lease_token"])
            return "completed"
        if failure is not None:
            self.attempt(claim, "ended", outcome=failure_outcome, report=report)
            self.call("queue_release", run_id=run, lease_token=claim["lease_token"], error=failure,
                      terminal=attempts >= self.cfg.max_attempts)
            return "released"
        return None

    def once(self):
        default, commands = registry(self.cfg.registry)
        entries = list(commands)
        items = self.call("queue_list", queue="messages", entries=entries)["items"]
        if not items:
            return "idle"
        # The daemon chooses the candidate; the server independently checks eligibility at claim time.
        item = items[0]
        claim_args = dict(run_id=item["run_id"], owner=self.cfg.owner, product=default, entries=entries)
        if not self.cfg.remote_skill:
            claim_args["skill_version"] = hashlib.sha256(SKILL.read_bytes()).hexdigest()
        try:
            claim = self.call("queue_claim", **claim_args)
        except MCPError as exc:
            if exc.code in {"conflict","not_available","not_claimable","lease_conflict","unavailable"}:
                return "contended"
            raise
        claim["project"] = self.cfg.project
        run = claim["run_id"]
        runtime = claim.get("runtime", default)
        attempts = claim.get("attempts") or int(item.get("attempts", 0)) + 1
        if type(runtime) is not str or runtime not in commands:
            runtime = None
        existing = self.settle(claim, None, attempts)
        if existing:
            log("recovered", run_id=run, runtime=runtime, state=existing)
            return existing
        if runtime is None:
            return self.settle(claim, "product_start_failed", attempts, failure_outcome="startup_failed")
        proc = None
        try:
            deadline = time.monotonic() + self.cfg.session_timeout
            # Respect a shorter server-configured TTL. Epoch expiry comes from the service.
            def renew_delay(lease):
                end = lease.get("expires_at")
                if isinstance(end, (int,float)):
                    ttl = end-time.time()
                    return max(0.1, min(self.cfg.renew_interval, ttl/3))
                return self.cfg.renew_interval
            delay = renew_delay(claim)
            renew = time.monotonic() + delay
            if self.cfg.remote_skill:
                # Bound the handshake and listing by the next renewal and session deadline.
                timeout = min(10, delay / 3, self.cfg.session_timeout / 3)
                try:
                    if not isinstance(claim.get("session_token"), str):
                        raise MCPError("protocol")
                    scoped = Client(self.cfg.url, claim["session_token"], timeout=timeout)
                    scoped.connect()
                    skill_hash, claim["skill_size"] = scoped.dispatcher_skill()
                except (MCPError, OSError, ValueError, RecursionError):
                    log("skill_manifest_failed", run_id=run, runtime=runtime)
                    return self.settle(claim, "startup_failed", attempts, failure_outcome="startup_failed")
                if self.stop.is_set() or time.monotonic() >= deadline:
                    stopped = self.stop.is_set()
                    return self.settle(claim, "shutdown" if stopped else "session_timeout", attempts,
                                       failure_outcome="cancelled" if stopped else "timeout")
            else:
                skill_hash = claim_args["skill_version"]
            self.attempt(claim, "started", skill_version=skill_hash if self.cfg.remote_skill else None)
            log("attempt", run_id=run, runtime=runtime, attempt=attempts, skill_sha256=skill_hash)
            try:
                proc = self.product(runtime, commands[runtime], self.cfg, claim, skill_hash)
            except (OSError, ValueError):
                return self.settle(claim, "product_start_failed", attempts, failure_outcome="startup_failed")
            while proc.poll() is None:
                now = time.monotonic()
                if self.stop.is_set() or now >= deadline:
                    proc.close()
                    proc = None
                    return self.settle(claim, "shutdown" if self.stop.is_set() else "session_timeout", attempts,
                                       failure_outcome="cancelled" if self.stop.is_set() else "timeout")
                if now >= renew:
                    # On a transport error stop this attempt; lease expiry fences any late write.
                    refreshed = self.call("queue_renew", run_id=run, lease_token=claim["lease_token"])
                    delay = renew_delay(refreshed)
                    renew = time.monotonic() + delay
                self.stop.wait(min(0.25, max(0, deadline-now), max(0, renew-time.monotonic())))
            report = proc.result()
            proc.close()
            proc = None
            log("product_exit", run_id=run, **report)
            failure = report.get("cause", "session_ended_without_receipt")
            return self.settle(claim, failure, attempts, report=report)
        finally:
            if proc:
                proc.close()


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", default=os.getenv("DAISY_MCP_URL", "http://127.0.0.1:8090/mcp"))
    p.add_argument("--project", required=True)
    p.add_argument("--queue", choices=["messages"], default="messages")
    p.add_argument("--registry", default=os.getenv("DAISY_AGENT_REGISTRY"))
    p.add_argument("--remote-skill", action="store_true",
                   help="use v2 entries and the scoped dispatcher Skill advertised by Daisy MCP")
    p.add_argument("--check", action="store_true", help="validate local settings without launching or polling")
    p.add_argument("--owner", default=socket.gethostname()+"-"+uuid.uuid4().hex[:8])
    p.add_argument("--poll-interval", type=float, default=5)
    p.add_argument("--renew-interval", type=float, default=15)
    p.add_argument("--session-timeout", type=float, default=360)
    p.add_argument("--max-attempts", type=int, default=4)
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--temp-root", default=os.getenv("DAISY_SESSION_TMP"))
    p.add_argument("--once", action="store_true", help="handle at most one item; exit 0 on idle/completion")
    return p


def main():
    p = parser()
    cfg = p.parse_args()
    if min(cfg.concurrency,cfg.poll_interval,cfg.renew_interval,cfg.session_timeout,cfg.max_attempts) <= 0:
        p.error("intervals, capacity and attempt limit must be positive")
    try:
        default, entries = registry(cfg.registry, check=cfg.check)
        if cfg.check:
            skill = ({"skill_uri": DISPATCHER_SKILL_URI} if cfg.remote_skill else
                     {"skill_sha256": hashlib.sha256(SKILL.read_bytes()).hexdigest()})
            log("registry_ok", default=default, entries=list(entries), **skill)
            return 0
    except (OSError, ValueError, RecursionError):
        p.error("check --registry, file permissions, entry commands and dispatcher skill")
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        token = service_token()
        Client(cfg.url, token)
    except (OSError,ValueError) as exc:
        p.error(str(exc))
    def worker():
        mcp = None
        while not stop.is_set():
            try:
                if mcp is None:
                    mcp = Client(cfg.url, token)
                    mcp.connect()
                state = Runner(cfg, mcp, stop).once()
            except (OSError, ValueError, RecursionError):
                log("local_configuration_error")
                state = "unknown"
            except (MCPError, KeyError) as exc:
                log("service_error", code=exc.code if isinstance(exc,MCPError) else "bad_contract")
                mcp = None
                state = "unknown"
            if state != "idle" or cfg.once:
                log("poll_result",state=state)
            if cfg.once:
                return 0 if state in {"idle","completed","contended"} else 1
            # Back off after empty/error/release. Immediately drain another eligible item after success.
            if state != "completed":
                stop.wait(cfg.poll_interval)
        return 0
    if cfg.once or cfg.concurrency == 1:
        return worker()
    with ThreadPoolExecutor(max_workers=cfg.concurrency) as pool:
        jobs = [pool.submit(worker) for _ in range(cfg.concurrency)]
        return max(job.result() for job in jobs)


if __name__ == "__main__":
    raise SystemExit(main())
