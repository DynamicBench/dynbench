"""Official LiveCodeBench deterministic Python execution grader (composed script grader).

Aligned with ``LiveCodeBench/LiveCodeBench@28fef95ea8c9f7a547c8329f2cd3d32b92c1fa24``
(MIT License, ``lcb_runner/evaluation/testing_util.py`` and ``lcb_runner/utils/extraction_utils.py``):

- Grades BOTH ``public_test_cases`` and ``private_test_cases`` in official order.
- Decodes compressed ``private_test_cases`` (base64 + zlib + single-string pickle) with a strict
  ``pickletools.genops`` string-literal allowlist — NEVER calls ``pickle.loads``.
- Supports BOTH problem types:
  1. ``stdin`` (AtCoder / Codeforces): executes candidate Python in isolated UID 52004 subprocesses
     via ``/opt/run_bounded.py`` and compares stdout line-by-line with strict exact equality on
     integers/strings and floating-point tolerance (``rel_tol=1e-5``, ``abs_tol=1e-5``) on
     floating-point tokens.
  2. ``functional`` / ``call_based`` (LeetCode): executes candidate code in an isolated UID 52004
     worker process via ``/opt/run_bounded.py`` over a dedicated out-of-band pipe; expected outputs
     never enter the untrusted worker process, candidate ``sys.exit(0)`` cannot spoof a pass,
     ``Solution().<fn_name>`` or top-level ``<fn_name>`` is invoked with ``json.loads`` arguments,
     top-level tuple returns are normalized to lists, and nested floating-point outputs use
     ``math.isclose(..., rel_tol=1e-5, abs_tol=1e-5)`` while integers, booleans, and strings
     require strict exact equality.
- Prepends LiveCodeBench's official ``import_string`` + ``sys.setrecursionlimit(50000)`` +
  ``sys.set_int_max_str_digits(50000)`` cleanly after any ``from __future__`` imports.
"""
from __future__ import annotations

import ast
import base64
from decimal import Decimal, InvalidOperation
import json
import math
import os
import pickletools
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

if hasattr(sys, "set_int_max_str_digits"):
    sys.set_int_max_str_digits(50000)

CAND_UID = 52004
RUN_BOUNDED = "/opt/run_bounded.py"
DEFAULT_PER_TEST_TIMEOUT_S = 25
DEFAULT_GLOBAL_TIMEOUT_S = 285
DEFAULT_MEMORY_MB = 1536
MAX_STDOUT_BYTES = 64 << 20
FLOAT_REL_TOL = 1e-5
FLOAT_ABS_TOL = 1e-5
_SIGXCPU_EXIT = 128 + int(getattr(signal, "SIGXCPU", 24))

_ALLOWED_PICKLE_OPS = frozenset({
    "PROTO",
    "FRAME",
    "SHORT_BINUNICODE",
    "BINUNICODE",
    "BINUNICODE8",
    "UNICODE",
    "MEMOIZE",
    "BINPUT",
    "LONG_BINPUT",
    "STOP",
})
_STRING_PICKLE_OPS = frozenset({"SHORT_BINUNICODE", "BINUNICODE", "BINUNICODE8", "UNICODE"})

# Official LiveCodeBench testing_util.py import_string (+ int_max_str_digits from compute_code_generation_metrics.py).
IMPORT_STRING = (
    "from string import *\n"
    "from re import *\n"
    "from datetime import *\n"
    "from collections import *\n"
    "from heapq import *\n"
    "from bisect import *\n"
    "from copy import *\n"
    "from math import *\n"
    "from random import *\n"
    "from statistics import *\n"
    "from itertools import *\n"
    "from functools import *\n"
    "from operator import *\n"
    "from io import *\n"
    "from sys import *\n"
    "from json import *\n"
    "from builtins import *\n"
    "from typing import *\n"
    "import string\n"
    "import re\n"
    "import datetime\n"
    "import collections\n"
    "import heapq\n"
    "import bisect\n"
    "import copy\n"
    "import math\n"
    "import random\n"
    "import statistics\n"
    "import itertools\n"
    "import functools\n"
    "import operator\n"
    "import io\n"
    "import sys\n"
    "import json\n"
    "sys.setrecursionlimit(50000)\n"
    "if hasattr(sys, 'set_int_max_str_digits'):\n"
    "    sys.set_int_max_str_digits(50000)\n"
)

