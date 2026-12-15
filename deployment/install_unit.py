"""Install one user service on this machine using a private configuration or environment file."""
import argparse
import os
from pathlib import Path
import subprocess
import sys


def quote(value):
    value = str(value)
    if any(ord(c)<32 for c in value):
        raise ValueError("invalid character in service argument")
    return '"' + value.replace("\\","\\\\").replace('"','\\"').replace("%","%%").replace("$","$$") + '"'


def install(args):
    root=Path(__file__).resolve().parents[1]
    executable=Path(sys.executable).resolve()
    cmd=[str(executable),"-B","-m"]
    if getattr(args, "remote_skill", False) and args.component != "dispatcher":
        raise ValueError("--remote-skill requires dispatcher")
    if args.component=="service":
        if not args.config or not args.config.is_file():
            raise ValueError("service requires --config")
        cmd+=["daisy_v2.server","--config",str(args.config.resolve())]
    elif args.component=="dispatcher":
        if not args.project or not args.env_file or not args.registry:
            raise ValueError("dispatcher requires --project, --env-file and --registry")
        cmd+=["daisy_agent.daemon","--project",args.project,"--registry",str(args.registry.resolve())]
        if getattr(args, "remote_skill", False):
            cmd.append("--remote-skill")
        subprocess.run([*cmd,"--check"],cwd=root,check=True)
    else:
        if not all((args.identity,args.url,args.token_file,args.spool)):
            raise ValueError("ingress requires --identity, --url, --token-file and --spool")
        cmd+=["daisy_lark.consumer","--identity",args.identity,"--service",args.url,
              "--token-file",str(args.token_file.resolve()),"--spool",str(args.spool.resolve())]
    lines=["[Unit]","Description=Daisy V2 "+args.component,"After=network.target","",
           "[Service]","Type=simple","WorkingDirectory="+str(root).replace("%","%%"),
           "Environment=PYTHONUNBUFFERED=1","UMask=0077","NoNewPrivileges=yes"]
    if args.env_file:
        if not args.env_file.is_file():
            raise ValueError("private environment file missing")
        lines.append("EnvironmentFile="+str(args.env_file.resolve()).replace("%","%%"))
    lines+=["ExecStart="+" ".join(quote(x) for x in cmd),"Restart=on-failure","RestartSec=5",
            "TimeoutStopSec=20","","[Install]","WantedBy=default.target",""]
    if args.check:
        return
    config_home=os.environ.get("XDG_CONFIG_HOME") or Path.home()/".config"
    units=Path(config_home)/"systemd"/"user"
    units.mkdir(parents=True,exist_ok=True)
    name=f"daisy-v2-{args.component}.service"
    unit=units/name
    unit.write_text("\n".join(lines))
    subprocess.run(["systemctl","--user","daemon-reload"],check=True)
    subprocess.run(["systemctl","--user","enable",name],check=True)
    subprocess.run(["systemctl","--user","restart",name],check=True)
    print(name)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("component",choices=["service","dispatcher","ingress"])
    parser.add_argument("--config",type=Path)
    parser.add_argument("--env-file",type=Path)
    parser.add_argument("--registry",type=Path)
    parser.add_argument("--remote-skill",action="store_true",help="use MCP dispatcher skills with v2 entries")
    parser.add_argument("--check",action="store_true",help="validate arguments without writing or starting a unit")
    parser.add_argument("--project")
    parser.add_argument("--identity")
    parser.add_argument("--url")
    parser.add_argument("--token-file",type=Path)
    parser.add_argument("--spool",type=Path)
    install(parser.parse_args())
