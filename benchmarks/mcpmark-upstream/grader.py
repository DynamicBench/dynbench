"""Offline deterministic grader for mcpmark-upstream (eval-sys/mcpmark, Apache-2.0).

Runs inside a separate ``--network none --read-only`` grader container as uid 52003,
completely isolated from the agent sandbox. Restores the episode's serialized workspace or
PostgreSQL database snapshot and executes the exact pinned upstream ``verify.py`` script.

Security & determinism guarantees:
- Filesystem snapshots are strictly validated (``dirs``/``files`` types, no path traversal,
  per-file and cumulative decoded byte caps, finite bounded ``mtime``, integer ``size``).
- PostgreSQL ``roles_sql`` is strictly allowlisted to single-line ``CREATE ROLE`` /
  ``ALTER ROLE`` / ``GRANT`` statements (rejecting embedded ``;``, ``PROGRAM``, ``COPY``,
  ``SUPERUSER``, ``ALTER USER``, ``CREATE DATABASE``, or mutations of ``postgres``).
- ``pg_restore`` executes as a non-superuser owner role (``mcpmark_owner`` with
  ``NOSUPERUSER NOCREATEDB NOCREATEROLE``) using ``--no-owner --role=mcpmark_owner``.
- ``verify.py`` runs with ``python -s`` and ``PYTHONNOUSERSITE=1``.
- Malformed, oversized, or hostile candidate snapshots deterministically return
  ``passed: False`` (never ``passed: None`` / ``grader_error``).
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

PG_PORT = "5432"
PG_USER = "postgres"
PG_PASS = "password"
PG_OWNER = "mcpmark_owner"
PG_OWNER_PASS = "mcpmark_owner_pw"

MAX_RESTORE_DIRS = 2500
MAX_RESTORE_FILES = 2500
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_TOTAL_DECODED_BYTES = 128 * 1024 * 1024
MAX_SPARSE_FILE_BYTES = 64 * 1024 * 1024
MAX_PG_DUMP_BYTES = 64 * 1024 * 1024
MAX_MTIME = 4102444800.0  # 2100-01-01T00:00:00Z

# Exact session boilerplate emitted by pg_dumpall --roles-only.
_PG_DUMPALL_SAFE_SET = frozenset({
    "SET default_transaction_read_only = off;",
    "SET client_encoding = 'UTF8';",
    "SET standard_conforming_strings = on;",
})
_PG_DUMPALL_POSTGRES_HEADER = re.compile(
    r"^ALTER ROLE postgres WITH SUPERUSER INHERIT CREATEROLE CREATEDB LOGIN REPLICATION BYPASSRLS "
    r"PASSWORD 'SCRAM-SHA-256\$[A-Za-z0-9+/=:$-]+';$"
)
_PG_DUMPALL_RESTRICT = re.compile(r"^\\(?:un)?restrict [A-Za-z0-9]{16,128}$")
_ROLE_STMT_ALLOW = re.compile(r"(?i)^(?:CREATE\s+ROLE|ALTER\s+ROLE|GRANT)\s+")
_ROLE_FORBIDDEN = re.compile(
    r"(?i)\b(?:PROGRAM|COPY|SUPERUSER|CREATE\s+DATABASE|ALTER\s+DATABASE|DROP\s+DATABASE|"
    r"ALTER\s+SYSTEM|ALTER\s+USER|pg_execute_server_program|pg_read_server_files|pg_write_server_files)\b"
)
_POSTGRES_TARGET = re.compile(r'(?i)(?:^|[\s,(])(?:"?postgres"?|"?mcpmark_owner"?)(?:$|[\s,;)])')


def _fail(reason: str, **extra: Any) -> dict[str, Any]:
    detail: dict[str, Any] = {"error": reason, "reason": reason}
    detail.update(extra)
    return {"passed": False, "score": 0.0, "detail": detail}


def _extract_state_payload(answer: str) -> dict[str, Any] | None:
    if not isinstance(answer, str) or not answer.strip():
        return None
    marker = "=== mcpmark_state.json ===\n"
    idx = answer.rfind(marker)
    raw = answer[idx + len(marker) :].strip() if idx != -1 else answer.strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def _safe_rel(root: Path, rel: Any) -> Path | None:
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel or "\x00" in rel:
        return None
    parts = Path(rel).parts
    if any(p in ("", ".", "..") for p in parts):
        return None
    target = (root / rel).resolve()
    root_res = root.resolve()
    if target == root_res or not target.is_relative_to(root_res):
        return None
    return target


def _validate_mtime(raw: Any) -> tuple[bool, float | None]:
    if raw is None:
        return True, None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return False, None
    val = float(raw)
    if not math.isfinite(val) or val < 0.0 or val > MAX_MTIME:
        return False, None
    return True, val


def _grade_filesystem(state: dict[str, Any], reference: dict[str, Any]) -> dict[str, Any]:
    snap = state.get("snapshot")
    if not isinstance(snap, dict) or snap.get("error"):
        return _fail(str(snap.get("error")) if isinstance(snap, dict) and snap.get("error") else "invalid_snapshot")

    eval_ws = Path("/tmp/eval_ws")
    eval_verify = Path("/tmp/eval_verify")
    for p in (eval_ws, eval_verify):
        shutil.rmtree(p, ignore_errors=True)
        p.mkdir(parents=True, exist_ok=True)

    try:
        raw_dirs = snap.get("dirs", [])
        if not isinstance(raw_dirs, list) or len(raw_dirs) > MAX_RESTORE_DIRS:
            return _fail("invalid_dir_list")
        for d in raw_dirs:
            dp = _safe_rel(eval_ws, d)
            if dp is None:
                return _fail("unsafe_snapshot_path")
            dp.mkdir(parents=True, exist_ok=True)

        files = snap.get("files", [])
        if not isinstance(files, list) or len(files) > MAX_RESTORE_FILES:
            return _fail("invalid_file_list")

        total_decoded = 0
        for item in files:
            if not isinstance(item, dict):
                return _fail("invalid_file_entry")
            fp = _safe_rel(eval_ws, item.get("path"))
            if fp is None:
                return _fail("unsafe_snapshot_path")
            if fp.is_dir():
                return _fail("path_collision")
            has_b64 = "b64" in item and item["b64"] is not None
            is_sparse = bool(item.get("sparse"))
            if not has_b64 and not is_sparse:
                return _fail("missing_file_payload")

            ok_mt, mtime = _validate_mtime(item.get("mtime"))
            if not ok_mt:
                return _fail("invalid_mtime")

            fp.parent.mkdir(parents=True, exist_ok=True)
            if has_b64:
                b64_raw = item["b64"]
                if not isinstance(b64_raw, str):
                    return _fail("invalid_file_b64")
                if len(b64_raw) > ((MAX_FILE_BYTES * 4) // 3) + 16:
                    return _fail("file_too_large")
                try:
                    data = base64.b64decode(b64_raw, validate=True)
                except Exception:
                    return _fail("invalid_file_b64")
                if len(data) > MAX_FILE_BYTES or total_decoded + len(data) > MAX_TOTAL_DECODED_BYTES:
                    return _fail("snapshot_too_large")
                total_decoded += len(data)
                fp.write_bytes(data)
            else:
                raw_size = item.get("size")
                if isinstance(raw_size, bool) or not isinstance(raw_size, int):
                    return _fail("invalid_sparse_size")
                if raw_size < 0 or raw_size > MAX_SPARSE_FILE_BYTES:
                    return _fail("invalid_sparse_size")
                with fp.open("wb") as fh:
                    fh.truncate(raw_size)

            if mtime is not None:
                os.utime(fp, (mtime, mtime))

        verify_py = str(reference["verify_py"])
        verify_path = eval_verify / "verify.py"
        verify_path.write_text(verify_py, encoding="utf-8")

        env = dict(os.environ)
        env["FILESYSTEM_TEST_DIR"] = str(eval_ws)
        env["PYTHONNOUSERSITE"] = "1"
        try:
            proc = subprocess.run(
                [sys.executable, "-s", str(verify_path)],
                cwd=str(eval_verify),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            passed = proc.returncode == 0
            return {
                "passed": passed,
                "score": 1.0 if passed else 0.0,
                "detail": {"exit_code": proc.returncode, "output_tail": combined.strip()[-1000:]},
            }
        except subprocess.TimeoutExpired:
            return _fail("verify_timeout")
    except (OSError, ValueError, TypeError) as err:
        return _fail(f"restore_error:{type(err).__name__}")
    finally:
        shutil.rmtree(eval_ws, ignore_errors=True)
        shutil.rmtree(eval_verify, ignore_errors=True)


def _validate_roles_sql(roles_sql: str) -> tuple[bool, list[str] | str]:
    """Validate and filter roles_sql to strictly allowlisted single-line role DDL/GRANT statements."""
    if not isinstance(roles_sql, str):
        return False, "invalid_roles_sql_type"
    if len(roles_sql) > 1024 * 1024:
        return False, "roles_sql_too_large"
    statements: list[str] = []
    for raw_line in roles_sql.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("--"):
            continue
        if line in _PG_DUMPALL_SAFE_SET or _PG_DUMPALL_RESTRICT.fullmatch(line):
            continue
        # Skip verbatim pg_dumpall header lines for the bootstrap postgres superuser without executing them.
        if line == "CREATE ROLE postgres;" or _PG_DUMPALL_POSTGRES_HEADER.fullmatch(line):
            continue
        if line.startswith("\\"):
            return False, "forbidden_psql_metacommand"
        body = line[:-1] if line.endswith(";") else line
        if ";" in body:
            return False, "embedded_semicolon_in_roles_sql"
        if not _ROLE_STMT_ALLOW.match(line):
            return False, "disallowed_roles_sql_statement"
        if _ROLE_FORBIDDEN.search(line):
            return False, "forbidden_roles_sql_keyword"
        if _POSTGRES_TARGET.search(body):
            return False, "forbidden_postgres_role_mutation"
        statements.append(line)
    return True, statements


def _apply_roles_sql(roles_sql: str, env: dict[str, str]) -> tuple[bool, str | None]:
    ok, parsed = _validate_roles_sql(roles_sql)
    if not ok:
        return False, str(parsed)
    assert isinstance(parsed, list)
    for stmt in parsed:
        try:
            subprocess.run(
                ["psql", "-h", "127.0.0.1", "-p", PG_PORT, "-U", PG_USER, "-d", "postgres", "-c", stmt],
                check=False,
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError) as err:
            return False, f"roles_sql_exec_error:{type(err).__name__}"
    return True, None


def _grade_postgres(state: dict[str, Any], reference: dict[str, Any]) -> dict[str, Any]:
    if state.get("error") or not state.get("dump_b64"):
        return _fail(str(state.get("error") or "missing_pg_dump"))
    dump_b64 = state["dump_b64"]
    if not isinstance(dump_b64, str):
        return _fail("invalid_dump_b64")
    if len(dump_b64) > ((MAX_PG_DUMP_BYTES * 4) // 3) + 16:
        return _fail("dump_too_large")
    try:
        dump_bytes = base64.b64decode(dump_b64, validate=True)
    except Exception:
        return _fail("invalid_dump_b64")
    if len(dump_bytes) > MAX_PG_DUMP_BYTES:
        return _fail("dump_too_large")
    if not dump_bytes.startswith(b"PGDMP"):
        return _fail("invalid_pgdmp_header")

    work_root = Path(os.environ.get("MCPMARK_PGWORK") or "/tmp/pgwork")
    pgdata = work_root / "pgdata"
    pgrun = Path("/tmp/grader_pgrun")
    pglog = Path("/tmp/grader_pg.log")
    dump_file = work_root / "state.dump"
    eval_verify = Path("/tmp/eval_verify")
    db_name = str(reference.get("db_name") or state.get("db_name") or "mcpmark_task")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", db_name):
        return _fail("invalid_db_name")

    for p in (pgdata, pgrun, eval_verify):
        shutil.rmtree(p, ignore_errors=True)
    work_root.mkdir(parents=True, exist_ok=True)
    pgrun.mkdir(parents=True, exist_ok=True)
    eval_verify.mkdir(parents=True, exist_ok=True)
    dump_file.write_bytes(dump_bytes)

    pg_started = False
    try:
        subprocess.run(
            ["initdb", "-D", str(pgdata), "-U", PG_USER, "--auth=trust", "--no-sync"],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        pg_opts = (
            f"-k {pgrun} -h 127.0.0.1 -p {PG_PORT} "
            "-c fsync=off -c full_page_writes=off -c synchronous_commit=off "
            "-c wal_level=minimal -c max_wal_senders=0 "
            "-c shared_buffers=128MB -c work_mem=64MB -c maintenance_work_mem=64MB "
            "-c max_parallel_workers_per_gather=0 -c dynamic_shared_memory_type=mmap"
        )
        subprocess.run(
            ["pg_ctl", "-D", str(pgdata), "-o", pg_opts, "-l", str(pglog), "start"],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        pg_started = True

        env = dict(os.environ)
        env["PGPASSWORD"] = PG_PASS
        env["POSTGRES_HOST"] = "127.0.0.1"
        env["POSTGRES_PORT"] = PG_PORT
        env["POSTGRES_DATABASE"] = db_name
        env["POSTGRES_USERNAME"] = PG_USER
        env["POSTGRES_PASSWORD"] = PG_PASS
        env["PYTHONNOUSERSITE"] = "1"

        subprocess.run(
            [
                "psql",
                "-h", "127.0.0.1",
                "-p", PG_PORT,
                "-U", PG_USER,
                "-d", "postgres",
                "-v", "ON_ERROR_STOP=1",
                "-c",
                (
                    f"ALTER USER {PG_USER} WITH PASSWORD '{PG_PASS}'; "
                    f"CREATE ROLE {PG_OWNER} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    f"NOREPLICATION NOBYPASSRLS PASSWORD '{PG_OWNER_PASS}';"
                ),
            ],
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

        roles_ok, roles_err = _apply_roles_sql(state.get("roles_sql") if state.get("roles_sql") is not None else "", env)
        if not roles_ok:
            return _fail(roles_err or "invalid_roles_sql")

        try:
            subprocess.run(
                ["createdb", "-h", "127.0.0.1", "-p", PG_PORT, "-U", PG_USER, "-O", PG_OWNER, db_name],
                check=True,
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            setup_sql = f"GRANT ALL ON SCHEMA public TO {PG_OWNER};"
            if reference.get("category") == "vectors":
                setup_sql += " CREATE EXTENSION IF NOT EXISTS vector;"
            subprocess.run(
                ["psql", "-h", "127.0.0.1", "-p", PG_PORT, "-U", PG_USER, "-d", db_name, "-v", "ON_ERROR_STOP=1", "-c", setup_sql],
                check=True,
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as err:
            return _fail(f"db_init_failed:{type(err).__name__}")

        owner_env = {**env, "PGPASSWORD": PG_OWNER_PASS}
        try:
            # Two-phase restore as unprivileged mcpmark_owner (--no-owner --role=mcpmark_owner)
            # so untrusted dumps cannot invoke superuser COPY ... PROGRAM or LANGUAGE C,
            # while ANALYZE populates planner stats before post-data REFRESH MATERIALIZED VIEW.
            r1 = subprocess.run(
                [
                    "pg_restore",
                    "-h", "127.0.0.1",
                    "-p", PG_PORT,
                    "-U", PG_OWNER,
                    "-d", db_name,
                    "--no-owner",
                    f"--role={PG_OWNER}",
                    "--section=pre-data",
                    "--section=data",
                    str(dump_file),
                ],
                capture_output=True,
                text=True,
                env=owner_env,
                timeout=120,
            )
            if r1.returncode not in (0, 1):
                return _fail(f"pg_restore_data_failed:{r1.returncode}", stderr=r1.stderr[-500:])
            subprocess.run(
                ["psql", "-h", "127.0.0.1", "-p", PG_PORT, "-U", PG_OWNER, "-d", db_name, "-c", "ANALYZE;"],
                capture_output=True,
                text=True,
                env=owner_env,
                timeout=60,
            )
            r2 = subprocess.run(
                [
                    "pg_restore",
                    "-h", "127.0.0.1",
                    "-p", PG_PORT,
                    "-U", PG_OWNER,
                    "-d", db_name,
                    "--no-owner",
                    f"--role={PG_OWNER}",
                    "--section=post-data",
                    str(dump_file),
                ],
                capture_output=True,
                text=True,
                env=owner_env,
                timeout=120,
            )
            if r2.returncode not in (0, 1):
                return _fail(f"pg_restore_postdata_failed:{r2.returncode}", stderr=r2.stderr[-500:])
        except subprocess.TimeoutExpired:
            return _fail("pg_restore_timeout")

        for fname, b64_content in (reference.get("extra_files") or {}).items():
            dest = _safe_rel(eval_verify, str(fname))
            if dest is not None:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(base64.b64decode(str(b64_content)))

        verify_path = eval_verify / "verify.py"
        verify_path.write_text(str(reference["verify_py"]), encoding="utf-8")

        try:
            proc = subprocess.run(
                [sys.executable, "-s", str(verify_path)],
                cwd=str(eval_verify),
                env=env,
                capture_output=True,
                text=True,
                timeout=90,
            )
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            passed = proc.returncode == 0
            return {
                "passed": passed,
                "score": 1.0 if passed else 0.0,
                "detail": {"exit_code": proc.returncode, "output_tail": combined.strip()[-1000:]},
            }
        except subprocess.TimeoutExpired:
            return _fail("verify_timeout")
    except (OSError, ValueError, TypeError) as err:
        return _fail(f"postgres_restore_error:{type(err).__name__}")
    finally:
        if pg_started:
            subprocess.run(
                ["pg_ctl", "-D", str(pgdata), "-m", "immediate", "stop"],
                capture_output=True,
                timeout=30,
            )
        shutil.rmtree(pgdata, ignore_errors=True)
        shutil.rmtree(pgrun, ignore_errors=True)
        shutil.rmtree(eval_verify, ignore_errors=True)
        dump_file.unlink(missing_ok=True)


def grade(answer: str, reference: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    state = _extract_state_payload(answer)
    if state is None:
        return _fail("missing_or_invalid_deliverable")
    service = str(reference.get("service") or state.get("service") or "")
    if service == "filesystem":
        return _grade_filesystem(state, reference)
    if service == "postgres":
        return _grade_postgres(state, reference)
    return _fail(f"unknown_service:{service}")
