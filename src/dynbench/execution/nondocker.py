"""Offline Linux namespace runtime shared by harnesses and composed tool episodes."""
from __future__ import annotations

import json
import os
import platform
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

from ..core.contracts import DependencyUnavailable
from ..core.io import digest, file_digest
from .docker import (SANDBOX_PLATFORMS, DockerRunner, DockerTask, HarnessSpec, RunEvidence,
                     _SAFE_RUN_ID, read_harness_output)

_CHILD = Path(__file__).with_name("_sandbox_child.py").resolve()
_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/tmp", "TMPDIR": "/tmp",
        "PYTHONNOUSERSITE": "1", "OPENBLAS_NUM_THREADS": "1"}
_SUBID_SEARCH_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def _parse_subid_start(path: Path, numeric_id: int, names: tuple[str, ...] = ()) -> int | None:
    """Return the first allocated subordinate ID for ``numeric_id``/``names`` in ``/etc/sub{uid,gid}``."""
    if not path.is_file():
        return None
    targets = {str(numeric_id), *(n for n in names if n)}
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split(":")
            if len(parts) < 3 or parts[0].strip() not in targets:
                continue
            start, count = int(parts[1]), int(parts[2])
            if start >= 0 and count >= 1:
                return start
    except (OSError, ValueError):
        return None
    return None


