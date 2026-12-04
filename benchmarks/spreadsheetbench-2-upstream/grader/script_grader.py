"""script-grader/v1 runner for SpreadsheetBench-2 offline LibreOffice + openpyxl evaluation.

Matches DynBench's ``script-grader/v1`` contract (reads ``/input/task.json`` as root, pipes the
job to an unprivileged uid 52003 child, writes ``/output/result.json``), while allowing LibreOffice
headless UNO recalculation under ``--read-only --network none --tmpfs /tmp`` without artificial
1 MB file-size or low virtual-address-space rlimits (memory, CPU, PIDs, and wall-clock timeout
are enforced by Docker cgroups and ``SIGALRM``).
"""
from __future__ import annotations

import json
import os
import resource
import signal
import sys

UID = 52003


def child(read_fd: int, write_fd: int) -> None:
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    # Allow temporary recalculated .xlsx files up to 128 MB inside tmpfs /tmp.
    resource.setrlimit(resource.RLIMIT_FSIZE, (128 << 20, 128 << 20))
    os.environ["HOME"] = "/tmp/lo_home"
    os.environ["XDG_CONFIG_HOME"] = "/tmp/xdg_config"
    os.environ["XDG_CACHE_HOME"] = "/tmp/xdg_cache"
    os.environ["TMPDIR"] = "/tmp"
    os.environ["SSB_RECALC_IN_IMAGE"] = "1"
    for d in ("/tmp/lo_home", "/tmp/xdg_config", "/tmp/xdg_cache"):
        os.makedirs(d, exist_ok=True)

    with os.fdopen(read_fd, "r", encoding="utf-8") as stream:
        job = json.load(stream)

    out: dict = {"passed": None, "score": None, "detail": None, "error": None}
    try:
        scope = {"__name__": "scorer"}
        exec(compile(job["script"], "scorer.py", "exec"), scope)
        value = scope[job.get("function", "grade")](job["answer"], job["reference"], job["task"])
        if isinstance(value, bool):
            out.update(passed=value, score=1.0 if value else 0.0)
        elif isinstance(value, (int, float)):
            out.update(score=float(value), passed=float(value) >= 1.0)
        elif isinstance(value, dict):
            out.update(passed=value.get("passed"), score=value.get("score"), detail=value.get("detail"))
        else:
            out["error"] = f"scorer returned {type(value).__name__}"
    except Exception as error:
        out.update(passed=None, error=f"{type(error).__name__}: {str(error)[:400]}")

    with os.fdopen(write_fd, "w", encoding="utf-8") as stream:
        json.dump(out, stream)
    os._exit(0)


def main() -> None:
    with open("/input/task.json", "r", encoding="utf-8") as stream:
        job = json.load(stream)["payload"]
    timeout = int(job.get("timeout", 240))
    to_child, from_parent = os.pipe()
    from_child, to_parent = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(from_parent)
        os.close(from_child)
        child(to_child, to_parent)
    os.close(to_child)
    os.close(to_parent)
    with os.fdopen(from_parent, "w", encoding="utf-8") as stream:
        json.dump(job, stream)

    def _kill_child(*_):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    signal.signal(signal.SIGALRM, _kill_child)
    signal.alarm(timeout + 15)
    with os.fdopen(from_child, "r", encoding="utf-8") as stream:
        raw = stream.read()
    os.waitpid(pid, 0)
    try:
        result = json.loads(raw) if raw else {"passed": None, "error": "scorer produced no result (timeout or crash)"}
    except ValueError:
        result = {"passed": None, "error": "scorer result was not JSON"}
    os.makedirs("/output", exist_ok=True)
    with open("/output/result.json", "w", encoding="utf-8") as stream:
        json.dump({**result, "version": "script-grader/v1"}, stream)


if __name__ == "__main__":
    main()
