"""Unit tests for the ``repo-patch`` task kind and deterministic offline grading."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.benchmarks.kinds._swe_rebench_parsers import NAME_TO_PARSER, normalize_test_name
from dynbench.benchmarks.kinds.repo_patch import (
    END_MARKER,
    MALFORMED_CONTROL_PATCH,
    MAX_PATCH_BYTES,
    START_MARKER,
    RepoPatchTask,
    _pull_ref,
    evaluate_hwe_markers,
    evaluate_swe_rebench_log,
    extract_diff_paths,
    parse_hwe_test_markers,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_record(payload: dict, reference: dict, task_id: str = "test:task-1"):
    return SimpleNamespace(task=SimpleNamespace(task_id=task_id, payload=payload), reference=reference)


def test_repo_patch_kind_registered():
    kind = get_kind("repo-patch")
    assert isinstance(kind, RepoPatchTask)
    assert kind.environment == "docker-task"
    assert kind.harness == "terminal-loop"
    assert kind.interactive is True


def test_extract_diff_paths_blocks_traversal():
    diff = (
        "diff --git a/tests/test_ok.py b/tests/test_ok.py\n"
        "--- a/tests/test_ok.py\n"
        "+++ b/tests/test_ok.py\n"
        "diff --git a/../escape.py b/../escape.py\n"
        "+++ b/../../etc/passwd\n"
        "+++ b//abs/path\n"
        "+++ /dev/null\n"
    )
    assert extract_diff_paths(diff) == ["tests/test_ok.py"]


def test_pull_ref_validation_and_digest_pinning():
    digest = "sha256:" + "a" * 64
    assert _pull_ref("ghcr.io/pku-liang/lowrisc_m_ibex:pr-104", digest) == (
        f"ghcr.io/pku-liang/lowrisc_m_ibex@{digest}"
    )
    assert _pull_ref("docker.io/swerebenchv2/wtforms-wtforms:614-848d28d", None) == (
        "docker.io/swerebenchv2/wtforms-wtforms:614-848d28d"
    )
    with pytest.raises(ValueError):
        _pull_ref("--malicious-flag", None)
    with pytest.raises(ValueError):
        _pull_ref("ghcr.io/pku-liang/lowrisc_m_ibex:pr-104", "sha256:short")


def test_zero_leak_checks():
    kind = RepoPatchTask()
    clean = _make_record(
        payload={"problem_statement": "Fix CSR trap handling.", "workdir": "/home/ibex", "image": "img:1"},
        reference={"patch": "diff --git a/rtl/ibex_cs_registers.sv b/rtl/ibex_cs_registers.sv\n+fix"},
    )
    assert kind.leaks(clean, "Fix CSR trap handling.") is False
    bad_payload = _make_record(
        payload={"problem_statement": "x", "tb_script": "echo hidden"},
        reference={"patch": "p"},
    )
    assert kind.leaks(bad_payload, "x") is True
    assert kind.leaks(
        clean,
        "Here is the gold: diff --git a/rtl/ibex_cs_registers.sv b/rtl/ibex_cs_registers.sv\n+fix",
    ) is True


def test_swe_rebench_parsers_and_timing_normalization():
    for required in ("parse_log_pytest", "parse_log_js_4", "parse_log_gotest", "parse_log_cargo", "parse_log_junit"):
        assert required in NAME_TO_PARSER
    assert normalize_test_name("TestFoo [12.3 ms]") == "TestFoo"
    assert normalize_test_name("TestBar (0.42s)") == "TestBar"
    assert normalize_test_name("TestBaz in 29.08 msec") == "TestBaz"

    log = (
        f"noise\n{START_MARKER}\n"
        "PASSED tests/test_core.py::test_a\n"
        "PASSED tests/test_core.py::test_b\n"
        f"{END_MARKER}\n"
    )
    res_pass = evaluate_swe_rebench_log(log, "parse_log_pytest", ["tests/test_core.py::test_a"], ["tests/test_core.py::test_b"])
    assert res_pass["resolved"] is True
    assert res_pass["fail_to_pass"] == [1, 1]
    assert res_pass["pass_to_pass"] == [1, 1]

    res_fail = evaluate_swe_rebench_log(log, "parse_log_pytest", ["tests/test_core.py::test_missing"], [])
    assert res_fail["resolved"] is False


def test_hwe_bench_marker_parsing_and_all_pass_rule():
    raw_ok = (
        "verilator build log...\n"
        "HWE_BENCH_RESULTS_START\n"
        "TEST: csr_trap_csrs ... PASS\n"
        "HWE_BENCH_RESULTS_END\n"
    )
    markers = parse_hwe_test_markers(raw_ok)
    assert markers == {"csr_trap_csrs": "PASS"}
    assert evaluate_hwe_markers(markers, ["csr_trap_csrs"])["resolved"] is True

    raw_fail = (
        "HWE_BENCH_RESULTS_START\n"
        "TEST: csr_trap_csrs ... PASS\n"
        "TEST: extra_check ... FAIL\n"
        "HWE_BENCH_RESULTS_END\n"
    )
    assert evaluate_hwe_markers(parse_hwe_test_markers(raw_fail), ["csr_trap_csrs"])["resolved"] is False
    assert evaluate_hwe_markers({}, ["csr_trap_csrs"])["resolved"] is False


def test_grade_patch_deterministic_failure_modes(tmp_path: Path):
    """Oversized, empty, malformed, and test-timeout patches must deterministically return passed=False (never None)."""
    calls: list[list[str]] = []

    def fake_docker(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1] == "exec" and "git apply" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 1, b"", b"error: patch does not apply")
        if cmd[1] == "exec" and "rev-parse" in cmd:
            return subprocess.CompletedProcess(cmd, 0, b"a" * 40 + b"\n", b"")
        if cmd[1] == "exec" and "timeout" in cmd and "/home/tb_script.sh" in cmd:
            return subprocess.CompletedProcess(cmd, 124, b"timed out", b"")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    ctx = RunContext(REPO_ROOT, tmp_path, options={"docker_run": fake_docker})
    kind = RepoPatchTask()
    entry = {"benchmark_id": "hwe-bench-upstream"}
    record = _make_record(
        payload={"workdir": "/home/ibex", "image": "ghcr.io/pku-liang/lowrisc_m_ibex:pr-104"},
        reference={"grader_mode": "hwe-bench", "patch": "p", "tb_script": "echo hi", "f2p_tests": ["t1"]},
        task_id="hwe-bench:lowRISC__ibex-pr-104",
    )
    fake_info = {
        "image": "ghcr.io/pku-liang/lowrisc_m_ibex:pr-104",
        "image_id": "sha256:1234",
        "platform": "linux/amd64",
        "source": "official",
        "limits": kind.limits,
    }

    g_empty = kind.grade_patch(ctx, entry, record, b"", info=fake_info)
    assert g_empty["passed"] is False
    assert g_empty["grader_status"] == "empty_patch"

    g_big = kind.grade_patch(ctx, entry, record, b"x" * (MAX_PATCH_BYTES + 1), info=fake_info)
    assert g_big["passed"] is False
    assert g_big["grader_status"] == "patch_too_large"
    assert g_big["grader_executed_in_docker"] is True

    g_bad = kind.grade_patch(ctx, entry, record, MALFORMED_CONTROL_PATCH, info=fake_info)
    assert g_bad["passed"] is False
    assert g_bad["grader_status"] == "patch_apply_failed"
    assert g_bad["grader_executed_in_docker"] is True
    run_cmds = [c for c in calls if c[1] == "run"]
    assert run_cmds and "--network" in run_cmds[-1] and run_cmds[-1][run_cmds[-1].index("--network") + 1] == "none"

    g_timeout = kind.grade_patch(ctx, entry, record, b"", info=fake_info, run_tests_on_empty=True)
    assert g_timeout["passed"] is False
    assert g_timeout["grader_status"] == "test_timeout"
    assert g_timeout["grader_executed_in_docker"] is True
