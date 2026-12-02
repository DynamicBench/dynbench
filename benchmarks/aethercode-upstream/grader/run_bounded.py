"""Run a command inside the caller's already-unprivileged UID with strict rlimits and wall-clock SIGKILL.

Invoked by aethercode_grader.py after dropping to CAND_UID or CHECKER_UID so timeout SIGKILL runs
under the same UID (never requiring CAP_KILL under Docker --cap-drop=ALL).
Exit codes:
  - 124: wall-clock timeout exceeded (child killed with SIGKILL)
  - 128 + sig: child terminated by signal `sig`
  - otherwise: exact child exit code
"""
from __future__ import annotations

import os
import resource
import signal
import subprocess
import sys


def main() -> int:
    # argv: run_bounded.py <cpu_s> <wall_s> <mem_mb> <fsize_mb> <nproc> -- <cmd...>
    cpu_s = int(sys.argv[1])
    wall_s = int(sys.argv[2])
    mem_mb = int(sys.argv[3])
    fsize_mb = int(sys.argv[4])
    nproc = int(sys.argv[5])
    sep = sys.argv.index("--")
    cmd = sys.argv[sep + 1 :]

    as_bytes = max(256, mem_mb + 128) << 20
    fsize_bytes = max(16, fsize_mb) << 20

    def _apply_child_limits() -> None:
        os.setsid()
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s + 1))
        try:
            resource.setrlimit(resource.RLIMIT_AS, (as_bytes, as_bytes))
        except (ValueError, OSError):
            pass
        resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_bytes, fsize_bytes))
        resource.setrlimit(resource.RLIMIT_NPROC, (nproc, nproc))

    proc = subprocess.Popen(cmd, preexec_fn=_apply_child_limits)
    try:
        rc = proc.wait(timeout=wall_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        proc.wait()
        return 124
    if rc < 0:
        return 128 + (-rc)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
