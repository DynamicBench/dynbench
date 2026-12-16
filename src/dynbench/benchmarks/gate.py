"""Merge gate for benchmark changes: certify every benchmark a branch touches.

A pull request that adds or changes a benchmark's entry, tasks or source must carry a *certify record*,
``configs/benchmarks/certified/<id>.json``: the JSON of a full ``bench certify`` (judge controls and a
smoke run, made by the worker with real models). The gate, which runs without keys or models:

* re-runs the offline ``certify`` checks (entry, catalog, files, validate, rule/code controls, upstream,
  license); Docker-task controls are left to the record, a CI runner has no task images;
* checks the record: same benchmark, not failed, smoke passed, controls passed (skipped only for desktop
  kinds), and its fingerprint (sha256 of entry, tasks, source) matches the files on the branch, so a record
  made before a later edit does not count.

A change to a kind's code re-runs the offline checks of every benchmark of that kind but does not demand
new records (a kind fix should not force paid reruns of every benchmark using it).
"""
from __future__ import annotations

import inspect
import json
import subprocess
from pathlib import Path

from .base import RunContext, all_kinds
from .catalog import DEFAULT_CATALOG
from .certify import RECORDS_DIR, certify, fingerprint

ENTRIES = "configs/benchmarks/entries/"
KINDS = "src/dynbench/benchmarks/kinds/"
# Composed tasks can override graders per task, so check every composed entry.
SHARED_GRADER_KINDS = {
    "src/dynbench/compose/graders.py": {"composed"},
    "src/dynbench/compose/judges.py": {"composed"},
    "src/dynbench/compose/runners.py": {"composed"},
    "src/dynbench/compose/kernels.py": {"composed"},
    KINDS + "latex.py": {"composed"},
    KINDS + "rule.py": {"composed", "mcq-image"},
    KINDS + "judge.py": {"composed"},
    "src/dynbench/execution/code_eval.py": {"code", "code-numpy"},
}
GRADER_IMAGE_KINDS = {
    "benchmarks/python-code-grader": {"code", "code-numpy"},
    "benchmarks/script-grader": {"composed"},
}
NO_CONTROLS_IN_CI = {"docker-task", "docker-grader", "desktop-vm"}
# Kinds whose controls require external prepared caches (e.g. pinned images under <state>/images/)
# unavailable on a clean CI runner; the committed certify record vouches for them.
NO_CONTROLS_KINDS_IN_CI = {"mcq-image"}


def changed_paths(root: Path, base: str) -> list[str]:
    out = subprocess.run(["git", "diff", "--name-only", f"{base}...HEAD"], cwd=root, check=True,
                         capture_output=True, text=True).stdout
    return [line for line in out.splitlines() if line.strip()]


def affected(paths: list[str], entries: list[dict], kind_modules: dict[str, str]) -> dict[str, dict]:
    """benchmark_id -> {"reasons": [...], "record_required": bool} for the changed paths.

    ``entries`` are catalog entries on the branch; ``kind_modules`` maps a kind name to the module file
    (``kinds/<file>.py``) that defines it. Benchmarks removed on the branch are not in ``entries``.
    """
    by_folder: dict[str, set[str]] = {}
    for entry in entries:
        for key in ("tasks", "source"):
            if entry.get(key):
                by_folder.setdefault(str(Path(entry[key]).parent) + "/", set()).add(entry["benchmark_id"])
    known = {e["benchmark_id"]: e for e in entries}
    result: dict[str, dict] = {}

    def add(bid: str, reason: str, record: bool):
        row = result.setdefault(bid, {"reasons": [], "record_required": False})
        row["reasons"].append(reason)
        row["record_required"] = row["record_required"] or record

    for path in paths:
        name = Path(path).stem
        image_kinds = set()
        for folder, fkinds in GRADER_IMAGE_KINDS.items():
            if path == folder or path.startswith(folder + "/"):
                image_kinds.update(fkinds)
        if path.startswith(ENTRIES) and path.endswith(".json") and name in known:
            add(name, path, True)
        elif path.startswith(str(RECORDS_DIR) + "/") and path.endswith(".json") and name in known:
            add(name, path, True)
        elif path in SHARED_GRADER_KINDS or image_kinds or (path.startswith(KINDS) and path.endswith(".py")):
            kinds = image_kinds.union(SHARED_GRADER_KINDS.get(path, ()))
            kinds.update(kind for kind, module in kind_modules.items() if path == KINDS + module)
            for entry in entries:
                if entry.get("task_kind") in kinds:
                    add(entry["benchmark_id"], path, False)
        else:
            for folder, ids in by_folder.items():
                if path.startswith(folder):
                    for bid in ids:
                        add(bid, path, True)
    return result


def record_problems(record: dict | None, benchmark_id: str, current: dict, environment: str) -> list[str]:
    """Why a committed certify record does not vouch for the benchmark as it is on the branch (empty: it does)."""
    if record is None:
        return [f"no certify record: run bench certify {benchmark_id} --config ... --models <cheap model> --limit 2 "
                f"[--judge <model>] --output {RECORDS_DIR}/{benchmark_id}.json and commit it"]
    problems = []
    if record.get("schema") != "dynbench-certify/v1" or record.get("benchmark_id") != benchmark_id:
        problems.append("record is not a dynbench-certify/v1 report for this benchmark")
    if record.get("status") == "fail":
        problems.append(f"record status is fail: {record.get('failed')}")
    checks = {c.get("check"): c.get("status") for c in record.get("checks") or []}
    if checks.get("smoke") != "pass":
        problems.append(f"smoke is {checks.get('smoke')}: a record needs a real run (--models, --limit 2)")
    if checks.get("controls") != "pass" and not (checks.get("controls") == "skipped" and environment == "desktop-vm"):
        problems.append(f"controls is {checks.get('controls')}" + (" (judge kind: pass --judge)"
                                                                   if environment == "model-judge" else ""))
    if record.get("fingerprint") != current:
        stale = sorted(k for k in set(current) | set(record.get("fingerprint") or {})
                       if current.get(k) != (record.get("fingerprint") or {}).get(k))
        problems.append(f"record is stale: {', '.join(stale) or 'fingerprint'} changed since it was made; certify again")
    return problems


