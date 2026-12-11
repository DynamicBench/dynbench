"""Official BigCodeBench deterministic unittest grader (composed script grader).

Extracts the candidate Python implementation from fenced or raw model responses (aligned with
``bigcode-project/bigcodebench`` sanitization) and executes ``candidate_code + "\\n" + reference["test"]``
in a clean temporary working directory inside the isolated ``--network none --read-only`` BigCodeBench
Docker container, matching ``bigcode-project/bigcodebench`` ``unsafe_execute`` semantics:

- Runs ``unittest.TestLoader().loadTestsFromTestCase(TestCases)`` (falling back to module discovery
  only if ``TestCases`` is absent).
- Uses an isolated empty ``cwd`` so file-system/glob/zip tasks never observe harness files.
- Writes structured test results to an out-of-band sentinel file so candidate ``sys.exit(0)``
  calls can never spoof a pass.
- Forces headless ``MPLBACKEND=Agg``, writable ``/tmp`` subdirs, and offline-safe ``nltk.download``
  backed by pre-installed ``/usr/share/nltk_data``.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

_RUNNER_SOURCE = r'''
import builtins
import json
import sys
import traceback
import types
import unittest
from pathlib import Path


def _patch_nltk_offline():
    try:
        import nltk  # type: ignore
    except Exception:
        return
    if getattr(nltk, "download", None) is None:
        return

    def _offline_download(*args, **kwargs):
        return True

    nltk.download = _offline_download


def main():
    code_path = Path(sys.argv[1])
    result_path = Path(sys.argv[2])
    work_dir = Path(sys.argv[3])
    full_code = code_path.read_text(encoding="utf-8")

    if "nltk" in full_code:
        _patch_nltk_offline()

    out = {
        "tests_run": 0,
        "failures": 0,
        "errors": 0,
        "skipped": 0,
        "was_successful": False,
        "issues": [],
    }
    module_name = "__test__"
    mod = types.ModuleType(module_name)
    mod.__dict__.update({
        "__builtins__": builtins,
        "__file__": str(work_dir / f"{module_name}.py"),
        "__package__": None,
        "__doc__": None,
    })
    try:
        exec(compile(full_code, f"{module_name}.py", "exec"), mod.__dict__)
        sys.modules[module_name] = mod
        loader = unittest.TestLoader()
        tc_cls = getattr(mod, "TestCases", None)
        if tc_cls is not None and isinstance(tc_cls, type) and issubclass(tc_cls, unittest.TestCase):
            suite = loader.loadTestsFromTestCase(tc_cls)
        else:
            suite = loader.loadTestsFromModule(mod)
        result = unittest.TestResult()
        suite.run(result)
        issues = []
        for test, trace in (result.failures + result.errors)[:5]:
            issues.append(f"{test.id()}: {trace[-400:]}")
        out.update(
            tests_run=result.testsRun,
            failures=len(result.failures),
            errors=len(result.errors),
            skipped=len(result.skipped),
            was_successful=bool(result.wasSuccessful() and result.testsRun > 0),
            issues=issues,
        )
    except BaseException as exc:
        out["issues"] = [f"{type(exc).__name__}: {str(exc)[:400]}", traceback.format_exc()[-400:]]
    result_path.write_text(json.dumps(out), encoding="utf-8")


if __name__ == "__main__":
    main()
'''


def _parses(code: str) -> bool:
    try:
        ast.parse(code)
        return True
    except SyntaxError:
        return False


def _strip_lang_header(code: str) -> str:
    """Strip bare leading language-tag lines (e.g., ``python\\nimport ...``)."""
    lines = code.splitlines()
    while lines and re.fullmatch(r"\s*(?:python3?|py)\s*", lines[0], flags=re.I):
        lines.pop(0)
    return "\n".join(lines).strip("\n")


def _looks_like_code(block: str) -> bool:
    stripped = _strip_lang_header(block).strip()
    if not stripped:
        return False
    return bool(re.search(r"\b(?:def|import|from|class|return)\b|[=()\[\]]", stripped))


def _extract_python_code(raw: str, entry_point: str = "task_func") -> str:
    """Extract Python code from fenced markdown blocks or raw model text."""
    text = str(raw or "")
    if not text.strip():
        return ""
    # Strip inline <think>...</think> blocks if emitted by a reasoning model.
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I).strip()
    if not text:
        return ""

    # 1. Closed markdown fences (prefer Python blocks defining entry_point, else last code-like Python block).
    blocks = re.findall(r"```([\w+#-]*)[^\n]*\r?\n(.*?)```", text, flags=re.S)
    if blocks:
        py_blocks = [
            _strip_lang_header(b)
            for lang, b in blocks
            if lang.lower() in ("python", "py", "python3") and _looks_like_code(b)
        ]
        all_blocks = [_strip_lang_header(b) for _, b in blocks if _looks_like_code(b)]
        def_pat = re.compile(rf"\bdef\s+{re.escape(entry_point)}\b")
        for pool in (py_blocks, all_blocks):
            with_ep = [b for b in pool if def_pat.search(b)]
            if with_ep:
                return with_ep[-1]
        if py_blocks:
            return py_blocks[-1]
        if all_blocks:
            return all_blocks[-1]

    # 2. Unclosed leading fence (e.g., ```python\n... without closing ```).
    if not blocks:
        unclosed = re.search(r"```(?:python|py|python3)?[^\n]*\r?\n(.+)$", text, flags=re.S | re.I)
        if unclosed and _looks_like_code(unclosed.group(1)):
            return _strip_lang_header(unclosed.group(1))

    # 3. Raw Python code without fences (stripping bare leading language-tag lines like "python\n").
    cleaned = _strip_lang_header(text)
    if cleaned and _parses(cleaned):
        return cleaned

    # 4. Prose followed by raw Python code starting at import/from/def.
    lines = cleaned.splitlines()
    for idx, line in enumerate(lines):
        if re.match(r"^(?:import\s+|from\s+\S+\s+import\s+|def\s+" + re.escape(entry_point) + r"\b)", line):
            candidate = "\n".join(lines[idx:]).strip("\n")
            if _parses(candidate):
                return candidate
    return cleaned


def grade(answer, reference, task):
    entry_point = str(reference.get("entry_point") or (task or {}).get("entry_point") or "task_func")
    code = _extract_python_code(str(answer or ""), entry_point=entry_point)
    test_src = str(reference.get("test") or reference.get("tests") or "")
    if not code.strip() or not test_src.strip():
        return {"passed": False, "score": 0.0, "detail": {"reason": "empty code or tests"}}

    full_code = code + "\n\n" + test_src + "\n"
    sub_timeout = 240

    with tempfile.TemporaryDirectory(prefix="bcb_work_") as work_dir, \
            tempfile.TemporaryDirectory(prefix="bcb_meta_") as meta_dir:
        meta = Path(meta_dir)
        code_path = meta / "candidate_and_tests.py"
        runner_path = meta / "runner.py"
        result_path = meta / "result.json"
        home_dir = meta / "home"
        tmp_dir = meta / "tmp"
        mpl_dir = meta / "mpl"
        cache_dir = meta / "cache"
        for d in (home_dir, tmp_dir, mpl_dir, cache_dir):
            d.mkdir(parents=True, exist_ok=True)

        code_path.write_text(full_code, encoding="utf-8")
        runner_path.write_text(_RUNNER_SOURCE, encoding="utf-8")

        env = {
            **os.environ,
            "HOME": str(home_dir),
            "TMPDIR": str(tmp_dir),
            "TEMP": str(tmp_dir),
            "TMP": str(tmp_dir),
            "MPLBACKEND": "Agg",
            "MPLCONFIGDIR": str(mpl_dir),
            "XDG_CACHE_HOME": str(cache_dir),
            "NLTK_DATA": os.environ.get("NLTK_DATA", "/usr/share/nltk_data"),
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
            "TF_CPP_MIN_LOG_LEVEL": "3",
            "TF_NUM_INTRAOP_THREADS": "1",
            "TF_NUM_INTEROP_THREADS": "1",
            "CUDA_VISIBLE_DEVICES": "-1",
            "PYTHONWARNINGS": "ignore",
        }
        try:
            done = subprocess.run(
                [sys.executable, str(runner_path), str(code_path), str(result_path), work_dir],
                cwd=work_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=sub_timeout,
            )
        except subprocess.TimeoutExpired:
            return {"passed": False, "score": 0.0, "detail": {"reason": "timeout", "timeout_s": sub_timeout}}

        if not result_path.is_file():
            return {
                "passed": False,
                "score": 0.0,
                "detail": {
                    "reason": "no_result_sentinel",
                    "returncode": done.returncode,
                    "stderr_tail": (done.stderr or "")[-400:],
                },
            }

        try:
            res = json.loads(result_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return {
                "passed": False,
                "score": 0.0,
                "detail": {"reason": f"malformed_result: {exc}"},
            }

        passed = bool(res.get("was_successful") and int(res.get("tests_run") or 0) > 0)
        return {
            "passed": passed,
            "score": 1.0 if passed else 0.0,
            "detail": {
                "tests_run": res.get("tests_run", 0),
                "failures": res.get("failures", 0),
                "errors": res.get("errors", 0),
                "skipped": res.get("skipped", 0),
                "extracted_len": len(code),
                "issues": res.get("issues", [])[:2],
            },
        }
