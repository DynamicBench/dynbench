"""Regression tests for gate unlisted_fixture filtering, two-tier judge policy,
cross-gateway handoff merging, and the unified 4-level environment ladder."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from dynbench.benchmarks import gate
from dynbench.benchmarks.catalog import DEFAULT_CATALOG, load_catalog
from dynbench.environments.profiles import ENVIRONMENT_LADDER, resolve_environment_tier
from dynbench.selection.handoff import ProtocolDriftError, export_handoff, merge_handoff
from dynbench.selection.judge_policy import (
    canonical_model_name,
    is_self_judging,
    load_judge_policy,
    model_family,
    validate_judge_policy_coverage,
)

ROOT = Path(__file__).resolve().parents[1]


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _row(
    bench: str,
    model: str,
    task_id: str,
    passed: bool,
    *,
    judge_config: str,
    judge_model: str,
    judge_fp: str,
) -> dict:
    return {
        "benchmark_id": bench,
        "task_id": task_id,
        "model_config_id": model,
        "requested_model": model,
        "attempt": 1,
        "passed": passed,
        "status": "ok",
        "max_output_tokens": 8192,
        "tasks_sha256": "tasks_sha_test",
        "task_protocol_hash": "tph_test",
        "composition_sha256": "comp_sha_test",
        "grader": "composed/judge/v1",
        "source_revision": "rev_test",
        "protocol_fingerprint_sha256": f"pfp_{model}",
        "judge_model_config_id": judge_config,
        "judge_requested_model": judge_model,
        "judge_model_config_fingerprint": judge_fp,
    }


def test_gate_skips_unlisted_fixtures_when_shared_composed_changes() -> None:
    unlisted = gate._unlisted_fixture_ids(ROOT, DEFAULT_CATALOG)
    for bid in (
        "amo-bench-upstream",
        "audiobench-upstream",
        "climaqa-upstream",
        "video-mme-v2-upstream",
        "vsi-bench-upstream",
    ):
        assert bid in unlisted

    catalog = load_catalog(ROOT, DEFAULT_CATALOG)
    active_entries = [e for e in catalog["benchmarks"] if e.get("benchmark_id") not in unlisted]
    targets = gate.affected(["src/dynbench/benchmarks/kinds/composed.py"], active_entries, {"composed": "composed.py"})
    assert "tau2-bench-upstream" in targets
    assert "gaia2-upstream" in targets
    for bid in unlisted:
        assert bid not in targets


def test_judge_policy_covers_all_62_t0_benchmarks() -> None:
    cov = validate_judge_policy_coverage(ROOT)
    assert cov["ok"] is True, cov
    assert cov["active_benchmarks"] == 62
    assert cov["judge_benchmarks"] == 21
    assert cov["tier_counts"] == {"equivalence_checker": 12, "rubric_scorer": 9}
    assert cov["missing"] == []
    assert cov["extra"] == []
    assert cov["invalid"] == []


def test_canonical_model_name_and_self_judging_checks() -> None:
    assert canonical_model_name("agy-cli/gemini-4-hydrogen") == "gemini-4-hydrogen"
    assert canonical_model_name("ModelRouter/gemini-4-hydrogen") == "gemini-4-hydrogen"
    assert canonical_model_name("dashscope:qwen-plus") == "qwen-plus"
    assert model_family("claude-opus-4.8") == "claude"
    assert model_family("gpt-6.2-sol") == "openai"
    assert is_self_judging("gpt-6.2-sol", "openai/gpt-4.1") is True
    assert is_self_judging("gpt-6.2-sol", "dashscope/qwen-plus") is False
    assert is_self_judging("claude-opus-4.8", "ModelRouter/gemini-4-hydrogen") is False


def test_merge_handoff_allows_cross_gateway_same_model_judge(tmp_path: Path) -> None:
    j1 = _write_jsonl(
        tmp_path / "stage1.jsonl",
        [
            _row(
                "charxiv-upstream",
                "gemini-4-hydrogen",
                "c1",
                False,
                judge_config="agy-judge",
                judge_model="agy-cli/gemini-4-hydrogen",
                judge_fp="jfp_magpie",
            )
        ],
    )
    ho = tmp_path / "ho"
    export_handoff([j1], ho)

    j2 = _write_jsonl(
        tmp_path / "stage2.jsonl",
        [
            _row(
                "charxiv-upstream",
                "claude-opus-4.8",
                "c1",
                False,
                judge_config="mr-judge",
                judge_model="ModelRouter/gemini-4-hydrogen",
                judge_fp="jfp_modelrouter",
            )
        ],
    )
    report = merge_handoff(
        [j1],
        [j2],
        ho / "handoff_manifest.json",
        tmp_path / "merged",
        strict_fingerprint=True,
        judge_policy=load_judge_policy(root=ROOT),
    )
    assert report["fingerprint_parity"]["ok"] is True
    audit = report["fingerprint_parity"]["judge_audit"]
    assert any(a["resolution"] == "cross_gateway_same_model" for a in audit)


def test_merge_handoff_allows_non_self_judging_check_model_for_equivalence_checker(tmp_path: Path) -> None:
    j1 = _write_jsonl(
        tmp_path / "stage1.jsonl",
        [
            _row(
                "charxiv-upstream",
                "gemini-4-hydrogen",
                "c1",
                False,
                judge_config="agy-judge",
                judge_model="agy-cli/gemini-4-hydrogen",
                judge_fp="jfp_magpie",
            )
        ],
    )
    ho = tmp_path / "ho"
    export_handoff([j1], ho)

    j2 = _write_jsonl(
        tmp_path / "stage2.jsonl",
        [
            _row(
                "charxiv-upstream",
                "claude-opus-4.8",
                "c1",
                False,
                judge_config="qwen-judge",
                judge_model="dashscope/qwen-plus",
                judge_fp="jfp_qwen",
            )
        ],
    )
    report = merge_handoff(
        [j1],
        [j2],
        ho / "handoff_manifest.json",
        tmp_path / "merged",
        strict_fingerprint=True,
        judge_policy=load_judge_policy(root=ROOT),
    )
    assert report["fingerprint_parity"]["ok"] is True
    assert any(a["resolution"] == "equivalence_checker_substitution" for a in report["fingerprint_parity"]["judge_audit"])


def test_merge_handoff_rejects_self_judging_check_model_and_rubric_scorer_substitution(tmp_path: Path) -> None:
    policy = load_judge_policy(root=ROOT)

    # 1. Self-judging substitution on equivalence_checker must fail
    j1_eq = _write_jsonl(
        tmp_path / "eq1.jsonl",
        [
            _row(
                "charxiv-upstream",
                "gemini-4-hydrogen",
                "c1",
                False,
                judge_config="agy-judge",
                judge_model="agy-cli/gemini-4-hydrogen",
                judge_fp="jfp_1",
            )
        ],
    )
    ho_eq = tmp_path / "ho_eq"
    export_handoff([j1_eq], ho_eq)
    j2_self = _write_jsonl(
        tmp_path / "eq2.jsonl",
        [
            _row(
                "charxiv-upstream",
                "gpt-6.2-sol",
                "c1",
                False,
                judge_config="gpt-judge",
                judge_model="openai/gpt-4.1",
                judge_fp="jfp_gpt",
            )
        ],
    )
    with pytest.raises(ProtocolDriftError) as exc_self:
        merge_handoff([j1_eq], [j2_self], ho_eq / "handoff_manifest.json", tmp_path / "m_self", judge_policy=policy)
    assert any(d["field"] == "judge_self_judging" for d in exc_self.value.drifts)

    # 2. Different judge model on rubric_scorer (healthbench-upstream) must strictly fail
    j1_rub = _write_jsonl(
        tmp_path / "rub1.jsonl",
        [
            _row(
                "healthbench-upstream",
                "claude-opus-4.8",
                "h1",
                False,
                judge_config="official-gpt41",
                judge_model="openai/gpt-4.1",
                judge_fp="jfp_gpt41",
            )
        ],
    )
    ho_rub = tmp_path / "ho_rub"
    export_handoff([j1_rub], ho_rub)
    j2_rub = _write_jsonl(
        tmp_path / "rub2.jsonl",
        [
            _row(
                "healthbench-upstream",
                "claude-opus-4.8",
                "h1",
                False,
                judge_config="qwen-judge",
                judge_model="dashscope/qwen-plus",
                judge_fp="jfp_qwen",
            )
        ],
    )
    with pytest.raises(ProtocolDriftError) as exc_rub:
        merge_handoff([j1_rub], [j2_rub], ho_rub / "handoff_manifest.json", tmp_path / "m_rub", judge_policy=policy)
    assert any(d["field"] == "judge" for d in exc_rub.value.drifts)


def test_unified_environment_ladder_resolution() -> None:
    assert ENVIRONMENT_LADDER == ("none", "nondocker-sandbox", "docker", "kvm")
    assert resolve_environment_tier([])["tier"] == "none"
    assert resolve_environment_tier(["docker"], sandbox_eligible=True, sandbox_available=True, sandbox_aligned=True)["tier"] == "nondocker-sandbox"
    res_unaligned = resolve_environment_tier(
        ["docker"], sandbox_eligible=True, sandbox_available=True, sandbox_aligned=False, docker_available=False
    )
    assert res_unaligned["tier"] == "nondocker-sandbox"
    assert res_unaligned["status"] == "lite-unverified"
    assert resolve_environment_tier(["docker"], sandbox_eligible=True, sandbox_available=True, sandbox_aligned=False, docker_available=True)["tier"] == "docker"
    assert resolve_environment_tier(["docker", "x86_64", "kvm"], sandbox_eligible=True, sandbox_available=True, sandbox_aligned=True)["tier"] == "kvm"
