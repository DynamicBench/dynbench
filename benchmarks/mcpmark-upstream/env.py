"""MCPMark offline MCP tool sandbox (eval-sys/mcpmark, Apache-2.0).

Runs the real official MCP servers inside an isolated ``--network none --read-only``
container as unprivileged uid 52005:

- ``filesystem`` (40 tasks): extracts the pinned upstream ``/assets/workspace.zip`` into
  ``/tmp/workspace`` (preserving ZipInfo timestamps) and serves
  ``@modelcontextprotocol/server-filesystem@2025.12.18`` over stdio JSON-RPC 2.0.
- ``postgres`` (31 tasks): starts an ephemeral local PostgreSQL 17 (+ pgvector) cluster in
  ``/tmp/pgdata``, restores the pinned ``/assets/db.backup`` (or runs upstream
  ``prepare_environment.py`` for ``security`` / ``vectors`` tasks), and serves
  ``postgres-mcp==0.3.0 --access-mode=unrestricted`` over stdio JSON-RPC 2.0.

Zero-leak isolation: no ``verify.py``, ``customer_data.pkl``, ``ground_truth.sql``, or
grading reference ever enters this container. At episode end, ``state()`` emits a bounded
workspace or database snapshot under ``deliverables["mcpmark_state.json"]`` for the
separate ``--network none`` grader container.
"""
from __future__ import annotations

import base64
import calendar
import json
import os
import select
import shutil
import struct
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

WORKSPACE = Path("/tmp/workspace")
PGDATA = Path("/tmp/pgdata")
PGRUN = Path("/tmp/pgrun")
PGLOG = Path("/tmp/pg.log")
PG_PORT = "5432"
PG_USER = "postgres"
PG_PASS = "password"

PROTOCOL_VERSION = "2025-06-18"
MAX_FS_FILES = 2500
MAX_INLINE_FILE_BYTES = 512 * 1024
MAX_TOTAL_INLINE_BYTES = 16 * 1024 * 1024
MAX_PG_DUMP_BYTES = 64 * 1024 * 1024


