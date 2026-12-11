from __future__ import annotations

import io
import json
import re
import subprocess
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import pytest

from dynbench.cli.main import main as cli_main
from dynbench.core.io import file_digest
from dynbench.publishing import hf_export
from dynbench.publishing.hf_export import (
    ACCELERATION_SCHEMA,
    BUNDLE_MANIFEST_SCHEMA,
    ERRATA_SCHEMA,
    export_hf_bundle,
    scan_text_for_leaks,
)
from dynbench.selection.dynamic_state import SotaDynamicState

REPO_ROOT = Path(__file__).resolve().parents[1]


def _parse_frontmatter(readme_text: str) -> dict:
    assert readme_text.startswith("---\n")
    _, yaml_block, _ = readme_text.split("---\n", 2)
    try:
        import yaml

        parsed = yaml.safe_load(yaml_block)
        assert isinstance(parsed, dict)
        return parsed
    except ImportError:
        # Lightweight structural parser fallback if PyYAML is absent.
        configs = []
        current = None
        for line in yaml_block.splitlines():
            s = line.strip()
            if s.startswith("- config_name:"):
                current = {"config_name": s.split(":", 1)[1].strip(), "data_files": []}
                configs.append(current)
            elif s.startswith("path:") and current is not None:
                current["data_files"].append({"path": s.split(":", 1)[1].strip()})
        return {"configs": configs}


def _make_sample_sota_state(state_dir: Path) -> SotaDynamicState:
    mgr = SotaDynamicState(state_dir)
    # Two unanimous-failure tasks ingested -> both start as "candidate".
    rows = [
        {
            "benchmark_id": "mmlu_pro-upstream",
            "task_id": "task-approved",
            "model_config_id": "vps-edge-gpt-6-luna",
            "attempt": 1,
            "passed": False,
            "task_protocol_hash": "proto-v1",
            "revision_hash": "rev-approved-1",
        },
        {
            "benchmark_id": "mmlu_pro-upstream",
            "task_id": "task-unreviewed",
            "model_config_id": "vps-edge-gpt-6-luna",
            "attempt": 1,
            "passed": False,
            "task_protocol_hash": "proto-v1",
            "revision_hash": "rev-candidate-1",
        },
        {
            "benchmark_id": "mmlu_pro-upstream",
            "task_id": "task-graduated",
            "model_config_id": "vps-edge-gpt-6-luna",
            "attempt": 1,
            "passed": False,
            "task_protocol_hash": "proto-v1",
            "revision_hash": "rev-grad-1",
        },
    ]
    mgr.ingest_bench_journals(rows, panel=["vps-edge-gpt-6-luna"], min_attempts=1)
    # Approve two tasks; leave task-unreviewed as status == "candidate".
    mgr.review_task(
        "mmlu_pro-upstream/task-approved",
        "approve",
        reviewer="maintainer-a",
        reason="Verified 0%-FN unanimous failure",
    )
    mgr.review_task(
        "mmlu_pro-upstream/task-graduated",
        "approve",
        reviewer="maintainer-a",
        reason="Verified 0%-FN unanimous failure",
    )
    # Graduate task-graduated with 2 passing attempts from a newer model.
    pass_rows = [
        {
            "benchmark_id": "mmlu_pro-upstream",
            "task_id": "task-graduated",
            "model_config_id": "openlux-gemini-4-pro",
            "attempt": 1,
            "passed": True,
            "output_truncated": False,
            "task_protocol_hash": "proto-v1",
            "revision_hash": "rev-grad-1",
        },
        {
            "benchmark_id": "mmlu_pro-upstream",
            "task_id": "task-graduated",
            "model_config_id": "openlux-gemini-4-pro",
            "attempt": 2,
            "passed": True,
            "output_truncated": False,
            "task_protocol_hash": "proto-v1",
            "revision_hash": "rev-grad-1",
        },
    ]
    mgr.ingest_bench_journals(pass_rows, panel=["vps-edge-gpt-6-luna"], min_attempts=1, confirm_passes=2)
    return mgr


