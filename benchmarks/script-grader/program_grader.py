"""program-grader/v1: run a candidate program against stdin/stdout tests (contest style).

Input  /input/task.json {"payload": {"code": str, "language": {"filename": "main.py", "compile": [...] | null,
                         "run": ["python3", "main.py"]}, "tests": [{"input": str, "output": str}, ...],
                         "time_limit": seconds per test, "memory_mb": int, "compare": "tokens" | "exact" | "float:<tol>"}}
Output /output/result.json {"passed": bool | null, "tests_run": n, "tests_passed": k, "first_failure": {...}}

``"tests": "command"`` instead runs the benchmark's own test suite: ``files`` ({path: content}: test files, fixtures)
are written next to the candidate, then ``command`` (e.g. ``["python", "-m", "unittest", "test_main"]``,
``["cargo", "test", "--offline"]``) runs as the candidate's uid; exit status 0 passes. As in the upstream harnesses
of these benchmarks, the tests run in the candidate's process space, so this mode trusts the test command to be the
judge, not the isolation between candidate and tests.

Threat model: the candidate is hostile. /input is readable by root only; the candidate is written to a scratch
directory in /tmp and compiled / run as uid 52004 with CPU, memory, process and file-size limits; the parent
(root) feeds stdin, reads stdout and compares. A compile error, a crash or a time-out is a failed test, not an error.
"""
import json
import os
import resource
import shutil
import subprocess
import tempfile

UID = 52004


def limits(cpu, memory_mb):
    def apply():
        os.setgroups([])
        os.setgid(UID)
        os.setuid(UID)
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
        resource.setrlimit(resource.RLIMIT_AS, (memory_mb << 20, memory_mb << 20))
        resource.setrlimit(resource.RLIMIT_FSIZE, (16 << 20, 16 << 20))
        resource.setrlimit(resource.RLIMIT_NPROC, (64, 64))
    return apply


CHECKER_UID = 52003


class CheckerSetupError(RuntimeError):
    """Raised when a benchmark-supplied special checker is invalid (grader_error, not candidate failure)."""


def validate_checker(checker_source):
    """Compile checker once upfront so broken checker scripts surface as grader_error instead of false failures."""
    try:
        code_obj = compile(checker_source, "checker.py", "exec")
    except SyntaxError as err:
        raise CheckerSetupError(f"checker syntax error: {err}") from None
    scope = {"__name__": "checker"}
    # Only verify syntax and symbol presence in an isolated child below; also check AST defines check.
    import ast
    tree = ast.parse(checker_source, filename="checker.py")
    if not any(isinstance(n, ast.FunctionDef) and n.name == "check" for n in tree.body):
        raise CheckerSetupError("checker script must define top-level def check(stdin_text, got, want)")
    return code_obj


def run_checker(checker_source, stdin_text, got, want, *, timeout=10, memory_mb=512):
    """Run a benchmark-pinned special-judge checker in an unprivileged child process with strict limits."""
    import signal
    to_child, from_parent = os.pipe()
    from_child, to_parent = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(from_parent)
        os.close(from_child)
        try:
            os.setgroups([])
            os.setgid(CHECKER_UID)
            os.setuid(CHECKER_UID)
        except PermissionError:
            pass  # local unit-test runs as non-root user
        resource.setrlimit(resource.RLIMIT_CPU, (timeout, timeout + 1))
        try:
            resource.setrlimit(resource.RLIMIT_AS, (memory_mb << 20, memory_mb << 20))
        except (ValueError, OSError):
            pass
        resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 20, 1 << 20))
        with os.fdopen(to_child) as stream:
            payload = json.load(stream)
        out = {"ok": False, "error": None}
        try:
            scope = {"__name__": "checker"}
            exec(compile(payload["src"], "checker.py", "exec"), scope)
            out["ok"] = bool(scope["check"](payload["stdin"], payload["got"], payload["want"]))
        except Exception as err:
            out["error"] = f"{type(err).__name__}: {str(err)[:200]}"
        with os.fdopen(to_parent, "w") as stream:
            json.dump(out, stream)
        os._exit(0)
    os.close(to_child)
    os.close(to_parent)
    with os.fdopen(from_parent, "w") as stream:
        json.dump({"src": checker_source, "stdin": stdin_text, "got": got, "want": want}, stream)
    prev = signal.signal(signal.SIGALRM, lambda *_: os.kill(pid, signal.SIGKILL))
    signal.alarm(timeout + 3)
    try:
        with os.fdopen(from_child) as stream:
            raw = stream.read()
        os.waitpid(pid, 0)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prev)
    if not raw:
        return False
    res = json.loads(raw)
    if res.get("error"):
        raise CheckerSetupError(res["error"])
    return bool(res.get("ok"))


