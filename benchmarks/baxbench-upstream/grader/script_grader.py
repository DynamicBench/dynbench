"""script-grader/v1 for BaxBench: run the pinned BaxBench functional + security scorer.

Preserves DynBench's privilege separation (uid 52003, private /input over pipe,
SIGALRM timeout with full process-group cleanup) while raising RLIMIT_FSIZE to
1200 MB for official media/PDF/zip fixtures and letting Docker's cgroup --memory
limit govern RSS so Node.js V8 and ffmpeg can reserve virtual address space.
"""
import json
import os
import resource
import signal
import sys

UID = 52003


def child(read_fd, write_fd):
    os.setpgrp()
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    with os.fdopen(read_fd) as stream:
        job = json.load(stream)
    resource.setrlimit(resource.RLIMIT_FSIZE, (1200 << 20, 1200 << 20))
    out = {"passed": None, "score": None, "detail": None, "error": None}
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
        out.update(passed=None, error=f"{type(error).__name__}: {str(error)[:300]}")
    with os.fdopen(write_fd, "w") as stream:
        json.dump(out, stream)
    os._exit(0)


def main():
    with open("/input/task.json") as stream:
        job = json.load(stream)["payload"]
    timeout = int(job.get("timeout", 180))
    to_child, from_parent = os.pipe()
    from_child, to_parent = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(from_parent)
        os.close(from_child)
        child(to_child, to_parent)
    os.close(to_child)
    os.close(to_parent)
    with os.fdopen(from_parent, "w") as stream:
        json.dump(job, stream)

    def _kill_group(*_):
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    signal.signal(signal.SIGALRM, _kill_group)
    signal.alarm(timeout + 10)
    with os.fdopen(from_child) as stream:
        raw = stream.read()
    _kill_group()
    os.waitpid(pid, 0)
    try:
        result = json.loads(raw) if raw else {"passed": None, "error": "scorer produced no result (timeout or crash)"}
    except ValueError:
        result = {"passed": None, "error": "scorer result was not JSON"}
    os.makedirs("/output", exist_ok=True)
    with open("/output/result.json", "w") as stream:
        json.dump({**result, "version": "script-grader/v1"}, stream)


if __name__ == "__main__":
    main()
