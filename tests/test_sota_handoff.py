"""Tests for Split-Cascade Handoff CLI (`dynbench sota export-handoff` / `merge-handoff`)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from dynbench.core.io import file_digest
from dynbench.core.privacy import scan_text_for_leaks
from dynbench.selection.handoff import (
    FORBIDDEN_HANDOFF_KEYS,
    HANDOFF_SCHEMA,
    MERGE_REPORT_SCHEMA,
    HandoffLeakError,
    ProtocolDriftError,
    UnscoredTasksError,
    export_handoff,
    merge_handoff,
)
from dynbench.selection.screen import load_rows, screen

REPO_ROOT = Path(__file__).resolve().parents[1]
CASCADE_SCRIPT = REPO_ROOT / "scripts" / "sota" / "run_cascade.py"


def _load_run_cascade():
    spec = importlib.util.spec_from_file_location("run_cascade_handoff_test_mod", CASCADE_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["run_cascade_handoff_test_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


def _row(
    model: str,
    task_id: str,
    passed: bool | None,
    *,
    bench: str = "aime-2026-upstream",
    attempt: int = 0,
    tasks_sha: str = "sha256_tasks_v1",
    max_output_tokens: int = 4096,
    task_protocol_hash: str = "proto_task_v1",
    protocol_fingerprint_sha256: str | None = None,
    grader: str = "rule/math/v1",
    source_revision: str = "rev-2026-01",
    **extra,
) -> dict:
    return {
        "benchmark_id": bench,
        "task_id": task_id,
        "model_config_id": model,
        "attempt": attempt,
        "passed": passed,
        "tasks_file_sha256": tasks_sha,
        "max_output_tokens": max_output_tokens,
        "task_protocol_hash": task_protocol_hash,
        "protocol_fingerprint_sha256": protocol_fingerprint_sha256 or f"pfp_{model}_v1",
        "grader": grader,
        "source_revision": source_revision,
        "status": "model_response" if passed is not None else "rate_limited",
        **extra,
    }


def _collect_keys(obj) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(str(k))
            keys.update(_collect_keys(v))
    elif isinstance(obj, list):
        for item in obj:
            keys.update(_collect_keys(item))
    return keys


class TestExportHandoffPruning:
    def test_monotonic_pruning_across_multiple_stage1_journals(self, tmp_path: Path):
        j1 = _write_jsonl(
            tmp_path / "stage1-muse.jsonl",
            [
                _row("muse-spark", "aime-2026:1", True),
                _row("muse-spark", "aime-2026:2", False),
                _row("muse-spark", "aime-2026:3", False),
                _row("muse-spark", "aime-2026:4", False),
            ],
        )
        j2 = _write_jsonl(
            tmp_path / "stage2-deepseek.jsonl",
            [
                # Stage 2 solves task 2 -> must be pruned monotonically
                _row("deepseek-v3", "aime-2026:2", True),
                _row("deepseek-v3", "aime-2026:3", False),
                # Attempt 0 failed with rate_limited, then --resume resolved attempt 0 to passed=False
                _row("deepseek-v3", "aime-2026:4", None, attempt=0),
                _row("deepseek-v3", "aime-2026:4", False, attempt=0),
                # Resumed duplicate row should be ignored
                _row("deepseek-v3", "aime-2026:3", True, attempt=0, resumed=True),
            ],
        )

        out_dir = tmp_path / "handoff"
        res = export_handoff([j1, j2], out_dir, repo_root=REPO_ROOT)

        manifest = json.loads((out_dir / "handoff_manifest.json").read_text(encoding="utf-8"))
        residual_filter = json.loads((out_dir / "residual_filter.json").read_text(encoding="utf-8"))

        assert res["schema"] == HANDOFF_SCHEMA
        assert manifest["schema"] == HANDOFF_SCHEMA
        assert manifest["pointer_only"] is True
        assert manifest["created_at"]
        assert manifest["git_commit"]  # real repo checkout has HEAD commit

        bench = manifest["benchmarks"]["aime-2026-upstream"]
        assert bench["total_seen"] == 4
        assert bench["solved_count"] == 2
        assert bench["residual_count"] == 2
        assert bench["unscored_count"] == 0
        assert bench["residual_task_ids"] == ["aime-2026:3", "aime-2026:4"]
        assert bench["unscored_task_ids"] == []
        assert bench["stage1_models"] == ["deepseek-v3", "muse-spark"]
        assert bench["tasks_sha256"] == "sha256_tasks_v1"
        assert bench["max_output_tokens"] == 4096
        assert bench["entry_sha256"] == file_digest(REPO_ROOT / "configs/benchmarks/entries/aime-2026-upstream.json")
        assert "--initial-filter residual_filter.json" in bench["partner_command"]
        assert "--max-output-tokens 4096" in bench["partner_command"]

        assert residual_filter["schema"] == "dynbench-cascade-plan/v1"
        assert residual_filter["pointer_only"] is True
        assert residual_filter["only_tasks"] == {"aime-2026-upstream": ["aime-2026:3", "aime-2026:4"]}
        assert residual_filter["summary"]["kept_for_frontier"] == 2
        assert residual_filter["summary"]["dropped_easy"] == 2

    def test_unscored_blocks_unless_allow_unscored(self, tmp_path: Path):
        j1 = _write_jsonl(
            tmp_path / "stage1.jsonl",
            [
                _row("muse-spark", "t1", True),
                _row("muse-spark", "t2", False),
                _row("muse-spark", "t3", None),
            ],
        )

        out_blocked = tmp_path / "blocked"
        with pytest.raises(UnscoredTasksError) as exc_info:
            export_handoff([j1], out_blocked, allow_unscored=False)
        assert "t3" in str(exc_info.value)
        assert "--resume" in str(exc_info.value)
        assert exc_info.value.unscored_tasks == {"aime-2026-upstream": ["t3"]}
        assert not (out_blocked / "handoff_manifest.json").exists()

        out_allowed = tmp_path / "allowed"
        export_handoff([j1], out_allowed, allow_unscored=True)
        manifest = json.loads((out_allowed / "handoff_manifest.json").read_text(encoding="utf-8"))
        residual_filter = json.loads((out_allowed / "residual_filter.json").read_text(encoding="utf-8"))
        bench = manifest["benchmarks"]["aime-2026-upstream"]
        assert bench["solved_count"] == 1
        assert bench["residual_count"] == 1
        assert bench["unscored_count"] == 1
        assert bench["residual_task_ids"] == ["t2"]
        assert bench["unscored_task_ids"] == ["t3"]
        # When allow_unscored=True, unresolved unscored tasks are forwarded so Stage 2 never drops them silently.
        assert bench["expected_remote_task_ids"] == ["t2", "t3"]
        assert residual_filter["only_tasks"] == {"aime-2026-upstream": ["t2", "t3"]}

    def test_benchmark_id_filter_isolates_selected_benchmark(self, tmp_path: Path):
        j1 = _write_jsonl(
            tmp_path / "multi.jsonl",
            [
                _row("muse-spark", "a1", True, bench="bench-a"),
                _row("muse-spark", "a2", False, bench="bench-a"),
                # bench-b has an unscored row; filtering to bench-a must succeed cleanly!
                _row("muse-spark", "b1", None, bench="bench-b"),
            ],
        )
        out_dir = tmp_path / "only-a"
        export_handoff([j1], out_dir, benchmark_id="bench-a")
        manifest = json.loads((out_dir / "handoff_manifest.json").read_text(encoding="utf-8"))
        assert list(manifest["benchmarks"]) == ["bench-a"]
        assert manifest["benchmarks"]["bench-a"]["residual_task_ids"] == ["a2"]

    def test_judge_metadata_captured_in_manifest_and_partner_command(self, tmp_path: Path):
        j1 = _write_jsonl(
            tmp_path / "judged.jsonl",
            [
                _row(
                    "muse-spark",
                    "q1",
                    False,
                    bench="simpleqa-test",
                    judge_model_config_id="judge-gpt",
                    judge_requested_model="openai/gpt-4o-mini",
                    judge_model_config_fingerprint="jfp_123",
                ),
            ],
        )
        out_dir = tmp_path / "judged-ho"
        export_handoff([j1], out_dir)
        manifest = json.loads((out_dir / "handoff_manifest.json").read_text(encoding="utf-8"))
        bench = manifest["benchmarks"]["simpleqa-test"]
        assert bench["judge_models"] == ["openai/gpt-4o-mini"]
        assert bench["protocol_fingerprints"]["judge_config_fingerprints"] == ["jfp_123"]
        assert "--judge judge-gpt" in bench["partner_command"]

    def test_zero_residual_tasks_exports_and_merges_cleanly(self, tmp_path: Path):
        j_local = _write_jsonl(
            tmp_path / "all-solved.jsonl",
            [
                _row("muse-spark", "t1", True),
                _row("muse-spark", "t2", True),
            ],
        )
        handoff_dir = tmp_path / "handoff-empty"
        export_handoff([j_local], handoff_dir)

        manifest = json.loads((handoff_dir / "handoff_manifest.json").read_text(encoding="utf-8"))
        residual_filter = json.loads((handoff_dir / "residual_filter.json").read_text(encoding="utf-8"))
        assert manifest["summary"]["residual_count"] == 0
        assert manifest["summary"]["pruning_rate"] == 1.0
        assert residual_filter["only_tasks"] == {}

        merge_dir = tmp_path / "merged-empty"
        merge_handoff([j_local], [], handoff_dir / "handoff_manifest.json", merge_dir)
        report = json.loads((merge_dir / "merge_report.json").read_text(encoding="utf-8"))
        assert report["summary"]["total_tasks"] == 2
        assert report["summary"]["stage1_solved"] == 2
        assert report["summary"]["stage2_solved"] == 0
        assert report["summary"]["all_fail_candidates"] == 0
        assert report["summary"]["remote_coverage_complete"] is True


class TestResidualFilterCompatibility:
    def test_compatible_with_run_cascade_initial_filter_and_tasks_loader(self, tmp_path: Path):
        rc = _load_run_cascade()
        j1 = _write_jsonl(
            tmp_path / "stage1.jsonl",
            [
                _row("muse-spark", "aime-2026:1", True),
                _row("muse-spark", "aime-2026:2", False),
                _row("muse-spark", "aime-2026:3", False),
            ],
        )
        handoff_dir = tmp_path / "handoff"
        export_handoff([j1], handoff_dir, repo_root=REPO_ROOT)
        filter_path = handoff_dir / "residual_filter.json"

        # 1) Direct compatibility with run_cascade._tasks_from_filter()
        parsed_tasks = rc._tasks_from_filter(filter_path)
        assert parsed_tasks == {("aime-2026-upstream", "aime-2026:2"), ("aime-2026-upstream", "aime-2026:3")}

        # 2) End-to-end run_cascade.main(--initial-filter residual_filter.json)
        models_toml = tmp_path / "models.toml"
        models_toml.write_text(
            'schema_version = 1\n\n[[models]]\nconfig_id = "gpt-6.3-astra"\n'
            'model_name = "codex/gpt-6.3-astra"\nprotocol = "openai_compatible"\n'
            'url = "https://example.invalid/v1"\nkey_env = "DUMMY_KEY"\n',
            encoding="utf-8",
        )
        seen_filter_args: list[str] = []
        cascade_out = tmp_path / "stage2-out"

        def fake_run(cmd: list[str], *, allow_exit_codes=(0,), env=None) -> int:
            if "bench" in cmd and "run" in cmd:
                tf = cmd[cmd.index("--task-filter") + 1]
                seen_filter_args.append(tf)
                journal = Path(cmd[cmd.index("--journal") + 1])
                fdoc = json.loads(Path(tf).read_text(encoding="utf-8"))
                rows = [
                    _row("gpt-6.3-astra", tid, tid == "aime-2026:2", bench=bid)
                    for bid, tids in fdoc["only_tasks"].items()
                    for tid in tids
                ]
                _write_jsonl(journal, rows)
                return 0
            if "sota" in cmd and "cascade" in cmd:
                out_f = Path(cmd[cmd.index("--output") + 1])
                out_f.write_text(
                    json.dumps({
                        "schema": "dynbench-cascade-plan/v1",
                        "summary": {"total_tasks": 2, "dropped_easy": 1, "kept_for_frontier": 1},
                        "only_tasks": {"aime-2026-upstream": ["aime-2026:3"]},
                    }),
                    encoding="utf-8",
                )
                return 0
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with mock.patch.object(rc, "_run", side_effect=fake_run):
            exit_code = rc.main([
                "--config", str(models_toml),
                "--stages", "gpt-6.3-astra:1",
                "--select", "aime-2026-upstream",
                "--initial-filter", str(filter_path),
                "--out-dir", str(cascade_out),
            ])
        assert exit_code == 0
        assert seen_filter_args == [str(filter_path)]

    def test_compatible_with_bench_run_task_filter(self, tmp_path: Path):
        from dynbench.cli.main import main as cli_main

        j1 = _write_jsonl(
            tmp_path / "stage1.jsonl",
            [
                _row("muse-spark", "aime-2026:1", True),
                _row("muse-spark", "aime-2026:2", False),
                _row("muse-spark", "aime-2026:3", False),
            ],
        )
        handoff_dir = tmp_path / "handoff"
        export_handoff([j1], handoff_dir, repo_root=REPO_ROOT)
        filter_path = handoff_dir / "residual_filter.json"

        models_toml = tmp_path / "models.toml"
        models_toml.write_text(
            'schema_version = 1\n\n[[models]]\nconfig_id = "mock-frontier"\n'
            'model_name = "mock/frontier"\nprotocol = "mock"\n'
            'capabilities = ["text"]\n',
            encoding="utf-8",
        )

        captured_entries: list[dict] = []

        def fake_runner_run(ctx, catalog, entries, endpoints, limit=None, journal=None, resume_from=None):
            captured_entries.extend(entries)
            return {
                "models": [{
                    "model_config_id": endpoints[0].config_id,
                    "returned_models": [endpoints[0].model_name],
                    "calls": 2, "scored": 2, "passed": 0, "failed": 2, "unscored": 0, "truncated": 0,
                    "per_benchmark": {"aime-2026-upstream": {"passed": 0, "calls": 2}},
                }]
            }

        with mock.patch("dynbench.benchmarks.runner.run", side_effect=fake_runner_run):
            rc = cli_main([
                "--state-dir", str(tmp_path / "state"),
                "bench", "run",
                "--select", "aime-2026-upstream",
                "--config", str(models_toml),
                "--models", "mock-frontier",
                "--task-filter", str(filter_path),
            ])

        assert rc == 0
        assert len(captured_entries) == 1
        assert captured_entries[0]["benchmark_id"] == "aime-2026-upstream"
        assert captured_entries[0]["only_tasks"] == ["aime-2026:2", "aime-2026:3"]


class TestPointerOnlyLeakEnforcement:
    def test_raw_payload_fields_stripped_and_zero_leaks_in_all_artifacts(self, tmp_path: Path):
        secret_answer = "RAW_MODEL_COMPLETION_SECRET_987654321"
        secret_prompt = "PROPRIETARY_QUESTION_PROMPT_TEXT_XYZ"
        secret_gold = "CONFIDENTIAL_GOLD_REFERENCE_ANSWER_42"

        j_local = _write_jsonl(
            tmp_path / "local.jsonl",
            [
                _row(
                    "muse-spark", "aime-2026:1", True,
                    answer_raw=secret_answer,
                    prompt=secret_prompt,
                    reference={"answer": secret_gold},
                    gold_answer=secret_gold,
                    question=secret_prompt,
                ),
                _row(
                    "muse-spark", "aime-2026:2", False,
                    answer_raw=secret_answer,
                    prompt=secret_prompt,
                    reference={"answer": secret_gold},
                ),
            ],
        )
        j_remote = _write_jsonl(
            tmp_path / "remote.jsonl",
            [
                _row(
                    "gpt-6.3-astra", "aime-2026:2", False,
                    answer_raw=secret_answer + "_STAGE2",
                    prompt=secret_prompt,
                    reference={"answer": secret_gold},
                ),
            ],
        )

        handoff_dir = tmp_path / "handoff"
        export_handoff([j_local], handoff_dir, repo_root=REPO_ROOT)

        merge_dir = tmp_path / "merged"
        merge_handoff([j_local], [j_remote], handoff_dir / "handoff_manifest.json", merge_dir)

        for artifact in (
            handoff_dir / "handoff_manifest.json",
            handoff_dir / "residual_filter.json",
            merge_dir / "merge_report.json",
        ):
            text = artifact.read_text(encoding="utf-8")
            obj = json.loads(text)
            assert _collect_keys(obj).isdisjoint(FORBIDDEN_HANDOFF_KEYS), f"Forbidden key in {artifact.name}"
            for secret in (secret_answer, secret_prompt, secret_gold):
                assert secret not in text, f"Raw payload leaked into {artifact.name}"
            assert scan_text_for_leaks(text, root=REPO_ROOT) == []

    def test_canary_or_secret_in_metadata_refuses_export(self, tmp_path: Path):
        j_bad = _write_jsonl(
            tmp_path / "bad.jsonl",
            [_row("muse-spark", "DYNBENCH_CANARY_LEAK_TEST_999", False)],
        )
        out_dir = tmp_path / "out"
        with pytest.raises(HandoffLeakError, match="canary token"):
            export_handoff([j_bad], out_dir)
        assert not (out_dir / "handoff_manifest.json").exists()
        assert not (out_dir / "residual_filter.json").exists()


class TestMergeHandoff:
    def test_exact_parity_pass_dedupes_and_reports_candidates(self, tmp_path: Path):
        j_local = _write_jsonl(
            tmp_path / "local.jsonl",
            [
                _row("muse-spark", "t1", True),
                _row("muse-spark", "t2", False),
                _row("muse-spark", "t3", False),
                _row("gemini-4-neon", "t2", False),
                _row("gemini-4-neon", "t3", False),
            ],
        )
        handoff_dir = tmp_path / "handoff"
        export_handoff([j_local], handoff_dir)

        j_remote = _write_jsonl(
            tmp_path / "remote.jsonl",
            [
                # Include an overlapping duplicate local row to verify dedupe
                _row("gemini-4-neon", "t3", False),
                _row("gpt-6.3-astra", "t2", True),
                _row("gpt-6.3-astra", "t3", False),
            ],
        )

        merge_dir = tmp_path / "merged"
        res = merge_handoff(
            [j_local],
            [j_remote],
            handoff_dir / "handoff_manifest.json",
            merge_dir,
            panel_models=["gemini-4-neon", "gpt-6.3-astra"],
            min_attempts=1,
            strict_fingerprint=True,
        )

        report = json.loads((merge_dir / "merge_report.json").read_text(encoding="utf-8"))
        assert res["schema"] == MERGE_REPORT_SCHEMA
        assert report["pointer_only"] is True
        assert report["fingerprint_parity"]["ok"] is True
        assert report["fingerprint_parity"]["drifts"] == []
        assert report["summary"]["total_tasks"] == 3
        assert report["summary"]["stage1_solved"] == 1
        assert report["summary"]["stage2_solved"] == 1
        assert report["summary"]["all_fail_candidates"] == 1
        assert report["summary"]["remote_missing"] == 0
        assert report["summary"]["remote_unscored"] == 0
        assert report["summary"]["remote_coverage_complete"] is True
        assert report["candidate_task_ids"] == {"aime-2026-upstream": ["t3"]}
        assert report["candidates"] == [{"benchmark_id": "aime-2026-upstream", "task_id": "t3"}]

        # Deduplicated merged.jsonl should have 7 unique rows (not 8) and feed straight into sota screen.
        merged_rows = load_rows([merge_dir / "merged.jsonl"])
        assert len(merged_rows) == 7
        screened = screen(merged_rows, panel=["gemini-4-neon", "gpt-6.3-astra"], min_attempts=1)
        assert [(c["benchmark_id"], c["task_id"]) for c in screened["candidates"]] == [("aime-2026-upstream", "t3")]

    @pytest.mark.parametrize(
        ("drift_kwargs", "expected_field"),
        [
            ({"tasks_sha": "sha256_tasks_DRIFTED"}, "tasks_sha256"),
            ({"max_output_tokens": 1024}, "max_output_tokens"),
            ({"task_protocol_hash": "proto_task_DRIFTED"}, "task_protocol_hash"),
            ({"grader": "rule/different/v9"}, "grader"),
            ({"composition_sha256": "comp_sha_DRIFTED"}, "composition_sha256"),
            (
                {
                    "judge_model_config_id": "judge-other",
                    "judge_requested_model": "anthropic/claude-haiku",
                    "judge_model_config_fingerprint": "jfp_other",
                },
                "judge",
            ),
            ({"model": "muse-spark", "protocol_fingerprint_sha256": "pfp_muse_DRIFTED"}, "protocol_fingerprint_sha256"),
        ],
    )
    def test_strict_fingerprint_rejects_protocol_drift(self, tmp_path: Path, drift_kwargs: dict, expected_field: str):
        j_local = _write_jsonl(
            tmp_path / "local.jsonl",
            [
                _row(
                    "muse-spark",
                    "t1",
                    False,
                    composition_sha256="comp_sha_v1",
                    judge_model_config_id="judge-gpt",
                    judge_requested_model="openai/gpt-4o-mini",
                    judge_model_config_fingerprint="jfp_v1",
                ),
            ],
        )
        handoff_dir = tmp_path / "handoff"
        export_handoff([j_local], handoff_dir)

        remote_defaults = dict(
            model="gpt-6.3-astra",
            task_id="t1",
            passed=False,
            composition_sha256="comp_sha_v1",
            judge_model_config_id="judge-gpt",
            judge_requested_model="openai/gpt-4o-mini",
            judge_model_config_fingerprint="jfp_v1",
        )
        remote_defaults.update(drift_kwargs)
        j_remote = _write_jsonl(tmp_path / "remote.jsonl", [_row(**remote_defaults)])

        with pytest.raises(ProtocolDriftError) as exc_info:
            merge_handoff([j_local], [j_remote], handoff_dir / "handoff_manifest.json", tmp_path / "strict", strict_fingerprint=True)
        assert expected_field in str(exc_info.value)
        assert any(d["field"] == expected_field for d in exc_info.value.drifts)

        # With strict_fingerprint=False, merge succeeds and records drift explicitly.
        relaxed_dir = tmp_path / "relaxed"
        merge_handoff([j_local], [j_remote], handoff_dir / "handoff_manifest.json", relaxed_dir, strict_fingerprint=False)
        report = json.loads((relaxed_dir / "merge_report.json").read_text(encoding="utf-8"))
        assert report["fingerprint_parity"]["ok"] is False
        assert any(d["field"] == expected_field for d in report["fingerprint_parity"]["drifts"])

    def test_reports_missing_unscored_and_truncated_remote_tasks(self, tmp_path: Path):
        j_local = _write_jsonl(
            tmp_path / "local.jsonl",
            [
                _row("muse-spark", "t1", True),
                _row("muse-spark", "t2", False),
                _row("muse-spark", "t3", False),
                _row("muse-spark", "t4", False),
                _row("muse-spark", "t5", False),
            ],
        )
        handoff_dir = tmp_path / "handoff"
        export_handoff([j_local], handoff_dir)

        j_remote = _write_jsonl(
            tmp_path / "remote.jsonl",
            [
                _row("gpt-6.3-astra", "t2", False),                          # clean candidate
                _row("gpt-6.3-astra", "t3", None),                           # remote unscored
                _row("gpt-6.3-astra", "t4", False, output_truncated=True),   # remote truncated
                # t5 intentionally missing from remote journal
            ],
        )

        merge_dir = tmp_path / "merged"
        merge_handoff([j_local], [j_remote], handoff_dir / "handoff_manifest.json", merge_dir)
        report = json.loads((merge_dir / "merge_report.json").read_text(encoding="utf-8"))

        assert report["summary"]["total_tasks"] == 5
        assert report["summary"]["stage1_solved"] == 1
        assert report["summary"]["all_fail_candidates"] == 1
        assert report["summary"]["remote_missing"] == 1
        assert report["summary"]["remote_unscored"] == 1
        assert report["summary"]["remote_truncated"] == 1
        assert report["summary"]["remote_coverage_complete"] is False
        assert report["candidate_task_ids"] == {"aime-2026-upstream": ["t2"]}
        assert report["remote_missing"] == [{"benchmark_id": "aime-2026-upstream", "task_id": "t5", "missing_models": ["gpt-6.3-astra"]}]
        assert report["remote_unscored"] == [{"benchmark_id": "aime-2026-upstream", "task_id": "t3", "unscored_models": ["gpt-6.3-astra"]}]
        assert report["remote_truncated"] == [{"benchmark_id": "aime-2026-upstream", "task_id": "t4", "truncated_models": ["gpt-6.3-astra"]}]

    def test_min_attempts_flags_under_sampled_remote_tasks(self, tmp_path: Path):
        j_local = _write_jsonl(tmp_path / "local.jsonl", [_row("muse-spark", "t1", False)])
        handoff_dir = tmp_path / "handoff"
        export_handoff([j_local], handoff_dir)
        j_remote = _write_jsonl(tmp_path / "remote.jsonl", [_row("gpt-6.3-astra", "t1", False, attempt=0)])

        merge_dir = tmp_path / "merged"
        merge_handoff(
            [j_local],
            [j_remote],
            handoff_dir / "handoff_manifest.json",
            merge_dir,
            panel_models=["gpt-6.3-astra"],
            min_attempts=2,
        )
        report = json.loads((merge_dir / "merge_report.json").read_text(encoding="utf-8"))
        assert report["summary"]["all_fail_candidates"] == 0
        assert report["summary"]["remote_unscored"] == 1
        assert report["remote_unscored"] == [{"benchmark_id": "aime-2026-upstream", "task_id": "t1", "unscored_models": ["gpt-6.3-astra"]}]


class TestHandoffCliEndToEnd:
    def _cli(self, *args: str, state_dir: Path) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
        return subprocess.run(
            [sys.executable, "-m", "dynbench", "--state-dir", str(state_dir), "sota", *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(REPO_ROOT),
        )

    def test_cli_export_and_merge_end_to_end(self, tmp_path: Path):
        state = tmp_path / "state"
        j_local = _write_jsonl(
            tmp_path / "stage1.jsonl",
            [
                _row("muse-spark", "aime-2026:1", True),
                _row("muse-spark", "aime-2026:2", False),
                _row("muse-spark", "aime-2026:3", False),
            ],
        )
        j_unscored = _write_jsonl(
            tmp_path / "stage1-unscored.jsonl",
            [_row("muse-spark", "aime-2026:4", None)],
        )

        # 1) Unscored fails fast with nonzero exit code without --allow-unscored
        blocked = self._cli(
            "export-handoff",
            "--journal", str(j_local),
            "--journal", str(j_unscored),
            "--out-dir", str(tmp_path / "blocked"),
            state_dir=state,
        )
        assert blocked.returncode != 0
        assert "--resume" in blocked.stderr

        # 1b) --allow-unscored overrides and succeeds with exit code 0
        allowed = self._cli(
            "export-handoff",
            "--journal", str(j_local),
            "--journal", str(j_unscored),
            "--out-dir", str(tmp_path / "allowed"),
            "--allow-unscored",
            state_dir=state,
        )
        assert allowed.returncode == 0, allowed.stderr
        allowed_json = json.loads(allowed.stdout)
        assert allowed_json["summary"]["unscored_count"] == 1
        assert allowed_json["summary"]["forwarded_count"] == 3

        # 2) Clean export succeeds and prints structured JSON
        handoff_dir = tmp_path / "handoff"
        exported = self._cli(
            "export-handoff",
            "--journal", str(j_local),
            "--out-dir", str(handoff_dir),
            state_dir=state,
        )
        assert exported.returncode == 0, exported.stderr
        exp_json = json.loads(exported.stdout)
        assert exp_json["schema"] == HANDOFF_SCHEMA
        assert exp_json["summary"]["residual_count"] == 2
        assert (handoff_dir / "handoff_manifest.json").is_file()
        assert (handoff_dir / "residual_filter.json").is_file()

        # 3) Clean merge succeeds and prints structured JSON
        j_remote = _write_jsonl(
            tmp_path / "stage2.jsonl",
            [
                _row("gpt-6.3-astra", "aime-2026:2", True),
                _row("gpt-6.3-astra", "aime-2026:3", False),
            ],
        )
        merge_dir = tmp_path / "merged"
        merged = self._cli(
            "merge-handoff",
            "--local-journal", str(j_local),
            "--remote-journal", str(j_remote),
            "--manifest", str(handoff_dir / "handoff_manifest.json"),
            "--out-dir", str(merge_dir),
            "--panel", "gpt-6.3-astra",
            state_dir=state,
        )
        assert merged.returncode == 0, merged.stderr
        mrg_json = json.loads(merged.stdout)
        assert mrg_json["schema"] == MERGE_REPORT_SCHEMA
        assert mrg_json["fingerprint_parity"]["ok"] is True
        assert mrg_json["candidate_task_ids"] == {"aime-2026-upstream": ["aime-2026:3"]}
        assert (merge_dir / "merged.jsonl").is_file()
        assert (merge_dir / "merge_report.json").is_file()

        # 4) Drifted merge fails with nonzero exit code unless --no-strict-fingerprint is passed
        j_drifted = _write_jsonl(
            tmp_path / "stage2-drift.jsonl",
            [_row("gpt-6.3-astra", "aime-2026:2", False, max_output_tokens=2048)],
        )
        drifted = self._cli(
            "merge-handoff",
            "--local-journal", str(j_local),
            "--remote-journal", str(j_drifted),
            "--manifest", str(handoff_dir / "handoff_manifest.json"),
            "--out-dir", str(tmp_path / "merged-drift"),
            state_dir=state,
        )
        assert drifted.returncode != 0
        assert "max_output_tokens" in drifted.stderr

        relaxed = self._cli(
            "merge-handoff",
            "--local-journal", str(j_local),
            "--remote-journal", str(j_drifted),
            "--manifest", str(handoff_dir / "handoff_manifest.json"),
            "--out-dir", str(tmp_path / "merged-relaxed"),
            "--no-strict-fingerprint",
            state_dir=state,
        )
        assert relaxed.returncode == 0, relaxed.stderr
        rel_json = json.loads(relaxed.stdout)
        assert rel_json["fingerprint_parity"]["ok"] is False
