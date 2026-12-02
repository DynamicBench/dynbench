"""Layered guest disks: base OS image -> benchmark adapter layer -> task overlay.

Every layer is a qcow2 file in its own directory with a ``layer.json`` manifest.
Backing-file references use *container* paths (``/layers/<name>/disk.qcow2``)
because QEMU opens the chain inside the runtime container; each layer directory
is bind-mounted read-only at that path. Finalised layers are made read-only on
the host and their sha256 is recorded, so every task starts from the same bytes.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from .paths import expand_path

_SAFE_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
CONTAINER_ROOT = "/layers"
DISK_NAME = "disk.qcow2"


@dataclass(frozen=True)
class LayerSpec:
    name: str
    os: str
    kind: str                      # base | adapter
    directory: str                 # host directory holding disk.qcow2 + layer.json
    parent: str | None = None
    sha256: str | None = None      # pinned digest of disk.qcow2 once finalised
    description: str = ""
    build: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _SAFE_NAME.fullmatch(self.name):
            raise ValueError(f"unsafe layer name {self.name!r}")
        if self.os not in {"windows", "macos", "linux", "android"}:
            raise ValueError("layer os must be windows, macos, linux or android")
        if self.kind not in {"base", "adapter"}:
            raise ValueError("layer kind must be base or adapter")
        if (self.kind == "base") != (self.parent is None):
            raise ValueError("base layers have no parent; adapter layers need one")

    @property
    def disk(self) -> Path:
        return Path(expand_path(self.directory)) / DISK_NAME

    @property
    def container_dir(self) -> str:
        return f"{CONTAINER_ROOT}/{self.name}"

    @property
    def container_disk(self) -> str:
        return f"{self.container_dir}/{DISK_NAME}"


Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


def _default_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), check=True, capture_output=True, text=True)


class QemuImg:
    """Thin wrapper over host ``qemu-img`` (injectable runner for tests)."""

    def __init__(self, runner: Runner | None = None, binary: str = "qemu-img"):
        self.runner = runner or _default_runner
        self.binary = binary

    def info(self, path: Path) -> dict:
        out = self.runner([self.binary, "info", "--force-share", "--output", "json", str(path)])
        return json.loads(out.stdout)

    def snapshots(self, path: Path) -> list[dict]:
        """Return internal qcow2 live snapshots embedded in ``path`` (if any)."""
        raw = self.info(path).get("snapshots") or []
        return [dict(item) for item in raw if isinstance(item, dict)]

    def create_overlay(self, path: Path, backing_container_path: str, virtual_size: int) -> list[str]:
        # -u: the backing path is only valid inside the container, do not open it here.
        cmd = [self.binary, "create", "-q", "-f", "qcow2", "-u", "-b", backing_container_path, "-F", "qcow2",
               str(path), str(virtual_size)]
        self.runner(cmd)
        return cmd


def sha256_file(path: Path, chunk: int = 8 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


class LayerError(RuntimeError):
    pass


class DiskChain:
    """Resolve and materialise the qcow2 chain for one environment."""

    def __init__(self, layers: dict[str, LayerSpec], qemu_img: QemuImg | None = None,
                 hasher: Callable[[Path], str] = sha256_file):
        self.layers = layers
        self.qemu_img = qemu_img or QemuImg()
        self.hasher = hasher

    def chain(self, top: str) -> list[LayerSpec]:
        """Layers from base to ``top`` (inclusive)."""
        out, seen, name = [], set(), top
        while name is not None:
            if name in seen or name not in self.layers:
                raise LayerError(f"broken layer chain at {name!r}")
            seen.add(name)
            layer = self.layers[name]
            out.append(layer)
            name = layer.parent
        out.reverse()
        if len({layer.os for layer in out}) != 1:
            raise LayerError("a layer chain must target a single OS")
        return out

    def verify(self, top: str, *, full_hash: bool = False) -> list[dict]:
        """Check every layer exists, is read-only and (optionally) matches its pinned sha256."""
        report = []
        for layer in self.chain(top):
            disk = layer.disk
            if not disk.is_file():
                raise LayerError(f"layer {layer.name} missing {disk}")
            manifest = read_manifest(layer)
            pinned = layer.sha256 or manifest.get("sha256")
            if not pinned:
                raise LayerError(f"layer {layer.name} is not finalised (no sha256)")
            if layer.sha256 and manifest.get("sha256") and manifest["sha256"] != layer.sha256:
                raise LayerError(f"layer {layer.name} manifest does not match pinned sha256")
            st = disk.stat()
            if st.st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
                raise LayerError(f"layer {layer.name} disk must be read-only")
            entry = {"name": layer.name, "kind": layer.kind, "sha256": pinned, "bytes": st.st_size,
                     "hash_verified": False}
            if manifest.get("bytes") is not None and manifest["bytes"] != st.st_size:
                raise LayerError(f"layer {layer.name} size changed since finalisation")
            if full_hash:
                actual = self.hasher(disk)
                if actual != pinned:
                    raise LayerError(f"layer {layer.name} sha256 mismatch")
                entry["hash_verified"] = True
            report.append(entry)
        return report

    def create_task_overlay(self, top: str, run_dir: Path, filename: str = "task.qcow2") -> dict:
        """Create a throw-away overlay for one episode inside ``run_dir``."""
        layers = self.chain(top)
        parent = layers[-1]
        size = int(self.qemu_img.info(parent.disk)["virtual-size"])
        run_dir.mkdir(parents=True, exist_ok=True)
        overlay = run_dir / filename
        if overlay.exists():
            raise LayerError("task overlay already exists; use a fresh run directory")
        cmd = self.qemu_img.create_overlay(overlay, parent.container_disk, size)
        return {"path": str(overlay), "backing": parent.container_disk, "virtual_size": size,
                "command": cmd, "chain": [layer.name for layer in layers]}

    def create_layer_overlay(self, layer: LayerSpec) -> dict:
        """Start building an adapter layer: writable overlay on its parent."""
        if layer.kind != "adapter":
            raise LayerError("only adapter layers are built as overlays")
        parent = self.layers[layer.parent]
        size = int(self.qemu_img.info(parent.disk)["virtual-size"])
        layer.disk.parent.mkdir(parents=True, exist_ok=True)
        if layer.disk.exists():
            raise LayerError(f"layer {layer.name} already exists")
        cmd = self.qemu_img.create_overlay(layer.disk, parent.container_disk, size)
        return {"path": str(layer.disk), "backing": parent.container_disk, "command": cmd}

    def mounts(self, top: str) -> list[tuple[str, str, str]]:
        """(host_dir, container_dir, mode) bind mounts for the whole chain."""
        return [(str(layer.disk.parent), layer.container_dir, "ro") for layer in self.chain(top)]


def read_manifest(layer: LayerSpec) -> dict:
    path = layer.disk.parent / "layer.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def finalise_layer(layer: LayerSpec, provenance: dict, hasher: Callable[[Path], str] = sha256_file,
                   aux_files: Sequence[Path] = ()) -> dict:
    """Freeze a built layer: copy aux files, hash, make read-only, write manifest."""
    disk = layer.disk
    if not disk.is_file():
        raise LayerError(f"no disk for layer {layer.name}")
    aux_dir = disk.parent / "aux"
    aux = {}
    for src in aux_files:
        aux_dir.mkdir(exist_ok=True)
        dst = aux_dir / Path(src).name
        shutil.copy2(src, dst)
    if aux_dir.is_dir():
        for item in sorted(aux_dir.iterdir()):
            aux[item.name] = hasher(item)
            os.chmod(item, 0o444)
    os.chmod(disk, 0o444)
    manifest = {"schema": "dynbench-disk-layer/v1", "name": layer.name, "os": layer.os, "kind": layer.kind,
                "parent": layer.parent, "sha256": hasher(disk), "bytes": disk.stat().st_size,
                "aux_sha256": aux, "description": layer.description, "provenance": provenance}
    (disk.parent / "layer.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def layer_from_dict(data: dict) -> LayerSpec:
    allowed = {k: v for k, v in data.items() if k in LayerSpec.__dataclass_fields__}
    return LayerSpec(**allowed)


def as_dict(layer: LayerSpec) -> dict:
    return asdict(layer)
