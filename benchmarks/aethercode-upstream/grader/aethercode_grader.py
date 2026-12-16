"""program-grader/v1 for AetherCode: C++17 / Python execution with official C++ testlib.h special-judge support.

Input  /input/task.json {"payload": {"code": str, "language": {"filename": ..., "compile": [...] | null, "run": [...]},
                         "tests": [{"input": str, "output": str}, ...], "checker": str | null,
                         "time_limit": seconds per test, "memory_mb": int, "compare": "tokens" | "exact" | "float:<tol>"}}
Output /output/result.json {"passed": bool | null, "tests_run": n, "tests_passed": k, "first_failure": {...},
                            "error": str | null, "version": "program-grader/v1"}

Threat model: the candidate is hostile. /input is readable by root only; candidate code and testlib.h checkers are
launched via /opt/run_bounded.py under unprivileged UIDs (candidate uid 52004, checker uid 52003) with CPU, wall-clock,
virtual-memory, stack, file-size, and process limits. Because run_bounded.py runs under the target UID, wall-clock
SIGKILL succeeds cleanly without CAP_KILL under Docker --cap-drop=ALL.
"""
from __future__ import annotations

import json
import math
import os
import resource
import shutil
import subprocess
import sys
import tempfile

CAND_UID = 52004
CHECKER_UID = 52003
TESTLIB_INCLUDE = "/opt/testlib"
RUN_BOUNDED = "/opt/run_bounded.py"
MAX_CAND_OUT_BYTES = 64 << 20  # 64 MiB per-test stdout cap


class CheckerSetupError(RuntimeError):
    """Raised when a benchmark-supplied testlib.h checker fails to compile, times out, or exits with _fail/signal."""


def _drop_uid_and_stack(uid: int, stack_mb: int):
    stack_bytes = min(max(64, int(stack_mb)), 512) << 20

    def apply() -> None:
        try:
            _, hard_stack = resource.getrlimit(resource.RLIMIT_STACK)
            target = stack_bytes if hard_stack == resource.RLIM_INFINITY else min(stack_bytes, hard_stack)
            resource.setrlimit(resource.RLIMIT_STACK, (target, hard_stack))
        except (ValueError, OSError):
            pass
        os.setgroups([])
        os.setgid(uid)
        os.setuid(uid)

    return apply


def _run_as(
    uid: int,
    cmd: list[str],
    *,
    cwd: str,
    cpu_s: int,
    wall_s: int,
    memory_mb: int,
    fsize_mb: int = 64,
    nproc: int = 64,
    stdin=None,
    stdout=None,
    stderr=None,
    capture_output: bool = False,
) -> subprocess.CompletedProcess:
    wrapped = [
        sys.executable,
        RUN_BOUNDED,
        str(cpu_s),
        str(wall_s),
        str(memory_mb),
        str(fsize_mb),
        str(nproc),
        "--",
        *cmd,
    ]
    kwargs: dict = {
        "cwd": cwd,
        "preexec_fn": _drop_uid_and_stack(uid, memory_mb),
    }
    if capture_output:
        kwargs["capture_output"] = True
        kwargs["text"] = True
    else:
        kwargs["stdin"] = stdin
        kwargs["stdout"] = stdout
        kwargs["stderr"] = stderr
    return subprocess.run(wrapped, **kwargs)


def _compile_testlib_checker(checker_source: str, chk_dir: str) -> str:
    """Compile a C++ testlib.h special judge once per task as CHECKER_UID (uses precompiled -O1 headers)."""
    src_path = os.path.join(chk_dir, "checker.cpp")
    bin_path = os.path.join(chk_dir, "checker")
    with open(src_path, "w", encoding="utf-8") as handle:
        handle.write(checker_source)
    os.chmod(src_path, 0o644)
    cmd = ["g++", "-O1", "-std=c++17", f"-I{TESTLIB_INCLUDE}", "-o", bin_path, src_path]
    done = _run_as(
        CHECKER_UID,
        cmd,
        cwd=chk_dir,
        cpu_s=45,
        wall_s=90,
        memory_mb=2048,
        fsize_mb=64,
        nproc=64,
        capture_output=True,
    )
    if done.returncode == 124:
        raise CheckerSetupError("testlib checker compilation timed out")
    if done.returncode != 0:
        err = (done.stderr or done.stdout or "").strip()[-300:]
        raise CheckerSetupError(f"testlib checker compile error (rc={done.returncode}): {err}")
    return bin_path


