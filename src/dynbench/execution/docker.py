from __future__ import annotations

import contextlib
import errno
import json
import os
import posixpath
import re
import stat
import subprocess
import threading
import uuid
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence
from urllib.parse import urlsplit

from ..core.io import digest, write_text_atomic
from .gpu import (
    GPUAllocator,
    GradeLimiter,
    default_gpu_allocator,
    detect_cuda_arch_list,
    gpu_docker_flags,
)


# Repository may include a registry host:port (for example ``127.0.0.1:5000/x``).
_DIGEST_IMAGE = re.compile(r"^[A-Za-z0-9._/:-]+@sha256:[0-9a-f]{64}$")
_SAFE_ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_NETWORK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
SANDBOX_PLATFORMS = frozenset({"linux-sandbox", "macos-sandbox"})
_SAFE_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SAFE_CONTEXT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_ALLOWED_CAPS = frozenset({"SETUID", "SETGID", "DAC_READ_SEARCH"})
_RESERVED_MOUNT_ROOTS = frozenset({"/", "/input", "/output", "/tmp"})


def validate_ro_mounts(ro_mounts: Sequence[Sequence[str]] | None) -> tuple[tuple[str, str], ...]:
    """Validate and normalize read-only Docker bind mounts into ``((host_path, container_path), ...)``.

    Accepts 2-tuples ``(host, target)`` or 3-tuples ``(host, target, 'ro')`` (matching
    ``CachedChecker.docker_ro_mount()``). Strictly rejects non-``'ro'`` modes, path traversal,
    option-like host paths, colons/newlines/nulls, reserved mount roots, and duplicate targets.
    """
    if not ro_mounts:
        return ()
    out: list[tuple[str, str]] = []
    seen_targets: set[str] = set()
    for item in ro_mounts:
        if not isinstance(item, (tuple, list)) or len(item) not in (2, 3):
            raise ValueError(f"ro_mounts entries must be (host, target[, 'ro']), got {item!r}")
        if len(item) == 3 and item[2] != "ro":
            raise ValueError(f"Only read-only ('ro') mounts are permitted, got mode {item[2]!r}")
        host, target = item[0], item[1]
        if not isinstance(host, str) or not isinstance(target, str):
            raise ValueError(f"ro_mounts paths must be strings, got {item!r}")
        if (
            not host
            or host.startswith("-")
            or any(ch in host for ch in (":", "\x00", "\n", "\r"))
        ):
            raise ValueError(f"Unsafe read-only mount host path: {host!r}")
        if (
            not target.startswith("/")
            or ".." in Path(target).parts
            or any(ch in target for ch in (":", "\x00", "\n", "\r"))
        ):
            raise ValueError(f"Unsafe read-only mount container path: {target!r}")
        norm_target = posixpath.normpath("/" + target.lstrip("/"))
        if (
            norm_target in _RESERVED_MOUNT_ROOTS
            or norm_target.startswith("/input/")
            or norm_target.startswith("/output/")
            or norm_target.startswith("/tmp/")
        ):
            raise ValueError(f"Read-only mount collides with reserved container path: {target!r}")
        if norm_target in seen_targets:
            raise ValueError(f"Duplicate read-only container mount target: {norm_target!r}")
        seen_targets.add(norm_target)
        out.append((host, norm_target))
    return tuple(out)


