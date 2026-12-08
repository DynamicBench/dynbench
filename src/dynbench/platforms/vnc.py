"""A small RFB (VNC) client: full-frame screenshots, pointer and key events.

Used where the hypervisor exposes no QMP-like channel: macOS guests (built-in Screen Sharing, Apple
authentication) and any desktop that runs a VNC server. Security types: None (1), VNC password (2) and
Apple Remote Desktop (30, Diffie-Hellman + AES-128). Types 2 and 30 need the optional ``cryptography``
package. Only the Raw encoding is requested, so no codec code is needed.
"""
from __future__ import annotations

import hashlib
import os
import socket
import struct

from .qmp import encode_png, resize_nearest

KEYSYM = {"Control_L": 0xFFE3, "Control_R": 0xFFE4, "Alt_L": 0xFFE9, "Alt_R": 0xFFEA, "Shift_L": 0xFFE1,
          "Shift_R": 0xFFE2, "Super_L": 0xFFEB, "Super_R": 0xFFEC, "Return": 0xFF0D, "Escape": 0xFF1B,
          "Tab": 0xFF09, "BackSpace": 0xFF08, "Delete": 0xFFFF, "Up": 0xFF52, "Down": 0xFF54, "Left": 0xFF51,
          "Right": 0xFF53, "Home": 0xFF50, "End": 0xFF57, "Prior": 0xFF55, "Next": 0xFF56, "Insert": 0xFF63,
          "Caps_Lock": 0xFFE5, "space": 0x20, "minus": 0x2D, "equal": 0x3D, "comma": 0x2C, "period": 0x2E,
          "slash": 0x2F, "backslash": 0x5C, "semicolon": 0x3B, "apostrophe": 0x27, "grave": 0x60,
          "bracketleft": 0x5B, "bracketright": 0x5D}
KEYSYM.update({f"F{i}": 0xFFBD + i for i in range(1, 13)})


def keysym_code(name: str) -> int:
    if name in KEYSYM:
        return KEYSYM[name]
    if len(name) == 1 and name.isprintable():
        return ord(name)
    raise ValueError(f"no keysym code for {name!r}")


class RFBError(RuntimeError):
    pass


def _vnc_des_key(password: str) -> bytes:
    # VNC uses the password's bytes, bit-reversed, as the DES key.
    raw = password.encode("latin-1")[:8].ljust(8, b"\0")
    return bytes(int(f"{b:08b}"[::-1], 2) for b in raw)


def vnc_auth_response(password: str, challenge: bytes) -> bytes:
    from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
    from cryptography.hazmat.primitives.ciphers import Cipher, modes
    key = _vnc_des_key(password)
    encryptor = Cipher(TripleDES(key * 3), modes.ECB()).encryptor()  # 3DES with K1=K2=K3 is single DES
    return encryptor.update(challenge) + encryptor.finalize()


