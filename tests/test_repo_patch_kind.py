"""Unit tests for the ``repo-patch`` task kind and deterministic offline grading."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.benchmarks.kinds._swe_rebench_parsers import (
    NAME_TO_PARSER,
    normalize_test_name,
    parse_log_pytest_v2,
)
from dynbench.benchmarks.kinds.repo_patch import (
    END_MARKER,
    MALFORMED_CONTROL_PATCH,
    MAX_PATCH_BYTES,
    START_MARKER,
    SWE_REBENCH_APPLY,
    RepoPatchTask,
    _pull_ref,
    build_test_restore_commands,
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
    # Plain git apply must precede --3way so clean patches never dirty the index.
    assert "--3way" not in SWE_REBENCH_APPLY[0]
    assert "--3way" in SWE_REBENCH_APPLY[1]


def test_extract_diff_paths_captures_renames_and_blocks_traversal():
    diff = (
        "diff --git a/tests/test_old.py b/tests/test_new.py\n"
        "rename from tests/test_old.py\n"
        "rename to tests/test_new.py\n"
        "--- a/tests/test_old.py\n"
        "+++ b/tests/test_new.py\n"
        "diff --git a/../escape.py b/../escape.py\n"
        "+++ b/../../etc/passwd\n"
        "+++ b//abs/path\n"
        "+++ /dev/null\n"
    )
    assert extract_diff_paths(diff) == ["tests/test_old.py", "tests/test_new.py"]


def test_restore_test_files_resets_3way_staged_tampering_and_creations(tmp_path: Path):
    """P0-1: candidate edits/creations staged by `git apply --3way` must be strictly reset to HEAD/removed."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests" / "test_existing.py").write_text("def test_orig():\n    assert True\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "initial")

    # Candidate patch fixes src/app.py, tampers with tracked tests/test_existing.py, and creates tests/test_added.py.
    candidate_patch = (
        "diff --git a/src/app.py b/src/app.py\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1 +1 @@\n"
        "-VALUE = 1\n"
        "+VALUE = 2\n"
        "diff --git a/tests/test_existing.py b/tests/test_existing.py\n"
        "--- a/tests/test_existing.py\n"
        "+++ b/tests/test_existing.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def test_orig():\n"
        "-    assert True\n"
        "+    assert True  # candidate tamper\n"
        "diff --git a/tests/test_added.py b/tests/test_added.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/tests/test_added.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def test_new():\n"
        "+    assert True  # candidate fake test\n"
    )
    cand_file = tmp_path / "candidate.diff"
    cand_file.write_text(candidate_patch, encoding="utf-8")

    # Apply with --3way, which stages modified & newly created files in the git index!
    git("apply", "-v", "--3way", "--recount", "--ignore-space-change", "--whitespace=nowarn", str(cand_file))
    assert "candidate tamper" in (repo / "tests" / "test_existing.py").read_text(encoding="utf-8")
    assert (repo / "tests" / "test_added.py").exists()

    # Official hidden test_patch modifies tests/test_existing.py and creates tests/test_added.py.
    test_patch = (
        "diff --git a/tests/test_existing.py b/tests/test_existing.py\n"
        "--- a/tests/test_existing.py\n"
        "+++ b/tests/test_existing.py\n"
        "@@ -1,2 +1,3 @@\n"
        " def test_orig():\n"
        "     assert True\n"
        "+    assert 1 + 1 == 2\n"
        "diff --git a/tests/test_added.py b/tests/test_added.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/tests/test_added.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def test_hidden():\n"
        "+    assert False\n"
    )
    test_files = extract_diff_paths(test_patch)
    restore_cmds = build_test_restore_commands(test_files)
    script = "set -euo pipefail\n" + "\n".join(restore_cmds) + "\n"
    subprocess.run(["bash", "-c", script], cwd=repo, check=True)

    # Tracked test file is strictly back to HEAD; newly created candidate test file is gone; src/app.py fix preserved.
    assert (repo / "tests" / "test_existing.py").read_text(encoding="utf-8") == "def test_orig():\n    assert True\n"
    assert not (repo / "tests" / "test_added.py").exists()
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"

    # Now hidden test_patch applies cleanly without collision!
    tp_file = tmp_path / "test_patch.diff"
    tp_file.write_text(test_patch, encoding="utf-8")
    git("apply", "--verbose", "--whitespace=nowarn", str(tp_file))
    assert "def test_hidden():" in (repo / "tests" / "test_added.py").read_text(encoding="utf-8")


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


def test_swe_rebench_parsers_timing_and_missing_marker():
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

    # Missing START_MARKER (e.g. exit 97 test_patch failure) must never parse pre-test output.
    res_no_marker = evaluate_swe_rebench_log(
        "PASSED tests/test_core.py::test_a\nerror: patch failed\n",
        "parse_log_pytest",
        ["tests/test_core.py::test_a"],
        [],
    )
    assert res_no_marker["resolved"] is False
    assert res_no_marker["tests_run"] == 0


def test_parser_resilience_on_bare_status_lines_and_exceptions(monkeypatch):
    """P0-2: bare status lines and unexpected parser crashes must never raise; return resolved=False."""
    bare = "PASSED\nFAILED\nERROR\nSKIPPED\n   PASSED\nFAILED - \n"
    assert parse_log_pytest_v2(bare) == {}

    wrapped = f"{START_MARKER}\n{bare}{END_MARKER}\n"
    for name in ("parse_log_pytest", "parse_log_pytest_v2", "parse_log_js_4", "parse_log_gotest", "parse_log_cargo"):
        res = evaluate_swe_rebench_log(wrapped, name, ["test_x"], [])
        assert res["resolved"] is False

    def _boom(_log: str):
        raise RuntimeError("malformed xml/json payload")

    monkeypatch.setitem(NAME_TO_PARSER, "_test_exploding_parser", _boom)
    res_err = evaluate_swe_rebench_log(wrapped, "_test_exploding_parser", ["test_x"], [])
    assert res_err["resolved"] is False
    assert res_err["tests_run"] == 0
    assert "RuntimeError: malformed xml/json payload" in res_err["parser_error"]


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
    """Oversized, empty, malformed, and timeout (124/137) patches deterministically return passed=False (never None)."""
    calls: list[list[str]] = []
    timeout_rc = {"value": 124}

    def fake_docker(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1] == "exec" and "git apply" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 1, b"", b"error: patch does not apply")
        if cmd[1] == "exec" and "rev-parse" in cmd:
            return subprocess.CompletedProcess(cmd, 0, b"a" * 40 + b"\n", b"")
        if cmd[1] == "exec" and "timeout" in cmd and "/home/tb_script.sh" in cmd:
            return subprocess.CompletedProcess(cmd, timeout_rc["value"], b"timed out", b"")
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

    # P1: patch_too_large sets grader_executed_in_docker=False (consistent with swe.py), still scores as False!
    big_patch = b"x" * (MAX_PATCH_BYTES + 1)
    g_big = kind.grade_patch(ctx, entry, record, big_patch, info=fake_info)
    assert g_big["passed"] is False
    assert g_big["grader_status"] == "patch_too_large"
    assert g_big["grader_executed_in_docker"] is False
    assert kind.injected_scored(g_big, big_patch) is True

    g_bad = kind.grade_patch(ctx, entry, record, MALFORMED_CONTROL_PATCH, info=fake_info)
    assert g_bad["passed"] is False
    assert g_bad["grader_status"] == "patch_apply_failed"
    assert g_bad["grader_executed_in_docker"] is True
    run_cmds = [c for c in calls if c[1] == "run"]
    assert run_cmds and "--network" in run_cmds[-1] and run_cmds[-1][run_cmds[-1].index("--network") + 1] == "none"

    for rc in (124, 137):
        timeout_rc["value"] = rc
        g_timeout = kind.grade_patch(ctx, entry, record, b"", info=fake_info, run_tests_on_empty=True)
        assert g_timeout["passed"] is False
        assert g_timeout["grader_status"] == "test_timeout"
        assert g_timeout["grader_executed_in_docker"] is True
