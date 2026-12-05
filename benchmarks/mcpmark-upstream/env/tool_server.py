"""tool-server/v1 runner for MCPMark offline MCP tool sandbox.

Matches DynBench's ``tool-server/v1`` protocol: reads ``{"script", "task"}`` on the first stdin
line, drops privileges to unprivileged uid 52005 (``mcpuser``), instantiates ``Environment(task)``,
serves ``tools`` / ``call`` / ``state`` requests over newline-delimited JSON, and cleanly closes
child MCP server / PostgreSQL processes on exit.
"""
from __future__ import annotations

import json
import os
import sys

UID = 52005


def main() -> None:
    first = json.loads(sys.stdin.readline())
    scope: dict = {"__name__": "environment"}
    exec(compile(first["script"], "environment.py", "exec"), scope)
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    os.environ["HOME"] = "/tmp/mcp_home"
    os.environ["TMPDIR"] = "/tmp"
    os.makedirs("/tmp/mcp_home", exist_ok=True)
    env = scope["Environment"](first["task"])
    out = sys.stdout
    try:
        out.write(json.dumps({"ready": True}) + "\n")
        out.flush()
        for line in sys.stdin:
            if not line.strip():
                continue
            request = json.loads(line)
            op = request["op"]
            if op == "tools":
                reply = {"tools": env.tools}
            elif op == "call":
                try:
                    result = env.call(request["name"], request["arguments"])
                    reply = {"ok": True, "result": result if isinstance(result, str) else json.dumps(result)}
                except Exception as error:
                    reply = {"ok": False, "error": f"{type(error).__name__}: {str(error)[:500]}"}
            elif op == "state":
                reply = {"state": env.state()}
            else:
                reply = {"ok": False, "error": f"unknown op {op}"}
            out.write(json.dumps(reply, default=str) + "\n")
            out.flush()
    finally:
        close_fn = getattr(env, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


if __name__ == "__main__":
    main()
