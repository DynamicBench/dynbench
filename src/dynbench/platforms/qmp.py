"""Hypervisor-level observation and input through the QEMU Machine Protocol.

Every desktop guest (Windows, macOS, Linux) is driven the same way: QMP
``screendump`` for screenshots and ``send-key`` / ``input-send-event`` for
keyboard and an absolute USB tablet. Nothing has to be installed in the guest
for the agent loop, so the action channel is identical across operating systems.
Standard library only.
"""
from __future__ import annotations

import json
import os
import re
import socket
import struct
import time
import zlib
from pathlib import Path

from .actions import Action, text_to_keystrokes

_SAFE_SNAPSHOT_TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def validate_snapshot_tag(tag: str) -> str:
    if not isinstance(tag, str) or not _SAFE_SNAPSHOT_TAG.fullmatch(tag):
        raise QMPError(f"unsafe VM snapshot tag {tag!r}")
    return tag


class QMPError(RuntimeError):
    pass


# Linux caps AF_UNIX paths at 107 bytes; per-run directories can exceed that.
UNIX_PATH_MAX = 107


def connect_unix(sock: socket.socket, path: str) -> None:
    """Connect to a Unix socket, going through a directory fd when the path is too long."""
    if len(os.fsencode(path)) <= UNIX_PATH_MAX:
        sock.connect(path)
        return
    directory, name = os.path.split(path)
    fd = os.open(directory, os.O_RDONLY)
    try:
        sock.connect(f"/proc/self/fd/{fd}/{name}")
    finally:
        os.close(fd)


class QMPClient:
    def __init__(self, socket_path: str, timeout: float = 30.0, connector=None):
        self.socket_path = socket_path
        self.timeout = timeout
        self._connector = connector
        self._file = None

    def connect(self) -> "QMPClient":
        if self._connector is not None:
            self._file = self._connector(self.socket_path)
        else:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.settimeout(self.timeout)
                connect_unix(sock, self.socket_path)
                self._file = sock.makefile("rw")
            finally:
                sock.close()
        try:
            greeting = json.loads(self._file.readline())
            if "QMP" not in greeting:
                raise QMPError("not a QMP endpoint")
            self.command("qmp_capabilities")
        except BaseException:
            self.close()
            raise
        return self

    def __enter__(self) -> "QMPClient":
        return self.connect()

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            finally:
                self._file = None

    def command(self, name: str, **arguments):
        if self._file is None:
            raise QMPError("not connected")
        payload = {"execute": name}
        if arguments:
            payload["arguments"] = arguments
        self._file.write(json.dumps(payload) + "\n")
        self._file.flush()
        while True:
            line = self._file.readline()
            if not line:
                raise QMPError("QMP connection closed")
            msg = json.loads(line)
            if "error" in msg:
                raise QMPError(msg["error"].get("desc", "QMP error"))
            if "return" in msg:
                return msg["return"]

    # -- input -----------------------------------------------------------------
    def send_keys(self, qcodes, hold_ms: int = 80) -> None:
        self.command("send-key", keys=[{"type": "qcode", "data": k} for k in qcodes],
                     **{"hold-time": hold_ms})

    def move(self, x: int, y: int, width: int, height: int) -> None:
        ax = int(x * 32767 / max(1, width - 1))
        ay = int(y * 32767 / max(1, height - 1))
        self.command("input-send-event", events=[{"type": "abs", "data": {"axis": "x", "value": ax}},
                                                {"type": "abs", "data": {"axis": "y", "value": ay}}])

    def button(self, button: str, down: bool) -> None:
        self.command("input-send-event", events=[{"type": "btn", "data": {"down": down, "button": button}}])

    def screendump(self, guest_path: str) -> None:
        self.command("screendump", filename=guest_path)

    # -- live memory + disk snapshots (2-5s task reset across Linux/Windows/macOS VMs) --
    def hmp(self, command_line: str) -> str:
        out = self.command("human-monitor-command", **{"command-line": command_line})
        return str(out or "")

    def save_snapshot(self, tag: str) -> str:
        safe = validate_snapshot_tag(tag)
        out = self.hmp(f"savevm {safe}")
        if "error" in out.lower():
            raise QMPError(f"savevm {safe} failed: {out.strip()}")
        return out

    def load_snapshot(self, tag: str) -> str:
        safe = validate_snapshot_tag(tag)
        out = self.hmp(f"loadvm {safe}")
        if "error" in out.lower() or "could not find" in out.lower():
            raise QMPError(f"loadvm {safe} failed: {out.strip()}")
        return out

    def delete_snapshot(self, tag: str) -> str:
        safe = validate_snapshot_tag(tag)
        out = self.hmp(f"delvm {safe}")
        if "error" in out.lower():
            raise QMPError(f"delvm {safe} failed: {out.strip()}")
        return out

    def list_snapshots(self) -> str:
        return self.hmp("info snapshots")


