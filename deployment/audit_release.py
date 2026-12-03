"""Audit the Git index and this branch's reachable history against private release exclusions.

Only paths and check labels are emitted. Terms or identifiers supplied in private
files are never printed. This is a screening aid alongside human source review.
"""
import argparse
from collections import defaultdict
from functools import lru_cache
import json
from pathlib import Path
import re
import subprocess


def git(*args):
    return subprocess.check_output(["git", *args])


@lru_cache(maxsize=64)
def blob(oid):
    return git("cat-file", "blob", oid)


def objects():
    entries = {}
    for line in git("ls-files", "--stage", "-z").decode().split("\0"):
        if line:
            meta, path = line.split("\t", 1)
            mode, oid, stage = meta.split()
            if stage != "0" or mode not in {"100644", "100755"}:
                raise ValueError("Unexpected index mode or stage at " + path)
            entries[oid, path] = None
    for line in git("rev-list", "--objects", "HEAD").decode().splitlines():
        oid, _, path = line.partition(" ")
        if path:
            entries[oid, path] = None
    return entries


FILE_RISK = re.compile(r"(?:^|/)(?:\.env(?:\..*)?|node_modules|__pycache__|private)(?:/|$)|"
                       r"\.(?:pem|key|token|sqlite3?|db|jsonl|tar|gz|zip|bundle)(?:$|-)", re.I)
SECRETS = re.compile(r"-----BEGIN [^-\n]*PRIVATE KEY-----|(?:gh[pousr]_|github_pat_|sk-)[A-Za-z0-9_\-]{24,}")
IDS = re.compile(r"\b(?:ou|oc|om)_[a-zA-Z0-9]{14,}\b")
URL_CREDENTIAL = re.compile(r"https?://[a-zA-Z0-9._~-]+:[a-zA-Z0-9%._~-]+@")


def private_phrases(directory):
    if not directory:
        return set()
    data = json.loads((directory / "reference.json").read_text())
    parts = [m.get("text", "") for m in data["messages"]]
    parts.extend(t.get("title", "") for t in data["seed"])
    for batch in data["batches"]:
        parts.extend(e.get("body", "") for e in batch["events"])
        parts.extend(t.get("title", "") for t in batch["changes"])
    handbook = directory / "handbook.md"
    if handbook.is_file():
        parts.extend(handbook.read_text().splitlines())
    phrases = set()
    for part in parts:
        for line in part.splitlines():
            line = line.strip()
            if len(line) >= 12 and any(ch.isalnum() for ch in line):
                phrases.add(line[:60])
                if len(line) > 90:
                    phrases.add(line[-60:])
    return phrases


def audit(terms, messages, reference):
    blocked = {s.strip().casefold() for s in terms if s.strip()}
    private_ids = set()
    if messages:
        with messages.open(encoding="utf-8") as stream:
            for line in stream:
                obj=json.loads(line)
                private_ids.update(IDS.findall(line))
                for k in ("id", "chat_id", "root_id", "thread_id", "reply_to"):
                    v=obj.get(k)
                    if isinstance(v,str) and len(v)>=14:
                        private_ids.add(v)
    phrases = private_phrases(reference)
    hits=defaultdict(set)
    checked=0
    for oid, path in objects():
        if git("cat-file","-t",oid).strip()!=b"blob":
            continue
        checked+=1
        if FILE_RISK.search(path):
            hits[path].add("sensitive file type")
        try:
            body=blob(oid).decode("utf-8")
        except UnicodeDecodeError:
            hits[path].add("binary requires separate review")
            continue
        if any(w in (path+"\n"+body).casefold() for w in blocked):
            hits[path].add("private release term")
        if any(v in body for v in private_ids):
            hits[path].add("original private platform identifier")
        if any(v in body for v in phrases):
            hits[path].add("private reference text")
        if SECRETS.search(body) or URL_CREDENTIAL.search(body):
            hits[path].add("possible credential")
    for path, labels in sorted(hits.items()):
        print(path, ", ".join(sorted(labels)))
    print(f"{checked} blob/path pairs reviewed, {len(hits)} paths flagged")
    return not hits


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--terms", type=Path, help="private newline-separated exclusion terms")
    parser.add_argument("--messages", type=Path, help="private reference message file for identifier matching")
    parser.add_argument("--reference",type=Path,help="private projection and handbook directory for text screening")
    args=parser.parse_args()
    terms=args.terms.read_text().splitlines() if args.terms else []
    raise SystemExit(0 if audit(terms,args.messages,args.reference) else 1)
