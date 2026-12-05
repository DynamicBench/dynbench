"""Offline deterministic grader for mcpmark-upstream (eval-sys/mcpmark, Apache-2.0).

Runs inside a separate ``--network none --read-only`` grader container as uid 52003,
completely isolated from the agent sandbox. Restores the episode's serialized workspace or
PostgreSQL database snapshot and executes the exact pinned upstream ``verify.py`` script.

Malformed, truncated, or missing candidate snapshots deterministically return
``passed: False`` (never ``passed: None`` / ``grader_error``).
"""
from __future__ import annotations

import base64
import json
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
MAX_RESTORE_FILES = 2500
MAX_SPARSE_FILE_BYTES = 64 * 1024 * 1024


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


def _safe_rel(root: Path, rel: str) -> Path | None:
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


def _grade_filesystem(state: dict[str, Any], reference: dict[str, Any]) -> dict[str, Any]:
    snap = state.get("snapshot")
    if not isinstance(snap, dict) or snap.get("error"):
        return {
            "passed": False,
            "score": 0.0,
            "detail": {"reason": snap.get("error") if isinstance(snap, dict) else "invalid_snapshot"},
        }
    eval_ws = Path("/tmp/eval_ws")
    eval_verify = Path("/tmp/eval_verify")
    for p in (eval_ws, eval_verify):
        shutil.rmtree(p, ignore_errors=True)
        p.mkdir(parents=True, exist_ok=True)

    try:
        for d in snap.get("dirs") or []:
            dp = _safe_rel(eval_ws, str(d))
            if dp is not None:
                dp.mkdir(parents=True, exist_ok=True)

        files = snap.get("files") or []
        if not isinstance(files, list) or len(files) > MAX_RESTORE_FILES:
            return {"passed": False, "score": 0.0, "detail": {"reason": "invalid_file_list"}}

        for item in files:
            if not isinstance(item, dict):
                continue
            fp = _safe_rel(eval_ws, str(item.get("path") or ""))
            if fp is None:
                return {"passed": False, "score": 0.0, "detail": {"reason": "unsafe_snapshot_path"}}
            fp.parent.mkdir(parents=True, exist_ok=True)
            if "b64" in item:
                try:
                    data = base64.b64decode(str(item["b64"]), validate=True)
                except Exception:
                    return {"passed": False, "score": 0.0, "detail": {"reason": "invalid_file_b64"}}
                fp.write_bytes(data)
            elif item.get("sparse"):
                size = int(item.get("size") or 0)
                if size < 0 or size > MAX_SPARSE_FILE_BYTES:
                    return {"passed": False, "score": 0.0, "detail": {"reason": "invalid_sparse_size"}}
                with fp.open("wb") as fh:
                    fh.truncate(size)
            mtime = item.get("mtime")
            if isinstance(mtime, (int, float)):
                os.utime(fp, (float(mtime), float(mtime)))

        verify_py = str(reference["verify_py"])
        verify_path = eval_verify / "verify.py"
        verify_path.write_text(verify_py, encoding="utf-8")

        env = dict(os.environ)
        env["FILESYSTEM_TEST_DIR"] = str(eval_ws)
        try:
            proc = subprocess.run(
                [sys.executable, str(verify_path)],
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
            return {"passed": False, "score": 0.0, "detail": {"reason": "verify_timeout"}}
    finally:
        shutil.rmtree(eval_ws, ignore_errors=True)
        shutil.rmtree(eval_verify, ignore_errors=True)


def _apply_roles_sql(roles_sql: str, env: dict[str, str]) -> None:
    if not roles_sql.strip():
        return
    for raw_line in roles_sql.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("--") or line.startswith("\\"):
            continue
        if re.match(r"(?i)^(CREATE|ALTER|DROP)\s+ROLE\s+postgres\b", line):
            continue
        subprocess.run(
            ["psql", "-h", "127.0.0.1", "-p", PG_PORT, "-U", PG_USER, "-d", "postgres", "-c", line],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )


def _grade_postgres(state: dict[str, Any], reference: dict[str, Any]) -> dict[str, Any]:
    if state.get("error") or not state.get("dump_b64"):
        return {
            "passed": False,
            "score": 0.0,
            "detail": {"reason": str(state.get("error") or "missing_pg_dump")},
        }
    try:
        dump_bytes = base64.b64decode(str(state["dump_b64"]), validate=True)
    except Exception:
        return {"passed": False, "score": 0.0, "detail": {"reason": "invalid_dump_b64"}}

    work_root = Path(os.environ.get("MCPMARK_PGWORK") or "/tmp/pgwork")
    pgdata = work_root / "pgdata"
    pgrun = Path("/tmp/grader_pgrun")
    pglog = Path("/tmp/grader_pg.log")
    dump_file = work_root / "state.dump"
    eval_verify = Path("/tmp/eval_verify")
    db_name = str(reference.get("db_name") or state.get("db_name") or "mcpmark_task")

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
        _apply_roles_sql(str(state.get("roles_sql") or ""), env)
        subprocess.run(
            ["createdb", "-h", "127.0.0.1", "-p", PG_PORT, "-U", PG_USER, db_name],
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        try:
            # Two-phase restore so ANALYZE populates planner stats before post-data
            # REFRESH MATERIALIZED VIEW runs (prevents nested-loop blowup on large DBs).
            r1 = subprocess.run(
                [
                    "pg_restore",
                    "-h", "127.0.0.1",
                    "-p", PG_PORT,
                    "-U", PG_USER,
                    "-d", db_name,
                    "--section=pre-data",
                    "--section=data",
                    str(dump_file),
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=120,
            )
            if r1.returncode not in (0, 1):
                return {
                    "passed": False,
                    "score": 0.0,
                    "detail": {"reason": f"pg_restore_data_failed:{r1.returncode}", "stderr": r1.stderr[-500:]},
                }
            subprocess.run(
                [
                    "psql",
                    "-h", "127.0.0.1",
                    "-p", PG_PORT,
                    "-U", PG_USER,
                    "-d", db_name,
                    "-c", "ANALYZE;",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            r2 = subprocess.run(
                [
                    "pg_restore",
                    "-h", "127.0.0.1",
                    "-p", PG_PORT,
                    "-U", PG_USER,
                    "-d", db_name,
                    "--section=post-data",
                    str(dump_file),
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=120,
            )
            if r2.returncode not in (0, 1):
                return {
                    "passed": False,
                    "score": 0.0,
                    "detail": {"reason": f"pg_restore_postdata_failed:{r2.returncode}", "stderr": r2.stderr[-500:]},
                }
        except subprocess.TimeoutExpired:
            return {"passed": False, "score": 0.0, "detail": {"reason": "pg_restore_timeout"}}

        for fname, b64_content in (reference.get("extra_files") or {}).items():
            dest = _safe_rel(eval_verify, str(fname))
            if dest is not None:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(base64.b64decode(str(b64_content)))

        verify_path = eval_verify / "verify.py"
        verify_path.write_text(str(reference["verify_py"]), encoding="utf-8")

        try:
            proc = subprocess.run(
                [sys.executable, str(verify_path)],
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
            return {"passed": False, "score": 0.0, "detail": {"reason": "verify_timeout"}}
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
        return {"passed": False, "score": 0.0, "detail": {"reason": "missing_or_invalid_deliverable"}}
    service = str(reference.get("service") or state.get("service") or "")
    if service == "filesystem":
        return _grade_filesystem(state, reference)
    if service == "postgres":
        return _grade_postgres(state, reference)
    return {"passed": False, "score": 0.0, "detail": {"reason": f"unknown_service:{service}"}}
