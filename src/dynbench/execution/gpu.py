"""Thread-safe multi-GPU slot allocation, CUDA arch detection, and hardware grade limiting.

Provides three orthogonal, alignment-safe primitives used by ``DockerRunner``,
``ContainerPool``, ``compose/runners.py``, ``PhiBenchTask``, and ``benchmarks/runner.py``:

1. ``GPUAllocator``: exclusive single-GPU (or N-GPU) checkout backed by a FIFO
   condition queue with preferred-GPU affinity for warm ``ContainerPool`` reuse.
   Auto-detects host NVIDIA GPUs via ``DYNBENCH_GPU_IDS`` or ``nvidia-smi``, and
   safely falls back to ``--gpus all`` (yielding ``None``) when only a single
   auto-detected GPU exists or GPUs cannot be enumerated. Guaranteed ``finally``
   release on timeout or exception.
2. ``detect_cuda_arch_list``: auto-detects host CUDA compute capability (e.g.
   ``"8.9"`` on RTX 4090) via ``DYNBENCH_CUDA_ARCH_LIST`` or ``nvidia-smi`` so
   ``TORCH_CUDA_ARCH_LIST`` can be injected into GPU containers to prevent
   multi-arch ``nvcc`` compile bloat.
3. ``GradeLimiter``: thread-reentrant bounded semaphore that caps concurrent
   hardware grading / execution (Docker, GPU, KVM) independently of LLM API
   concurrency (``--jobs`` vs ``--grade-jobs``) without nested-acquisition deadlocks.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from typing import Callable, Iterator, Mapping, Sequence

# Accept numeric indices ("0"), UUIDs ("GPU-..."), and MIG IDs ("MIG-...") starting
# with an alphanumeric character (never leading '-' flags) without spaces/quotes/commas.
_SAFE_GPU_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")
_SAFE_CUDA_ARCH = re.compile(
    r"^[0-9]+(?:\.[0-9]+)?(?:\+PTX)?(?:[;, ][0-9]+(?:\.[0-9]+)?(?:\+PTX)?)*$"
)


def _validate_gpu_id(gpu_id: str) -> str:
    cleaned = str(gpu_id).strip()
    if not cleaned or not _SAFE_GPU_ID.fullmatch(cleaned):
        raise ValueError(f"Invalid GPU device identifier: {gpu_id!r}")
    return cleaned


def _parse_gpu_id_list(raw: str) -> tuple[str, ...]:
    items: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[\s,]+", raw.strip()):
        if not part:
            continue
        gid = _validate_gpu_id(part)
        if gid not in seen:
            seen.add(gid)
            items.append(gid)
    return tuple(items)


def detect_gpu_ids(
    *,
    env: Mapping[str, str] | None = None,
    run: Callable | None = None,
) -> tuple[str, ...]:
    """Return ordered unique GPU device IDs from ``DYNBENCH_GPU_IDS`` or ``nvidia-smi``.

    Returns an empty tuple if no NVIDIA GPUs can be enumerated.
    """
    environ = os.environ if env is None else env
    raw_env = environ.get("DYNBENCH_GPU_IDS")
    if raw_env is not None and raw_env.strip():
        return _parse_gpu_id_list(raw_env)

    runner = run or subprocess.run
    if run is None and not shutil.which("nvidia-smi"):
        return ()
    try:
        proc = runner(
            ["nvidia-smi", "--query-gpu=index", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return ()
    ids: list[str] = []
    seen: set[str] = set()
    for line in proc.stdout.splitlines():
        token = line.strip()
        if not token:
            continue
        if not _SAFE_GPU_ID.fullmatch(token):
            continue
        if token not in seen:
            seen.add(token)
            ids.append(token)
    return tuple(ids)


_CUDA_ARCH_CACHE: tuple[bool, str | None] | None = None


def detect_cuda_arch_list(
    *,
    env: Mapping[str, str] | None = None,
    run: Callable | None = None,
) -> str | None:
    """Return a validated ``TORCH_CUDA_ARCH_LIST`` string (e.g. ``'8.9'``) or ``None``.

    Precedence:
    1. ``DYNBENCH_CUDA_ARCH_LIST`` environment variable (explicit DynBench override).
    2. ``TORCH_CUDA_ARCH_LIST`` environment variable (if set on host).
    3. ``nvidia-smi --query-gpu=compute_cap --format=csv,noheader`` unique capabilities.
    """
    global _CUDA_ARCH_CACHE
    environ = os.environ if env is None else env
    for var in ("DYNBENCH_CUDA_ARCH_LIST", "TORCH_CUDA_ARCH_LIST"):
        raw = environ.get(var)
        if raw is not None and raw.strip():
            cleaned = raw.strip()
            if not _SAFE_CUDA_ARCH.fullmatch(cleaned):
                raise ValueError(f"Invalid {var} value: {raw!r}")
            return cleaned

    if run is None and env is None and _CUDA_ARCH_CACHE is not None:
        return _CUDA_ARCH_CACHE[1]

    runner = run or subprocess.run
    if run is None and not shutil.which("nvidia-smi"):
        if env is None:
            _CUDA_ARCH_CACHE = (True, None)
        return None
    try:
        proc = runner(
            ["nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None
    caps: list[str] = []
    seen: set[str] = set()
    for line in proc.stdout.splitlines():
        token = line.strip()
        if not token or not _SAFE_CUDA_ARCH.fullmatch(token):
            continue
        if token not in seen:
            seen.add(token)
            caps.append(token)
    result = ";".join(caps) if caps else None
    if run is None and env is None:
        _CUDA_ARCH_CACHE = (True, result)
    return result


def gpu_docker_flags(gpu_device: str | None) -> list[str]:
    """Build Docker ``--gpus`` CLI flags for an exclusive device spec or ``all`` fallback.

    Uses Docker's CSV-quoted form ``'"device=<id>"'`` when a specific device (or
    comma-separated device list) is assigned, and ``'all'`` when ``gpu_device`` is ``None``.
    """
    if gpu_device is None:
        return ["--gpus", "all"]
    raw = str(gpu_device).strip()
    if not raw:
        return ["--gpus", "all"]
    parts: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        gid = _validate_gpu_id(part)
        if gid not in seen:
            seen.add(gid)
            parts.append(gid)
    return ["--gpus", f'"device={",".join(parts)}"']


class GPUAllocator:
    """Thread-safe exclusive GPU slot allocator with preferred-GPU affinity.

    Semantics:
    - If ``gpu_ids`` is explicitly provided (or ``DYNBENCH_GPU_IDS`` is set in ``env``),
      those exact GPU IDs are checked out exclusively (even if only 1 ID is pinned, so
      e.g. ``DYNBENCH_GPU_IDS=2`` pins containers to ``"device=2"``).
    - If auto-detected via ``nvidia-smi``:
      * 2+ GPUs: each GPU ID is checked out exclusively (``"device=<id>"``).
      * 1 GPU: serialized via a 1-slot lock (zero contention) and yields ``None``
        (safe fallback to ``--gpus all``).
      * 0 GPUs / non-enumerable: yields ``None`` (safe fallback to ``--gpus all``).
    """

    def __init__(
        self,
        gpu_ids: Sequence[str] | None = None,
        *,
        auto_detect: bool = True,
        env: Mapping[str, str] | None = None,
        run: Callable | None = None,
    ) -> None:
        environ = os.environ if env is None else env
        explicit = gpu_ids is not None or bool((environ.get("DYNBENCH_GPU_IDS") or "").strip())
        if gpu_ids is not None:
            parsed: list[str] = []
            seen: set[str] = set()
            for item in gpu_ids:
                gid = _validate_gpu_id(item)
                if gid not in seen:
                    seen.add(gid)
                    parsed.append(gid)
            detected = tuple(parsed)
        elif auto_detect:
            detected = detect_gpu_ids(env=environ, run=run)
        else:
            detected = ()

        self._explicit = explicit
        self.gpu_ids: tuple[str, ...] = detected
        # Exclusive pin mode: multi-GPU host OR explicit user/env GPU list.
        # Single auto-detected GPU still serializes via 1 slot, yielding None -> `--gpus all`.
        self._pin_devices: bool = bool(detected) and (explicit or len(detected) >= 2)
        self._serialize_single: bool = (not explicit) and len(detected) == 1
        self._cond = threading.Condition()
        self._available: deque[str] = deque(detected)
        self._in_use: set[str] = set()
        self._stats: dict[str, int] = {
            "acquired": 0,
            "released": 0,
            "fallback_all": 0,
            "peak_in_use": 0,
        }

    @property
    def count(self) -> int:
        return len(self.gpu_ids)

    @property
    def exclusive_enabled(self) -> bool:
        return self._pin_devices

    def stats(self) -> dict[str, int]:
        with self._cond:
            return {
                **self._stats,
                "total": len(self.gpu_ids),
                "in_use": len(self._in_use),
                "available": len(self._available),
            }

    def checkout(
        self,
        count: int = 1,
        *,
        preferred: Sequence[str] = (),
        timeout: float | None = None,
    ) -> tuple[str | None, tuple[str, ...]]:
        """Acquire ``count`` exclusive GPU slots.

        Returns ``(docker_device_str_or_None, held_slot_ids)``. Callers MUST pass
        ``held_slot_ids`` to ``release()`` in a ``finally`` block (or prefer ``acquire()``).
        """
        if type(count) is not int or count < 1:
            raise ValueError("GPU count must be an integer >= 1")
        if not self.gpu_ids or count > len(self.gpu_ids):
            with self._cond:
                self._stats["fallback_all"] += 1
            return None, ()

        preferred_set = tuple(preferred)
        deadline = None if timeout is None else (time.monotonic() + timeout)
        with self._cond:
            while len(self._available) < count:
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"Timed out waiting for {count} free GPU slot(s)")
                    self._cond.wait(timeout=remaining)
                else:
                    self._cond.wait()

            picked: list[str] = []
            # Prefer GPUs that already hold a warm idle container (when available).
            if preferred_set:
                for cand in preferred_set:
                    if len(picked) >= count:
                        break
                    if cand in self._available:
                        self._available.remove(cand)
                        picked.append(cand)
            while len(picked) < count:
                picked.append(self._available.popleft())

            for gid in picked:
                self._in_use.add(gid)
            self._stats["acquired"] += len(picked)
            if len(self._in_use) > self._stats["peak_in_use"]:
                self._stats["peak_in_use"] = len(self._in_use)
            if not self._pin_devices:
                self._stats["fallback_all"] += 1
                return None, tuple(picked)
            return ",".join(picked), tuple(picked)

    def release(self, held_slots: Sequence[str]) -> None:
        """Return previously checked-out GPU slots to the available pool."""
        if not held_slots:
            return
        with self._cond:
            released_any = False
            for gid in held_slots:
                if gid in self._in_use:
                    self._in_use.remove(gid)
                    self._available.append(gid)
                    self._stats["released"] += 1
                    released_any = True
            if released_any:
                self._cond.notify_all()

    @contextlib.contextmanager
    def acquire(
        self,
        count: int = 1,
        *,
        preferred: Sequence[str] = (),
        timeout: float | None = None,
    ) -> Iterator[str | None]:
        """Context manager that guarantees GPU slot release on error or timeout."""
        device, held = self.checkout(count=count, preferred=preferred, timeout=timeout)
        try:
            yield device
        finally:
            self.release(held)


class GradeLimiter:
    """Thread-reentrant bounded semaphore for hardware execution (Docker/GPU/KVM).

    Prevents deadlocks when an outer wrapper (e.g. ``compose/runners.py`` or
    ``benchmarks/runner.py``) and an inner executor (e.g. ``DockerRunner`` or
    ``ContainerPool``) both guard hardware execution with the same limiter.
    """

    def __init__(self, max_concurrent: int) -> None:
        if type(max_concurrent) is not int or max_concurrent < 1:
            raise ValueError("grade_jobs must be an integer >= 1")
        self.max_concurrent = max_concurrent
        self._sem = threading.BoundedSemaphore(max_concurrent)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._active = 0
        self._peak = 0
        self._acquired = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "max_concurrent": self.max_concurrent,
                "active": self._active,
                "peak": self._peak,
                "acquired": self._acquired,
            }

    @contextlib.contextmanager
    def acquire(self) -> Iterator[bool]:
        depth = getattr(self._local, "depth", 0)
        if depth > 0:
            self._local.depth = depth + 1
            try:
                yield False
            finally:
                self._local.depth = depth
            return
        self._sem.acquire()
        self._local.depth = 1
        with self._lock:
            self._active += 1
            self._acquired += 1
            if self._active > self._peak:
                self._peak = self._active
        try:
            yield True
        finally:
            self._local.depth = 0
            with self._lock:
                self._active -= 1
            self._sem.release()


_DEFAULT_ALLOCATOR_LOCK = threading.Lock()
_DEFAULT_ALLOCATOR: GPUAllocator | None = None
_DEFAULT_ALLOCATOR_ENV: str | None = None


def default_gpu_allocator() -> GPUAllocator:
    """Return the process-wide default ``GPUAllocator`` (refreshes if ``DYNBENCH_GPU_IDS`` changes)."""
    global _DEFAULT_ALLOCATOR, _DEFAULT_ALLOCATOR_ENV
    cur_env = os.environ.get("DYNBENCH_GPU_IDS")
    with _DEFAULT_ALLOCATOR_LOCK:
        if _DEFAULT_ALLOCATOR is None or _DEFAULT_ALLOCATOR_ENV != cur_env:
            _DEFAULT_ALLOCATOR = GPUAllocator()
            _DEFAULT_ALLOCATOR_ENV = cur_env
        return _DEFAULT_ALLOCATOR


def reset_default_gpu_allocator() -> None:
    """Reset the cached default allocator (intended for tests)."""
    global _DEFAULT_ALLOCATOR, _DEFAULT_ALLOCATOR_ENV
    with _DEFAULT_ALLOCATOR_LOCK:
        _DEFAULT_ALLOCATOR = None
        _DEFAULT_ALLOCATOR_ENV = None
