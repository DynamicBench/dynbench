"""Offline 6-MCP-server enterprise environment for DevRev Enterprise-Bench 2.0.

Extracts the pinned read-only ``/assets/data.zip`` (Maple 2.0 enterprise dataset)
and ``/assets/mcp-servers.zip`` (6 official FastMCP servers: pm, crm, file-server,
cs, mail-server, calendar-server) inside the ephemeral ``--network none`` sandbox
container, launches one isolated worker subprocess per MCP server in parallel,
and exposes all upstream MCP tools with exact FastMCP schemas and execution.
"""
from __future__ import annotations

import json
import os
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

SERVICES: tuple[tuple[str, str], ...] = (
    ("pm", "pm"),
    ("crm", "crm"),
    ("file-server", "file-server"),
    ("cs", "cs"),
    ("mail-server", "mail-server"),
    ("calendar-server", "calendar-server"),
)

MAX_DATA_EXTRACT_BYTES = 1_200_000_000
MAX_SERVERS_EXTRACT_BYTES = 20_000_000
WORKER_STARTUP_TIMEOUT_S = 90.0
WORKER_CALL_TIMEOUT_S = 60.0
MAX_TOOL_RESULT_CHARS = 60_000


def _safe_extract_zip(zip_path: Path, dest_dir: Path, *, max_bytes: int, max_files: int = 2000) -> None:
    """Safely extract a zip archive rejecting symlinks, traversal, and zip bombs."""
    dest_resolved = dest_dir.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)
    total_bytes = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_files:
            raise ValueError(f"{zip_path.name}: too many zip entries ({len(infos)} > {max_files})")
        for info in infos:
            name = info.filename
            if not name or name.startswith("/") or "\\" in name or "\x00" in name:
                raise ValueError(f"{zip_path.name}: unsafe member path {name!r}")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise ValueError(f"{zip_path.name}: symlink member rejected: {name!r}")
            rel = Path(name)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"{zip_path.name}: path traversal rejected: {name!r}")
            target = (dest_resolved / rel).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise ValueError(f"{zip_path.name}: resolved target escapes destination: {name!r}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise ValueError(f"{zip_path.name}: uncompressed size exceeds {max_bytes} bytes")
                    dst.write(chunk)


def _readline_timeout(stream, timeout_s: float) -> str:
    deadline = time.monotonic() + timeout_s
    fd = stream.fileno()
    buf = bytearray()
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"MCP worker timed out after {timeout_s:.1f}s")
        ready, _, _ = select.select([fd], [], [], min(rem, 0.5))
        if not ready:
            continue
        chunk = os.read(fd, 1)
        if not chunk:
            break
        buf.extend(chunk)
        if chunk == b"\n":
            break
    return buf.decode("utf-8", "replace")


class EnvironmentInfrastructureError(RuntimeError):
    """Fatal backend MCP worker crash/timeout that must fail-closed as unscored."""

    fatal = True


class _WorkerHandle:
    def __init__(self, service: str, proc: subprocess.Popen):
        self.service = service
        self.proc = proc

    def _reap_returncode(self) -> int | None:
        rc = self.proc.poll()
        if rc is None:
            try:
                rc = self.proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                rc = self.proc.poll()
        return rc

    def _stderr_tail(self) -> str:
        if self.proc.stderr is None or self.proc.poll() is None:
            return ""
        try:
            return self.proc.stderr.read().decode("utf-8", "replace")[-400:]
        except Exception:
            return ""

    def request(self, payload: dict[str, Any], timeout_s: float = WORKER_CALL_TIMEOUT_S) -> dict[str, Any]:
        if self.proc.poll() is not None:
            err = self._stderr_tail()
            raise EnvironmentInfrastructureError(
                f"MCP worker {self.service!r} exited unexpectedly ({self.proc.returncode}): {err}"
            )
        assert self.proc.stdin is not None and self.proc.stdout is not None
        try:
            self.proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except OSError as exc:
            rc = self._reap_returncode()
            err = self._stderr_tail()
            raise EnvironmentInfrastructureError(
                f"MCP worker {self.service!r} pipe broken (returncode={rc}): {exc}; {err}"
            ) from exc
        try:
            line = _readline_timeout(self.proc.stdout, timeout_s).strip()
        except TimeoutError as exc:
            self.close()
            raise EnvironmentInfrastructureError(
                f"MCP worker {self.service!r} timed out after {timeout_s:.1f}s"
            ) from exc
        if not line:
            rc = self._reap_returncode()
            err = self._stderr_tail()
            raise EnvironmentInfrastructureError(
                f"MCP worker {self.service!r} exited unexpectedly ({rc}) without reply: {err}"
            )
        try:
            return json.loads(line)
        except ValueError as exc:
            raise EnvironmentInfrastructureError(
                f"MCP worker {self.service!r} returned invalid JSON: {line[:200]}"
            ) from exc

    def close(self) -> None:
        try:
            if self.proc.poll() is None and self.proc.stdin is not None:
                self.proc.stdin.write(b'{"op":"quit"}\n')
                self.proc.stdin.flush()
                self.proc.wait(timeout=2)
        except Exception:
            pass
        if self.proc.poll() is None:
            try:
                self.proc.kill()
                self.proc.wait(timeout=2)
            except Exception:
                pass


