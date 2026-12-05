"""Unified action model shared by every desktop guest.

The model emits one JSON object per turn. Actions are expressed in the
coordinates of the screenshot the model was shown and are translated to guest
pixels by the environment, so the same agent works on any OS.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

KINDS = ("click", "double_click", "triple_click", "right_click", "type", "key", "scroll", "wait", "done", "fail")
POINTER = {"click", "double_click", "triple_click", "right_click", "scroll"}
TERMINAL = {"done", "fail"}
MAX_TEXT = 2000

# Human key names -> QEMU qcodes. Modifiers are OS-neutral: "cmd"/"win"/"super"
# all map to the meta key, so the model can use the platform's native shortcut.
KEY_ALIASES = {
    "ctrl": "ctrl", "control": "ctrl", "alt": "alt", "option": "alt", "opt": "alt", "shift": "shift",
    "cmd": "meta_l", "command": "meta_l", "win": "meta_l", "windows": "meta_l", "super": "meta_l",
    "meta": "meta_l", "enter": "ret", "return": "ret", "ret": "ret", "esc": "esc", "escape": "esc",
    "tab": "tab", "space": "spc", "spc": "spc", "backspace": "backspace", "delete": "delete", "del": "delete",
    "up": "up", "down": "down", "left": "left", "right": "right", "home": "home", "back": "back", "end": "end",
    "pageup": "pgup", "pgup": "pgup", "pagedown": "pgdn", "pgdn": "pgdn", "insert": "insert",
    "minus": "minus", "-": "minus", "equal": "equal", "=": "equal", "plus": "equal", "comma": "comma",
    ",": "comma", "period": "dot", "dot": "dot", ".": "dot", "slash": "slash", "/": "slash",
    "backslash": "backslash", "semicolon": "semicolon", "apostrophe": "apostrophe", "grave": "grave_accent",
    "capslock": "caps_lock",
}
KEY_ALIASES.update({f"f{i}": f"f{i}" for i in range(1, 13)})
KEY_ALIASES.update({c: c for c in "abcdefghijklmnopqrstuvwxyz0123456789"})
# Models sometimes emit the raw QEMU qcode names or left/right variants; accept them.
KEY_ALIASES.update({name: name for name in set(KEY_ALIASES.values())})
KEY_ALIASES.update({"meta_r": "meta_r", "ctrl_r": "ctrl_r", "alt_r": "alt_r", "shift_r": "shift_r",
                    "lctrl": "ctrl", "rctrl": "ctrl_r", "lalt": "alt", "ralt": "alt_r",
                    "lshift": "shift", "rshift": "shift_r", "lcmd": "meta_l", "rcmd": "meta_r",
                    "cmd_l": "meta_l", "cmd_r": "meta_r", "\u2318": "meta_l"})

# Characters typed through the US keyboard layout: char -> (qcode, needs_shift).
_PLAIN = {" ": "spc", "\n": "ret", "\t": "tab", ".": "dot", ",": "comma", "/": "slash", "-": "minus",
          "=": "equal", ";": "semicolon", "'": "apostrophe", "[": "bracket_left", "]": "bracket_right",
          "\\": "backslash", "`": "grave_accent"}
_SHIFTED = {"!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8", "(": "9",
            ")": "0", "_": "minus", "+": "equal", ":": "semicolon", '"': "apostrophe", "<": "comma",
            ">": "dot", "?": "slash", "{": "bracket_left", "}": "bracket_right", "|": "backslash",
            "~": "grave_accent"}


class ActionError(ValueError):
    """The model output is not a valid unified action."""


@dataclass(frozen=True)
class Action:
    kind: str
    x: int | None = None
    y: int | None = None
    text: str | None = None
    keys: tuple[str, ...] = ()
    amount: int = 0
    extra: dict = field(default_factory=dict, compare=False)

    def public(self) -> dict:
        """JSON form used for hashing and history (no free-form thought)."""
        data = {"action": self.kind}
        if self.kind in POINTER:
            data.update(x=self.x, y=self.y)
        if self.kind == "scroll":
            data["amount"] = self.amount
        if self.kind == "type":
            data["text"] = self.text
        if self.kind == "key":
            data["keys"] = "-".join(self.keys)
        return data


def key_to_qcodes(combo: str) -> tuple[str, ...]:
    parts = [p.strip().lower() for p in re.split(r"[+]|(?<=.)-(?=.)", combo) if p.strip()]
    if not parts:
        raise ActionError("empty key combo")
    codes = []
    for part in parts:
        if part not in KEY_ALIASES:
            raise ActionError(f"unknown key {part!r}")
        codes.append(KEY_ALIASES[part])
    return tuple(codes)


def text_to_keystrokes(text: str) -> list[tuple[str, ...]]:
    strokes = []
    for ch in text:
        if ch.isascii() and ch.isalpha():
            strokes.append(("shift", ch.lower()) if ch.isupper() else (ch,))
        elif ch.isascii() and ch.isdigit():
            strokes.append((ch,))
        elif ch in _PLAIN:
            strokes.append((_PLAIN[ch],))
        elif ch in _SHIFTED:
            strokes.append(("shift", _SHIFTED[ch]))
        else:
            raise ActionError(f"cannot type character {ch!r} on the US layout")
    return strokes


def _int(value, name) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        raise ActionError(f"{name} must be a number") from None


def _last_action_object(text: str) -> dict:
    """Return the last decodable JSON object in ``text``, preferring ones with an action.

    Decodes from every ``{`` so nested objects and braces inside strings work.
    """
    decoder = json.JSONDecoder()
    found, with_action = [], []
    for match in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            found.append(obj)
            if "action" in obj:
                with_action.append(obj)
    if with_action:
        return with_action[-1]
    if found:
        return found[-1]
    if "{" in text:
        raise ActionError("invalid JSON")
    raise ActionError("no JSON object in reply")


def parse_action(text: str, width: int, height: int) -> Action:
    """Parse the last JSON object in a model reply into a validated Action."""
    data = _last_action_object(text or "")
    kind = str(data.get("action", "")).lower()
    if kind not in KINDS:
        raise ActionError(f"unknown action {kind!r}")
    extra: dict[str, str] = {}
    if isinstance(data.get("thought"), str):
        extra["thought"] = data["thought"]
    if isinstance(data.get("answer"), str):
        extra["answer"] = data["answer"]
    if kind in POINTER:
        x, y = _int(data.get("x"), "x"), _int(data.get("y"), "y")
        if not (0 <= x < width and 0 <= y < height):
            raise ActionError("coordinates outside the screenshot")
        amount = _int(data.get("amount", -3), "amount") if kind == "scroll" else 0
        return Action(kind, x=x, y=y, amount=max(-15, min(15, amount)), extra=extra)
    if kind == "type":
        value = data.get("text")
        if not isinstance(value, str) or not value or len(value) > MAX_TEXT:
            raise ActionError("type needs non-empty text")
        text_to_keystrokes(value)
        return Action(kind, text=value, extra=extra)
    if kind == "key":
        return Action(kind, keys=key_to_qcodes(str(data.get("keys", ""))), extra=extra)
    return Action(kind, extra=extra)


def system_prompt(os_name: str, width: int, height: int) -> str:
    if os_name == "android":
        return (
            f"You operate an Android mobile device ({width}x{height} pixels, origin top-left). Each turn you receive "
            "the task, your previous actions, and a screenshot. Reply with ONE JSON object and nothing else, one of:\n"
            '{"action":"click","x":int,"y":int} (tap) | {"action":"double_click","x":int,"y":int} | '
            '{"action":"type","text":str} | {"action":"key","keys":"back"} '
            "(keys: back, home, enter, tab, esc, space, backspace, delete, up, down, left, right) | "
            '{"action":"scroll","x":int,"y":int,"amount":int} (positive scrolls up) | {"action":"wait"} | '
            '{"action":"done"} when the task is complete (for information-retrieval tasks, include '
            '"answer":"..." with the retrieved answer) | {"action":"fail"} if it is impossible.\n'
            'You may add "thought": a short string. Typing supports ASCII characters.'
        )
    shortcut = {"macos": "cmd", "windows": "ctrl", "linux": "ctrl"}.get(os_name, "ctrl")
    return (
        f"You operate a {os_name} desktop with mouse and keyboard only. Each turn you receive the task, "
        f"your previous actions and a screenshot of {width}x{height} pixels (origin top-left). Reply with "
        "ONE JSON object and nothing else, one of:\n"
        '{"action":"click","x":int,"y":int} | {"action":"double_click","x":int,"y":int} | '
        '{"action":"triple_click","x":int,"y":int} (select a whole line/paragraph) | '
        '{"action":"right_click","x":int,"y":int} | {"action":"type","text":str} | '
        f'{{"action":"key","keys":"{shortcut}-s"}} (join keys with "-"; modifiers ctrl, alt, shift, cmd/win/super; '
        "keys such as enter, tab, esc, space, backspace, delete, up, down, left, right, f1-f12, a-z, 0-9) | "
        '{"action":"scroll","x":int,"y":int,"amount":int} (positive scrolls up) | {"action":"wait"} | '
        '{"action":"done"} when the task is complete | {"action":"fail"} if it is impossible.\n'
        'You may add "thought": a short string. Typing supports US-keyboard ASCII characters only.'
    )
