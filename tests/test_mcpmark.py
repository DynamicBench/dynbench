"""Unit tests for mcpmark-upstream (pointer-only fetcher, sandbox/grader isolation, entry contract)."""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MCPMARK_DIR = ROOT / "benchmarks" / "mcpmark-upstream"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "mcpmark-upstream.json"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_mcpmark_entry_and_source_contract():
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    cat = entry["catalog"]
    assert cat["benchmark_id"] == "mcpmark-upstream"
    assert cat["task_kind"] == "composed"
    assert cat["tasks"] == "data/benchmarks/mcpmark-upstream/tasks.jsonl"
    assert "t0-probe" not in cat["tags"]
    assert not (MCPMARK_DIR / "tasks.jsonl").exists(), "legacy committed tasks.jsonl must be deleted"
    assert len(cat["certify_tasks"]) >= 4
    assert cat["composition"]["interaction"]["type"] == "tools"
    assert cat["composition"]["interaction"]["grade_deliverables"] is True
    assert cat["composition"]["grader"]["type"] == "script"

    source = json.loads((MCPMARK_DIR / "source.json").read_text(encoding="utf-8"))
    assert source["tasks_count"] == 71
    assert source["dropped_count"] == 106
    assert source["upstream_total_tasks"] == 177
    assert source["license"] == "Apache-2.0"


def test_mcpmark_fetch_pins_and_controls():
    fetch = _load_module("mcpmark_fetch", MCPMARK_DIR / "fetch.py")
    assert len(fetch.FILESYSTEM_ARCHIVES) == 10
    assert len(fetch.POSTGRES_BACKUPS) == 5
    for spec in list(fetch.FILESYSTEM_ARCHIVES.values()) + list(fetch.POSTGRES_BACKUPS.values()):
        assert spec["source"].startswith("https://storage.mcpmark.ai/")
        assert len(spec["sha256"]) == 64

    sol, ctrls = fetch._certify_controls("mcpmark:filesystem/easy/file_property/largest_rename", "filesystem", None)
    assert sol and any(c["name"] == "move_file" for c in sol)
    assert ctrls and all(c["expected"] is False for c in ctrls)

    sol_pg, ctrls_pg = fetch._certify_controls("mcpmark:postgres/easy/dvdrental/create_payment_index", "postgres", None)
    assert sol_pg and sol_pg[0]["name"] == "execute_sql"
    assert ctrls_pg and ctrls_pg[0]["expected"] is False

    sol_other, ctrls_other = fetch._certify_controls("mcpmark:filesystem/easy/papers/papers_counting", "filesystem", None)
    assert sol_other is None
    assert ctrls_other and ctrls_other[0]["expected"] is False


def test_mcpmark_grader_malformed_and_path_traversal(tmp_path):
    grader = _load_module("mcpmark_grader", MCPMARK_DIR / "grader.py")

    # Malformed / empty / missing deliverables deterministically return passed=False (never None).
    for bad in ("", "not json at all", "=== mcpmark_state.json ===\n{bad", "{}"):
        out = grader.grade(bad, {"service": "filesystem", "verify_py": "import sys; sys.exit(0)"}, {})
        assert out["passed"] is False
        assert out["score"] == 0.0

    # Path traversal in snapshot must be rejected deterministically.
    traversal_state = {
        "service": "filesystem",
        "snapshot": {
            "dirs": [],
            "files": [{"path": "../escape.txt", "size": 3, "b64": base64.b64encode(b"bad").decode()}],
        },
    }
    wrapped = f"[DELIVERED_FILES]\n=== mcpmark_state.json ===\n{json.dumps(traversal_state)}"
    out = grader.grade(wrapped, {"service": "filesystem", "verify_py": "import sys; sys.exit(0)"}, {})
    assert out["passed"] is False
    assert out["detail"]["reason"] == "unsafe_snapshot_path"

    # Valid filesystem snapshot + sparse large file passes official-style verify.py.
    good_state = {
        "service": "filesystem",
        "snapshot": {
            "dirs": ["large_files"],
            "files": [
                {"path": "hello.txt", "size": 5, "mtime": 1700000000.0, "b64": base64.b64encode(b"WORLD").decode()},
                {"path": "large_files/big.MOV", "size": 2048, "mtime": 1700000000.0, "sparse": True},
            ],
        },
    }
    verify_py = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "d = Path(os.environ['FILESYSTEM_TEST_DIR'])\n"
        "assert (d / 'hello.txt').read_text() == 'WORLD'\n"
        "assert (d / 'large_files' / 'big.MOV').stat().st_size == 2048\n"
        "sys.exit(0)\n"
    )
    ok_wrapped = f"Done.\n\n[DELIVERED_FILES]\n=== mcpmark_state.json ===\n{json.dumps(good_state)}"
    res_pass = grader.grade(ok_wrapped, {"service": "filesystem", "verify_py": verify_py}, {})
    assert res_pass["passed"] is True
    assert res_pass["score"] == 1.0

    res_fail = grader.grade(ok_wrapped, {"service": "filesystem", "verify_py": "import sys; sys.exit(1)"}, {})
    assert res_fail["passed"] is False
    assert res_fail["score"] == 0.0


