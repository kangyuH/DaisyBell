"""Native Cursor workspace hook for a dispatcher that needs only its role and scoped MCP tools."""
import json
from pathlib import Path
import sys


def decision(event, workspace):
    phase = event.get("hook_event_name")
    name = str(event.get("tool_name", ""))
    if phase == "beforeMCPExecution":
        return event.get("mcp_server_name") == "daisy"
    if name.startswith("MCP:") or name.lower().startswith("mcp__daisy__"):
        return True
    if name in {"ToolSearch", "ListMcpResources"}:
        return True
    if name.lower() in {"read","readfile","read_file"}:
        arg = event.get("tool_input", {})
        if isinstance(arg, dict):
            raw = arg.get("path") or arg.get("file_path") or arg.get("target_file")
            if isinstance(raw, str):
                target = (workspace / raw).resolve()
                return target in {(workspace / ".cursor/skills/dispatcher/SKILL.md").resolve(),
                                  (workspace / ".cursor/rules/dispatch-run.mdc").resolve()}
    return False


if __name__ == "__main__":
    event = json.load(sys.stdin)
    ok = decision(event, Path(sys.argv[1]))
    print(json.dumps({"permission":"allow"} if ok else {"permission":"deny",
        "agent_message":"Use the scoped Daisy MCP tools and the loaded dispatcher skill for this batch."}))
