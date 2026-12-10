"""Benchmark catalogs (``dynbench-catalog/v2``).

A catalog is a flat list of entries; each entry names a registered
``task_kind`` and the kind validates the rest. Tags group entries for
selection (``--select pilot``, ``--select terminal`` ...). There is no fixed
benchmark count: adding a benchmark is adding an entry (and, for a new way
of grading, a kind).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import capabilities
from .base import get_kind

DEFAULT_CATALOG = Path("configs/benchmarks/catalog.json")
ENTRY_SCHEMA = "dynbench-benchmark/v1"
PROVENANCE = {"upstream", "authored-fixture", "ported"}
HOST_NEED_TAGS = frozenset({"docker", "x86_64", "kvm", "kvm-or-tart", "gpu", "network_egress"})
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,80}")


def entries_dir(catalog_path: Path, catalog: dict) -> Path | None:
    """Per-benchmark files next to the catalog index (``"entries_dir": "entries"``)."""
    name = catalog.get("entries_dir")
    return catalog_path.parent / name if name else None


def entry_files(catalog_path: Path, catalog: dict) -> list[Path]:
    folder = entries_dir(catalog_path, catalog)
    return sorted(folder.glob("*.json")) if folder and folder.is_dir() else []


def read_entry_file(path: Path) -> dict:
    """One benchmark: ``{"schema", "catalog": <catalog entry>, "upstream": <tracked source> | null}``."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != ENTRY_SCHEMA or not isinstance(data.get("catalog"), dict):
        raise ValueError(f"{path}: expected schema {ENTRY_SCHEMA} with a catalog object")
    if data["catalog"].get("benchmark_id") != path.stem:
        raise ValueError(f"{path}: file name must equal its benchmark_id ({data['catalog'].get('benchmark_id')!r})")
    if data.get("upstream") is not None and not isinstance(data["upstream"], dict):
        raise ValueError(f"{path}: upstream must be an object or null")
    return data


def validate_entry(root: Path, entry: dict) -> None:
    """Validate one catalog entry (id, provenance, host_needs, kind schema, and declared capabilities)."""
    if not isinstance(entry.get("benchmark_id"), str) or not SAFE_ID.fullmatch(entry["benchmark_id"]):
        raise ValueError(f"invalid benchmark_id {entry.get('benchmark_id')!r}")
    if entry.get("provenance") not in PROVENANCE:
        raise ValueError(f"{entry['benchmark_id']}: provenance must be one of {sorted(PROVENANCE)}")
    host_needs = entry.get("host_needs")
    if host_needs is not None:
        if not isinstance(host_needs, list) or not all(isinstance(h, str) for h in host_needs):
            raise ValueError(f"{entry['benchmark_id']}: host_needs must be a list of strings")
        bad = [h for h in host_needs if h not in HOST_NEED_TAGS and not re.fullmatch(r"min_(?:ram|disk)_gb:\d+", h)]
        if bad:
            raise ValueError(f"{entry['benchmark_id']}: unknown host_needs {bad}")
    kind = get_kind(entry.get("task_kind", ""))
    from ..core.data import DataRecipeError, get_recipe
    try:
        get_recipe(root, entry)
    except DataRecipeError as exc:
        raise ValueError(str(exc)) from exc
    kind.check_entry(root, entry)
    capabilities.check_entry(kind, entry)


def load_catalog(root: Path, path: Path | None = None) -> dict:
    path = path or DEFAULT_CATALOG
    full = path if path.is_absolute() else root / path
    catalog = json.loads(full.read_text(encoding="utf-8"))
    if catalog.get("schema") != "dynbench-catalog/v2":
        raise ValueError(f"{path}: expected schema dynbench-catalog/v2")
    # Inline entries (older catalogs, candidate catalogs) plus one file per benchmark under entries_dir.
    entries = list(catalog.get("benchmarks") or []) + [read_entry_file(p)["catalog"] for p in entry_files(full, catalog)]
    catalog = {**catalog, "benchmarks": entries}
    ids = [e.get("benchmark_id") for e in entries]
    if not entries or len(ids) != len(set(ids)):
        raise ValueError("catalog needs at least one benchmark and unique benchmark_id values")
    for entry in entries:
        validate_entry(root, entry)
    return catalog


def select(catalog: dict, selectors: list[str] | None) -> list[dict]:
    """Pick entries by benchmark_id or tag; no selector means entries tagged ``default``."""
    return select_rows(catalog["benchmarks"], selectors)


def select_rows(entries: list[dict], selectors: list[str] | None) -> list[dict]:
    """``select`` over any rows with ``benchmark_id`` and ``tags``. Selectors are ids, tags or ``all``;
    each may also be comma-separated (``--select a,b``), so every command reads them the same way."""
    selectors = [s.strip() for raw in selectors or [] for s in raw.split(",") if s.strip()]
    if not selectors:
        return [e for e in entries if "default" in e.get("tags", [])]
    chosen, known = [], {e["benchmark_id"] for e in entries} | {t for e in entries for t in e.get("tags", [])}
    unknown = [s for s in selectors if s not in known and s != "all"]
    if unknown:
        raise ValueError(f"unknown benchmark or tag: {unknown}")
    for entry in entries:
        if "all" in selectors or entry["benchmark_id"] in selectors or set(entry.get("tags", [])) & set(selectors):
            chosen.append(entry)
    return chosen