class QMPDriver:
    """Execute unified actions on a guest through a connected QMPClient.

    ``host_dir``/``guest_dir`` map the directory QEMU writes screendumps into
    (inside the container) to the same bind-mounted directory on the host.
    """

    def __init__(self, client: QMPClient, host_dir: str, guest_dir: str, sleep=time.sleep,
                 type_delay: float = 0.06):
        self.client = client
        self.host_dir = host_dir
        self.guest_dir = guest_dir
        self.sleep = sleep
        self.type_delay = type_delay
        self.screen = (0, 0)

    def screenshot(self, max_width: int | None = None) -> tuple[bytes, tuple[int, int], tuple[int, int]]:
        """Return (png_bytes, guest_size, shown_size)."""
        name = f"shot-{os.getpid()}-{time.monotonic_ns()}.ppm"
        self.client.screendump(os.path.join(self.guest_dir, name))
        host_path = Path(self.host_dir) / name
        for _ in range(50):
            if host_path.exists() and host_path.stat().st_size > 15:
                break
            self.sleep(0.1)
        data = host_path.read_bytes()
        try:
            host_path.unlink()
        except OSError:
            pass
        width, height, pixels = parse_ppm(data)
        self.screen = (width, height)
        shown = (width, height)
        if max_width and width > max_width:
            shown = (max_width, int(height * max_width / width))
            pixels = resize_nearest(pixels, width, height, *shown)
        return encode_png(pixels, *shown), (width, height), shown

    def perform(self, action: Action, shown: tuple[int, int]) -> None:
        if action.kind in {"click", "double_click", "triple_click", "right_click", "scroll"}:
            gw, gh = self.screen
            x = min(gw - 1, int(action.x * gw / shown[0]))
            y = min(gh - 1, int(action.y * gh / shown[1]))
            self.client.move(x, y, gw, gh)
            self.sleep(0.15)
            if action.kind == "scroll":
                button = "wheel-up" if action.amount > 0 else "wheel-down"
                for _ in range(abs(action.amount) or 3):
                    self.client.button(button, True)
                    self.client.button(button, False)
                    self.sleep(0.05)
                return
            button = "right" if action.kind == "right_click" else "left"
            for _ in range({"double_click": 2, "triple_click": 3}.get(action.kind, 1)):
                self.client.button(button, True)
                self.sleep(0.06)
                self.client.button(button, False)
                self.sleep(0.06)
        elif action.kind == "type":
            for stroke in text_to_keystrokes(action.text or ""):
                self.client.send_keys(stroke, hold_ms=40)
                self.sleep(self.type_delay)
        elif action.kind == "key":
            self.client.send_keys(action.keys)
        elif action.kind == "wait":
            self.sleep(2.0)


def parse_ppm(data: bytes) -> tuple[int, int, bytes]:
    """Parse a binary P6 PPM (QEMU screendump default)."""
    if not data.startswith(b"P6"):
        raise QMPError("screendump is not a P6 PPM")
    fields, pos, n = [], 2, len(data)
    while len(fields) < 3:
        while pos < n and data[pos:pos + 1].isspace():
            pos += 1
        if pos >= n:
            raise QMPError("truncated PPM header")
        if data[pos:pos + 1] == b"#":
            nl = data.find(b"\n", pos)
            if nl < 0:
                raise QMPError("truncated PPM comment")
            pos = nl + 1
            continue
        start = pos
        while pos < n and not data[pos:pos + 1].isspace():
            pos += 1
        if pos == start:
            raise QMPError("truncated PPM header")
        try:
            fields.append(int(data[start:pos]))
        except ValueError as exc:
            raise QMPError("invalid PPM header field") from exc
    width, height, maxval = fields
    if maxval != 255:
        raise QMPError("unsupported PPM depth")
    pos += 1
    pixels = data[pos:pos + width * height * 3]
    if len(pixels) != width * height * 3:
        raise QMPError("truncated PPM")
    return width, height, pixels


def resize_nearest(pixels: bytes, width: int, height: int, new_w: int, new_h: int) -> bytes:
    cols = [int(i * width / new_w) * 3 for i in range(new_w)]
    out = bytearray()
    for j in range(new_h):
        row = int(j * height / new_h) * width * 3
        src = pixels[row:row + width * 3]
        out.extend(b"".join(src[c:c + 3] for c in cols))
    return bytes(out)


def encode_png(pixels: bytes, width: int, height: int) -> bytes:
    stride = width * 3
    raw = b"".join(b"\x00" + pixels[r * stride:(r + 1) * stride] for r in range(height))

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")