def _composed_needs_external_controls(entry: dict, root: Path | None = None) -> bool:
    """True when a composed entry needs Docker, remote/gated assets, or external MCP/services unavailable in CI."""
    comp = entry.get("composition") or {}
    interaction = comp.get("interaction") or {}
    if interaction.get("type") in {"tools", "agent"} or interaction.get("mcp_servers") or interaction.get("services"):
        return True
    inputs = comp.get("inputs") or {}
    if inputs.get("images") or inputs.get("audio") or inputs.get("video"):
        return True
    remote_prefixes = ("hf://", "https://", "http://", "git+https://", "kaggle://")
    assets = comp.get("assets") or {}
    if any(isinstance(a, dict) and str(a.get("source") or "").startswith(remote_prefixes) for a in assets.values()):
        return True
    if root is not None and entry.get("tasks") and (root / entry["tasks"]).is_file():
        import itertools
        with (root / entry["tasks"]).open(encoding="utf-8") as fh:
            head_lines = list(itertools.islice(fh, 20))
        for line in head_lines:
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            for section in ("payload", "reference"):
                per_task = (obj.get(section) or {}).get("_assets") or {}
                if any(isinstance(a, dict) and str(a.get("source") or "").startswith(remote_prefixes) for a in per_task.values()):
                    return True
    def _grader_uses_docker(g) -> bool:
        if not isinstance(g, dict):
            return False
        if g.get("type") in {"script", "program", "kernel-opt"}:
            return True
        if g.get("type") == "all":
            return any(_grader_uses_docker(p) for p in g.get("of") or [])
        return False
    return _grader_uses_docker(comp.get("grader"))


def _unlisted_fixture_ids(root: Path, catalog_path: Path) -> set[str]:
    """Entry stems marked ``"unlisted_fixture": true`` (retained only for unit-test fixtures)."""
    from .catalog import entry_files
    full = catalog_path if catalog_path.is_absolute() else root / catalog_path
    raw = json.loads(full.read_text(encoding="utf-8"))
    unlisted: set[str] = set()
    for path in entry_files(full, raw):
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(body, dict) and body.get("unlisted_fixture") is True:
            unlisted.add(path.stem)
    return unlisted


def run(root: Path, state_dir: Path, base: str | None = None, ids: list[str] | None = None,
        catalog_path: Path = DEFAULT_CATALOG) -> dict:
    from .catalog import load_catalog
    catalog = load_catalog(root, catalog_path)
    kinds = all_kinds()
    modules = {name: Path(inspect.getfile(type(k))).name for name, k in kinds.items()}
    if ids:
        targets = {bid: {"reasons": ["--ids"], "record_required": True} for bid in ids}
    else:
        unlisted = _unlisted_fixture_ids(root, catalog_path)
        active_entries = [e for e in catalog["benchmarks"] if e.get("benchmark_id") not in unlisted]
        targets = affected(changed_paths(root, base or "origin/main"), active_entries, modules)
    entries = {e["benchmark_id"]: e for e in catalog["benchmarks"]}
    rows = []
    for bid, why in sorted(targets.items()):
        entry = entries.get(bid) or {}
        task_kind = entry.get("task_kind", "")
        environment = kinds[task_kind].environment if task_kind in kinds else ""
        run_controls = (
            environment not in NO_CONTROLS_IN_CI
            and task_kind not in NO_CONTROLS_KINDS_IN_CI
            and not (task_kind == "composed" and _composed_needs_external_controls(entry, root))
        )
        report = certify(root, RunContext(root, state_dir), bid, catalog_path=catalog_path,
                         controls=run_controls, allow_unmaterialized=not why["record_required"])
        problems = [f"offline certify failed: {report['failed']}"] if report["status"] == "fail" else []
        record_required = why["record_required"] or report.get("needs_data_pull", False)
        if record_required:
            path = root / RECORDS_DIR / f"{bid}.json"
            record = None
            corrupt = False
            if path.is_file():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    record = loaded if isinstance(loaded, dict) else None
                except (OSError, ValueError):
                    problems.append(f"corrupt certify record JSON at {RECORDS_DIR}/{bid}.json")
                    corrupt = True
            if not corrupt:
                problems += record_problems(record, bid, fingerprint(root, bid, catalog_path, state_dir=state_dir), environment)
        rows.append({"benchmark_id": bid, "ok": not problems, "problems": problems, **why, "record_required": record_required,
                     "offline": {"status": report["status"], "failed": report["failed"], "skipped": report["skipped"],
                                 "needs_data_pull": report.get("needs_data_pull", False)}})
    return {"schema": "dynbench-gate/v1", "base": None if ids else (base or "origin/main"),
            "ok": all(r["ok"] for r in rows), "benchmarks": rows}
