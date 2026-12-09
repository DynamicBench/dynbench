"""User-friendly on-demand benchmark data materialization (``data/benchmarks/``).

DynBench keeps the git repository lightweight and license-safe by storing only
lightweight benchmark configs, pinned hashes, and fetch recipes/scripts in git.
Datasets, remote files, and materialized task JSONLs are downloaded into the
gitignored ``data/benchmarks/`` directory (or ``DYNBENCH_DATA_DIR``) on demand
when ``dynbench data pull``, ``dynbench env pull``, or ``dynbench bench run`` runs.

Supported recipe modes (declared under ``entry["data_recipe"]`` or ``source.json["data_recipe"]``):

1. ``provider: "script"`` — runs a repo-local script (e.g. ``benchmarks/<id>/fetch.py``)
   with ``--out <target_dir> --raw-dir <raw_dir> --benchmark-id <id>`` (and optional ``--limit``).
2. ``provider: "asset"`` — downloads a pinned remote asset (``hf://``, ``https://``,
   ``git+https://``) via ``compose.assets.fetch`` into ``data/benchmarks/_assets/``,
   verifies its SHA-256, and optionally maps tabular rows into ``data/benchmarks/<id>/tasks.jsonl``.
3. Composed assets — even without an explicit ``data_recipe``, any ``composed`` entry
   with ``composition.assets`` or per-task ``_assets`` fetches and hash-checks those
   remote files on demand into ``data/benchmarks/_assets/``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from ..compose import assets as asset_store
from .io import file_digest
from .resources import asset_cache_dir, default_data_dir


_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")


class DataRecipeError(RuntimeError):
    """Raised when an on-demand data recipe is invalid or fails to materialize."""


def _validate_optional_sha256(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise DataRecipeError(f"{label}: expected 64-char lowercase hex sha256, got {value!r}")
    return value


def _validate_limit(limit: object, label: str) -> int | None:
    if limit is None:
        return None
    if type(limit) is not int or limit < 1:
        raise DataRecipeError(f"{label}: limit must be a positive integer (>= 1), got {limit!r}")
    return limit


def benchmark_data_dir(root: Path, state_dir: Path, benchmark_id: str) -> Path:
    """Safe per-benchmark directory under ``data/benchmarks/<benchmark_id>``."""
    base = default_data_dir(root, state_dir).resolve()
    target = (base / benchmark_id).resolve()
    if not target.is_relative_to(base) or target == base:
        raise DataRecipeError(f"unsafe benchmark_id path: {benchmark_id!r}")
    return target


def get_recipe(root: Path, entry: dict) -> dict | None:
    """Return the benchmark's ``data_recipe`` block from the catalog entry or its ``source.json``."""
    if isinstance(entry.get("data_recipe"), dict):
        return entry["data_recipe"]
    if entry.get("source"):
        src_path = root / entry["source"]
        if src_path.is_file():
            try:
                src = json.loads(src_path.read_text(encoding="utf-8"))
                if isinstance(src.get("data_recipe"), dict):
                    return src["data_recipe"]
            except (OSError, ValueError):
                return None
    return None


def resolve_tasks_path(root: Path, entry: dict | str, *, state_dir: Path | None = None) -> Path:
    """Resolve ``entry["tasks"]`` (or a relative path string) safely within ``data/benchmarks/``, ``root``, or ``state_dir``."""
    if isinstance(entry, str):
        entry = {"tasks": entry, "benchmark_id": "<path>"}
    raw = entry.get("tasks")
    if not raw or not isinstance(raw, str):
        raise DataRecipeError(f"{entry.get('benchmark_id')}: no tasks path configured")
    rel = Path(raw)
    root_resolved = root.resolve()
    if rel.is_absolute():
        data_resolved = default_data_dir(root, state_dir).resolve()
        target = rel.resolve()
        allowed_roots = [root_resolved, data_resolved]
        if state_dir is not None:
            allowed_roots.append(state_dir.resolve())
        if any(target.is_relative_to(base) and target != base for base in allowed_roots):
            return target
        raise DataRecipeError(f"{entry.get('benchmark_id')}: unsafe absolute tasks path outside repo/state dir: {raw!r}")
    parts = rel.parts
    if len(parts) >= 3 and parts[0] == "data" and parts[1] == "benchmarks":
        data_resolved = default_data_dir(root, state_dir).resolve()
        target = data_resolved.joinpath(*parts[2:]).resolve()
        if not target.is_relative_to(data_resolved) or target == data_resolved:
            raise DataRecipeError(f"{entry.get('benchmark_id')}: unsafe tasks path escaping data dir: {raw!r}")
        return target
    target = (root_resolved / rel).resolve()
    if not target.is_relative_to(root_resolved):
        raise DataRecipeError(f"{entry.get('benchmark_id')}: unsafe tasks path escaping repo root: {raw!r}")
    return target


