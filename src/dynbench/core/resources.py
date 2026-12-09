"""Where the catalog and task files are, and where run state goes.

A source checkout (the working directory holds ``configs/benchmarks/catalog.json``) uses its own
files, so contributors see their edits at once. An installed package uses the copy bundled under
``dynbench/_data``. ``DYNBENCH_ROOT`` overrides both.
"""
from __future__ import annotations

import os
from pathlib import Path

MARKER = Path("configs") / "benchmarks" / "catalog.json"


def data_root() -> Path:
    override = os.environ.get("DYNBENCH_ROOT")
    if override:
        return Path(override).expanduser()
    if MARKER.exists():
        return Path(".")
    bundled = Path(__file__).resolve().parents[1] / "_data"
    if (bundled / MARKER).exists():
        return bundled
    return Path(".")


def default_state_dir() -> Path:
    """``.local`` in a checkout (the existing layout); a per-user cache directory otherwise."""
    override = os.environ.get("DYNBENCH_STATE")
    if override:
        return Path(override).expanduser()
    if MARKER.exists():
        return Path(".local")
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "dynbench"


def default_data_dir(root: Path | None = None, state_dir: Path | None = None) -> Path:
    """Where on-demand benchmark datasets live: isolated ``state_dir/data/benchmarks`` when a custom
    non-default ``state_dir`` is passed (e.g. tests), otherwise ``DYNBENCH_DATA_DIR``, ``<root>/data/benchmarks``
    in a checkout, or ``<state_dir>/data/benchmarks`` when installed as a package."""
    base_root = root if root is not None else data_root()
    is_checkout = (base_root / MARKER).exists()
    if state_dir is not None:
        default_local = ((base_root / ".local") if is_checkout else default_state_dir()).resolve()
        if state_dir.resolve() != default_local:
            return state_dir / "data" / "benchmarks"
    override = os.environ.get("DYNBENCH_DATA_DIR")
    if override:
        return Path(override).expanduser()
    if is_checkout:
        return base_root / "data" / "benchmarks"
    base_state = state_dir if state_dir is not None else default_state_dir()
    return base_state / "data" / "benchmarks"


def asset_cache_dir(root: Path, state_dir: Path) -> Path:
    """Content-addressed cache for pinned remote assets.

    When an isolated ``state_dir`` is passed (e.g. tests), stays inside ``state_dir/assets`` for full isolation.
    In normal runs (default state dir), stores assets under ``DYNBENCH_DATA_DIR/_assets`` or
    ``data/benchmarks/_assets`` (in a checkout) so all downloaded benchmark data stays together.
    """
    is_checkout = (root / MARKER).exists()
    default_local = ((root / ".local") if is_checkout else default_state_dir()).resolve()
    if state_dir.resolve() != default_local:
        return state_dir / "assets"
    override = os.environ.get("DYNBENCH_DATA_DIR")
    if override:
        return Path(override).expanduser() / "_assets"
    if is_checkout:
        return root / "data" / "benchmarks" / "_assets"
    return state_dir / "data" / "benchmarks" / "_assets"
