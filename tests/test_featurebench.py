"""Unit tests for the ``featurebench`` task kind, zero-leak isolation, and anti-cheat grading."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.benchmarks.kinds.featurebench import (
    END_MARKER,
    FEATUREBENCH_APPLY,
    MALFORMED_CONTROL_PATCH,
    MAX_PATCH_BYTES,
    START_MARKER,
    FeatureBenchTask,
    _pull_ref,
    build_p2p_restore_commands,
    extract_framed_section,
    grade_status_map,
    normalize_test_id,
    parse_log_pytest,
    parse_log_pytest_verbose,
    parse_log_pytest_with_subfailed,
    preprocess_hf_patch,
    reverse_unified_patch,
)

ROOT = Path(__file__).resolve().parents[1]


def _make_record(payload: dict, reference: dict, task_id: str = "featurebench:sample.lv1"):
    return SimpleNamespace(task=SimpleNamespace(task_id=task_id, payload=payload), reference=reference)


def test_featurebench_kind_registered() -> None:
    kind = get_kind("featurebench")
    assert isinstance(kind, FeatureBenchTask)
    assert kind.environment == "docker-task"
    assert kind.harness == "terminal-loop"
    assert kind.interactive is True
    assert "--3way" not in FEATUREBENCH_APPLY[0]
    assert "--3way" in FEATUREBENCH_APPLY[1]


def test_normalize_test_id_blocks_traversal_and_control_chars() -> None:
    assert normalize_test_id("/testbed/tests/test_meta.py::test_a") == "tests/test_meta.py::test_a"
    assert normalize_test_id("./tests/test_meta.py") == "tests/test_meta.py"
    for bad in ("", " ", "../etc/passwd", "/etc/passwd", "tests/a.py::", "tests\\a.py", "tests/a\x00.py"):
        with pytest.raises(ValueError):
            normalize_test_id(bad)


def test_reverse_and_preprocess_hf_patch_strips_f2p_tests() -> None:
    mask_patch = (
        "diff --git a/src/pkg.py b/src/pkg.py\n"
        "--- a/src/pkg.py\n"
        "+++ b/src/pkg.py\n"
        "@@ -1,3 +1,2 @@\n"
        " def foo():\n"
        "-    return 42\n"
        "+    raise NotImplementedError\n"
        "diff --git a/tests/test_pkg.py b/tests/test_pkg.py\n"
        "deleted file mode 100644\n"
        "--- a/tests/test_pkg.py\n"
        "+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n"
        "-def test_foo():\n"
        "-    assert True\n"
    )
    rev = reverse_unified_patch(mask_patch)
    assert "-    raise NotImplementedError" in rev
    assert "+    return 42" in rev
    assert "new file mode 100644" in rev

    gold = preprocess_hf_patch(mask_patch, ["tests/test_pkg.py"])
    assert "src/pkg.py" in gold
    assert "+    return 42" in gold
    assert "tests/test_pkg.py" not in gold


def test_official_pytest_parsers() -> None:
    std_log = (
        f"{START_MARKER}\n"
        "=========================== short test summary info ============================\n"
        "PASSED tests/test_a.py::test_one\n"
        "XFAIL tests/test_a.py::test_xf - expected\n"
        "FAILED tests/test_a.py::test_two - AssertionError\n"
        "SKIPPED [1] tests/test_a.py:12: not applicable\n"
        "========================= 1 failed, 1 passed, 1 xfailed ========================\n"
        f"{END_MARKER}\n"
    )
    sm = parse_log_pytest(extract_framed_section(std_log))
    ok, fail = grade_status_map(sm)
    assert set(ok) == {"tests/test_a.py::test_one", "tests/test_a.py::test_xf"}
    assert fail == ["tests/test_a.py::test_two"]

    sub_log = (
        "=========================== short test summary info ============================\n"
        "PASSED unittests/test_m.py::test_ok\n"
        "SUBFAILED(case=1) unittests/test_m.py::test_sub - boom\n"
        "SUBFAILED(case=2) unittests/test_m.py::test_sub - boom2\n"
        "=========================== 2 failed, 1 passed =================================\n"
    )
    sm_sub = parse_log_pytest_with_subfailed(sub_log)
    ok_s, fail_s = grade_status_map(sm_sub)
    assert ok_s == ["unittests/test_m.py::test_ok"]
    assert set(fail_s) == {"unittests/test_m.py::test_sub[1]", "unittests/test_m.py::test_sub[2]"}

    verb_log = (
        "============================= test session starts ==============================\n"
        "tests/test_p.py::test_ok PASSED [ 50%]\n"
        "tests/test_p.py::test_bad FAILED [100%]\n"
        "=================================== FAILURES ===================================\n"
    )
    sm_v = parse_log_pytest_verbose(verb_log)
    ok_v, fail_v = grade_status_map(sm_v)
    assert ok_v == ["tests/test_p.py::test_ok"]
    assert fail_v == ["tests/test_p.py::test_bad"]


def test_p2p_restore_commands_reset_3way_tampering(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_p2p.py").write_text("def test_orig():\n    assert 1 == 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "initial")

    # Tamper and stage via git add (simulating --3way index dirtying)
    (repo / "tests" / "test_p2p.py").write_text("def test_orig():\n    pass  # tampered\n", encoding="utf-8")
    git("add", "tests/test_p2p.py")

    cmds = build_p2p_restore_commands(["tests/test_p2p.py"])
    subprocess.run(["bash", "-c", " && ".join(cmds)], cwd=str(repo), check=True)
    assert "assert 1 == 1" in (repo / "tests" / "test_p2p.py").read_text(encoding="utf-8")


def test_leaks_blocks_forbidden_payload_and_prompt_leaks() -> None:
    kind = FeatureBenchTask()
    clean = _make_record(
        {"instance_id": "x.lv1", "repo": "pypa/packaging", "problem_statement": "Implement metadata parser"},
        {"mask_patch": "diff --git a/a.py b/a.py\n-secret_line_123456\n", "gold_patch": "", "test_patch": ""},
    )
    assert kind.leaks(clean, "Implement metadata parser") is False
    assert kind.leaks(clean, "Implement diff --git a/a.py b/a.py\n-secret_line_123456\n") is True

    leaky_payload = _make_record(
        {"instance_id": "x.lv1", "FAIL_TO_PASS": ["tests/test_x.py"]},
        {"mask_patch": "", "gold_patch": "", "test_patch": ""},
    )
    assert kind.leaks(leaky_payload, "Implement metadata parser") is True


def test_grade_patch_empty_and_oversized_return_false_without_docker(tmp_path: Path) -> None:
    kind = FeatureBenchTask()
    ctx = RunContext(ROOT, tmp_path)
    rec = _make_record(
        {"image": "libercoders/featurebench-specs_packaging-instance_c393a6a8:latest", "repo": "pypa/packaging"},
        {"FAIL_TO_PASS": ["tests/test_metadata.py"], "PASS_TO_PASS": []},
    )
    fake_info = {"image": "img@sha256:" + "0" * 64, "image_id": "sha256:" + "0" * 64, "source": "official"}

    res_empty = kind.grade_patch(ctx, {"benchmark_id": "featurebench-upstream"}, rec, b"   \n", info=fake_info)
    assert res_empty["passed"] is False
    assert res_empty["grader_status"] == "empty_patch"

    res_big = kind.grade_patch(
        ctx, {"benchmark_id": "featurebench-upstream"}, rec, b"a" * (MAX_PATCH_BYTES + 1), info=fake_info
    )
    assert res_big["passed"] is False
    assert res_big["grader_status"] == "patch_too_large"


def test_pull_ref_digest_validation() -> None:
    dg = "sha256:" + "a" * 64
    assert _pull_ref("libercoders/img:latest", dg) == f"libercoders/img@{dg}"
    with pytest.raises(ValueError):
        _pull_ref("bad image; rm -rf /", dg)
    with pytest.raises(ValueError):
        _pull_ref("libercoders/img:latest", "sha256:not-valid")


def test_featurebench_pointer_only_metadata() -> None:
    digests = json.loads((ROOT / "benchmarks" / "featurebench-upstream" / "image_digests.json").read_text())
    assert len(digests) == 18
    for img, dg in digests.items():
        assert img.startswith("libercoders/featurebench-specs_")
        assert dg.startswith("sha256:") and len(dg) == 71
    assert MALFORMED_CONTROL_PATCH.startswith(b"diff --git ")