def test_mcpmark_grader_hardening_filesystem_and_postgres():
    grader = _load_module("mcpmark_grader_sec", MCPMARK_DIR / "grader.py")
    fs_ref = {"service": "filesystem", "verify_py": "import sys; sys.exit(0)"}

    def _wrap(state_obj: dict) -> str:
        return f"[DELIVERED_FILES]\n=== mcpmark_state.json ===\n{json.dumps(state_obj)}"

    # Non-list dirs rejected deterministically.
    out = grader.grade(_wrap({"service": "filesystem", "snapshot": {"dirs": "not-a-list", "files": []}}), fs_ref, {})
    assert out["passed"] is False and out["detail"]["error"] == "invalid_dir_list"

    # Traversal dir rejected (never silently skipped).
    out = grader.grade(_wrap({"service": "filesystem", "snapshot": {"dirs": ["../escape"], "files": []}}), fs_ref, {})
    assert out["passed"] is False and out["detail"]["error"] == "unsafe_snapshot_path"

    # Bad sparse size (string, negative, bool, oversized).
    for bad_size in ("1024", -1, True, 999_999_999):
        snap = {"dirs": [], "files": [{"path": "a.bin", "sparse": True, "size": bad_size}]}
        out = grader.grade(_wrap({"service": "filesystem", "snapshot": snap}), fs_ref, {})
        assert out["passed"] is False and out["detail"]["error"] == "invalid_sparse_size"

    # Bad mtime (NaN/Inf/negative/out-of-range/bool) — call _grade_filesystem directly for NaN/Inf.
    for bad_mt in (-1.0, float("nan"), float("inf"), 9e12, True, "1700000000"):
        snap = {"dirs": [], "files": [{"path": "a.txt", "b64": base64.b64encode(b"x").decode(), "mtime": bad_mt}]}
        out = grader._grade_filesystem({"service": "filesystem", "snapshot": snap}, fs_ref)
        assert out["passed"] is False and out["detail"]["error"] == "invalid_mtime"

    # Missing both b64 and sparse rejected.
    snap = {"dirs": [], "files": [{"path": "empty.txt", "size": 5}]}
    out = grader.grade(_wrap({"service": "filesystem", "snapshot": snap}), fs_ref, {})
    assert out["passed"] is False and out["detail"]["error"] == "missing_file_payload"

    # Dir/file collision returns passed=False (never None).
    snap = {"dirs": ["dup"], "files": [{"path": "dup", "b64": base64.b64encode(b"x").decode()}]}
    out = grader.grade(_wrap({"service": "filesystem", "snapshot": snap}), fs_ref, {})
    assert out["passed"] is False and out["score"] == 0.0

    # File/dir nested collision (file at 'a', then file at 'a/b') returns passed=False (never None).
    snap = {
        "dirs": [],
        "files": [
            {"path": "a", "b64": base64.b64encode(b"x").decode()},
            {"path": "a/b", "b64": base64.b64encode(b"y").decode()},
        ],
    }
    out = grader.grade(_wrap({"service": "filesystem", "snapshot": snap}), fs_ref, {})
    assert out["passed"] is False and out["score"] == 0.0

    # Postgres: bad PGDMP header rejected deterministically before touching postgres.
    pg_ref = {"service": "postgres", "db_name": "mcpmark_task", "verify_py": "import sys; sys.exit(0)"}
    bad_dump = base64.b64encode(b"NOT_A_PG_DUMP_PAYLOAD").decode()
    out = grader.grade(_wrap({"service": "postgres", "dump_b64": bad_dump, "roles_sql": ""}), pg_ref, {})
    assert out["passed"] is False and out["detail"]["error"] == "invalid_pgdmp_header"

    # Postgres: roles_sql injection allowlist checks.
    bad_roles_cases = [
        "CREATE ROLE evil; COPY t TO PROGRAM 'id';",
        "COPY pg_shadow TO PROGRAM 'sh -c id';",
        "CREATE ROLE evil WITH SUPERUSER LOGIN;",
        'ALTER ROLE "postgres" WITH PASSWORD \'hacked\';',
        "ALTER ROLE postgres WITH PASSWORD 'hacked';",
        "ALTER USER postgres WITH SUPERUSER;",
        "CREATE DATABASE pwned;",
        "\\! id",
        "SELECT 1;",
        "GRANT analytics_user TO postgres;",
    ]
    for bad_sql in bad_roles_cases:
        ok, err = grader._validate_roles_sql(bad_sql)
        assert ok is False, f"expected rejection for roles_sql={bad_sql!r}, got ok={ok}"

    # Valid pg_dumpall --roles-only output passes allowlist.
    good_roles = "\n".join([
        "-- PostgreSQL database cluster dump",
        "\\restrict abcdefghijklmnop1234567890",
        "SET default_transaction_read_only = off;",
        "SET client_encoding = 'UTF8';",
        "SET standard_conforming_strings = on;",
        "CREATE ROLE postgres;",
        "ALTER ROLE postgres WITH SUPERUSER INHERIT CREATEROLE CREATEDB LOGIN REPLICATION BYPASSRLS PASSWORD 'SCRAM-SHA-256$4096:abc==$def:ghi';",
        "CREATE ROLE analytics_user;",
        "ALTER ROLE analytics_user WITH NOSUPERUSER INHERIT NOCREATEROLE NOCREATEDB LOGIN NOREPLICATION NOBYPASSRLS;",
        "GRANT analytics_user TO marketing_user;",
        "\\unrestrict abcdefghijklmnop1234567890",
    ])
    ok, stmts = grader._validate_roles_sql(good_roles)
    assert ok is True
    assert len(stmts) == 3
    assert all("postgres" not in s.lower() for s in stmts)


