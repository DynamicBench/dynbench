"""Isolated per-service FastMCP stdio worker for DevRev Enterprise-Bench 2.0.

Each of the 6 official MCP servers (pm, crm, file-server, cs, mail-server,
calendar-server) imports sibling modules named ``server.py`` / ``schema.py``.
Running each service in its own lightweight subprocess prevents ``sys.modules``
collisions and uses FastMCP's in-memory ``Client(mcp)`` transport so every
middleware, schema, and tool handler runs with 100% upstream fidelity inside
a ``--network none`` container.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any

MAX_RESULT_CHARS = 60_000


def _extract_text(result: Any) -> str:
    """Normalize a FastMCP CallToolResult / content list into bounded UTF-8 text."""
    blocks = getattr(result, "content", None)
    if blocks is None and isinstance(result, list):
        blocks = result
    if blocks is not None:
        parts: list[str] = []
        for item in blocks:
            text = getattr(item, "text", None)
            if text is not None:
                parts.append(str(text))
            else:
                parts.append(str(item))
        out = "\n".join(parts)
    elif getattr(result, "data", None) is not None:
        data = result.data
        out = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, default=str)
    else:
        out = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    if len(out) > MAX_RESULT_CHARS:
        out = out[:MAX_RESULT_CHARS] + f"\n...[truncated; total {len(out)} chars]"
    return out


def _clean_schema(schema: dict[str, Any] | None) -> dict[str, Any]:
    """Return an OpenAI-compatible JSON Schema object for tool calling."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    out = dict(schema)
    out.setdefault("type", "object")
    out.setdefault("properties", {})
    return out


async def _serve(service: str, server_dir: str, servers_root: str, data_dir: str) -> None:
    os.environ["DATA_DIR"] = data_dir
    sys.path.insert(0, servers_root)
    sys.path.insert(0, server_dir)

    # Redirect any startup prints from upstream loaders away from our JSON-RPC stdout.
    real_stdout = sys.stdout
    sys.stdout = sys.stderr
    try:
        mod = importlib.import_module("mcp_server")
        for loader_name in ("_load_data", "_ensure_loaded", "load_data", "setup_db"):
            loader = getattr(mod, loader_name, None)
            if callable(loader):
                loader()
                break
        mcp_app = getattr(mod, "mcp")
        from fastmcp import Client

        async with Client(mcp_app) as client:
            raw_tools = await client.list_tools()
            tools = []
            for t in raw_tools:
                tools.append({
                    "name": str(t.name),
                    "description": str(t.description or f"{service} tool {t.name}"),
                    "parameters": _clean_schema(getattr(t, "inputSchema", None)),
                })

            real_stdout.write(json.dumps({"ready": True, "service": service, "tools": tools}) + "\n")
            real_stdout.flush()

            loop = asyncio.get_running_loop()
            while True:
                line = await loop.run_in_executor(None, sys.stdin.readline)
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                    op = req.get("op")
                    if op == "call":
                        tname = str(req["name"])
                        args = req.get("arguments")
                        if not isinstance(args, dict):
                            args = {}
                        res = await client.call_tool(tname, args, raise_on_error=False)
                        text = _extract_text(res)
                        is_err = bool(getattr(res, "is_error", False))
                        if is_err:
                            reply = {"ok": False, "error": text[:1000]}
                        else:
                            reply = {"ok": True, "result": text}
                    elif op == "quit":
                        real_stdout.write(json.dumps({"ok": True}) + "\n")
                        real_stdout.flush()
                        break
                    else:
                        reply = {"ok": False, "error": f"unknown worker op: {op!r}"}
                except Exception as exc:
                    reply = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:500]}"}
                real_stdout.write(json.dumps(reply, ensure_ascii=False, default=str) + "\n")
                real_stdout.flush()
    finally:
        sys.stdout = real_stdout


def main() -> None:
    if len(sys.argv) != 5:
        raise SystemExit("usage: mcp_worker.py <service> <server_dir> <servers_root> <data_dir>")
    service, server_dir, servers_root, data_dir = sys.argv[1:5]
    if not Path(server_dir).is_dir() or not Path(data_dir).is_dir():
        raise SystemExit(f"missing server_dir={server_dir!r} or data_dir={data_dir!r}")
    asyncio.run(_serve(service, server_dir, servers_root, data_dir))


if __name__ == "__main__":
    main()
