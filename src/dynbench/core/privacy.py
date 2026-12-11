"""Canonical stdlib-only privacy, leak scanning, and ``.env`` reader utilities.

Shared across Hugging Face exports, public site snapshot publishing, and standalone
scripts (Python 3.9+, standard library only).
"""
from __future__ import annotations

import os
import re
from pathlib import Path

LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("local home path", re.compile(r"/home/|/Users/|~/dev|/mnt/Data/")),
    ("IPv4 address", re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")),
    ("proxy port", re.compile(r'(?<!"):18080\b')),
    (
        "API key",
        re.compile(
            r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|api[_-]?key\s*[=:]\s*['\"]?(?=[\w-]*\d)[\w-]{20,}",
            re.I,
        ),
    ),
    ("HF token", re.compile(r"\bhf_[A-Za-z0-9]{16,}")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("AWS/Google key", re.compile(r"\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{30,}")),
    (
        "Bearer/JWT token",
        re.compile(
            r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}|\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}"
        ),
    ),
    ("account balance", re.compile(r"balance_cny|余额")),
    ("canary token", re.compile(r"DYNBENCH_CANARY_[A-Za-z0-9_-]+")),
    ("internal gateway prefix", re.compile(r"\b(?:vps-[a-z0-9]+-|openlux-)", re.I)),
)


def _strip_env_value(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return re.split(r"\s+#", val, maxsplit=1)[0].strip("'\" ")


def read_env_value(
    name: str,
    *,
    root: Path | None = None,
    allow_empty: bool = False,
) -> str | None:
    """Read an environment variable from ``os.environ`` or fallback ``<root>/.env``."""
    env_val = os.environ.get(name)
    if env_val is not None and (allow_empty or env_val != ""):
        return env_val
    if root is None:
        return None
    env_file = Path(root) / ".env"
    if not env_file.is_file():
        return None
    try:
        lines = env_file.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return None
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export "):]
        key, sep, rest = stripped.partition("=")
        if sep and key.strip() == name:
            val = _strip_env_value(rest)
            if allow_empty or val != "":
                return val
            return None
    return None


def private_names(root: Path | None = None) -> list[str]:
    """Read private host/account names from ``DYNBENCH_PRIVATE_NAMES`` (env or ``.env``)."""
    value = read_env_value("DYNBENCH_PRIVATE_NAMES", root=root, allow_empty=True)
    return [name.strip() for name in (value or "").split(",") if name.strip()]


_ENV_SECRET_KEY_RE = re.compile(r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH)", re.I)
_ENV_PLACEHOLDER_RE = re.compile(r"^(?:your[_-].*|changeme|placeholder|example|\*+|<.*>|xxx+)$", re.I)


def env_secrets(root: Path | None = None) -> list[str]:
    """Return active secret values from ``os.environ`` and optional ``<root>/.env``."""
    secrets: list[str] = []
    for key, val in os.environ.items():
        if key != "DYNBENCH_PRIVATE_NAMES" and _ENV_SECRET_KEY_RE.search(key) and len(val) >= 12:
            if not _ENV_PLACEHOLDER_RE.match(val) and val not in secrets:
                secrets.append(val)
    if root is not None:
        env_file = Path(root) / ".env"
        if env_file.is_file():
            try:
                lines = env_file.read_text(encoding="utf-8-sig").splitlines()
            except OSError:
                lines = []
            for raw_line in lines:
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                if stripped.startswith("export "):
                    stripped = stripped[len("export "):]
                key, _, rest = stripped.partition("=")
                key = key.strip()
                if not key or key == "DYNBENCH_PRIVATE_NAMES" or not _ENV_SECRET_KEY_RE.search(key):
                    continue
                val = _strip_env_value(rest)
                if len(val) >= 8 and not _ENV_PLACEHOLDER_RE.match(val) and val not in secrets:
                    secrets.append(val)
    return secrets


def scan_text_for_leaks(
    text: str,
    *,
    root: Path | None = None,
    include_env_secrets: bool = True,
) -> list[str]:
    """Return sorted leak categories matched in ``text`` (empty list if clean)."""
    found: list[str] = []
    for label, pattern in LEAK_PATTERNS:
        if pattern.search(text):
            found.append(label)
    names = private_names(root)
    if names:
        priv_pat = re.compile(r"\b(?:" + "|".join(map(re.escape, names)) + r")\b", re.I)
        if priv_pat.search(text):
            found.append("private name")
    if include_env_secrets:
        for secret in env_secrets(root):
            if secret in text:
                found.append("active environment secret")
                break
    return sorted(set(found))