@dataclass(frozen=True)
class HarnessSpec:
    """Versioned user-owned harness contract.

    The harness receives a JSON task at ``/input/task.json`` and must write a
    JSON result to ``/output/result.json``. It may also write JSONL trace events
    to ``/output/trace.jsonl`` and files below ``/output/artifacts``.
    """

    harness_id: str
    image: str
    command: tuple[str, ...]
    protocol_version: str = "harness/v1"
    environment: str = "linux-container"
    env_passthrough: tuple[str, ...] = ()
    network: str = "none"
    max_seconds: int = 300
    cpus: float = 1.0
    memory_mb: int = 2048
    pids_limit: int = 256
    read_only_root: bool = True
    max_output_bytes: int = 16 * 1024 * 1024
    max_trace_events: int = 10000
    result_mode: str = "file"
    network_proxy: str = ""
    network_name: str = "dynbench-egress"
    network_allowlist: tuple[str, ...] = ()
    docker_context: str | None = None
    # "bind" mounts host temp dirs; "copy" uses docker cp so a daemon running in
    # another VM (e.g. Docker Desktop) never needs access to the client's filesystem.
    transfer: str = "bind"
    # Narrow capability whitelist for graders that privilege-separate themselves.
    cap_add: tuple[str, ...] = ()
    # Make /input readable by container root only (needs DAC_READ_SEARCH), so a
    # process that drops to a non-root UID cannot read private references.
    private_input: bool = False
    # Allow executing files from /tmp (program graders and CUDA/Triton JIT compile and load shared objects there);
    # the default tmpfs is noexec. The candidate still runs as an unprivileged user with no network.
    tmp_exec: bool = False
    # Pass host NVIDIA GPUs into the container (--gpus all) when requested by CUDA kernel graders.
    gpus: bool = False
    # Optional /tmp tmpfs size override in MiB (defaults to 1024 when gpus=True, 512 when tmp_exec=True, else 256).
    tmpfs_mb: int | None = None

    def __post_init__(self) -> None:
        if not self.harness_id or not self.command or not _DIGEST_IMAGE.fullmatch(self.image):
            raise ValueError("Harness requires an immutable image digest and command")
        if self.environment not in {"linux-container", "windows-host", "macos-host"} | SANDBOX_PLATFORMS:
            raise ValueError("Unsupported execution environment")
        # gateway-only: the container joins network_name, an internal Docker network whose only
        # other member is the model gateway; it gets the gateway address and a temporary key per run.
        if self.network not in {"none", "model-api-only", "gateway-only", "allowlisted-tools"}:
            raise ValueError("Unsupported network policy")
        if self.network == "model-api-only":
            parsed_proxy = urlsplit(self.network_proxy)
            if parsed_proxy.scheme != "http" or not parsed_proxy.hostname or parsed_proxy.username or parsed_proxy.password or parsed_proxy.query or parsed_proxy.fragment:
                raise ValueError("model-api-only requires a credential-free HTTP proxy URL")
            if not self.network_allowlist:
                raise ValueError("model-api-only requires a nonempty domain allowlist")
        elif self.network_proxy or self.network_allowlist:
            raise ValueError("Network proxy/allowlist is only valid with model-api-only")
        if not _SAFE_NETWORK.fullmatch(self.network_name):
            raise ValueError("Invalid Docker network name")
        if self.result_mode not in {"file", "stdout-text", "stdout-json"}:
            raise ValueError("Unsupported harness result mode")
        if (self.max_seconds < 1 or self.cpus <= 0 or self.memory_mb < 64 or self.pids_limit < 1
                or self.max_output_bytes < 1024 or self.max_trace_events < 1):
            raise ValueError("Invalid resource limits")
        if self.tmpfs_mb is not None and (isinstance(self.tmpfs_mb, bool) or not isinstance(self.tmpfs_mb, int) or self.tmpfs_mb < 1):
            raise ValueError("Invalid tmpfs_mb resource limit")
        if any(not _SAFE_ENV.fullmatch(name) for name in self.env_passthrough):
            raise ValueError("Invalid environment variable name")
        if self.docker_context is not None and not _SAFE_CONTEXT.fullmatch(self.docker_context):
            raise ValueError("Invalid Docker context name")
        if self.transfer not in {"bind", "copy"}:
            raise ValueError("Unsupported task transfer mode")
        if any(cap not in _ALLOWED_CAPS for cap in self.cap_add) or len(set(self.cap_add)) != len(self.cap_add):
            raise ValueError("Capability not in the reviewed whitelist")
        if self.private_input and "DAC_READ_SEARCH" not in self.cap_add:
            raise ValueError("private_input requires DAC_READ_SEARCH")

    @classmethod
    def from_mapping(cls, data: Mapping) -> "HarnessSpec":
        """Build a spec from JSON config; list fields become tuples."""
        values = dict(data)
        for key in ("command", "env_passthrough", "network_allowlist", "cap_add"):
            if key in values:
                values[key] = tuple(values[key])
        return cls(**values)

    @property
    def manifest_digest(self) -> str:
        return self.image.rsplit("@", 1)[1]

    @property
    def protocol_hash(self) -> str:
        # New fields at their defaults stay out of the hash, so existing harnesses keep their protocol hashes.
        return digest({k: v for k, v in asdict(self).items() if not (k in ("tmp_exec", "gpus") and v is False)})


