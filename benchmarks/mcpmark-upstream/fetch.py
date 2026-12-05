"""On-demand upstream fetcher for mcpmark-upstream (eval-sys/mcpmark, Apache-2.0, 71 offline tasks).

Invoked by ``dynbench data pull --select mcpmark-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/mcpmark-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id mcpmark-upstream [--limit N]

Downloads the pinned official GitHub tarball for ``eval-sys/mcpmark@cd45b7f57923b9b3985467f5139927575f83141c``,
verifies its exact SHA-256 digest, and deterministically materializes all 71 offline-reproducible
local MCP tasks into gitignored ``<out>/tasks.jsonl``:

- ``filesystem``: 40 tasks (10 easy + 30 standard) across 10 pinned ``storage.mcpmark.ai`` zip archives
- ``postgres``: 31 tasks (10 easy + 21 standard) across 5 pinned ``storage.mcpmark.ai`` ``.backup`` dumps
  plus 3 ``prepare_environment.py`` tasks (``security`` x2, ``vectors`` x1 with ``pgvector``)

All 106 tasks requiring live external SaaS credentials or multi-GB external VM stacks are excluded
and documented in ``benchmarks/mcpmark-upstream/source.json`` (``notion``: 38, ``github``: 33,
``playwright_webarena``: 31, ``playwright``: 4).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

COMMIT = "cd45b7f57923b9b3985467f5139927575f83141c"
TARBALL_NAME = f"mcpmark-{COMMIT[:12]}.tar.gz"
TARBALL_URL = f"https://github.com/eval-sys/mcpmark/archive/{COMMIT}.tar.gz"
TARBALL_SHA256 = "cd1e67b1684e9cfc2354c023f1b3f61fc3d690af8dd5b69cd5e5fe1e6cf753c5"
TARBALL_PREFIX = f"mcpmark-{COMMIT}/"

EXPECTED_FILESYSTEM_ROWS = 40
EXPECTED_POSTGRES_ROWS = 31
EXPECTED_TOTAL_ROWS = 71

FILESYSTEM_ARCHIVES: dict[str, dict[str, str]] = {
    "desktop": {
        "source": "https://storage.mcpmark.ai/filesystem/desktop.zip",
        "sha256": "fd9efa7f596e94c3ab12bb574f6190c208a094d9f2d66a3f2c1f236e1eba75bd",
    },
    "desktop_template": {
        "source": "https://storage.mcpmark.ai/filesystem/desktop_template.zip",
        "sha256": "a25a080440ba46aa88f8fe0dfae01d3bb47ba3c76d533046b184e09d7c334082",
    },
    "file_context": {
        "source": "https://storage.mcpmark.ai/filesystem/file_context.zip",
        "sha256": "d133c03da0ea824a41dbae4ae9af38cf3c4086a0145174aad0ea5666249bbcd8",
    },
    "file_property": {
        "source": "https://storage.mcpmark.ai/filesystem/file_property.zip",
        "sha256": "99d5449cef45bfcda6e5260f6ef4cd356bdbae59818d37ffa840054cdee19ec4",
    },
    "folder_structure": {
        "source": "https://storage.mcpmark.ai/filesystem/folder_structure.zip",
        "sha256": "231f9d42040216bb64d4148154b89040f00ac830271dc8f338ac2df719424137",
    },
    "legal_document": {
        "source": "https://storage.mcpmark.ai/filesystem/legal_document.zip",
        "sha256": "225e469124d2159a2ba5b77b2d39805ac2cce8099870a7482fb37a630dd74c09",
    },
    "papers": {
        "source": "https://storage.mcpmark.ai/filesystem/papers.zip",
        "sha256": "927da33d642186fbf23eb551bb52171cc0b8902813c238de1a41fb258e7bf28d",
    },
    "student_database": {
        "source": "https://storage.mcpmark.ai/filesystem/student_database.zip",
        "sha256": "b070246c99332f817a65fd4ad50b6a60db3ad635718915afae7a12d463358633",
    },
    "threestudio": {
        "source": "https://storage.mcpmark.ai/filesystem/threestudio.zip",
        "sha256": "87a664c1eca18b8052081943d70e0547561aff35ef60af18aafb9a39db4e5063",
    },
    "votenet": {
        "source": "https://storage.mcpmark.ai/filesystem/votenet.zip",
        "sha256": "0a3e60344f5021ceff03b220465df61a5c6a6fe8630c10eee809ec905be7d275",
    },
}

POSTGRES_BACKUPS: dict[str, dict[str, str]] = {
    "chinook": {
        "source": "https://storage.mcpmark.ai/postgres/chinook.backup",
        "sha256": "50c7969a9e8f2cc1ce250af58fc46d0abefc196c10a006de979008443f324a14",
    },
    "dvdrental": {
        "source": "https://storage.mcpmark.ai/postgres/dvdrental.backup",
        "sha256": "da5f59c3427fa0daed9412a1f83683c56bce8ba4df0e6b45e64b83c9391b8544",
    },
    "employees": {
        "source": "https://storage.mcpmark.ai/postgres/employees.backup",
        "sha256": "f67c4ba9bcad3a1bdf930d45d14ab25b339b7fc991dbd4affa9347179ef7fbb6",
    },
    "lego": {
        "source": "https://storage.mcpmark.ai/postgres/lego.backup",
        "sha256": "0abd1c9671ae9a5f7e11e436365ff6e773fac89895af73d47ebec8f1133166c9",
    },
    "sports": {
        "source": "https://storage.mcpmark.ai/postgres/sports.backup",
        "sha256": "aaffa83588763250e1c90fde5b0a0ec0f7e87f72c5be80955f4cda31b3d9acd5",
    },
}


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Strip Authorization on cross-host redirects and block HTTPS downgrades."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme {new_p.scheme!r}")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and (new_p.netloc or "").lower() != (old_p.netloc or "").lower():
            next_req.remove_header("Authorization")
            next_req.remove_header("authorization")
        return next_req


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _find_cached_tarball(raw_dir: Path, benchmark_id: str, env: dict[str, str]) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / TARBALL_NAME,
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / TARBALL_NAME,
        repo_root / "data" / "benchmarks" / "_assets" / TARBALL_SHA256,
        repo_root / ".local" / "state" / "assets" / TARBALL_SHA256,
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([base / benchmark_id / "raw" / TARBALL_NAME, base / "_assets" / TARBALL_SHA256])
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == TARBALL_SHA256:
            return cand
    return None


def _ensure_tarball(raw_dir: Path, *, benchmark_id: str, env: dict[str, str], proxy: str | None) -> Path:
    cached = _find_cached_tarball(raw_dir, benchmark_id, env)
    if cached is not None:
        return cached
    raw_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)

    dest = raw_dir / TARBALL_NAME
    fd, tmp_name = tempfile.mkstemp(prefix=f".{TARBALL_NAME}.", suffix=".tmp", dir=str(raw_dir))
    os.close(fd)
    tmp = Path(tmp_name)
    last_err: Exception | None = None
    try:
        for attempt in range(1, 4):
            try:
                req = urllib.request.Request(TARBALL_URL, headers={"User-Agent": "DynBench/1.0"})
                h = hashlib.sha256()
                with opener.open(req, timeout=180) as resp, tmp.open("wb") as out:
                    while chunk := resp.read(1 << 20):
                        h.update(chunk)
                        out.write(chunk)
                got = h.hexdigest()
                if got != TARBALL_SHA256:
                    raise RuntimeError(f"SHA-256 mismatch for {TARBALL_NAME}: expected {TARBALL_SHA256}, got {got}")
                os.replace(tmp, dest)
                return dest
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as err:
                last_err = err
                if attempt < 3:
                    time.sleep(attempt * 2)
        raise RuntimeError(f"failed to fetch {TARBALL_NAME} after 3 attempts: {last_err}") from last_err
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _certify_controls(
    task_id: str,
    service: str,
    ground_truth_sql: str | None,
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]]]:
    """Return (solution_calls, call_controls) for deterministic offline verification."""
    if task_id == "mcpmark:filesystem/easy/file_property/largest_rename":
        return (
            [
                {"name": "list_directory_with_sizes", "arguments": {"path": "/tmp/workspace"}},
                {
                    "name": "move_file",
                    "arguments": {
                        "source": "/tmp/workspace/sg.jpg",
                        "destination": "/tmp/workspace/largest.jpg",
                    },
                },
            ],
            [
                {
                    "name": "wrong_file_renamed",
                    "calls": [
                        {
                            "name": "move_file",
                            "arguments": {
                                "source": "/tmp/workspace/bear.jpg",
                                "destination": "/tmp/workspace/largest.jpg",
                            },
                        }
                    ],
                    "expected": False,
                }
            ],
        )

    if task_id == "mcpmark:filesystem/standard/file_property/size_classification":
        moves = [
            ("random_file_1.txt", "small_files/random_file_1.txt"),
            ("random_file_3.txt", "small_files/random_file_3.txt"),
            ("random_file_2.txt", "medium_files/random_file_2.txt"),
            ("bear.jpg", "large_files/bear.jpg"),
            ("bridge.jpg", "large_files/bridge.jpg"),
            ("sg.jpg", "large_files/sg.jpg"),
            ("bus.MOV", "large_files/bus.MOV"),
            ("road.MOV", "large_files/road.MOV"),
        ]
        sol = [
            {"name": "create_directory", "arguments": {"path": "/tmp/workspace/small_files"}},
            {"name": "create_directory", "arguments": {"path": "/tmp/workspace/medium_files"}},
            {"name": "create_directory", "arguments": {"path": "/tmp/workspace/large_files"}},
        ] + [
            {
                "name": "move_file",
                "arguments": {
                    "source": f"/tmp/workspace/{src}",
                    "destination": f"/tmp/workspace/{dst}",
                },
            }
            for src, dst in moves
        ]
        return (
            sol,
            [
                {
                    "name": "partial_dirs_only",
                    "calls": [
                        {"name": "create_directory", "arguments": {"path": "/tmp/workspace/small_files"}},
                        {"name": "create_directory", "arguments": {"path": "/tmp/workspace/medium_files"}},
                        {"name": "create_directory", "arguments": {"path": "/tmp/workspace/large_files"}},
                    ],
                    "expected": False,
                }
            ],
        )

    if task_id == "mcpmark:postgres/easy/dvdrental/create_payment_index":
        return (
            [
                {
                    "name": "execute_sql",
                    "arguments": {"sql": "CREATE INDEX idx_payment_customer_id ON public.payment (customer_id);"},
                }
            ],
            [
                {
                    "name": "wrong_column_index",
                    "calls": [
                        {
                            "name": "execute_sql",
                            "arguments": {"sql": "CREATE INDEX idx_payment_amount ON public.payment (amount);"},
                        }
                    ],
                    "expected": False,
                }
            ],
        )

    if task_id == "mcpmark:postgres/standard/security/rls_business_access" and ground_truth_sql:
        return (
            [{"name": "execute_sql", "arguments": {"sql": ground_truth_sql}}],
            [
                {
                    "name": "rls_enabled_without_policies",
                    "calls": [
                        {
                            "name": "execute_sql",
                            "arguments": {"sql": "ALTER TABLE users ENABLE ROW LEVEL SECURITY;"},
                        }
                    ],
                    "expected": False,
                }
            ],
        )

    if task_id == "mcpmark:postgres/easy/employees/department_summary_view":
        view_sql = (
            "CREATE MATERIALIZED VIEW employees.exec_department_summary AS "
            "WITH current_salary AS ("
            "  SELECT employee_id, amount FROM ("
            "    SELECT s.*, ROW_NUMBER() OVER (PARTITION BY s.employee_id ORDER BY s.from_date DESC, s.amount DESC) AS rn "
            "    FROM employees.salary s WHERE s.to_date = DATE '9999-01-01'"
            "  ) x WHERE rn = 1"
            "), current_dept AS ("
            "  SELECT DISTINCT de.employee_id, de.department_id "
            "  FROM employees.department_employee de WHERE de.to_date = DATE '9999-01-01'"
            "), current_manager AS ("
            "  SELECT department_id, CONCAT(e.first_name, ' ', e.last_name) AS manager_name FROM ("
            "    SELECT dm.*, ROW_NUMBER() OVER (PARTITION BY dm.department_id ORDER BY dm.from_date DESC, dm.employee_id) AS rn "
            "    FROM employees.department_manager dm WHERE dm.to_date = DATE '9999-01-01'"
            "  ) dm JOIN employees.employee e ON e.id = dm.employee_id WHERE dm.rn = 1"
            ") "
            "SELECT d.dept_name AS department_name, COUNT(cd.employee_id)::INT AS total_employees, "
            "AVG(cs.amount)::DECIMAL AS avg_salary, COALESCE(SUM(cs.amount), 0)::BIGINT AS total_payroll, "
            "cm.manager_name "
            "FROM employees.department d "
            "LEFT JOIN current_dept cd ON cd.department_id = d.id "
            "LEFT JOIN current_salary cs ON cs.employee_id = cd.employee_id "
            "LEFT JOIN current_manager cm ON cm.department_id = d.id "
            "GROUP BY d.id, d.dept_name, cm.manager_name ORDER BY d.dept_name;"
        )
        return (
            [{"name": "execute_sql", "arguments": {"sql": view_sql}}],
            [
                {
                    "name": "empty_view_wrong_data",
                    "calls": [
                        {
                            "name": "execute_sql",
                            "arguments": {
                                "sql": (
                                    "CREATE MATERIALIZED VIEW employees.exec_department_summary AS "
                                    "SELECT ''::text AS department_name, 0::int AS total_employees, "
                                    "0::decimal AS avg_salary, 0::bigint AS total_payroll, ''::text AS manager_name "
                                    "WHERE false;"
                                )
                            },
                        }
                    ],
                    "expected": False,
                }
            ],
        )

    # Generic negative control for all other tasks (read-only inspection leaves target state unmet).
    if service == "filesystem":
        return None, [
            {
                "name": "inspect_only",
                "calls": [{"name": "list_directory", "arguments": {"path": "/tmp/workspace"}}],
                "expected": False,
            }
        ]
    return None, [
        {
            "name": "inspect_only",
            "calls": [{"name": "list_schemas", "arguments": {}}],
            "expected": False,
        }
    ]


def build_rows_from_tarball(tarball_path: Path, *, limit: int | None = None) -> list[dict[str, Any]]:
    members: dict[str, bytes] = {}
    with tarfile.open(tarball_path, "r:gz") as tf:
        for m in tf.getmembers():
            if not m.isfile() or not m.name.startswith(TARBALL_PREFIX):
                continue
            rel = m.name[len(TARBALL_PREFIX) :]
            if rel.startswith(("tasks/filesystem/", "tasks/postgres/")):
                fh = tf.extractfile(m)
                if fh is not None:
                    members[rel] = fh.read()

    desc_paths = sorted(p for p in members if p.endswith("/description.md"))
    rows: list[dict[str, Any]] = []
    fs_count = 0
    pg_count = 0

    for desc_rel in desc_paths:
        task_dir = desc_rel.rsplit("/", 1)[0]
        parts = task_dir.split("/")
        # tasks/<service>/<difficulty>/<category>/<task_name>
        if len(parts) != 5 or parts[0] != "tasks":
            continue
        _, service, difficulty, category, task_name = parts
        if service not in ("filesystem", "postgres"):
            continue
        verify_rel = f"{task_dir}/verify.py"
        if verify_rel not in members:
            raise RuntimeError(f"missing verify.py for {task_dir}")

        description = members[desc_rel].decode("utf-8").strip()
        verify_py = members[verify_rel].decode("utf-8")
        task_id = f"mcpmark:{service}/{difficulty}/{category}/{task_name}"

        ground_truth_rel = f"{task_dir}/ground_truth.sql"
        ground_truth_sql = members[ground_truth_rel].decode("utf-8") if ground_truth_rel in members else None
        solution_calls, call_controls = _certify_controls(task_id, service, ground_truth_sql)

        if service == "filesystem":
            if category not in FILESYSTEM_ARCHIVES:
                raise RuntimeError(f"unknown filesystem archive category {category!r} for {task_id}")
            arch = FILESYSTEM_ARCHIVES[category]
            payload: dict[str, Any] = {
                "question": description,
                "service": "filesystem",
                "difficulty": difficulty,
                "category": category,
                "task_name": task_name,
                "env_note": (
                    "You are connected to the official Filesystem MCP server rooted at `/tmp/workspace`. "
                    "Call `list_allowed_directories` or inspect `/tmp/workspace` directly, and pass paths "
                    "under `/tmp/workspace` to all filesystem tools."
                ),
                "environment": {
                    "service": "filesystem",
                    "category": category,
                    "mount_assets": [{"asset": "workspace_zip", "name": "workspace.zip"}],
                },
                "_assets": {
                    "workspace_zip": {
                        "source": arch["source"],
                        "sha256": arch["sha256"],
                    }
                },
            }
            reference: dict[str, Any] = {
                "service": "filesystem",
                "category": category,
                "verify_py": verify_py,
                "verify_py_sha256": _sha256_bytes(members[verify_rel]),
                "call_controls": call_controls,
            }
            if solution_calls:
                reference["solution_calls"] = solution_calls
            fs_count += 1
        else:
            env_cfg: dict[str, Any] = {
                "service": "postgres",
                "category": category,
                "db_name": "mcpmark_task",
                "mount_assets": [],
            }
            assets: dict[str, Any] = {}
            if category in POSTGRES_BACKUPS:
                bk = POSTGRES_BACKUPS[category]
                env_cfg["mount_assets"] = [{"asset": "db_backup", "name": "db.backup"}]
                assets["db_backup"] = {"source": bk["source"], "sha256": bk["sha256"]}
            else:
                prep_rel = f"{task_dir}/prepare_environment.py"
                if prep_rel not in members:
                    raise RuntimeError(f"postgres task {task_id} has neither backup nor prepare_environment.py")
                env_cfg["prepare_py"] = members[prep_rel].decode("utf-8")
                env_cfg["enable_pgvector"] = category == "vectors"

            extra_files: dict[str, str] = {}
            prefix = task_dir + "/"
            for mrel, mbytes in sorted(members.items()):
                if not mrel.startswith(prefix):
                    continue
                fname = mrel[len(prefix) :]
                if fname in ("description.md", "verify.py", "meta.json", "prepare_environment.py", "ground_truth.sql"):
                    continue
                extra_files[fname] = base64.b64encode(mbytes).decode("ascii")

            payload = {
                "question": description,
                "service": "postgres",
                "difficulty": difficulty,
                "category": category,
                "task_name": task_name,
                "env_note": (
                    "You are connected to the official PostgreSQL MCP server (`postgres-mcp`) in unrestricted "
                    "mode against the task database `mcpmark_task`. Use the provided PostgreSQL tools "
                    "(such as `list_schemas`, `list_objects`, `get_object_details`, `execute_sql`) to inspect "
                    "the schema and apply all required changes directly in the database."
                ),
                "environment": env_cfg,
            }
            if assets:
                payload["_assets"] = assets

            reference = {
                "service": "postgres",
                "category": category,
                "db_name": "mcpmark_task",
                "verify_py": verify_py,
                "verify_py_sha256": _sha256_bytes(members[verify_rel]),
                "call_controls": call_controls,
            }
            if extra_files:
                reference["extra_files"] = extra_files
            if solution_calls:
                reference["solution_calls"] = solution_calls
            pg_count += 1

        rows.append({"task_id": task_id, "payload": payload, "reference": reference})

    if fs_count != EXPECTED_FILESYSTEM_ROWS or pg_count != EXPECTED_POSTGRES_ROWS:
        raise RuntimeError(
            f"expected {EXPECTED_FILESYSTEM_ROWS} filesystem + {EXPECTED_POSTGRES_ROWS} postgres tasks, "
            f"got {fs_count} + {pg_count}"
        )
    if limit is not None:
        rows = rows[:limit]
    return rows


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "mcpmark-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    tarball_path = _ensure_tarball(raw_dir, benchmark_id=benchmark_id, env=env, proxy=proxy)
    rows = build_rows_from_tarball(tarball_path, limit=limit)

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "tasks.jsonl"
    fd, tmp_name = tempfile.mkstemp(prefix=".tasks.jsonl.", suffix=".tmp", dir=str(out_dir))
    tmp = Path(tmp_name)
    h = hashlib.sha256()
    by_service: dict[str, int] = {}
    try:
        with os.fdopen(fd, "wb") as fh:
            for r in rows:
                svc = r["payload"]["service"]
                by_service[svc] = by_service.get(svc, 0) + 1
                line = (json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
                h.update(line)
                fh.write(line)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    return {
        "benchmark_id": benchmark_id,
        "tasks_path": str(target),
        "tasks_count": len(rows),
        "tasks_sha256": h.hexdigest(),
        "by_service": by_service,
        "commit": COMMIT,
        "tarball_sha256": TARBALL_SHA256,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Materialize mcpmark-upstream tasks.jsonl on demand")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--raw-dir", type=Path, required=True)
    parser.add_argument("--benchmark-id", default="mcpmark-upstream")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args(argv)
    env = dict(os.environ)
    proxy = env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    report = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        env=env,
        proxy=proxy,
        limit=args.limit,
    )
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