def _collect_asset_specs(root: Path, entry: dict, tasks_path: Path | None, *,
                         include_task_assets: bool = True) -> dict[str, dict]:
    """Collect pinned remote asset specs from composition and optionally per-task ``_assets`` in tasks.jsonl."""
    specs: dict[str, dict] = {}
    comp = entry.get("composition") or {}
    for name, spec in (comp.get("assets") or {}).items():
        if isinstance(spec, dict) and isinstance(spec.get("source"), str) and not spec["source"].startswith("file:"):
            specs[f"composition.{name}"] = spec
    if include_task_assets and tasks_path and tasks_path.is_file():
        for idx, line in enumerate(tasks_path.read_text(encoding="utf-8").splitlines()):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            for scope, container in (("payload", row.get("payload")), ("reference", row.get("reference"))):
                if not isinstance(container, dict):
                    continue
                for name, spec in (container.get("_assets") or {}).items():
                    if isinstance(spec, dict) and isinstance(spec.get("source"), str) and not spec["source"].startswith("file:"):
                        specs[f"task[{idx}].{scope}.{name}"] = spec
    return specs


def _write_text_atomic(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _materialize_rows(entry: dict, recipe: dict, local_file: Path, spec: dict, target_tasks: Path,
                      limit: int | None) -> dict:
    rows = asset_store.rows(local_file, spec)
    row_limit = limit if limit is not None else recipe.get("limit")
    if isinstance(row_limit, int) and row_limit > 0:
        rows = rows[:row_limit]
    mapping = recipe.get("mapping") or {}
    id_col = mapping.get("task_id")
    payload_cols = mapping.get("payload") or {}
    ref_cols = mapping.get("reference") or {}
    out_lines = []
    for idx, row in enumerate(rows):
        task_id = str(row.get(id_col)) if id_col and row.get(id_col) is not None else f"{entry['benchmark_id']}-{idx}"
        payload = {k: row.get(col) for k, col in payload_cols.items()} if payload_cols else {"question": str(row.get("question", ""))}
        reference = {k: row.get(col) for k, col in ref_cols.items()} if ref_cols else {"answer": row.get("answer")}
        out_lines.append(json.dumps({"task_id": task_id, "payload": payload, "reference": reference}, ensure_ascii=False))
    _write_text_atomic(target_tasks, "\n".join(out_lines) + ("\n" if out_lines else ""))
    return {"materialized_tasks": len(out_lines), "tasks_path": str(target_tasks), "tasks_sha256": file_digest(target_tasks)}


def _materialize_from_mapping(root: Path, state_dir: Path, entry: dict, recipe: dict, target_tasks: Path,
                              limit: int | None) -> dict:
    """Declarative tabular asset -> tasks.jsonl materializer (zero custom Python needed)."""
    spec = recipe.get("asset")
    if not isinstance(spec, dict):
        raise DataRecipeError(f"{entry['benchmark_id']}: asset recipe requires an 'asset' spec")
    local_file = asset_store.fetch(root, state_dir, f"{entry['benchmark_id']}.source", spec)
    return _materialize_rows(entry, recipe, local_file, spec, target_tasks, limit)


def _materialize_hf_dataset(root: Path, state_dir: Path, entry: dict, recipe: dict, target_tasks: Path,
                            limit: int | None) -> dict:
    """Pull a pinned JSONL/tabular slice directly from a HuggingFace dataset repo into ``data/benchmarks/<id>/``."""
    uri = recipe.get("uri")
    sha = recipe.get("sha256")
    rev = recipe.get("revision")
    if not isinstance(uri, str) or not uri.startswith("hf://datasets/"):
        raise DataRecipeError(f"{entry['benchmark_id']}: hf-dataset recipe requires uri starting with 'hf://datasets/'")
    if "@" not in uri and isinstance(rev, str) and rev:
        # Insert @<revision> after hf://datasets/<owner>/<repo>
        parts = uri[len("hf://datasets/"):].split("/", 2)
        if len(parts) == 3:
            uri = f"hf://datasets/{parts[0]}/{parts[1]}@{rev}/{parts[2]}"
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise DataRecipeError(f"{entry['benchmark_id']}: hf-dataset recipe requires a 64-char lowercase hex sha256")
    spec: dict = {"source": uri, "sha256": sha}
    if recipe.get("format"):
        spec["format"] = recipe["format"]
    try:
        asset_store.check_spec(f"{entry['benchmark_id']}.hf-slice", spec)
    except Exception as exc:
        raise DataRecipeError(f"{entry['benchmark_id']}: invalid hf-dataset spec: {exc}") from exc
    local_file = asset_store.fetch(root, state_dir, f"{entry['benchmark_id']}.hf-slice", spec)
    if recipe.get("mapping"):
        return _materialize_rows(entry, recipe, local_file, spec, target_tasks, limit)
    try:
        lines = [ln for ln in local_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except UnicodeDecodeError as exc:
        raise DataRecipeError(f"{entry['benchmark_id']}: hf-dataset file is not UTF-8 JSONL (provide 'mapping' for parquet/binary formats)") from exc
    row_limit = limit if limit is not None else recipe.get("limit")
    if isinstance(row_limit, int) and row_limit > 0:
        lines = lines[:row_limit]
    _write_text_atomic(target_tasks, "\n".join(lines) + ("\n" if lines else ""))
    return {"materialized_tasks": len(lines), "tasks_path": str(target_tasks), "tasks_sha256": file_digest(target_tasks)}


_COPYLEFT = re.compile(r"(?:^|[^a-z])(?:gpl|lgpl|agpl|mpl|odbl|cc-by-sa)(?:v\d|[^a-z]|$)", re.I)


def classify_license_policy(license_str: str | None) -> str:
    """Classify an upstream license into ``permissive``, ``copyleft``, or ``pointer_only``."""
    from ..benchmarks.board import license_bucket
    bucket = license_bucket(license_str)
    if bucket == "project":
        return "permissive"
    if bucket == "permissive":
        if license_str and _COPYLEFT.search(license_str):
            return "copyleft"
        return "permissive"
    return "pointer_only"


def _run_fetch_script(root: Path, state_dir: Path, entry: dict, recipe: dict, target_dir: Path,
                      limit: int | None) -> dict:
    """Execute a benchmark-local on-demand fetch script into ``data/benchmarks/<id>/``."""
    bid = entry["benchmark_id"]
    limit = _validate_limit(limit, bid)
    expected_sha = _validate_optional_sha256(recipe.get("sha256"), f"{bid}: data_recipe.sha256")
    script_rel = recipe.get("script")
    if not isinstance(script_rel, str) or not script_rel:
        raise DataRecipeError(f"{bid}: script recipe requires 'script'")
    script_path = (root / script_rel).resolve()
    root_resolved = root.resolve()
    if not script_path.is_relative_to(root_resolved) or not script_path.is_file():
        raise DataRecipeError(f"{bid}: fetch script not found inside repo: {script_rel!r}")
    target_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = target_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    target_tasks = resolve_tasks_path(root, entry, state_dir=state_dir) if entry.get("tasks") else (target_dir / "tasks.jsonl")
    try:
        rel_tasks = target_tasks.resolve().relative_to(target_dir.resolve())
    except ValueError:
        rel_tasks = Path(target_tasks.name)

    staging_dir = Path(tempfile.mkdtemp(prefix=f".{target_dir.name}-stage-", dir=str(target_dir.parent)))
    try:
        staged_tasks = staging_dir / rel_tasks
        staged_tasks.parent.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, str(script_path), "--out", str(staging_dir), "--raw-dir", str(raw_dir),
               "--benchmark-id", bid]
        if limit is not None:
            cmd += ["--limit", str(limit)]
        env = {**os.environ}
        proxy = env.get("DYNBENCH_DATA_PROXY")
        if proxy:
            env["HTTPS_PROXY"] = proxy
            env["HTTP_PROXY"] = proxy
            env["https_proxy"] = proxy
            env["http_proxy"] = proxy
        try:
            done = subprocess.run(cmd, cwd=str(root_resolved), env=env, capture_output=True, text=True, timeout=1800)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DataRecipeError(f"{bid}: fetch script error: {exc}") from exc
        if done.returncode != 0:
            raise DataRecipeError(f"{bid}: fetch script failed ({done.returncode}): {(done.stderr or done.stdout)[-400:]}")
        if not staged_tasks.is_file():
            raise DataRecipeError(
                f"{bid}: fetch script did not produce expected tasks file at {target_tasks}"
            )
        actual_sha = file_digest(staged_tasks)
        if expected_sha and limit is None and actual_sha != expected_sha:
            raise DataRecipeError(
                f"{bid}: materialized {target_tasks.name} sha256 mismatch "
                f"(expected {expected_sha}, got {actual_sha})"
            )
        target_tasks.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged_tasks, target_tasks)
        return {
            "script": script_rel,
            "stdout": done.stdout.strip()[-400:],
            "tasks_path": str(target_tasks),
            "tasks_sha256": actual_sha,
        }
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def pull_benchmark(root: Path, state_dir: Path, entry: dict, *, force: bool = False,
                   limit: int | None = None, include_task_assets: bool = False) -> dict:
    """Download and verify on-demand tasks & benchmark-level pinned remote assets.

    Per-task ``payload._assets`` / ``reference._assets`` (such as thousands of multi-GB
    high-res screenshots or videos) remain lazy and are fetched on demand by ``Composed``
    at task execution time unless ``include_task_assets=True`` is explicitly requested.
    """
    bid = entry["benchmark_id"]
    limit = _validate_limit(limit, bid)
    recipe = get_recipe(root, entry)
    if recipe is not None:
        if "sha256" in recipe and recipe.get("sha256") is not None:
            _validate_optional_sha256(recipe.get("sha256"), f"{bid}: data_recipe.sha256")
        if recipe.get("limit") is not None:
            _validate_limit(recipe.get("limit"), f"{bid}: data_recipe.limit")
    tasks_path = resolve_tasks_path(root, entry, state_dir=state_dir) if entry.get("tasks") else None
    result: dict = {
        "benchmark_id": bid,
        "data_dir": str(benchmark_data_dir(root, state_dir, bid)),
        "assets_fetched": 0,
        "materialized": False,
    }
    if recipe and (force or (tasks_path is not None and not tasks_path.is_file())):
        provider = recipe.get("provider", "script" if recipe.get("script") else "asset")
        target_dir = benchmark_data_dir(root, state_dir, bid)
        target_dir.mkdir(parents=True, exist_ok=True)
        if provider == "script":
            info = _run_fetch_script(root, state_dir, entry, recipe, target_dir, limit)
            result.update(info)
            result["materialized"] = True
        elif provider == "asset":
            if tasks_path is None:
                tasks_path = target_dir / "tasks.jsonl"
            info = _materialize_from_mapping(root, state_dir, entry, recipe, tasks_path, limit)
            result.update(info)
            result["materialized"] = True
        elif provider == "hf-dataset":
            if tasks_path is None:
                tasks_path = target_dir / "tasks.jsonl"
            info = _materialize_hf_dataset(root, state_dir, entry, recipe, tasks_path, limit)
            result.update(info)
            result["materialized"] = True
        else:
            raise DataRecipeError(f"{bid}: unsupported data_recipe provider {provider!r}")

    # Verify optional pinned tasks_sha256 in source.json if tasks_path exists now.
    if tasks_path and tasks_path.is_file() and entry.get("source") and limit is None:
        src_path = root / entry["source"]
        if src_path.is_file():
            try:
                src = json.loads(src_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise DataRecipeError(
                    f"{bid}: unreadable or malformed source.json {entry['source']!r}: {exc}"
                ) from exc
            if not isinstance(src, dict):
                raise DataRecipeError(f"{bid}: malformed source.json {entry['source']!r}: expected JSON object")
            expected = _validate_optional_sha256(src.get("tasks_sha256"), f"{bid}: source.json tasks_sha256")
            if expected and file_digest(tasks_path) != expected:
                data_dir_resolved = default_data_dir(root, state_dir).resolve()
                if result["materialized"] or tasks_path.resolve().is_relative_to(data_dir_resolved):
                    tasks_path.unlink(missing_ok=True)
                raise DataRecipeError(f"{bid}: materialized tasks.jsonl sha256 mismatch (expected {expected})")

    # Pre-fetch benchmark-level pinned remote assets; per-task media stays lazy unless requested.
    specs = _collect_asset_specs(root, entry, tasks_path, include_task_assets=include_task_assets)
    fetched_shas = set()
    for name, spec in specs.items():
        asset_store.fetch(root, state_dir, name, spec)
        fetched_shas.add(spec["sha256"])
    result["assets_fetched"] = len(fetched_shas)
    result["tasks_present"] = bool(tasks_path and tasks_path.is_file())
    return result


def ensure_tasks(root: Path, state_dir: Path, entry: dict) -> Path:
    """Return the path to ``tasks.jsonl``, materializing it on demand if backed by a ``data_recipe``."""
    tasks_path = resolve_tasks_path(root, entry, state_dir=state_dir)
    if tasks_path.is_file():
        return tasks_path
    recipe = get_recipe(root, entry)
    if recipe:
        pull_benchmark(root, state_dir, entry, include_task_assets=False)
        if tasks_path.is_file():
            return tasks_path
    raise FileNotFoundError(
        f"{entry['benchmark_id']}: tasks file missing at {tasks_path} "
        "(run `dynbench data pull --select " + entry["benchmark_id"] + "`)"
    )


def _dir_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def status(root: Path, state_dir: Path, entries: list[dict]) -> dict:
    """Inspect on-demand storage state and disk footprint across selected benchmarks."""
    data_dir = default_data_dir(root, state_dir)
    assets_dir = asset_cache_dir(root, state_dir)
    legacy_assets = state_dir / "assets"
    rows = []
    for entry in entries:
        bid = entry["benchmark_id"]
        recipe = get_recipe(root, entry)
        tasks_path = resolve_tasks_path(root, entry, state_dir=state_dir) if entry.get("tasks") else None
        tasks_present = bool(tasks_path and tasks_path.is_file())
        is_ondemand_tasks = bool(entry.get("tasks", "").startswith("data/benchmarks/"))
        specs = _collect_asset_specs(root, entry, tasks_path)
        unique_shas = {s["sha256"] for s in specs.values()}
        cached_assets = sum(
            1 for h in unique_shas if (assets_dir / h).is_file() or (legacy_assets / h).is_file()
        )
        bdir = benchmark_data_dir(root, state_dir, bid)
        if is_ondemand_tasks:
            mode = "on-demand-materialized" if tasks_present else "on-demand-pending"
        elif unique_shas:
            mode = "assets-cached" if cached_assets == len(unique_shas) else "assets-on-demand"
        else:
            mode = "committed-manifest"
        rows.append({
            "benchmark_id": bid,
            "mode": mode,
            "has_recipe": bool(recipe),
            "tasks_present": tasks_present,
            "remote_assets": len(unique_shas),
            "cached_assets": cached_assets,
            "data_bytes": _dir_bytes(bdir),
        })
    return {
        "schema": "dynbench-data-status/v1",
        "data_dir": str(data_dir),
        "assets_dir": str(assets_dir),
        "assets_bytes": _dir_bytes(assets_dir),
        "benchmarks": rows,
        "summary": {
            "total": len(rows),
            "with_recipe": sum(1 for r in rows if r["has_recipe"]),
            "on_demand_pending": sum(1 for r in rows if r["mode"] == "on-demand-pending"),
            "with_remote_assets": sum(1 for r in rows if r["remote_assets"] > 0),
        },
    }


def clean(root: Path, state_dir: Path, entries: list[dict], *, include_assets: bool = False) -> dict:
    """Remove downloaded cache under ``data/benchmarks/<id>/`` (never touches git-tracked files)."""
    removed = []
    for entry in entries:
        bdir = benchmark_data_dir(root, state_dir, entry["benchmark_id"])
        if bdir.exists():
            freed = _dir_bytes(bdir)
            shutil.rmtree(bdir)
            removed.append({"benchmark_id": entry["benchmark_id"], "freed_bytes": freed})
    assets_freed = 0
    if include_assets:
        adir = asset_cache_dir(root, state_dir)
        if adir.exists():
            assets_freed = _dir_bytes(adir)
            shutil.rmtree(adir)
    return {"schema": "dynbench-data-clean/v1", "removed": removed, "assets_freed_bytes": assets_freed}
