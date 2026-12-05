"""Unit tests for hwe-bench-upstream pointer-only config, OCI digest pins, and fetch.py."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from dynbench.benchmarks.certify import fingerprint

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_fetch():
    spec = importlib.util.spec_from_file_location(
        "hwe_bench_fetch",
        REPO_ROOT / "benchmarks/hwe-bench-upstream/fetch.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_hwe_bench_pointer_only_and_certified_record():
    entry = json.loads((REPO_ROOT / "configs/benchmarks/entries/hwe-bench-upstream.json").read_text())
    source = json.loads((REPO_ROOT / "benchmarks/hwe-bench-upstream/source.json").read_text())
    cert = json.loads((REPO_ROOT / "configs/benchmarks/certified/hwe-bench-upstream.json").read_text())
    digests = json.loads((REPO_ROOT / "benchmarks/hwe-bench-upstream/image_digests.json").read_text())

    assert not (REPO_ROOT / "benchmarks/hwe-bench-upstream/tasks.jsonl").exists()
    assert "t0-probe" not in entry["catalog"]["tags"]
    assert entry["catalog"]["task_kind"] == "repo-patch"
    assert entry["catalog"]["tasks"] == "data/benchmarks/hwe-bench-upstream/tasks.jsonl"
    assert entry["catalog"]["data_recipe"]["sha256"] == source["tasks_sha256"]
    assert source["tasks_count"] == 172
    assert source["dropped_count"] == 245
    assert len(digests) == 172
    assert all(v["digest"].startswith("sha256:") and len(v["digest"]) == 71 for v in digests.values())
    assert cert["status"] == "pass"
    assert cert["fingerprint"] == fingerprint(REPO_ROOT, "hwe-bench-upstream")


def test_hwe_bench_filtering_and_round_robin_ordering():
    mod = _load_fetch()
    sample_rows = [
        {"org": "lowRISC", "repo": "opentitan", "number": 1, "simulation_cost": 1},
        {"org": "openhwgroup", "repo": "cva6", "number": 20, "simulation_cost": 1},
        {"org": "lowRISC", "repo": "ibex", "number": 10, "simulation_cost": 1},
        {"org": "lowRISC", "repo": "ibex", "number": 30, "simulation_cost": 1},
        {"org": "chipsalliance", "repo": "caliptra-rtl", "number": 5, "simulation_cost": 1},
    ]
    ordered, dropped = mod._ordered_open_source_rows(sample_rows)
    assert dropped == 1
    assert [(r["repo"], r["number"]) for r in ordered] == [
        ("ibex", 10),
        ("cva6", 20),
        ("caliptra-rtl", 5),
        ("ibex", 30),
    ]
