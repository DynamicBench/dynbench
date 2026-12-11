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
import contextlib
import json
import os
import re
import subprocess
import threading
import time
import uuid
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Mapping, Sequence

from ..core.layer_contracts import ContainerBaseSpec
from .docker import validate_ro_mounts
from .gpu import (
    GPUAllocator,
    GradeLimiter,
    default_gpu_allocator,
    detect_cuda_arch_list,
    gpu_docker_flags,
)

_SAFE_ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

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


_SCRUB_EPHEMERAL_PY = (
    "import os, shutil, sys\n"
    "DIRS = ('/input', '/output', '/tmp')\n"
    "def _wipe_as_owner(uid, gid):\n"
    "  pid = os.fork()\n"
    "  if pid == 0:\n"
    "    try:\n"
    "      os.setgroups([])\n"
    "      os.setgid(gid)\n"
    "      os.setuid(uid)\n"
    "      for root in DIRS:\n"
    "        for dp, dns, _ in os.walk(root, topdown=True, followlinks=False):\n"
    "          for dn in dns:\n"
    "            sub = os.path.join(dp, dn)\n"
    "            try:\n"
    "              st = os.lstat(sub)\n"
    "              if st.st_uid == uid and not os.path.islink(sub):\n"
    "                os.chmod(sub, 0o700)\n"
    "            except OSError:\n"
    "              pass\n"
    "        for dp, dns, fns in os.walk(root, topdown=False, followlinks=False):\n"
    "          for fn in fns:\n"
    "            p = os.path.join(dp, fn)\n"
    "            try:\n"
    "              if os.lstat(p).st_uid == uid:\n"
    "                os.unlink(p)\n"
    "            except OSError:\n"
    "              pass\n"
    "          for dn in dns:\n"
    "            sub = os.path.join(dp, dn)\n"
    "            try:\n"
    "              st = os.lstat(sub)\n"
    "              if st.st_uid == uid:\n"
    "                if os.path.islink(sub): os.unlink(sub)\n"
    "                else: os.rmdir(sub)\n"
    "            except OSError:\n"
    "              pass\n"
    "    finally:\n"
    "      os._exit(0)\n"
    "  os.waitpid(pid, 0)\n"
    "owners = set()\n"
    "for root in DIRS:\n"
    "  for dp, dns, fns in os.walk(root, topdown=True, followlinks=False):\n"
    "    for name in dns + fns:\n"
    "      try:\n"
    "        st = os.lstat(os.path.join(dp, name))\n"
    "        if st.st_uid != 0:\n"
    "          owners.add((st.st_uid, st.st_gid))\n"
    "      except OSError:\n"
    "        pass\n"
    "for uid, gid in sorted(owners):\n"
    "  _wipe_as_owner(uid, gid)\n"
    "for root in DIRS:\n"
    "  for name in os.listdir(root):\n"
    "    p = os.path.join(root, name)\n"
    "    try:\n"
    "      if os.path.isdir(p) and not os.path.islink(p):\n"
    "        shutil.rmtree(p)\n"
    "      else:\n"
    "        os.unlink(p)\n"
    "    except OSError:\n"
    "      pass\n"
    "leftover = [os.path.join(r, n) for r in DIRS for n in os.listdir(r)]\n"
    "sys.exit(0 if not leftover else 1)\n"
)

