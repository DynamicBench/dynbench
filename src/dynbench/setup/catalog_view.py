"""Benchmark search and "what does this selection need" for setup.

Everything here reads the committed catalog and task kinds; nothing is downloaded or called.
"""
from __future__ import annotations

import platform
from pathlib import Path

from ..benchmarks import capabilities
from ..benchmarks.base import get_kind
from ..benchmarks.catalog import DEFAULT_CATALOG, load_catalog

# environment -> what the host must provide
HOST_NEEDS = {
    "none": [],
    "docker-grader": ["docker"],
    "docker-task": ["docker"],
    "model-judge": [],
    "desktop-vm": ["kvm", "x86_64"],
}
# kinds whose official images are published for x86_64 only
X86_ONLY_KINDS = {"swe-patch"}
DESKTOP_CONFIG = Path("configs/platforms/desktop.json")


def _desktop_needs(root: Path, entry: dict, *, _cache: dict[Path, dict] | None = None) -> list[str]:
    """Host needs of a desktop entry from its environment's backends (entry's desktop_config or configs/platforms/desktop.json).

    ``vm`` needs KVM on x86_64; ``container`` needs only Docker, on any architecture; ``tart`` needs macOS on
    Apple silicon. An environment that offers a container backend is therefore runnable wherever Docker is.
    Mirrors platforms.environments.choose_backend, which picks the backend at run time.
    """
    import json
    cfg_rel = entry.get("desktop_config") or DESKTOP_CONFIG
    cfg_path = root / cfg_rel
    try:
        if _cache is not None and cfg_path in _cache:
            data = _cache[cfg_path]
        else:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if _cache is not None:
                _cache[cfg_path] = data
        spec = data["environments"][entry["environment"]]
    except (OSError, KeyError, ValueError):
        return list(HOST_NEEDS["desktop-vm"])
    backends = spec.get("backends", ["vm"])
    if "container" in backends:
        return ["docker"]
    if "tart" in backends:
        return ["kvm-or-tart"]
    return list(HOST_NEEDS["desktop-vm"])


def _task_count(root: Path, entry: dict) -> int | None:
    tasks = entry.get("tasks")
    if not tasks:
        return None
    path = root / tasks
    if not path.exists():
        try:
            from ..core.data import resolve_tasks_path
            path = resolve_tasks_path(root, entry)
        except (OSError, ValueError, KeyError):
            pass
    if not path.exists() or path.suffix != ".jsonl":
        return None
    with path.open(encoding="utf-8") as stream:
        return sum(1 for line in stream if line.strip())


def _describe_row(root: Path, entry: dict, *, include_tasks: bool = True,
                  _desktop_cache: dict[Path, dict] | None = None) -> dict:
    kind = get_kind(entry["task_kind"])
    needs = capabilities.needs(kind, entry)
    declared = capabilities.roles(kind, entry)
    roles = list(declared)
    host = list(HOST_NEEDS.get(kind.environment, []))
    if kind.environment == "desktop-vm" and entry.get("environment"):
        host = _desktop_needs(root, entry, _cache=_desktop_cache)
    if entry["task_kind"] in X86_ONLY_KINDS:
        host.append("x86_64")
    if entry["task_kind"] == "composed":
        comp = entry.get("composition") or {}
        inter = comp.get("interaction") or {}
        grader = comp.get("grader") or {}
        g_types = {p.get("type") for p in grader.get("of") or [] if isinstance(p, dict)} if grader.get("type") == "all" else {grader.get("type")}
        if inter.get("type") in {"tools", "agent"} or inter.get("mcp_servers") or inter.get("services") or (g_types & {"script", "program", "kernel-opt"}):
            host.append("docker")
        if "kernel-opt" in g_types:
            host.append("gpu")
    if isinstance(entry.get("host_needs"), list):
        host.extend(entry["host_needs"])
    return {"benchmark_id": entry["benchmark_id"], "task_kind": entry["task_kind"],
            "provenance": entry.get("provenance"), "tags": entry.get("tags", []),
            "tasks": _task_count(root, entry) if include_tasks else None,
            "default_limit": entry.get("default_limit"),
            "grader": kind.grader_id, "environment": kind.environment, "harness": needs["harness"],
            "model_needs": needs["model"], "actions": needs["actions"], "roles": roles,
            "role_details": {k: v for k, v in declared.items() if v},
            "host_needs": sorted(set(host))}


