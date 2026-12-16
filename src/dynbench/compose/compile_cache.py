"""Deterministic, content-addressed, read-only C++/checker binary cache.

Eliminates redundant compilation of benchmark-supplied special-judge checkers (e.g. AetherCode's
281 C++ ``testlib.h`` checkers) across multi-model and multi-attempt sweeps while strictly
preserving zero-leak and anti-tamper isolation:

* **Content-addressed key**: ``sha256(source_sha256 + compiler_version + flags + target/deps)``.
  Any change to checker source, compiler version, optimization/include flags, or grader image ID
  produces a distinct key.
* **Atomic & race-free**: per-key in-process lock + cross-process ``fcntl.flock`` ensure concurrent
  workers compile each unique checker at most once; binaries are compiled into a private ``0700``
  staging dir, ``chmod 0555``, ``fsync``'d, and atomically published with ``os.replace``.
* **Tamper-proof read-only isolation**: compilation runs strictly on trusted benchmark checker
  source without candidate code present. When mounted into a grading container, only the single
  compiled binary is bind-mounted read-only (``:ro``), so candidate code never has write access
  to the binary or visibility into the cache directory.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Sequence

from ..core.io import file_digest as _sha256_file

from ..execution.gpu import gpu_docker_flags

SCHEMA = "dynbench-checker-cache/v1"
TRITON_SEED_SCHEMA = "dynbench-triton-driver-seed/v1"
DEFAULT_AETHERCODE_FLAGS: tuple[str, ...] = ("-O1", "-std=c++17", "-I/opt/testlib")
DEFAULT_TRITON_SEED_MOUNT = "/opt/triton_driver_seed"
_SAFE_KEY = re.compile(r"^[0-9a-f]{64}$")
_SAFE_IMAGE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}$")
_SAFE_TRITON_HASH_DIR = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_ALLOWED_TRITON_SEED_FILES = frozenset({"cuda_utils.so"})

RunnerFn = Callable[..., subprocess.CompletedProcess]


class CheckerCompileError(RuntimeError):
    """Raised when compiling a trusted benchmark checker fails or times out."""


@dataclass(frozen=True)
class CachedChecker:
    """Handle to a verified, read-only compiled checker binary."""

    cache_key: str
    binary_path: Path
    meta_path: Path
    source_sha256: str
    binary_sha256: str
    compiler_version: str
    flags: tuple[str, ...]
    cache_hit: bool
    compile_seconds: float

    def docker_ro_mount(self, container_path: str = "/opt/cached_checker/checker") -> tuple[str, str, str]:
        """Single-file read-only bind-mount tuple ``(host_path, container_path, 'ro')``."""
        if not container_path.startswith("/") or ".." in Path(container_path).parts:
            raise ValueError(f"unsafe container mount path {container_path!r}")
        return (str(self.binary_path), container_path, "ro")

    def docker_ro_volume_arg(self, container_path: str = "/opt/cached_checker/checker") -> list[str]:
        """Docker CLI ``-v <binary>:<container_path>:ro`` arguments."""
        host, target, mode = self.docker_ro_mount(container_path)
        return ["-v", f"{host}:{target}:{mode}"]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fsync_file(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def checker_cache_key(
    source: str | bytes,
    compiler_version: str,
    flags: Sequence[str],
    *,
    target: str | None = None,
    extra_deps: Mapping[str, str] | None = None,
) -> str:
    """Compute deterministic ``sha256(source + compiler_version + flags [+ target/deps])`` key."""
    src_bytes = source.encode("utf-8") if isinstance(source, str) else bytes(source)
    ver = str(compiler_version or "").strip()
    if not ver:
        raise ValueError("compiler_version must be non-empty")
    payload: dict = {
        "schema": SCHEMA,
        "source_sha256": _sha256_bytes(src_bytes),
        "compiler_version": ver,
        "flags": [str(f) for f in flags],
    }
    if target:
        payload["target"] = str(target)
    if extra_deps:
        payload["extra_deps"] = {str(k): str(v) for k, v in sorted(extra_deps.items())}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(canonical)


def _resolve_docker_image_ref(
    docker_image: str,
    *,
    docker: str = "docker",
    docker_context: str | None = None,
    run_fn: RunnerFn = subprocess.run,
) -> tuple[str, str]:
    """Resolve ``docker_image`` to ``(runnable_ref, image_id)``, handling locally built ``name@sha256:<id>`` pins."""
    img = docker_image.strip()
    if not img or img.startswith("-") or not _SAFE_IMAGE_REF.fullmatch(img):
        raise ValueError(f"unsafe docker_image {docker_image!r}")
    prefix = [docker, "--context", docker_context] if docker_context else [docker]
    done = run_fn(
        prefix + ["image", "inspect", "--format={{.Id}}", img],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if done.returncode == 0 and (done.stdout or "").strip():
        return img, done.stdout.strip()
    if "@sha256:" in img:
        bare = img.rsplit("@", 1)[1]
        fallback = run_fn(
            prefix + ["image", "inspect", "--format={{.Id}}", bare],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if fallback.returncode == 0 and (fallback.stdout or "").strip() == bare:
            return bare, bare
    return img, img


def probe_compiler_version(
    compiler: str = "g++",
    *,
    docker_image: str | None = None,
    docker: str = "docker",
    docker_context: str | None = None,
    run_fn: RunnerFn = subprocess.run,
    timeout: int = 30,
) -> str:
    """Return exact ``<compiler> --version`` output (on host or inside a pinned Docker image)."""
    if not compiler or compiler.startswith("-"):
        raise ValueError(f"unsafe compiler binary {compiler!r}")
    if docker_image is not None:
        img, _ = _resolve_docker_image_ref(
            docker_image, docker=docker, docker_context=docker_context, run_fn=run_fn,
        )
        prefix = [docker, "--context", docker_context] if docker_context else [docker]
        cmd = prefix + ["run", "--rm", "--network", "none", "--read-only", "--entrypoint", compiler, img, "--version"]
    else:
        cmd = [compiler, "--version"]
    done = run_fn(cmd, check=False, capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        err = (done.stderr or done.stdout or f"exit {done.returncode}").strip()[-300:]
        raise CheckerCompileError(f"failed to probe {compiler} --version: {err}")
    out = (done.stdout or done.stderr or "").strip()
    if not out:
        raise CheckerCompileError(f"empty output from {compiler} --version")
    return out


def default_checker_cache_dir(state_dir: Path | str) -> Path:
    """Standard gitignored location for cached compiled checker binaries."""
    return Path(state_dir) / "cache" / "checkers"


class CheckerCompileCache:
    """Atomic, thread-safe and process-safe content-addressed read-only checker binary cache."""

    def __init__(
        self,
        cache_dir: Path | str,
        *,
        verify_integrity: bool = True,
        run_fn: RunnerFn = subprocess.run,
        docker: str = "docker",
        docker_context: str | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.bins_dir = self.cache_dir / "bins"
        self.locks_dir = self.cache_dir / "locks"
        self.tmp_dir = self.cache_dir / "tmp"
        self.verify_integrity = bool(verify_integrity)
        self._run = run_fn
        self.docker = docker
        self.docker_context = docker_context

        self._meta_lock = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._version_cache: dict[tuple[str, str | None], str] = {}
        self._image_ref_cache: dict[str, tuple[str, str]] = {}
        self._stats = {"hits": 0, "misses": 0, "compiles": 0, "corrupt_recompiles": 0}

    def _ensure_dirs(self) -> None:
        self.bins_dir.mkdir(parents=True, exist_ok=True)
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.tmp_dir, 0o700)
        except OSError:
            pass

    def _thread_lock_for(self, key: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def _entry_paths(self, key: str) -> tuple[Path, Path, Path]:
        if not _SAFE_KEY.fullmatch(key):
            raise ValueError(f"invalid cache key {key!r}")
        shard = key[:2]
        bdir = self.bins_dir / shard
        ldir = self.locks_dir / shard
        return bdir / f"{key}.bin", bdir / f"{key}.meta.json", ldir / f"{key}.lock"

    def stats(self) -> dict[str, int]:
        with self._meta_lock:
            return dict(self._stats)

    def compiler_version(self, compiler: str = "g++", *, docker_image: str | None = None) -> str:
        cache_id = (compiler, docker_image)
        with self._meta_lock:
            cached = self._version_cache.get(cache_id)
        if cached is not None:
            return cached
        ver = probe_compiler_version(
            compiler,
            docker_image=docker_image,
            docker=self.docker,
            docker_context=self.docker_context,
            run_fn=self._run,
        )
        with self._meta_lock:
            self._version_cache[cache_id] = ver
        return ver

    def _resolve_image(self, docker_image: str) -> tuple[str, str]:
        with self._meta_lock:
            cached = self._image_ref_cache.get(docker_image)
        if cached is not None:
            return cached
        resolved = _resolve_docker_image_ref(
            docker_image,
            docker=self.docker,
            docker_context=self.docker_context,
            run_fn=self._run,
        )
        with self._meta_lock:
            self._image_ref_cache[docker_image] = resolved
        return resolved

    def _load_verified(self, key: str) -> tuple[CachedChecker | None, bool]:
        """Return ``(entry, corrupt_detected)`` for an existing cache entry."""
        bin_path, meta_path, _ = self._entry_paths(key)
        if not bin_path.exists() and not meta_path.exists():
            return None, False
        if not bin_path.exists() or not meta_path.exists():
            return None, True
        try:
            st = os.lstat(bin_path)
            if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
                return None, True
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict) or meta.get("cache_key") != key:
                return None, True
            expected_sha = str(meta.get("binary_sha256") or "")
            if not _SAFE_KEY.fullmatch(expected_sha):
                return None, True
            if self.verify_integrity:
                actual_sha = _sha256_file(bin_path)
                if actual_sha != expected_sha:
                    return None, True
            # Enforce read-only + executable mode (never writable).
            if st.st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
                try:
                    os.chmod(bin_path, 0o555)
                except OSError:
                    return None, True
            return (
                CachedChecker(
                    cache_key=key,
                    binary_path=bin_path,
                    meta_path=meta_path,
                    source_sha256=str(meta.get("source_sha256") or ""),
                    binary_sha256=expected_sha,
                    compiler_version=str(meta.get("compiler_version") or ""),
                    flags=tuple(str(f) for f in (meta.get("flags") or ())),
                    cache_hit=True,
                    compile_seconds=0.0,
                ),
                False,
            )
        except (OSError, ValueError, TypeError):
            return None, True

    def lookup(self, key: str) -> CachedChecker | None:
        """Look up a verified cached checker without compiling."""
        entry, _ = self._load_verified(key)
        return entry

    def get_or_compile(
        self,
        source: str | bytes,
        *,
        flags: Sequence[str] = ("-O1", "-std=c++17"),
        compiler: str = "g++",
        compiler_version: str | None = None,
        compile_fn: Callable[[Path, Path], None] | None = None,
        target: str | None = None,
        extra_deps: Mapping[str, str] | None = None,
        timeout: int = 90,
        source_filename: str = "checker.cpp",
    ) -> CachedChecker:
        """Return a verified cached checker binary, compiling atomically on cache miss.

        If ``compile_fn(src_path, out_bin_path)`` is supplied, it performs the compilation into
        ``out_bin_path``. Otherwise host ``[compiler, *flags, '-o', str(out_bin), str(src_path)]``
        is invoked via ``self._run``.
        """
        if (
            not isinstance(source_filename, str)
            or not source_filename
            or source_filename in (".", "..")
            or "/" in source_filename
            or "\\" in source_filename
            or "\x00" in source_filename
            or Path(source_filename).name != source_filename
        ):
            raise ValueError(f"source_filename must be a safe basename, got {source_filename!r}")
        src_bytes = source.encode("utf-8") if isinstance(source, str) else bytes(source)
        if not src_bytes.strip():
            raise ValueError("checker source must be non-empty")
        flag_tuple = tuple(str(f) for f in flags)
        eff_target = target or f"host:{platform.system().lower()}-{platform.machine().lower()}"
        eff_version = compiler_version or self.compiler_version(compiler)
        key = checker_cache_key(
            src_bytes,
            eff_version,
            flag_tuple,
            target=eff_target,
            extra_deps=extra_deps,
        )

        # Fast-path lock-free read check for warm hits.
        hit, corrupt = self._load_verified(key)
        if hit is not None:
            with self._meta_lock:
                self._stats["hits"] += 1
            return hit

        self._ensure_dirs()
        bin_path, meta_path, lock_path = self._entry_paths(key)
        bin_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.parent.mkdir(parents=True, exist_ok=True)

        tlock = self._thread_lock_for(key)
        with tlock:
            with open(lock_path, "a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    # Double-check after acquiring both thread and process locks.
                    hit2, corrupt2 = self._load_verified(key)
                    if hit2 is not None:
                        with self._meta_lock:
                            self._stats["hits"] += 1
                        return hit2

                    with self._meta_lock:
                        self._stats["misses"] += 1
                        if corrupt or corrupt2:
                            self._stats["corrupt_recompiles"] += 1

                    t0 = time.monotonic()
                    stage = Path(tempfile.mkdtemp(prefix=f"build-{key[:12]}-", dir=str(self.tmp_dir)))
                    try:
                        os.chmod(stage, 0o700)
                        src_path = stage / source_filename
                        src_path.write_bytes(src_bytes)
                        os.chmod(src_path, 0o444)
                        out_bin = stage / "checker.bin"
                        if compile_fn is not None:
                            compile_fn(src_path, out_bin)
                        else:
                            cmd = [compiler, *flag_tuple, "-o", str(out_bin), str(src_path)]
                            try:
                                done = self._run(
                                    cmd,
                                    check=False,
                                    capture_output=True,
                                    text=True,
                                    timeout=timeout,
                                    cwd=str(stage),
                                )
                            except subprocess.TimeoutExpired as exc:
                                raise CheckerCompileError(f"checker compilation timed out after {timeout}s") from exc
                            if done.returncode != 0:
                                err = (done.stderr or done.stdout or f"exit {done.returncode}").strip()[-400:]
                                raise CheckerCompileError(f"checker compile error (rc={done.returncode}): {err}")

                        if not out_bin.exists() or out_bin.is_symlink() or not out_bin.is_file():
                            raise CheckerCompileError("compiler did not produce a regular binary file")
                        if out_bin.stat().st_size == 0:
                            raise CheckerCompileError("compiler produced an empty binary")

                        compile_s = round(time.monotonic() - t0, 4)
                        binary_sha = _sha256_file(out_bin)
                        source_sha = _sha256_bytes(src_bytes)

                        # Publish binary atomically inside the target shard dir (same filesystem -> atomic rename).
                        staged_bin = bin_path.parent / f".{key}.{os.getpid()}.{threading.get_ident()}.bin.tmp"
                        staged_meta = meta_path.parent / f".{key}.{os.getpid()}.{threading.get_ident()}.meta.tmp"
                        try:
                            shutil.copyfile(out_bin, staged_bin)
                            os.chmod(staged_bin, 0o555)
                            _fsync_file(staged_bin)

                            meta_obj = {
                                "schema": SCHEMA,
                                "cache_key": key,
                                "source_sha256": source_sha,
                                "binary_sha256": binary_sha,
                                "compiler_version": eff_version,
                                "flags": list(flag_tuple),
                                "target": eff_target,
                                "extra_deps": dict(sorted(extra_deps.items())) if extra_deps else {},
                                "compile_seconds": compile_s,
                                "created_at": datetime.now(timezone.utc).isoformat(),
                            }
                            staged_meta.write_text(json.dumps(meta_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                            os.chmod(staged_meta, 0o444)
                            _fsync_file(staged_meta)

                            os.replace(staged_bin, bin_path)
                            os.replace(staged_meta, meta_path)
                            _fsync_dir(bin_path.parent)
                        finally:
                            for tmp_p in (staged_bin, staged_meta):
                                if tmp_p.exists():
                                    try:
                                        tmp_p.unlink()
                                    except OSError:
                                        pass
                    finally:
                        shutil.rmtree(stage, ignore_errors=True)

                    with self._meta_lock:
                        self._stats["compiles"] += 1

                    return CachedChecker(
                        cache_key=key,
                        binary_path=bin_path,
                        meta_path=meta_path,
                        source_sha256=source_sha,
                        binary_sha256=binary_sha,
                        compiler_version=eff_version,
                        flags=flag_tuple,
                        cache_hit=False,
                        compile_seconds=compile_s,
                    )
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def get_or_compile_in_docker(
        self,
        source: str | bytes,
        *,
        docker_image: str,
        flags: Sequence[str] = DEFAULT_AETHERCODE_FLAGS,
        compiler: str = "g++",
        extra_deps: Mapping[str, str] | None = None,
        timeout: int = 90,
        memory_mb: int = 2048,
        cpus: float = 2.0,
    ) -> CachedChecker:
        """Compile a trusted checker inside a pinned offline Docker image (zero candidate code present).

        Caches the resulting container-ABI ELF binary read-only (``0555``) on the host, keyed by
        ``sha256(source + container_g++_version + flags + image_id)``.
        """
        img = docker_image.strip()
        if not img or img.startswith("-") or not _SAFE_IMAGE_REF.fullmatch(img):
            raise ValueError(f"unsafe docker_image {docker_image!r}")
        run_img, img_id = self._resolve_image(img)
        comp_ver = self.compiler_version(compiler, docker_image=run_img)
        deps = {"docker_image_id": img_id, **(dict(extra_deps) if extra_deps else {})}

        def _compile_in_container(src_path: Path, out_bin: Path) -> None:
            in_dir = src_path.parent / "docker_in"
            out_dir = src_path.parent / "docker_out"
            in_dir.mkdir(mode=0o755)
            out_dir.mkdir(mode=0o777)
            os.chmod(out_dir, 0o777)
            in_src = in_dir / "checker.cpp"
            shutil.copyfile(src_path, in_src)
            os.chmod(in_src, 0o444)

            prefix = [self.docker, "--context", self.docker_context] if self.docker_context else [self.docker]
            cname = f"dynbench-chk-{os.getpid()}-{threading.get_ident()}-{int(time.monotonic() * 1000) % 100000}"
            cmd = prefix + [
                "run", "--rm", "--init",
                "--name", cname,
                "--network", "none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt", "no-new-privileges",
                "--cpus", str(cpus),
                "--memory", f"{int(memory_mb)}m",
                "--pids-limit", "64",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=512m",
                "-v", f"{in_dir}:/src:ro",
                "-v", f"{out_dir}:/out:rw",
                "--entrypoint", compiler,
                run_img,
                *flags,
                "-o", "/out/checker",
                "/src/checker.cpp",
            ]
            try:
                done = self._run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                try:
                    self._run(prefix + ["rm", "-f", "-v", cname], check=False, capture_output=True, text=True, timeout=30)
                except (OSError, subprocess.SubprocessError):
                    pass
                raise CheckerCompileError(f"docker checker compilation timed out after {timeout}s") from exc
            if done.returncode != 0:
                err = (done.stderr or done.stdout or f"exit {done.returncode}").strip()[-400:]
                raise CheckerCompileError(f"docker checker compile error (rc={done.returncode}): {err}")
            produced = out_dir / "checker"
            if not produced.is_file() or produced.is_symlink():
                raise CheckerCompileError("docker compiler did not produce /out/checker")
            shutil.copyfile(produced, out_bin)

        return self.get_or_compile(
            source,
            flags=flags,
            compiler=compiler,
            compiler_version=comp_ver,
            compile_fn=_compile_in_container,
            target=f"docker:{img_id}",
            extra_deps=deps,
            timeout=timeout,
        )


@dataclass(frozen=True)
class CachedTritonDriver:
    """Handle to a verified, read-only static Triton CUDA driver seed (``cuda_utils.so`` only)."""

    cache_key: str
    seed_dir: Path
    meta_path: Path
    files: dict[str, str]  # relative path -> sha256
    docker_image_id: str
    cuda_arch_list: str | None
    cache_hit: bool
    build_seconds: float

    def docker_ro_mount(self, container_path: str = DEFAULT_TRITON_SEED_MOUNT) -> tuple[str, str, str]:
        if not container_path.startswith("/") or ".." in Path(container_path).parts:
            raise ValueError(f"unsafe container mount path {container_path!r}")
        return (str(self.seed_dir), container_path, "ro")


def triton_driver_cache_key(
    docker_image_id: str,
    cuda_arch_list: str | None = None,
) -> str:
    """Compute deterministic cache key for Triton's static ``cuda_utils.so`` driver extension."""
    img_id = str(docker_image_id or "").strip()
    if not img_id:
        raise ValueError("docker_image_id must be non-empty")
    payload = {
        "schema": TRITON_SEED_SCHEMA,
        "docker_image_id": img_id,
        "cuda_arch_list": str(cuda_arch_list or "").strip(),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(canonical)


def default_triton_driver_cache_dir(state_dir: Path | str) -> Path:
    """Standard gitignored location for verified static Triton CUDA driver seeds."""
    return Path(state_dir) / "cache" / "triton-driver"


class TritonDriverCache:
    """Atomic, read-only cache for Triton's static ``cuda_utils.so`` runtime driver extension.

    Zero-leak security properties:
    * Built strictly offline (``--network none --read-only --cap-drop=ALL``) with **zero candidate
      code** present — only ``from triton.runtime.driver import driver; _ = driver.active.utils``.
    * Output allowlist: ONLY regular, non-symlink ``<hash>/cuda_utils.so`` files are accepted and
      SHA-256-verified on every hit.
    * Mounted read-only (``:ro``) at ``/opt/triton_driver_seed`` inside pooled containers; each job
      gets a fresh disposable copy inside ``/tmp/triton_cache`` which is wiped before and after
      every job so candidates never share state or gain write access to the seed.
    """

    def __init__(
        self,
        cache_dir: Path | str,
        *,
        verify_integrity: bool = True,
        run_fn: RunnerFn = subprocess.run,
        docker: str = "docker",
        docker_context: str | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.seeds_dir = self.cache_dir / "seeds"
        self.locks_dir = self.cache_dir / "locks"
        self.tmp_dir = self.cache_dir / "tmp"
        self.verify_integrity = bool(verify_integrity)
        self._run = run_fn
        self.docker = docker
        self.docker_context = docker_context

        self._meta_lock = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._image_ref_cache: dict[str, tuple[str, str]] = {}
        self._stats = {"hits": 0, "misses": 0, "builds": 0, "corrupt_rebuilds": 0}

    def stats(self) -> dict[str, int]:
        with self._meta_lock:
            return dict(self._stats)

    def _ensure_dirs(self) -> None:
        self.seeds_dir.mkdir(parents=True, exist_ok=True)
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.tmp_dir, 0o700)
        except OSError:
            pass

    def _thread_lock_for(self, key: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def _entry_paths(self, key: str) -> tuple[Path, Path, Path]:
        if not _SAFE_KEY.fullmatch(key):
            raise ValueError(f"invalid cache key {key!r}")
        shard = key[:2]
        sdir = self.seeds_dir / shard / key
        meta = self.seeds_dir / shard / f"{key}.meta.json"
        lock = self.locks_dir / shard / f"{key}.lock"
        return sdir, meta, lock

    def _resolve_image(self, docker_image: str) -> tuple[str, str]:
        with self._meta_lock:
            cached = self._image_ref_cache.get(docker_image)
        if cached is not None:
            return cached
        resolved = _resolve_docker_image_ref(
            docker_image,
            docker=self.docker,
            docker_context=self.docker_context,
            run_fn=self._run,
        )
        with self._meta_lock:
            self._image_ref_cache[docker_image] = resolved
        return resolved

    @staticmethod
    def _collect_allowlisted_files(root_dir: Path) -> dict[str, Path]:
        """Collect ONLY regular non-symlink ``<hash_dir>/cuda_utils.so`` files under ``root_dir``."""
        found: dict[str, Path] = {}
        if not root_dir.is_dir() or root_dir.is_symlink():
            return found
        for child in sorted(root_dir.iterdir()):
            if child.is_symlink() or not child.is_dir():
                continue
            if not _SAFE_TRITON_HASH_DIR.fullmatch(child.name):
                continue
            for item in sorted(child.iterdir()):
                if item.name not in _ALLOWED_TRITON_SEED_FILES:
                    continue
                if item.is_symlink() or not item.is_file():
                    continue
                if item.stat().st_size == 0:
                    continue
                rel = f"{child.name}/{item.name}"
                found[rel] = item
        return found

    def _load_verified(self, key: str) -> tuple[CachedTritonDriver | None, bool]:
        seed_dir, meta_path, _ = self._entry_paths(key)
        if not seed_dir.exists() and not meta_path.exists():
            return None, False
        if not seed_dir.is_dir() or seed_dir.is_symlink() or not meta_path.is_file() or meta_path.is_symlink():
            return None, True
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict) or meta.get("cache_key") != key:
                return None, True
            expected_files = meta.get("files")
            if not isinstance(expected_files, dict) or not expected_files:
                return None, True
            actual_map = self._collect_allowlisted_files(seed_dir)
            if set(actual_map.keys()) != set(expected_files.keys()):
                return None, True
            # Ensure no unexpected extra files exist inside seed_dir.
            total_regular = sum(1 for p in seed_dir.rglob("*") if p.is_file() or p.is_symlink())
            if total_regular != len(expected_files):
                return None, True
            for rel, exp_sha in expected_files.items():
                if not isinstance(exp_sha, str) or not _SAFE_KEY.fullmatch(exp_sha):
                    return None, True
                fpath = actual_map[rel]
                st = os.lstat(fpath)
                if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
                    return None, True
                if self.verify_integrity and _sha256_file(fpath) != exp_sha:
                    return None, True
                if st.st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
                    try:
                        os.chmod(fpath, 0o555)
                    except OSError:
                        return None, True
            return (
                CachedTritonDriver(
                    cache_key=key,
                    seed_dir=seed_dir,
                    meta_path=meta_path,
                    files={str(k): str(v) for k, v in expected_files.items()},
                    docker_image_id=str(meta.get("docker_image_id") or ""),
                    cuda_arch_list=meta.get("cuda_arch_list") or None,
                    cache_hit=True,
                    build_seconds=0.0,
                ),
                False,
            )
        except (OSError, ValueError, TypeError):
            return None, True

    def lookup(self, *, docker_image: str, cuda_arch_list: str | None = None) -> CachedTritonDriver | None:
        """Fast-path verified lookup without acquiring a GPU or spawning Docker."""
        img = docker_image.strip()
        if not img or img.startswith("-") or not _SAFE_IMAGE_REF.fullmatch(img):
            raise ValueError(f"unsafe docker_image {docker_image!r}")
        run_img, img_id = self._resolve_image(img)
        key = triton_driver_cache_key(img_id, cuda_arch_list=cuda_arch_list)
        hit, _ = self._load_verified(key)
        if hit is not None:
            with self._meta_lock:
                self._stats["hits"] += 1
        return hit

    def get_or_build(
        self,
        *,
        docker_image: str,
        cuda_arch_list: str | None = None,
        gpu_device: str | None = None,
        timeout: int = 60,
        memory_mb: int = 4096,
        cpus: float = 2.0,
    ) -> CachedTritonDriver:
        """Build or reuse the verified read-only static Triton ``cuda_utils.so`` driver seed."""
        img = docker_image.strip()
        if not img or img.startswith("-") or not _SAFE_IMAGE_REF.fullmatch(img):
            raise ValueError(f"unsafe docker_image {docker_image!r}")
        run_img, img_id = self._resolve_image(img)
        key = triton_driver_cache_key(img_id, cuda_arch_list=cuda_arch_list)

        hit, corrupt = self._load_verified(key)
        if hit is not None:
            with self._meta_lock:
                self._stats["hits"] += 1
            return hit

        self._ensure_dirs()
        seed_dir, meta_path, lock_path = self._entry_paths(key)
        seed_dir.parent.mkdir(parents=True, exist_ok=True)
        lock_path.parent.mkdir(parents=True, exist_ok=True)

        tlock = self._thread_lock_for(key)
        with tlock:
            with open(lock_path, "a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    hit2, corrupt2 = self._load_verified(key)
                    if hit2 is not None:
                        with self._meta_lock:
                            self._stats["hits"] += 1
                        return hit2

                    with self._meta_lock:
                        self._stats["misses"] += 1
                        if corrupt or corrupt2:
                            self._stats["corrupt_rebuilds"] += 1

                    t0 = time.monotonic()
                    stage = Path(tempfile.mkdtemp(prefix=f"triton-seed-{key[:12]}-", dir=str(self.tmp_dir)))
                    try:
                        os.chmod(stage, 0o700)
                        raw_out = stage / "raw_out"
                        raw_out.mkdir(mode=0o777)
                        os.chmod(raw_out, 0o777)

                        prefix = [self.docker, "--context", self.docker_context] if self.docker_context else [self.docker]
                        cname = f"dynbench-triton-{os.getpid()}-{threading.get_ident()}-{int(time.monotonic() * 1000) % 100000}"
                        cmd = prefix + [
                            "run", "--rm", "--init",
                            "--name", cname,
                            "--network", "none",
                            "--read-only",
                            "--cap-drop=ALL",
                            "--security-opt", "no-new-privileges",
                            "--cpus", str(cpus),
                            "--memory", f"{int(memory_mb)}m",
                            "--pids-limit", "64",
                            *gpu_docker_flags(gpu_device),
                            "--tmpfs", "/tmp:rw,exec,nosuid,size=512m",
                            "-u", "52003:52003",
                            "-v", f"{raw_out}:/seed_out:rw",
                            "-e", "TRITON_CACHE_DIR=/seed_out",
                        ]
                        if cuda_arch_list:
                            cmd += ["-e", f"TORCH_CUDA_ARCH_LIST={cuda_arch_list}"]
                        cmd += [
                            "--entrypoint", "python",
                            run_img,
                            "-c",
                            (
                                "import os\n"
                                "from triton.runtime.driver import driver\n"
                                "_ = driver.active.utils\n"
                                "for dp, _, fns in os.walk('/seed_out'):\n"
                                "    if dp != '/seed_out':\n"
                                "        os.chmod(dp, 0o777)\n"
                                "    for f in fns:\n"
                                "        os.chmod(os.path.join(dp, f), 0o666)\n"
                            ),
                        ]
                        try:
                            done = self._run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
                        except subprocess.TimeoutExpired as exc:
                            try:
                                self._run(prefix + ["rm", "-f", "-v", cname], check=False, capture_output=True, text=True, timeout=30)
                            except (OSError, subprocess.SubprocessError):
                                pass
                            raise CheckerCompileError(f"triton driver seed build timed out after {timeout}s") from exc
                        if done.returncode != 0:
                            err = (done.stderr or done.stdout or f"exit {done.returncode}").strip()[-300:]
                            raise CheckerCompileError(f"triton driver seed build failed (rc={done.returncode}): {err}")

                        allowlisted = self._collect_allowlisted_files(raw_out)
                        if not allowlisted:
                            raise CheckerCompileError("triton driver seed build did not produce cuda_utils.so")

                        build_s = round(time.monotonic() - t0, 4)
                        staged_dir = seed_dir.parent / f".{key}.{os.getpid()}.{threading.get_ident()}.seed.tmp"
                        staged_meta = meta_path.parent / f".{key}.{os.getpid()}.{threading.get_ident()}.meta.tmp"
                        old_dir = seed_dir.parent / f".{key}.{os.getpid()}.{threading.get_ident()}.old"
                        try:
                            staged_dir.mkdir(mode=0o755)
                            file_hashes: dict[str, str] = {}
                            parent_dirs: set[Path] = set()
                            for rel, src_file in sorted(allowlisted.items()):
                                dst_file = staged_dir / rel
                                dst_file.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                                shutil.copyfile(src_file, dst_file)
                                os.chmod(dst_file, 0o555)
                                _fsync_file(dst_file)
                                file_hashes[rel] = _sha256_file(dst_file)
                                if dst_file.parent != staged_dir:
                                    parent_dirs.add(dst_file.parent)
                            for pdir in sorted(parent_dirs, key=lambda p: len(p.parts), reverse=True):
                                os.chmod(pdir, 0o555)
                            os.chmod(staged_dir, 0o555)

                            meta_obj = {
                                "schema": TRITON_SEED_SCHEMA,
                                "cache_key": key,
                                "docker_image_id": img_id,
                                "cuda_arch_list": cuda_arch_list,
                                "files": file_hashes,
                                "build_seconds": build_s,
                                "created_at": datetime.now(timezone.utc).isoformat(),
                            }
                            staged_meta.write_text(json.dumps(meta_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                            os.chmod(staged_meta, 0o444)
                            _fsync_file(staged_meta)

                            if seed_dir.exists() or seed_dir.is_symlink():
                                if seed_dir.is_dir() and not seed_dir.is_symlink():
                                    for root_p, dirs_p, _ in os.walk(seed_dir):
                                        try:
                                            os.chmod(root_p, 0o755)
                                        except OSError:
                                            pass
                                        for dn in dirs_p:
                                            try:
                                                os.chmod(os.path.join(root_p, dn), 0o755)
                                            except OSError:
                                                pass
                                os.replace(seed_dir, old_dir)
                            os.replace(staged_dir, seed_dir)
                            os.replace(staged_meta, meta_path)
                            _fsync_dir(seed_dir.parent)
                        finally:
                            for p in (staged_meta,):
                                if p.exists():
                                    try:
                                        p.unlink()
                                    except OSError:
                                        pass
                            for d in (staged_dir, old_dir):
                                if d.exists() or d.is_symlink():
                                    if d.is_dir() and not d.is_symlink():
                                        for root_p, dirs_p, _ in os.walk(d):
                                            try:
                                                os.chmod(root_p, 0o755)
                                            except OSError:
                                                pass
                                            for dn in dirs_p:
                                                try:
                                                    os.chmod(os.path.join(root_p, dn), 0o755)
                                                except OSError:
                                                    pass
                                        shutil.rmtree(d, ignore_errors=True)
                                    else:
                                        try:
                                            d.unlink()
                                        except OSError:
                                            pass
                    finally:
                        shutil.rmtree(stage, ignore_errors=True)

                    with self._meta_lock:
                        self._stats["builds"] += 1

                    return CachedTritonDriver(
                        cache_key=key,
                        seed_dir=seed_dir,
                        meta_path=meta_path,
                        files=file_hashes,
                        docker_image_id=img_id,
                        cuda_arch_list=cuda_arch_list,
                        cache_hit=False,
                        build_seconds=build_s,
                    )
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
