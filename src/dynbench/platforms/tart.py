"""macOS desktops on Apple Silicon through tart (Apple's Virtualization.framework).

Each run APFS-clones a base VM (instant, copy-on-write), boots it headless, and removes it at the end, so
every task starts from the same clean macOS. Channels:

* commands / verifier checks: ``tart exec`` through the Tart Guest Agent (preinstalled in Cirrus Labs images);
* screen and input: the guest's built-in Screen Sharing over VNC with Apple authentication (``platforms.vnc``).

This is real macOS on its native architecture, closer to what users run than an x86 macOS in QEMU.
"""
from __future__ import annotations

import json
import platform as _platform
import shutil
import subprocess
import time
import uuid
from typing import Callable

from .actions import Action, text_to_keystrokes
from .environments import DesktopEnvironment, EnvironmentError_, Resources
from .guest import CommandResult, GuestChannel

CHANNEL = "VNC (macOS Screen Sharing)"


def tart_available() -> bool:
    return _platform.system() == "Darwin" and _platform.machine() == "arm64" and shutil.which("tart") is not None


class TartExecGuest(GuestChannel):
    kind = "tart-exec"

    def __init__(self, vm: str, run: Callable = subprocess.run):
        self.vm, self._run = vm, run

    def run(self, command: str, timeout: int = 120) -> CommandResult:
        try:
            done = self._run(["tart", "exec", self.vm, "/bin/bash", "-lc", command], capture_output=True, text=True,
                             timeout=timeout + 15)
        except subprocess.TimeoutExpired:
            return CommandResult(-1, "", "timeout")
        return CommandResult(done.returncode, done.stdout or "", done.stderr or "")

    def describe(self) -> dict:
        return {"kind": self.kind}


# qcode -> VNC keysym names (same names as platforms.x11.KEYSYMS); on macOS "meta" is Command.
def _keysym(code: str) -> int:
    from .vnc import keysym_code
    from .x11 import KEYSYMS
    return keysym_code(KEYSYMS.get(code, code))


