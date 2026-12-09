"""script-grader/v1: run a pinned scorer on one answer (KernelBench PyTorch variant).

Identical privilege-separated runner to ``benchmarks/script-grader/script_grader.py``
(drops to uid 52003, root-only /input, pipe IPC, CPU/AS/FSIZE rlimits), with configurable
``GRADER_FSIZE`` (default 128 MiB) so isolated PyTorch tensor IPC temp files do not hit 1 MiB.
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
    fsize_limit = int(os.environ.get("GRADER_FSIZE", str(128 << 20)))
    with os.fdopen(read_fd) as stream:
        job = json.load(stream)
    req_mb = int(job.get("memory_mb") or 0)
    limit = max(env_limit, min(req_mb, 16384) << 20)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_limit, fsize_limit))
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
            out.update(
                passed=value.get("passed"),
                score=value.get("score"),
                detail=value.get("detail"),
                error=value.get("error"),
            )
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