def test_mcpmark_build_rows_zero_leak_synthetic(tmp_path, monkeypatch):
    fetch = _load_module("mcpmark_fetch_syn", MCPMARK_DIR / "fetch.py")
    monkeypatch.setattr(fetch, "EXPECTED_FILESYSTEM_ROWS", 1)
    monkeypatch.setattr(fetch, "EXPECTED_POSTGRES_ROWS", 1)
    tb = tmp_path / "mcpmark.tar.gz"
    prefix = fetch.TARBALL_PREFIX
    entries = {
        f"{prefix}tasks/filesystem/easy/file_property/largest_rename/description.md": b"Rename largest jpg",
        f"{prefix}tasks/filesystem/easy/file_property/largest_rename/verify.py": b"SECRET_VERIFY_FS",
        f"{prefix}tasks/postgres/easy/chinook/customer_data_migration_basic/description.md": b"Migrate customers",
        f"{prefix}tasks/postgres/easy/chinook/customer_data_migration_basic/verify.py": b"SECRET_VERIFY_PG",
        f"{prefix}tasks/postgres/easy/chinook/customer_data_migration_basic/customer_data.pkl": b"SECRET_PKL",
    }
    with tarfile.open(tb, "w:gz") as tf:
        for name, data in entries.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))

    rows = fetch.build_rows_from_tarball(tb)
    assert len(rows) == 2
    for row in rows:
        payload_blob = json.dumps(row["payload"])
        assert "SECRET_VERIFY_FS" not in payload_blob
        assert "SECRET_VERIFY_PG" not in payload_blob
        assert "SECRET_PKL" not in payload_blob
        assert "verify_py" in row["reference"]