# Fused single-exec post-job pipeline:
#   1) Verify no stray background processes survived (exit 10 before reading /output/result.json).
#   2) Symlink-safe bounded binary read of /output/result.json via O_NOFOLLOW (exit 11 on error/oversize).
#   3) Scrub all ephemeral files under /input, /output, /tmp (including dotfiles and non-root 0700 subdirs).
#   4) Write raw result bytes to stdout and exit 0 when clean, or 12 when scrub left files behind.
# Eliminates 2 docker exec round-trips + 1 Python interpreter cold start per stateless container job.
_POST_EXEC_VERIFY_READ_SCRUB_PY = (
    "import os, shutil, stat, sys\n"
    "max_bytes = int(sys.argv[1])\n"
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
    "  sys.exit(10)\n"
    "try:\n"
    "  flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)\n"
    "  fd = os.open('/output/result.json', flags)\n"
    "  try:\n"
    "    if not stat.S_ISREG(os.fstat(fd).st_mode):\n"
    "      sys.exit(11)\n"
    "    chunks = []\n"
    "    remaining = max_bytes + 1\n"
    "    while remaining > 0:\n"
    "      buf = os.read(fd, min(65536, remaining))\n"
    "      if not buf: break\n"
    "      chunks.append(buf)\n"
    "      remaining -= len(buf)\n"
    "    data = b''.join(chunks)\n"
    "  finally:\n"
    "    os.close(fd)\n"
    "except OSError:\n"
    "  sys.exit(11)\n"
    "if len(data) > max_bytes:\n"
    "  sys.exit(11)\n"
    "DIRS = ('/input', '/output', '/tmp')\n"
    "def _wipe_as_owner(uid, gid):\n"
    "  pid = os.fork()\n"
    "  if pid == 0:\n"
    "    try:\n"
    "      os.setgroups([])\n"
    "      os.setgid(gid)\n"
    "      os.setuid(uid)\n"
    "      for root in DIRS:\n"
    "        for dp, dns, _ in os.walk(root, topdown=True, followlinks=False):\n"
    "          for dn in dns:\n"
    "            sub = os.path.join(dp, dn)\n"
    "            try:\n"
    "              st = os.lstat(sub)\n"
    "              if st.st_uid == uid and not os.path.islink(sub):\n"
    "                os.chmod(sub, 0o700)\n"
    "            except OSError:\n"
    "              pass\n"
    "        for dp, dns, fns in os.walk(root, topdown=False, followlinks=False):\n"
    "          for fn in fns:\n"
    "            p = os.path.join(dp, fn)\n"
    "            try:\n"
    "              if os.lstat(p).st_uid == uid:\n"
    "                os.unlink(p)\n"
    "            except OSError:\n"
    "              pass\n"
    "          for dn in dns:\n"
    "            sub = os.path.join(dp, dn)\n"
    "            try:\n"
    "              st = os.lstat(sub)\n"
    "              if st.st_uid == uid:\n"
    "                if os.path.islink(sub): os.unlink(sub)\n"
    "                else: os.rmdir(sub)\n"
    "            except OSError:\n"
    "              pass\n"
    "    finally:\n"
    "      os._exit(0)\n"
    "  os.waitpid(pid, 0)\n"
    "owners = set()\n"
    "for root in DIRS:\n"
    "  for dp, dns, fns in os.walk(root, topdown=True, followlinks=False):\n"
    "    for name in dns + fns:\n"
    "      try:\n"
    "        st = os.lstat(os.path.join(dp, name))\n"
    "        if st.st_uid != 0:\n"
    "          owners.add((st.st_uid, st.st_gid))\n"
    "      except OSError:\n"
    "        pass\n"
    "for uid, gid in sorted(owners):\n"
    "  _wipe_as_owner(uid, gid)\n"
    "for root in DIRS:\n"
    "  for name in os.listdir(root):\n"
    "    p = os.path.join(root, name)\n"
    "    try:\n"
    "      if os.path.isdir(p) and not os.path.islink(p):\n"
    "        shutil.rmtree(p)\n"
    "      else:\n"
    "        os.unlink(p)\n"
    "    except OSError:\n"
    "      pass\n"
    "leftover = [os.path.join(r, n) for r in DIRS for n in os.listdir(r)]\n"
    "sys.stdout.buffer.write(data)\n"
    "sys.stdout.buffer.flush()\n"
    "sys.exit(0 if not leftover else 12)\n"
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
        gpu_allocator: GPUAllocator | None = None,
        grade_limiter: GradeLimiter | None = None,
    ) -> None:
        if type(max_per_image) is not int or max_per_image < 1:
            raise ValueError("max_per_image must be an integer >= 1")
        self.max_per_image = max_per_image
        self.docker = docker
        self.docker_context = docker_context
        self._run = run
        self._gpu_allocator = gpu_allocator
        self._grade_limiter = grade_limiter
        self._lock = threading.Lock()
        self._idle: dict[tuple[Any, ...], deque[str]] = defaultdict(deque)
        self._live: set[str] = set()
        self._entrypoints: dict[str, tuple[str, ...]] = {}
        self._resolved_images: dict[str, str] = {}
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
        with self._lock:
            cached = self._resolved_images.get(image)
        if cached is not None:
            return cached
        bare = image.rsplit("@", 1)[1]
        resolved = image
        for cand in (image, bare):
            try:
                done = self._run(self._prefix() + ["image", "inspect", "--format={{.Id}}", cand],
                                 check=False, capture_output=True, text=True, timeout=15)
                out = done.stdout.strip()
                if done.returncode == 0 and out and (cand != bare or out == bare):
                    resolved = cand
                    break
            except (OSError, subprocess.SubprocessError):
                continue
        with self._lock:
            self._resolved_images[image] = resolved
        return resolved

    def _resolve_entrypoint(self, spec: ContainerBaseSpec) -> tuple[str, ...]:
        """Resolve image's native ENTRYPOINT when ``spec`` uses the default script_grader path."""
        default_ep = ("python", "/opt/script_grader.py")
        if spec.entrypoint != default_ep:
            return spec.entrypoint
        with self._lock:
            cached = self._entrypoints.get(spec.image)
        if cached is not None:
            return cached
        resolved = spec.entrypoint
        try:
            image_ref = self._resolve_image_ref(spec.image)
            done = self._run(
                self._prefix() + ["image", "inspect", "--format={{json .Config.Entrypoint}}", image_ref],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            if done.returncode == 0 and (done.stdout or "").strip():
                parsed = json.loads(done.stdout.strip())
                if (
                    isinstance(parsed, list)
                    and parsed
                    and all(isinstance(x, str) and x for x in parsed)
                ):
                    resolved = tuple(parsed)
        except (OSError, subprocess.SubprocessError, ValueError):
            resolved = spec.entrypoint
        with self._lock:
            self._entrypoints[spec.image] = resolved
        return resolved

    def _preferred_gpus_for(
        self,
        spec: ContainerBaseSpec,
        norm_mounts: tuple[tuple[str, str], ...] = (),
    ) -> tuple[str, ...]:
        """Return GPU IDs that already have an idle warm container for ``spec``."""
        pkey = spec.pool_key
        with self._lock:
            out: list[str] = []
            for key, q in self._idle.items():
                if not q:
                    continue
                k, gid = key[0], key[1]
                key_mounts = key[2] if len(key) > 2 else ()
                if k == pkey and gid is not None and key_mounts == norm_mounts and gid not in out:
                    out.append(gid)
            return tuple(out)

    @staticmethod
    def _pool_slot_key(
        spec: ContainerBaseSpec,
        gpu_id: str | None,
        norm_mounts: tuple[tuple[str, str], ...],
    ) -> tuple[Any, ...]:
        return (spec.pool_key, gpu_id, norm_mounts) if norm_mounts else (spec.pool_key, gpu_id)

    def _spawn(
        self,
        spec: ContainerBaseSpec,
        *,
        gpu_id: str | None = None,
        cuda_arch_list: str | None = None,
        ro_mounts: tuple[tuple[str, str], ...] = (),
    ) -> str:
        if spec.network != "none":
            raise ValueError(f"ContainerPool requires network='none', got {spec.network!r}")
        name = "dynbench-pool-" + uuid.uuid4().hex[:14]
        tmp_opts = (
            f"rw,exec,nosuid,size={spec.tmpfs_mb}m"
            if (spec.tmp_exec or spec.gpus)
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
            cmd += gpu_docker_flags(gpu_id)
            if cuda_arch_list:
                cmd += ["-e", f"TORCH_CUDA_ARCH_LIST={cuda_arch_list}"]
        for cap in spec.cap_add:
            cmd += ["--cap-add", cap]
        for host_path, target_path in ro_mounts:
            cmd += ["-v", f"{host_path}:{target_path}:ro"]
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
        except (OSError, subprocess.SubprocessError):
            pass

    def _acquire(
        self,
        spec: ContainerBaseSpec,
        *,
        gpu_id: str | None = None,
        cuda_arch_list: str | None = None,
        ro_mounts: tuple[tuple[str, str], ...] = (),
    ) -> tuple[str, bool]:
        if spec.network != "none":
            raise ValueError(f"ContainerPool requires network='none', got {spec.network!r}")
        key = self._pool_slot_key(spec, gpu_id, ro_mounts)
        with self._lock:
            if self._closed:
                raise RuntimeError("ContainerPool is closed")
            queue = self._idle.get(key)
            if queue:
                name = queue.popleft()
                self._stats["reused"] += 1
                return name, True
        return self._spawn(spec, gpu_id=gpu_id, cuda_arch_list=cuda_arch_list, ro_mounts=ro_mounts), False

    def _release(
        self,
        spec: ContainerBaseSpec,
        name: str,
        *,
        healthy: bool,
        gpu_id: str | None = None,
        ro_mounts: tuple[tuple[str, str], ...] = (),
    ) -> None:
        if not healthy:
            self._destroy(name, evicted=True)
            return
        pkey = spec.pool_key
        key = self._pool_slot_key(spec, gpu_id, ro_mounts)
        with self._lock:
            total_for_spec = sum(len(q) for slot_key, q in self._idle.items() if slot_key[0] == pkey)
            per_gpu_full = gpu_id is not None and len(self._idle[key]) >= 1
            if self._closed or total_for_spec >= self.max_per_image or per_gpu_full:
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
        gpu_allocator: GPUAllocator | None = None,
        grade_limiter: GradeLimiter | None = None,
        extra_env: Mapping[str, str] | None = None,
        ro_mounts: Sequence[Sequence[str]] | None = None,
    ) -> dict[str, Any]:
        """Run one stateless grading payload inside a warm pooled container."""
        if type(max_output_bytes) is not int or max_output_bytes < 1:
            raise ValueError("max_output_bytes must be a positive integer")
        if type(timeout) is not int or timeout < 1:
            raise ValueError("timeout must be a positive integer")
        norm_mounts = validate_ro_mounts(ro_mounts)
        exec_env_flags: list[str] = []
        if extra_env:
            for k in sorted(extra_env):
                v = extra_env[k]
                if not _SAFE_ENV.fullmatch(k) or not isinstance(v, str):
                    raise ValueError(f"Invalid container exec environment entry: {k!r}")
                exec_env_flags += ["-e", f"{k}={v}"]

        started = time.time()
        with contextlib.ExitStack() as stack:
            limiter = grade_limiter or self._grade_limiter
            if limiter is not None:
                stack.enter_context(limiter.acquire())

            assigned_gpu: str | None = None
            cuda_arch: str | None = None
            if spec.gpus:
                alloc = gpu_allocator or self._gpu_allocator or default_gpu_allocator()
                preferred = self._preferred_gpus_for(spec, norm_mounts)
                assigned_gpu = stack.enter_context(alloc.acquire(preferred=preferred))
                cuda_arch = (extra_env or {}).get("TORCH_CUDA_ARCH_LIST") or detect_cuda_arch_list()

            try:
                name, reused = self._acquire(
                    spec, gpu_id=assigned_gpu, cuda_arch_list=cuda_arch, ro_mounts=norm_mounts,
                )
            except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
                return {
                    "status": "runtime_unavailable",
                    "exit_code": None,
                    "result": None,
                    "stderr": str(exc)[:2000],
                    "latency_s": round(time.time() - started, 3),
                    "pool_reused": False,
                    "gpu_id": assigned_gpu,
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
                #    If a verified read-only static Triton driver seed is mounted at /opt/triton_driver_seed,
                #    copy ONLY its static cuda_utils.so into the fresh per-job /tmp/triton_cache (wiped after job).
                has_triton_seed = any(target == "/opt/triton_driver_seed" for _, target in norm_mounts)
                prep_shell = (
                    "find /input /output /tmp -mindepth 1 -delete && "
                    "mkdir -p /tmp/triton_cache && cp -r /opt/triton_driver_seed/. /tmp/triton_cache/ && "
                    "chmod -R a+rwX /tmp/triton_cache && chmod 1777 /tmp/triton_cache && "
                    "umask 077 && cat > /input/task.json"
                    if has_triton_seed
                    else "find /input /output /tmp -mindepth 1 -delete && umask 077 && cat > /input/task.json"
                )
                try:
                    prep = self._run(
                        prefix + ["exec", "-i", name, "sh", "-c", prep_shell],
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
                        "gpu_id": assigned_gpu,
                    }
                if prep.returncode != 0:
                    return {
                        "status": "runtime_unavailable",
                        "exit_code": prep.returncode,
                        "result": None,
                        "stderr": (prep.stderr or "")[-2000:],
                        "latency_s": round(time.time() - started, 3),
                        "pool_reused": reused,
                        "gpu_id": assigned_gpu,
                    }

                # 2. Execute grader entrypoint with hard timeout.
                entrypoint = self._resolve_entrypoint(spec)
                try:
                    exec_done = self._run(
                        prefix + ["exec", *exec_env_flags, name, *entrypoint],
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
                        "gpu_id": assigned_gpu,
                    }
                except (OSError, subprocess.SubprocessError) as exc:
                    return {
                        "status": "runtime_unavailable",
                        "exit_code": None,
                        "result": None,
                        "stderr": str(exc)[:2000],
                        "latency_s": round(time.time() - started, 3),
                        "pool_reused": reused,
                        "gpu_id": assigned_gpu,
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
                        "gpu_id": assigned_gpu,
                    }

                # 3. Fused post-exec verification: stray-process check -> O_NOFOLLOW bounded read
                #    of /output/result.json -> full ephemeral scrub (/input, /output, /tmp) in a
                #    single docker exec (3 total execs per job instead of 5).
                py_bin = (
                    entrypoint[0]
                    if (entrypoint and os.path.basename(entrypoint[0]).startswith("python"))
                    else "python"
                )
                try:
                    post = self._run(
                        prefix + ["exec", name, py_bin, "-c", _POST_EXEC_VERIFY_READ_SCRUB_PY, str(max_output_bytes)],
                        check=False,
                        capture_output=True,
                        text=False,
                        timeout=25,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    return {
                        "status": "protocol_error",
                        "exit_code": exit_code,
                        "result": None,
                        "stderr": str(exc)[:2000],
                        "latency_s": round(time.time() - started, 3),
                        "pool_reused": reused,
                        "gpu_id": assigned_gpu,
                    }

                if post.returncode == 10:
                    return {
                        "status": "protocol_error",
                        "exit_code": exit_code,
                        "result": None,
                        "stderr": (stderr + "\nstray background process detected after job exit").strip()[-4000:],
                        "latency_s": round(time.time() - started, 3),
                        "pool_reused": reused,
                        "gpu_id": assigned_gpu,
                    }

                raw_out = (
                    post.stdout
                    if isinstance(post.stdout, (bytes, bytearray))
                    else (post.stdout or "").encode("utf-8", "replace")
                )
                if post.returncode not in (0, 12) or len(raw_out) > max_output_bytes:
                    status = "protocol_error"
                    healthy = False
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
                    healthy = post.returncode == 0 and status == "completed"

                return {
                    "status": status,
                    "exit_code": exit_code,
                    "result": result,
                    "stderr": stderr,
                    "latency_s": round(time.time() - started, 3),
                    "pool_reused": reused,
                    "gpu_id": assigned_gpu,
                }
            finally:
                self._release(spec, name, healthy=healthy, gpu_id=assigned_gpu, ro_mounts=norm_mounts)

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._lock:
            self._closed = True
            to_remove = list(self._live)
            self._idle.clear()
        if len(to_remove) > 1:
            with ThreadPoolExecutor(max_workers=min(8, len(to_remove))) as ex:
                list(ex.map(lambda n: self._destroy(n, evicted=False), to_remove))
        else:
            for name in to_remove:
                self._destroy(name, evicted=False)

    def __enter__(self) -> "ContainerPool":
        return self

    def __exit__(self, *args) -> None:
        self.close()
