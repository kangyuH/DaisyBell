"""Create a new private service instance. Existing directories are never overwritten."""
import argparse
import json
import os
from pathlib import Path
import secrets


def build(directory, project, chat, identity, mentions, knowledge, port):
    if not 1 <= port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    directory.mkdir(mode=0o700)
    permissions = {"human":["read","notes","reruns","corrections","retries","dispatcher"], "ingress":[], "daemon":[]}
    tokens = {}
    for role, grants in permissions.items():
        token = secrets.token_urlsafe(32)
        (directory / (role + ".token")).write_text(token + "\n")
        tokens[token] = {"role":role, "actor":role, "projects":[project], "permissions":grants}
    config = {"db":str(directory/"data.sqlite3"), "host":"127.0.0.1", "port":port,
              "lease_seconds":90, "projects":{project:{"identity":identity,"chat_id":chat,
              "mentions":mentions,"knowledge":knowledge,"knowledge_version":"1"}}, "tokens":tokens}
    (directory/"config.json").write_text(json.dumps(config,ensure_ascii=False,indent=2)+"\n")
    return directory/"config.json"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory",type=Path)
    parser.add_argument("--project",required=True)
    parser.add_argument("--chat",required=True)
    parser.add_argument("--identity",required=True)
    parser.add_argument("--mention",action="append",required=True)
    parser.add_argument("--knowledge-file",type=Path)
    parser.add_argument("--port",type=int,default=8090)
    args=parser.parse_args()
    os.umask(0o077)
    knowledge=args.knowledge_file.read_text() if args.knowledge_file else ""
    print(build(args.directory.expanduser().resolve(),args.project,args.chat,args.identity,args.mention,knowledge,args.port))