def _run_testlib_checker(
    checker_bin: str,
    in_path: str,
    out_path: str,
    ans_path: str,
    chk_dir: str,
    *,
    memory_mb: int = 1024,
) -> tuple[bool, str | None]:
    """Run compiled testlib.h checker: 0=_ok, 1=_wa, 2=_pe, 3=_fail (grader_error), 7=_pc (partial)."""
    done = _run_as(
        CHECKER_UID,
        [checker_bin, in_path, out_path, ans_path],
        cwd=chk_dir,
        cpu_s=20,
        wall_s=45,
        memory_mb=max(1024, memory_mb),
        fsize_mb=64,
        nproc=32,
        capture_output=True,
    )
    if done.returncode == 0:
        return True, None
    if done.returncode == 124:
        raise CheckerSetupError("testlib checker timed out")
    if done.returncode == 3 or done.returncode >= 128:
        msg = (done.stderr or done.stdout or "").strip()[:200]
        raise CheckerSetupError(f"testlib checker internal error (exit {done.returncode}): {msg}")
    verdict = {1: "wa", 2: "pe", 7: "pc", 8: "dirt"}.get(done.returncode, f"checker_exit_{done.returncode}")
    return False, verdict


def _same_text(got: str, want: str, mode: str) -> bool:
    if mode == "exact":
        return got == want
    a, b = got.split(), want.split()
    if mode.startswith("float:") or mode.startswith("absfloat:"):
        abs_only = mode.startswith("absfloat:")
        tol = float(mode.split(":", 1)[1])
        if len(a) != len(b):
            return False
        for x, y in zip(a, b):
            if x == y:
                continue
            try:
                fx, fy = float(x), float(y)
                limit = tol if abs_only else tol * max(1.0, abs(fy))
                if not (math.isfinite(fx) and math.isfinite(fy) and abs(fx - fy) <= limit):
                    return False
            except ValueError:
                return False
        return True
    return a == b


def _finish(result: dict, *dirs: str) -> None:
    for d in dirs:
        if d:
            shutil.rmtree(d, ignore_errors=True)
    os.makedirs("/output", exist_ok=True)
    with open("/output/result.json", "w", encoding="utf-8") as stream:
        json.dump(result, stream)