_FUNC_WORKER_SOURCE = r'''
import contextlib
import io
import json
import os
import signal
import sys
import types
from pathlib import Path

if hasattr(sys, "set_int_max_str_digits"):
    sys.set_int_max_str_digits(50000)


def _encode_value(val, *, top_level=False):
    if top_level and isinstance(val, tuple):
        val = list(val)
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, float):
        if val != val or val in (float("inf"), float("-inf")):
            return {"__lcb_nonfinite__": str(val)}
        return val
    if isinstance(val, list):
        return [_encode_value(x, top_level=False) for x in val]
    if isinstance(val, tuple):
        return {"__lcb_tuple__": [_encode_value(x, top_level=False) for x in val]}
    if isinstance(val, dict):
        out = {}
        for k, v in val.items():
            if not isinstance(k, str):
                return {"__lcb_unserializable__": type(val).__name__}
            out[k] = _encode_value(v, top_level=False)
        return out
    return {"__lcb_unserializable__": type(val).__name__}


def main():
    code_path = Path(sys.argv[1])
    fn_name = sys.argv[2]
    per_test_timeout = int(sys.argv[3])

    # Move protocol stdout off fd 1 so even raw os.write(1, ...) by candidate code cannot spoof results.
    proto_fd = os.dup(1)
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull_fd, 1)
    os.close(devnull_fd)
    proto_out = os.fdopen(proto_fd, "w", encoding="utf-8", buffering=1)
    proto_in = sys.stdin

    def _emit(obj):
        proto_out.write(json.dumps(obj, allow_nan=False) + "\n")
        proto_out.flush()

    stage = {"name": "compile"}

    def _on_alarm(signum, frame):
        try:
            if stage["name"] == "compile":
                _emit({"event": "compile_error", "error_code": -3, "error_message": "Compile Time Limit Exceeded"})
            else:
                _emit({"event": "error", "error_code": -3, "error_message": "Time Limit Exceeded"})
        except Exception:
            pass
        os._exit(124)

    _real_alarm = signal.alarm
    signal.signal(signal.SIGALRM, _on_alarm)
    source = code_path.read_text(encoding="utf-8")

    # Compile and resolve Solution().<fn_name> or top-level <fn_name> (matching testing_util.compile_code).
    mod = types.ModuleType("tmp_sol")
    _real_alarm(per_test_timeout)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            exec(compile(source, "solution.py", "exec"), mod.__dict__)
        if "class Solution" in source and hasattr(mod, "Solution"):
            with contextlib.redirect_stdout(io.StringIO()):
                target_obj = mod.Solution()
        else:
            target_obj = mod
        if not hasattr(target_obj, fn_name):
            _emit({"event": "compile_error", "error_code": -1, "error_message": f"missing function {fn_name}"})
            return
        method = getattr(target_obj, fn_name)
    except BaseException as exc:
        _emit({"event": "compile_error", "error_code": -1, "error_message": f"{type(exc).__name__}: {str(exc)[:200]}"})
        return
    finally:
        _real_alarm(0)

    stage["name"] = "run"
    _emit({"event": "ready"})

    for line in proto_in:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        if req.get("cmd") == "quit":
            break
        raw_input = req["input"]
        try:
            args = [json.loads(part) for part in raw_input.split("\n")]
        except Exception as exc:
            _emit({"event": "input_error", "error_code": -5, "error_message": f"bad test input: {exc}"})
            return

        _real_alarm(per_test_timeout)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                prediction = method(*args)
            _real_alarm(0)
            encoded = _encode_value(prediction, top_level=True)
            _emit({"event": "result", "value": encoded})
        except BaseException as exc:
            _real_alarm(0)
            _emit({"event": "error", "error_code": -4, "error_message": f"{type(exc).__name__}: {str(exc)[:200]}"})
            return


if __name__ == "__main__":
    main()
'''


