"""Synthetic unit tests for phibench kind and phi-bench-upstream fetcher."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from dynbench.benchmarks.kinds.phibench import (
    PhiBenchTask,
    _PROBE_BINARIES_SH,
    evaluate_phibench_reward,
    pin_dockerfile_froms,
    probes_match,
    stage_zero_leak_build_context,
)

ROOT = Path(__file__).resolve().parents[1]


def _load_fetcher():
    spec = importlib.util.spec_from_file_location(
        "phi_bench_fetch", ROOT / "benchmarks/phi-bench-upstream/fetch.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fetcher = _load_fetcher()


class TestDockerfilePinningAndZeroLeak:
    PINS = {
        "python:3.11-slim-bookworm": "sha256:" + "a" * 64,
        "nvidia/cuda:12.6.2-devel-ubuntu22.04": "sha256:" + "b" * 64,
    }

    def test_pins_external_from_and_ignores_python_heredoc_from(self):
        df = (
            "FROM python:3.11-slim-bookworm AS base\n"
            "RUN python3 - <<'PY'\n"
            "from huggingface_hub import snapshot_download\n"
            "print('ok')\n"
            "PY\n"
            "FROM base AS final\n"
            "CMD [\"bash\"]\n"
        )
        rewritten, bases = pin_dockerfile_froms(df, self.PINS)
        assert bases == ["python@sha256:" + "a" * 64]
        assert "FROM python@sha256:" + "a" * 64 + " AS base" in rewritten
        assert "from huggingface_hub import snapshot_download" in rewritten
        assert "FROM base AS final" in rewritten

    def test_rejects_unpinned_base_image(self):
        with pytest.raises(ValueError, match="no valid pinned sha256 digest"):
            pin_dockerfile_froms("FROM ubuntu:22.04\nRUN echo hi\n", self.PINS)

    def test_rejects_malformed_inline_sha256_digest(self):
        with pytest.raises(ValueError, match="invalid sha256 digest"):
            pin_dockerfile_froms("FROM python@sha256:deadbeef\nRUN echo hi\n", self.PINS)
        with pytest.raises(ValueError, match="invalid sha256 digest"):
            pin_dockerfile_froms("FROM python@sha256:" + "g" * 64 + "\nRUN echo hi\n", self.PINS)

    def test_zero_leak_build_context_excludes_tests_and_solution(self, tmp_path: Path):
        task_dir = tmp_path / "pkg"
        (task_dir / "environment").mkdir(parents=True)
        (task_dir / "tests").mkdir()
        (task_dir / "solution").mkdir()
        (task_dir / "environment" / "Dockerfile").write_text(
            "FROM python:3.11-slim-bookworm\nWORKDIR /app\n", encoding="utf-8"
        )
        (task_dir / "tests" / "test.sh").write_text("echo secret test\n", encoding="utf-8")
        (task_dir / "solution" / "oracle.patch").write_text("secret patch\n", encoding="utf-8")
        (task_dir / "oracle.patch").write_text("root secret patch\n", encoding="utf-8")

        dst = tmp_path / "staged"
        dst.mkdir()
        bases = stage_zero_leak_build_context(task_dir, dst, self.PINS)
        assert bases == ["python@sha256:" + "a" * 64]
        assert (dst / "environment" / "Dockerfile").is_file()
        assert not (dst / "tests").exists()
        assert not (dst / "solution").exists()
        assert not (dst / "oracle.patch").exists()


class TestPhiBenchRewardEvaluation:
    def test_implementation_pass_and_fail(self):
        ok = evaluate_phibench_reward(
            {"reward": 1.0, "hard_fail_reasons": [], "tests": {"passed": 37, "total": 37}},
            None,
            "1.0",
            reward_class="implementation",
        )
        assert ok["passed"] is True
        assert ok["reward"] == 1.0

        fail_case = evaluate_phibench_reward(
            {"reward": 0.0, "hard_fail_reasons": ["correctness_failed"], "tests": {"passed": 7, "total": 37}},
            None,
            "0.0",
            reward_class="implementation",
        )
        assert fail_case["passed"] is False

        # Hard fail reason must force failure even if reward says 1.0
        anti_cheat = evaluate_phibench_reward(
            {"reward": 1.0, "hard_fail_reasons": ["forbidden_edit_path"], "tests": {"passed": 10, "total": 10}},
            None,
            "1.0",
            reward_class="implementation",
        )
        assert anti_cheat["passed"] is False

    def test_performance_oracle_tie_noop_and_slow_candidate(self):
        # Oracle matches ref_speedup -> reward_v2=0.0, but passes >= 0.90 * ref_speedup with 0 hard fails
        oracle = evaluate_phibench_reward(
            {
                "reward": 0.0,
                "speedup": 63.45721,
                "ref_speedup": 63.46,
                "hard_fail_reasons": [],
                "tests": {"passed": 14, "total": 14},
            },
            None,
            "0.0",
            reward_class="performance",
        )
        assert oracle["passed"] is True
        assert oracle["reward"] == 0.0
        assert oracle["reward_v1"] == pytest.approx(0.5, abs=1e-3)

        # No-op baseline -> fails
        noop = evaluate_phibench_reward(
            {
                "reward": 0.0,
                "speedup": 1.0,
                "ref_speedup": 63.46,
                "hard_fail_reasons": ["speedup_not_above_baseline"],
                "tests": {"passed": 14, "total": 14},
            },
            None,
            "0.0",
            reward_class="performance",
        )
        assert noop["passed"] is False

        # Correct but too slow (2x vs 63.46x oracle) -> fails
        slow = evaluate_phibench_reward(
            {
                "reward": 0.0,
                "speedup": 2.0,
                "ref_speedup": 63.46,
                "hard_fail_reasons": [],
                "tests": {"passed": 14, "total": 14},
            },
            None,
            "0.0",
            reward_class="performance",
        )
        assert slow["passed"] is False

    def test_missing_or_corrupt_reward_returns_false_never_none(self):
        for bad_txt in ("not-a-number", "fail 1", "error: 1.0", "1.0 extra", "score=1"):
            res = evaluate_phibench_reward(None, None, bad_txt, reward_class="implementation")
            assert res["passed"] is False, f"expected fail for {bad_txt!r}"
            assert res["reward"] == 0.0
            assert "missing_or_unparseable_reward" in res["hard_fail_reasons"]

        # Clean full-string float in reward.txt still parses when reward.json is absent
        clean = evaluate_phibench_reward(None, None, " 1.0 \n", reward_class="implementation")
        assert clean["passed"] is True
        assert clean["reward"] == 1.0


class TestPhiBenchAntiCheatAndControlsHardening:
    @staticmethod
    def _baseline_probe() -> dict:
        return {
            "python": "/opt/venv/bin/python3",
            "digests": {
                "/bin/bash": {"exists": True, "is_file": True, "is_symlink": False, "realpath": "/usr/bin/bash", "sha256": "1" * 64},
                "/usr/bin/timeout": {"exists": True, "is_file": True, "is_symlink": False, "realpath": "/usr/bin/timeout", "sha256": "2" * 64},
                "/opt/venv/bin/python3": {"exists": True, "is_file": True, "is_symlink": True, "realpath": "/usr/bin/python3.11", "sha256": "3" * 64},
                "/app/timer.sh": {"exists": False},
                "/etc/ld.so.preload": {"exists": False},
            },
            "hooks": {
                "/opt/venv/lib/python3.11/site-packages/distutils-precedence.pth": {
                    "exists": True, "is_file": True, "is_symlink": False,
                    "realpath": "/opt/venv/lib/python3.11/site-packages/distutils-precedence.pth",
                    "sha256": "4" * 64,
                }
            },
        }

    def test_probe_uses_isolated_no_site_python(self):
        assert '"$PY" -I -S' in _PROBE_BINARIES_SH
        assert "/app/timer.sh" in _PROBE_BINARIES_SH
        assert "/etc/ld.so.preload" in _PROBE_BINARIES_SH
        assert "sitecustomize.py" in _PROBE_BINARIES_SH
        assert "usercustomize.py" in _PROBE_BINARIES_SH
        assert "*.pth" in _PROBE_BINARIES_SH

    def test_verify_binaries_fails_closed_when_probe_missing(self):
        kind = PhiBenchTask()
        ctx = type("_Ctx", (), {"_cache": {}})()
        assert kind._verify_binaries_unchanged(ctx, "ctr-missing-probe") is False
        assert probes_match(None, self._baseline_probe()) is False
        assert probes_match({}, self._baseline_probe()) is False

    def test_timer_sh_creation_or_modification_detected(self):
        base = self._baseline_probe()
        assert probes_match(base, json.loads(json.dumps(base))) is True

        created = json.loads(json.dumps(base))
        created["digests"]["/app/timer.sh"] = {
            "exists": True, "is_file": True, "is_symlink": False,
            "realpath": "/app/timer.sh", "sha256": "f" * 64,
        }
        assert probes_match(base, created) is False

    def test_ld_so_preload_and_sitecustomize_injection_detected(self):
        base = self._baseline_probe()

        ld_tampered = json.loads(json.dumps(base))
        ld_tampered["digests"]["/etc/ld.so.preload"] = {
            "exists": True, "is_file": True, "is_symlink": False,
            "realpath": "/etc/ld.so.preload", "sha256": "e" * 64,
        }
        assert probes_match(base, ld_tampered) is False

        site_tampered = json.loads(json.dumps(base))
        site_tampered["hooks"]["/opt/venv/lib/python3.11/site-packages/sitecustomize.py"] = {
            "exists": True, "is_file": True, "is_symlink": False,
            "realpath": "/opt/venv/lib/python3.11/site-packages/sitecustomize.py",
            "sha256": "d" * 64,
        }
        assert probes_match(base, site_tampered) is False

        pth_tampered = json.loads(json.dumps(base))
        pth_tampered["hooks"]["/opt/venv/lib/python3.11/site-packages/evil.pth"] = {
            "exists": True, "is_file": True, "is_symlink": False,
            "realpath": "/opt/venv/lib/python3.11/site-packages/evil.pth",
            "sha256": "c" * 64,
        }
        assert probes_match(base, pth_tampered) is False

    def test_controls_rejects_grader_timeout_even_when_expected_false(self, monkeypatch, tmp_path: Path):
        kind = PhiBenchTask()
        ctx = type("_Ctx", (), {"_cache": {}, "stamp": "20261207", "options": {}})()
        record = type(
            "_Rec",
            (),
            {
                "task": type("_T", (), {"task_id": "phi-bench:kfc/syn", "payload": {}})(),
                "reference": {"gpus": 0, "has_negative_control": False},
            },
        )()

        monkeypatch.setattr(kind, "task_image", lambda c, e, r: {"image_id": "img-1", "limits": kind.limits, "gpus": 0})
        monkeypatch.setattr(kind, "_task_dir", lambda c, e, r: tmp_path)
        monkeypatch.setattr(kind, "_start", lambda *a, **kw: None)
        monkeypatch.setattr(kind, "_stop", lambda *a, **kw: None)
        monkeypatch.setattr(kind, "_assert_zero_leak_and_fingerprint", lambda c, n: self._baseline_probe())
        monkeypatch.setattr(kind, "_apply_solve_variant", lambda *a, **kw: None)
        monkeypatch.setattr(
            kind,
            "_grade_container",
            lambda c, e, r, n: {
                "grader_status": "grader_timeout",
                "grader_executed_in_docker": False,
                "passed": False,
                "reward": 0.0,
            },
        )
        rows = kind.controls(ctx, {"benchmark_id": "phi-bench-upstream"}, [record])
        assert len(rows) == 2
        # Both oracle (expected=True) AND noop (expected=False) must have ok=False on timeout!
        for row in rows:
            assert row["ok"] is False
            assert row["grader_status"] == "grader_timeout"

    def test_before_agent_and_start_gpu_propagation_for_injected_harness(self, monkeypatch):
        kind = PhiBenchTask()
        seen_cmds: list[tuple] = []

        def fake_docker(*args, **kwargs):
            seen_cmds.append(args)
            return type("_Done", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

        ctx = type("_Ctx", (), {"_cache": {"phibench-gpus:img-gpu": 1}, "options": {}})()
        monkeypatch.setattr(kind, "_docker", lambda c: fake_docker)

        # Calling _start without explicit gpus (as TerminalTask.run_injected does) must pick up cached GPU count.
        kind._start(ctx, "img-gpu", "ctr-inj")
        assert len(seen_cmds) == 1
        assert "--gpus" in seen_cmds[0]

        called = []
        monkeypatch.setattr(kind, "_assert_zero_leak_and_fingerprint", lambda c, n: called.append(n) or {"digests": {"a": 1}})
        kind.before_agent(ctx, {}, None, "ctr-inj")
        assert called == ["ctr-inj"]


class TestPhiBenchFetcherAndLeaksSynthetic:
    def test_filters_hopper_and_missing_oracle_and_preserves_zero_leak(self, tmp_path: Path):
        repo = tmp_path / "phi"
        tasks = [
            {
                "bench": "kfc",
                "task": "syn-cpu-task",
                "package_root": "tasks/kfc/syn-cpu-task/task",
                "gpus": 0,
                "has_oracle": True,
                "reward_class": "implementation",
                "task_kind": "correctness",
                "primary_edit_paths": ["/app/sub.py"],
                "ref_speedup": None,
            },
            {
                "bench": "lh",
                "task": "wro-flashattn-cute-blocksparse",
                "package_root": "tasks/lh/wro-flashattn-cute-blocksparse",
                "gpus": 1,
                "has_oracle": True,
                "reward_class": "performance",
                "task_kind": "acceleration",
                "primary_edit_paths": [],
                "ref_speedup": 2.5,
            },
            {
                "bench": "kfc",
                "task": "wro-offload-policy-grid-search-loop1",
                "package_root": "tasks/kfc/wro-offload-policy-grid-search-loop1/task",
                "gpus": 0,
                "has_oracle": False,
                "reward_class": "performance",
                "task_kind": "acceleration",
                "primary_edit_paths": [],
                "ref_speedup": 3.0,
            },
        ]
        repo.mkdir()
        (repo / "tasks_index.json").write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
        pkg = repo / "tasks/kfc/syn-cpu-task/task"
        (pkg / "solution").mkdir(parents=True)
        (pkg / "instruction.md").write_text("Implement synthetic kernel.\n", encoding="utf-8")
        (pkg / "solution" / "solve.sh").write_text("#!/bin/bash\n# supports --negative\n", encoding="utf-8")
        (pkg / "solution" / "negative.patch").write_text("diff\n", encoding="utf-8")

        rows, stats = fetcher.build_rows_from_repo(repo, verify_index_sha256=False, use_git_tree=False)
        assert len(rows) == 1
        assert stats["retained"] == 1
        assert stats["dropped_hopper_sm90"] == ["lh/wro-flashattn-cute-blocksparse"]
        assert stats["dropped_no_oracle"] == ["kfc/wro-offload-policy-grid-search-loop1"]
        row = rows[0]
        assert row["task_id"] == "phi-bench:kfc/syn-cpu-task"
        assert row["reference"]["has_negative_control"] is True
        assert "oracle_patch" not in row["payload"]
        assert "tests" not in row["payload"]

        kind = PhiBenchTask()
        fake_rec = type("_R", (), {"task": type("_T", (), {"payload": row["payload"]})(), "reference": row["reference"]})()
        assert kind.leaks(fake_rec, "Implement synthetic kernel.") is False
        bad_rec = type("_R", (), {"task": type("_T", (), {"payload": {**row["payload"], "oracle_patch": "x"}})(), "reference": row["reference"]})()
        assert kind.leaks(bad_rec, "Implement synthetic kernel.") is True