def _write_id_maps(pid: int) -> None:
    """Map namespace UID/GID 0 and 52005 directly (root host) or via newuidmap/newgidmap (non-root)."""
    if os.geteuid() == 0:
        for name in ("uid_map", "gid_map"):
            try:
                Path(f"/proc/{pid}/{name}").write_text("0 0 1\n52005 52005 1\n")
            except OSError as error:
                raise DependencyUnavailable("Cannot map sandbox root and UID/GID 52005") from error
        return

    newuidmap = shutil.which("newuidmap") or shutil.which("newuidmap", path=_SUBID_SEARCH_PATH)
    newgidmap = shutil.which("newgidmap") or shutil.which("newgidmap", path=_SUBID_SEARCH_PATH)
    if not newuidmap or not newgidmap:
        raise DependencyUnavailable(
            "Cannot map sandbox root and UID/GID 52005: non-root hosts require uidmap "
            "(newuidmap/newgidmap) and /etc/subuid + /etc/subgid"
        )
    euid, egid = os.geteuid(), os.getegid()
    uid_names: tuple[str, ...] = ()
    gid_names: tuple[str, ...] = ()
    try:
        import grp
        import pwd
        uid_names = (pwd.getpwuid(euid).pw_name,)
        gid_names = (grp.getgrgid(egid).gr_name,)
    except (ImportError, KeyError):
        pass
    subuid = _parse_subid_start(Path("/etc/subuid"), euid, uid_names)
    subgid = _parse_subid_start(Path("/etc/subgid"), egid, gid_names)
    if subuid is None or subgid is None:
        raise DependencyUnavailable(
            "Cannot map sandbox root and UID/GID 52005: current user has no /etc/subuid or /etc/subgid range"
        )
    for helper, host_id, sub_id in ((newuidmap, euid, subuid), (newgidmap, egid, subgid)):
        res = subprocess.run(
            [helper, str(pid), "0", str(host_id), "1", "52005", str(sub_id), "1"],
            capture_output=True, text=True, timeout=5,
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise DependencyUnavailable(f"Cannot map sandbox root and UID/GID 52005 ({detail or helper})")


def probe_nondocker_capabilities() -> dict:
    """Distinguish available primitives from a working, privilege-separated runner."""
    paths = {name: shutil.which(name) for name in ("unshare", "bwrap", "proot", "apptainer", "sandbox-exec")}

    def works(name, *args):
        if not paths[name]:
            return False
        try:
            return subprocess.run([paths[name], *args, "/bin/true"], timeout=5, env=_ENV,
                                  capture_output=True).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    userns = works("unshare", "-Ur")
    netns = works("unshare", "-Urn")
    namespaces = works("unshare", "-Urmnipf")
    bwrap = works("bwrap", "--unshare-all", "--ro-bind", "/usr", "/usr",
                  "--ro-bind", "/lib", "/lib", "--ro-bind", "/lib64", "/lib64", "--symlink", "usr/bin", "/bin")
    level = ("unshare" if namespaces else "bwrap" if bwrap else "seatbelt" if paths["sandbox-exec"]
             else "proot" if paths["proot"] else "apptainer" if paths["apptainer"] else "subprocess")
    missing = []
    if not namespaces or not hasattr(os, "unshare"):
        missing.append("Linux user, mount, PID, IPC and network namespaces with Python >=3.12")
    if not missing:
        try:
            with SandboxProcess(harness="pass", timeout=5) as session:
                if session.proc.wait(timeout=5):
                    missing.append("private root and UID 52005 self-test failed")
        except (DependencyUnavailable, RuntimeError, OSError, subprocess.SubprocessError) as error:
            missing.append(f"namespace self-test failed ({error})")
    return {"level": level, "userns": userns, "netns": netns, "bwrap_path": paths["bwrap"],
            "isolation_level": 3 if level in ("unshare", "bwrap") else 1 if level == "subprocess" else 2,
            "active_backend": "unshare" if not missing else None,
            "proot_path": paths["proot"], "ready": not missing, "missing": missing}


class SandboxProcess:
    """One isolated process tree. Only trusted, validated runtime paths enter mounts."""

    def __init__(self, *, timeout: int, memory_mb=1024, pids_limit=128, tmpfs_mb=64,
                 mounts=None, harness=None, task=None, output_limit=16 << 20, cpus=1):
        self._tmp = tempfile.TemporaryDirectory(prefix="dynbench-sandbox-")
        self.root = Path(self._tmp.name)
        self.proc = self.pgid = None
        self.stderr = tempfile.TemporaryFile()
        try:
            bindings = {}
            for target, source in (mounts or {}).items():
                if not (target.startswith(("/assets/", "/opt/")) or target == "/usr/local/lib/python3.12/site-packages"):
                    raise ValueError("Invalid sandbox mount target")
                if ".." in Path(target).parts or str(Path(target)) != target:
                    raise ValueError("Invalid sandbox mount target")
                source = Path(source).absolute()
                if source.resolve(strict=True) != source or ".." in source.parts:
                    raise ValueError("Unsafe sandbox mount source")
                if target.startswith("/assets/"):
                    local = self.root / f"asset-{len(bindings)}"
                    shutil.copyfile(source, local)
                    local.chmod(0o444)
                    source = local
                bindings[target] = source
            if harness is not None:
                source = self.root / "task.json"
                source.write_text(json.dumps(task))
                source.chmod(0o444)
                bindings["/input/task.json"] = source
                output = self.root / "output"
                output.mkdir()
                if os.geteuid() == 0:
                    os.chown(output, 52005, 52005)
                else:
                    # Parent self.root is 0o700 (euid-only); 0o777 lets mapped UID 52005 write outputs
                    # while keeping euid as directory owner so cleanup succeeds even after SIGKILL.
                    os.chmod(output, 0o777)
            limits = {"CPU": timeout, "AS": memory_mb << 20, "FSIZE": output_limit,
                      "NOFILE": 256, "NPROC": pids_limit, "CORE": 0}
            config = {"mounts": bindings, "harness": harness, "limits": limits, "tmpfs_mb": tmpfs_mb}
            (self.root / "config.json").write_text(json.dumps(config, default=str))
            self.proc = subprocess.Popen(
                [sys.executable, "-IS", str(_CHILD)], cwd=self.root, start_new_session=True, env=_ENV,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr, bufsize=0,
            )
            if self._read_marker() != b"map":
                raise DependencyUnavailable("Linux user namespace unavailable")
            # The original servers clear supplementary groups and switch to uid/gid 52005.
            # Map exactly two identities. Never patch out their privilege drop.
            _write_id_maps(self.proc.pid)
            affinity = sorted(os.sched_getaffinity(self.proc.pid))
            # Spread concurrent episodes across the host's allowed CPUs.
            first = self.proc.pid % len(affinity)
            available = affinity[first:] + affinity[:first]
            os.sched_setaffinity(self.proc.pid, available[:max(1, int(cpus))])
            self.proc.stdin.write(b"+")
            marker = self._read_marker()
            if not marker.isdigit():
                raise DependencyUnavailable("Linux mount, IPC, PID or network namespace unavailable")
            self.pgid = int(marker)
            if self.pgid <= 1:
                self.pgid = None
                raise DependencyUnavailable("Invalid sandbox process group")
        except BaseException:
            self.close()
            raise

    def _read_marker(self):
        if not select.select([self.proc.stdout], [], [], 5)[0]:
            raise TimeoutError("sandbox startup timed out")
        return self.proc.stdout.readline(32).strip()

    def read_output(self, timeout, limit):
        deadline = time.monotonic() + timeout
        buf = bytearray()
        while len(buf) <= limit:
            remaining = max(0, deadline - time.monotonic())
            if not select.select([self.proc.stdout], [], [], remaining)[0]:
                raise TimeoutError()
            chunk = self.proc.stdout.read(65536)
            if not chunk:
                self.proc.wait(timeout=max(0, deadline - time.monotonic()))
                return buf
            buf.extend(chunk)
        raise ValueError("stdout exceeds output limit")

    def diagnostic(self):
        return os.pread(self.stderr.fileno(), 8000, max(0, os.fstat(self.stderr.fileno()).st_size - 8000)).decode(
            errors="replace")

    def close(self):
        proc, self.proc = self.proc, None
        try:
            if proc is not None:
                if proc.poll() is None:
                    try:
                        os.killpg(self.pgid or proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                proc.stdin.close()
                proc.stdout.close()
        finally:
            self.stderr.close()
            self._tmp.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def runtime_digest() -> str:
    return digest({"python": sys.version, "machine": platform.machine(), "kernel": platform.release(),
                   "libc": platform.libc_ver(),
                   "launcher": file_digest(_CHILD), "runtime": file_digest(Path(__file__))})


class NonDockerSandboxBackend:
    """Offline Python harness/v1. A Docker image is a baseline reference only."""

    def __init__(self, platform="linux-sandbox"):
        if platform not in SANDBOX_PLATFORMS:
            raise ValueError("Unsupported sandbox platform")
        self.platform = platform

    def check(self):
        if self.platform != "linux-sandbox":
            return {"ready": False, "missing": ["No verified macOS filesystem and network isolation adapter"]}
        return probe_nondocker_capabilities()

    def run(self, spec: HarnessSpec, task: DockerTask, *, run_id=None, state_dir=None) -> RunEvidence:
        if (spec.environment != self.platform or spec.network != "none" or spec.env_passthrough or spec.cap_add
                or spec.gpus or spec.tmp_exec or not spec.read_only_root or spec.docker_context
                or len(spec.command) != 3 or spec.command[:2] not in (("python", "-c"), ("python3", "-c"))
                or not spec.command[2] or spec.transfer != "bind"):
            raise ValueError("Sandbox requires offline python -c, read-only root and no additional privileges")
        if run_id is not None and not _SAFE_RUN_ID.fullmatch(run_id):
            raise ValueError("Invalid harness run ID")
        started = time.time()
        protocol = digest({"protocol": spec.protocol_hash, "runtime": runtime_digest()})
        fingerprint = digest({"task": asdict(task), "protocol": protocol})
        path = Path(state_dir) / "harness-runs" / f"{run_id}.json" if state_dir and run_id else None
        if path and path.exists():
            saved = json.loads(path.read_text())
            if saved["fingerprint"] != fingerprint:
                raise ValueError("Harness run ID has different task or protocol")
            row = saved["evidence"]
            return RunEvidence(**{**row, "trace": tuple(row["trace"]), "artifacts": tuple(row["artifacts"])})
        status, exit_code, result, trace, artifacts = "runtime_unavailable", None, None, (), ()
        check = self.check()
        stderr = ", ".join(check["missing"])
        if check["ready"]:
            try:
                with SandboxProcess(harness=spec.command[2], task=asdict(task), timeout=spec.max_seconds,
                                    memory_mb=spec.memory_mb, pids_limit=spec.pids_limit,
                                    tmpfs_mb=spec.tmpfs_mb or 256, output_limit=spec.max_output_bytes, cpus=spec.cpus) as session:
                    stdout = session.read_output(spec.max_seconds, spec.max_output_bytes)
                    exit_code, stderr = session.proc.returncode, session.diagnostic()
                    status = "completed" if exit_code == 0 else "harness_error"
                    status, result, trace, artifacts = read_harness_output(
                        session.root / "output", spec, status, lambda: stdout.decode(errors="replace"))
                    if status == "completed" and result is None:
                        status = "protocol_error"
            except (subprocess.TimeoutExpired, TimeoutError):
                status, stderr = "environment_timeout_error", "Sandbox deadline exceeded"
            except (OSError, DependencyUnavailable) as error:
                stderr = str(error)
            except ValueError as error:
                status, stderr = "protocol_error", str(error)
        evidence = RunEvidence(status, task.task_id, spec.harness_id, protocol, spec.image, None,
                               started, time.time() - started, exit_code, result, tuple(trace), artifacts, stderr, run_id)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            DockerRunner._save_evidence(path, fingerprint, evidence)
        return evidence