def safe_decode_tests(raw: object) -> list[dict]:
    """Decode LiveCodeBench public/private test cases without ever calling ``pickle.loads``."""
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str):
        raise ValueError(f"Unsupported test cases type: {type(raw).__name__}")
    text = raw.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return parsed
    except ValueError:
        pass

    payload = zlib.decompress(base64.b64decode(text.encode("utf-8")))
    found_str: str | None = None
    for op, arg, _pos in pickletools.genops(payload):
        if op.name not in _ALLOWED_PICKLE_OPS:
            raise ValueError(f"Disallowed pickle opcode in private_test_cases: {op.name}")
        if op.name in _STRING_PICKLE_OPS:
            if found_str is not None:
                raise ValueError("Multiple string literals in private_test_cases pickle")
            if not isinstance(arg, str):
                raise ValueError(f"Unexpected pickle string arg type: {type(arg).__name__}")
            found_str = arg
    if found_str is None:
        raise ValueError("No string literal found in private_test_cases pickle")
    parsed = json.loads(found_str)
    if not isinstance(parsed, list):
        raise ValueError(f"Decoded test cases must be a list, got {type(parsed).__name__}")
    return parsed


def _parses(code: str) -> bool:
    try:
        ast.parse(code)
        return True
    except SyntaxError:
        return False


def _strip_lang_header(code: str) -> str:
    lines = code.splitlines()
    while lines and re.fullmatch(r"\s*(?:python3?|py)\s*", lines[0], flags=re.I):
        lines.pop(0)
    return "\n".join(lines).strip("\n")


def extract_python_code(raw: str) -> str:
    """Extract candidate Python code (aligned with LiveCodeBench extraction_utils.py + <think> stripping)."""
    text = str(raw or "")
    if not text.strip():
        return ""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I).strip()
    if not text:
        return ""

    # 1. Closed markdown fences: prefer last python/py/python3 block, else last fenced block.
    blocks = re.findall(r"```([\w+#-]*)[^\n]*\r?\n(.*?)```", text, flags=re.S)
    if blocks:
        py_blocks = [
            _strip_lang_header(b)
            for lang, b in blocks
            if lang.lower() in ("python", "py", "python3") and b.strip()
        ]
        if py_blocks:
            return py_blocks[-1]
        any_blocks = [_strip_lang_header(b) for _, b in blocks if b.strip()]
        if any_blocks:
            return any_blocks[-1]

    # 2. Unclosed trailing fence (e.g. ```python\n... without closing ```).
    unclosed = re.search(r"```(?:python3?|py)?[^\n]*\r?\n(.+)$", text, flags=re.S | re.I)
    if unclosed and unclosed.group(1).strip():
        return _strip_lang_header(unclosed.group(1))

    # 3. Raw Python code without fences.
    cleaned = _strip_lang_header(text)
    if cleaned and _parses(cleaned):
        return cleaned
    return cleaned


def prepare_candidate_source(code: str) -> str:
    """Prepend LiveCodeBench IMPORT_STRING cleanly after any module docstring and ``from __future__`` imports."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return IMPORT_STRING + "\n\n" + code

    insert_after_line = 0
    for idx, node in enumerate(tree.body):
        if idx == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            insert_after_line = max(insert_after_line, getattr(node, "end_lineno", node.lineno))
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            insert_after_line = max(insert_after_line, getattr(node, "end_lineno", node.lineno))
            continue
        break

    if insert_after_line == 0:
        return IMPORT_STRING + "\n\n" + code

    lines = code.splitlines(keepends=True)
    prefix = "".join(lines[:insert_after_line])
    suffix = "".join(lines[insert_after_line:])
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    return prefix + "\n" + IMPORT_STRING + "\n\n" + suffix


def _is_float_token(tok: str) -> bool:
    """Return True if a numeric token string uses decimal point or scientific exponent notation."""
    return "." in tok or "e" in tok or "E" in tok


def _decimal_isclose(
    pred: Decimal,
    expected: Decimal,
    *,
    rel_tol: float = FLOAT_REL_TOL,
    abs_tol: float = FLOAT_ABS_TOL,
) -> bool:
    """Compare two finite Decimals with math.isclose semantics and Decimal overflow fallback."""
    if not (pred.is_finite() and expected.is_finite()):
        return False
    try:
        p_f = float(pred)
        e_f = float(expected)
    except (OverflowError, ValueError):
        p_f = float("inf")
        e_f = float("inf")
    if math.isfinite(p_f) and math.isfinite(e_f):
        return math.isclose(p_f, e_f, rel_tol=rel_tol, abs_tol=abs_tol)
    rel_bound = Decimal(str(rel_tol)) * max(abs(pred), abs(expected))
    abs_bound = Decimal(str(abs_tol))
    return abs(pred - expected) <= max(rel_bound, abs_bound)


def _stdio_tests_have_float(tests: list[dict]) -> bool:
    """Return True if any expected output in a stdio test suite contains a finite float token."""
    for test in tests:
        for tok in str(test.get("output", "")).split():
            if not _is_float_token(tok):
                continue
            try:
                if Decimal(tok).is_finite():
                    return True
            except (InvalidOperation, ValueError):
                continue
    return False


def _contains_float(value: object) -> bool:
    """Return True if a JSON-decoded expected value contains any float (excluding bool/int)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return True
    if isinstance(value, list):
        return any(_contains_float(item) for item in value)
    if isinstance(value, dict):
        return any(_contains_float(v) for v in value.values())
    return False


