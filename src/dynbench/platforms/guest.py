"""Verifier-only command channels into a guest.

The agent never uses these channels (it only gets QMP screenshots and input).
They exist so task setup and graders can inspect guest state:

* ``HttpGuest`` -- the OSWorld-compatible guest server (``POST /execute``,
  ``POST /file``) shipped in the Windows base layer (WAA server) and in the
  OSWorld Ubuntu image.
* ``SshGuest``  -- key-based SSH for the macOS base layer.
"""
from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Sequence


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str = ""


class GuestChannel:
    kind = "abstract"

    def run(self, command: str, timeout: int = 120) -> CommandResult:
        raise NotImplementedError

    def ready(self) -> bool:
        try:
            return self.run("echo dynbench-ready", timeout=15).stdout.strip().endswith("dynbench-ready")
        except Exception:
            return False

    def describe(self) -> dict:
        return {"kind": self.kind}


Opener = Callable[[urllib.request.Request, float], bytes]


def _urlopen(request: urllib.request.Request, timeout: float) -> bytes:
    # The guest server is reached directly on the private Docker network; never via a proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as resp:
        return resp.read()


class HttpGuest(GuestChannel):
    kind = "http-guest-server"

    def __init__(self, host: str, port: int = 5000, opener: Opener | None = None):
        self.host = host
        self.port = port
        self.opener = opener or _urlopen

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def run(self, command: str, timeout: int = 120) -> CommandResult:
        body = json.dumps({"command": command, "shell": True}).encode()
        req = urllib.request.Request(self.base_url + "/execute", data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            data = json.loads(self.opener(req, timeout + 10))
        except urllib.error.HTTPError as exc:
            return CommandResult(-1, "", f"http {exc.code}")
        return CommandResult(int(data.get("returncode", -1) if data.get("status") == "success" else -1),
                             data.get("output", "") or "", data.get("error", data.get("message", "")) or "")

    def read_file(self, path: str) -> bytes | None:
        body = urllib.parse.urlencode({"file_path": path}).encode()
        req = urllib.request.Request(self.base_url + "/file", data=body, method="POST")
        try:
            return self.opener(req, 60)
        except urllib.error.HTTPError:
            return None

    def describe(self) -> dict:
        return {"kind": self.kind, "endpoint": self.base_url}


SshRunner = Callable[..., subprocess.CompletedProcess]


def _ssh_runner(cmd: Sequence[str], timeout: int, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, input=stdin)


class SshGuest(GuestChannel):
    kind = "ssh"

    def __init__(self, host: str, port: int, user: str, key_file: str, runner: SshRunner | None = None):
        self.host, self.port, self.user, self.key_file = host, port, user, key_file
        self.runner = runner or _ssh_runner

    def argv(self, command: str, connect_timeout: int = 15) -> list[str]:
        return ["ssh", "-i", self.key_file, "-p", str(self.port), "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
                "-o", f"ConnectTimeout={connect_timeout}", f"{self.user}@{self.host}", command]

    def run(self, command: str, timeout: int = 120, stdin: str | None = None) -> CommandResult:
        """Run a guest command; ``stdin`` (e.g. a sudo password) is piped, never logged."""
        try:
            proc = self.runner(self.argv(command), timeout) if stdin is None else \
                self.runner(self.argv(command), timeout, stdin)
        except subprocess.TimeoutExpired:
            return CommandResult(-1, "", "timeout")
        return CommandResult(proc.returncode, proc.stdout or "", proc.stderr or "")

    def describe(self) -> dict:
        return {"kind": self.kind, "endpoint": f"{self.user}@{self.host}:{self.port}"}


def _adb_bytes_runner(cmd: Sequence[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), capture_output=True, timeout=timeout)


class AdbGuest(GuestChannel):
    """Verifier-only ADB channel for Android KVM AVD and Redroid containers."""

    kind = "adb"

    def __init__(self, host: str, port: int = 5555, *, binary: str = "adb", serial: str | None = None,
                 runner: SshRunner | None = None, bytes_runner=None):
        self.host = host
        self.port = int(port)
        self.binary = binary
        self._serial = serial
        self.runner = runner or _ssh_runner
        self.bytes_runner = bytes_runner or _adb_bytes_runner

    @property
    def serial(self) -> str:
        return self._serial or f"{self.host}:{self.port}"

    def connect(self, timeout: int = 15) -> CommandResult:
        cmd = [self.binary, "start-server"] if self.serial.startswith("emulator-") else [self.binary, "connect", self.serial]
        try:
            proc = self.runner(cmd, timeout)
        except subprocess.TimeoutExpired:
            return CommandResult(-1, "", "timeout")
        return CommandResult(proc.returncode, proc.stdout or "", proc.stderr or "")

    def run(self, command: str, timeout: int = 120) -> CommandResult:
        try:
            proc = self.runner([self.binary, "-s", self.serial, "shell", command], timeout)
        except subprocess.TimeoutExpired:
            return CommandResult(-1, "", "timeout")
        return CommandResult(proc.returncode, proc.stdout or "", proc.stderr or "")

    def emu(self, *args: str, timeout: int = 60) -> CommandResult:
        try:
            proc = self.runner([self.binary, "-s", self.serial, "emu", *args], timeout)
        except subprocess.TimeoutExpired:
            return CommandResult(-1, "", "timeout")
        return CommandResult(proc.returncode, proc.stdout or "", proc.stderr or "")

    def screencap(self, timeout: int = 30) -> bytes:
        proc = self.bytes_runner([self.binary, "-s", self.serial, "exec-out", "screencap", "-p"], timeout)
        if proc.returncode != 0 or not proc.stdout:
            raise RuntimeError(f"adb screencap failed: {(proc.stderr or b'')!r}")
        return bytes(proc.stdout)

    def ready(self) -> bool:
        try:
            self.connect(timeout=10)
            boot = self.run("getprop sys.boot_completed", timeout=15)
            if boot.returncode != 0 or boot.stdout.strip() != "1":
                return False
            return super().ready()
        except Exception:
            return False

    def describe(self) -> dict:
        return {"kind": self.kind, "endpoint": self.serial}
