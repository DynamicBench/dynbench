"""``dynbench serve``: the tools in ``service.tools`` over MCP (stdio JSON-RPC) or a local HTTP API.

MCP: newline-delimited JSON-RPC 2.0 on stdin/stdout with ``initialize``, ``tools/list`` and
``tools/call`` (protocol revision 2025-06-18). Nothing else is written to stdout.

HTTP (binds 127.0.0.1 only): ``GET /tools``, ``POST /tools/<name>`` with a JSON body of arguments.
"""
from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .. import __version__
from .tools import SPECS, Tools, call

PROTOCOL = "2025-06-18"
MAX_HTTP_BODY = 10 * 1024 * 1024  # 10 MiB


def _tool_list() -> list[dict]:
    return [{"name": name, "description": desc, "inputSchema": schema} for name, (desc, schema) in SPECS.items()]


def handle(tools: Tools, message: dict) -> dict | None:
    """One JSON-RPC message in, one response out (None for notifications)."""
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method, ident = message.get("method"), message.get("id")
    if ident is None:
        return None
    try:
        if method == "initialize":
            result = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "dynbench", "version": __version__}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": _tool_list()}
        elif method == "tools/call":
            params = message.get("params") or {}
            try:
                value = call(tools, params.get("name"), params.get("arguments"))
                result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
                          "structuredContent": value if isinstance(value, dict) else {"items": value}, "isError": False}
            except (ValueError, RuntimeError, OSError, TypeError) as error:
                # Tool failures are results the agent should read, not protocol errors.
                result = {"content": [{"type": "text", "text": f"{type(error).__name__}: {error}"}], "isError": True}
        else:
            return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"unknown method {method}"}}
    except Exception as error:  # noqa: BLE001
        return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32603, "message": type(error).__name__}}
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def serve_mcp(tools: Tools, stdin=sys.stdin, stdout=sys.stdout) -> None:
    for line in stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            response = handle(tools, message)
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            stdout.flush()


def serve_http(tools: Tools, port: int) -> None:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body) -> None:
            data = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            if self.path == "/tools":
                return self._send(200, _tool_list())
            self._send(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            if not self.path.startswith("/tools/"):
                return self._send(404, {"error": "not found"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0 or length > MAX_HTTP_BODY:
                    return self._send(413 if length > MAX_HTTP_BODY else 400, {"error": "invalid Content-Length"})
                arguments = json.loads(self.rfile.read(length) or b"{}")
                self._send(200, call(tools, self.path[len("/tools/"):], arguments))
            except (ValueError, RuntimeError, OSError, TypeError) as error:
                self._send(400, {"error": f"{type(error).__name__}: {error}"})
            except Exception as error:  # noqa: BLE001
                self._send(500, {"error": type(error).__name__})

        def log_message(self, *args):  # keep request lines (and any query strings) out of the terminal
            return

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    finally:
        server.server_close()