class Environment:
    def __init__(self, task: dict[str, Any]):
        self._workdir = Path(tempfile.mkdtemp(prefix="maple_eb_"))
        self._workers: dict[str, _WorkerHandle] = {}
        self._tool_route: dict[str, tuple[str, str]] = {}
        self.tools: list[dict[str, Any]] = []
        self._call_count = 0
        self._services_called: set[str] = set()
        self._task_slug = str((task.get("environment") or {}).get("task_slug") or "")

        try:
            data_zip = Path("/assets/data.zip")
            servers_zip = Path("/assets/mcp-servers.zip")
            if not data_zip.is_file():
                raise FileNotFoundError(f"missing mounted dataset archive: {data_zip}")
            if not servers_zip.is_file():
                raise FileNotFoundError(f"missing mounted MCP servers archive: {servers_zip}")

            data_dir = self._workdir / "data"
            servers_extract = self._workdir / "servers"
            _safe_extract_zip(data_zip, data_dir, max_bytes=MAX_DATA_EXTRACT_BYTES, max_files=2000)
            _safe_extract_zip(servers_zip, servers_extract, max_bytes=MAX_SERVERS_EXTRACT_BYTES, max_files=500)

            servers_root = servers_extract / "mcp-servers"
            if not servers_root.is_dir():
                servers_root = servers_extract

            worker_script = Path("/opt/mcp_worker.py")
            if not worker_script.is_file():
                worker_script = Path(__file__).resolve().parent / "env" / "mcp_worker.py"

            # Spawn all 6 upstream MCP server workers in parallel so startup stays fast.
            procs: list[tuple[str, subprocess.Popen]] = []
            for svc_name, subdir in SERVICES:
                svc_dir = servers_root / subdir
                if not svc_dir.is_dir():
                    raise FileNotFoundError(f"missing MCP server directory: {svc_dir}")
                proc = subprocess.Popen(
                    [sys.executable, str(worker_script), svc_name, str(svc_dir), str(servers_root), str(data_dir)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=str(svc_dir),
                )
                procs.append((svc_name, proc))

            seen_names: set[str] = set()
            for svc_name, proc in procs:
                handle = _WorkerHandle(svc_name, proc)
                self._workers[svc_name] = handle
                assert proc.stdout is not None
                line = _readline_timeout(proc.stdout, WORKER_STARTUP_TIMEOUT_S).strip()
                if not line:
                    stderr_tail = ""
                    if proc.stderr is not None:
                        try:
                            stderr_tail = proc.stderr.read().decode("utf-8", "replace")[-600:]
                        except Exception:
                            pass
                    raise RuntimeError(f"MCP worker {svc_name!r} failed to start: {stderr_tail}")
                init_msg = json.loads(line)
                if not init_msg.get("ready"):
                    raise RuntimeError(f"MCP worker {svc_name!r} not ready: {init_msg}")
                for tool in init_msg.get("tools") or []:
                    raw_name = str(tool["name"])
                    exposed = raw_name if raw_name not in seen_names else f"{svc_name.replace('-', '_')}__{raw_name}"
                    seen_names.add(exposed)
                    self._tool_route[exposed] = (svc_name, raw_name)
                    self.tools.append({
                        "name": exposed,
                        "description": f"[{svc_name}] {tool.get('description', '')}".strip(),
                        "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
                    })
        except Exception:
            self.close()
            raise

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        route = self._tool_route.get(name)
        if route is None:
            raise KeyError(f"unknown tool: {name!r}")
        svc_name, raw_name = route
        args = arguments if isinstance(arguments, dict) else {}
        reply = self._workers[svc_name].request({"op": "call", "name": raw_name, "arguments": args})
        self._call_count += 1
        self._services_called.add(svc_name)
        if not reply.get("ok"):
            raise RuntimeError(str(reply.get("error") or "tool call failed"))
        result = str(reply.get("result", ""))
        if len(result) > MAX_TOOL_RESULT_CHARS:
            result = result[:MAX_TOOL_RESULT_CHARS] + f"\n...[truncated; total {len(result)} chars]"
        return result

    def state(self) -> dict[str, Any]:
        return {
            "task_slug": self._task_slug,
            "tool_calls": self._call_count,
            "services_called": sorted(self._services_called),
            "tools_available": len(self.tools),
        }

    def close(self) -> None:
        for handle in list(self._workers.values()):
            handle.close()
        self._workers.clear()
        shutil.rmtree(self._workdir, ignore_errors=True)
