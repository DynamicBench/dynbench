"""script-grader/v1: run a pinned scorer on one answer.

Input  /input/task.json  {"payload": {"script": <python source>, "function": "grade", "answer": str,
                                      "reference": {...}, "task": {...}, "timeout": seconds}}
Output /output/result.json {"passed": bool | null, "score": float | null, "detail": {...}, "error": str | null}

The scorer defines ``grade(answer, reference, task)`` returning a bool, a number in [0, 1] (score; passed when 1),
or a dict with ``passed`` / ``score`` / ``detail``. It runs in a child process as uid 52003 with CPU, memory and
file-size limits; /input stays readable by root only, so the child gets its inputs over a pipe. The answer is data:
nothing in it is executed by this runner.
"""
import json
import os
import resource
import sys

UID = 52003


def child(read_fd, write_fd):
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    env_limit = int(os.environ.get("GRADER_MEMORY", str(1 << 30)))
    with os.fdopen(read_fd) as stream:
        job = json.load(stream)
    req_mb = int(job.get("memory_mb") or 0)
    limit = max(env_limit, min(req_mb, 16384) << 20)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 20, 1 << 20))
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
    with open("/input/task.json") as stream:
        job = json.load(stream)["payload"]
    if job.get("mode") == "program":  # candidate code against stdin/stdout tests: program_grader.py
        sys.path.insert(0, "/opt")
        import program_grader
        return program_grader.main()
    if job.get("mode") == "render":  # office files as text for graders: office_render.py
        sys.path.insert(0, "/opt")
        import office_render
        return office_render.main()
    timeout = int(job.get("timeout", 60))
    to_child, from_parent = os.pipe()
    from_child, to_parent = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(from_parent)
        os.close(from_child)
        resource.setrlimit(resource.RLIMIT_CPU, (timeout, timeout))
        child(to_child, to_parent)
    os.close(to_child)
    os.close(to_parent)
    with os.fdopen(from_parent, "w") as stream:
        json.dump(job, stream)
    import signal
    signal.signal(signal.SIGALRM, lambda *_: os.kill(pid, signal.SIGKILL))
    signal.alarm(timeout + 5)
    with os.fdopen(from_child) as stream:
        raw = stream.read()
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
