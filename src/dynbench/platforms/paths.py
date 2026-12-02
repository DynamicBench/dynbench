"""Host paths in ``configs/platforms/desktop.json``.

Machine-specific locations are written as ``${DYNBENCH_IMAGES}`` (layer disks, keys,
caches, run directories) and ``${DYNBENCH_NATIVE}`` (upstream benchmark checkouts),
so the shipped config holds no host paths. Set both in the shell or in ``.env``.
"""
from __future__ import annotations

import os
from pathlib import Path

PATH_VARS = ("DYNBENCH_IMAGES", "DYNBENCH_NATIVE")
# Repository checkout when installed editable; elsewhere it matches nothing.
REPO_ROOT = str(Path(__file__).resolve().parents[3])


def expand_path(value: str) -> str:
    """Expand ``$VARS`` then ``~``; an unset variable is an error, never a literal ``$`` directory."""
    expanded = os.path.expanduser(os.path.expandvars(value))
    if "$" in expanded:
        raise ValueError(f"unset environment variable in desktop path {value!r} (see .env.example)")
    return expanded


def public_path(value: str) -> str:
    """Inverse of ``expand_path`` for records: a host location goes back to ``${VAR}``, a path in the
    repository becomes relative and the home directory ``~``, so evidence files carry no host paths."""
    roots = [(os.path.expanduser(os.environ[name]).rstrip("/"), "${" + name + "}")
             for name in PATH_VARS if os.environ.get(name)]
    roots += [(REPO_ROOT, ""), (os.path.expanduser("~"), "~")]
    for root, label in sorted(roots, key=lambda r: -len(r[0])):    # most specific first
        if root in ("", "/"):
            continue
        if value == root:
            return label or "."
        if value.startswith(root + "/"):
            return label + value[len(root):] if label else value[len(root) + 1:]
    return value
