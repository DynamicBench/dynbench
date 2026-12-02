"""Warm, thread-safe container worker pool for stateless Layer 04 container base execution.

Eliminates per-task ``docker run`` cold-start overhead (~400–800 ms per task) for stateless
script, code, and unit-test graders (``script-grader``, ``python-code-grader``, and
``LayeredImageSpec`` derivatives) while strictly preserving per-job isolation:

* **Offline-only & digest-pinned**: only ``network == "none"`` and digest-pinned ``ContainerBaseSpec``
  images are accepted; local containerd stores resolve bare ``sha256:<id>`` cleanly.
* **Exclusive checkout + ``--init``**: PID 1 is Docker's tiny init reaper; each warm container runs
  at most one job at a time.
* **Full ephemeral scrubbing (including dotfiles)**: ``find /input /output /tmp -mindepth 1 -delete``
  wipes hidden files before and after every job; ``/input`` is mounted ``mode=0700`` and
  ``/input/task.json`` is created under ``umask 077``.
* **Zero surviving-process contamination**: after each job exits, any surviving process other than
  init + ``sleep`` triggers immediate container eviction & destruction (``docker rm -f -v``) BEFORE
  reading output or returning to the pool.
* **Deterministic teardown**: registered with ``atexit`` and unregistered cleanly in ``close()``.
"""
from __future__ import annotations

import atexit
import json
import subprocess
import threading
import time
import uuid
from collections import defaultdict, deque
from typing import Any, Callable, Mapping

from ..core.layer_contracts import ContainerBaseSpec

RunnerFn = Callable[..., subprocess.CompletedProcess]

# Checks inside the container whether any process other than PID 1 (init), this python probe (and its
# docker-exec parent), and at most one root-owned `sleep infinity` child of PID 1 survived.
# Uses /proc/<pid>/status (Uid/PPid) and /proc/<pid>/cmdline so an unprivileged candidate cannot spoof /proc/<pid>/comm.
_STRAY_PROC_CHECK = (
    "import os, sys\n"
    "me = os.getpid(); ppid = os.getppid()\n"
    "keeper_seen = False\n"
    "for p in os.listdir('/proc'):\n"
    "  if not p.isdigit(): continue\n"
    "  pid = int(p)\n"
    "  if pid in (1, me, ppid): continue\n"
    "  try:\n"
    "    with open(f'/proc/{pid}/status', 'r', encoding='utf-8', errors='replace') as f:\n"
    "      st = f.read()\n"
    "    with open(f'/proc/{pid}/cmdline', 'rb') as f:\n"
    "      raw = f.read()\n"
    "  except OSError:\n"
    "    continue\n"
    "  uid = None; proc_ppid = None\n"
    "  for line in st.splitlines():\n"
    "    if line.startswith('Uid:'): uid = line.split()[1:]\n"
    "    elif line.startswith('PPid:'): proc_ppid = line.split()[1]\n"
    "  argv = [a.decode('utf-8', 'replace') for a in raw.split(b'\\x00') if a]\n"
    "  is_keeper = (\n"
    "    uid == ['0', '0', '0', '0']\n"
    "    and proc_ppid == '1'\n"
    "    and len(argv) == 2\n"
    "    and os.path.basename(argv[0]) == 'sleep'\n"
    "    and argv[1] == 'infinity'\n"
    "  )\n"
    "  if is_keeper and not keeper_seen:\n"
    "    keeper_seen = True\n"
    "    continue\n"
    "  sys.exit(1)\n"
    "sys.exit(0)\n"
)


