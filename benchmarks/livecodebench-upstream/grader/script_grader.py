"""script-grader/v1 entrypoint for LiveCodeBench with 2-UID privilege separation.

Input  /input/task.json  {"payload": {"script": <python source>, "function": "grade", "answer": str,
                                      "reference": {...}, "task": {...}, "timeout": seconds}}
Output /output/result.json {"passed": bool | null, "score": float | null, "detail": {...}, "error": str | null}

The benchmark's SHA-256-pinned grader script runs in this root orchestrator process so:
- /input/task.json stays root-readable only (0600) and large test suites (up to ~120 MiB) are read
  directly without pipe serialization overhead;
- EVERY untrusted candidate execution is spawned by grader.py as unprivileged UID 52004 via
  /opt/run_bounded.py with strict CPU, memory, file-size, process, and wall-clock SIGKILL limits.
"""
from __future__ import annotations

import json
import os
import sys

if hasattr(sys, "set_int_max_str_digits"):
    sys.set_int_max_str_digits(50000)


def main() -> None:
    with open("/input/task.json", encoding="utf-8") as stream:
        job = json.load(stream)["payload"]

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
            out.update(
                passed=value.get("passed"),
                score=value.get("score"),
                detail=value.get("detail"),
                error=value.get("error"),
            )
        else:
            out["error"] = f"scorer returned {type(value).__name__}"
    except Exception as error:
        out.update(passed=None, error=f"{type(error).__name__}: {str(error)[:300]}")

    os.makedirs("/output", exist_ok=True)
    with open("/output/result.json", "w", encoding="utf-8") as stream:
        json.dump({**out, "version": "script-grader/v1"}, stream)


if __name__ == "__main__":
    main()