def compare_stdio_output(
    prediction: str,
    expected: str,
    *,
    rel_tol: float = FLOAT_REL_TOL,
    abs_tol: float = FLOAT_ABS_TOL,
    allow_int_expected_float_tol: bool = False,
) -> bool:
    """Compare stdio outputs line-by-line with strict integer/string equality and float tolerance.

    Integer tokens, strings, and non-float outputs require strict exact equality (preserving
    arbitrary-precision ``Decimal`` comparison for large integers). Floating-point tokens use
    ``math.isclose(..., rel_tol=1e-5, abs_tol=1e-5)``.
    """
    pred_lines = [line.strip() for line in prediction.strip().split("\n")]
    exp_lines = [line.strip() for line in expected.strip().split("\n")]
    if len(pred_lines) != len(exp_lines):
        return False
    for pl, el in zip(pred_lines, exp_lines):
        if pl == el:
            continue
        p_toks = pl.split()
        e_toks = el.split()
        if len(p_toks) != len(e_toks):
            return False
        for p_tok, e_tok in zip(p_toks, e_toks):
            if p_tok == e_tok:
                continue
            try:
                p_dec = Decimal(p_tok)
                e_dec = Decimal(e_tok)
            except (InvalidOperation, ValueError):
                return False
            if not (p_dec.is_finite() and e_dec.is_finite()):
                return False
            if p_dec == e_dec:
                continue
            if _is_float_token(e_tok) or (allow_int_expected_float_tol and _is_float_token(p_tok)):
                if not _decimal_isclose(p_dec, e_dec, rel_tol=rel_tol, abs_tol=abs_tol):
                    return False
            else:
                return False
    return True


def compare_functional_output(
    prediction: object,
    expected: object,
    *,
    rel_tol: float = FLOAT_REL_TOL,
    abs_tol: float = FLOAT_ABS_TOL,
    allow_int_expected_float_tol: bool = False,
) -> bool:
    """Compare functional outputs with strict int/bool/str equality and float tolerance."""
    if isinstance(prediction, bool) or isinstance(expected, bool):
        return type(prediction) is type(expected) and prediction == expected
    if isinstance(prediction, int) and isinstance(expected, int):
        return prediction == expected
    if isinstance(prediction, (int, float)) and isinstance(expected, (int, float)):
        try:
            p_f = float(prediction)
            e_f = float(expected)
        except OverflowError:
            return False
        if not (math.isfinite(p_f) and math.isfinite(e_f)):
            return False
        if isinstance(expected, float) or allow_int_expected_float_tol:
            return math.isclose(p_f, e_f, rel_tol=rel_tol, abs_tol=abs_tol)
        return prediction == expected
    if isinstance(prediction, list) and isinstance(expected, list):
        return len(prediction) == len(expected) and all(
            compare_functional_output(
                p,
                e,
                rel_tol=rel_tol,
                abs_tol=abs_tol,
                allow_int_expected_float_tol=allow_int_expected_float_tol,
            )
            for p, e in zip(prediction, expected)
        )
    if isinstance(prediction, dict) and isinstance(expected, dict):
        if prediction.keys() != expected.keys():
            return False
        return all(
            compare_functional_output(
                prediction[k],
                expected[k],
                rel_tol=rel_tol,
                abs_tol=abs_tol,
                allow_int_expected_float_tol=allow_int_expected_float_tol,
            )
            for k in expected
        )
    return type(prediction) is type(expected) and prediction == expected