@dataclass(frozen=True)
class DockerTask:
    task_id: str
    payload: Mapping
    benchmark_id: str = "custom"
    source_revision: str = "unknown"


@dataclass(frozen=True)
class RunEvidence:
    status: str
    task_id: str
    harness_id: str
    protocol_hash: str
    image: str
    image_digest: str | None
    started_at: float
    duration_seconds: float
    exit_code: int | None
    result: dict | None = None
    trace: tuple[dict, ...] = ()
    artifacts: tuple[str, ...] = ()
    stderr: str = ""
    run_id: str | None = None
    image_id: str | None = None
    docker_context: str | None = None
    gpu_id: str | None = None


class DockerRunner:
    """Run a pinned harness with a narrow, auditable Docker surface."""

    platform = "linux-container"

    def __init__(
        self,
        docker: str = "docker",
        run: Callable | None = None,
        gpu_allocator: GPUAllocator | None = None,
        grade_limiter: GradeLimiter | None = None,
    ):
        self.docker = docker
        self._run = run or subprocess.run
        self._gpu_allocator = gpu_allocator
        self._grade_limiter = grade_limiter
        self._inspect_lock = threading.Lock()
        self._local_refs: dict[tuple[str | None, str], str] = {}
        self._inspect_cache: dict[tuple[str | None, str], tuple[str, str]] = {}

    @staticmethod
    def _read_regular_text(path: Path, max_bytes: int) -> tuple[bool, str | None]:
        """Safely read a regular file without following symlinks or blocking on FIFOs."""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                return False, None
            raise ValueError(f"unsafe output file {path.name}: {exc}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"non-regular output file {path.name}")
            if st.st_size > max_bytes:
                raise ValueError(f"{path.name} exceeds output limit")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"{path.name} exceeds output limit")
                chunks.append(chunk)
            return True, b"".join(chunks).decode("utf-8")
        finally:
            os.close(fd)

    @staticmethod
    def _prefix(docker: str, context: str | None = None) -> list[str]:
        return [docker, "--context", context] if context else [docker]

    def _inspect(self, image: str, context: str | None = None) -> str:
        """Return the requested manifest digest after proving the daemon holds it.

        With the containerd image store ``.Id`` is the manifest digest; with the
        classic store it is the config digest and the manifest digest appears in
        ``RepoDigests``. Either way the requested digest must be present.
        """
        return self._inspect_ids(image, context)[0]

    def resolved_ref(self, image: str, context: str | None = None) -> str:
        """Prove the daemon holds ``image`` and return the reference to start containers from."""
        self._inspect(image, context)
        return self.local_ref(image, context)

    def local_ref(self, image: str, context: str | None = None) -> str:
        """The reference to hand the daemon for ``image``, as found by the last inspect."""
        with self._inspect_lock:
            return self._local_refs.get((context, image), image)

    def _inspect_ids(self, image: str, context: str | None = None) -> tuple[str, str]:
        cache_key = (context, image)
        use_cache = self._run is subprocess.run and "@sha256:" in image
        if use_cache:
            with self._inspect_lock:
                cached = self._inspect_cache.get(cache_key)
                if cached is not None:
                    return cached
        completed = self._run(
            self._prefix(self.docker, context) + ["image", "inspect", "--format={{.Id}}", image],
            check=False, capture_output=True, text=True,
        )
        if completed.returncode != 0 and "@sha256:" in image:
            # A locally built image pinned by its ID has no registry name record; with the
            # containerd image store ``name@<id>`` does not resolve while the bare ID does.
            # The ID is the same immutable content hash, so falling back to it keeps the pin.
            bare = image.rsplit("@", 1)[1]
            fallback = self._run(
                self._prefix(self.docker, context) + ["image", "inspect", "--format={{.Id}}", bare],
                check=False, capture_output=True, text=True,
            )
            if fallback.returncode == 0 and fallback.stdout.strip() == bare:
                with self._inspect_lock:
                    self._local_refs[cache_key] = bare
                    if use_cache:
                        self._inspect_cache[cache_key] = (bare, bare)
                return bare, bare
        if completed.returncode != 0:
            raise subprocess.CalledProcessError(completed.returncode, completed.args, completed.stdout, completed.stderr)
        value = completed.stdout.strip()
        if not value.startswith("sha256:"):
            raise RuntimeError("Docker image has no immutable digest")
        requested = image.rsplit("@", 1)[1] if "@" in image else None
        if requested is None or value == requested:
            if use_cache:
                with self._inspect_lock:
                    self._inspect_cache[cache_key] = (value, value)
            return value, value
        repo = self._run(
            self._prefix(self.docker, context) + ["image", "inspect", "--format={{json .RepoDigests}}", image],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        try:
            digests = {item.rsplit("@", 1)[1] for item in json.loads(repo or "[]") if "@" in item}
        except (json.JSONDecodeError, AttributeError, TypeError):
            digests = set()
        if requested not in digests:
            raise RuntimeError("Daemon image does not carry the requested manifest digest")
        if use_cache:
            with self._inspect_lock:
                self._inspect_cache[cache_key] = (requested, value)
        return requested, value

    def check(self, context: str | None = None) -> dict:
        """Return daemon availability without starting a task or exposing env."""
        try:
            completed = self._run(self._prefix(self.docker, context) + [
                "info", "--format={{json .ServerVersion}}|{{json .Architecture}}|{{json .OSType}}|{{json .OperatingSystem}}|{{json .KernelVersion}}"],
                                  check=True, capture_output=True, text=True, timeout=10)
            fields = completed.stdout.strip().split("|")
            try:
                values = [json.loads(item) for item in fields]
            except json.JSONDecodeError:
                values = [completed.stdout.strip()]
            version = str(values[0]) if values and values[0] not in (None, "") else None
            keys = ("architecture", "os_type", "operating_system", "kernel_version")
            extra = dict(zip(keys, values[1:])) if len(values) == 5 else {}
            return {"ready": bool(version), "runtime": self.docker, "context": context,
                    "version": version or None, **extra}
        except (OSError, subprocess.SubprocessError):
            return {"ready": False, "runtime": self.docker, "context": context, "version": None,
                    "missing": ["Docker daemon is unavailable to the current user"]}

    def _options(
        self,
        spec: HarnessSpec,
        env_names: Sequence[str] = (),
        *,
        gpu_device: str | None = None,
        compile_env: Mapping[str, str] | None = None,
        ro_mounts: Sequence[Sequence[str]] | None = None,
    ) -> list[str]:
        network = "none" if spec.network == "none" else spec.network_name
        command = ["--init", "--network", network,
                   "--cap-drop=ALL", *[f"--cap-add={cap}" for cap in spec.cap_add],
                   "--security-opt=no-new-privileges",
                   "--cpus", str(spec.cpus), "--memory", f"{spec.memory_mb}m",
                   "--pids-limit", str(spec.pids_limit)]
        if spec.gpus:
            command += gpu_docker_flags(gpu_device)
        if spec.read_only_root:
            tmp_mb = spec.tmpfs_mb if spec.tmpfs_mb is not None else (2048 if spec.gpus else (512 if spec.tmp_exec else 256))
            tmp_exec_flag = "exec" if (spec.tmp_exec or spec.gpus) else "noexec"
            command += ["--read-only", "--tmpfs", f"/tmp:rw,{tmp_exec_flag},nosuid,size={tmp_mb}m"]
        elif spec.tmpfs_mb is not None:
            tmp_exec_flag = "exec" if (spec.tmp_exec or spec.gpus) else "noexec"
            command += ["--tmpfs", f"/tmp:rw,{tmp_exec_flag},nosuid,size={spec.tmpfs_mb}m"]
        explicit_env_names = set(env_names) | set(spec.env_passthrough)
        for name in spec.env_passthrough:
            if name in os.environ:
                command += ["-e", name]
        # Per-run values (a gateway URL and temporary key) go by name; the value sits in the
        # docker client's environment, never in its argv.
        for name in env_names:
            command += ["-e", name]
        if compile_env:
            for name in sorted(compile_env):
                if name in explicit_env_names:
                    continue
                val = compile_env[name]
                if not _SAFE_ENV.fullmatch(name) or not isinstance(val, str):
                    raise ValueError(f"Invalid compile environment entry: {name!r}")
                command += ["-e", f"{name}={val}"]
        for host_path, target_path in validate_ro_mounts(ro_mounts):
            command += ["-v", f"{host_path}:{target_path}:ro"]
        if spec.network == "model-api-only":
            command += ["--add-host", "host.docker.internal:host-gateway",
                        "-e", f"HTTP_PROXY={spec.network_proxy}",
                        "-e", f"HTTPS_PROXY={spec.network_proxy}",
                        "-e", f"ALL_PROXY={spec.network_proxy}",
                        "-e", "NO_PROXY=localhost,127.0.0.1"]
        return command

    def command(
        self,
        spec: HarnessSpec,
        input_dir: Path,
        output_dir: Path,
        name: str | None = None,
        env_names: Sequence[str] = (),
        *,
        gpu_device: str | None = None,
        compile_env: Mapping[str, str] | None = None,
        ro_mounts: Sequence[Sequence[str]] | None = None,
    ) -> list[str]:
        named = ["--name", name] if name else []
        return (self._prefix(self.docker, spec.docker_context) + ["run", "--rm"] + named
                + self._options(spec, env_names, gpu_device=gpu_device, compile_env=compile_env, ro_mounts=ro_mounts)
                + ["-v", f"{input_dir}:/input:ro", "-v", f"{output_dir}:/output:rw", self.local_ref(spec.image, spec.docker_context), *spec.command])

    def _cleanup(self, spec: HarnessSpec, container: str) -> None:
        """Kill and remove a container whose client timed out.

        Killing the ``docker run`` client does not stop the container; without
        this, a runaway submission keeps running (and loading the host) after
        its result has already been recorded as a timeout.
        """
        prefix = self._prefix(self.docker, spec.docker_context)
        for args in (["kill", container], ["rm", "-f", "-v", container]):
            try:
                self._run(prefix + args, check=False, capture_output=True, text=True, timeout=60)
            except (OSError, subprocess.SubprocessError):
                pass

    def create_command(
        self,
        spec: HarnessSpec,
        env_names: Sequence[str] = (),
        *,
        gpu_device: str | None = None,
        compile_env: Mapping[str, str] | None = None,
        ro_mounts: Sequence[Sequence[str]] | None = None,
    ) -> list[str]:
        # Anonymous volumes live on the daemon host; input is copied before start.
        return (self._prefix(self.docker, spec.docker_context) + ["create"]
                + self._options(spec, env_names, gpu_device=gpu_device, compile_env=compile_env, ro_mounts=ro_mounts)
                + ["--mount", "type=volume,dst=/input", "--mount", "type=volume,dst=/output",
                   self.local_ref(spec.image, spec.docker_context), *spec.command])

    def _execute_copy(
        self,
        spec: HarnessSpec,
        input_dir: Path,
        output_dir: Path,
        env: Mapping[str, str] | None = None,
        *,
        gpu_device: str | None = None,
        compile_env: Mapping[str, str] | None = None,
        ro_mounts: Sequence[Sequence[str]] | None = None,
    ):
        prefix = self._prefix(self.docker, spec.docker_context)
        extra = {"env": {**os.environ, **env}} if env else {}
        created = self._run(
            self.create_command(
                spec, sorted(env or ()), gpu_device=gpu_device, compile_env=compile_env, ro_mounts=ro_mounts,
            ),
            check=True, capture_output=True, text=True, timeout=120, **extra,
        )
        container = created.stdout.strip().splitlines()[-1]
        try:
            self._run(prefix + ["cp", f"{input_dir}/.", f"{container}:/input"], check=True,
                      capture_output=True, text=True, timeout=120)
            try:
                completed = self._run(prefix + ["start", "-a", container], check=False,
                                      capture_output=True, text=True, timeout=spec.max_seconds)
            except subprocess.TimeoutExpired:
                self._cleanup(spec, container)
                raise
            fetched = self._run(prefix + ["cp", f"{container}:/output/.", str(output_dir)], check=False,
                                capture_output=True, text=True, timeout=120)
            if fetched.returncode != 0 and completed.returncode == 0:
                return subprocess.CompletedProcess(completed.args, 125, completed.stdout,
                                                   completed.stderr + "\noutput copy failed")
            return completed
        finally:
            self._run(prefix + ["rm", "-f", "-v", container], check=False, capture_output=True, text=True, timeout=60)

    @staticmethod
    def _redact(value: str, spec: HarnessSpec, extra: Sequence[str] = ()) -> str:
        for secret in [os.environ.get(name) for name in spec.env_passthrough] + list(extra):
            if secret:
                value = value.replace(secret, "[REDACTED]")
        return value

    @classmethod
    def _scrub(cls, value, spec: HarnessSpec, extra: Sequence[str]):
        """Redact secrets anywhere in parsed harness output (keys and values)."""
        if isinstance(value, str):
            return cls._redact(value, spec, extra)
        if isinstance(value, dict):
            return {cls._scrub(k, spec, extra): cls._scrub(v, spec, extra) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(cls._scrub(v, spec, extra) for v in value)
        return value

    def run(
        self,
        spec: HarnessSpec,
        task: DockerTask,
        *,
        run_id: str | None = None,
        state_dir: Path | None = None,
        env: Mapping[str, str] | None = None,
        gpu_allocator: GPUAllocator | None = None,
        gpu_device: str | None = None,
        grade_limiter: GradeLimiter | None = None,
        compile_env: Mapping[str, str] | None = None,
        ro_mounts: Sequence[Sequence[str]] | None = None,
    ) -> RunEvidence:
        """Run one task. ``env`` holds per-run values such as a gateway URL and temporary key:
        passed to the container by name, kept out of the fingerprint and redacted from evidence."""
        if spec.environment in SANDBOX_PLATFORMS:
            raise ValueError("Route sandbox environments through BackendRegistry")
        env = dict(env or {})
        if any(not _SAFE_ENV.fullmatch(name) or not isinstance(value, str) for name, value in env.items()):
            raise ValueError("Invalid per-run environment")
        if env and spec.env_passthrough:
            raise ValueError("A run given gateway env must not also pass host credentials through")
        secrets = [value for value in env.values() if len(value) >= 8]
        has_secrets = bool(secrets) or any(bool(os.environ.get(name)) for name in spec.env_passthrough)
        norm_ro_mounts = validate_ro_mounts(ro_mounts)
        if spec.network == "allowlisted-tools":
            raise ValueError("allowlisted-tools needs a reviewed tool proxy and is not enabled")
        if spec.network == "model-api-only" and not spec.network_proxy:
            raise ValueError("model-api-only requires a configured proxy")
        if spec.network == "gateway-only" and (spec.env_passthrough or not env):
            raise ValueError("gateway-only runs get a gateway address and temporary key, never host credentials")
        if run_id is not None and not _SAFE_RUN_ID.fullmatch(run_id):
            raise ValueError("Invalid harness run ID")
        state_path = (state_dir / "harness-runs" / f"{run_id}.json") if run_id and state_dir else None
        fingerprint = digest({
            "task": asdict(task),
            "harness": asdict(spec),
            **({"env_names": sorted(env)} if env else {}),
            **({"compile_env": dict(sorted(compile_env.items()))} if compile_env else {}),
            **({"ro_mounts": list(norm_ro_mounts)} if norm_ro_mounts else {}),
        })
        if state_path and state_path.exists():
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            if saved.get("fingerprint") != fingerprint:
                raise ValueError("Harness run ID has different task or protocol")
            if saved.get("evidence"):
                evidence = saved["evidence"]
                return RunEvidence(**{**evidence, "trace": tuple(evidence.get("trace", ())),
                                      "artifacts": tuple(evidence.get("artifacts", ()))})
        if state_path:
            write_text_atomic(state_path, json.dumps({"fingerprint": fingerprint, "status": "running"}, sort_keys=True))
        started = time.time()
        try:
            image_digest, image_id = self._inspect_ids(spec.image, spec.docker_context)
        except (OSError, subprocess.SubprocessError, RuntimeError) as error:
            evidence = RunEvidence("runtime_unavailable", task.task_id, spec.harness_id, spec.protocol_hash,
                                   spec.image, None, started, time.time() - started, None,
                                   stderr=self._redact(str(error)[:8000], spec, secrets), run_id=run_id,
                                   docker_context=spec.docker_context)
            self._save_evidence(state_path, fingerprint, evidence)
            return evidence
        with tempfile.TemporaryDirectory(prefix="dynbench-run-") as directory:
            root = Path(directory)
            input_dir, output_dir = root / "input", root / "output"
            input_dir.mkdir(); output_dir.mkdir()
            # The harness may run as a non-root UID; only the disposable output
            # mount is writable, and it is removed with the temporary directory.
            output_dir.chmod(0o777)
            (input_dir / "task.json").write_text(json.dumps({**asdict(task), "payload": task.payload}, sort_keys=True), encoding="utf-8")
            if spec.private_input:
                (input_dir / "task.json").chmod(0o600)
                input_dir.chmod(0o700)
            eff_compile_env = dict(compile_env or {})
            if (
                spec.gpus
                and "TORCH_CUDA_ARCH_LIST" not in eff_compile_env
                and "TORCH_CUDA_ARCH_LIST" not in env
                and "TORCH_CUDA_ARCH_LIST" not in spec.env_passthrough
            ):
                arch = detect_cuda_arch_list()
                if arch:
                    eff_compile_env["TORCH_CUDA_ARCH_LIST"] = arch

            assigned_gpu: str | None = gpu_device
            eff_limiter = grade_limiter if grade_limiter is not None else self._grade_limiter
            try:
                with contextlib.ExitStack() as stack:
                    if eff_limiter is not None:
                        stack.enter_context(eff_limiter.acquire())
                    if spec.gpus and assigned_gpu is None:
                        alloc = gpu_allocator or self._gpu_allocator or default_gpu_allocator()
                        assigned_gpu = stack.enter_context(alloc.acquire())
                    if spec.transfer == "copy":
                        completed = self._execute_copy(
                            spec, input_dir, output_dir, env,
                            gpu_device=assigned_gpu, compile_env=eff_compile_env or None,
                            ro_mounts=norm_ro_mounts or None,
                        )
                    else:
                        name = "dynbench-run-" + uuid.uuid4().hex[:16]
                        extra = {"env": {**os.environ, **env}} if env else {}
                        try:
                            completed = self._run(
                                self.command(
                                    spec, input_dir, output_dir, name, sorted(env),
                                    gpu_device=assigned_gpu, compile_env=eff_compile_env or None,
                                    ro_mounts=norm_ro_mounts or None,
                                ),
                                check=False, capture_output=True, text=True, timeout=spec.max_seconds, **extra,
                            )
                        except BaseException:
                            self._cleanup(spec, name)
                            raise
                status = "completed" if completed.returncode == 0 else "harness_error"
                exit_code = completed.returncode
                stderr = self._redact(completed.stderr[-8000:], spec, secrets)
            except subprocess.TimeoutExpired as error:
                status, exit_code, stderr = "environment_timeout_error", None, self._redact(str(error)[:8000], spec, secrets)
            except subprocess.CalledProcessError as error:
                status, exit_code = "runtime_unavailable", error.returncode
                stderr = self._redact(str(error.stderr or error)[-8000:], spec, secrets)
            status, result, trace, artifacts = read_harness_output(
                output_dir, spec, status, lambda: self._redact(completed.stdout[-spec.max_output_bytes:], spec, secrets)
            )
            if has_secrets:
                result, trace, artifacts = (self._scrub(result, spec, secrets), self._scrub(trace, spec, secrets),
                                            self._scrub(artifacts, spec, secrets))
            evidence = RunEvidence(status, task.task_id, spec.harness_id, spec.protocol_hash, spec.image,
                                   image_digest, started, time.time() - started, exit_code, result,
                                   tuple(trace), artifacts, stderr, run_id, image_id, spec.docker_context,
                                   assigned_gpu)
            self._save_evidence(state_path, fingerprint, evidence)
            return evidence

    @staticmethod
    def _save_evidence(state_path: Path | None, fingerprint: str, evidence: RunEvidence) -> None:
        if state_path:
            write_text_atomic(
                state_path,
                json.dumps({"fingerprint": fingerprint, "status": evidence.status, "evidence": asdict(evidence)}, sort_keys=True),
            )


def read_harness_output(output_dir: Path, spec: HarnessSpec, status: str, read_stdout: Callable):
    """Parse the shared harness/v1 result, trace and artifact contract after execution."""
    result = None
    result_path = output_dir / "result.json"
    preserve_infra_status = status in {"environment_timeout_error", "runtime_unavailable"}
    try:
        has_result, raw_result = DockerRunner._read_regular_text(result_path, spec.max_output_bytes)
        if has_result:
            loaded = json.loads(raw_result or "")
            if isinstance(loaded, dict):
                result = loaded
            elif not preserve_infra_status:
                status = "protocol_error"
    except (OSError, UnicodeDecodeError, ValueError):
        if not preserve_infra_status:
            status = "protocol_error"
    if result is None and status == "completed" and spec.result_mode != "file":
        stdout = read_stdout()
        if spec.result_mode == "stdout-text":
            result = {"text": stdout}
        else:
            try:
                loaded = json.loads(stdout)
                result = loaded if isinstance(loaded, dict) else None
            except json.JSONDecodeError:
                result = None
        if result is None:
            status = "protocol_error"
    trace = []
    trace_path = output_dir / "trace.jsonl"
    try:
        has_trace, raw_trace = DockerRunner._read_regular_text(trace_path, spec.max_output_bytes)
        if has_trace:
            for line in (raw_trace or "").splitlines():
                if len(trace) >= spec.max_trace_events:
                    if not preserve_infra_status:
                        status = "protocol_error"
                    break
                try:
                    event = json.loads(line)
                    if isinstance(event, dict):
                        trace.append(event)
                except json.JSONDecodeError:
                    if not preserve_infra_status:
                        status = "protocol_error"
    except (OSError, UnicodeDecodeError, ValueError):
        if not preserve_infra_status:
            status = "protocol_error"
    artifacts_list = []
    for path in output_dir.rglob("*"):
        relative = path.relative_to(output_dir)
        if relative in {Path("result.json"), Path("trace.jsonl")}:
            continue
        # Symlinks can point outside the temporary output mount (check before is_file()).
        if path.is_symlink():
            if not preserve_infra_status:
                status = "protocol_error"
            continue
        if not path.is_file():
            continue
        if path.stat().st_size > spec.max_output_bytes:
            if not preserve_infra_status:
                status = "protocol_error"
            continue
        artifacts_list.append(str(relative))
    artifacts = tuple(sorted(artifacts_list))
    return status, result, trace, artifacts


def codex_harness(image: str, *, command: Sequence[str] = ("codex", "exec", "--json"), **kwargs) -> HarnessSpec:
    return HarnessSpec("codex/v1", image, tuple(command), result_mode=kwargs.pop("result_mode", "stdout-text"), **kwargs)


def claude_code_harness(image: str, *, command: Sequence[str] = ("claude", "-p"), **kwargs) -> HarnessSpec:
    return HarnessSpec("claude-code/v1", image, tuple(command), result_mode=kwargs.pop("result_mode", "stdout-text"), **kwargs)


def cursor_harness(image: str, *, command: Sequence[str] = ("cursor-agent", "-p", "--output-format", "json"), **kwargs) -> HarnessSpec:
    return HarnessSpec("cursor/v1", image, tuple(command), result_mode=kwargs.pop("result_mode", "stdout-text"), **kwargs)


def antigravity_harness(image: str, *, command: Sequence[str] = ("agy", "run", "--json"), **kwargs) -> HarnessSpec:
    return HarnessSpec("antigravity/v1", image, tuple(command), result_mode=kwargs.pop("result_mode", "stdout-text"), **kwargs)