def ard_auth_response(user: str, password: str, generator: int, prime: bytes, server_public: bytes,
                      private: int | None = None) -> bytes:
    """Apple Remote Desktop (type 30): DH shared secret -> MD5 -> AES-128-ECB over 64+64-byte credentials."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    p = int.from_bytes(prime, "big")
    x = private if private is not None else int.from_bytes(os.urandom(len(prime)), "big") % (p - 2) + 1
    public = pow(generator, x, p).to_bytes(len(prime), "big")
    shared = pow(int.from_bytes(server_public, "big"), x, p).to_bytes(len(prime), "big")
    key = hashlib.md5(shared).digest()
    def field(text: str) -> bytes:
        data = text.encode("utf-8")[:63] + b"\0"
        return data + os.urandom(64 - len(data))
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(field(user) + field(password)) + encryptor.finalize() + public


class RFBClient:
    def __init__(self, host: str, port: int, *, password: str | None = None, user: str | None = None,
                 timeout: float = 30.0, connect=socket.create_connection):
        self.sock = connect((host, port), timeout)
        try:
            self.sock.settimeout(timeout)
            self._handshake(password, user)
        except BaseException:
            self.close()
            raise

    # ---- low level
    def _recv(self, n: int) -> bytes:
        data = bytearray()
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise RFBError("connection closed")
            data += chunk
        return bytes(data)

    def _u8(self) -> int:
        return self._recv(1)[0]

    def _u32(self) -> int:
        return struct.unpack(">I", self._recv(4))[0]

    def _handshake(self, password, user) -> None:
        version = self._recv(12)
        if not version.startswith(b"RFB "):
            raise RFBError("not an RFB server")
        self.sock.sendall(b"RFB 003.008\n")
        types = list(self._recv(self._u8()))
        if not types:
            raise RFBError(self._recv(self._u32()).decode("utf-8", "replace"))
        if 1 in types and password is None:
            self.sock.sendall(b"\x01")
        elif 30 in types and user is not None and password is not None:
            self.sock.sendall(bytes([30]))
            generator, length = struct.unpack(">HH", self._recv(4))
            prime, server_public = self._recv(length), self._recv(length)
            self.sock.sendall(ard_auth_response(user, password, generator, prime, server_public))
        elif 2 in types and password is not None:
            self.sock.sendall(b"\x02")
            self.sock.sendall(vnc_auth_response(password, self._recv(16)))
        else:
            raise RFBError(f"no supported security type among {types}")
        if self._u32() != 0:
            raise RFBError("authentication failed")
        self.sock.sendall(b"\x01")  # shared session
        self.width, self.height = struct.unpack(">HH", self._recv(4))
        self._recv(16)                # server pixel format (we set our own)
        self._recv(self._u32())       # desktop name
        # 32 bpp, depth 24, little endian, true colour, R at bit 0, G at 8, B at 16.
        self.sock.sendall(struct.pack(">BxxxBBBBHHHBBBxxx", 0, 32, 24, 0, 1, 255, 255, 255, 0, 8, 16))
        self.sock.sendall(struct.pack(">BxHi", 2, 1, 0))  # SetEncodings: Raw only

    # ---- screen
    def screenshot_rgb(self) -> tuple[int, int, bytes]:
        self.sock.sendall(struct.pack(">BBHHHH", 3, 0, 0, 0, self.width, self.height))
        frame = bytearray(self.width * self.height * 3)
        while True:
            kind = self._u8()
            if kind == 0:
                break
            if kind == 2:           # Bell
                continue
            if kind == 3:           # ServerCutText
                self._recv(3)
                self._recv(self._u32())
                continue
            raise RFBError(f"unexpected server message {kind}")
        self._recv(1)
        for _ in range(struct.unpack(">H", self._recv(2))[0]):
            x, y, w, h, encoding = struct.unpack(">HHHHi", self._recv(12))
            if encoding == -223:     # DesktopSize
                self.width, self.height = w, h
                return self.screenshot_rgb()
            if encoding != 0:
                raise RFBError(f"unexpected encoding {encoding}")
            pixels = self._recv(w * h * 4)
            for row in range(h):
                src = pixels[row * w * 4:(row + 1) * w * 4]
                start = ((y + row) * self.width + x) * 3
                frame[start:start + w * 3] = b"".join(src[i:i + 3] for i in range(0, len(src), 4))
        return self.width, self.height, bytes(frame)

    def screenshot_png(self, max_width: int | None = None) -> tuple[bytes, tuple[int, int], tuple[int, int]]:
        width, height, rgb = self.screenshot_rgb()
        shown = (width, height)
        if max_width and width > max_width:
            shown = (max_width, int(height * max_width / width))
            rgb = resize_nearest(rgb, width, height, *shown)
        return encode_png(rgb, *shown), (width, height), shown

    # ---- input
    def pointer(self, x: int, y: int, buttons: int = 0) -> None:
        self.sock.sendall(struct.pack(">BBHH", 5, buttons, x, y))

    def key(self, code: int, down: bool) -> None:
        self.sock.sendall(struct.pack(">BBxxI", 4, 1 if down else 0, code))

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self) -> "RFBClient":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
