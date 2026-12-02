"""script-grader/v1: run a pinned scorer on one answer for Control-Arena Bash tasks.

Input  /input/task.json  {"payload": {"script": <python source>, "function": "grade", "answer": str,
                                      "reference": {...}, "task": {...}, "timeout": seconds}}
Output /output/result.json {"passed": bool | null, "score": float | null, "detail": {...}, "error": str | null}

Drops privileges to uid 52003 in its own process group so /input stays root-readable only and any
subprocesses spawned by candidate bash scripts are terminated on timeout. Executable candidate
scripts run inside the anonymous ``/work`` volume while the root filesystem remains ``--read-only``
and ``--network none``.
"""
import json
import os
import resource
import signal

UID = 52003


def child(read_fd, write_fd):
    os.setsid()
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    os.environ["HOME"] = "/work"
    os.environ["TMPDIR"] = "/work"
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    with os.fdopen(read_fd) as stream:
        job = json.load(stream)
    resource.setrlimit(resource.RLIMIT_FSIZE, (64 << 20, 64 << 20))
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
    except Exception as error:  # the scorer failed: unscored, never a pass
        out.update(passed=None, error=f"{type(error).__name__}: {str(error)[:300]}")
    with os.fdopen(write_fd, "w") as stream:
        json.dump(out, stream)
    os._exit(0)


def main():
    os.makedirs("/work", exist_ok=True)
    try:
        os.chmod("/work", 0o1777)
    except OSError:
        pass
    with open("/input/task.json") as stream:
        job = json.load(stream)["payload"]
    timeout = int(job.get("timeout", 90))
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

    def _on_alarm(*_):
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(timeout + 5)
    with os.fdopen(from_child) as stream:
        raw = stream.read()
    signal.alarm(0)
    os.waitpid(pid, 0)
    try:
        result = json.loads(raw) if raw else {
            "passed": False,
            "score": 0.0,
            "detail": {"reason": "timeout_or_crash"},
            "error": None,
        }
    except ValueError:
        result = {"passed": None, "error": "scorer result was not JSON"}
    os.makedirs("/output", exist_ok=True)
    with open("/output/result.json", "w") as stream:
        json.dump({**result, "version": "script-grader/v1"}, stream)


if __name__ == "__main__":
    main()