def test_errata_and_acceleration_ledgers_schema_and_commits() -> None:
    errata_path = REPO_ROOT / "configs/benchmarks/errata.json"
    accel_path = REPO_ROOT / "configs/benchmarks/acceleration.json"
    errata = json.loads(errata_path.read_text(encoding="utf-8"))
    accel = json.loads(accel_path.read_text(encoding="utf-8"))

    assert errata["schema"] == ERRATA_SCHEMA
    assert errata["pointer_only"] is True
    assert len(errata["records"]) >= 6

    required_errata_keys = {
        "id",
        "benchmark_ids",
        "defect_category",
        "severity",
        "fix_commit_sha",
        "fixed_at",
        "root_cause",
        "resolution",
        "verification_evidence",
        "pointer_only",
    }
    shallow_res = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    has_full_history = shallow_res.returncode == 0 and shallow_res.stdout.strip() == "false"

    def _assert_commit_sha(sha: str) -> None:
        assert isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{7,40}", sha), sha
        if has_full_history:
            res = subprocess.run(
                ["git", "cat-file", "-t", sha],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0 and res.stdout.strip() == "commit", sha

    covered_errata_benchmarks = set()
    for rec in errata["records"]:
        assert required_errata_keys.issubset(rec.keys())
        assert rec["pointer_only"] is True
        assert isinstance(rec["benchmark_ids"], list) and rec["benchmark_ids"]
        covered_errata_benchmarks.update(rec["benchmark_ids"])
        if rec.get("defect_category") == "upstream_dataset_defect":
            assert rec["fix_commit_sha"] == "upstream-unfixed"
        else:
            _assert_commit_sha(rec["fix_commit_sha"])

    assert {
        "devrev-enterprise-bench-upstream",
        "intphys2-upstream",
        "mcpmark-upstream",
        "agentif-upstream",
        "kernelbench-upstream",
        "sol-execbench-upstream",
        "macagentbench-upstream",
        "ifbench-upstream",
        "erqa-upstream",
        "aethercode-upstream",
        "baxbench-upstream",
        "frontierscience-upstream",
        "multichallenge-upstream",
        "livecodebench-upstream",
    }.issubset(covered_errata_benchmarks)
    assert scan_text_for_leaks(errata_path.read_text(encoding="utf-8"), root=REPO_ROOT) == []

    assert accel["schema"] == ACCELERATION_SCHEMA
    assert accel["pointer_only"] is True
    assert len(accel["records"]) >= 6

    required_accel_keys = {
        "id",
        "title",
        "component",
        "benchmark_ids",
        "optimization_category",
        "commit_shas",
        "verified_at",
        "baseline_summary",
        "optimization_summary",
        "measured_speedup",
        "metrics",
        "equivalence_proof",
        "zero_leak_verified",
        "pointer_only",
    }
    for rec in accel["records"]:
        assert required_accel_keys.issubset(rec.keys())
        assert rec["pointer_only"] is True
        assert rec["zero_leak_verified"] is True
        assert isinstance(rec["commit_shas"], list) and rec["commit_shas"]
        for sha in rec["commit_shas"]:
            _assert_commit_sha(sha)
    assert scan_text_for_leaks(accel_path.read_text(encoding="utf-8"), root=REPO_ROOT) == []


def test_export_hf_bundle_four_tables_and_frontmatter(tmp_path: Path) -> None:
    out_dir = tmp_path / "hf-bundle"
    result = export_hf_bundle(REPO_ROOT, out_dir)

    assert result["org"] == "DynamicBench"
    assert result["repo"] == "dynbench"
    assert result["pointer_only"] is True
    assert result["include_candidates"] is False
    assert result["preview_only"] is False
    assert result["uploaded"] is False
    assert result["privacy_check"] == "passed"

    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == BUNDLE_MANIFEST_SCHEMA
    assert manifest["preview_only"] is False
    assert manifest["pointer_only"] is True
    assert manifest["uploaded"] is False
    assert manifest["format"] in {"parquet+jsonl", "jsonl"}

    bmeta = manifest["tables"]["benchmarks_status"]
    assert bmeta["catalog_entries"] >= 176
    assert bmeta["certified_entries"] >= 74
    assert bmeta["tracked_items"] + bmeta["catalog_entries"] >= 1160
    assert bmeta["tracked_families"] >= 1160
    assert manifest["tables"]["errata_and_fixes"]["row_count"] >= 6
    assert manifest["tables"]["accel_equivalence"]["row_count"] >= 6
    assert manifest["tables"]["sota_fail"]["row_count"] == 0
    assert manifest["tables"]["sota_events"]["row_count"] == 0

    # Verify SHA-256 digests and sizes for every exported file.
    for rel, meta in manifest["files"].items():
        path = out_dir / rel
        assert path.is_file(), rel
        assert file_digest(path) == meta["sha256"]
        assert path.stat().st_size == meta["bytes"]

    # Verify README YAML frontmatter configs and target file paths.
    readme_text = (out_dir / "README.md").read_text(encoding="utf-8")
    fm = _parse_frontmatter(readme_text)
    cfg_names = [c["config_name"] for c in fm["configs"]]
    assert cfg_names == [
        "benchmarks_status",
        "errata_and_fixes",
        "accel_equivalence",
        "sota_fail",
        "sota_events",
    ]
    for cfg in fm["configs"]:
        for df in cfg["data_files"]:
            assert (out_dir / df["path"]).is_file(), df["path"]

    # Verify model labels in benchmarks_status are sanitized (zero internal prefixes).
    status_jsonl = (out_dir / "data/benchmarks_status/benchmarks_status.jsonl").read_text(encoding="utf-8")
    assert "vps-" not in status_jsonl
    assert "openlux-" not in status_jsonl

    # If Parquet was written, verify every Parquet file reads cleanly with matching row count.
    if manifest["parquet"]:
        import pyarrow.parquet as pq

        for cfg_name, tmeta in manifest["tables"].items():
            pq_path = out_dir / tmeta["parquet"]
            table = pq.ParquetFile(pq_path).read()
            assert table.num_rows == tmeta["row_count"], cfg_name


def test_sota_candidates_excluded_by_default_and_preview_flag(tmp_path: Path) -> None:
    state_dir = tmp_path / "sota-state"
    _make_sample_sota_state(state_dir)

    # 1. Default safe export: excludes status == "candidate" and its events.
    safe_out = tmp_path / "hf-safe"
    res_safe = export_hf_bundle(REPO_ROOT, safe_out, sota_state_dir=state_dir)
    assert res_safe["preview_only"] is False
    assert res_safe["include_candidates"] is False

    safe_manifest = json.loads((safe_out / "manifest.json").read_text(encoding="utf-8"))
    assert safe_manifest["preview_only"] is False
    assert safe_manifest["tables"]["sota_fail"]["row_count"] == 2
    assert safe_manifest["tables"]["sota_fail"]["excluded_candidates"] == 1
    assert safe_manifest["tables"]["sota_events"]["excluded_events"] >= 1

    safe_tasks = [
        json.loads(line)
        for line in (safe_out / "data/sota_fail/tasks_state.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert {r["canonical_key"] for r in safe_tasks} == {
        "mmlu_pro-upstream/task-approved",
        "mmlu_pro-upstream/task-graduated",
    }
    assert all(r["status"] != "candidate" for r in safe_tasks)
    # Verify internal prefixes were sanitized from SOTA model outcomes and events.
    raw_tasks_text = (safe_out / "data/sota_fail/tasks_state.jsonl").read_text(encoding="utf-8")
    raw_events_text = (safe_out / "data/sota_fail/events.jsonl").read_text(encoding="utf-8")
    assert "vps-edge-" not in raw_tasks_text
    assert "openlux-" not in raw_events_text
    assert "task-unreviewed" not in raw_events_text
    assert "gpt-6-luna" in raw_tasks_text
    assert "gemini-4-pro" in raw_events_text

    # 2. Preview export with include_candidates=True: includes candidates AND stamps preview_only=True.
    preview_out = tmp_path / "hf-preview"
    res_preview = export_hf_bundle(
        REPO_ROOT,
        preview_out,
        sota_state_dir=state_dir,
        include_candidates=True,
    )
    assert res_preview["preview_only"] is True
    assert res_preview["include_candidates"] is True

    prev_manifest = json.loads((preview_out / "manifest.json").read_text(encoding="utf-8"))
    assert prev_manifest["preview_only"] is True
    assert prev_manifest["tables"]["sota_fail"]["row_count"] == 3
    assert prev_manifest["tables"]["sota_fail"]["excluded_candidates"] == 0
    assert "PREVIEW ONLY" in (preview_out / "README.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "bad_snippet,expected_category",
    [
        ("leaked path /Users/alice/private/key.txt", "local home path"),
        ("leaked token sk-proj-1234567890abcdef123456", "API key"),
        ("leaked hf token hf_abcdef1234567890123456", "HF token"),
        ("leaked host 10.20.30.40 in metadata", "IPv4 address"),
    ],
)
def test_builtin_privacy_leak_check_refuses_to_write(
    tmp_path: Path,
    bad_snippet: str,
    expected_category: str,
) -> None:
    bad_errata = json.loads((REPO_ROOT / "configs/benchmarks/errata.json").read_text(encoding="utf-8"))
    bad_errata["records"][0]["resolution"] = bad_snippet
    bad_errata_path = tmp_path / "bad_errata.json"
    bad_errata_path.write_text(json.dumps(bad_errata), encoding="utf-8")

    out_dir = tmp_path / "must-not-exist"
    with pytest.raises(ValueError, match=expected_category):
        export_hf_bundle(REPO_ROOT, out_dir, errata_path=bad_errata_path)
    assert not out_dir.exists()


def test_privacy_leak_check_catches_private_name_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DYNBENCH_PRIVATE_NAMES", "secret-cluster-alpha")
    bad_accel = json.loads((REPO_ROOT / "configs/benchmarks/acceleration.json").read_text(encoding="utf-8"))
    bad_accel["records"][0]["equivalence_proof"] = "Verified on secret-cluster-alpha host"
    bad_accel_path = tmp_path / "bad_accel.json"
    bad_accel_path.write_text(json.dumps(bad_accel), encoding="utf-8")

    out_dir = tmp_path / "must-not-write-private-name"
    with pytest.raises(ValueError, match="private name"):
        export_hf_bundle(REPO_ROOT, out_dir, acceleration_path=bad_accel_path)
    assert not out_dir.exists()


def test_jsonl_fallback_when_pyarrow_unavailable(tmp_path: Path) -> None:
    out_dir = tmp_path / "hf-jsonl-only"
    with mock.patch.object(hf_export, "_parquet_available", return_value=False):
        res = export_hf_bundle(REPO_ROOT, out_dir)
    assert res["format"] == "jsonl"
    assert res["parquet"] is False
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["format"] == "jsonl"
    assert all(t["parquet"] is None for t in manifest["tables"].values())
    fm = _parse_frontmatter((out_dir / "README.md").read_text(encoding="utf-8"))
    for cfg in fm["configs"]:
        for df in cfg["data_files"]:
            assert df["path"].endswith(".jsonl")
            assert (out_dir / df["path"]).is_file()


def test_cli_publish_export_hf(tmp_path: Path) -> None:
    state_dir = tmp_path / "sota-state"
    _make_sample_sota_state(state_dir)
    out_dir = tmp_path / "cli-out"

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main([
            "publish",
            "export-hf",
            "--root",
            str(REPO_ROOT),
            "--output",
            str(out_dir),
            "--sota-state-dir",
            str(state_dir),
            "--hf-org",
            "DynamicBench",
            "--hf-repo",
            "dynbench",
        ])
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["uploaded"] is False
    assert payload["preview_only"] is False
    assert payload["tables"]["sota_fail"] == 2
    assert (out_dir / "manifest.json").is_file()
    assert (out_dir / "README.md").is_file()
