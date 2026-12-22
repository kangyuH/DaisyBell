"""Track independent review by feedback cycle. Keep reference IDs, not private messages."""

import argparse
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4


LIMIT = 3


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(packet):
    data = packet.read_bytes()
    require(data.strip(), "Empty review packet")
    return hashlib.sha256(data).hexdigest()


def save(path, rounds):
    # Single writer. Never truncate the previous record on an interrupted save.
    tmp = path.with_name(path.name + ".new")
    with tmp.open("x", encoding="utf-8") as stream:
        json.dump(rounds, stream, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def inspect(rounds):
    """Replay the ledger. Legacy records used submission number in the ticket."""
    require(isinstance(rounds, list) and rounds, "Invalid round history")
    cycle, disputes, state = 1, 0, None
    refs, tickets = set(), set()
    previous, modern = None, False
    for index, item in enumerate(rounds, 1):
        require(isinstance(item, dict) and state != "WAIT", "Incomplete prior round")
        if "feedback" in item:
            event = item["feedback"]
            require(previous and isinstance(event, dict) and event["after"] == previous,
                    "Feedback must reference the preceding decision")
            ref = event["ref"]
            require(isinstance(ref, str) and ref.strip() and ref == ref.strip()
                    and ref not in refs, "Missing or repeated human feedback reference")
            refs.add(ref)
            cycle, disputes = cycle + 1, 0
        require(disputes < LIMIT, "Round limit exceeded without human feedback")
        if "cycle" in item:
            modern = True
            require(type(item["cycle"]) is int and item["cycle"] == cycle, "Invalid cycle")
            number = disputes + 1
        else:
            require(not modern and cycle == 1 and index <= LIMIT, "Invalid legacy record")
            number = index
        ticket = item["ticket"]
        require(isinstance(ticket, str) and ticket.startswith(f"R{number}-")
                and ticket not in tickets and isinstance(item["reviewer"], str)
                and item["reviewer"].strip() and isinstance(item["digest"], str)
                and len(item["digest"]) == 64, "Invalid round")
        previous = ticket
        tickets.add(ticket)
        if "verdict" not in item:
            require("agree" not in item, "Incomplete round")
            state = "WAIT"
        else:
            require(item["verdict"] in ("PASS", "REVISE") and type(item["agree"]) is bool
                    and (not item["agree"] or item["verdict"] == "PASS"), "Invalid decision")
            if item["agree"]:
                state = "READY"
            else:
                disputes += 1
                state = "STOP" if disputes == LIMIT else "REVISE"
    return state, cycle, disputes


def run(args):
    path = args.state
    if args.action == "start":
        require(not path.exists(), "Task already started. Use status.")
        rounds = []
        cycle, disputes = 1, 0
    else:
        rounds = json.loads(path.read_text(encoding="utf-8-sig"))
        state, cycle, disputes = inspect(rounds)
        last = rounds[-1]
        if args.action == "status":
            return (f"{state} cycle={cycle} disagreements={disputes}/{LIMIT} "
                    f"{last['ticket']} {last['reviewer']}")

    require(path.resolve() != args.packet.resolve(), "Keep the packet separate")
    fingerprint = digest(args.packet)
    if args.action in ("start", "next", "feedback"):
        extra = {}
        if rounds:
            require(state != "WAIT", "Resolve the pending review first")
            if args.action == "feedback":
                require(last["ticket"] == args.after, "Feedback refers to a stale decision")
                require(last["digest"] != fingerprint, "Supply the revised review packet")
                extra["feedback"] = dict(ref=args.ref.strip(), after=args.after)
                cycle, disputes = cycle + 1, 0
            else:
                require(state != "STOP", "STOP: disagreement limit reached")
                require(state != "READY" or last["digest"] != fingerprint,
                        "Already approved. Use check.")
        ticket = f"R{disputes + 1}-{uuid4().hex[:12]}"
        rounds.append(dict(ticket=ticket, reviewer=args.reviewer, digest=fingerprint,
                           cycle=cycle, **extra))
        inspect(rounds)
        save(path, rounds)
        return f"WAIT {ticket} {args.reviewer}"

    require(last["digest"] == fingerprint, "Packet changed. Approval does not apply.")
    if args.action == "replace":
        require(state == "WAIT" and args.ticket == last["ticket"], "Not pending")
        require("replaced" not in last and args.reviewer != last["reviewer"],
                "One replacement with a fresh reviewer allowed")
        last["replaced"] = dict(ticket=last["ticket"], reviewer=last["reviewer"])
        prefix = last["ticket"].split("-", 1)[0]
        last.update(ticket=f"{prefix}-{uuid4().hex[:12]}", reviewer=args.reviewer)
        inspect(rounds)
        save(path, rounds)
        return f"WAIT {last['ticket']} {args.reviewer}"

    if args.action == "record":
        require(state == "WAIT", "Duplicate or late reply")
        require(args.reviewer == last["reviewer"], "Unexpected reviewer")
        fields = args.header.split()
        require(len(fields) == 3 and fields[:2] == ["WIKI", last["ticket"]]
                and fields[2] in ("PASS", "REVISE"), "Invalid or stale receipt")
        require(not args.agree or fields[2] == "PASS", "REVISE cannot be approved")
        last.update(verdict=fields[2], agree=args.agree)
        result, _, _ = inspect(rounds)
        save(path, rounds)
        return result

    require(args.action == "check" and state == "READY", "NOT READY")
    return f"READY {last['ticket']}"


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest="action", required=True)
    for name in ("start", "next", "feedback", "record", "replace", "check", "status"):
        cmd = actions.add_parser(name)
        cmd.add_argument("state", type=Path)
        if name != "status":
            cmd.add_argument("packet", type=Path)
        if name == "replace":
            cmd.add_argument("ticket", help="Pending ticket to invalidate after a failed launch")
        if name in ("start", "next", "feedback", "record", "replace"):
            cmd.add_argument("reviewer")
        if name == "feedback":
            cmd.add_argument("--after", required=True, help="Last decided ticket")
            cmd.add_argument("--ref", required=True, help="Unique user feedback locator, not text")
        if name == "record":
            cmd.add_argument("header", help="First line of the reviewer's final response")
            cmd.add_argument("--agree", action="store_true", help="Editor accepts this exact draft")
    try:
        print(run(cli.parse_args()))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        cli.exit(1, f"Review blocked: {exc}\n")


if __name__ == "__main__":
    main()
