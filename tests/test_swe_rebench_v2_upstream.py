"""Unit tests for swe-rebench-v2-upstream pointer-only config and fetch.py."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from dynbench.benchmarks.certify import fingerprint

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_fetch():
    spec = importlib.util.spec_from_file_location(
        "swe_rebench_v2_fetch",
        REPO_ROOT / "benchmarks/swe-rebench-v2-upstream/fetch.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_swe_rebench_v2_pointer_only_and_certified_record():
    entry = json.loads((REPO_ROOT / "configs/benchmarks/entries/swe-rebench-v2-upstream.json").read_text())
    source = json.loads((REPO_ROOT / "benchmarks/swe-rebench-v2-upstream/source.json").read_text())
    cert = json.loads((REPO_ROOT / "configs/benchmarks/certified/swe-rebench-v2-upstream.json").read_text())

    assert not (REPO_ROOT / "benchmarks/swe-rebench-v2-upstream/tasks.jsonl").exists()
    assert "t0-probe" not in entry["catalog"]["tags"]
    assert entry["catalog"]["task_kind"] == "repo-patch"
    assert entry["catalog"]["tasks"] == "data/benchmarks/swe-rebench-v2-upstream/tasks.jsonl"
    assert entry["catalog"]["data_recipe"]["sha256"] == source["tasks_sha256"]
    assert source["tasks_count"] == 32079
    assert source["dropped_count"] == 0
    assert cert["status"] == "pass"
    assert cert["fingerprint"] == fingerprint(REPO_ROOT, "swe-rebench-v2-upstream")


def test_swe_rebench_v2_row_to_task_and_pr_fallback():
    mod = _load_fetch()
    row = {
        "instance_id": "wtforms__wtforms-614",
        "repo": "wtforms/wtforms",
        "base_commit": "848d28d",
        "language": "python",
        "license": "BSD-3-Clause",
        "image_name": "docker.io/swerebenchv2/wtforms-wtforms:614-848d28d",
        "problem_statement": "",
        "pr_description": "Fallback PR description",
        "patch": "diff --git a/a.py b/a.py\n+x\n",
        "test_patch": "diff --git a/t.py b/t.py\n+y\n",
        "FAIL_TO_PASS": ["tests/test_a.py::test_1"],
        "PASS_TO_PASS": [],
        "install_config": {"test_cmd": "pytest", "log_parser": "parse_log_pytest"},
    }
    task = mod.row_to_task(row)
    assert task["task_id"] == "swe-rebench-v2:wtforms__wtforms-614"
    assert task["payload"]["workdir"] == "/wtforms"
    assert task["payload"]["problem_statement"] == "Fallback PR description"
    assert "image_digest" in task["payload"]
    assert "patch" not in task["payload"] and "test_patch" not in task["payload"]
    assert task["reference"]["grader_mode"] == "swe-rebench-v2"