def _drop_to_candidate_uid():
    def _apply() -> None:
        if os.geteuid() == 0:
            os.setgroups([])
            os.setgid(CAND_UID)
            os.setuid(CAND_UID)
        else:
            os.setsid()

    return _apply


def _bounded_cmd(cmd: list[str], *, cpu_s: int, wall_s: int, mem_mb: int, fsize_mb: int = 64, nproc: int = 64) -> list[str]:
    if os.path.isfile(RUN_BOUNDED):
        return [
            sys.executable,
            RUN_BOUNDED,
            str(cpu_s),
            str(wall_s),
            str(mem_mb),
            str(fsize_mb),
            str(nproc),
            "--",
            *cmd,
        ]
    return cmd


def _candidate_env(work_dir: str) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": work_dir,
        "TMPDIR": work_dir,
        "TEMP": work_dir,
        "TMP": work_dir,
        "PYTHONWARNINGS": "ignore",
        "PYTHONUNBUFFERED": "1",
    }


def _grade_stdio(
    prepared_code: str,
    tests: list[dict],
    *,
    per_test_timeout: int,
    global_timeout: int,
    memory_mb: int,
) -> dict:
    work_dir = tempfile.mkdtemp(prefix="lcb_stdin_")
    os.chmod(work_dir, 0o1777)
    try:
        src_path = Path(work_dir) / "main.py"
        src_path.write_text(prepared_code, encoding="utf-8")
        os.chmod(src_path, 0o644)

        deadline = time.monotonic() + global_timeout
        tests_passed = 0
        tests_run = 0
        wall_s = per_test_timeout + 5
        env = _candidate_env(work_dir)
        use_bounded = os.path.isfile(RUN_BOUNDED)
        suite_has_float = _stdio_tests_have_float(tests)

        for idx, test in enumerate(tests):
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                return {
                    "passed": False,
                    "score": 0.0,
                    "detail": {
                        "mode": "stdin",
                        "tests_total": len(tests),
                        "tests_run": tests_run,
                        "tests_passed": tests_passed,
                        "first_failure": {"test": idx, "error_code": -3, "error_message": "Global Time Limit Exceeded"},
                    },
                }

            tests_run += 1
            eff_wall = max(2, min(wall_s, int(remaining) + 1))
            eff_cpu = max(1, min(per_test_timeout, eff_wall))
            cmd = _bounded_cmd(
                [sys.executable, str(src_path)],
                cpu_s=eff_cpu,
                wall_s=eff_wall,
                mem_mb=memory_mb,
            )
            stdin_bytes = str(test.get("input", "")).encode("utf-8")
            try:
                done = subprocess.run(
                    cmd,
                    input=stdin_bytes,
                    cwd=work_dir,
                    env=env,
                    capture_output=True,
                    timeout=None if use_bounded else eff_wall,
                    preexec_fn=_drop_to_candidate_uid(),
                )
            except subprocess.TimeoutExpired:
                return {
                    "passed": False,
                    "score": 0.0,
                    "detail": {
                        "mode": "stdin",
                        "tests_total": len(tests),
                        "tests_run": tests_run,
                        "tests_passed": tests_passed,
                        "first_failure": {"test": idx, "error_code": -3, "error_message": "Time Limit Exceeded"},
                    },
                }

            if done.returncode in (124, _SIGXCPU_EXIT):
                return {
                    "passed": False,
                    "score": 0.0,
                    "detail": {
                        "mode": "stdin",
                        "tests_total": len(tests),
                        "tests_run": tests_run,
                        "tests_passed": tests_passed,
                        "first_failure": {"test": idx, "error_code": -3, "error_message": "Time Limit Exceeded"},
                    },
                }
            if done.returncode != 0:
                err_tail = (done.stderr or b"")[-250:].decode("utf-8", "replace").strip()
                return {
                    "passed": False,
                    "score": 0.0,
                    "detail": {
                        "mode": "stdin",
                        "tests_total": len(tests),
                        "tests_run": tests_run,
                        "tests_passed": tests_passed,
                        "first_failure": {
                            "test": idx,
                            "error_code": -4,
                            "exit": done.returncode,
                            "error_message": err_tail or f"Runtime Error (exit {done.returncode})",
                        },
                    },
                }

            got = done.stdout[:MAX_STDOUT_BYTES].decode("utf-8", "replace")
            want = str(test.get("output", ""))
            if not compare_stdio_output(got, want, allow_int_expected_float_tol=suite_has_float):
                return {
                    "passed": False,
                    "score": 0.0,
                    "detail": {
                        "mode": "stdin",
                        "tests_total": len(tests),
                        "tests_run": tests_run,
                        "tests_passed": tests_passed,
                        "first_failure": {"test": idx, "error_code": -2, "error_message": "Wrong Answer"},
                    },
                }
            tests_passed += 1

        passed = tests_passed == len(tests) and len(tests) > 0
        return {
            "passed": passed,
            "score": 1.0 if passed else 0.0,
            "detail": {
                "mode": "stdin",
                "tests_total": len(tests),
                "tests_run": tests_run,
                "tests_passed": tests_passed,
            },
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _grade_functional(
    prepared_code: str,
    tests: list[dict],
    fn_name: str,
    *,
    per_test_timeout: int,
    global_timeout: int,
    memory_mb: int,
) -> dict:
    work_dir = tempfile.mkdtemp(prefix="lcb_func_")
    os.chmod(work_dir, 0o1777)
    try:
        src_path = Path(work_dir) / "solution.py"
        worker_path = Path(work_dir) / "worker.py"
        src_path.write_text(prepared_code, encoding="utf-8")
        worker_path.write_text(_FUNC_WORKER_SOURCE, encoding="utf-8")
        os.chmod(src_path, 0o644)
        os.chmod(worker_path, 0o644)

        total_wall = max(per_test_timeout + 5, min(global_timeout, len(tests) * (per_test_timeout + 1) + 10))
        cmd = _bounded_cmd(
            [sys.executable, str(worker_path), str(src_path), fn_name, str(per_test_timeout)],
            cpu_s=total_wall,
            wall_s=total_wall + 5,
            mem_mb=memory_mb,
        )
        proc = subprocess.Popen(
            cmd,
            cwd=work_dir,
            env=_candidate_env(work_dir),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            preexec_fn=_drop_to_candidate_uid(),
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        tests_run = 0
        tests_passed = 0
        try:
            ready_line = proc.stdout.readline()
            if not ready_line:
                rc = proc.wait(timeout=5)
                err_tail = (proc.stderr.read() or "")[-250:].strip()
                return {
                    "passed": False,
                    "score": 0.0,
                    "detail": {
                        "mode": "functional",
                        "fn_name": fn_name,
                        "tests_total": len(tests),
                        "tests_run": 0,
                        "tests_passed": 0,
                        "first_failure": {
                            "stage": "compile",
                            "error_code": -3 if rc in (124, _SIGXCPU_EXIT) else -1,
                            "error_message": err_tail or f"worker exited during compile (rc={rc})",
                        },
                    },
                }
            ready = json.loads(ready_line)
            if ready.get("event") != "ready":
                return {
                    "passed": False,
                    "score": 0.0,
                    "detail": {
                        "mode": "functional",
                        "fn_name": fn_name,
                        "tests_total": len(tests),
                        "tests_run": 0,
                        "tests_passed": 0,
                        "first_failure": {
                            "stage": "compile",
                            "error_code": ready.get("error_code", -1),
                            "error_message": ready.get("error_message", "Compile Error"),
                        },
                    },
                }

            gt_outs = [json.loads(str(test.get("output", ""))) for test in tests]
            suite_has_float = any(_contains_float(v) for v in gt_outs)

            for idx, test in enumerate(tests):
                tests_run += 1
                gt_out = gt_outs[idx]
                try:
                    proc.stdin.write(json.dumps({"cmd": "run", "input": str(test.get("input", ""))}) + "\n")
                    proc.stdin.flush()
                except BrokenPipeError:
                    return {
                        "passed": False,
                        "score": 0.0,
                        "detail": {
                            "mode": "functional",
                            "fn_name": fn_name,
                            "tests_total": len(tests),
                            "tests_run": tests_run,
                            "tests_passed": tests_passed,
                            "first_failure": {"test": idx, "error_code": -4, "error_message": "Worker terminated prematurely"},
                        },
                    }

                resp_line = proc.stdout.readline()
                if not resp_line:
                    rc = proc.wait(timeout=5)
                    return {
                        "passed": False,
                        "score": 0.0,
                        "detail": {
                            "mode": "functional",
                            "fn_name": fn_name,
                            "tests_total": len(tests),
                            "tests_run": tests_run,
                            "tests_passed": tests_passed,
                            "first_failure": {
                                "test": idx,
                                "error_code": -3 if rc in (124, _SIGXCPU_EXIT) else -4,
                                "error_message": "Time Limit Exceeded" if rc in (124, _SIGXCPU_EXIT) else f"Premature exit (rc={rc})",
                            },
                        },
                    }
                resp = json.loads(resp_line)
                if resp.get("event") != "result":
                    return {
                        "passed": False,
                        "score": 0.0,
                        "detail": {
                            "mode": "functional",
                            "fn_name": fn_name,
                            "tests_total": len(tests),
                            "tests_run": tests_run,
                            "tests_passed": tests_passed,
                            "first_failure": {
                                "test": idx,
                                "error_code": resp.get("error_code", -4),
                                "error_message": resp.get("error_message", "Runtime Error"),
                            },
                        },
                    }
                pred = resp.get("value")
                if not compare_functional_output(pred, gt_out, allow_int_expected_float_tol=suite_has_float):
                    return {
                        "passed": False,
                        "score": 0.0,
                        "detail": {
                            "mode": "functional",
                            "fn_name": fn_name,
                            "tests_total": len(tests),
                            "tests_run": tests_run,
                            "tests_passed": tests_passed,
                            "first_failure": {"test": idx, "error_code": -2, "error_message": "Wrong Answer"},
                        },
                    }
                tests_passed += 1

            try:
                proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                proc.stdin.flush()
            except OSError:
                pass
            proc.wait(timeout=5)
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass

        passed = tests_passed == len(tests) and len(tests) > 0
        return {
            "passed": passed,
            "score": 1.0 if passed else 0.0,
            "detail": {
                "mode": "functional",
                "fn_name": fn_name,
                "tests_total": len(tests),
                "tests_run": tests_run,
                "tests_passed": tests_passed,
            },
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def grade(answer, reference, task):
    code = extract_python_code(str(answer or ""))
    if not code.strip():
        return {"passed": False, "score": 0.0, "detail": {"reason": "empty_code"}}

    try:
        ast.parse(code)
    except SyntaxError as exc:
        return {
            "passed": False,
            "score": 0.0,
            "detail": {"stage": "compile", "error_code": -1, "error_message": f"SyntaxError: {exc.msg}"},
        }

    pub_tests = safe_decode_tests(reference.get("public_test_cases"))
    priv_tests = safe_decode_tests(reference.get("private_test_cases"))
    all_tests = pub_tests + priv_tests
    if not all_tests:
        return {"passed": None, "score": None, "error": "no test cases decoded from reference"}

    raw_meta = reference.get("metadata")
    if isinstance(raw_meta, str):
        meta = json.loads(raw_meta) if raw_meta.strip() else {}
    elif isinstance(raw_meta, dict):
        meta = raw_meta
    else:
        meta = {}
    fn_name = meta.get("func_name")

    prepared = prepare_candidate_source(code)
    per_test_timeout = int((task or {}).get("per_test_timeout_s") or DEFAULT_PER_TEST_TIMEOUT_S)
    global_timeout = int((task or {}).get("global_timeout_s") or DEFAULT_GLOBAL_TIMEOUT_S)
    memory_mb = int((task or {}).get("memory_mb") or DEFAULT_MEMORY_MB)

    if fn_name:
        res = _grade_functional(
            prepared,
            all_tests,
            str(fn_name),
            per_test_timeout=per_test_timeout,
            global_timeout=global_timeout,
            memory_mb=memory_mb,
        )
    else:
        res = _grade_stdio(
            prepared,
            all_tests,
            per_test_timeout=per_test_timeout,
            global_timeout=global_timeout,
            memory_mb=memory_mb,
        )
    res.setdefault("detail", {})["extracted_len"] = len(code)
    res["detail"]["public_tests"] = len(pub_tests)
    res["detail"]["private_tests"] = len(priv_tests)
    return res