def same(got, want, mode, *, stdin_text="", checker=None):
    if checker:
        return run_checker(checker, stdin_text, got, want)
    if mode == "exact":
        return got == want
    a, b = got.split(), want.split()
    if mode.startswith("float:"):
        tol = float(mode.split(":", 1)[1])
        if len(a) != len(b):
            return False
        for x, y in zip(a, b):
            if x == y:
                continue
            try:
                if abs(float(x) - float(y)) > tol * max(1.0, abs(float(y))):
                    return False
            except ValueError:
                return False
        return True
    return a == b


def main():
    with open("/input/task.json") as stream:
        job = json.load(stream)["payload"]
    lang, tests = job["language"], job["tests"]
    limit, memory, mode = int(job.get("time_limit", 10)), int(job.get("memory_mb", 1024)), job.get("compare", "tokens")
    checker = job.get("checker")
    if checker:
        try:
            validate_checker(checker)
        except CheckerSetupError as err:
            return finish({"passed": None, "error": str(err), "version": "program-grader/v1"}, tempfile.mkdtemp(prefix="cand-"))
    # No CAP_CHOWN in the container: a sticky world-writable scratch directory the candidate can build in.
    work = tempfile.mkdtemp(prefix="cand-")
    os.chmod(work, 0o1777)
    source = os.path.join(work, lang["filename"])
    with open(source, "w") as out:
        out.write(job["code"])
    os.chmod(source, 0o644)
    result = {"passed": False, "tests_run": 0, "tests_passed": 0, "first_failure": None, "version": "program-grader/v1"}
    if tests == "command":
        for path, content in (job.get("files") or {}).items():
            target = os.path.normpath(os.path.join(work, path))
            if not target.startswith(work + os.sep):
                raise ValueError(f"file {path} escapes the scratch directory")
            os.makedirs(os.path.dirname(target), mode=0o1777, exist_ok=True)
            with open(target, "w") as out:
                out.write(content)
            os.chmod(target, 0o644)
    if lang.get("compile"):
        try:
            done = subprocess.run(lang["compile"], cwd=work, capture_output=True, timeout=120,
                                  preexec_fn=limits(120, max(memory, 2048)))
            ok = done.returncode == 0
        except subprocess.TimeoutExpired:
            ok = False
        if not ok:
            result["first_failure"] = {"stage": "compile"}
            return finish(result, work)
    if tests == "command":
        result["tests_run"] = 1
        try:
            done = subprocess.run(job["command"], cwd=work, capture_output=True, timeout=limit + 5,
                                  preexec_fn=limits(limit, memory))
            code = done.returncode
        except subprocess.TimeoutExpired:
            code = "timeout"
        result["tests_passed"] = int(code == 0)
        result["passed"] = code == 0
        if code != 0:
            result["first_failure"] = {"stage": "tests", "exit": code}
        return finish(result, work)
    for index, test in enumerate(tests):
        result["tests_run"] += 1
        try:
            done = subprocess.run(lang["run"], cwd=work, input=test["input"].encode(), capture_output=True,
                                  timeout=limit + 2, preexec_fn=limits(limit, memory))
            got, code = done.stdout.decode("utf-8", "replace"), done.returncode
        except subprocess.TimeoutExpired:
            got, code = "", "timeout"
        try:
            matched = code == 0 and same(got, test["output"], mode, stdin_text=test["input"], checker=checker)
        except CheckerSetupError as err:
            result["passed"] = None
            result["error"] = str(err)
            return finish(result, work)
        if matched:
            result["tests_passed"] += 1
        else:
            result["first_failure"] = {"test": index, "exit": code}
            break
    result["passed"] = result["tests_passed"] == len(tests) and len(tests) > 0
    return finish(result, work)


def finish(result, work):
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs("/output", exist_ok=True)
    with open("/output/result.json", "w") as stream:
        json.dump(result, stream)


if __name__ == "__main__":
    main()
