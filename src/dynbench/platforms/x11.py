"""Input and screenshots at the X server level, for desktops that are containers rather than VMs.

The QMP driver acts at the hypervisor (virtual keyboard and tablet). A container desktop has no
hypervisor, so actions become ``xdotool`` commands run through the guest channel and screenshots
come from the guest server's ``/screenshot``. The action vocabulary (``actions.Action``, qcode key
names) is the same, so the agent loop and the model prompt do not change; rows record the channel.
"""
from __future__ import annotations

import shlex
import struct
import zlib

from .actions import Action, text_to_keystrokes
from .qmp import encode_png, resize_nearest

CHANNEL = "xdotool via guest server (X server level)"

# qcode -> X keysym
KEYSYMS = {
    "ctrl": "Control_L", "ctrl_r": "Control_R", "alt": "Alt_L", "alt_r": "Alt_R", "shift": "Shift_L",
    "shift_r": "Shift_R", "meta_l": "Super_L", "meta_r": "Super_R", "ret": "Return", "esc": "Escape",
    "tab": "Tab", "spc": "space", "backspace": "BackSpace", "delete": "Delete", "up": "Up", "down": "Down",
    "left": "Left", "right": "Right", "home": "Home", "end": "End", "pgup": "Prior", "pgdn": "Next",
    "insert": "Insert", "minus": "minus", "equal": "equal", "comma": "comma", "dot": "period", "slash": "slash",
    "backslash": "backslash", "semicolon": "semicolon", "apostrophe": "apostrophe", "grave_accent": "grave",
    "caps_lock": "Caps_Lock", "bracket_left": "bracketleft", "bracket_right": "bracketright",
}
KEYSYMS.update({f"f{i}": f"F{i}" for i in range(1, 13)})
KEYSYMS.update({c: c for c in "abcdefghijklmnopqrstuvwxyz0123456789"})


def keysym(qcode: str) -> str:
    if qcode not in KEYSYMS:
        raise ValueError(f"no X keysym for {qcode!r}")
    return KEYSYMS[qcode]


def commands(action: Action, screen: tuple[int, int], shown: tuple[int, int]) -> list[str]:
    """xdotool command lines for one action, coordinates mapped from the shown image to the screen."""
    def point():
        x = min(screen[0] - 1, int(action.x * screen[0] / shown[0]))
        y = min(screen[1] - 1, int(action.y * screen[1] / shown[1]))
        return f"xdotool mousemove --sync {x} {y}"
    kind = action.kind
    if kind in ("click", "double_click", "triple_click", "right_click"):
        button = 3 if kind == "right_click" else 1
        repeat = {"double_click": 2, "triple_click": 3}.get(kind, 1)
        return [point(), f"xdotool click --repeat {repeat} --delay 80 {button}"]
    if kind == "scroll":
        button = 4 if action.amount > 0 else 5
        return [point(), f"xdotool click --repeat {abs(action.amount) or 3} --delay 50 {button}"]
    if kind == "type":
        # Same keystrokes as the QMP path (US layout), so typed text behaves identically.
        strokes = ["+".join(keysym(code) for code in stroke) for stroke in text_to_keystrokes(action.text or "")]
        return [f"xdotool key --delay 30 {' '.join(shlex.quote(s) for s in strokes)}"] if strokes else []
    if kind == "key":
        return [f"xdotool key {shlex.quote('+'.join(keysym(code) for code in action.keys))}"]
    if kind == "wait":
        return ["sleep 2"]
    return []


def decode_png(data: bytes) -> tuple[int, int, bytes]:
    """8-bit RGB or RGBA PNG -> (width, height, RGB pixels). Enough for screenshots; stdlib only."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    pos, idat, width = 8, b"", None
    while pos < len(data):
        length, tag = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        if tag == b"IHDR":
            width, height, depth, color, _, _, interlace = struct.unpack(">IIBBBBB", body)
            if depth != 8 or color not in (2, 6) or interlace:
                raise ValueError("unsupported PNG format")
            channels = 3 if color == 2 else 4
        elif tag == b"IDAT":
            idat += body
        elif tag == b"IEND":
            break
        pos += 12 + length
    raw, stride = zlib.decompress(idat), width * channels
    out, prev = bytearray(), bytearray(stride)
    for row in range(height):
        start = row * (stride + 1)
        kind, line = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        for i in range(stride):
            a = line[i - channels] if i >= channels else 0
            b, c = prev[i], prev[i - channels] if i >= channels else 0
            if kind == 1:
                line[i] = (line[i] + a) & 0xFF
            elif kind == 2:
                line[i] = (line[i] + b) & 0xFF
            elif kind == 3:
                line[i] = (line[i] + (a + b) // 2) & 0xFF
            elif kind == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 0xFF
        prev = line
        out.extend(line if channels == 3 else b"".join(line[i:i + 3] for i in range(0, stride, 4)))
    return width, height, bytes(out)


def shrink(png: bytes, max_width: int | None) -> tuple[bytes, tuple[int, int], tuple[int, int]]:
    """(png shown to the model, screen size, shown size), scaled like the QMP path."""
    width, height, pixels = decode_png(png)
    if not max_width or width <= max_width:
        return png, (width, height), (width, height)
    shown = (max_width, int(height * max_width / width))
    return encode_png(resize_nearest(pixels, width, height, *shown), *shown), (width, height), shown
