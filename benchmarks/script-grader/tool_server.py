"""tool-server/v1: the tools of one episode, served from a pinned environment script.

Started with ``docker exec -i <container> python /opt/tool_server.py``. The first stdin line is
``{"script": <python source>, "task": {...}}``; the script defines

    class Environment:
        def __init__(self, task): ...           # task = the task's environment data (never the grading reference)
        tools: list[dict]                       # [{"name", "description", "parameters": JSON Schema}]
        def call(self, name, arguments): ...    # -> str (shown to the model); raise to report a tool error
        def state(self): ...                    # -> JSON-serialisable state for env-state grading

After that the server drops to uid 52005 and answers one JSON line per request:
``{"op": "tools"}`` -> ``{"tools": [...]}``; ``{"op": "call", "name", "arguments"}`` -> ``{"ok": true, "result": str}``
or ``{"ok": false, "error": str}``; ``{"op": "state"}`` -> ``{"state": ...}``. The container has no network.
"""
import json
import os
import sys

UID = 52005


def main():
    first = json.loads(sys.stdin.readline())
    scope = {"__name__": "environment"}
    exec(compile(first["script"], "environment.py", "exec"), scope)
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    env = scope["Environment"](first["task"])
    out = sys.stdout
    out.write(json.dumps({"ready": True}) + "\n")
    out.flush()
    for line in sys.stdin:
        request = json.loads(line)
        op = request["op"]
        if op == "tools":
            reply = {"tools": env.tools}
        elif op == "call":
            try:
                result = env.call(request["name"], request["arguments"])
                reply = {"ok": True, "result": result if isinstance(result, str) else json.dumps(result)}
            except Exception as error:  # a tool error is shown to the model, as a real API would
                reply = {"ok": False, "error": f"{type(error).__name__}: {str(error)[:500]}"}
        elif op == "state":
            reply = {"state": env.state()}
        else:
            reply = {"ok": False, "error": f"unknown op {op}"}
        out.write(json.dumps(reply, default=str) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
