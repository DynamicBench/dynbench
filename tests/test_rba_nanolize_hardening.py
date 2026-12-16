"""Regression tests for RBA accelerations and Nanolize P0/P1 audit fixes."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from dynbench.benchmarks.kinds.harbor import HarborTask
from dynbench.compose.runners import resolve_checker_compile_cache, resolve_triton_driver_cache
from dynbench.core.io import digest
from dynbench.core.layer_contracts import GradeResult
from dynbench.environments.profiles import resolve_environment_tier
from dynbench.execution.docker import DockerRunner, DockerTask, HarnessSpec
from dynbench.execution.pool import ContainerBaseSpec, ContainerPool
from dynbench.selection.handoff import HandoffError, ProtocolDriftError, export_handoff, merge_handoff
from dynbench.selection.judge_policy import canonical_model_name, is_self_judging, load_judge_policy

ROOT = Path(__file__).resolve().parents[1]

_rc_spec = importlib.util.spec_from_file_location("run_cascade_hardening_test", ROOT / "scripts/sota/run_cascade.py")
run_cascade = importlib.util.module_from_spec(_rc_spec)
_rc_spec.loader.exec_module(run_cascade)


def test_run_cascade_forbid_email_not_dropped_when_user_present() -> None:
    base_rows = [{
        "provider": "codex",
        "user": "acct_123",
        "email": "protected@example.com",
        "lastServedAt": None,
        "windows": [{"name": "5 hour", "used": 10.0, "remaining": 90.0}],
    }]
    cur_rows = [{
        "provider": "codex",
        "user": "acct_123",
        "email": "protected@example.com",
        "lastServedAt": "2026-12-16T10:00:00Z",
        "windows": [{"name": "5 hour", "used": 12.0, "remaining": 88.0}],
    }]
    snap_base = run_cascade._snapshot_quotas(base_rows)
    snap_cur = run_cascade._snapshot_quotas(cur_rows)
    violations = run_cascade._check_forbidden_accounts(
        snap_base,
        snap_cur,
        [("codex", "protected@example.com")],
        served_only=True,
    )
    assert len(violations) == 1
    assert any(r["metric"] == "last_served_at_changed" for r in violations[0]["reasons"])


def test_run_cascade_served_only_ignores_external_ticks_when_never_served() -> None:
    base_rows = [{
        "provider": "codex",
        "email": "protected@example.com",
        "lastServedAt": None,
        "windows": [{"name": "5 hour", "used": 10.0, "remaining": 90.0}],
    }]
    cur_rows = [{
        "provider": "codex",
        "email": "protected@example.com",
        "lastServedAt": None,
        "windows": [{"name": "5 hour", "used": 15.0, "remaining": 85.0}],
    }]
    violations = run_cascade._check_forbidden_accounts(
        run_cascade._snapshot_quotas(base_rows),
        run_cascade._snapshot_quotas(cur_rows),
        [("codex", "protected@example.com")],
        served_only=True,
    )
    assert violations == []


def test_run_cascade_negative_balance_and_case_insensitive_provider() -> None:
    assert run_cascade._parse_balance("-5.00") == -5.0
    assert run_cascade._parse_balance("¥184.73") == 184.73
    ok, _ = run_cascade._provider_has_quota(
        [{"provider": "DeepSeek", "balance": "-5.00"}],
        "DeepSeek",
        "DeepSeek/deepseek-chat",
    )
    assert ok is False


def test_docker_runner_fifo_and_bad_utf8_do_not_hang_or_crash(tmp_path: Path) -> None:
    fifo_path = tmp_path / "result.json"
    os.mkfifo(fifo_path)
    with pytest.raises(ValueError, match="non-regular"):
        DockerRunner._read_regular_text(fifo_path, 4096)

    bad_utf8 = tmp_path / "trace.jsonl"
    bad_utf8.write_bytes(b"\xff\xfe\xfd")
    with pytest.raises(UnicodeDecodeError):
        DockerRunner._read_regular_text(bad_utf8, 4096)

    with pytest.raises(ValueError, match="tmpfs_mb"):
        HarnessSpec(
            "test/v1",
            "alpine@sha256:" + "a" * 64,
            ("true",),
            tmpfs_mb=0,
        )


def test_pool_evicts_lru_ro_mount_slot_instead_of_locking_up() -> None:
    destroyed: list[str] = []
    spawned = 0

    def fake_run(cmd, **_kwargs):
        nonlocal spawned
        if "rm" in cmd:
            destroyed.append(cmd[-1])
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "run" in cmd:
            spawned += 1
            return SimpleNamespace(returncode=0, stdout="cid\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    pool = ContainerPool(max_per_image=2, run=fake_run)
    spec = ContainerBaseSpec(image="alpine@sha256:" + "a" * 64)
    for idx in range(5):
        mounts = ((f"/tmp/chk_{idx}", "/opt/cached_checker/checker"),)
        name = f"dynbench-pool-c{idx}"
        pool._release(spec, name, healthy=True, ro_mounts=mounts)

    total_idle = sum(len(q) for q in pool._idle.values())
    assert total_idle == 2
    assert all(len(q) > 0 for q in pool._idle.values())
    assert len(destroyed) == 3


def test_compile_cache_auto_detect_finds_default_dirs(tmp_path: Path) -> None:
    chk = tmp_path / "cache" / "checkers"
    tri = tmp_path / "cache" / "triton-driver"
    chk.mkdir(parents=True)
    tri.mkdir(parents=True)
    ctx = SimpleNamespace(state_dir=tmp_path, options={})
    c1 = resolve_checker_compile_cache(ctx)
    c2 = resolve_triton_driver_cache(ctx)
    assert c1 is not None and c1.cache_dir == chk.resolve()
    assert c2 is not None and c2.cache_dir == tri.resolve()


def test_judge_policy_self_judging_unknown_and_exact_match_handoff(tmp_path: Path) -> None:
    assert is_self_judging("muse-spark", "muse-spark") is True
    assert is_self_judging("unknown-custom-v1", "openrouter:unknown-custom-v1") is True
    assert canonical_model_name("openrouter:qwen-plus") == "qwen-plus"

    def _row(model: str, passed: bool, judge_model: str) -> dict:
        return {
            "benchmark_id": "charxiv-upstream",
            "task_id": "c1",
            "model_config_id": model,
            "requested_model": model,
            "attempt": 1,
            "passed": passed,
            "status": "ok",
            "max_output_tokens": 8192,
            "tasks_sha256": "tsha",
            "task_protocol_hash": "tph",
            "composition_sha256": "csha",
            "grader": "composed/judge/v1",
            "source_revision": "rev",
            "protocol_fingerprint_sha256": f"pfp_{model}",
            "judge_model_config_id": "j",
            "judge_requested_model": judge_model,
            "judge_model_config_fingerprint": "jfp",
        }

    j1 = tmp_path / "s1.jsonl"
    j1.write_text(json.dumps(_row("claude-opus-4.8", False, "agy-cli/gemini-4-hydrogen")) + "\n")
    ho = tmp_path / "ho"
    export_handoff([j1], ho)

    # Exact judge match on Gemini candidate must trip self-judging on equivalence_checker
    j2 = tmp_path / "s2.jsonl"
    j2.write_text(json.dumps(_row("gemini-4-neon", False, "agy-cli/gemini-4-hydrogen")) + "\n")
    with pytest.raises(ProtocolDriftError) as exc:
        merge_handoff([j1], [j2], ho / "handoff_manifest.json", tmp_path / "m", judge_policy=load_judge_policy(root=ROOT))
    assert any(d["field"] == "judge_self_judging" for d in exc.value.drifts)

    # Tampered or stripped manifest_sha256 must raise HandoffError
    mf = ho / "handoff_manifest.json"
    doc = json.loads(mf.read_text())
    doc["summary"]["solved_count"] = 999
    mf.write_text(json.dumps(doc))
    with pytest.raises(HandoffError, match="manifest_sha256"):
        merge_handoff([j1], [j2], mf, tmp_path / "m2", judge_policy=load_judge_policy(root=ROOT))
    doc.pop("manifest_sha256", None)
    mf.write_text(json.dumps(doc))
    with pytest.raises(HandoffError, match="manifest_sha256"):
        merge_handoff([j1], [j2], mf, tmp_path / "m3", judge_policy=load_judge_policy(root=ROOT))


def test_profiles_tart_and_harbor_fractional_cpu_limits() -> None:
    res_tart = resolve_environment_tier(("macos", "arm64", "tart"), kvm_available=True)
    assert res_tart["tier"] == "kvm"
    assert res_tart["status"] == "official"
    assert resolve_environment_tier([])["status"] == "official"

    kind = HarborTask()
    ctx = SimpleNamespace(
        cached=lambda key, fn: (4, 1024) if key == "docker-host-size" else fn(),
    )
    limits = kind.task_limits(ctx, {"environment": {"cpus": 0.5, "memory_mb": 2048}})
    assert limits["cpus"] >= 1
    assert int(limits["memory"].rstrip("m")) >= 512


def test_grade_result_validates_abstained_model_error_row() -> None:
    row = {
        "status": "model_error",
        "passed": None,
        "grading": {
            "grader_status": "abstained",
            "grader_executed_in_docker": False,
            "passed": None,
        },
    }
    GradeResult.validate_run_row(row)
