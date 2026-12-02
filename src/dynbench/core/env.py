from __future__ import annotations

import os
import re
from pathlib import Path


def load_env(path: Path) -> None:
    """Load literal KEY=value pairs without executing or expanding their contents.

    Existing shell variables win. Parse the whole file before changing the environment,
    and keep values out of parse errors. Quoted values are literal, including backslashes.
    """
    values = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, separator, value = line.partition("=")
        name, value = name.strip(), value.strip()
        valid = bool(separator and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name))
        if value.startswith(("'", '"')):
            valid = valid and len(value) >= 2 and value[-1] == value[0]
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        if not valid or "\x00" in value:
            raise ValueError(f"Invalid environment file entry on line {number}")
        if name in values:
            raise ValueError(f"Duplicate environment file entry on line {number}")
        values[name] = value
    for name, value in values.items():
        os.environ.setdefault(name, value)


HF_HOSTS = ("huggingface.co",)


def hf_auth(request):
    """Add ``HF_TOKEN`` (if set) to a request for huggingface.co, so gated datasets can be read.

    The header is unredirected: urllib does not carry it to the CDN host a download redirects to, and it is never
    sent to any other host. The token is read from the environment (``.env`` is loaded at startup), never logged.
    """
    from urllib.parse import urlsplit
    token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    host = (urlsplit(request.full_url).hostname or "").lower()
    if token and any(host == h or host.endswith("." + h) for h in HF_HOSTS):
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    return request
