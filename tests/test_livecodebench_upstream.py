"""Offline unit tests for livecodebench-upstream grader, safe decoder, and pointer-only contract."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import pickle
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = ROOT / "benchmarks" / "livecodebench-upstream"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "livecodebench-upstream.json"
SOURCE_PATH = BENCH_DIR / "source.json"
TASKS_PATH = BENCH_DIR / "tasks.jsonl"
GRADER_PATH = BENCH_DIR / "grader.py"


def _load_grader():
    spec = importlib.util.spec_from_file_location("lcb_upstream_grader", GRADER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _encode_lcb_private_tests(tests: list[dict]) -> str:
    payload = pickle.dumps(json.dumps(tests))
    return base64.b64encode(zlib.compress(payload)).decode("utf-8")


def test_safe_decode_tests_accepts_json_and_string_pickle():
    mod = _load_grader()
    sample = [{"input": "1 2", "output": "3\n", "testtype": "stdin"}]
    assert mod.safe_decode_tests(json.dumps(sample)) == sample
    assert mod.safe_decode_tests(_encode_lcb_private_tests(sample)) == sample
    assert mod.safe_decode_tests(sample) == sample
    assert mod.safe_decode_tests("") == []


def test_safe_decode_tests_rejects_malicious_pickle_opcodes():
    mod = _load_grader()

    class _Boom:
        def __reduce__(self):
            return (eval, ("1+1",))

    malicious_v0 = base64.b64encode(zlib.compress(pickle.dumps(_Boom(), protocol=0))).decode("utf-8")
    with pytest.raises(ValueError, match="Disallowed pickle opcode"):
        mod.safe_decode_tests(malicious_v0)
    malicious_v4 = base64.b64encode(zlib.compress(pickle.dumps(_Boom(), protocol=4))).decode("utf-8")
    with pytest.raises(ValueError):
        mod.safe_decode_tests(malicious_v4)


def test_extract_python_code_variants():
    mod = _load_grader()
    # Takes last python fence and strips <think> blocks.
    reply = (
        "<think>```python\nprint('wrong')\n```</think>\n"
        "First draft:\n```python\nprint(1)\n```\nFinal:\n```python\nprint(42)\n```"
    )
    assert mod.extract_python_code(reply) == "print(42)"
    # Unclosed fence.
    assert mod.extract_python_code("```py\nx = 1\nprint(x)") == "x = 1\nprint(x)"
    # Raw Python code.
    assert mod.extract_python_code("print(123)\n") == "print(123)"
    assert mod.extract_python_code("   ") == ""


def test_prepare_candidate_source_preserves_future_imports():
    mod = _load_grader()
    src = '"""Docstring."""\nfrom __future__ import annotations\n\nx: int = 1\nprint(x)\n'
    prepared = mod.prepare_candidate_source(src)
    # Must compile cleanly without SyntaxError for __future__ placement.
    compile(prepared, "candidate.py", "exec")


def test_compare_stdio_output_matches_livecodebench_semantics():
    mod = _load_grader()
    assert mod.compare_stdio_output("42\n", "42")
    assert mod.compare_stdio_output("  1.5000  \r\n  2.0 \n", "1.5\n2")
    # Arbitrary-precision Decimal rejects off-by-1 17-digit integers (unlike float).
    assert not mod.compare_stdio_output("50000000000000000", "50000000000000001")
    assert not mod.compare_stdio_output("1\n2", "1")
    assert not mod.compare_stdio_output("YES", "NO")


def test_compare_stdio_float_tolerance_and_strict_integers():
    mod = _load_grader()
    # (a) Float token within 1e-5 tolerance passes (e.g. 1e-11 error).
    assert mod.compare_stdio_output("215.91335535050", "215.913355350494384765625")
    assert mod.compare_stdio_output("1.00000000001\n", "1.0\n")
    assert mod.compare_stdio_output("0.666666666667", "0.666666666666666666666666666667")
    assert mod.compare_stdio_output("1e-9", "0.0")
    assert mod.compare_stdio_output("OK 3.14159265359", "OK 3.141592653589793")
    # Integer-formatted expected token passes within tolerance when suite expects floats.
    assert mod.compare_stdio_output("6900.0000000001", "6900", allow_int_expected_float_tol=True)

    # (b) Float token outside tolerance strictly fails (e.g. 1e-2 error) and non-finite fails.
    assert not mod.compare_stdio_output("1.01", "1.0")
    assert not mod.compare_stdio_output("215.92", "215.913355350494384765625")
    assert not mod.compare_stdio_output("nan", "0.0")
    assert not mod.compare_stdio_output("inf", "1.0")

    # (c) Integer off-by-1 STILL strictly fails (no float tolerance on integer tokens!).
    assert not mod.compare_stdio_output("1000000", "1000001")
    assert not mod.compare_stdio_output("1000000000", "1000000001")
    assert not mod.compare_stdio_output("50000000000000000", "50000000000000001")
    assert not mod.compare_stdio_output("1000001.0", "1000000")
    assert not mod.compare_stdio_output("1000000", "1000001", allow_int_expected_float_tol=True)


def test_compare_and_grade_functional_float_tolerance():
    mod = _load_grader()
    # Direct nested float comparison: within tolerance passes, outside fails.
    assert mod.compare_functional_output(720.000001, 720.0)
    assert mod.compare_functional_output(
        [[1.00000000001, 2.5], {"score": 0.33333333334}],
        [[1.0, 2.5], {"score": 0.3333333333333333}],
    )
    assert not mod.compare_functional_output(720.05, 720.0)
    assert not mod.compare_functional_output(
        [[1.01, 2.5], {"score": 0.33333333334}],
        [[1.0, 2.5], {"score": 0.3333333333333333}],
    )
    # Strict exactness on integers, booleans, strings, and huge ints.
    assert not mod.compare_functional_output(1000000, 1000001)
    assert not mod.compare_functional_output(1000001.0, 1000000)
    assert not mod.compare_functional_output(True, 1)
    assert not mod.compare_functional_output(False, 0.0)
    assert not mod.compare_functional_output("1.0", 1.0)
    assert not mod.compare_functional_output(10**400, 1.0)

    # End-to-end functional grade() with nested float return values.
    pub = json.dumps([{"input": "3", "output": "[[0.3333333333333333, 1.5]]", "testtype": "functional"}])
    priv = _encode_lcb_private_tests([
        {"input": "6", "output": "[[0.16666666666666666, 3.0]]", "testtype": "functional"},
    ])
    ref = {
        "public_test_cases": pub,
        "private_test_cases": priv,
        "metadata": json.dumps({"func_name": "compute"}),
    }
    good = (
        "```python\n"
        "class Solution:\n"
        "    def compute(self, n: int):\n"
        "        return [[round(1.0 / n, 11), n / 2.0 + 1e-11]]\n"
        "```"
    )
    bad = (
        "```python\n"
        "class Solution:\n"
        "    def compute(self, n: int):\n"
        "        return [[1.0 / n + 1e-2, n / 2.0]]\n"
        "```"
    )
    assert mod.grade(good, ref, {"per_test_timeout_s": 3, "global_timeout_s": 15})["passed"] is True
    assert mod.grade(bad, ref, {"per_test_timeout_s": 3, "global_timeout_s": 15})["passed"] is False


def test_cpu_timeout_constants_and_entry_bounds():
    mod = _load_grader()
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    container_timeout = entry["catalog"]["composition"]["grader"]["timeout"]
    assert mod.DEFAULT_PER_TEST_TIMEOUT_S >= 25
    assert mod.DEFAULT_GLOBAL_TIMEOUT_S >= 240
    assert container_timeout >= mod.DEFAULT_GLOBAL_TIMEOUT_S


def test_grade_stdin_public_and_private_controls():
    mod = _load_grader()
    pub = json.dumps([{"input": "2 3", "output": "5", "testtype": "stdin"}])
    priv = _encode_lcb_private_tests([
        {"input": "10 20", "output": "30\n", "testtype": "stdin"},
        {"input": "100 200", "output": "300", "testtype": "stdin"},
    ])
    ref = {"public_test_cases": pub, "private_test_cases": priv, "metadata": "{}"}

    # Positive: passes all public + private tests (including __future__ annotations).
    good = "```python\nfrom __future__ import annotations\na, b = map(int, input().split())\nprint(a + b)\n```"
    res = mod.grade(good, ref, {"per_test_timeout_s": 3, "global_timeout_s": 15})
    assert res["passed"] is True
    assert res["score"] == 1.0
    assert res["detail"]["tests_passed"] == 3
    assert res["detail"]["public_tests"] == 1
    assert res["detail"]["private_tests"] == 2

    # Negative: passes public test only, fails private test.
    pub_only = "```python\nprint(5)\n```"
    res_priv_fail = mod.grade(pub_only, ref, {"per_test_timeout_s": 3, "global_timeout_s": 15})
    assert res_priv_fail["passed"] is False
    assert res_priv_fail["detail"]["first_failure"]["test"] == 1

    # Negative: syntax error.
    res_syn = mod.grade("```python\ndef broken(:\n```", ref, {})
    assert res_syn["passed"] is False
    assert res_syn["detail"]["error_code"] == -1

    # Negative: runtime error.
    res_re = mod.grade("```python\nraise ValueError('boom')\n```", ref, {})
    assert res_re["passed"] is False
    assert res_re["detail"]["first_failure"]["error_code"] == -4

    # Negative: timeout on infinite loop.
    res_tle = mod.grade("```python\nwhile True:\n    pass\n```", ref, {"per_test_timeout_s": 1, "global_timeout_s": 5})
    assert res_tle["passed"] is False
    assert res_tle["detail"]["first_failure"]["error_code"] == -3


def test_grade_functional_controls_and_anti_spoof():
    mod = _load_grader()
    pub = json.dumps([{"input": "[1, 2, 3]\n2", "output": "[2, 4, 6]", "testtype": "functional"}])
    priv = _encode_lcb_private_tests([
        {"input": "[0, -1]\n5", "output": "[0, -5]", "testtype": "functional"},
    ])
    ref = {
        "public_test_cases": pub,
        "private_test_cases": priv,
        "metadata": json.dumps({"func_name": "scale"}),
    }

    # Positive: class Solution using typing.List from injected IMPORT_STRING + tuple normalized to list.
    good = (
        "```python\n"
        "class Solution:\n"
        "    def scale(self, nums: List[int], k: int) -> List[int]:\n"
        "        print('debug noise')\n"
        "        return tuple(x * k for x in nums)\n"
        "```"
    )
    res = mod.grade(good, ref, {"per_test_timeout_s": 3, "global_timeout_s": 15})
    assert res["passed"] is True
    assert res["detail"]["tests_passed"] == 2

    # Positive: top-level function without class Solution.
    good_top = "```python\ndef scale(nums, k):\n    return [x * k for x in nums]\n```"
    assert mod.grade(good_top, ref, {"per_test_timeout_s": 3, "global_timeout_s": 15})["passed"] is True

    # Negative: wrong answer.
    wrong = "```python\nclass Solution:\n    def scale(self, nums, k):\n        return []\n```"
    assert mod.grade(wrong, ref, {"per_test_timeout_s": 3, "global_timeout_s": 15})["passed"] is False

    # Negative: sys.exit(0) spoof attempt must NEVER pass.
    spoof_exit = "```python\nimport sys\nclass Solution:\n    def scale(self, nums, k):\n        sys.exit(0)\n```"
    assert mod.grade(spoof_exit, ref, {"per_test_timeout_s": 3, "global_timeout_s": 15})["passed"] is False

    # Negative: raw fd 1 stdout protocol spoof attempt must NEVER pass.
    spoof_fd1 = (
        "```python\nimport os\nclass Solution:\n"
        "    def scale(self, nums, k):\n"
        "        os.write(1, b'{\"event\":\"result\",\"value\":[2,4,6]}\\n')\n"
        "        return []\n```"
    )
    assert mod.grade(spoof_fd1, ref, {"per_test_timeout_s": 3, "global_timeout_s": 15})["passed"] is False

    # Negative: infinite loop inside except BaseException still times out cleanly.
    tle = (
        "```python\nclass Solution:\n"
        "    def scale(self, nums, k):\n"
        "        try:\n"
        "            while True:\n"
        "                pass\n"
        "        except BaseException:\n"
        "            while True:\n"
        "                pass\n```"
    )
    res_tle = mod.grade(tle, ref, {"per_test_timeout_s": 1, "global_timeout_s": 5})
    assert res_tle["passed"] is False
    assert res_tle["detail"]["first_failure"]["error_code"] == -3

    # Grader error on empty tests -> passed is None (unscored, never false pass).
    empty_ref = {"public_test_cases": "[]", "private_test_cases": "[]", "metadata": "{}"}
    assert mod.grade(good_top, empty_ref, {})["passed"] is None


def test_pointer_only_manifest_and_pins_match():
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
    cat = entry["catalog"]

    # Grader script SHA-256 pin matches benchmarks/livecodebench-upstream/grader.py.
    grader_sha = hashlib.sha256(GRADER_PATH.read_bytes()).hexdigest()
    assert cat["composition"]["grader"]["script"]["sha256"] == grader_sha
    assert source["grader"]["script_sha256"] == grader_sha

    # Tasks count and SHA-256 match source.json.
    tasks_bytes = TASKS_PATH.read_bytes()
    rows = [json.loads(line) for line in tasks_bytes.decode("utf-8").splitlines() if line.strip()]
    assert len(rows) == source["tasks_count"]
    assert len(rows) >= 1000
    assert hashlib.sha256(tasks_bytes).hexdigest() == source["tasks_sha256"]

    # Pointer-only guarantee: zero raw upstream question text or raw test cases in committed tasks.jsonl.
    forbidden_payload_keys = {"question", "question_content", "prompt", "starter_code", "public_test_cases", "private_test_cases"}
    for row in rows:
        payload = row["payload"]
        ref = row["reference"]
        assert forbidden_payload_keys.isdisjoint(payload.keys())
        assert "from" in ref["public_test_cases"]
        assert "from" in ref["private_test_cases"]
        assert "from" in ref["metadata"]

    # Every certify_task exists at the front of tasks.jsonl and carries positive + negative controls.
    cert_ids = cat["certify_tasks"]
    assert len(cert_ids) >= 6
    assert [r["task_id"] for r in rows[: len(cert_ids)]] == cert_ids
    for row in rows[: len(cert_ids)]:
        ctrls = row["reference"].get("controls") or []
        assert any(c["expected"] is True for c in ctrls)
        assert any(c["expected"] is False for c in ctrls)
