"""Desktop environments: one base class, one QEMU-in-Docker implementation and
thin OS subclasses.

``DesktopEnvironment`` defines the contract used by the agent loop and the
benchmark adapters (start / observe / act / guest / stop / evidence).
``QemuDockerVM`` implements it for any QEMU/KVM guest packaged in a pinned
Docker image: per-task qcow2 overlay on a read-only layer chain, a QMP socket
for screenshots and input, an egress-restricted Docker network, loopback-only
published ports, and a verifier channel. ``WindowsVM`` / ``MacOSVM`` /
``LinuxVM`` only describe how their runtime image expects the disk, QEMU extra
arguments and the guest command channel.
"""
from __future__ import annotations

import atexit
import contextlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator, Sequence

from .actions import Action
from .guest import AdbGuest, CommandResult, GuestChannel, HttpGuest, SshGuest
from .layers import DiskChain, LayerSpec, layer_from_dict
from .paths import expand_path
from .qmp import QMPClient, QMPDriver, QMPError, validate_snapshot_tag

_DIGEST_IMAGE = re.compile(r"^[A-Za-z0-9._/:-]+@sha256:[0-9a-f]{64}$")
_SAFE_RUN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")
CTL_DIR = "/dynbench"
logger = logging.getLogger(__name__)


class EnvironmentError_(RuntimeError):
    pass


DockerRun = Callable[[Sequence[str]], subprocess.CompletedProcess]


def _docker(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=600)


_PORT_RESERVE_LOCK = threading.Lock()
_RESERVED_PORTS: dict[int, float] = {}
_PORT_RESERVE_TTL_S = 180.0


def _purge_expired_ports_locked(now: float) -> None:
    expired = [port for port, ts in _RESERVED_PORTS.items() if now - ts > _PORT_RESERVE_TTL_S]
    for port in expired:
        _RESERVED_PORTS.pop(port, None)


def _release_reserved_ports(ports: Iterable[int]) -> None:
    with _PORT_RESERVE_LOCK:
        for port in ports:
            _RESERVED_PORTS.pop(int(port), None)


def _allocate_unique_loopback_ports(keys: Sequence[str]) -> dict[str, int]:
    """Reserve ``len(keys)`` distinct free loopback ports atomically across concurrent KVM starts."""
    if not keys:
        return {}
    sockets: list[socket.socket] = []
    allocated: dict[str, int] = {}
    with _PORT_RESERVE_LOCK:
        now = time.monotonic()
        _purge_expired_ports_locked(now)
        try:
            for key in keys:
                chosen: int | None = None
                for _ in range(64):
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.bind(("127.0.0.1", 0))
                    port = int(sock.getsockname()[1])
                    if port in _RESERVED_PORTS or port in allocated.values():
                        sock.close()
                        continue
                    sockets.append(sock)
                    chosen = port
                    break
                if chosen is None:
                    raise EnvironmentError_("failed to allocate distinct free loopback ports")
                allocated[key] = chosen
                _RESERVED_PORTS[chosen] = now
        except Exception:
            for port in allocated.values():
                _RESERVED_PORTS.pop(port, None)
            raise
        finally:
            for sock in sockets:
                try:
                    sock.close()
                except OSError:
                    pass
    return allocated


def free_loopback_port() -> int:
    return _allocate_unique_loopback_ports(("port",))["port"]


