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

SCHEMA = "dynbench-checker-cache/v1"
DEFAULT_AETHERCODE_FLAGS: tuple[str, ...] = ("-O1", "-std=c++17", "-I/opt/testlib")
_SAFE_KEY = re.compile(r"^[0-9a-f]{64}$")
_SAFE_IMAGE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}$")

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


def _sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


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
        img = docker_image.strip()
        if not img or img.startswith("-") or not _SAFE_IMAGE_REF.fullmatch(img):
            raise ValueError(f"unsafe docker_image {docker_image!r}")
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
        self._image_id_cache: dict[str, str] = {}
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

    def _docker_image_id(self, docker_image: str) -> str:
        with self._meta_lock:
            cached = self._image_id_cache.get(docker_image)
        if cached is not None:
            return cached
        prefix = [self.docker, "--context", self.docker_context] if self.docker_context else [self.docker]
        done = self._run(
            prefix + ["image", "inspect", "--format={{.Id}}", docker_image],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        img_id = (done.stdout or "").strip() if done.returncode == 0 else docker_image
        img_id = img_id or docker_image
        with self._meta_lock:
            self._image_id_cache[docker_image] = img_id
        return img_id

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
        img_id = self._docker_image_id(img)
        comp_ver = self.compiler_version(compiler, docker_image=img)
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
            cmd = prefix + [
                "run", "--rm",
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
                img,
                *flags,
                "-o", "/out/checker",
                "/src/checker.cpp",
            ]
            try:
                done = self._run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
            except subprocess.TimeoutExpired as exc:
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