def main() -> None:
    with open("/input/task.json", encoding="utf-8") as stream:
        job = json.load(stream)["payload"]
    lang = job["language"]
    tests = list(job.get("tests") or [])
    limit = max(1, int(job.get("time_limit", 5)))
    memory = max(64, int(job.get("memory_mb", 1024)))
    mode = str(job.get("compare", "tokens"))
    checker_src = (job.get("checker") or "").strip()
    code_src = job["code"]
    del job  # Release large JSON payload wrapper early for 0.6-1.4 GiB test suites.

    work = tempfile.mkdtemp(prefix="cand-")
    chk_dir = tempfile.mkdtemp(prefix="chk-")
    os.chmod(work, 0o1777)
    os.chmod(chk_dir, 0o1777)

    result: dict = {
        "passed": False,
        "tests_run": 0,
        "tests_passed": 0,
        "first_failure": None,
        "version": "program-grader/v1",
    }

    if not tests:
        result["passed"] = None
        result["error"] = "no test cases provided"
        return _finish(result, work, chk_dir)

    # Compile candidate first so syntax/compile errors fail immediately without paying checker compilation.
    source_path = os.path.join(work, lang["filename"])
    with open(source_path, "w", encoding="utf-8") as out:
        out.write(code_src)
    os.chmod(source_path, 0o644)

    if lang.get("compile"):
        done = _run_as(
            CAND_UID,
            lang["compile"],
            cwd=work,
            cpu_s=45,
            wall_s=90,
            memory_mb=max(memory, 2048),
            fsize_mb=64,
            nproc=64,
            capture_output=True,
        )
        if done.returncode != 0:
            result["first_failure"] = {"stage": "compile"}
            return _finish(result, work, chk_dir)

    checker_bin: str | None = None
    if checker_src:
        cached_checker = os.environ.get("DYNBENCH_CACHED_CHECKER")
        if (
            cached_checker
            and os.path.isfile(cached_checker)
            and os.access(cached_checker, os.X_OK)
            and not os.access(cached_checker, os.W_OK)
        ):
            checker_bin = cached_checker
        else:
            try:
                checker_bin = _compile_testlib_checker(checker_src, chk_dir)
            except CheckerSetupError as err:
                result["passed"] = None
                result["error"] = str(err)
                return _finish(result, work, chk_dir)

    wall_limit = max(limit + 3, limit * 2)
    total_tests = len(tests)
    for index in range(total_tests):
        test = tests[index]
        tests[index] = None  # Free processed test payload immediately.
        result["tests_run"] += 1
        in_path = os.path.join(chk_dir, f"in_{index}.txt")
        out_path = os.path.join(work, f"out_{index}.txt")
        ans_path = os.path.join(chk_dir, f"ans_{index}.txt")
        try:
            in_bytes = (test.get("input") or "").encode("utf-8")
            want_text = test.get("output") or ""
            fsize_mb = max(64, (len(want_text) // (1024 * 1024)) + 16)
            with open(in_path, "wb") as f_in:
                f_in.write(in_bytes)
            del in_bytes
            os.chmod(in_path, 0o644)

            with open(in_path, "rb") as f_in, open(out_path, "wb") as f_out:
                os.chmod(out_path, 0o666)
                done = _run_as(
                    CAND_UID,
                    lang["run"],
                    cwd=work,
                    cpu_s=limit,
                    wall_s=wall_limit,
                    memory_mb=memory,
                    fsize_mb=fsize_mb,
                    nproc=64,
                    stdin=f_in,
                    stdout=f_out,
                    stderr=subprocess.DEVNULL,
                )
            code: int | str = "timeout" if done.returncode == 124 else done.returncode

            if code != 0:
                result["first_failure"] = {"test": index, "exit": code}
                break

            if checker_bin is not None:
                with open(ans_path, "wb") as f_ans:
                    f_ans.write(want_text.encode("utf-8"))
                os.chmod(ans_path, 0o644)
                try:
                    matched, verdict = _run_testlib_checker(
                        checker_bin, in_path, out_path, ans_path, chk_dir, memory_mb=memory
                    )
                except CheckerSetupError as err:
                    result["passed"] = None
                    result["error"] = str(err)
                    return _finish(result, work, chk_dir)
            else:
                with open(out_path, "rb") as f_out:
                    got = f_out.read(max(MAX_CAND_OUT_BYTES, fsize_mb << 20)).decode("utf-8", "replace")
                matched = _same_text(got, want_text, mode)
                verdict = None if matched else "wa"

            if matched:
                result["tests_passed"] += 1
            else:
                result["first_failure"] = {"test": index, "exit": code, **({"verdict": verdict} if verdict else {})}
                break
        finally:
            for p in (in_path, out_path, ans_path):
                try:
                    os.unlink(p)
                except OSError:
                    pass

    result["passed"] = result["tests_passed"] == total_tests and total_tests > 0
    return _finish(result, work, chk_dir)


if __name__ == "__main__":
    main()