def describe(root: Path, entry: dict) -> dict:
    return _describe_row(root, entry, include_tasks=True)


def search(root: Path = Path("."), query: str = "", *, catalog: Path = DEFAULT_CATALOG) -> list[dict]:
    """Benchmarks whose id, kind, tags or grader contain every word of ``query`` (case-insensitive)."""
    words = query.lower().split()
    rows = []
    desktop_cache: dict[Path, dict] = {}
    for entry in load_catalog(root, catalog)["benchmarks"]:
        row = _describe_row(root, entry, include_tasks=not words, _desktop_cache=desktop_cache)
        haystack = " ".join([row["benchmark_id"], row["task_kind"], row["grader"], row["environment"],
                             str(row["provenance"]), *row["tags"], *row["model_needs"]]).lower()
        if all(w in haystack for w in words):
            if words:
                row["tasks"] = _task_count(root, entry)
            rows.append(row)
    return rows


def host_facts(docker_ok: bool | None = None) -> dict:
    machine = platform.machine().lower()
    arch = "x86_64" if machine in ("x86_64", "amd64") else machine
    kvm = Path("/dev/kvm").exists()
    import shutil
    import subprocess
    if docker_ok is None:
        try:
            docker_ok = bool(shutil.which("docker")) and subprocess.run(
                ["docker", "info"], capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            docker_ok = False
    tart = platform.system() == "Darwin" and arch == "arm64" and bool(shutil.which("tart"))
    try:
        gpu = bool(shutil.which("nvidia-smi")) and subprocess.run(
            ["nvidia-smi", "-L"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        gpu = False
    return {"arch": arch, "kvm": kvm, "docker": docker_ok, "tart": tart, "gpu": gpu}


def requirements(rows: list[dict], models: list[dict] | None = None, host: dict | None = None) -> dict:
    """What the selection needs and what is missing.

    ``models`` are scan results (``{"model", "capabilities", "callable"}``) or config entries
    with the same keys; a role is covered when some callable model has every needed input.
    """
    models = [m for m in (models or []) if m.get("callable", True)]
    host = host or {}
    report = []
    for row in rows:
        problems, notes = [], []
        for need in row["host_needs"]:
            if need == "docker" and host.get("docker") is False:
                problems.append("Docker is not running")
            if need == "x86_64" and host.get("arch") and host["arch"] != "x86_64":
                # Docker Desktop / binfmt run linux/amd64 images under emulation: same image, tests and
                # grading, several times slower. Rows record emulated=true; timeouts are stretched.
                notes.append(f"official images are x86_64: aligned native {host['arch']} rebuilds are used when present "
                             "(dynbench image), otherwise they run emulated (slower; rows record which)")
            if need == "kvm" and host.get("kvm") is False:
                problems.append("needs /dev/kvm (desktop VMs)")
            if need == "kvm-or-tart" and host.get("kvm") is False and not host.get("tart"):
                problems.append("needs /dev/kvm or tart on Apple silicon (desktop VMs)")
            if need == "gpu" and host.get("gpu") is False:
                problems.append("needs a CUDA GPU (nvidia-smi unavailable on this host)")
        fit = [m["model"] for m in models if set(row["model_needs"]) <= set(m.get("capabilities", []))]
        if models and not fit:
            problems.append(f"no selected model accepts {row['model_needs']}")
        report.append({"benchmark_id": row["benchmark_id"], "roles": row["roles"], "model_needs": row["model_needs"],
                       "usable_models": fit, "problems": problems, "notes": notes, "runnable_here": not problems})
    roles = sorted({r for row in rows for r in row["roles"]})
    return {"roles": roles, "needs_judge": "judge" in roles, "benchmarks": report}
