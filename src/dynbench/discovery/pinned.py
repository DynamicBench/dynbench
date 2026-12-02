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
from pathlib import Path

from ..core.contracts import BenchmarkVersion, DependencyUnavailable
from ..core.io import file_digest


class ReviewRequired(DependencyUnavailable):
    """Upstream moved away from the pinned files; a maintainer has to re-pin the slice."""


def pins(root: Path, entry: dict) -> dict:
    """What a catalog entry is pinned to: an upstream revision and, for datasets, file hashes."""
    source = json.loads((root / entry["source"]).read_text(encoding="utf-8")) if entry.get("source") else {}
    files = dict(source.get("files") or {})
    if source.get("file") and source.get("sha256"):
        files[source["file"]] = source["sha256"]
    return {"revision": entry.get("upstream_commit") or source.get("revision"), "files": files,
            "sha256": source.get("sha256")}


class PinnedSliceAdapter:
    """Maintenance adapter for catalog benchmarks (``adapter: pinned-slice``)."""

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
        if pinned["files"] and isinstance(observed, dict) and "dataset" in version.assets:
            # A dataset: the slice stays valid while every file it was cut from is byte-identical upstream.
            moved = sorted(name for name, sha in pinned["files"].items() if observed.get(name) != sha)
            if moved:
                raise ReviewRequired("pinned files changed upstream: " + ", ".join(moved))
        elif "sha256" in version.assets:
            if version.assets["sha256"] != pinned["sha256"]:
                raise ReviewRequired("pinned file changed upstream")
        elif "repository" in version.assets:
            if version.revision != pinned["revision"]:
                raise ReviewRequired(f"upstream HEAD moved from {str(pinned['revision'])[:12]}")
        elif not (entry.get("provenance") == "ported" and isinstance(observed, dict)):
            raise DependencyUnavailable("no pin to compare this observation with")
        tasks = entry.get("tasks")
        return {"slice": tasks or entry.get("desktop_config"), "pinned_revision": pinned["revision"],
                "observed_revision": version.revision,
                "content_hash": file_digest(self.root / tasks) if tasks else version.version_id}
