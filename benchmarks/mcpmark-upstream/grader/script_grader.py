"""script-grader/v1 runner for MCPMark offline filesystem and PostgreSQL verification.

Matches DynBench's ``script-grader/v1`` contract: reads ``/input/task.json`` as root, pipes the
job to an unprivileged uid 52003 child (``graderuser``), enforces wall-clock timeout via SIGALRM,
and writes ``/output/result.json``. Provisions an ephemeral workspace directory under
``/output/.pgwork`` (removed before exit) so large PostgreSQL databases (e.g. ``employees``)
restore cleanly even under ``--read-only --tmpfs /tmp:size=256m``.
"""
from __future__ import annotations

import json
import os
import resource
import shutil
import signal
import sys

UID = 52003
PGWORK_DIR = "/output/.pgwork"


def child(read_fd: int, write_fd: int) -> None:
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    resource.setrlimit(resource.RLIMIT_FSIZE, (1024 << 20, 1024 << 20))
    os.environ["HOME"] = "/tmp/grader_home"
    os.environ["TMPDIR"] = "/tmp"
    os.environ["MCPMARK_PGWORK"] = PGWORK_DIR
    os.makedirs("/tmp/grader_home", exist_ok=True)

    with os.fdopen(read_fd, "r", encoding="utf-8") as stream:
        job = json.load(stream)

    out: dict = {"passed": None, "score": None, "detail": None, "error": None}
    try:
        scope: dict = {"__name__": "scorer"}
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
    timeout = int(job.get("timeout", 180))
    os.makedirs("/output", exist_ok=True)
    shutil.rmtree(PGWORK_DIR, ignore_errors=True)
    os.makedirs(PGWORK_DIR, exist_ok=True)
    os.chmod(PGWORK_DIR, 0o777)

    to_child, from_parent = os.pipe()
    from_child, to_parent = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(from_parent)
        os.close(from_child)
        child(to_child, to_parent)
    os.close(to_child)
    os.close(to_parent)

    try:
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
    finally:
        shutil.rmtree(PGWORK_DIR, ignore_errors=True)

    try:
        result = json.loads(raw) if raw else {"passed": None, "error": "scorer produced no result (timeout or crash)"}
    except ValueError:
        result = {"passed": None, "error": "scorer result was not JSON"}
    with open("/output/result.json", "w", encoding="utf-8") as stream:
        json.dump({**result, "version": "script-grader/v1"}, stream)


if __name__ == "__main__":
    main()
