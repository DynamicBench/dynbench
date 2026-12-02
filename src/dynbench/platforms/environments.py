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

import json
import os
import re
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

from .actions import Action
from .guest import GuestChannel, HttpGuest, SshGuest
from .layers import DiskChain, LayerSpec, layer_from_dict
from .paths import expand_path
from .qmp import QMPClient, QMPDriver

_DIGEST_IMAGE = re.compile(r"^[A-Za-z0-9._/:-]+@sha256:[0-9a-f]{64}$")
_SAFE_RUN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")
CTL_DIR = "/dynbench"


class EnvironmentError_(RuntimeError):
    pass


DockerRun = Callable[[Sequence[str]], subprocess.CompletedProcess]


def _docker(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=600)


def free_loopback_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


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

    def wait_desktop(self, deadline: float) -> None:
        if not self.desktop_ready_command:
            return
        while self._guest.run(self.desktop_ready_command, timeout=30).returncode != 0:
            self._assert_running()
            if self.clock() > deadline:
                raise EnvironmentError_("desktop session not ready before boot timeout")
            self.sleep(5)
        self.sleep(self.desktop_settle_s)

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
        for key, value in sorted(env.items()):
            argv += ["-e", f"{key}={value}"]
        argv.append(self.image)
        return argv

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
        self.ports = {}
        if self.guest_service_port:
            self.ports["guest"] = free_loopback_port()
        if self.viewer_port and self.network.publish_viewer:
            self.ports["viewer"] = free_loopback_port()
        argv = self.docker_run_argv(run_id)
        proc = self.docker(argv)
        if proc.returncode != 0:
            raise EnvironmentError_(f"docker run failed: {proc.stderr.strip()[:300]}")
        self.container = proc.stdout.strip()
        sock = self.run_dir / "ctl" / "qmp.sock"
        deadline = t0 + self.boot_timeout
        while not sock.exists():
            self._assert_running()
            if self.clock() > deadline:
                raise EnvironmentError_("QMP socket did not appear")
            self.sleep(2)
        if self.runtime_user_is_root:
            # QEMU runs as root inside the container; let the host harness user connect.
            self.docker(["docker", "exec", self.container, "chmod", "0666", f"{CTL_DIR}/qmp.sock"])
        client = self.qmp_factory(str(sock))
        self._driver = QMPDriver(client, host_dir=str(self.run_dir / "ctl"), guest_dir=CTL_DIR, sleep=self.sleep)
        self._guest = self.make_guest()
        while not self._guest.ready():
            self._assert_running()
            if self.clock() > deadline:
                raise EnvironmentError_("guest verifier channel not ready before boot timeout")
            self.sleep(5)
        channel_ready_s = round(self.clock() - t0, 1)
        if not self.build_layer:
            # A layer being built may not have a desktop session yet (that is what it adds).
            self.wait_desktop(deadline)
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

    def save_ready_snapshot(self, tag: str = "ready") -> dict:
        """Save a live QEMU RAM+disk snapshot at the logged-in desktop state for fast task resets."""
        if self._driver is None:
            raise EnvironmentError_("environment not started")
        t0 = self.clock()
        output = self._driver.client.save_snapshot(tag)
        return {"tag": tag, "elapsed_s": round(self.clock() - t0, 2), "output": output.strip()}

    def reset_to_snapshot(self, tag: str = "ready", *, verify_guest: bool = True) -> dict:
        """Restore a saved live QEMU RAM+disk snapshot (2-5s reset instead of cold OS boot)."""
        if self._driver is None or self._guest is None:
            raise EnvironmentError_("environment not started")
        t0 = self.clock()
        output = self._driver.client.load_snapshot(tag)
        self._driver.screen = (0, 0)
        if verify_guest:
            deadline = t0 + min(self.boot_timeout, 120)
            while not self._guest.ready():
                self._assert_running()
                if self.clock() > deadline:
                    raise EnvironmentError_(f"guest verifier channel not ready after restoring snapshot {tag!r}")
                self.sleep(1)
        return {"tag": tag, "elapsed_s": round(self.clock() - t0, 2), "output": output.strip()}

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
            except Exception:
                pass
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
        return dict(self._evidence)

    def evidence(self) -> dict:
        return dict(self._evidence)


ENVIRONMENT_CLASSES = {"windows": WindowsVM, "macos": MacOSVM, "linux": LinuxVM}


def kvm_available() -> bool:
    """KVM usable by containers on this host: Linux with /dev/kvm (Docker Desktop VMs on Apple M1/M2 have none)."""
    import platform as _platform
    return _platform.system() == "Linux" and Path("/dev/kvm").exists()


def choose_backend(spec: dict, *, kvm: bool | None = None, tart: bool | None = None) -> str:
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
    raise EnvironmentError_(f"no desktop backend for this host among {spec.get('backends', ['vm'])} (KVM: {kvm})")


def load_layers(config: dict) -> dict[str, LayerSpec]:
    return {name: layer_from_dict({"name": name, **spec}) for name, spec in config["layers"].items()}


def environment_from_config(config: dict, env_name: str, *, top_layer: str | None = None, **overrides):
    """Build an environment from ``configs/platforms/desktop.json``."""
    spec = config["environments"][env_name]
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
