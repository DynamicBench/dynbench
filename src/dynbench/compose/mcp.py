"""MCP servers as the tools of a ``tools`` interaction.

Composition::

    "interaction": {"type": "tools", "mcp_servers": [
        {"name": "files", "image": {"image": "<repo>@sha256:..."} | {"build": "benchmarks/<id>/mcp"},
         "command": ["python", "-m", "server"], "env": {"KEY": "value"}, "state_tool": "get_state"}], ...}

Each server runs in its own container for the episode (no network, read-only root, capabilities dropped, limits),
speaking MCP over stdio: newline-delimited JSON-RPC 2.0 (``initialize``, ``notifications/initialized``,
``tools/list`` with pagination, ``tools/call``). Its tools are offered to the model as ``<server>__<tool>``. A server
that needs the Internet waits for allow-listed egress (docs/arch/composable_tasks.md, phase 4).

``McpHost`` answers the same requests as the script sandbox (``tools`` / ``call`` / ``state``), so the episode loop,
controls and graders are shared. A server's optional ``state_tool`` is hidden from the model and refused if called;
after the episode it returns the server's state as JSON text, so ``env-state`` grades an interactive environment (a
game served over MCP: levels completed, actions used). ``state`` is ``{<server>: <state>}`` for servers that have one.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import time

from .tools import close_container_proc, json_pipe_readline, json_pipe_send

_LOG = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"
NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


ALLOWED_MCP_NETWORKS = frozenset({"none", "allowlist"})
SAFE_MCP_NET_NAME = re.compile(r"dynbench-[a-z0-9][a-z0-9-]{0,47}")
_SAFE_ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MAX_TOOL_PAGES = 100


class McpServer:
    def __init__(self, name: str, image: str, command: list[str], env: dict, container: str, docker: str = "docker",
                 state_tool: str | None = None, network: str = "none", network_name: str = "dynbench-egress",
                 timeout: int = 120):
        if not NAME.fullmatch(name) or "__" in name:
            raise ValueError(f"MCP server name {name!r}: letters, digits, '-' or '_', no '__'")
        if network not in ALLOWED_MCP_NETWORKS:
            raise ValueError(f"MCP server network {network!r} must be one of {sorted(ALLOWED_MCP_NETWORKS)}")
        if network == "allowlist" and (not isinstance(network_name, str) or not SAFE_MCP_NET_NAME.fullmatch(network_name)):
            raise ValueError(f"MCP server network_name {network_name!r} must match dynbench-<name>")
        self.name, self.container, self.docker, self._id, self.timeout = name, container, docker, 0, timeout
        self.state_tool = state_tool
        self.proc = None
        self._buf = bytearray()
        docker_net = network_name if network == "allowlist" else "none"
        args = [docker, "run", "-i", "--rm", "--name", container, "--network", docker_net, "--read-only",
                "--tmpfs", "/tmp:rw,nosuid,size=128m", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--pids-limit", "256", "--memory", "1g", "--cpus", "1"]
        for key, value in env.items():
            if not isinstance(key, str) or not _SAFE_ENV.fullmatch(key) or not isinstance(value, str):
                raise ValueError(f"Invalid MCP server environment entry: {key!r}")
            args += ["-e", f"{key}={value}"]
        # The command replaces the image's entrypoint, so any image (with any ENTRYPOINT) can serve MCP.
        # Unbuffered binary pipes avoid io.TextIOWrapper userspace-buffering deadlocks with select.select().
        self.proc = subprocess.Popen(args + ["--entrypoint", command[0], image, *command[1:]],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, bufsize=0)
        try:
            self.rpc("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                    "clientInfo": {"name": "dynbench", "version": "1"}})
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException:
            self.close()
            raise

    def _send(self, message: dict) -> None:
        json_pipe_send(self.proc, message)

    def _readline_until(self, deadline: float, method: str) -> str:
        return json_pipe_readline(
            self.proc, self._buf, deadline,
            f"MCP server {self.name} timed out on {method} after {self.timeout}s",
        )

    def rpc(self, method: str, params: dict) -> dict:
        self._id += 1
        self._send({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while True:  # skip server notifications and log lines until our response arrives
            line = self._readline_until(deadline, method)
            if not line:
                rc = self.proc.poll()
                raise RuntimeError(f"MCP server {self.name} stopped unexpectedly (exit={rc})")
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("id") == self._id:
                if "error" in message:
                    raise RuntimeError(f"MCP {method} error: {json.dumps(message['error'])[:300]}")
                return message["result"]

    def tools(self) -> list[dict]:
        out, cursor, seen = [], None, set()
        for _ in range(_MAX_TOOL_PAGES):
            result = self.rpc("tools/list", {"cursor": cursor} if cursor else {})
            out += result.get("tools", [])
            cursor = result.get("nextCursor")
            if not cursor:
                return out
            if cursor in seen:
                raise RuntimeError(f"MCP server {self.name}: cyclic tools/list cursor {cursor!r}")
            seen.add(cursor)
        raise RuntimeError(f"MCP server {self.name}: tools/list exceeded {_MAX_TOOL_PAGES} pages")

    def call(self, tool: str, arguments: dict) -> dict:
        result = self.rpc("tools/call", {"name": tool, "arguments": arguments})
        text = "\n".join(part.get("text", "") if part.get("type") == "text" else json.dumps(part)
                         for part in result.get("content", []))
        return {"ok": not result.get("isError"), "result": text} if not result.get("isError") else \
            {"ok": False, "error": text}

    def close(self) -> None:
        close_container_proc(self.proc, self.docker, self.container)


class McpHost:
    """Several MCP servers behind the sandbox request interface; tools are namespaced ``<server>__<tool>``."""

    def __init__(self, servers: list[McpServer]):
        self.servers = {s.name: s for s in servers}

    def request(self, message: dict) -> dict:
        op = message["op"]
        if op == "tools":
            return {"tools": [{"name": f"{name}__{t['name']}", "description": t.get("description", ""),
                               "parameters": t.get("inputSchema") or {"type": "object", "properties": {}}}
                              for name, server in self.servers.items() for t in server.tools()
                              if t["name"] != server.state_tool]}
        if op == "call":
            server, _, tool = message["name"].partition("__")
            if server not in self.servers or not tool or tool == self.servers[server].state_tool:
                return {"ok": False, "error": f"unknown tool {message['name']}"}
            try:
                return self.servers[server].call(tool, message["arguments"])
            except RuntimeError as error:
                return {"ok": False, "error": str(error)[:500]}
        if op == "state":
            state = {}
            for name, server in self.servers.items():
                if server.state_tool:
                    out = server.call(server.state_tool, {})
                    if not out["ok"]:
                        raise RuntimeError(f"MCP server {name}: {server.state_tool} failed: {out['error'][:300]}")
                    state[name] = json.loads(out["result"])
            return {"state": state}
        return {"ok": False, "error": f"unknown op {op}"}

    def close(self) -> None:
        for name, server in self.servers.items():
            try:
                server.close()
            except Exception as exc:
                _LOG.warning("MCP server %r close() failed: %s", name, exc)
