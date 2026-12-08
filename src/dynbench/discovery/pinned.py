"""Compare an observed upstream version with the slice the catalog pins.

Catalog slices are built by reviewed scripts from pinned files and committed;
the maintenance worker never rebuilds them. For a catalog benchmark it only
answers: does the upstream version we just observed still contain exactly the
files the slice was cut from? If yes the job finishes and points at the
committed slice; if not it is blocked as ``review_required`` until a maintainer
re-pins and rebuilds the slice.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from ..core.contracts import BenchmarkVersion, DependencyUnavailable
from ..core.io import file_digest

_HEX64 = re.compile(r"[0-9a-f]{64}")


class ReviewRequired(DependencyUnavailable):
    """Upstream moved away from the pinned files; a maintainer has to re-pin the slice."""


def _is_pin_hash(value: object) -> bool:
    return isinstance(value, str) and (bool(_HEX64.fullmatch(value)) or value.startswith("git-blob:"))


def _extract_file_pins(source: dict) -> dict[str, str]:
    """Extract {upstream_relpath: sha256_or_git_blob} across all supported source.json schemas."""
    files: dict[str, str] = {}

    def _add(name: object, val: object) -> None:
        if isinstance(name, str) and name and _is_pin_hash(val):
            files.setdefault(name, val)

    def _add_mapping(raw: object) -> None:
        if not isinstance(raw, dict):
            return
        for key, val in raw.items():
            if _is_pin_hash(val):
                _add(key, val)
            elif isinstance(val, dict):
                path = val.get("path") or val.get("file") or val.get("relpath") or key
                _add(path, val.get("sha256") or val.get("file_sha256"))

    def _add_list(raw: object) -> None:
        if not isinstance(raw, list):
            return
        for item in raw:
            if isinstance(item, dict):
                path = item.get("relpath") or item.get("file") or item.get("path")
                _add(path, item.get("sha256") or item.get("file_sha256"))

    for key in ("files", "asset_files", "upstream_files"):
        _add_mapping(source.get(key))

    shards = source.get("shards")
    if isinstance(shards, list):
        _add_list(shards)
    elif isinstance(shards, dict):
        _add_mapping(shards)

    assets = source.get("assets")
    if isinstance(assets, list):
        _add_list(assets)
    elif isinstance(assets, dict):
        for key, val in assets.items():
            if isinstance(val, dict):
                path = val.get("path") or val.get("file") or val.get("relpath")
                _add(path, val.get("sha256"))
            elif _is_pin_hash(val) and ("." in key or "/" in key):
                _add(key, val)
            elif isinstance(val, str) and f"{key}_sha256" in assets:
                _add(val, assets[f"{key}_sha256"])

    for file_key, sha_keys in (
        ("file", ("sha256", "file_sha256")),
        ("asset_file", ("asset_sha256", "sha256")),
        ("parquet_path", ("parquet_sha256",)),
        ("evaluation_prompts_file", ("evaluation_prompts_sha256",)),
    ):
        fname = source.get(file_key)
        if isinstance(fname, str) and fname:
            for sk in sha_keys:
                if _is_pin_hash(source.get(sk)):
                    _add(fname, source[sk])
                    break
    return files


def pins(root: Path, entry: dict) -> dict:
    """What a catalog entry is pinned to: an upstream revision and, for datasets, file hashes."""
    source = json.loads((root / entry["source"]).read_text(encoding="utf-8")) if entry.get("source") else {}
    files = _extract_file_pins(source)
    sha256 = next(
        (source[k] for k in ("sha256", "file_sha256", "asset_sha256", "parquet_sha256") if _is_pin_hash(source.get(k))),
        None,
    )
    return {
        "revision": entry.get("upstream_commit") or source.get("revision"),
        "files": files,
        "sha256": sha256,
        "tasks_sha256": source.get("tasks_sha256"),
    }


def _content_hash(root: Path, entry: dict, pinned: dict, version: BenchmarkVersion) -> str:
    tasks = entry.get("tasks")
    if tasks:
        from ..core.data import get_recipe, resolve_tasks_path
        tpath = resolve_tasks_path(root, entry)
        if tpath.is_file():
            return file_digest(tpath)
        recipe = get_recipe(root, entry)
        if isinstance(recipe, dict) and _is_pin_hash(recipe.get("sha256")):
            return recipe["sha256"]
        if _is_pin_hash(pinned.get("tasks_sha256")):
            return pinned["tasks_sha256"]
    return version.version_id


class PinnedSliceAdapter:
    """Maintenance adapter for catalog benchmarks (``adapter: pinned-slice`` / ``composed-on-demand``)."""

    def __init__(self, root: Path = Path("."), catalog: Path | None = None):
        self.root, self.catalog = root, catalog

    def entry(self, benchmark_id: str) -> dict:
        from ..benchmarks.catalog import load_catalog
        for entry in load_catalog(self.root, self.catalog)["benchmarks"]:
            if entry["benchmark_id"] == benchmark_id:
                return entry
        raise DependencyUnavailable(f"{benchmark_id} is not in the catalog")

    def import_suite(self, state_dir: Path, version: BenchmarkVersion, limit: int, seed: int = 42) -> dict:
        entry = self.entry(version.benchmark_id)
        pinned = pins(self.root, entry)
        observed = version.assets.get("files")
        if "dataset" in version.assets and isinstance(observed, dict):
            if pinned["files"]:
                # A dataset: the slice stays valid while every file it was cut from is byte-identical upstream.
                # Non-LFS HF files report git-blob SHA-1 while source.json may record plain SHA-256: fall back
                # to revision comparison when a present file is in a different hash namespace.
                moved = []
                needs_rev_check = False
                for name, sha in pinned["files"].items():
                    obs = observed.get(name)
                    if obs is None:
                        moved.append(name)
                    elif obs.startswith("git-blob:") != sha.startswith("git-blob:"):
                        needs_rev_check = True
                    elif obs != sha:
                        moved.append(name)
                if moved:
                    raise ReviewRequired("pinned files changed upstream: " + ", ".join(sorted(moved)))
                if needs_rev_check and pinned["revision"] and version.revision != pinned["revision"]:
                    raise ReviewRequired(f"upstream dataset moved from {str(pinned['revision'])[:12]}")
            elif pinned["revision"]:
                if version.revision != pinned["revision"]:
                    raise ReviewRequired(f"upstream dataset moved from {str(pinned['revision'])[:12]}")
            else:
                raise DependencyUnavailable("no pin to compare this observation with")
        elif "sha256" in version.assets:
            if not pinned["sha256"]:
                raise DependencyUnavailable("no pin to compare this observation with")
            if version.assets["sha256"] != pinned["sha256"]:
                raise ReviewRequired("pinned file changed upstream")
        elif "repository" in version.assets:
            if not pinned["revision"]:
                raise DependencyUnavailable("no pin to compare this observation with")
            if version.revision != pinned["revision"]:
                raise ReviewRequired(f"upstream HEAD moved from {str(pinned['revision'])[:12]}")
        elif not (entry.get("provenance") == "ported" and isinstance(observed, dict)):
            raise DependencyUnavailable("no pin to compare this observation with")
        tasks = entry.get("tasks")
        return {"slice": tasks or entry.get("desktop_config"), "pinned_revision": pinned["revision"],
                "observed_revision": version.revision,
                "content_hash": _content_hash(self.root, entry, pinned, version)}