class _StdioMcpClient:
    """Minimal newline-delimited JSON-RPC 2.0 client over stdio for local MCP servers."""

    def __init__(self, command: list[str], *, env: dict[str, str] | None = None, timeout: int = 60):
        self.timeout = timeout
        self._id = 0
        self._buf = bytearray()
        proc_env = dict(os.environ)
        if env:
            proc_env.update(env)
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=proc_env,
            bufsize=0,
        )
        try:
            self.rpc(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "dynbench-mcpmark", "version": "1.0"},
                },
            )
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException:
            self.close()
            raise

    def _send(self, msg: dict[str, Any]) -> None:
        raw = (json.dumps(msg) + "\n").encode("utf-8")
        assert self.proc.stdin is not None
        self.proc.stdin.write(raw)
        self.proc.stdin.flush()

    def _readline(self, deadline: float, method: str) -> str:
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                line = bytes(self._buf[: nl + 1])
                del self._buf[: nl + 1]
                return line.decode("utf-8", "replace")
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"MCP {method} timed out after {self.timeout}s")
            ready, _, _ = select.select([fd], [], [], rem)
            if not ready:
                raise TimeoutError(f"MCP {method} timed out after {self.timeout}s")
            chunk = os.read(fd, 65536)
            if not chunk:
                if self._buf:
                    line = bytes(self._buf)
                    self._buf.clear()
                    return line.decode("utf-8", "replace")
                return ""
            self._buf.extend(chunk)

    def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._id += 1
        self._send({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while True:
            line = self._readline(deadline, method)
            if not line:
                raise RuntimeError(f"MCP server exited during {method} (rc={self.proc.poll()})")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == self._id:
                if "error" in msg:
                    raise RuntimeError(f"MCP {method} error: {json.dumps(msg['error'])[:400]}")
                return msg.get("result") or {}

    def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            res = self.rpc("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(res.get("tools") or [])
            cursor = res.get("nextCursor")
            if not cursor:
                break
        normalized: list[dict[str, Any]] = []
        for t in tools:
            schema = dict(t.get("inputSchema") or {"type": "object", "properties": {}})
            schema.pop("$schema", None)
            if "type" not in schema:
                schema["type"] = "object"
            if schema.get("type") == "object" and "properties" not in schema:
                schema["properties"] = {}
            normalized.append(
                {
                    "name": t["name"],
                    "description": t.get("description") or "",
                    "parameters": schema,
                }
            )
        return normalized

    def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        res = self.rpc("tools/call", {"name": name, "arguments": arguments})
        parts = []
        for item in res.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
        text = "\n".join(parts)
        if res.get("isError"):
            raise RuntimeError(text[:800] or f"tool {name} returned error")
        return text

    def close(self) -> None:
        if self.proc is not None:
            try:
                if self.proc.stdin and not self.proc.stdin.closed:
                    self.proc.stdin.close()
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
                except Exception:
                    pass


def _zip_member_mtime(info: zipfile.ZipInfo) -> float:
    """Return Unix mtime from ZIP 0x5455 (UT) extra field if present, else DOS date_time as UTC."""
    extra = info.extra
    pos = 0
    end = len(extra)
    while pos + 4 <= end:
        header_id, data_size = struct.unpack_from("<HH", extra, pos)
        data_start = pos + 4
        data_end = data_start + data_size
        if data_end > end:
            break
        if header_id == 0x5455 and data_size >= 5:
            flags = extra[data_start]
            if flags & 0x01:
                return float(struct.unpack_from("<I", extra, data_start + 1)[0])
        pos = data_end
    return float(calendar.timegm(info.date_time + (0, 0, 0)))


def _extract_workspace_zip(zip_path: Path, dest_dir: Path) -> None:
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        valid_infos = [
            info
            for info in zf.infolist()
            if info.filename
            and not info.filename.startswith("__MACOSX/")
            and "/__MACOSX/" not in info.filename
            and not Path(info.filename).name.startswith("._")
        ]
        top_names = {info.filename.split("/", 1)[0] for info in valid_infos if info.filename}
        strip_prefix = next(iter(top_names)) + "/" if len(top_names) == 1 else ""
        dir_times: list[tuple[Path, float]] = []
        for info in valid_infos:
            rel = info.filename
            if strip_prefix and rel.startswith(strip_prefix):
                rel = rel[len(strip_prefix) :]
            rel = rel.lstrip("/")
            if not rel:
                continue
            parts = Path(rel).parts
            if any(p in ("..", "") for p in parts):
                continue
            target = (dest_dir / rel).resolve()
            root_resolved = dest_dir.resolve()
            if target != root_resolved and not target.is_relative_to(root_resolved):
                continue
            ts = _zip_member_mtime(info)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                dir_times.append((target, ts))
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(info))
                os.utime(target, (ts, ts))
        for dpath, ts in sorted(dir_times, key=lambda item: -len(item[0].parts)):
            if dpath.exists():
                os.utime(dpath, (ts, ts))


def _snapshot_workspace(root: Path) -> dict[str, Any]:
    root_res = root.resolve()
    dirs: list[str] = []
    files: list[dict[str, Any]] = []
    inline_total = 0
    file_count = 0
    for cur, dirnames, filenames in os.walk(root_res):
        dirnames.sort()
        filenames.sort()
        cur_p = Path(cur)
        for dn in dirnames:
            dp = cur_p / dn
            if dp.is_symlink():
                continue
            dirs.append(dp.relative_to(root_res).as_posix())
        for fn in filenames:
            fp = cur_p / fn
            if fp.is_symlink():
                continue
            file_count += 1
            if file_count > MAX_FS_FILES:
                return {"error": f"too_many_files:{file_count}"}
            st = fp.stat()
            rel = fp.relative_to(root_res).as_posix()
            entry: dict[str, Any] = {"path": rel, "size": st.st_size, "mtime": st.st_mtime}
            if st.st_size <= MAX_INLINE_FILE_BYTES and inline_total + st.st_size <= MAX_TOTAL_INLINE_BYTES:
                data = fp.read_bytes()
                inline_total += len(data)
                entry["b64"] = base64.b64encode(data).decode("ascii")
            else:
                entry["sparse"] = True
            files.append(entry)
    return {"dirs": dirs, "files": files}


class Environment:
    def __init__(self, task: dict[str, Any]):
        self.cfg = dict(task.get("environment") or {})
        self.service = str(self.cfg.get("service") or "filesystem")
        self.db_name = str(self.cfg.get("db_name") or "mcpmark_task")
        self._mcp: _StdioMcpClient | None = None
        self._pg_started = False
        self.tools: list[dict[str, Any]] = []

        if self.service == "filesystem":
            self._init_filesystem()
        elif self.service == "postgres":
            self._init_postgres()
        else:
            raise ValueError(f"unsupported mcpmark service: {self.service!r}")

    def _init_filesystem(self) -> None:
        zip_path = Path("/assets/workspace.zip")
        if not zip_path.is_file():
            raise FileNotFoundError(f"missing mounted filesystem archive: {zip_path}")
        _extract_workspace_zip(zip_path, WORKSPACE)
        server_js = "/usr/local/lib/node_modules/@modelcontextprotocol/server-filesystem/dist/index.js"
        self._mcp = _StdioMcpClient(["node", server_js, str(WORKSPACE)], timeout=60)
        self.tools = self._mcp.list_tools()

    def _pg_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PGPASSWORD"] = PG_PASS
        env["POSTGRES_HOST"] = "127.0.0.1"
        env["POSTGRES_PORT"] = PG_PORT
        env["POSTGRES_DATABASE"] = self.db_name
        env["POSTGRES_USERNAME"] = PG_USER
        env["POSTGRES_PASSWORD"] = PG_PASS
        return env

    def _init_postgres(self) -> None:
        for p in (PGDATA, PGRUN):
            if p.exists():
                shutil.rmtree(p)
        PGRUN.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["initdb", "-D", str(PGDATA), "-U", PG_USER, "--auth=trust", "--no-sync"],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        pg_opts = (
            f"-k {PGRUN} -h 127.0.0.1 -p {PG_PORT} "
            "-c fsync=off -c full_page_writes=off -c synchronous_commit=off "
            "-c wal_level=minimal -c max_wal_senders=0 "
            "-c shared_buffers=128MB -c work_mem=64MB -c maintenance_work_mem=64MB "
            "-c max_parallel_workers_per_gather=0 -c dynamic_shared_memory_type=mmap"
        )
        subprocess.run(
            ["pg_ctl", "-D", str(PGDATA), "-o", pg_opts, "-l", str(PGLOG), "start"],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self._pg_started = True
        env = self._pg_env()
        subprocess.run(
            [
                "psql",
                "-h", "127.0.0.1",
                "-p", PG_PORT,
                "-U", PG_USER,
                "-d", "postgres",
                "-v", "ON_ERROR_STOP=1",
                "-c", f"ALTER USER {PG_USER} WITH PASSWORD '{PG_PASS}';",
            ],
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        subprocess.run(
            ["createdb", "-h", "127.0.0.1", "-p", PG_PORT, "-U", PG_USER, self.db_name],
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        backup_path = Path("/assets/db.backup")
        if backup_path.is_file():
            res = subprocess.run(
                [
                    "pg_restore",
                    "-h", "127.0.0.1",
                    "-p", PG_PORT,
                    "-U", PG_USER,
                    "-d", self.db_name,
                    "--no-owner",
                    "--no-privileges",
                    str(backup_path),
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=180,
            )
            if res.returncode not in (0, 1):
                raise RuntimeError(f"pg_restore failed ({res.returncode}): {res.stderr[-400:]}")
            subprocess.run(
                [
                    "psql",
                    "-h", "127.0.0.1",
                    "-p", PG_PORT,
                    "-U", PG_USER,
                    "-d", self.db_name,
                    "-c", "ANALYZE;",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
        elif self.cfg.get("prepare_py"):
            if self.cfg.get("enable_pgvector"):
                subprocess.run(
                    [
                        "psql",
                        "-h", "127.0.0.1",
                        "-p", PG_PORT,
                        "-U", PG_USER,
                        "-d", self.db_name,
                        "-v", "ON_ERROR_STOP=1",
                        "-c", "CREATE EXTENSION IF NOT EXISTS vector;",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                )
            prep_file = Path("/tmp/prepare_environment.py")
            prep_file.write_text(str(self.cfg["prepare_py"]), encoding="utf-8")
            try:
                subprocess.run(
                    [sys.executable, str(prep_file)],
                    check=True,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=180,
                )
            finally:
                prep_file.unlink(missing_ok=True)

        db_uri = f"postgresql://{PG_USER}:{PG_PASS}@127.0.0.1:{PG_PORT}/{self.db_name}"
        self._mcp = _StdioMcpClient(
            ["postgres-mcp", "--access-mode=unrestricted"],
            env={**env, "DATABASE_URI": db_uri},
            timeout=120,
        )
        self.tools = self._mcp.list_tools()

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        if self._mcp is None:
            raise RuntimeError("MCP server is not running")
        return self._mcp.call_tool(name, arguments or {})

    def state(self) -> dict[str, Any]:
        if self.service == "filesystem":
            payload = {"service": "filesystem", "snapshot": _snapshot_workspace(WORKSPACE)}
            return {"deliverables": {"mcpmark_state.json": json.dumps(payload, ensure_ascii=False)}}

        # Postgres state: stop MCP client first so no lingering sessions hold locks during dump.
        if self._mcp is not None:
            self._mcp.close()
            self._mcp = None
        env = self._pg_env()
        roles = subprocess.run(
            ["pg_dumpall", "-h", "127.0.0.1", "-p", PG_PORT, "-U", PG_USER, "--roles-only"],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        dump = subprocess.run(
            ["pg_dump", "-h", "127.0.0.1", "-p", PG_PORT, "-U", PG_USER, "-Fc", "-Z", "6", self.db_name],
            capture_output=True,
            env=env,
            timeout=180,
        )
        if dump.returncode != 0:
            payload: dict[str, Any] = {
                "service": "postgres",
                "error": f"pg_dump_failed:{dump.returncode}",
            }
        elif len(dump.stdout) > MAX_PG_DUMP_BYTES:
            payload = {"service": "postgres", "error": f"dump_too_large:{len(dump.stdout)}"}
        else:
            payload = {
                "service": "postgres",
                "db_name": self.db_name,
                "roles_sql": roles.stdout if roles.returncode == 0 else "",
                "dump_b64": base64.b64encode(dump.stdout).decode("ascii"),
            }
        return {"deliverables": {"mcpmark_state.json": json.dumps(payload, ensure_ascii=False)}}

    def close(self) -> None:
        if self._mcp is not None:
            self._mcp.close()
            self._mcp = None
        if self._pg_started:
            subprocess.run(
                ["pg_ctl", "-D", str(PGDATA), "-m", "immediate", "stop"],
                capture_output=True,
                timeout=30,
            )
            self._pg_started = False
