"""Regression tests for Pillar-2 SOTA & Publishing R1 fixes (P0-1..P0-4, P1-5, P1-6, P1-8, P1-9, P1-10)."""
from __future__ import annotations

import inspect
import json
import time
from pathlib import Path
from unittest import mock

import pytest

from dynbench.core import privacy
from dynbench.publishing import hf_export
from dynbench.publishing.hf_export import export_hf_bundle, sanitize_model_outcomes
from dynbench.selection import dynamic_state, publish_site
from dynbench.selection.bench_collection import task_revision
from dynbench.selection.cascade import cascade_filter
from dynbench.selection.dynamic_state import SotaDynamicState
from dynbench.selection.frozen_panel import freeze_panel, rows_for_panel
from dynbench.selection.handoff import ProtocolDriftError, export_handoff, merge_handoff
from dynbench.selection.judge_policy import load_judge_policy
from dynbench.selection.quarantine import (
    FORBIDDEN_ACCOUNT_EXIT_CODE,
    POLICY_HALT_EXIT_CODE,
    BenchmarkCircuitBreaker,
    BenchmarkOutcome,
    CascadeHardHaltError,
    QuarantinePolicy,
    run_multi_benchmark_batch,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


def _handoff_row(
    bench: str,
    model: str,
    task_id: str,
    passed: bool | None,
    *,
    attempt: int = 0,
    tasks_sha: str | None = "tasks_sha_v1",
    max_output_tokens: int | None = 8192,
    task_protocol_hash: str | None = "tph_v1",
    composition_sha256: str | None = "comp_sha_v1",
    grader: str | None = "composed/judge/v1",
    source_revision: str | None = "rev_v1",
    judge_config: str | None = None,
    judge_model: str | None = None,
    judge_fp: str | None = None,
    status: str | None = None,
    **extra,
) -> dict:
    row: dict = {
        "benchmark_id": bench,
        "task_id": task_id,
        "model_config_id": model,
        "requested_model": model,
        "attempt": attempt,
        "passed": passed,
        "status": status or ("ok" if passed is not None else "rate_limited"),
        "protocol_fingerprint_sha256": f"pfp_{model}",
    }
    if tasks_sha is not None:
        row["tasks_file_sha256"] = tasks_sha
    if max_output_tokens is not None:
        row["max_output_tokens"] = max_output_tokens
    if task_protocol_hash is not None:
        row["task_protocol_hash"] = task_protocol_hash
    if composition_sha256 is not None:
        row["composition_sha256"] = composition_sha256
    if grader is not None:
        row["grader"] = grader
    if source_revision is not None:
        row["source_revision"] = source_revision
    if judge_config is not None:
        row["judge_model_config_id"] = judge_config
    if judge_model is not None:
        row["judge_requested_model"] = judge_model
    if judge_fp is not None:
        row["judge_model_config_fingerprint"] = judge_fp
    row.update(extra)
    return row


def _seed_active_state(state_dir: Path, *, model: str = "vps-edge-gpt-6-luna") -> SotaDynamicState:
    mgr = SotaDynamicState(state_dir)
    mgr.ingest_bench_journals(
        [
            {
                "benchmark_id": "mmlu_pro-upstream",
                "task_id": "t1",
                "model_config_id": model,
                "attempt": 0,
                "passed": False,
                "task_protocol_hash": "proto-v1",
                "source_revision": "rev1",
            }
        ],
        panel=[model],
        min_attempts=1,
    )
    mgr.review_task("mmlu_pro-upstream/t1", "approve", reviewer="alice", reason="verified")
    return mgr


# ---------------------------------------------------------------------------
# [P0-1] Raw payload key validation BEFORE JSON-stringification
# ---------------------------------------------------------------------------


class TestP01RawPayloadKeyCheckBeforeStringify:
    def test_forbidden_key_inside_model_outcomes_refused_in_both_exporters(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "state"
        mgr = _seed_active_state(state_dir)

        # Inject forbidden key nested inside model_outcomes on disk
        shard = state_dir / "tasks" / "mmlu_pro-upstream.jsonl"
        rows = [json.loads(line) for line in shard.read_text(encoding="utf-8").splitlines() if line.strip()]
        rows[0]["model_outcomes"]["vps-edge-gpt-6-luna"]["prompt"] = "SECRET_BENCHMARK_QUESTION"
        _write_jsonl(shard, rows)

        out_state = tmp_path / "hf-state-out"
        with pytest.raises(ValueError, match="forbidden raw-payload key 'prompt'"):
            mgr.export_hf_dataset(out_state)
        assert not out_state.exists()

        out_bundle = tmp_path / "hf-bundle-out"
        with pytest.raises(ValueError, match="forbidden raw-payload key 'prompt'"):
            export_hf_bundle(REPO_ROOT, out_bundle, sota_state_dir=state_dir)
        assert not out_bundle.exists()

    def test_forbidden_key_inside_event_payload_refused_in_both_exporters(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "state"
        mgr = _seed_active_state(state_dir)

        # Inject forbidden key nested inside events.jsonl
        events = [json.loads(line) for line in mgr.events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        events[-1]["audit_meta"] = {"reference_answer": "SECRET_GOLD_ANSWER"}
        _write_jsonl(mgr.events_path, events)

        out_state = tmp_path / "hf-state-ev"
        with pytest.raises(ValueError, match="forbidden raw-payload key 'reference_answer'"):
            mgr.export_hf_dataset(out_state)
        assert not out_state.exists()

        out_bundle = tmp_path / "hf-bundle-ev"
        with pytest.raises(ValueError, match="forbidden raw-payload key 'reference_answer'"):
            export_hf_bundle(REPO_ROOT, out_bundle, sota_state_dir=state_dir)
        assert not out_bundle.exists()


# ---------------------------------------------------------------------------
# [P0-2] rows_for_panel drops unfrozen benchmarks
# ---------------------------------------------------------------------------


class TestP02FrozenPanelUnfrozenBenchmarksDropped:
    def test_rows_for_panel_drops_unfrozen_and_missing_benchmark_ids(self) -> None:
        base_rows = [
            {
                "model_config_id": "m1",
                "benchmark_id": "bench-a",
                "task_id": "t1",
                "model_config_fingerprint": "fp1",
                "max_output_tokens": 4096,
                "protocol_fingerprint_sha256": "pA",
                "composition_sha256": "cA",
                "judge_model_config_fingerprint": None,
                "passed": False,
            }
        ]
        panel = freeze_panel(base_rows, ["m1"], min_attempts=1)

        unfrozen_scored = {
            **base_rows[0],
            "benchmark_id": "bench-unfrozen",
            "protocol_fingerprint_sha256": "pOther",
        }
        unfrozen_env_err = {
            "model_config_id": "m1",
            "benchmark_id": "bench-unfrozen",
            "model_config_fingerprint": "fp1",
            "status": "environment_error",
            "passed": None,
        }
        missing_bid = {**base_rows[0]}
        missing_bid.pop("benchmark_id")

        kept, dropped = rows_for_panel(
            [base_rows[0], unfrozen_scored, unfrozen_env_err, missing_bid],
            panel,
        )
        assert len(kept) == 1
        assert kept[0]["benchmark_id"] == "bench-a"
        assert dropped == {"benchmark_not_in_panel": 3}


# ---------------------------------------------------------------------------
# [P0-3] ingest_bench_journals determines latest_rev in raw chronological order
# ---------------------------------------------------------------------------


class TestP03IngestLatestRevChronologicalOrder:
    def test_latest_rev_preserves_true_journal_order_before_dedup(self, tmp_path: Path) -> None:
        mgr = SotaDynamicState(tmp_path / "state")
        # In independent_rows(), updating (m1, b1, t1, 0) keeps m1 at dict index 0 while m2 stays at index 1!
        # Without fixing latest_rev before independent_rows(), krows[-1] would wrongly be m2 on rev1.
        rows = [
            {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m1", "attempt": 0, "passed": False, "source_revision": "rev1"},
            {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m2", "attempt": 0, "passed": False, "source_revision": "rev1"},
            {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m1", "attempt": 0, "passed": False, "source_revision": "rev2"},
            {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m2", "attempt": 0, "passed": False, "source_revision": "rev2"},
        ]
        res = mgr.ingest_bench_journals(rows, panel=["m1", "m2"], min_attempts=1)
        assert res["entered_candidates"] == 1
        expected_rev2 = task_revision(rows[-1])
        assert mgr.load_tasks()["b1/t1"]["revision_hash"] == expected_rev2

    def test_old_rev_scored_row_cannot_overwrite_new_rev_unscored_row(self, tmp_path: Path) -> None:
        mgr = SotaDynamicState(tmp_path / "state")
        rows = [
            {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m1", "attempt": 0, "passed": False, "source_revision": "rev1"},
            {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m1", "attempt": 0, "passed": None, "status": "rate_limited", "source_revision": "rev2"},
        ]
        res = mgr.ingest_bench_journals(rows, panel=["m1"], min_attempts=1)
        # On latest rev (rev2), m1 is unscored -> must NOT falsely enter as a candidate using rev1's failure!
        assert res["entered_candidates"] == 0
        assert mgr.load_tasks() == {}

    def test_non_panel_and_resumed_rows_do_not_poison_latest_rev(self, tmp_path: Path) -> None:
        mgr = SotaDynamicState(tmp_path / "state")
        rows = [
            {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m1", "attempt": 0, "passed": False, "source_revision": "rev1"},
            # Non-panel model on rev2
            {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "non-panel-m2", "attempt": 0, "passed": False, "source_revision": "rev2"},
            # Resumed duplicate on rev3
            {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m1", "attempt": 0, "passed": False, "source_revision": "rev3", "resumed": True},
        ]
        res = mgr.ingest_bench_journals(rows, panel=["m1"], min_attempts=1)
        assert res["entered_candidates"] == 1
        assert mgr.load_tasks()["b1/t1"]["revision_hash"] == task_revision(rows[0])


# ---------------------------------------------------------------------------
# [P0-4] _check_protocol_parity hardening in handoff.py
# ---------------------------------------------------------------------------


class TestP04HandoffProtocolParityHardening:
    @pytest.mark.parametrize(
        ("omitted_key", "expected_field"),
        [
            ("tasks_sha", "tasks_sha256"),
            ("max_output_tokens", "max_output_tokens"),
            ("task_protocol_hash", "task_protocol_hash"),
            ("composition_sha256", "composition_sha256"),
            ("grader", "grader"),
            ("source_revision", "source_revision"),
        ],
    )
    def test_missing_or_empty_locked_manifest_field_reports_drift(
        self, tmp_path: Path, omitted_key: str, expected_field: str
    ) -> None:
        j1 = _write_jsonl(tmp_path / "s1.jsonl", [_handoff_row("aime-2026-upstream", "m1", "t1", False)])
        ho = tmp_path / "ho"
        export_handoff([j1], ho)

        # Missing field (None -> omitted)
        missing_kwargs = {omitted_key: None}
        j2_missing = _write_jsonl(
            tmp_path / "s2_missing.jsonl",
            [_handoff_row("aime-2026-upstream", "m2", "t1", False, **missing_kwargs)],
        )
        with pytest.raises(ProtocolDriftError) as exc_missing:
            merge_handoff([j1], [j2_missing], ho / "handoff_manifest.json", tmp_path / "m_missing", strict_fingerprint=True)
        assert any(d["field"] == expected_field and d["observed"] is None for d in exc_missing.value.drifts)

        # Empty string (for string fields)
        if omitted_key != "max_output_tokens":
            empty_kwargs = {omitted_key: "   "}
            j2_empty = _write_jsonl(
                tmp_path / "s2_empty.jsonl",
                [_handoff_row("aime-2026-upstream", "m2", "t1", False, **empty_kwargs)],
            )
            with pytest.raises(ProtocolDriftError) as exc_empty:
                merge_handoff([j1], [j2_empty], ho / "handoff_manifest.json", tmp_path / "m_empty", strict_fingerprint=True)
            assert any(d["field"] == expected_field and d["observed"] is None for d in exc_empty.value.drifts)

    def test_pre_env_error_row_omitting_fields_does_not_false_drift(self, tmp_path: Path) -> None:
        j1 = _write_jsonl(tmp_path / "s1.jsonl", [_handoff_row("aime-2026-upstream", "m1", "t1", False)])
        ho = tmp_path / "ho"
        export_handoff([j1], ho)

        j2 = _write_jsonl(
            tmp_path / "s2.jsonl",
            [
                _handoff_row(
                    "aime-2026-upstream",
                    "m2",
                    "t1",
                    None,
                    status="environment_error",
                    tasks_sha=None,
                    max_output_tokens=None,
                    task_protocol_hash=None,
                    composition_sha256=None,
                    grader=None,
                    source_revision=None,
                )
            ],
        )
        report = merge_handoff([j1], [j2], ho / "handoff_manifest.json", tmp_path / "m_env", strict_fingerprint=True)
        assert report["fingerprint_parity"]["ok"] is True
        assert report["summary"]["remote_unscored"] == 1

    def test_config_id_aliasing_cannot_spoof_rubric_scorer_judge(self, tmp_path: Path) -> None:
        policy = load_judge_policy(root=REPO_ROOT)
        j1 = _write_jsonl(
            tmp_path / "s1.jsonl",
            [
                _handoff_row(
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
        ho = tmp_path / "ho"
        export_handoff([j1], ho)

        # Stage-2 tries to spoof rubric_scorer by naming its config_id "openai/gpt-4.1" while calling qwen-plus!
        j2_spoof = _write_jsonl(
            tmp_path / "s2_spoof.jsonl",
            [
                _handoff_row(
                    "healthbench-upstream",
                    "claude-opus-4.8",
                    "h1",
                    False,
                    judge_config="openai/gpt-4.1",
                    judge_model="dashscope/qwen-plus",
                    judge_fp="jfp_qwen",
                )
            ],
        )
        with pytest.raises(ProtocolDriftError) as exc_info:
            merge_handoff([j1], [j2_spoof], ho / "handoff_manifest.json", tmp_path / "m_spoof", judge_policy=policy)
        assert any(d["field"] == "judge" for d in exc_info.value.drifts)

    def test_same_gateway_same_name_fingerprint_drift_never_waived_on_rubric_scorer(self, tmp_path: Path) -> None:
        policy = load_judge_policy(root=REPO_ROOT)
        j1 = _write_jsonl(
            tmp_path / "s1.jsonl",
            [
                _handoff_row(
                    "healthbench-upstream",
                    "claude-opus-4.8",
                    "h1",
                    False,
                    judge_config="official-gpt41",
                    judge_model="openai/gpt-4.1",
                    judge_fp="jfp_v1",
                )
            ],
        )
        ho = tmp_path / "ho"
        export_handoff([j1], ho)

        # Exact same judge model string ("openai/gpt-4.1"), but tampered judge_model_config_fingerprint!
        j2_same_gw_drift = _write_jsonl(
            tmp_path / "s2_drift.jsonl",
            [
                _handoff_row(
                    "healthbench-upstream",
                    "claude-opus-4.8",
                    "h1",
                    False,
                    judge_config="official-gpt41",
                    judge_model="openai/gpt-4.1",
                    judge_fp="jfp_TAMPERED",
                )
            ],
        )
        with pytest.raises(ProtocolDriftError) as exc_info:
            merge_handoff([j1], [j2_same_gw_drift], ho / "handoff_manifest.json", tmp_path / "m_drift", judge_policy=policy)
        assert any(d["field"] == "judge_model_config_fingerprint" for d in exc_info.value.drifts)

        # Cross-gateway same-model ("ModelRouter/gpt-4.1" != "openai/gpt-4.1", same canonical "gpt-4.1") IS waived cleanly!
        j2_cross_gw = _write_jsonl(
            tmp_path / "s2_cross.jsonl",
            [
                _handoff_row(
                    "healthbench-upstream",
                    "claude-opus-4.8",
                    "h1",
                    False,
                    judge_config="mr-gpt41",
                    judge_model="ModelRouter/gpt-4.1",
                    judge_fp="jfp_modelrouter",
                )
            ],
        )
        ok_report = merge_handoff([j1], [j2_cross_gw], ho / "handoff_manifest.json", tmp_path / "m_cross", judge_policy=policy)
        assert ok_report["fingerprint_parity"]["ok"] is True
        assert any(a["resolution"] == "cross_gateway_fingerprint_waived" for a in ok_report["fingerprint_parity"]["judge_audit"])


# ---------------------------------------------------------------------------
# [P1-5] dynamic_state.export_hf_dataset uses Arrow C++ JSON reader & atomic staging
# ---------------------------------------------------------------------------


class TestP15DynamicStateArrowJsonAndAtomicStaging:
    def test_export_hf_dataset_avoids_from_pylist_and_falls_back_cleanly(self, tmp_path: Path) -> None:
        mgr = _seed_active_state(tmp_path / "state")
        out_ok = tmp_path / "hf-ok"

        # Ensure export_hf_dataset uses Arrow C++ JSON reader (pyarrow.json.read_json), not Table.from_pylist.
        assert "from_pylist" not in inspect.getsource(SotaDynamicState.export_hf_dataset)
        try:
            import pyarrow.json as paj
            import pyarrow.parquet as pq
        except ImportError:
            paj = None
            pq = None

        if paj is not None and pq is not None:
            with mock.patch.object(paj, "read_json", wraps=paj.read_json) as spy_read_json:
                res = mgr.export_hf_dataset(out_ok)
            assert res["parquet"] is True
            assert spy_read_json.call_count == 2
            assert pq.ParquetFile(out_ok / "tasks_state.parquet").read().num_rows == 1
            assert pq.ParquetFile(out_ok / "events.parquet").read().num_rows == 2
        else:
            res = mgr.export_hf_dataset(out_ok)
            assert res["parquet"] is False

        # ValueError / OSError from _write_parquet_atomic degrades gracefully to JSONL without leaving partial parquet
        out_fb = tmp_path / "hf-fallback"
        with mock.patch.object(dynamic_state, "_write_parquet_atomic", side_effect=ValueError("abi mismatch")):
            res_fb = mgr.export_hf_dataset(out_fb)
        assert res_fb["parquet"] is False
        assert (out_fb / "tasks_state.jsonl").is_file()
        assert (out_fb / "events.jsonl").is_file()
        assert not (out_fb / "tasks_state.parquet").exists()
        assert not (out_fb / "events.parquet").exists()

    def test_export_hf_dataset_atomic_staging_leaves_no_partial_files_on_manifest_failure(self, tmp_path: Path) -> None:
        mgr = _seed_active_state(tmp_path / "state")
        out_fail = tmp_path / "hf-must-not-exist"
        real_scan = dynamic_state.scan_text_for_leaks
        calls = {"n": 0}

        def fail_on_manifest(text: str, **kwargs):
            calls["n"] += 1
            if "dynbench-hf-sota-state/v1" in text:
                return ["simulated manifest leak"]
            return real_scan(text, **kwargs)

        with mock.patch.object(dynamic_state, "scan_text_for_leaks", side_effect=fail_on_manifest):
            with pytest.raises(ValueError, match="manifest.json"):
                mgr.export_hf_dataset(out_fail)
        assert not out_fail.exists()


# ---------------------------------------------------------------------------
# [P1-6] Graduation skips failed controls & accepts graduation_rows
# ---------------------------------------------------------------------------


class TestP16GraduationControlsAndGraduationRows:
    def test_graduation_skipped_when_benchmark_controls_failed(self, tmp_path: Path) -> None:
        mgr = _seed_active_state(tmp_path / "state")
        pass_rows = [
            {
                "benchmark_id": "mmlu_pro-upstream",
                "task_id": "t1",
                "model_config_id": "frontier-next",
                "attempt": a,
                "passed": True,
                "output_truncated": False,
                "task_protocol_hash": "proto-v1",
                "source_revision": "rev1",
            }
            for a in (0, 1)
        ]

        res_blocked = mgr.ingest_bench_journals(
            pass_rows,
            panel=["vps-edge-gpt-6-luna"],
            controls={"mmlu_pro-upstream": False},
            confirm_passes=2,
        )
        assert res_blocked["graduated_to_evolving"] == 0
        assert mgr.load_tasks()["mmlu_pro-upstream/t1"]["status"] == "active"

        res_ok = mgr.ingest_bench_journals(
            pass_rows,
            panel=["vps-edge-gpt-6-luna"],
            controls={"mmlu_pro-upstream": True},
            confirm_passes=2,
        )
        assert res_ok["graduated_to_evolving"] == 1
        assert mgr.load_tasks()["mmlu_pro-upstream/t1"]["status"] == "graduated"

    def test_graduation_rows_enables_non_panel_graduation_with_panel_filtered_screening(self, tmp_path: Path) -> None:
        mgr = _seed_active_state(tmp_path / "state")
        # Panel-filtered rows contain only the frozen panel model (which still fails t1 and t2)
        panel_rows = [
            {
                "benchmark_id": "mmlu_pro-upstream",
                "task_id": "t2",
                "model_config_id": "vps-edge-gpt-6-luna",
                "attempt": 0,
                "passed": False,
                "task_protocol_hash": "proto-v1",
                "source_revision": "rev1",
            }
        ]
        # Unfiltered graduation_rows include a newer non-panel frontier model solving active t1
        grad_rows = panel_rows + [
            {
                "benchmark_id": "mmlu_pro-upstream",
                "task_id": "t1",
                "model_config_id": "frontier-next-nonpanel",
                "attempt": a,
                "passed": True,
                "output_truncated": False,
                "task_protocol_hash": "proto-v1",
                "source_revision": "rev1",
            }
            for a in (0, 1)
        ]
        res = mgr.ingest_bench_journals(
            panel_rows,
            panel=["vps-edge-gpt-6-luna"],
            min_attempts=1,
            confirm_passes=2,
            graduation_rows=grad_rows,
        )
        assert res["entered_candidates"] == 1  # t2 entered via panel_rows
        assert res["graduated_to_evolving"] == 1  # t1 graduated via graduation_rows
        assert res["graduated_keys"] == ["mmlu_pro-upstream/t1"]
        tasks = mgr.load_tasks()
        assert tasks["mmlu_pro-upstream/t1"]["status"] == "graduated"
        assert tasks["mmlu_pro-upstream/t2"]["status"] == "candidate"


# ---------------------------------------------------------------------------
# [P1-8] POLICY_HALT_EXIT_CODE (44) & raw pre-dedup hard-halt checking
# ---------------------------------------------------------------------------


class TestP18PolicyHaltExitCodeAndPreDedupHardHalts:
    def test_quarantine_explicitly_halts_on_policy_halt_exit_code_44(self) -> None:
        breaker = BenchmarkCircuitBreaker()
        decision = breaker.evaluate_benchmark("bench-policy", [], exit_code=POLICY_HALT_EXIT_CODE)
        assert decision["action"] == "halt"
        assert decision["reason"] == "policy_violation"
        assert decision["exit_code"] == POLICY_HALT_EXIT_CODE
        assert breaker.halted is True

        executed: list[str] = []

        def run_fn(bid: str) -> BenchmarkOutcome:
            executed.append(bid)
            if bid == "b2":
                return BenchmarkOutcome(rows=[], exit_code=POLICY_HALT_EXIT_CODE)
            return BenchmarkOutcome(rows=[{"benchmark_id": bid, "task_id": "t0", "passed": True}], exit_code=0)

        res = run_multi_benchmark_batch(["b1", "b2", "b3"], run_fn)
        assert res["halted"] is True
        assert res["exit_code"] == POLICY_HALT_EXIT_CODE
        assert res["halt_reason"] == "policy_violation"
        assert executed == ["b1", "b2"]
        assert res["skipped_due_to_halt"] == ["b3"]

    @pytest.mark.parametrize(
        ("hard_status", "expected_code"),
        [
            ("forbidden_account_used", FORBIDDEN_ACCOUNT_EXIT_CODE),
            ("auth_error", POLICY_HALT_EXIT_CODE),
            ("budget_exhausted", POLICY_HALT_EXIT_CODE),
        ],
    )
    def test_cascade_filter_catches_hard_halt_before_independent_rows_dedup(
        self, hard_status: str, expected_code: int
    ) -> None:
        # Unscored hard-halt row on attempt=0 followed by a scored row on the SAME attempt=0:
        # independent_rows() would overwrite the unscored row with the scored row, erasing the halt!
        rows_halt_then_scored = [
            {"benchmark_id": "b1", "task_id": "t0", "model_config_id": "m1", "attempt": 0, "passed": None, "status": hard_status},
            {"benchmark_id": "b1", "task_id": "t0", "model_config_id": "m1", "attempt": 0, "passed": False, "status": "model_response"},
        ]
        with pytest.raises(CascadeHardHaltError) as exc1:
            cascade_filter(rows_halt_then_scored, models=["m1"], quarantine_policy=QuarantinePolicy())
        assert exc1.value.reason == hard_status
        assert exc1.value.exit_code == expected_code

        # Reverse order: scored row first, then unscored hard-halt row (independent_rows would keep scored row!)
        rows_scored_then_halt = list(reversed(rows_halt_then_scored))
        with pytest.raises(CascadeHardHaltError) as exc2:
            cascade_filter(rows_scored_then_halt, models=["m1"], quarantine_policy=QuarantinePolicy())
        assert exc2.value.reason == hard_status
        assert exc2.value.exit_code == expected_code


# ---------------------------------------------------------------------------
# [P1-9] O(T + P log M) two-level pass_rows_by_key graduation
# ---------------------------------------------------------------------------


class TestP19TwoLevelGraduationLookup:
    def test_many_active_tasks_graduate_accurately_and_fast(self, tmp_path: Path) -> None:
        mgr = SotaDynamicState(tmp_path / "state")
        n_tasks = 200
        init_rows = [
            {
                "benchmark_id": "bench-scale",
                "task_id": f"t{i:04d}",
                "model_config_id": "panel-m1",
                "attempt": 0,
                "passed": False,
                "source_revision": "rev1",
            }
            for i in range(n_tasks)
        ]
        mgr.ingest_bench_journals(init_rows, panel=["panel-m1"], min_attempts=1)
        # Mark all 200 active directly to avoid 200 individual disk saves in setup
        tasks = mgr.load_tasks()
        for rec in tasks.values():
            rec["status"] = "active"
        mgr._save_tasks(tasks)

        # Solve even tasks with 2 models, leave odd tasks unsolved
        pass_rows = [
            {
                "benchmark_id": "bench-scale",
                "task_id": f"t{i:04d}",
                "model_config_id": m,
                "attempt": a,
                "passed": True,
                "output_truncated": False,
                "source_revision": "rev1",
            }
            for i in range(0, n_tasks, 2)
            for m in ("solver-b", "solver-a")
            for a in (0, 1)
        ]
        t0 = time.monotonic()
        res = mgr.ingest_bench_journals(pass_rows, panel=["panel-m1"], confirm_passes=2)
        elapsed = time.monotonic() - t0
        assert res["graduated_to_evolving"] == n_tasks // 2
        assert elapsed < 5.0
        # Verify deterministic solver ordering
        grad_ev = [e for e in mgr.load_events() if e.get("event") == "graduate"][0]
        assert [s["model_config_id"] for s in grad_ev["solvers"]] == ["solver-a", "solver-b"]


# ---------------------------------------------------------------------------
# [P1-10] Shared sanitize_model_outcomes & publish_site single leak scan
# ---------------------------------------------------------------------------


class TestP110SharedSanitizeModelOutcomesAndPublishSiteScan:
    def test_sanitize_model_outcomes_shared_aggregates_collisions_and_skips_empty(self, tmp_path: Path) -> None:
        assert dynamic_state.sanitize_model_outcomes is sanitize_model_outcomes

        raw = {
            "vps-edge-gpt-6-luna": {"attempts": 1, "scored": 1, "passed": 0, "truncated_failures": 0},
            "openlux-gpt-6-luna": {"attempts": 2, "scored": 2, "passed": 1, "truncated_failures": 1},
            "": {"attempts": 5, "scored": 5, "passed": 0, "truncated_failures": 0},
            "   ": {"attempts": 3, "scored": 3, "passed": 0, "truncated_failures": 0},
            None: {"attempts": 4, "scored": 4, "passed": 0, "truncated_failures": 0},
        }
        cleaned = sanitize_model_outcomes(raw)
        assert cleaned == {
            "gpt-6-luna": {"attempts": 3, "scored": 3, "passed": 1, "truncated_failures": 1}
        }

        # Verify both dynamic_state.export_hf_dataset and hf_export.export_hf_bundle produce aggregated outcomes
        state_dir = tmp_path / "state"
        mgr = _seed_active_state(state_dir)
        shard = state_dir / "tasks" / "mmlu_pro-upstream.jsonl"
        rows = [json.loads(line) for line in shard.read_text(encoding="utf-8").splitlines() if line.strip()]
        rows[0]["model_outcomes"] = {
            "vps-edge-gpt-6-luna": {"attempts": 1, "scored": 1, "passed": 0, "truncated_failures": 0},
            "openlux-gpt-6-luna": {"attempts": 2, "scored": 2, "passed": 0, "truncated_failures": 1},
            "": {"attempts": 9, "scored": 9, "passed": 0, "truncated_failures": 0},
        }
        _write_jsonl(shard, rows)

        out1 = tmp_path / "hf-state"
        mgr.export_hf_dataset(out1)
        row1 = json.loads((out1 / "tasks_state.jsonl").read_text(encoding="utf-8").splitlines()[0])
        assert json.loads(row1["model_outcomes_json"]) == {
            "gpt-6-luna": {"attempts": 3, "scored": 3, "passed": 0, "truncated_failures": 1}
        }

        out2 = tmp_path / "hf-bundle"
        export_hf_bundle(REPO_ROOT, out2, sota_state_dir=state_dir)
        row2 = json.loads((out2 / "data/sota_fail/tasks_state.jsonl").read_text(encoding="utf-8").splitlines()[0])
        assert json.loads(row2["model_outcomes_json"]) == {
            "gpt-6-luna": {"attempts": 3, "scored": 3, "passed": 0, "truncated_failures": 1}
        }

    def test_publish_site_calls_privacy_scan_once_per_artifact_without_hf_export(self, tmp_path: Path) -> None:
        assert not hasattr(publish_site, "hf_export")
        assert "hf_export" not in inspect.getsource(publish_site)

        state_dir = tmp_path / "state"
        _seed_active_state(state_dir)
        out_dir = tmp_path / "site-sota"

        with mock.patch.object(privacy, "scan_text_for_leaks", wraps=privacy.scan_text_for_leaks) as spy:
            publish_site.publish_site_snapshot(state_dir, output_dir=out_dir, root=tmp_path)

        # 1 call for summary.json + 1 call for mmlu_pro-upstream.jsonl shard = 2 calls total (not 4!)
        assert spy.call_count == 2