class TartMacDesktop(DesktopEnvironment):
    os_name = "macos"
    vm_backend = "tart"

    def __init__(self, *, name: str, base_vm: str, image: str | None = None, user: str = "admin", password: str = "admin",
                 resources: Resources | None = None, boot_timeout: int = 600, options: dict | None = None,
                 run: Callable = subprocess.run, popen: Callable = subprocess.Popen, vnc_factory=None,
                 sleep: Callable = time.sleep, clock: Callable = time.monotonic, **_ignored):
        self.name, self.base_vm, self.image, self.user, self.password = name, base_vm, image, user, password
        self.resources, self.boot_timeout, self.options = resources or Resources(), boot_timeout, dict(options or {})
        self._run, self._popen, self.sleep, self.clock = run, popen, sleep, clock
        self.vnc_factory = vnc_factory
        self.vm: str | None = None
        self._process = None
        self._guest: TartExecGuest | None = None
        self._vnc = None
        self.screen = (0, 0)
        self._evidence: dict = {}

    def _tart(self, *args, timeout: int = 300, check: bool = True):
        done = self._run(["tart", *args], capture_output=True, text=True, timeout=timeout)
        if check and done.returncode != 0:
            raise EnvironmentError_(f"tart {args[0]} failed: {(done.stderr or '')[-300:]}")
        return done

    def ensure_base(self) -> bool:
        """Create the local base VM from the pinned OCI image the first time (tart pulls it if it is not cached).

        Returns True when it had to be created. Each run then clones the base (copy-on-write) and deletes the clone.
        """
        listed = self._tart("list", "--format", "json", timeout=60, check=False)
        if listed.returncode != 0:
            # e.g. a shell running under Rosetta starts tart as x86_64: "Darwin VMs are only supported on Apple Silicon"
            raise EnvironmentError_(f"tart list failed: {(listed.stderr or '').strip()[-300:]} (run dynbench natively, "
                                    "or with `arch -arm64`, on Apple silicon)")
        try:
            names = {vm.get("Name") for vm in json.loads(listed.stdout or "[]")}
        except ValueError:
            names = set()
        if self.base_vm in names:
            return False
        if not self.image:
            raise EnvironmentError_(f"tart base VM {self.base_vm!r} does not exist and no image is configured to create it")
        self._tart("clone", self.image, self.base_vm, timeout=7200)
        return True

    def start(self, run_id: str) -> dict:
        started = self.clock()
        self.vm = f"dynbench-{run_id}-{uuid.uuid4().hex[:6]}"[:60]
        self.ensure_base()
        self._tart("clone", self.base_vm, self.vm)
        self._tart("set", self.vm, "--cpu", str(self.resources.cpus), "--memory", str(self.resources.ram_gb * 1024))
        self._process = self._popen(["tart", "run", "--no-graphics", "--no-audio", self.vm],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = started + self.boot_timeout
        ip = ""
        while self.clock() < deadline and not ip:
            ip = (self._tart("ip", self.vm, timeout=60, check=False).stdout or "").strip()
            if not ip:
                self.sleep(3)
        self._guest = TartExecGuest(self.vm, self._run)
        while self.clock() < deadline and self._guest.run("true", timeout=20).returncode != 0:
            self.sleep(3)
        if not ip or self.clock() >= deadline:
            raise EnvironmentError_(f"{self.name}: macOS guest not ready after {self.boot_timeout}s")
        factory = self.vnc_factory
        if factory is None:
            from .vnc import RFBClient
            factory = lambda host: RFBClient(host, 5900, user=self.user, password=self.password)  # noqa: E731
        while True:
            try:
                self._vnc = factory(ip)
                break
            except OSError:
                if self.clock() >= deadline:
                    raise
                self.sleep(3)
        self.screen = (self._vnc.width, self._vnc.height)
        self._evidence = {"vm_backend": self.vm_backend, "base_vm": self.base_vm, "vm": self.vm,
                          "boot_seconds": round(self.clock() - started, 1), "screen": list(self.screen),
                          "action_channel": CHANNEL, "observation": CHANNEL, "command_channel": "tart exec"}
        return dict(self._evidence)

    def observe(self, max_width: int | None = None):
        png, screen, shown = self._vnc.screenshot_png(max_width)
        self.screen = screen
        return png, screen, shown

    def act(self, action: Action, shown: tuple[int, int]) -> None:
        vnc = self._vnc
        if action.kind in ("click", "double_click", "triple_click", "right_click", "scroll"):
            x = min(self.screen[0] - 1, int(action.x * self.screen[0] / shown[0]))
            y = min(self.screen[1] - 1, int(action.y * self.screen[1] / shown[1]))
            vnc.pointer(x, y, 0)
            self.sleep(0.1)
            if action.kind == "scroll":
                mask = 8 if action.amount > 0 else 16
                for _ in range(abs(action.amount) or 3):
                    vnc.pointer(x, y, mask)
                    vnc.pointer(x, y, 0)
                return
            mask = 4 if action.kind == "right_click" else 1
            for _ in range({"double_click": 2, "triple_click": 3}.get(action.kind, 1)):
                vnc.pointer(x, y, mask)
                vnc.pointer(x, y, 0)
                self.sleep(0.06)
        elif action.kind in ("type", "key"):
            strokes = text_to_keystrokes(action.text or "") if action.kind == "type" else [tuple(action.keys)]
            for stroke in strokes:
                codes = [_keysym(c) for c in stroke]
                for code in codes:
                    vnc.key(code, True)
                for code in reversed(codes):
                    vnc.key(code, False)
                self.sleep(0.03)
        elif action.kind == "wait":
            self.sleep(2.0)

    @property
    def guest(self) -> GuestChannel:
        if self._guest is None:
            raise EnvironmentError_("environment not started")
        return self._guest

    def stop(self) -> dict:
        if self._vnc is not None:
            self._vnc.close()
            self._vnc = None
        if self.vm:
            self._tart("stop", self.vm, timeout=120, check=False)
            if self._process is not None:
                try:
                    self._process.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    self._process.kill()
            self._tart("delete", self.vm, timeout=120, check=False)
            self._evidence["removed"] = True
            self.vm = None
        return dict(self._evidence)

    def evidence(self) -> dict:
        return dict(self._evidence)