class ContainerPool:
    """Thread-safe warm worker container pool implementing ``ContainerRuntime``."""

    def __init__(
        self,
        *,
        max_per_image: int = 4,
        docker: str = "docker",
        docker_context: str | None = None,
        run: RunnerFn = subprocess.run,
    ) -> None:
        if type(max_per_image) is not int or max_per_image < 1:
            raise ValueError("max_per_image must be an integer >= 1")
        self.max_per_image = max_per_image
        self.docker = docker
        self.docker_context = docker_context
        self._run = run
        self._lock = threading.Lock()
        self._idle: dict[tuple[Any, ...], deque[str]] = defaultdict(deque)
        self._live: set[str] = set()
        self._closed = False
        self._stats = {"launched": 0, "reused": 0, "evicted": 0, "jobs": 0}
        atexit.register(self.close)

    def _prefix(self) -> list[str]:
        return [self.docker, "--context", self.docker_context] if self.docker_context else [self.docker]

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {**self._stats, "live": len(self._live)}

    def _resolve_image_ref(self, image: str) -> str:
        """Use ``image`` directly when present, or fall back to its bare ``sha256:<id>`` on containerd stores."""
        if "@sha256:" not in image:
            return image
        bare = image.rsplit("@", 1)[1]
        for cand in (image, bare):
            try:
                done = self._run(self._prefix() + ["image", "inspect", "--format={{.Id}}", cand],
                                 check=False, capture_output=True, text=True, timeout=15)
                out = done.stdout.strip()
                if done.returncode == 0 and out and (cand != bare or out == bare):
                    return cand
            except (OSError, subprocess.SubprocessError):
                continue
        return image

    def _spawn(self, spec: ContainerBaseSpec) -> str:
        if spec.network != "none":
            raise ValueError(f"ContainerPool requires network='none', got {spec.network!r}")
        name = "dynbench-pool-" + uuid.uuid4().hex[:14]
        tmp_opts = (
            f"rw,exec,nosuid,size={spec.tmpfs_mb}m"
            if spec.tmp_exec
            else f"rw,noexec,nosuid,size={spec.tmpfs_mb}m"
        )
        image_ref = self._resolve_image_ref(spec.image)
        cmd = self._prefix() + [
            "run", "-d", "--init", "--name", name,
            "--network", "none",
            "--cpus", str(spec.cpus),
            "--memory", f"{spec.memory_mb}m",
            "--pids-limit", str(spec.pids_limit),
            "--cap-drop=ALL",
            "--security-opt", "no-new-privileges",
            "--tmpfs", f"/tmp:{tmp_opts}",
            "--tmpfs", "/input:rw,noexec,nosuid,mode=0700,size=64m",
            "--tmpfs", "/output:rw,noexec,nosuid,size=64m",
        ]
        if spec.read_only_root:
            cmd.append("--read-only")
        if spec.gpus:
            cmd += ["--gpus", "all"]
        for cap in spec.cap_add:
            cmd += ["--cap-add", cap]
        cmd += ["--entrypoint", "sleep", image_ref, "infinity"]
        try:
            done = self._run(cmd, check=False, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            self._destroy(name, evicted=False)
            raise RuntimeError(f"pool container spawn error: {exc}") from exc
        if done.returncode != 0:
            self._destroy(name, evicted=False)
            raise RuntimeError(f"pool container spawn failed: {(done.stderr or '').strip()[-400:]}")
        with self._lock:
            if self._closed:
                closed_race = True
            else:
                self._live.add(name)
                self._stats["launched"] += 1
                closed_race = False
        if closed_race:
            self._destroy(name, evicted=False)
            raise RuntimeError("ContainerPool closed during spawn")
        return name

    def _destroy(self, name: str, *, evicted: bool = False) -> None:
        with self._lock:
            self._live.discard(name)
            if evicted:
                self._stats["evicted"] += 1
        try:
            self._run(self._prefix() + ["rm", "-f", "-v", name], check=False, capture_output=True, text=True, timeout=30)
        except Exception:
            pass

    def _acquire(self, spec: ContainerBaseSpec) -> tuple[str, bool]:
        if spec.network != "none":
            raise ValueError(f"ContainerPool requires network='none', got {spec.network!r}")
        key = spec.pool_key
        with self._lock:
            if self._closed:
                raise RuntimeError("ContainerPool is closed")
            queue = self._idle.get(key)
            if queue:
                name = queue.popleft()
                self._stats["reused"] += 1
                return name, True
        return self._spawn(spec), False

    def _release(self, spec: ContainerBaseSpec, name: str, *, healthy: bool) -> None:
        if not healthy:
            self._destroy(name, evicted=True)
            return
        key = spec.pool_key
        with self._lock:
            if self._closed or len(self._idle[key]) >= self.max_per_image:
                destroy = True
            else:
                self._idle[key].append(name)
                destroy = False
        if destroy:
            self._destroy(name, evicted=False)

    def execute_stateless(
        self,
        spec: ContainerBaseSpec,
        payload: Mapping[str, Any],
        *,
        task_id: str,
        timeout: int,
        max_output_bytes: int = 2_000_000,
    ) -> dict[str, Any]:
        """Run one stateless grading payload inside a warm pooled container."""
        if type(max_output_bytes) is not int or max_output_bytes < 1:
            raise ValueError("max_output_bytes must be a positive integer")
        if type(timeout) is not int or timeout < 1:
            raise ValueError("timeout must be a positive integer")
        started = time.time()
        try:
            name, reused = self._acquire(spec)
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
            return {
                "status": "runtime_unavailable",
                "exit_code": None,
                "result": None,
                "stderr": str(exc)[:2000],
                "latency_s": round(time.time() - started, 3),
                "pool_reused": False,
            }

        with self._lock:
            self._stats["jobs"] += 1

        healthy = False
        status = "grader_error"
        exit_code: int | None = None
        result: dict[str, Any] | None = None
        stderr = ""
        task_doc = json.dumps({"task_id": task_id, "payload": dict(payload)}, sort_keys=True)
        prefix = self._prefix()

        try:
            # 1. Wipe all files including dotfiles and write root-only /input/task.json over stdin.
            try:
                prep = self._run(
                    prefix + [
                        "exec", "-i", name, "sh", "-c",
                        "find /input /output /tmp -mindepth 1 -delete && umask 077 && cat > /input/task.json",
                    ],
                    input=task_doc,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return {
                    "status": "runtime_unavailable",
                    "exit_code": None,
                    "result": None,
                    "stderr": str(exc)[:2000],
                    "latency_s": round(time.time() - started, 3),
                    "pool_reused": reused,
                }
            if prep.returncode != 0:
                return {
                    "status": "runtime_unavailable",
                    "exit_code": prep.returncode,
                    "result": None,
                    "stderr": (prep.stderr or "")[-2000:],
                    "latency_s": round(time.time() - started, 3),
                    "pool_reused": reused,
                }

            # 2. Execute grader entrypoint with hard timeout.
            try:
                exec_done = self._run(
                    prefix + ["exec", name, *spec.entrypoint],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired as exc:
                return {
                    "status": "environment_timeout_error",
                    "exit_code": None,
                    "result": None,
                    "stderr": str(exc)[:2000],
                    "latency_s": round(time.time() - started, 3),
                    "pool_reused": reused,
                }
            except (OSError, subprocess.SubprocessError) as exc:
                return {
                    "status": "runtime_unavailable",
                    "exit_code": None,
                    "result": None,
                    "stderr": str(exc)[:2000],
                    "latency_s": round(time.time() - started, 3),
                    "pool_reused": reused,
                }

            exit_code = exec_done.returncode
            stderr = (exec_done.stderr or "")[-4000:]
            if exit_code != 0:
                return {
                    "status": "grader_error",
                    "exit_code": exit_code,
                    "result": None,
                    "stderr": stderr,
                    "latency_s": round(time.time() - started, 3),
                    "pool_reused": reused,
                }

            # 3. Verify no stray background processes survived (prevents cross-job interference & TOCTOU).
            stray_clean = False
            try:
                proc_check = self._run(
                    prefix + ["exec", name, "python", "-c", _STRAY_PROC_CHECK],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                stray_clean = proc_check.returncode == 0
            except (OSError, subprocess.SubprocessError):
                stray_clean = False

            if not stray_clean:
                return {
                    "status": "protocol_error",
                    "exit_code": exit_code,
                    "result": None,
                    "stderr": (stderr + "\nstray background process detected after job exit").strip()[-4000:],
                    "latency_s": round(time.time() - started, 3),
                    "pool_reused": reused,
                }

            # 4. Symlink-safe bounded binary read of /output/result.json.
            try:
                read_done = self._run(
                    prefix + [
                        "exec", name, "sh", "-c",
                        f"test -f /output/result.json && test ! -L /output/result.json && head -c {max_output_bytes + 1} /output/result.json",
                    ],
                    check=False,
                    capture_output=True,
                    text=False,
                    timeout=15,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return {
                    "status": "protocol_error",
                    "exit_code": exit_code,
                    "result": None,
                    "stderr": str(exc)[:2000],
                    "latency_s": round(time.time() - started, 3),
                    "pool_reused": reused,
                }
            raw_out = read_done.stdout if isinstance(read_done.stdout, (bytes, bytearray)) else (read_done.stdout or "").encode("utf-8", "replace")
            if read_done.returncode != 0 or len(raw_out) > max_output_bytes:
                status = "protocol_error"
            else:
                try:
                    loaded = json.loads(raw_out.decode("utf-8"))
                    if isinstance(loaded, dict):
                        result = loaded
                        status = "completed"
                    else:
                        status = "protocol_error"
                except (UnicodeDecodeError, ValueError):
                    status = "protocol_error"

            # 5. Scrub all ephemeral files (including dotfiles) before returning container to idle queue.
            try:
                clean = self._run(
                    prefix + ["exec", name, "sh", "-c", "find /input /output /tmp -mindepth 1 -delete"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                healthy = clean.returncode == 0 and status == "completed"
            except (OSError, subprocess.SubprocessError):
                healthy = False

            return {
                "status": status,
                "exit_code": exit_code,
                "result": result,
                "stderr": stderr,
                "latency_s": round(time.time() - started, 3),
                "pool_reused": reused,
            }
        finally:
            self._release(spec, name, healthy=healthy)

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._lock:
            self._closed = True
            to_remove = list(self._live)
            self._idle.clear()
        for name in to_remove:
            self._destroy(name, evicted=False)

    def __enter__(self) -> "ContainerPool":
        return self

    def __exit__(self, *args) -> None:
        self.close()