def _parse_qmp_snapshot_tags(info_output: str) -> set[str]:
    """Parse snapshot tag names from QEMU HMP ``info snapshots`` output."""
    tags: set[str] = set()
    for raw_line in (info_output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower = line.lower()
        if lower.startswith("list of snapshots") or lower.startswith("there is no snapshot"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        if parts[0].upper() == "ID" and parts[1].upper() == "TAG":
            continue
        if parts[0] == "--" or parts[0].isdigit():
            tags.add(parts[1])
    return tags


@dataclass(frozen=True)
class NetworkPolicy:
    """Docker network for desktop runtimes.

    ``dynbench-egress`` is the host-firewalled bridge: containers on it can only
    reach the allowlist proxy at its gateway; everything else is dropped. Ports
    are published on 127.0.0.1 only so the host harness can reach the verifier
    channel and viewer while nothing is exposed on external interfaces.
    """

    network: str = "dynbench-egress"
    description: str = ("guest has no direct Internet egress (host DOCKER-USER DROP for the bridge subnet except "
                        "the allowlist proxy on its gateway, which the guest is not configured to use); model API "
                        "calls are made by the host harness only")
    publish_viewer: bool = True


@dataclass(frozen=True)
class Resources:
    cpus: int = 4
    ram_gb: int = 8
    disk_gb: int = 64


class DesktopEnvironment:
    """Abstract desktop guest. Subclasses provide the runtime specifics."""

    os_name = "abstract"

    def start(self, run_id: str) -> dict:
        raise NotImplementedError

    def observe(self, max_width: int | None = None) -> tuple[bytes, tuple[int, int], tuple[int, int]]:
        raise NotImplementedError

    def act(self, action: Action, shown: tuple[int, int]) -> None:
        raise NotImplementedError

    @property
    def guest(self) -> GuestChannel:
        raise NotImplementedError

    def stop(self) -> dict:
        raise NotImplementedError

    def evidence(self) -> dict:
        raise NotImplementedError

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()
        return False


class QemuDockerVM(DesktopEnvironment):
    """QEMU/KVM guest inside a pinned Docker image, started from a task overlay."""

    runtime_user_is_root = True
    disk_filename = "task.qcow2"
    storage_mount = "/storage"
    guest_service_port: int | None = None   # guest port forwarded for the verifier channel
    viewer_port: int | None = None
    probe_command = "echo"

    def __init__(self, *, name: str, image: str, top_layer: str, chain: DiskChain, run_root: str,
                 resources: Resources = Resources(), network: NetworkPolicy = NetworkPolicy(),
                 extra_qemu_args: Sequence[str] = (), docker: DockerRun | None = None,
                 boot_timeout: int = 900, keep_run_dir: bool = False, sleep=time.sleep, clock=time.monotonic,
                 qmp_factory: Callable[[str], QMPClient] | None = None, options: dict | None = None,
                 build_layer: bool = False):
        if not _DIGEST_IMAGE.fullmatch(image):
            raise ValueError("runtime image must be pinned by sha256 digest")
        self.name, self.image, self.top_layer, self.chain = name, image, top_layer, chain
        self.run_root = Path(expand_path(run_root))
        self.resources, self.network = resources, network
        self.extra_qemu_args = tuple(extra_qemu_args)
        self.docker = docker or _docker
        self.boot_timeout, self.keep_run_dir = boot_timeout, keep_run_dir
        self.sleep, self.clock = sleep, clock
        self.qmp_factory = qmp_factory or (lambda path: QMPClient(path).connect())
        self.options = dict(options or {})
        # build_layer: boot the (not yet finalised) adapter layer ``top_layer`` itself,
        # writable, instead of a throw-away task overlay. Used only by build_base.py.
        self.build_layer = build_layer
        self.container: str | None = None
        self.run_dir: Path | None = None
        self.ports: dict[str, int] = {}
        self._driver: QMPDriver | None = None
        self._guest: GuestChannel | None = None
        self._evidence: dict = {}
        self._abort_event: threading.Event | None = None
        layers = chain.chain(top_layer)
        if layers[0].os != self.os_name:
            raise ValueError(f"layer chain targets {layers[0].os}, environment is {self.os_name}")

    # -- hooks for OS subclasses ------------------------------------------------
    def runtime_env(self) -> dict[str, str]:
        return {}

    def qmp_argument(self) -> str:
        return f"-qmp unix:{CTL_DIR}/qmp.sock,server=on,wait=off"

    def extra_mounts(self) -> list[tuple[str, str, str]]:
        return []

    def runtime_flags(self) -> list[str]:
        return ["--device", "/dev/kvm"]

    def prepare_storage(self, storage: Path) -> None:
        """Copy per-run mutable side files (firmware vars etc.) next to the overlay."""
        top = self.chain.chain(self.top_layer)
        for layer in top:
            aux = layer.disk.parent / "aux"
            if aux.is_dir():
                for item in aux.iterdir():
                    dst = storage / item.name
                    shutil.copyfile(item, dst)
                    os.chmod(dst, 0o644)

    def make_guest(self) -> GuestChannel:
        raise NotImplementedError

    # Guest command that succeeds only once the interactive desktop is up. The
    # verifier channel can be ready earlier (macOS sshd starts during the boot
    # splash), and the model must never be shown a boot screen.
    desktop_ready_command: str | None = None
    desktop_settle_s = 0.0

    def _check_aborted(self) -> None:
        if self._abort_event is not None and self._abort_event.is_set():
            raise EnvironmentError_("VM start aborted")

    def _wait_or_abort(self, seconds: float) -> None:
        self._check_aborted()
        if seconds <= 0:
            return
        if self._abort_event is not None and self.sleep is time.sleep:
            if self._abort_event.wait(timeout=seconds):
                raise EnvironmentError_("VM start aborted")
        else:
            self.sleep(seconds)
            self._check_aborted()

    def wait_desktop(self, deadline: float) -> None:
        if not self.desktop_ready_command:
            return
        while self._guest.run(self.desktop_ready_command, timeout=30).returncode != 0:
            self._check_aborted()
            self._assert_running()
            if self.clock() > deadline:
                raise EnvironmentError_("desktop session not ready before boot timeout")
            self._wait_or_abort(5)
        self._wait_or_abort(self.desktop_settle_s)

    # -- lifecycle ----------------------------------------------------------------
    def docker_run_argv(self, run_id: str) -> list[str]:
        assert self.run_dir is not None
        argv = ["docker", "run", "-d", "--name", self.container_name(run_id), "--network", self.network.network,
                "--label", "dynbench.platform=desktop", "--label", f"dynbench.run={run_id}",
                "--stop-timeout", "120", *self.runtime_flags()]
        for key, port in sorted(self.ports.items()):
            argv += ["-p", f"127.0.0.1:{port}:{self.container_port(key)}"]
        argv += ["-v", f"{self.run_dir / 'storage'}:{self.storage_mount}", "-v", f"{self.run_dir / 'ctl'}:{CTL_DIR}"]
        mounts = self.chain.mounts(self.top_layer)
        if self.build_layer:
            mounts[-1] = (mounts[-1][0], mounts[-1][1], "rw")
        for host, container, mode in mounts + self.extra_mounts():
            argv += ["-v", f"{host}:{container}:{mode}"]
        # options["runtime_env_extra"] lets a probe/run override runtime knobs (e.g. VMX=Y)
        env = {**self.runtime_env(), **{str(k): str(v) for k, v in self.options.get("runtime_env_extra", {}).items()}}
        if self._uses_dynbench_vm_entry():
            env.setdefault("DYNBENCH_VM_OS", self.os_name)
            env.setdefault("DISK_PATH", f"{self.storage_mount}/{self.disk_filename}")
            env.setdefault("RAM_SIZE", f"{self.resources.ram_gb}G")
            env.setdefault("CPU_CORES", str(self.resources.cpus))
            env.setdefault("QMP_SOCK", f"{CTL_DIR}/qmp.sock")
            if self.extra_qemu_args:
                env.setdefault("EXTRA_QEMU_ARGS", " ".join(self.extra_qemu_args))
        for key, value in sorted(env.items()):
            argv += ["-e", f"{key}={value}"]
        argv.append(self.image)
        if self._uses_dynbench_vm_entry():
            argv.append("/usr/local/bin/dynbench-vm-entry")
        return argv

    def _uses_dynbench_vm_entry(self) -> bool:
        mode = str(self.options.get("runtime_mode") or "").strip().lower()
        if mode == "dynbench":
            return True
        if mode == "upstream":
            return False
        return "ghcr.io/dynamicbench/base-vm-" in self.image

    def container_port(self, key: str) -> int:
        return {"guest": self.guest_service_port, "viewer": self.viewer_port}[key]

    def container_name(self, run_id: str) -> str:
        return f"dynbench-{self.os_name}-{run_id}"[:120]

    def start(self, run_id: str) -> dict:
        if not _SAFE_RUN.fullmatch(run_id):
            raise ValueError("unsafe run id")
        started = datetime.now(timezone.utc)
        t0 = self.clock()
        target = self.chain.layers[self.top_layer]
        if self.build_layer and target.kind != "adapter":
            raise EnvironmentError_("only adapter layers can be built on top of a base")
        layer_report = self.chain.verify(target.parent if self.build_layer else self.top_layer)
        self.run_dir = self.run_root / run_id
        if self.run_dir.exists():
            raise EnvironmentError_("run directory already exists")
        storage, ctl = self.run_dir / "storage", self.run_dir / "ctl"
        storage.mkdir(parents=True)
        ctl.mkdir()
        os.chmod(ctl, 0o777)
        os.chmod(storage, 0o777)
        if self.build_layer:
            created = self.chain.create_layer_overlay(target)
            os.chmod(created["path"], 0o666)
            # The runtime opens <storage>/<disk_filename>; point it at the writable layer disk
            # (container path, resolved inside the runtime container).
            os.symlink(target.container_disk, storage / self.disk_filename)
            overlay = {"backing": created["backing"], "virtual_size": None,
                       "chain": [layer.name for layer in self.chain.chain(self.top_layer)], "building": target.name}
        else:
            overlay = self.chain.create_task_overlay(self.top_layer, storage, self.disk_filename)
            os.chmod(overlay["path"], 0o666)
        self.prepare_storage(storage)
        port_keys: list[str] = []
        if self.guest_service_port:
            port_keys.append("guest")
        if self.viewer_port and self.network.publish_viewer:
            port_keys.append("viewer")
        proc = None
        for attempt in range(3):
            self._check_aborted()
            self.ports = _allocate_unique_loopback_ports(port_keys) if port_keys else {}
            argv = self.docker_run_argv(run_id)
            proc = self.docker(argv)
            if proc.returncode == 0:
                break
            _release_reserved_ports(self.ports.values())
            err_lower = (proc.stderr or "").lower()
            is_port_conflict = (
                "port is already allocated" in err_lower
                or "address already in use" in err_lower
                or "bind for 127.0.0.1:" in err_lower
            )
            if not is_port_conflict or attempt == 2:
                raise EnvironmentError_(f"docker run failed: {proc.stderr.strip()[:300]}")
        assert proc is not None
        self.container = proc.stdout.strip()
        self._check_aborted()
        sock = self.run_dir / "ctl" / "qmp.sock"
        deadline = t0 + self.boot_timeout
        while not sock.exists():
            self._check_aborted()
            self._assert_running()
            if self.clock() > deadline:
                raise EnvironmentError_("QMP socket did not appear")
            self._wait_or_abort(2)
        if self.runtime_user_is_root or not os.access(sock, os.R_OK | os.W_OK):
            # QEMU inside the container may run as root or a different UID (e.g. uid 1000 in docker-osx).
            self.docker(["docker", "exec", self.container, "chmod", "0666", f"{CTL_DIR}/qmp.sock"])
        client = self.qmp_factory(str(sock))
        self._driver = QMPDriver(client, host_dir=str(self.run_dir / "ctl"), guest_dir=CTL_DIR, sleep=self.sleep)
        self._guest = self.make_guest()
        snapshot_restore: dict | None = None
        snapshot_saved: dict | None = None
        fast_tag = None if self.build_layer else self._resolve_fast_restore_tag()
        restored = False
        if fast_tag is not None:
            snapshot_restore = self._try_fast_restore(fast_tag, deadline)
            restored = bool(snapshot_restore.get("restored"))
        if restored:
            channel_ready_s = round(self.clock() - t0, 1)
        else:
            while not self._guest.ready():
                self._check_aborted()
                self._assert_running()
                if self.clock() > deadline:
                    raise EnvironmentError_("guest verifier channel not ready before boot timeout")
                self._wait_or_abort(5)
            channel_ready_s = round(self.clock() - t0, 1)
            if not self.build_layer:
                # A layer being built may not have a desktop session yet (that is what it adds).
                self.wait_desktop(deadline)
                save_tag = self._resolve_save_snapshot_tag()
                if save_tag is not None:
                    try:
                        saved = self.save_ready_snapshot(save_tag)
                        snapshot_saved = {**saved, "saved": True}
                    except (QMPError, EnvironmentError_, OSError) as exc:
                        snapshot_saved = {"tag": save_tag, "saved": False, "error": str(exc)[:240]}
        ready_s = round(self.clock() - t0, 1)
        self._evidence = {
            "environment": self.name, "os": self.os_name, "class": type(self).__name__,
            "runtime_image": self.image, "runtime_image_id": self._image_id(), "container_id": self.container,
            "docker": self._docker_server(), "network": {"name": self.network.network,
                                                      "policy": self.network.description,
                                                      "published": {k: f"127.0.0.1:{v}" for k, v in self.ports.items()}},
            "resources": {"cpus": self.resources.cpus, "ram_gb": self.resources.ram_gb},
            "layers": layer_report,
            "task_overlay": {k: overlay[k] for k in ("backing", "virtual_size", "chain", "building") if k in overlay},
            "qemu_extra": [self.qmp_argument(), *self.extra_qemu_args],
            "guest_channel": self._guest.describe(), "guest_probe": self._probe(),
            "started_at": started.isoformat(), "boot_to_ready_s": ready_s,
            "verifier_channel_ready_s": channel_ready_s, "desktop_ready_check": self.desktop_ready_command,
        }
        if snapshot_restore is not None:
            self._evidence["snapshot_restore"] = snapshot_restore
        if snapshot_saved is not None:
            self._evidence["snapshot_saved"] = snapshot_saved
        return self._evidence

    def _assert_running(self) -> None:
        proc = self.docker(["docker", "inspect", "-f", "{{.State.Running}}", self.container])
        if proc.stdout.strip() != "true":
            raise EnvironmentError_("runtime container exited during boot")

    def _image_id(self) -> str | None:
        proc = self.docker(["docker", "image", "inspect", "-f", "{{.Id}}", self.image])
        return proc.stdout.strip() or None

    def _docker_server(self) -> dict:
        proc = self.docker(["docker", "version", "-f", "{{json .Server}}"])
        try:
            server = json.loads(proc.stdout)
        except (json.JSONDecodeError, TypeError):
            return {"available": False}
        ctx = self.docker(["docker", "context", "show"]).stdout.strip()
        return {"context": ctx, "version": server.get("Version"), "os": server.get("Os"), "arch": server.get("Arch"),
                "kernel": server.get("KernelVersion")}

    def _probe(self) -> str:
        result = self._guest.run(self.probe_command, timeout=60)
        return (result.stdout or "").strip()[:300]

    def observe(self, max_width: int | None = None):
        if self._driver is None:
            raise EnvironmentError_("environment not started")
        return self._driver.screenshot(max_width)

    def act(self, action: Action, shown: tuple[int, int]) -> None:
        if self._driver is None:
            raise EnvironmentError_("environment not started")
        self._driver.perform(action, shown)

    def _resolve_fast_restore_tag(self) -> str | None:
        raw = self.options.get("fast_restore_snapshot")
        if not raw:
            return None
        if raw is True:
            return validate_snapshot_tag(str(self.options.get("snapshot_tag") or "desktop-ready"))
        return validate_snapshot_tag(str(raw).strip())

    def _resolve_save_snapshot_tag(self) -> str | None:
        raw = self.options.get("save_ready_snapshot")
        if not raw:
            return None
        if raw is True:
            return validate_snapshot_tag(str(self.options.get("snapshot_tag") or "desktop-ready"))
        return validate_snapshot_tag(str(raw).strip())

    def _try_fast_restore(self, tag: str, deadline: float) -> dict:
        """Attempt QMP loadvm fast-restore of ``tag``; return fallback metadata if unavailable or corrupt."""
        assert self._driver is not None
        try:
            if not self.has_snapshot(tag):
                return {"tag": tag, "attempted": True, "restored": False,
                        "fallback": "cold_boot", "reason": "snapshot_not_found"}
            res = self.reset_to_snapshot(tag, verify_guest=True, verify_desktop=True)
            if self.clock() > deadline:
                raise EnvironmentError_("boot timeout exceeded after snapshot restore")
            return {"tag": tag, "attempted": True, "restored": True,
                    "elapsed_s": res["elapsed_s"], "fallback": None}
        except (QMPError, EnvironmentError_, OSError, ValueError) as exc:
            return {"tag": tag, "attempted": True, "restored": False,
                    "fallback": "cold_boot", "reason": str(exc)[:240]}

    def has_snapshot(self, tag: str = "desktop-ready") -> bool:
        """Return True if internal QEMU snapshot ``tag`` is present on the running VM or top layer disk."""
        safe = validate_snapshot_tag(tag)
        if self._driver is not None:
            return safe in _parse_qmp_snapshot_tags(self._driver.client.list_snapshots())
        try:
            top = self.chain.layers[self.top_layer]
            snaps = self.chain.qemu_img.snapshots(top.disk)
            return any(str(s.get("name") or "") == safe for s in snaps)
        except (KeyError, OSError, subprocess.SubprocessError, ValueError):
            return False

    def save_ready_snapshot(self, tag: str = "ready") -> dict:
        """Save a live QEMU RAM+disk snapshot at the logged-in desktop state for fast task resets."""
        if self._driver is None:
            raise EnvironmentError_("environment not started")
        safe = validate_snapshot_tag(tag)
        t0 = self.clock()
        output = self._driver.client.save_snapshot(safe)
        return {"tag": safe, "elapsed_s": round(self.clock() - t0, 2), "output": output.strip()}

    def ensure_ready_snapshot(self, tag: str = "desktop-ready") -> dict:
        """Save ``tag`` if not already present on the active VM disk."""
        safe = validate_snapshot_tag(tag)
        if self.has_snapshot(safe):
            return {"tag": safe, "created": False, "elapsed_s": 0.0, "output": ""}
        saved = self.save_ready_snapshot(safe)
        return {**saved, "created": True}

    def reset_to_snapshot(self, tag: str = "ready", *, verify_guest: bool = True,
                          verify_desktop: bool = False) -> dict:
        """Restore a saved live QEMU RAM+disk snapshot (2-5s reset instead of cold OS boot)."""
        if self._driver is None or self._guest is None:
            raise EnvironmentError_("environment not started")
        safe = validate_snapshot_tag(tag)
        t0 = self.clock()
        output = self._driver.client.load_snapshot(safe)
        self._driver.screen = (0, 0)
        deadline = t0 + min(self.boot_timeout, 120)
        if verify_guest:
            while not self._guest.ready():
                self._assert_running()
                if self.clock() > deadline:
                    raise EnvironmentError_(f"guest verifier channel not ready after restoring snapshot {safe!r}")
                self.sleep(1)
        if verify_desktop:
            self.wait_desktop(deadline)
        return {"tag": safe, "elapsed_s": round(self.clock() - t0, 2), "output": output.strip(),
                "verified_guest": bool(verify_guest), "verified_desktop": bool(verify_desktop)}

    def guest_endpoint(self) -> tuple[str, int]:
        """Guest server address on the private Docker network (for official evaluators)."""
        if not self.container:
            raise EnvironmentError_("environment not started")
        proc = self.docker(["docker", "inspect", "-f",
                            "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", self.container])
        ip = proc.stdout.strip()
        if not ip:
            raise EnvironmentError_("runtime container has no IP on the platform network")
        return ip, int(self.guest_service_port or 0)

    @property
    def guest(self) -> GuestChannel:
        if self._guest is None:
            raise EnvironmentError_("environment not started")
        return self._guest

    def powerdown(self, timeout: int = 300) -> bool:
        """ACPI power-off through QMP (used when building layers) and wait for exit."""
        if self._driver is None or self.container is None:
            return False
        self._driver.client.command("system_powerdown")
        deadline = self.clock() + timeout
        while self.clock() < deadline:
            proc = self.docker(["docker", "inspect", "-f", "{{.State.Running}}", self.container])
            if proc.stdout.strip() != "true":
                return True
            self.sleep(5)
        return False

    def stop(self) -> dict:
        info = {"container_removed": False, "run_dir_removed": False}
        if self._driver is not None:
            try:
                self._driver.client.close()
            except Exception as exc:
                logger.debug("ignoring error closing QMP client during stop: %s", exc)
            self._driver = None
        if self.container:
            proc = self.docker(["docker", "rm", "-f", self.container])
            info["container_removed"] = proc.returncode == 0
            self.container = None
        if self.run_dir is not None and self.run_dir.exists() and not self.keep_run_dir:
            # Files written by the root-owned runtime are removed through the container image itself.
            shutil.rmtree(self.run_dir, ignore_errors=True)
            if self.run_dir.exists():
                self.docker(["docker", "run", "--rm", "--network", "none", "--entrypoint", "rm", "-v",
                             f"{self.run_dir}:/victim", self.image, "-rf", "/victim/storage", "/victim/ctl"])
                shutil.rmtree(self.run_dir, ignore_errors=True)
            info["run_dir_removed"] = not self.run_dir.exists()
        if self.ports:
            _release_reserved_ports(self.ports.values())
            self.ports = {}
        return info

    def evidence(self) -> dict:
        return dict(self._evidence)


class WindowsVM(QemuDockerVM):
    """Windows guest on the dockur/windows runtime (tiny11 base layer)."""

    os_name = "windows"
    disk_filename = "data.qcow2"
    guest_service_port = 5000
    viewer_port = 8006
    probe_command = "ver"

    def runtime_flags(self) -> list[str]:
        return ["--device", "/dev/kvm", "--device", "/dev/net/tun", "--cap-add", "NET_ADMIN"]

    def runtime_env(self) -> dict[str, str]:
        size = self.options.get("disk_size", f"{self.resources.disk_gb}G")
        return {"DISK_FMT": "qcow2", "DISK_SIZE": size, "RAM_SIZE": f"{self.resources.ram_gb}G",
                "CPU_CORES": str(self.resources.cpus),
                "ARGUMENTS": " ".join([self.qmp_argument(), *self.extra_qemu_args])}

    def make_guest(self) -> GuestChannel:
        return HttpGuest("127.0.0.1", self.ports["guest"])


class LinuxVM(QemuDockerVM):
    """Ubuntu guest on the OSWorld runtime image (dockur-style QEMU wrapper)."""

    os_name = "linux"
    disk_filename = "boot.qcow2"
    guest_service_port = 5000
    viewer_port = 8006
    probe_command = "uname -sr; cat /etc/os-release | head -2"

    def runtime_flags(self) -> list[str]:
        return ["--device", "/dev/kvm", "--cap-add", "NET_ADMIN"]

    def runtime_env(self) -> dict[str, str]:
        size = self.options.get("disk_size", f"{self.resources.disk_gb}G")
        return {"DISK_SIZE": size, "RAM_SIZE": f"{self.resources.ram_gb}G", "CPU_CORES": str(self.resources.cpus),
                "ARGUMENTS": " ".join([self.qmp_argument(), *self.extra_qemu_args])}

    def make_guest(self) -> GuestChannel:
        return HttpGuest("127.0.0.1", self.ports["guest"])


class MacOSVM(QemuDockerVM):
    """x86 macOS guest on the sickcodes/docker-osx runtime (QEMU/KVM + OpenCore)."""

    os_name = "macos"
    runtime_user_is_root = False      # docker-osx runs QEMU as user ``arch`` (uid 1000)
    storage_mount = "/w"
    guest_service_port = 10022        # docker-osx hostfwd -> guest sshd
    viewer_port = 5901
    probe_command = "sw_vers; uname -m"
    desktop_ready_command = "pgrep -x Dock >/dev/null && pgrep -x Finder >/dev/null && pgrep -x WindowServer >/dev/null"
    desktop_settle_s = 15.0

    def runtime_env(self) -> dict[str, str]:
        extra = ["-display none -vnc 0.0.0.0:1", self.qmp_argument(), *self.extra_qemu_args]
        return {"SHORTNAME": self.options.get("shortname", "sequoia"), "RAM": str(self.resources.ram_gb),
                "SMP": str(self.resources.cpus), "CORES": str(self.resources.cpus),
                "CPU": self.options.get("cpu", "Haswell-noTSX"),
                "CPUID_FLAGS": "kvm=on,vendor=GenuineIntel,+invtsc,vmware-cpuid-freq=on",
                "IMAGE_PATH": f"/w/{self.disk_filename}", "EXTRA": " ".join(extra)}

    def extra_mounts(self) -> list[tuple[str, str, str]]:
        # docker-osx always attaches BaseSystem.img read-write, so each run gets its
        # own copy (made in prepare_storage); the layer's aux file is never written.
        assert self.run_dir is not None
        copy = self.run_dir / "storage" / "BaseSystem.img"
        return [(str(copy), "/home/arch/OSX-KVM/BaseSystem.img", "rw")] if copy.exists() else []

    def prepare_storage(self, storage: Path) -> None:
        super().prepare_storage(storage)   # per-run writable copy of aux/BaseSystem.img

    def make_guest(self) -> GuestChannel:
        return SshGuest("127.0.0.1", self.ports["guest"], self.options.get("ssh_user", "dynbench"),
                        expand_path(self.options["ssh_key"]))


class ContainerDesktop(DesktopEnvironment):
    """A desktop that is a container (no VM, no KVM, host-native architecture).

    systemd runs as PID 1 inside the image, which starts Xorg, the desktop session and the guest server
    (OSWorld's ``main.py`` on port 5000). Screenshots come from ``/screenshot``; actions are ``xdotool``
    commands through the same guest channel (``platforms.x11``). Each run starts a fresh container and
    removes it at the end, so no state carries over between tasks.
    """

    vm_backend = "container"

    def __init__(self, *, name: str, image: str, os_name: str = "linux", resources: Resources | None = None,
                 boot_timeout: int = 300, options: dict | None = None, docker: Callable | None = None,
                 sleep: Callable = time.sleep, clock: Callable = time.monotonic, guest_factory=None, **_ignored):
        self.name, self.image, self.os_name = name, image, os_name
        self.resources = resources or Resources()
        self.boot_timeout, self.options = boot_timeout, dict(options or {})
        self.docker = docker or _docker
        self.sleep, self.clock = sleep, clock
        self.guest_factory = guest_factory or (lambda port: HttpGuest("127.0.0.1", port))
        self.container: str | None = None
        self._guest: GuestChannel | None = None
        self.screen = (0, 0)
        self._evidence: dict = {}

    def start(self, run_id: str) -> dict:
        if not _SAFE_RUN.fullmatch(run_id):
            raise ValueError("Invalid run id")
        name = f"dynbench-desk-{run_id}"
        started = self.clock()
        argv = ["run", "-d", "--name", name, "--label", "dynbench=desktop-container", "--privileged",
                "--cgroupns=host", "-v", "/sys/fs/cgroup:/sys/fs/cgroup:rw", "--tmpfs", "/run", "--tmpfs", "/run/lock",
                "--cpus", str(self.resources.cpus), "--memory", f"{self.resources.ram_gb}g",
                "-p", "127.0.0.1::5000", self.image]
        done = self.docker(["docker", *argv])
        if done.returncode != 0:
            raise EnvironmentError_(f"{self.name}: docker run failed: {(done.stderr or '')[-400:]}")
        self.container = name
        mapped = self.docker(["docker", "port", name, "5000/tcp"])
        port = int((mapped.stdout or "").strip().splitlines()[0].rsplit(":", 1)[1])
        self._guest = self.guest_factory(port)
        deadline = started + self.boot_timeout
        while self.clock() < deadline:
            if self._guest.ready():
                break
            self.sleep(2)
        else:
            raise EnvironmentError_(f"{self.name}: guest server not ready after {self.boot_timeout}s")
        png = self._screenshot_png()
        from .x11 import CHANNEL, decode_png
        self.screen = decode_png(png)[:2]
        inspect = self.docker(["docker", "image", "inspect", "--format", "{{.Id}}", self.image])
        self._evidence = {"vm_backend": self.vm_backend, "image": self.image,
                          "image_id": (inspect.stdout or "").strip() or None, "container": name,
                          "boot_seconds": round(self.clock() - started, 1), "screen": list(self.screen),
                          "action_channel": CHANNEL, "observation": "guest server /screenshot"}
        return dict(self._evidence)

    def _screenshot_png(self) -> bytes:
        import urllib.request
        with urllib.request.urlopen(self._guest.base_url + "/screenshot", timeout=60) as response:
            return response.read()

    def observe(self, max_width: int | None = None):
        from .x11 import shrink
        png, screen, shown = shrink(self._screenshot_png(), max_width)
        self.screen = screen
        return png, screen, shown

    def act(self, action: Action, shown: tuple[int, int]) -> None:
        from .x11 import commands
        for line in commands(action, self.screen, shown):
            result = self._guest.run(f"DISPLAY=:0 {line}", timeout=60)
            if result.returncode != 0:
                raise EnvironmentError_(f"action failed: {line.split()[1] if len(line.split()) > 1 else line}")

    def guest_endpoint(self) -> tuple[str, int]:
        """Guest server address for host-side official evaluators: the loopback-published port
        (container IPs are not reachable from the host on macOS / Windows Docker Desktop)."""
        if self._guest is None:
            raise EnvironmentError_("environment not started")
        return "127.0.0.1", int(self._guest.base_url.rsplit(":", 1)[1])

    @property
    def guest(self) -> GuestChannel:
        if self._guest is None:
            raise EnvironmentError_("environment not started")
        return self._guest

    def stop(self) -> dict:
        if self.container:
            self.docker(["docker", "rm", "-f", "-v", self.container])
            self._evidence["removed"] = True
            self.container = None
        self.console_port = None
        self._host_adb_port = None
        self.grpc_port = None
        return dict(self._evidence)

    def evidence(self) -> dict:
        return dict(self._evidence)


_ANDROID_KEYEVENTS: dict[str, int] = {
    "home": 3,
    "back": 4,
    "ret": 66,
    "enter": 66,
    "return": 66,
    "tab": 61,
    "spc": 62,
    "space": 62,
    "backspace": 67,
    "del": 112,
    "delete": 112,
    "esc": 111,
    "escape": 111,
    "up": 19,
    "down": 20,
    "left": 21,
    "right": 22,
    "pgup": 92,
    "pgdn": 93,
}


def _android_escape_text(text: str) -> str:
    """Escape text for ``adb shell input text`` (spaces -> %s, shell metachars quoted)."""
    import shlex
    return shlex.quote(text.replace(" ", "%s"))


class AndroidEnvironment(DesktopEnvironment):
    """Unified Dockerized Android mobile-agent environment (KVM AVD or pure-container Redroid).

    * ``backend="kvm"`` (default): runs open-source Android AVD under Docker + ``/dev/kvm``,
      supporting QuickBoot snapshot save/load (2-4s episode reset) and hidden ADB verifier access.
    * ``backend="redroid"``: runs native-kernel Redroid container (no QEMU overhead, requires Linux
      ``binder_linux``) for high-concurrency mobile benchmarking once aligned via the Equivalence Gate.
    """

    os_name = "android"
    adb_port = 5555
    console_port_container = 5554
    grpc_port_container = 8554

    def __init__(self, *, name: str, image: str, backend: str = "kvm", resources: Resources | None = None,
                 network: NetworkPolicy | None = None, boot_timeout: int = 300, options: dict | None = None,
                 docker: DockerRun | None = None, sleep: Callable = time.sleep, clock: Callable = time.monotonic,
                 guest_factory=None, **_ignored):
        if backend not in {"kvm", "redroid"}:
            raise ValueError(f"unsupported AndroidEnvironment backend {backend!r} (expected 'kvm' or 'redroid')")
        self.name = name
        self.image = image
        self.backend = backend
        self.resources = resources or Resources(cpus=4, ram_gb=4, disk_gb=32)
        self.network = network or NetworkPolicy()
        self.boot_timeout = boot_timeout
        self.options = dict(options or {})
        self.docker = docker or _docker
        self.sleep = sleep
        self.clock = clock
        self._custom_guest_factory = guest_factory is not None
        self.guest_factory = guest_factory or (lambda port: AdbGuest("127.0.0.1", port))
        self.container: str | None = None
        self._guest: AdbGuest | None = None
        self.console_port: int | None = None
        self._host_adb_port: int | None = None
        self.grpc_port: int | None = None
        self.screen = (0, 0)
        self._evidence: dict = {}
        self._abort_event: threading.Event | None = None

    def _assert_running(self) -> None:
        if not self.container:
            raise EnvironmentError_(f"{self.name}: container not started")
        inspect = self.docker(["docker", "inspect", "-f", "{{.State.Running}}", self.container])
        if inspect.returncode != 0 or (inspect.stdout or "").strip() != "true":
            raise EnvironmentError_(f"{self.name}: container {self.container} is not running")

    def _use_host_network(self) -> bool:
        return self.backend == "kvm" and (
            bool(self.options.get("host_network")) or self.network.network == "host"
        )

    @staticmethod
    def _allocate_android_world_ports() -> tuple[int, int, int]:
        """Pick a free loopback even/odd (console, adb=console+1) pair plus a gRPC port for android_env."""
        import socket

        def _can_bind(port: int) -> bool:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    s.bind(("127.0.0.1", port))
                    return True
                except OSError:
                    return False

        with _PORT_RESERVE_LOCK:
            now = time.monotonic()
            _purge_expired_ports_locked(now)
            console = None
            for candidate in range(5554, 5586, 2):
                if candidate in _RESERVED_PORTS or (candidate + 1) in _RESERVED_PORTS:
                    continue
                if _can_bind(candidate) and _can_bind(candidate + 1):
                    console = candidate
                    break
            if console is None:
                raise EnvironmentError_(
                    "no free paired (console, adb) loopback ports in 5554..5585 for Android KVM AVD"
                )
            grpc = None
            for candidate in range(8554, 8654):
                if candidate in _RESERVED_PORTS:
                    continue
                if _can_bind(candidate):
                    grpc = candidate
                    break
            if grpc is None:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.bind(("127.0.0.1", 0))
                    grpc = int(s.getsockname()[1])
            _RESERVED_PORTS[console] = now
            _RESERVED_PORTS[console + 1] = now
            _RESERVED_PORTS[grpc] = now
            return console, console + 1, grpc

    def docker_run_argv(self, run_id: str) -> list[str]:
        cname = f"dynbench-android-{run_id}"[:120]
        use_host_net = self._use_host_network()
        use_aw_ports = self.backend == "kvm" and (
            use_host_net or bool(self.options.get("android_world_ports") or self.options.get("expose_grpc"))
        )
        port_args: list[str] = []
        if use_aw_ports:
            if self.console_port is None or self.grpc_port is None:
                cport, aport, gport = self._allocate_android_world_ports()
                self.console_port = cport
                self._host_adb_port = aport
                self.grpc_port = gport
            else:
                aport = getattr(self, "_host_adb_port", self.console_port + 1)
            if not use_host_net:
                port_args = [
                    "-p", f"127.0.0.1:{self.console_port}:{self.console_port_container}",
                    "-p", f"127.0.0.1:{aport}:{self.adb_port}",
                    "-p", f"127.0.0.1:{self.grpc_port}:{self.grpc_port_container}",
                ]
        elif not use_host_net:
            port_args = ["-p", f"127.0.0.1::{self.adb_port}"]
        network_name = "host" if use_host_net else self.network.network
        argv = [
            "docker", "run", "-d", "--name", cname,
            "--label", f"dynbench=android-{self.backend}",
            "--network", network_name,
            "--cpus", str(self.resources.cpus),
            "--memory", f"{self.resources.ram_gb}g",
        ]
        shm_size = self.options.get("shm_size")
        if shm_size:
            argv += ["--shm-size", str(shm_size)]
        argv += port_args
        if self.backend == "kvm":
            argv += ["--device", "/dev/kvm"]
            avd_dir = self.options.get("avd_dir")
            if avd_dir:
                argv += ["-v", f"{expand_path(avd_dir)}:/var/cache/dynbench/avd:ro"]
            adb_key = Path.home() / ".android" / "adbkey"
            adb_pub = Path.home() / ".android" / "adbkey.pub"
            if adb_key.is_file() and adb_pub.is_file():
                argv += [
                    "-v", f"{adb_key}:/root/.android/adbkey:ro",
                    "-v", f"{adb_pub}:/root/.android/adbkey.pub:ro",
                ]
        else:
            argv += ["--privileged"]
        env_vars: dict[str, str] = {}
        if use_host_net:
            env_vars["ANDROID_HOST_NETWORK"] = "1"
            if self.console_port is not None:
                env_vars["ANDROID_CONSOLE_PORT"] = str(self.console_port)
            if self.grpc_port is not None:
                env_vars["ANDROID_GRPC_PORT"] = str(self.grpc_port)
        for k, v in (self.options.get("env") or {}).items():
            env_vars[str(k)] = str(v)
        for k, v in sorted(env_vars.items()):
            argv += ["-e", f"{k}={v}"]
        argv.append(self.image)
        if self.backend == "redroid":
            width = int(self.options.get("width", 1080))
            height = int(self.options.get("height", 2400))
            dpi = int(self.options.get("dpi", 420))
            argv += [
                f"androidboot.redroid_width={width}",
                f"androidboot.redroid_height={height}",
                f"androidboot.redroid_dpi={dpi}",
                "androidboot.redroid_gpu_mode=guest",
            ]
        return argv

    def start(self, run_id: str) -> dict:
        if not _SAFE_RUN.fullmatch(run_id):
            raise ValueError("unsafe run id")
        started = self.clock()
        use_host_net = self._use_host_network()
        argv = self.docker_run_argv(run_id)
        done = self.docker(argv)
        if done.returncode != 0:
            raise EnvironmentError_(f"{self.name}: docker run failed: {(done.stderr or '')[-400:]}")
        self.container = f"dynbench-android-{run_id}"[:120]
        if use_host_net:
            port = int(self._host_adb_port or (self.console_port + 1 if self.console_port is not None else self.adb_port))
        else:
            mapped = self.docker(["docker", "port", self.container, f"{self.adb_port}/tcp"])
            port = int((mapped.stdout or "").strip().splitlines()[0].rsplit(":", 1)[1])
        if self._custom_guest_factory:
            self._guest = self.guest_factory(port)
        elif use_host_net and self.console_port is not None:
            self._guest = AdbGuest("127.0.0.1", port, serial=f"emulator-{self.console_port}")
        else:
            self._guest = self.guest_factory(port)
        deadline = started + self.boot_timeout
        while self.clock() < deadline:
            if self._abort_event is not None and self._abort_event.is_set():
                self.stop()
                raise EnvironmentError_(f"{self.name}: aborted during boot")
            if self._guest.ready():
                break
            inspect = self.docker(["docker", "inspect", "-f", "{{.State.Running}}", self.container])
            if inspect.returncode == 0 and inspect.stdout.strip() == "false":
                raise EnvironmentError_(f"{self.name}: container {self.container} exited during boot")
            if self._abort_event is not None and self.sleep is time.sleep:
                if self._abort_event.wait(timeout=1.0):
                    self.stop()
                    raise EnvironmentError_(f"{self.name}: aborted during boot")
            else:
                self.sleep(1.0)
        else:
            raise EnvironmentError_(f"{self.name}: adb guest not ready after {self.boot_timeout}s")
        from .x11 import decode_png
        png = self._guest.screencap()
        self.screen = decode_png(png)[:2]
        self._evidence = {
            "environment": self.name,
            "os": self.os_name,
            "backend": self.backend,
            "image": self.image,
            "container": self.container,
            "adb_port": port,
            **({"host_network": True} if use_host_net else {}),
            **({"console_port": self.console_port} if self.console_port is not None else {}),
            **({"grpc_port": self.grpc_port} if self.grpc_port is not None else {}),
            "boot_seconds": round(self.clock() - started, 1),
            "screen": list(self.screen),
            "guest_channel": self._guest.describe(),
        }
        return dict(self._evidence)

    def observe(self, max_width: int | None = None):
        if self._guest is None:
            raise EnvironmentError_("environment not started")
        from .x11 import shrink
        png, screen, shown = shrink(self._guest.screencap(), max_width)
        self.screen = screen
        return png, screen, shown

    def act(self, action: Action, shown: tuple[int, int]) -> None:
        if self._guest is None:
            raise EnvironmentError_("environment not started")
        gw, gh = self.screen
        if action.kind in {"click", "double_click", "triple_click", "right_click", "scroll"}:
            x = min(max(0, gw - 1), int(action.x * gw / max(1, shown[0])))
            y = min(max(0, gh - 1), int(action.y * gh / max(1, shown[1])))
            if action.kind == "scroll":
                dy = -350 if (action.amount or 3) > 0 else 350
                y2 = max(0, min(gh - 1, y + dy))
                res = self._guest.run(f"input swipe {x} {y} {x} {y2} 250", timeout=30)
            elif action.kind == "right_click":
                res = self._guest.run(f"input swipe {x} {y} {x} {y} 600", timeout=30)
            else:
                taps = {"double_click": 2, "triple_click": 3}.get(action.kind, 1)
                res = CommandResult(0, "")
                for _ in range(taps):
                    res = self._guest.run(f"input tap {x} {y}", timeout=30)
                    if res.returncode != 0:
                        break
            if res.returncode != 0:
                raise EnvironmentError_(f"android action {action.kind} failed: {res.stderr[:200]}")
        elif action.kind == "type":
            res = self._guest.run(f"input text {_android_escape_text(action.text or '')}", timeout=30)
            if res.returncode != 0:
                raise EnvironmentError_(f"android type failed: {res.stderr[:200]}")
        elif action.kind == "key":
            for k in action.keys:
                code = _ANDROID_KEYEVENTS.get(k.lower())
                if code is not None:
                    res = self._guest.run(f"input keyevent {code}", timeout=30)
                    if res.returncode != 0:
                        raise EnvironmentError_(f"android key {k} failed: {res.stderr[:200]}")
        elif action.kind == "wait":
            self.sleep(2.0)

    def save_ready_snapshot(self, tag: str = "ready") -> dict:
        if self._guest is None:
            raise EnvironmentError_("environment not started")
        if self.backend != "kvm":
            raise EnvironmentError_("AVD snapshots require backend='kvm' (Redroid containers reset via fresh container)")
        safe = validate_snapshot_tag(tag)
        res = self._guest.emu("avd", "snapshot", "save", safe)
        if res.returncode != 0:
            raise EnvironmentError_(f"avd snapshot save {safe} failed: {res.stderr[:200]}")
        return {"tag": safe, "backend": self.backend, "output": res.stdout.strip()}

    def reset_to_snapshot(self, tag: str = "ready") -> dict:
        if self._guest is None:
            raise EnvironmentError_("environment not started")
        if self.backend != "kvm":
            raise EnvironmentError_("AVD snapshots require backend='kvm'")
        safe = validate_snapshot_tag(tag)
        res = self._guest.emu("avd", "snapshot", "load", safe)
        if res.returncode != 0:
            raise EnvironmentError_(f"avd snapshot load {safe} failed: {res.stderr[:200]}")
        return {"tag": safe, "backend": self.backend, "output": res.stdout.strip()}

    @property
    def guest(self) -> GuestChannel:
        if self._guest is None:
            raise EnvironmentError_("environment not started")
        return self._guest

    def guest_endpoint(self) -> tuple[str, int]:
        """Return the ``(host, adb_port)`` endpoint for official ADB-backed evaluators."""
        if self._guest is None:
            raise EnvironmentError_("environment not started")
        return (self._guest.host, int(self._guest.port))

    def stop(self) -> dict:
        if self.container:
            self.docker(["docker", "rm", "-f", "-v", self.container])
            self._evidence["removed"] = True
            self.container = None
        _release_reserved_ports(
            p for p in (self.console_port, self._host_adb_port, self.grpc_port) if p is not None
        )
        self.console_port = None
        self._host_adb_port = None
        self.grpc_port = None
        return dict(self._evidence)

    def evidence(self) -> dict:
        return dict(self._evidence)


ENVIRONMENT_CLASSES = {"windows": WindowsVM, "macos": MacOSVM, "linux": LinuxVM, "android": AndroidEnvironment}


def kvm_available() -> bool:
    """KVM usable by containers on this host: Linux with /dev/kvm (Docker Desktop VMs on Apple M1/M2 have none)."""
    import platform as _platform
    return _platform.system() == "Linux" and Path("/dev/kvm").exists()


def redroid_available() -> bool:
    """Redroid containers require a Linux host kernel with Android binder support."""
    import platform as _platform
    return _platform.system() == "Linux" and (Path("/dev/binderfs").exists() or Path("/dev/binder").exists())


def choose_backend(spec: dict, *, kvm: bool | None = None, tart: bool | None = None,
                   redroid: bool | None = None) -> str:
    """First backend in ``spec["backends"]`` this host can run; ``vm`` needs KVM, ``container`` needs only Docker."""
    if "backends" not in spec:
        return "vm"  # configs without a backend list keep the VM runtime they name
    kvm = kvm_available() if kvm is None else kvm
    for backend in spec["backends"]:
        if backend == "vm" and kvm:
            return "vm"
        if backend == "tart":
            if tart is None:
                from .tart import tart_available
                tart = tart_available()
            if tart:
                return "tart"
        if backend == "container":
            return "container"
        if backend == "redroid":
            if redroid is None:
                redroid = redroid_available()
            if redroid:
                return "redroid"
    raise EnvironmentError_(f"no desktop backend for this host among {spec.get('backends', ['vm'])} (KVM: {kvm})")


def load_layers(config: dict) -> dict[str, LayerSpec]:
    return {name: layer_from_dict({"name": name, **spec}) for name, spec in config["layers"].items()}


def environment_from_config(config: dict, env_name: str, *, top_layer: str | None = None, **overrides):
    """Build an environment from ``configs/platforms/desktop.json``."""
    spec = config["environments"][env_name]
    if spec.get("os") == "android":
        backend = overrides.pop("backend", None) or choose_backend(spec)
        eff_backend = "kvm" if backend == "vm" else backend
        image = overrides.pop("image", None) or (
            spec.get("redroid", {}).get("image") if eff_backend == "redroid"
            else config["runtimes"][spec["runtime"]]["image"]
        )
        return AndroidEnvironment(
            name=env_name,
            image=image,
            backend=eff_backend,
            resources=Resources(**spec.get("resources", {})),
            network=NetworkPolicy(network=spec.get("network", "dynbench-egress")),
            boot_timeout=spec.get("boot_timeout", 300),
            options=spec.get("options", {}),
            **{k: v for k, v in overrides.items() if k in ("docker", "sleep", "clock", "guest_factory")},
        )
    backend = overrides.pop("backend", None) or choose_backend(spec)
    if backend == "tart":
        from .tart import TartMacDesktop
        tart = spec["tart"]
        return TartMacDesktop(name=env_name, base_vm=tart["base_vm"], image=tart.get("image"), user=tart.get("user", "admin"),
                              password=tart.get("password", "admin"), resources=Resources(**spec.get("resources", {})),
                              boot_timeout=tart.get("boot_timeout", 600), options=spec.get("options", {}))
    if backend == "container":
        container = spec["container"]
        return ContainerDesktop(name=env_name, image=container["image"], os_name=spec["os"],
                                resources=Resources(**spec.get("resources", {})),
                                boot_timeout=container.get("boot_timeout", 300), options=spec.get("options", {}),
                                **{k: v for k, v in overrides.items() if k in ("docker", "sleep", "clock", "guest_factory")})
    cls = ENVIRONMENT_CLASSES[spec["os"]]
    chain = overrides.pop("chain", None) or DiskChain(load_layers(config))
    res = spec.get("resources", {})
    kwargs = dict(name=env_name, image=config["runtimes"][spec["runtime"]]["image"],
                  top_layer=top_layer or spec["default_layer"], chain=chain,
                  run_root=config.get("run_root", "${DYNBENCH_IMAGES}/runs"),
                  resources=Resources(**res), network=NetworkPolicy(network=spec.get("network", "dynbench-egress")),
                  extra_qemu_args=tuple(spec.get("extra_qemu_args", ())), boot_timeout=spec.get("boot_timeout", 900),
                  options=spec.get("options", {}))
    kwargs.update(overrides)
    return cls(**kwargs)


class WarmVMPool:
    """Opt-in background pre-boot pool for desktop VMs with strict per-task CoW overlay isolation.

    Pre-boots the next clean ``DesktopEnvironment`` (with its own fresh CoW overlay disk, run
    directory, loopback ports, and container) on a background thread while the current episode runs.
    Used VMs are ALWAYS torn down via ``vm.stop()`` on ``release()`` — never reused across tasks —
    and ``close()`` guarantees zero leftover containers across ready, checked-out, and in-flight VMs.
    """

    def __init__(
        self,
        factory: Callable[[], DesktopEnvironment],
        *,
        max_warm: int = 1,
        run_id_prefix: str = "warm",
        auto_replenish: bool = True,
        max_total_starts: int | None = None,
        verify_health: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if type(max_warm) is not int or not (1 <= max_warm <= 4):
            raise ValueError("max_warm must be an integer between 1 and 4")
        if not _SAFE_RUN.fullmatch(run_id_prefix):
            raise ValueError(f"unsafe run_id_prefix {run_id_prefix!r}")
        if max_total_starts is not None and (type(max_total_starts) is not int or max_total_starts < 1):
            raise ValueError("max_total_starts must be a positive integer or None")
        self._factory = factory
        self.max_warm = max_warm
        self.run_id_prefix = run_id_prefix[:40]
        self.auto_replenish = bool(auto_replenish)
        self.max_total_starts = max_total_starts
        self.verify_health = bool(verify_health)
        self.clock = clock

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._abort_event = threading.Event()
        self._ready: deque[tuple[DesktopEnvironment, dict, str]] = deque()
        self._checked_out: set[DesktopEnvironment] = set()
        self._inflight_vms: dict[str, DesktopEnvironment] = {}
        self._threads: list[threading.Thread] = []
        self._inflight = 0
        self._waiters = 0
        self._seq = 0
        self._started = 0
        self._hits = 0
        self._misses = 0
        self._failed_preboots = 0
        self._evicted_unhealthy = 0
        self._stopped_inflight = 0
        self._last_error: BaseException | None = None
        self._closed = False
        atexit.register(self.close)

    def _next_run_id_locked(self) -> str:
        self._seq += 1
        return f"{self.run_id_prefix}-{self._seq}-{uuid.uuid4().hex[:8]}"

    def _can_start_more_locked(self) -> bool:
        if self._closed:
            return False
        if self.max_total_starts is not None and self._started >= self.max_total_starts:
            return False
        return True

    def _launch_preboot_locked(self, *, max_pending: int | None = None) -> bool:
        if not self._can_start_more_locked():
            return False
        limit = self.max_warm if max_pending is None else max_pending
        if len(self._ready) + self._inflight >= limit:
            return False
        run_id = self._next_run_id_locked()
        self._started += 1
        self._inflight += 1
        thread = threading.Thread(
            target=self._preboot_worker,
            args=(run_id,),
            name=f"dynbench-warm-vm-{run_id}",
            daemon=True,
        )
        self._threads = [t for t in self._threads if t.is_alive()]
        self._threads.append(thread)
        thread.start()
        return True

    def _safe_stop_vm(self, vm: DesktopEnvironment, context: str) -> bool:
        try:
            vm.stop()
            return True
        except Exception as exc:
            logger.warning("WarmVMPool failed to stop VM (%s): %s", context, exc)
            return False

    def _preboot_worker(self, run_id: str) -> None:
        vm: DesktopEnvironment | None = None
        try:
            with self._cond:
                if self._closed:
                    self._inflight -= 1
                    self._stopped_inflight += 1
                    self._cond.notify_all()
                    return
            vm = self._factory()
            if hasattr(vm, "_abort_event"):
                vm._abort_event = self._abort_event
            with self._cond:
                if self._closed:
                    self._inflight -= 1
                    self._stopped_inflight += 1
                    self._cond.notify_all()
                    return
                self._inflight_vms[run_id] = vm
            evidence = dict(vm.start(run_id))
            evidence["warm_run_id"] = run_id
        except Exception as exc:
            if vm is not None:
                self._safe_stop_vm(vm, f"preboot-error:{run_id}")
            with self._cond:
                self._inflight_vms.pop(run_id, None)
                self._inflight -= 1
                if self._closed:
                    self._stopped_inflight += 1
                else:
                    self._failed_preboots += 1
                    self._last_error = exc
                self._cond.notify_all()
            return
        except BaseException:
            if vm is not None:
                self._safe_stop_vm(vm, f"preboot-abort:{run_id}")
            with self._cond:
                self._inflight_vms.pop(run_id, None)
                self._inflight -= 1
                self._cond.notify_all()
            raise

        discard = False
        with self._cond:
            self._inflight_vms.pop(run_id, None)
            self._inflight -= 1
            if self._closed:
                discard = True
                self._stopped_inflight += 1
            else:
                self._ready.append((vm, evidence, run_id))
            self._cond.notify_all()
        if discard:
            self._safe_stop_vm(vm, f"closed-inflight:{run_id}")

    def _is_vm_healthy(self, vm: DesktopEnvironment) -> bool:
        if not self.verify_health:
            return True
        try:
            assert_running = getattr(vm, "_assert_running", None)
            if callable(assert_running) and getattr(vm, "container", None):
                assert_running()
            guest = getattr(vm, "_guest", None)
            if guest is not None and hasattr(guest, "ready"):
                return bool(guest.ready())
            return True
        except Exception as exc:
            logger.debug("WarmVMPool idle VM health check failed: %s", exc)
            return False

    def warmup(self, count: int | None = None) -> int:
        """Start up to ``count`` (default ``max_warm``) background pre-boot VMs."""
        target = self.max_warm if count is None else max(0, min(int(count), self.max_warm))
        launched = 0
        with self._cond:
            while launched < target and (len(self._ready) + self._inflight) < target:
                if not self._launch_preboot_locked():
                    break
                launched += 1
        return launched

    def _replenish_locked(self) -> None:
        if not self.auto_replenish:
            return
        while (len(self._ready) + self._inflight) < self.max_warm:
            if not self._launch_preboot_locked():
                break

    def acquire(self, *, timeout: float | None = None) -> tuple[DesktopEnvironment, dict]:
        """Return a ready, untouched fresh-CoW VM and its start evidence."""
        t0 = self.clock()
        deadline = None if timeout is None else (t0 + timeout)
        while True:
            candidate: tuple[DesktopEnvironment, dict, str] | None = None
            was_instant_hit = False
            with self._cond:
                if self._closed:
                    raise EnvironmentError_("WarmVMPool is closed")
                if self._ready:
                    candidate = self._ready.popleft()
                    was_instant_hit = True
                else:
                    self._waiters += 1
                    try:
                        failed_before = self._failed_preboots
                        while not self._ready and not self._closed:
                            target_pending = max(self.max_warm, self._waiters)
                            if (len(self._ready) + self._inflight) < target_pending:
                                launched = self._launch_preboot_locked(max_pending=target_pending)
                                if not launched and self._inflight == 0:
                                    if self._failed_preboots > failed_before:
                                        err = self._last_error
                                        raise EnvironmentError_(f"warm VM pre-boot failed: {err}") from err
                                    raise EnvironmentError_("WarmVMPool exhausted max_total_starts budget")
                            if self._inflight == 0:
                                if self._failed_preboots > failed_before:
                                    err = self._last_error
                                    raise EnvironmentError_(f"warm VM pre-boot failed: {err}") from err
                                raise EnvironmentError_("WarmVMPool exhausted max_total_starts budget")
                            if deadline is not None:
                                rem = deadline - self.clock()
                                if rem <= 0:
                                    raise EnvironmentError_("timed out waiting for warm VM pre-boot")
                                self._cond.wait(timeout=rem)
                            else:
                                self._cond.wait(timeout=0.5)
                            if not self._ready and self._inflight == 0 and self._failed_preboots > failed_before:
                                err = self._last_error
                                raise EnvironmentError_(f"warm VM pre-boot failed: {err}") from err
                        if self._closed:
                            raise EnvironmentError_("WarmVMPool closed while waiting for warm VM")
                        candidate = self._ready.popleft()
                    finally:
                        self._waiters -= 1

            vm, evidence, run_id = candidate
            if not self._is_vm_healthy(vm):
                self._safe_stop_vm(vm, f"unhealthy:{run_id}")
                with self._cond:
                    self._evicted_unhealthy += 1
                    self._replenish_locked()
                continue

            wait_s = round(self.clock() - t0, 3)
            with self._cond:
                if self._closed:
                    # Closed right as we validated health: stop immediately and never leak.
                    closed_race = True
                else:
                    closed_race = False
                    self._checked_out.add(vm)
                    if was_instant_hit:
                        self._hits += 1
                    else:
                        self._misses += 1
                    self._replenish_locked()
            if closed_race:
                self._safe_stop_vm(vm, f"closed-acquire:{run_id}")
                raise EnvironmentError_("WarmVMPool closed during acquire")
            evidence = {
                **evidence,
                "warm_pool_hit": was_instant_hit,
                "warm_wait_s": wait_s,
                "warm_run_id": run_id,
            }
            return vm, evidence

    def release(self, vm: DesktopEnvironment) -> dict:
        """Stop and destroy a used VM (guarantees fresh CoW overlay for the next task)."""
        with self._cond:
            self._checked_out.discard(vm)
        return vm.stop()

    @contextlib.contextmanager
    def checkout(self, *, timeout: float | None = None) -> Iterator[tuple[DesktopEnvironment, dict]]:
        """Context manager acquiring a fresh warm VM and unconditionally tearing it down on exit."""
        vm, evidence = self.acquire(timeout=timeout)
        try:
            yield vm, evidence
        finally:
            self.release(vm)

    def stats(self) -> dict[str, int | bool]:
        with self._lock:
            return {
                "ready": len(self._ready),
                "inflight": self._inflight,
                "checked_out": len(self._checked_out),
                "started": self._started,
                "hits": self._hits,
                "misses": self._misses,
                "failed_preboots": self._failed_preboots,
                "evicted_unhealthy": self._evicted_unhealthy,
                "stopped_inflight": self._stopped_inflight,
                "closed": self._closed,
            }

    def close(self, *, join_timeout: float = 30.0) -> dict[str, int]:
        """Stop all ready, checked-out, and in-flight VMs so zero containers remain."""
        with self._cond:
            self._closed = True
            self._abort_event.set()
            ready_vms = [vm for vm, _, _ in self._ready]
            self._ready.clear()
            checked_out_vms = list(self._checked_out)
            self._checked_out.clear()
            threads = list(self._threads)
            self._cond.notify_all()

        stopped_ready = sum(1 for vm in ready_vms if self._safe_stop_vm(vm, "close-ready"))
        stopped_checked_out = sum(1 for vm in checked_out_vms if self._safe_stop_vm(vm, "close-checked-out"))

        deadline = time.monotonic() + max(0.5, join_timeout)
        for thread in threads:
            if thread.is_alive() and thread is not threading.current_thread():
                rem = max(0.05, deadline - time.monotonic())
                thread.join(timeout=rem)

        # Drain anything that raced before closing or remained stuck in-flight past join_timeout.
        with self._lock:
            stragglers = [vm for vm, _, _ in self._ready]
            self._ready.clear()
            stuck_inflight = list(self._inflight_vms.values())
            self._inflight_vms.clear()
            stopped_inflight = self._stopped_inflight
            total_started = self._started
            hits = self._hits
            misses = self._misses
        stopped_ready += sum(1 for vm in stragglers if self._safe_stop_vm(vm, "close-straggler"))
        stopped_inflight += sum(1 for vm in stuck_inflight if self._safe_stop_vm(vm, "close-inflight-stuck"))

        atexit.unregister(self.close)

        return {
            "stopped_ready": stopped_ready,
            "stopped_checked_out": stopped_checked_out,
            "stopped_inflight": stopped_inflight,
            "total_started": total_started,
            "hits": hits,
            "misses": misses,
        }

    def __enter__(self) -> "WarmVMPool":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False


def warm_vm_pool_key(vm: DesktopEnvironment) -> tuple[str, str, str, tuple[tuple[str, str], ...]]:
    """Canonical pool key ``(os_name, layer_or_backend, image, runtime_env_extra)`` for ``WarmVMPoolRegistry``."""
    if isinstance(vm, AndroidEnvironment):
        extra_items: list[tuple[str, str]] = [
            (str(k), str(v)) for k, v in (vm.options.get("env") or {}).items()
        ]
        avd_dir = vm.options.get("avd_dir")
        if avd_dir:
            extra_items.append(("__avd_dir__", str(avd_dir)))
        return (vm.os_name, f"android-{vm.backend}", vm.image, tuple(sorted(extra_items)))
    extra = vm.options.get("runtime_env_extra") or {}
    canonical_extra = tuple(sorted((str(k), str(v)) for k, v in extra.items()))
    return (vm.os_name, vm.top_layer, vm.image, canonical_extra)


class WarmVMLease(DesktopEnvironment):
    """Per-episode ``DesktopEnvironment`` proxy backed by a single fresh CoW VM from ``WarmVMPool``.

    Acquires an untouched pre-booted VM inside ``start(run_id)`` and unconditionally destroys it via
    ``pool.release(vm)`` (``vm.stop()``) on ``stop()`` (idempotent). Never reuses a VM across episodes.
    """

    def __init__(
        self,
        pool: WarmVMPool,
        template: DesktopEnvironment,
        *,
        acquire_timeout: float | None = None,
    ) -> None:
        self._pool = pool
        self._template = template
        self._acquire_timeout = acquire_timeout
        self._vm: DesktopEnvironment | None = None
        self._evidence: dict = {}
        self._release_lock = threading.Lock()
        self._released = False
        self.os_name = getattr(template, "os_name", "abstract")

    def _target(self) -> DesktopEnvironment:
        return self._vm if self._vm is not None else self._template

    def __getattr__(self, name: str):
        return getattr(self._target(), name)

    def start(self, run_id: str) -> dict:
        if self._vm is not None:
            return dict(self._evidence)
        vm, evidence = self._pool.acquire(timeout=self._acquire_timeout)
        self._vm = vm
        self._evidence = {**evidence, "episode_run_id": run_id}
        return dict(self._evidence)

    def observe(self, max_width: int | None = None):
        if self._vm is None:
            raise EnvironmentError_("environment not started")
        return self._vm.observe(max_width)

    def act(self, action: Action, shown: tuple[int, int]) -> None:
        if self._vm is None:
            raise EnvironmentError_("environment not started")
        self._vm.act(action, shown)

    @property
    def guest(self) -> GuestChannel:
        if self._vm is None:
            raise EnvironmentError_("environment not started")
        return self._vm.guest

    def guest_endpoint(self) -> tuple[str, int]:
        if self._vm is None:
            raise EnvironmentError_("environment not started")
        return self._vm.guest_endpoint()

    def stop(self) -> dict:
        with self._release_lock:
            if self._released:
                return {"container_removed": True, "already_stopped": True}
            self._released = True
            vm = self._vm
            self._vm = None
        if vm is None:
            return {"container_removed": False, "run_dir_removed": False, "never_started": True}
        return self._pool.release(vm)

    def evidence(self) -> dict:
        return dict(self._evidence)


class WarmVMPoolRegistry:
    """Thread-safe run-scoped registry of ``WarmVMPool`` instances keyed by VM specification."""

    def __init__(self, *, max_warm: int = 1, max_total_starts: int | None = None) -> None:
        if type(max_warm) is not int or not (1 <= max_warm <= 4):
            raise ValueError("max_warm must be an integer between 1 and 4")
        self.max_warm = max_warm
        self.max_total_starts = max_total_starts
        self._lock = threading.Lock()
        self._pools: dict[tuple, WarmVMPool] = {}
        self._closed = False
        atexit.register(self.close)

    def get_or_create(
        self,
        key: tuple,
        factory: Callable[[], DesktopEnvironment],
        *,
        run_id_prefix: str = "warm",
        max_warm: int | None = None,
        max_total_starts: int | None = None,
    ) -> WarmVMPool:
        with self._lock:
            if self._closed:
                raise EnvironmentError_("WarmVMPoolRegistry is closed")
            pool = self._pools.get(key)
            if pool is None:
                eff_max_warm = self.max_warm if max_warm is None else max_warm
                eff_max_starts = self.max_total_starts if max_total_starts is None else max_total_starts
                pool = WarmVMPool(
                    factory,
                    max_warm=eff_max_warm,
                    run_id_prefix=run_id_prefix,
                    auto_replenish=True,
                    max_total_starts=eff_max_starts,
                )
                self._pools[key] = pool
            return pool

    def pools(self) -> dict[tuple, WarmVMPool]:
        with self._lock:
            return dict(self._pools)

    def close(self, *, join_timeout: float = 30.0) -> dict[tuple, dict[str, int]]:
        with self._lock:
            self._closed = True
            items = list(self._pools.items())
            self._pools.clear()
        summaries: dict[tuple, dict[str, int]] = {}
        for key, pool in items:
            summaries[key] = pool.close(join_timeout=join_timeout)
        atexit.unregister(self.close)
        return summaries

    def __enter__(self) -> "WarmVMPoolRegistry":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False
