"""Shared containerized grader for single-module Python debugging tasks (e.g. debug-gym).

Writes candidate code as ``<module_name>.py`` (default ``solution.py``) and runs ``reference.tests``
inside an isolated child Python subprocess with stripped environment and a per-run cryptographic
pass sentinel so candidate code cannot forge a pass via ``sys.exit(0)``.
"""
from __future__ import annotations

import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

_SAFE_MOD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_TEST_FILE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*\.py$")

_RUNNER_TEMPLATE = r"""
import importlib.util, inspect, os, sys, unittest

test_path = os.environ["DYNBENCH_TEST_PATH"]
sentinel = os.environ.pop("DYNBENCH_PASS_SENTINEL")
os.environ.pop("DYNBENCH_TEST_PATH", None)

spec = importlib.util.spec_from_file_location("tmod", test_path)
if spec is None or spec.loader is None:
    sys.exit(2)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

suite = unittest.defaultTestLoader.loadTestsFromModule(mod)
if suite.countTestCases() > 0:
    res = unittest.TextTestRunner(verbosity=1).run(suite)
    if res.testsRun > 0 and res.wasSuccessful():
        sys.stdout.write(f"\n{sentinel}\n")
        sys.stdout.flush()
        sys.exit(0)
    sys.exit(1)

fns = [fn for name, fn in inspect.getmembers(mod, inspect.isfunction) if name.startswith("test_")]
if not fns:
    sys.exit(2)
for fn in fns:
    fn()
sys.stdout.write(f"\n{sentinel}\n")
sys.stdout.flush()
"""


def grade(answer: str, reference: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    code = str(answer or "")
    test_src = str(reference.get("tests") or "")
    if not code.strip():
        return {"passed": False, "score": 0.0, "detail": {"reason": "empty code"}}
    if not test_src.strip():
        raise RuntimeError("no reference.tests provided")
    mod_name = str(reference.get("module_name") or "solution").removesuffix(".py")
    if not _SAFE_MOD.fullmatch(mod_name):
        raise RuntimeError(f"unsafe module_name: {mod_name!r}")
    test_filename = str(reference.get("test_filename") or "test_solution.py")
    if not _SAFE_TEST_FILE.fullmatch(test_filename) or ".." in test_filename:
        raise RuntimeError(f"unsafe test_filename: {test_filename!r}")
    if test_filename == f"{mod_name}.py":
        raise RuntimeError(f"test_filename collides with candidate module {mod_name}.py")

    sentinel = f"DYNBENCH_UNITTEST_PASS:{secrets.token_hex(16)}"
    with tempfile.TemporaryDirectory(prefix="mod-test-") as td:
        tdir = Path(td)
        (tdir / f"{mod_name}.py").write_text(code, encoding="utf-8")
        test_path = tdir / test_filename
        test_path.write_text(test_src, encoding="utf-8")
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "PYTHONPATH": str(tdir),
            "PYTHONDONTWRITEBYTECODE": "1",
            "DYNBENCH_TEST_PATH": str(test_path),
            "DYNBENCH_PASS_SENTINEL": sentinel,
        }
        try:
            done = subprocess.run(
                [sys.executable, "-"],
                input=_RUNNER_TEMPLATE,
                cwd=str(tdir),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                close_fds=True,
            )
        except subprocess.TimeoutExpired:
            return {"passed": False, "score": 0.0, "detail": {"reason": "timeout"}}
        has_sentinel = sentinel in (done.stdout or "").splitlines()
        passed = done.returncode == 0 and has_sentinel
        detail: dict[str, Any] = {
            "returncode": done.returncode,
            "sentinel_verified": has_sentinel,
            "stderr_tail": (done.stderr or done.stdout)[-300:],
        }
        if done.returncode == 0 and not has_sentinel:
            detail["reason"] = "process exited 0 without completing tests"
        return {
            "passed": passed,
            "score": 1.0 if passed else 0.0,
            "detail": detail,
        }
