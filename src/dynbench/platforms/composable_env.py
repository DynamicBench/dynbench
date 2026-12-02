"""Local-first 4-layer composable environment engine & unified Linux-host multi-OS planner.

Replaces external pre-built benchmark registries with declarative, BuildKit-cached
local image composition in four strictly ordered layers:

  Layer A — Base OS / runtime image    (``environments/base/<id>.json``)
  Layer B — Shared capability packs    (``environments/packs/<id>.json``)
  Layer C — Benchmark-specific overlay (``OverlaySpec``)
  Layer D — Per-task overlay / git ref (``OverlaySpec``)

Package, environment-variable, copy-path, and git fields are strictly validated before
Dockerfile rendering to prevent Dockerfile injection, shell metacharacter injection, and
path traversal. ``setup_commands`` are trusted recipe-only shell commands guarded against
Dockerfile/BuildKit directive injection (newlines, line continuations, leading BuildKit
flags, and heredocs). Built images are pinned to their local ``sha256:<digest>`` so they
plug directly into ``ContainerBaseSpec`` and ``ContainerPool``.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform as _platform
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..core.layer_contracts import ContainerBaseSpec
from ..core.resources import data_root

BASE_SCHEMA = "dynbench-env-base/v1"
PACK_SCHEMA = "dynbench-env-pack/v1"
COMPOSABLE_SCHEMA = "dynbench-composable-env/v1"
PLAN_SCHEMA = "dynbench-execution-plan/v1"

VALID_TARGET_OS = frozenset({"linux", "linux-desktop", "windows-desktop", "macos-desktop", "android-emulator"})
VALID_NETWORKS = frozenset({"none", "model-api-only", "gateway-only", "internal"})

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*\Z")
_REPO_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]*\Z")
_APT_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]*(?:=[A-Za-z0-9.+:~-]+)?\Z")
_PIP_VER_CLAUSE = r"(?:===|==|~=|!=|<=|>=|<|>)[A-Za-z0-9.*+_-]+"
_PIP_PKG_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9._,-]+\])?(?:"
    + _PIP_VER_CLAUSE
    + r"(?:,"
    + _PIP_VER_CLAUSE
    + r")*)?\Z"
)
_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*\Z")
_FROM_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,250}\Z")
_GIT_REPO_RE = re.compile(r"^(?:https?://|git@)[A-Za-z0-9._/@:-]{1,250}\Z")
_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@-]{0,199}\Z")
_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z")

_SHELL_FORBIDDEN_IN_PIP = frozenset({";", "|", "&", "`", "$", "(", ")", "'", '"', "\\", " ", "\t", "\n", "\r"})

RunnerFn = Callable[..., subprocess.CompletedProcess]


# ---- Strict security validators -----------------------------------------------------------------------------

def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_id(value: str, label: str = "id") -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string: {value!r}")
    if "/" in value or "\\" in value or ".." in value:
        raise ValueError(f"{label} must not contain path separators or '..': {value!r}")
    if not _ID_RE.fullmatch(value):
        raise ValueError(f"invalid {label} {value!r}; must match ^[a-z0-9][a-z0-9._-]*$")
    return value


def validate_from_image(image: str) -> str:
    if not isinstance(image, str) or not image or _has_control_chars(image):
        raise ValueError(f"invalid from_image: {image!r}")
    if not _FROM_IMAGE_RE.fullmatch(image) or ".." in image:
        raise ValueError(f"invalid from_image reference: {image!r}")
    return image


def validate_apt_package(pkg: str) -> str:
    if not isinstance(pkg, str) or not _APT_PKG_RE.fullmatch(pkg):
        raise ValueError(f"invalid apt package name {pkg!r}; rejected for security")
    return pkg


def validate_pip_package(pkg: str) -> str:
    if not isinstance(pkg, str) or not pkg:
        raise ValueError(f"invalid pip package spec {pkg!r}; must be a non-empty string")
    if _has_control_chars(pkg) or any(ch in _SHELL_FORBIDDEN_IN_PIP for ch in pkg):
        raise ValueError(f"unsafe characters in pip package spec {pkg!r}; rejected for security")
    if "://" in pkg or not _PIP_PKG_RE.fullmatch(pkg):
        raise ValueError(f"invalid pip package spec {pkg!r}; rejected for security")
    return pkg


def validate_env_map(env: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(env, Mapping):
        raise ValueError("env must be a mapping of KEY -> value")
    cleaned: dict[str, str] = {}
    for key, val in env.items():
        if not isinstance(key, str) or not _ENV_KEY_RE.fullmatch(key):
            raise ValueError(f"invalid env key {key!r}; must match ^[A-Z][A-Z0-9_]*$")
        if not isinstance(val, str) or _has_control_chars(val):
            raise ValueError(f"invalid env value for {key!r}; must be a single-line string without control chars")
        cleaned[key] = val
    return cleaned


def validate_copy_path(path: str, label: str = "copy_files path") -> str:
    if not isinstance(path, str) or not path:
        raise ValueError(f"{label} must be a non-empty relative path: {path!r}")
    if _has_control_chars(path) or "\\" in path:
        raise ValueError(f"unsafe characters in {label}: {path!r}")
    if path.startswith("/") or ":" in path.split("/", 1)[0]:
        raise ValueError(f"{label} must be relative (no leading '/' or drive prefix): {path!r}")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"{label} must not contain '..', '.', or empty segments: {path!r}")
    return path


def validate_copy_files(copy_files: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(copy_files, Mapping):
        raise ValueError("copy_files must be a mapping of relative src -> relative dest")
    cleaned: dict[str, str] = {}
    for src, dest in copy_files.items():
        s = validate_copy_path(src, "copy_files source")
        d = validate_copy_path(dest, "copy_files destination")
        cleaned[s] = d
    return cleaned


def validate_setup_command(cmd: str) -> str:
    if not isinstance(cmd, str) or not cmd.strip():
        raise ValueError(f"setup_command must be a non-empty string: {cmd!r}")
    if _has_control_chars(cmd):
        raise ValueError(f"setup_command must not contain newlines or control characters: {cmd!r}")
    if cmd.rstrip().endswith("\\"):
        raise ValueError(f"setup_command must not end with line-continuation backslash: {cmd!r}")
    if cmd.lstrip().startswith("-"):
        raise ValueError(f"setup_command must not start with '-' (blocks BuildKit RUN flag injection): {cmd!r}")
    if "<<" in cmd:
        raise ValueError(f"setup_command must not contain '<<' (blocks BuildKit Dockerfile heredoc injection): {cmd!r}")
    return cmd


def validate_repo_name(repo_name: str) -> str:
    if (
        not isinstance(repo_name, str)
        or not repo_name
        or _has_control_chars(repo_name)
        or repo_name.startswith("-")
        or ".." in repo_name
        or repo_name.endswith("/")
        or "//" in repo_name
        or not _REPO_NAME_RE.fullmatch(repo_name)
    ):
        raise ValueError(
            f"invalid repo_name {repo_name!r}; must match ^[a-z0-9][a-z0-9._/-]*$ without '..' or leading '-'"
        )
    return repo_name


def validate_git_repo(repo: str) -> str:
    if not isinstance(repo, str) or _has_control_chars(repo) or ".." in repo or not _GIT_REPO_RE.fullmatch(repo):
        raise ValueError(f"invalid git_repo URL: {repo!r}")
    return repo


def validate_git_ref(ref: str) -> str:
    if not isinstance(ref, str) or _has_control_chars(ref) or ".." in ref or not _GIT_REF_RE.fullmatch(ref):
        raise ValueError(f"invalid git_ref: {ref!r}")
    return ref


def _escape_df_double_quoted(val: str) -> str:
    if _has_control_chars(val):
        raise ValueError(f"Dockerfile value must not contain control characters: {val!r}")
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")


def _tuple_validated(items: Sequence[str], validator: Callable[[str], str], label: str) -> tuple[str, ...]:
    if isinstance(items, (str, bytes)):
        raise ValueError(f"{label} must be a sequence of strings, not a bare string")
    return tuple(validator(item) for item in items)


def _norm_os(raw: str) -> str:
    low = raw.strip().lower()
    if low in ("darwin", "macos", "osx"):
        return "darwin"
    if low in ("windows", "win32", "win"):
        return "windows"
    return low


def _norm_arch(raw: str) -> str:
    low = raw.strip().lower()
    if low in ("x86_64", "amd64", "x64"):
        return "x86_64"
    if low in ("arm64", "aarch64"):
        return "arm64"
    return low


# ---- Declarative specs --------------------------------------------------------------------------------------

@dataclass(frozen=True)
class EnvBaseSpec:
    """Layer A declarative base recipe loaded from ``environments/base/<id>.json``."""

    id: str
    description: str
    from_image: str
    target_os: str = "linux"
    apt_packages: tuple[str, ...] = ()
    pip_packages: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    copy_files: dict[str, str] = field(default_factory=dict)
    setup_commands: tuple[str, ...] = ()
    schema: str = BASE_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != BASE_SCHEMA:
            raise ValueError(f"unsupported base schema {self.schema!r}; expected {BASE_SCHEMA!r}")
        validate_id(self.id, "base id")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("base description must be a non-empty string")
        validate_from_image(self.from_image)
        if self.target_os not in VALID_TARGET_OS:
            raise ValueError(f"unsupported target_os {self.target_os!r}; expected one of {sorted(VALID_TARGET_OS)}")
        object.__setattr__(self, "apt_packages", _tuple_validated(self.apt_packages, validate_apt_package, "apt_packages"))
        object.__setattr__(self, "pip_packages", _tuple_validated(self.pip_packages, validate_pip_package, "pip_packages"))
        object.__setattr__(self, "env", validate_env_map(self.env))
        object.__setattr__(self, "copy_files", validate_copy_files(self.copy_files))
        object.__setattr__(self, "setup_commands", _tuple_validated(self.setup_commands, validate_setup_command, "setup_commands"))

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema": self.schema,
            "id": self.id,
            "description": self.description,
            "from_image": self.from_image,
            "target_os": self.target_os,
            "apt_packages": list(self.apt_packages),
            "pip_packages": list(self.pip_packages),
            "env": dict(sorted(self.env.items())),
            "setup_commands": list(self.setup_commands),
        }
        if self.copy_files:
            out["copy_files"] = dict(sorted(self.copy_files.items()))
        return out


@dataclass(frozen=True)
class EnvPackSpec:
    """Layer B reusable capability pack loaded from ``environments/packs/<id>.json``."""

    id: str
    description: str
    target_os: str = "linux"
    apt_packages: tuple[str, ...] = ()
    pip_packages: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    setup_commands: tuple[str, ...] = ()
    schema: str = PACK_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != PACK_SCHEMA:
            raise ValueError(f"unsupported pack schema {self.schema!r}; expected {PACK_SCHEMA!r}")
        validate_id(self.id, "pack id")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("pack description must be a non-empty string")
        if self.target_os not in VALID_TARGET_OS:
            raise ValueError(f"unsupported target_os {self.target_os!r}; expected one of {sorted(VALID_TARGET_OS)}")
        object.__setattr__(self, "apt_packages", _tuple_validated(self.apt_packages, validate_apt_package, "apt_packages"))
        object.__setattr__(self, "pip_packages", _tuple_validated(self.pip_packages, validate_pip_package, "pip_packages"))
        object.__setattr__(self, "env", validate_env_map(self.env))
        object.__setattr__(self, "setup_commands", _tuple_validated(self.setup_commands, validate_setup_command, "setup_commands"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "id": self.id,
            "description": self.description,
            "target_os": self.target_os,
            "apt_packages": list(self.apt_packages),
            "pip_packages": list(self.pip_packages),
            "env": dict(sorted(self.env.items())),
            "setup_commands": list(self.setup_commands),
        }


@dataclass(frozen=True)
class OverlaySpec:
    """Layer C (benchmark-specific) or Layer D (per-task) declarative overlay."""

    name: str = ""
    apt_packages: tuple[str, ...] = ()
    pip_packages: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    copy_files: dict[str, str] = field(default_factory=dict)
    setup_commands: tuple[str, ...] = ()
    git_repo: str | None = None
    git_ref: str | None = None

    def __post_init__(self) -> None:
        if self.name:
            validate_id(self.name, "overlay name")
        elif not isinstance(self.name, str):
            raise ValueError("overlay name must be a string")
        object.__setattr__(self, "apt_packages", _tuple_validated(self.apt_packages, validate_apt_package, "apt_packages"))
        object.__setattr__(self, "pip_packages", _tuple_validated(self.pip_packages, validate_pip_package, "pip_packages"))
        object.__setattr__(self, "env", validate_env_map(self.env))
        object.__setattr__(self, "copy_files", validate_copy_files(self.copy_files))
        object.__setattr__(self, "setup_commands", _tuple_validated(self.setup_commands, validate_setup_command, "setup_commands"))
        if self.git_repo is not None:
            validate_git_repo(self.git_repo)
        if self.git_ref is not None:
            validate_git_ref(self.git_ref)

    def is_empty(self) -> bool:
        return not (
            self.apt_packages
            or self.pip_packages
            or self.env
            or self.copy_files
            or self.setup_commands
            or self.git_repo
            or self.git_ref
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "apt_packages": list(self.apt_packages),
            "pip_packages": list(self.pip_packages),
            "env": dict(sorted(self.env.items())),
            "copy_files": dict(sorted(self.copy_files.items())),
            "setup_commands": list(self.setup_commands),
            "git_repo": self.git_repo,
            "git_ref": self.git_ref,
        }


# ---- Recipe loaders -----------------------------------------------------------------------------------------

def _safe_recipe_path(root: Path, subdir: str, recipe_id: str, label: str) -> Path:
    validate_id(recipe_id, label)
    directory = (Path(root) / "environments" / subdir).resolve()
    target = (directory / f"{recipe_id}.json").resolve()
    if not target.is_relative_to(directory) or target == directory:
        raise ValueError(f"{label} escapes environments/{subdir}: {recipe_id!r}")
    if not target.is_file():
        raise FileNotFoundError(f"unknown {label}: {recipe_id!r} (expected {target})")
    return target


def load_base(root: Path, base_id: str) -> EnvBaseSpec:
    """Load and strictly validate a base recipe from ``environments/base/<base_id>.json``."""
    path = _safe_recipe_path(root, "base", base_id, "base_id")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"base recipe must be a JSON object: {path}")
    spec = EnvBaseSpec(
        schema=raw.get("schema", ""),
        id=raw.get("id", ""),
        description=raw.get("description", ""),
        from_image=raw.get("from_image", ""),
        target_os=raw.get("target_os", "linux"),
        apt_packages=tuple(raw.get("apt_packages", ())),
        pip_packages=tuple(raw.get("pip_packages", ())),
        env=dict(raw.get("env", {})),
        copy_files=dict(raw.get("copy_files", {})),
        setup_commands=tuple(raw.get("setup_commands", ())),
    )
    if spec.id != base_id:
        raise ValueError(f"base recipe id mismatch: file {base_id!r} declares id {spec.id!r}")
    return spec


def load_pack(root: Path, pack_id: str) -> EnvPackSpec:
    """Load and strictly validate a capability pack from ``environments/packs/<pack_id>.json``."""
    path = _safe_recipe_path(root, "packs", pack_id, "pack_id")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"pack recipe must be a JSON object: {path}")
    spec = EnvPackSpec(
        schema=raw.get("schema", ""),
        id=raw.get("id", ""),
        description=raw.get("description", ""),
        target_os=raw.get("target_os", "linux"),
        apt_packages=tuple(raw.get("apt_packages", ())),
        pip_packages=tuple(raw.get("pip_packages", ())),
        env=dict(raw.get("env", {})),
        setup_commands=tuple(raw.get("setup_commands", ())),
    )
    if spec.id != pack_id:
        raise ValueError(f"pack recipe id mismatch: file {pack_id!r} declares id {spec.id!r}")
    return spec


def list_bases(root: Path) -> list[EnvBaseSpec]:
    """List all validated base recipes under ``environments/base/`` sorted by ID."""
    base_dir = Path(root) / "environments" / "base"
    if not base_dir.is_dir():
        return []
    return [load_base(root, path.stem) for path in sorted(base_dir.glob("*.json"))]


def list_packs(root: Path) -> list[EnvPackSpec]:
    """List all validated capability packs under ``environments/packs/`` sorted by ID."""
    packs_dir = Path(root) / "environments" / "packs"
    if not packs_dir.is_dir():
        return []
    return [load_pack(root, path.stem) for path in sorted(packs_dir.glob("*.json"))]


# ---- Dockerfile rendering helpers ---------------------------------------------------------------------------

def _render_layer_steps(
    lines: list[str],
    *,
    env: Mapping[str, str],
    apt_packages: Sequence[str],
    pip_packages: Sequence[str],
    copy_files: Mapping[str, str] = (),
    git_repo: str | None = None,
    git_ref: str | None = None,
    setup_commands: Sequence[str] = (),
) -> None:
    for key in sorted(env):
        lines.append(f'ENV {key}="{_escape_df_double_quoted(env[key])}"')
    if apt_packages:
        pkgs = " ".join(apt_packages)
        lines.append(
            "RUN --mount=type=cache,target=/var/cache/apt,sharing=locked "
            "--mount=type=cache,target=/var/lib/apt/lists,sharing=locked "
            f"DEBIAN_FRONTEND=noninteractive apt-get update && "
            f"DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends {pkgs} && "
            f"rm -rf /var/lib/apt/lists/*"
        )
    if pip_packages:
        pkgs = " ".join(shlex.quote(p) for p in pip_packages)
        lines.append(
            "RUN --mount=type=cache,target=/root/.cache/pip "
            "if python3 -m pip install --help 2>&1 | grep -q -- --break-system-packages; then "
            f"python3 -m pip install --break-system-packages {pkgs}; "
            f"else python3 -m pip install {pkgs}; fi"
        )
    if isinstance(copy_files, Mapping):
        for src in sorted(copy_files):
            dest = copy_files[src]
            lines.append(f"COPY {json.dumps([src, dest])}")
    if git_repo and git_ref:
        lines.append(
            f"RUN git clone {shlex.quote(git_repo)} /workspace/repo && "
            f"git -C /workspace/repo checkout {shlex.quote(git_ref)}"
        )
    elif git_repo:
        lines.append(f"RUN git clone {shlex.quote(git_repo)} /workspace/repo")
    elif git_ref:
        lines.append(f"RUN git -C /workspace/repo checkout {shlex.quote(git_ref)}")
    for cmd in setup_commands:
        lines.append(f"RUN {cmd}")


# ---- 4-Layer Composable Environment Spec --------------------------------------------------------------------

@dataclass(frozen=True)
class ComposableEnvSpec:
    """Declarative 4-layer local environment composition specification."""

    base: str
    packs: tuple[str, ...] = ()
    benchmark_overlay: OverlaySpec | None = None
    task_overlay: OverlaySpec | None = None
    target_os: str = "linux"
    gpus: bool = False
    network: str = "none"

    def __post_init__(self) -> None:
        validate_id(self.base, "base")
        if isinstance(self.packs, (str, bytes)):
            raise ValueError("packs must be a sequence of pack IDs, not a bare string")
        deduped_packs = tuple(dict.fromkeys(validate_id(p, "pack") for p in self.packs))
        object.__setattr__(self, "packs", deduped_packs)
        if self.benchmark_overlay is not None and not isinstance(self.benchmark_overlay, OverlaySpec):
            raise ValueError("benchmark_overlay must be an OverlaySpec or None")
        if self.task_overlay is not None and not isinstance(self.task_overlay, OverlaySpec):
            raise ValueError("task_overlay must be an OverlaySpec or None")
        if (
            self.benchmark_overlay is not None
            and self.benchmark_overlay.git_repo is not None
            and self.task_overlay is not None
            and self.task_overlay.git_repo is not None
        ):
            raise ValueError("Only one overlay may set git_repo; use git_ref on task_overlay to switch commits")
        if self.target_os not in VALID_TARGET_OS:
            raise ValueError(f"unsupported target_os {self.target_os!r}; expected one of {sorted(VALID_TARGET_OS)}")
        if not isinstance(self.gpus, bool):
            raise ValueError("gpus must be a bool")
        if self.network not in VALID_NETWORKS:
            raise ValueError(f"unsupported network {self.network!r}; expected one of {sorted(VALID_NETWORKS)}")

    def resolve(self, root: Path | None = None) -> tuple[EnvBaseSpec, tuple[EnvPackSpec, ...]]:
        base_root = Path(root) if root is not None else data_root()
        base_spec = load_base(base_root, self.base)
        pack_specs = tuple(load_pack(base_root, pid) for pid in self.packs)
        return base_spec, pack_specs

    def spec_hash(self, root: Path | None = None) -> str:
        """Deterministic SHA-256 digest over resolved base, packs, overlays, target_os, and gpus."""
        base_root = Path(root) if root is not None else data_root()
        base_spec, pack_specs = self.resolve(base_root)
        base_dict = base_spec.to_dict()
        if base_spec.copy_files:
            base_copy_hashes: dict[str, str] = {}
            root_resolved = base_root.resolve()
            for rel_src in sorted(base_spec.copy_files):
                candidate = (root_resolved / rel_src).resolve()
                if not candidate.is_relative_to(root_resolved) or not candidate.is_file():
                    raise FileNotFoundError(f"base copy_files source missing or outside root: {rel_src!r}")
                base_copy_hashes[rel_src] = _sha256_file(candidate)
            base_dict["copy_files_sha256"] = base_copy_hashes
        payload = {
            "schema": COMPOSABLE_SCHEMA,
            "base": base_dict,
            "packs": [p.to_dict() for p in pack_specs],
            "benchmark_overlay": (
                self.benchmark_overlay.to_dict()
                if self.benchmark_overlay is not None and not self.benchmark_overlay.is_empty()
                else None
            ),
            "task_overlay": (
                self.task_overlay.to_dict()
                if self.task_overlay is not None and not self.task_overlay.is_empty()
                else None
            ),
            "target_os": self.target_os,
            "gpus": self.gpus,
            "network": self.network,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def has_copy_files(self) -> bool:
        return bool(
            (self.benchmark_overlay and self.benchmark_overlay.copy_files)
            or (self.task_overlay and self.task_overlay.copy_files)
        )

    def copy_file_sources(self) -> tuple[str, ...]:
        sources: list[str] = []
        if self.benchmark_overlay and self.benchmark_overlay.copy_files:
            sources.extend(sorted(self.benchmark_overlay.copy_files))
        if self.task_overlay and self.task_overlay.copy_files:
            sources.extend(sorted(self.task_overlay.copy_files))
        return tuple(dict.fromkeys(sources))

    def base_spec_hash(self, root: Path | None = None) -> str:
        """Deterministic SHA-256 of the standalone Layer A base spec (used for GHCR prebuilt-base caching)."""
        base_spec = load_base(root, self.base)
        return ComposableEnvSpec(base=self.base, target_os=base_spec.target_os).spec_hash(root)

    def prebuilt_base_tag(self, root: Path | None = None, *, registry: str = "ghcr.io/dynamicbench") -> str:
        """Return the content-addressed prebuilt base image tag ``<registry>/base-<id>:spec-<hash16>``."""
        reg = validate_repo_name(registry.rstrip("/"))
        tag = f"{reg}/base-{self.base}:spec-{self.base_spec_hash(root)[:16]}"
        return validate_from_image(tag)

    def render_dockerfile(self, root: Path | None = None, *, prebuilt_base_ref: str | None = None) -> str:
        """Render a deterministic, BuildKit-cache-friendly Dockerfile in exact A -> B -> C -> D layer order.

        When ``prebuilt_base_ref`` is supplied (e.g. a verified GHCR ``base-<id>:spec-<hash16>`` image),
        Layer A steps are skipped because they are already baked into ``prebuilt_base_ref``.
        """
        base_spec, pack_specs = self.resolve(root)
        digest_hex = self.spec_hash(root)
        from_ref = validate_from_image(prebuilt_base_ref) if prebuilt_base_ref else base_spec.from_image
        lines: list[str] = [
            "# syntax=docker/dockerfile:1",
            "# Auto-generated by dynbench.platforms.composable_env (4-layer local BuildKit recipe)",
            f"# --- Layer A: Base ({base_spec.id}) ---",
            f"FROM {from_ref}",
            f'LABEL org.dynbench.schema="{COMPOSABLE_SCHEMA}"',
            f'LABEL org.dynbench.base="{_escape_df_double_quoted(base_spec.id)}"',
            f'LABEL org.dynbench.target_os="{_escape_df_double_quoted(self.target_os)}"',
            f'LABEL org.dynbench.spec_hash="{digest_hex}"',
            "WORKDIR /workspace",
        ]
        if not prebuilt_base_ref:
            _render_layer_steps(
                lines,
                env=base_spec.env,
                apt_packages=base_spec.apt_packages,
                pip_packages=base_spec.pip_packages,
                copy_files=base_spec.copy_files,
                setup_commands=base_spec.setup_commands,
            )

        for pack in pack_specs:
            lines.append(f"# --- Layer B: Capability Pack ({pack.id}) ---")
            _render_layer_steps(
                lines,
                env=pack.env,
                apt_packages=pack.apt_packages,
                pip_packages=pack.pip_packages,
                setup_commands=pack.setup_commands,
            )

        if self.benchmark_overlay is not None and not self.benchmark_overlay.is_empty():
            label = f" ({self.benchmark_overlay.name})" if self.benchmark_overlay.name else ""
            lines.append(f"# --- Layer C: Benchmark Overlay{label} ---")
            _render_layer_steps(
                lines,
                env=self.benchmark_overlay.env,
                apt_packages=self.benchmark_overlay.apt_packages,
                pip_packages=self.benchmark_overlay.pip_packages,
                copy_files=self.benchmark_overlay.copy_files,
                git_repo=self.benchmark_overlay.git_repo,
                git_ref=self.benchmark_overlay.git_ref,
                setup_commands=self.benchmark_overlay.setup_commands,
            )

        if self.task_overlay is not None and not self.task_overlay.is_empty():
            label = f" ({self.task_overlay.name})" if self.task_overlay.name else ""
            lines.append(f"# --- Layer D: Task Overlay{label} ---")
            _render_layer_steps(
                lines,
                env=self.task_overlay.env,
                apt_packages=self.task_overlay.apt_packages,
                pip_packages=self.task_overlay.pip_packages,
                copy_files=self.task_overlay.copy_files,
                git_repo=self.task_overlay.git_repo,
                git_ref=self.task_overlay.git_ref,
                setup_commands=self.task_overlay.setup_commands,
            )

        all_apt = set(base_spec.apt_packages)
        for pack in pack_specs:
            all_apt.update(pack.apt_packages)
        if self.benchmark_overlay:
            all_apt.update(self.benchmark_overlay.apt_packages)
        if self.task_overlay:
            all_apt.update(self.task_overlay.apt_packages)
        if any(pkg.split("=", 1)[0] == "tini" for pkg in all_apt):
            lines.append('ENTRYPOINT ["/usr/bin/tini", "--"]')

        return "\n".join(lines) + "\n"


# ---- Local BuildKit Image Builder ---------------------------------------------------------------------------

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _hash_copy_source(src: str, resolved: Path, ctx_resolved: Path, context_dir: Path) -> str:
    if resolved.is_file():
        return _sha256_file(resolved)
    if resolved.is_dir():
        h = hashlib.sha256()
        for child in sorted(resolved.rglob("*")):
            child_resolved = child.resolve()
            if not child_resolved.is_relative_to(ctx_resolved):
                raise ValueError(
                    f"copy_files source {src!r} contains symlink escaping context_dir {context_dir}: {child.name}"
                )
            if not child_resolved.exists():
                raise FileNotFoundError(
                    f"copy_files source {src!r} contains broken symlink inside context_dir: {child.name}"
                )
            rel_posix = child.relative_to(resolved).as_posix()
            if child_resolved.is_file():
                h.update(f"F:{rel_posix}:{_sha256_file(child_resolved)}\n".encode("utf-8"))
            elif child_resolved.is_dir():
                h.update(f"D:{rel_posix}\n".encode("utf-8"))
            else:
                raise ValueError(f"copy_files source {src!r} contains unsupported special file: {child}")
        return h.hexdigest()
    raise ValueError(f"copy_files source {src!r} is neither a regular file nor directory: {resolved}")


def _resolve_and_hash_copy_files(
    spec: ComposableEnvSpec,
    context_dir: Path,
) -> tuple[dict[str, Path], dict[str, str]]:
    ctx_resolved = Path(context_dir).resolve()
    if not ctx_resolved.is_dir():
        raise FileNotFoundError(f"build context_dir does not exist: {context_dir}")
    resolved_map: dict[str, Path] = {}
    hashes: dict[str, str] = {}
    for src in sorted(spec.copy_file_sources()):
        raw_path = ctx_resolved / src
        resolved = raw_path.resolve()
        if not resolved.is_relative_to(ctx_resolved) or resolved == ctx_resolved:
            raise ValueError(f"copy_files source {src!r} escapes context_dir {context_dir}")
        if not resolved.exists():
            raise FileNotFoundError(f"copy_files source {src!r} does not exist in context_dir {context_dir}")
        resolved_map[src] = resolved
        hashes[src] = _hash_copy_source(src, resolved, ctx_resolved, context_dir)
    return resolved_map, hashes


def _combine_spec_and_copy_hash(base_spec_hash: str, copy_hashes: Mapping[str, str]) -> str:
    if not copy_hashes:
        return base_spec_hash
    payload = {
        "spec_hash": base_spec_hash,
        "copy_files_sha256": dict(sorted(copy_hashes.items())),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _stage_copy_files(tmp_path: Path, resolved_copy_files: Mapping[str, Path]) -> None:
    for src, resolved in sorted(resolved_copy_files.items()):
        staged = tmp_path / src
        staged.parent.mkdir(parents=True, exist_ok=True)
        if resolved.is_file():
            shutil.copy2(resolved, staged)
        elif resolved.is_dir():
            shutil.copytree(resolved, staged, symlinks=False)


class LocalImageBuilder:
    """Build and locally cache composable images via BuildKit without any external registry."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        docker: str = "docker",
        run: RunnerFn = subprocess.run,
        repo_name: str = "dynbench/env",
        prebuilt_base_registry: str | None = None,
    ) -> None:
        self.root = Path(root) if root is not None else data_root()
        self.docker = docker
        self._run = run
        self.repo_name = validate_repo_name(repo_name)
        reg = prebuilt_base_registry if prebuilt_base_registry is not None else (os.environ.get("DYNBENCH_BASE_REGISTRY") or "").strip() or None
        self.prebuilt_base_registry = validate_repo_name(reg.rstrip("/")) if reg else None

    def _probe_prebuilt_base(self, spec: ComposableEnvSpec) -> str | None:
        if not self.prebuilt_base_registry:
            return None
        candidate = spec.prebuilt_base_tag(self.root, registry=self.prebuilt_base_registry)
        try:
            done = self._run(
                [self.docker, "manifest", "inspect", candidate],
                check=False,
                capture_output=True,
                text=True,
                timeout=20,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return candidate if done.returncode == 0 else None

    def effective_hash(self, spec: ComposableEnvSpec, *, context_dir: Path | None = None) -> str:
        """Compute build hash, folding declared ``copy_files`` content SHA-256s when ``context_dir`` is given."""
        base_hash = spec.spec_hash(self.root)
        if spec.has_copy_files() and context_dir is not None:
            _, copy_hashes = _resolve_and_hash_copy_files(spec, Path(context_dir))
            return _combine_spec_and_copy_hash(base_hash, copy_hashes)
        return base_hash

    def image_tag(self, spec: ComposableEnvSpec, *, context_dir: Path | None = None) -> str:
        return f"{self.repo_name}:{self.effective_hash(spec, context_dir=context_dir)[:16]}"

    def _inspect_image_id(self, tag: str) -> str | None:
        try:
            done = self._run(
                [self.docker, "image", "inspect", "--format={{.Id}}", tag],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        image_id = (done.stdout or "").strip()
        if _IMAGE_ID_RE.fullmatch(image_id):
            return image_id
        return None

    def ensure_built(
        self,
        spec: ComposableEnvSpec,
        *,
        context_dir: Path | None = None,
        force: bool = False,
    ) -> str:
        """Ensure ``spec`` is built locally and return a digest-pinned ref (``dynbench/env@sha256:...``)."""
        resolved_copy_files: dict[str, Path] = {}
        copy_hashes: dict[str, str] = {}
        if spec.has_copy_files():
            if context_dir is None:
                raise ValueError("context_dir is required when overlays declare copy_files")
            resolved_copy_files, copy_hashes = _resolve_and_hash_copy_files(spec, Path(context_dir))
        elif context_dir is not None and not Path(context_dir).is_dir():
            raise FileNotFoundError(f"build context_dir does not exist: {context_dir}")

        eff_hash = _combine_spec_and_copy_hash(spec.spec_hash(self.root), copy_hashes)
        tag = f"{self.repo_name}:{eff_hash[:16]}"
        if not force:
            cached_id = self._inspect_image_id(tag)
            if cached_id is not None:
                return f"{self.repo_name}@{cached_id}"

        prebuilt_ref = None if force else self._probe_prebuilt_base(spec)
        base_spec, _ = spec.resolve(self.root)
        base_copy_resolved: dict[str, Path] = {}
        if not prebuilt_ref and base_spec.copy_files:
            root_resolved = self.root.resolve()
            for rel_src in sorted(base_spec.copy_files):
                cand = (root_resolved / rel_src).resolve()
                if not cand.is_relative_to(root_resolved) or not cand.is_file():
                    raise FileNotFoundError(f"base copy_files source missing or outside root: {rel_src!r}")
                base_copy_resolved[rel_src] = cand
        dockerfile_text = spec.render_dockerfile(self.root, prebuilt_base_ref=prebuilt_ref)
        build_env = {**os.environ, "DOCKER_BUILDKIT": "1"}

        with tempfile.TemporaryDirectory(prefix="dynbench-env-build-") as tmp:
            tmp_path = Path(tmp)
            ctx_stage = tmp_path / "ctx"
            ctx_stage.mkdir(parents=True, exist_ok=True)
            dockerfile_path = tmp_path / "Dockerfile"
            dockerfile_path.write_text(dockerfile_text, encoding="utf-8")
            if base_copy_resolved:
                _stage_copy_files(ctx_stage, base_copy_resolved)
            if resolved_copy_files:
                _stage_copy_files(ctx_stage, resolved_copy_files)
            cmd = [self.docker, "build", "-t", tag, "-f", str(dockerfile_path)]
            if force:
                cmd.append("--no-cache")
            cmd.append(str(ctx_stage))
            try:
                built = self._run(
                    cmd,
                    check=False,
                    capture_output=True,
                    text=True,
                    env=build_env,
                    timeout=1800,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError(f"local docker build error for {tag}: {exc}") from exc
            if built.returncode != 0:
                stderr_tail = (built.stderr or "")[-2000:]
                raise RuntimeError(f"local docker build failed for {tag} (exit {built.returncode}):\n{stderr_tail}")

        image_id = self._inspect_image_id(tag)
        if image_id is None:
            raise RuntimeError(f"built image {tag} could not be resolved to a sha256 digest via docker image inspect")
        return f"{self.repo_name}@{image_id}"

    def to_container_base_spec(
        self,
        spec: ComposableEnvSpec,
        *,
        context_dir: Path | None = None,
        force: bool = False,
        **container_kwargs: Any,
    ) -> ContainerBaseSpec:
        """Build (or reuse) ``spec`` locally and return a ``ContainerBaseSpec`` ready for ``ContainerPool``."""
        image_ref = self.ensure_built(spec, context_dir=context_dir, force=force)
        return ContainerBaseSpec(
            image=image_ref,
            network=spec.network,
            gpus=spec.gpus,
            **container_kwargs,
        )


# ---- Unified Multi-OS Host Execution Planner ----------------------------------------------------------------

def _is_valid_remote_macos_backend(val: str) -> bool:
    low = val.lower()
    if low in ("remote", "remote-runner", "remote-macos-runner", "remote-tart"):
        return True
    if low.startswith("remote:"):
        rest = val[len("remote:"):].strip()
        if not rest:
            return False
        if "://" in rest:
            scheme, after = rest.split("://", 1)
            if scheme.lower() not in ("http", "https", "ssh"):
                return False
            host = after.split("/", 1)[0].strip()
            return bool(host)
        return True
    if low.startswith(("http://", "https://", "ssh://")):
        after = val.split("://", 1)[1].strip()
        host = after.split("/", 1)[0].strip()
        return bool(host)
    return False


def _is_valid_remote_gpu_backend(value: str) -> bool:
    """Validate explicit remote GPU runner specs (remote-gpu-runner, remote:<url>, ssh/https, modal:/runpod:)."""
    val = value.strip()
    if not val or any(ch.isspace() or ord(ch) < 32 for ch in val):
        return False
    low = val.lower()
    if low == "remote-gpu-runner":
        return True
    if low.startswith(("modal:", "runpod:")):
        rest = val.split(":", 1)[1].strip()
        return bool(rest)
    return _is_valid_remote_macos_backend(val)


def resolve_host_execution_plan(
    spec: ComposableEnvSpec,
    *,
    host_os: str | None = None,
    host_arch: str | None = None,
    has_docker: bool | None = None,
    has_kvm: bool | None = None,
    has_gpu: bool | None = None,
    desktop_backend: str | None = None,
    gpu_backend: str | None = None,
) -> dict[str, Any]:
    """Compute a unified multi-OS execution plan for a single Linux KVM host (or macOS/Windows host).

    Covers all four DynBench target operating systems:
      - ``linux``: local BuildKit Docker container + optional ``--gpus`` + ``ContainerPool``.
      - ``linux-desktop``: lightweight Docker GUI container (Xvfb + XFCE + VNC) on any Docker host,
        or KVM VM when explicitly requested via ``desktop_backend``.
      - ``windows-desktop``: unified Docker-wrapped KVM guest backend (``docker-kvm-windows``)
        requiring Docker + ``/dev/kvm`` on Linux.
      - ``macos-desktop``: native ``macos-tart`` on Apple Silicon hosts, OR pluggable user-configured
        KVM/Docker or remote runner backend (``DYNBENCH_MACOS_BACKEND`` / ``desktop_backend``) on
        Linux KVM hosts, with explicit notice that proprietary macOS images are user-supplied.
    """
    local_os = _norm_os(_platform.system())
    host_os_auto = host_os is None
    eff_os = local_os if host_os_auto else _norm_os(host_os)
    probing_local = host_os_auto or eff_os == local_os
    eff_arch = _norm_arch(_platform.machine()) if host_arch is None else _norm_arch(host_arch)
    if has_docker is None:
        eff_docker = (shutil.which("docker") is not None) if probing_local else False
    else:
        eff_docker = bool(has_docker)
    if has_kvm is None:
        eff_kvm = os.access("/dev/kvm", os.R_OK | os.W_OK) if (probing_local and eff_os == "linux") else False
    else:
        eff_kvm = bool(has_kvm)
    if has_gpu is None:
        eff_gpu = (shutil.which("nvidia-smi") is not None) if probing_local else False
    else:
        eff_gpu = bool(has_gpu)

    host_summary = {
        "os": eff_os,
        "arch": eff_arch,
        "docker": eff_docker,
        "kvm": eff_kvm,
        "gpu": eff_gpu,
    }

    base_plan: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "target_os": spec.target_os,
        "base": spec.base,
        "packs": list(spec.packs),
        "gpus": spec.gpus,
        "network": spec.network,
        "host": host_summary,
        "docker_flags": [],
        "missing_requirements": [],
        "user_supplied_image_required": False,
        "notes": [],
    }

    # 1. Linux CLI / Code / SWE / Harbor / GPU
    if spec.target_os == "linux":
        if spec.gpus:
            cfg_gpu = (
                gpu_backend
                if gpu_backend is not None
                else os.environ.get("DYNBENCH_GPU_BACKEND", "")
            ).strip()
            cfg_gpu_low = cfg_gpu.lower()

            # 1a. Remote GPU runner (works from any host, including CPU-only Linux or macOS)
            if cfg_gpu and _is_valid_remote_gpu_backend(cfg_gpu):
                return {
                    **base_plan,
                    "backend": "remote-gpu-runner",
                    "strategy": "remote-gpu-dispatch",
                    "runtime": "RemoteGPURunner",
                    "configured_backend": cfg_gpu,
                    "runnable": True,
                    "gpu_timing_valid": True,
                    "eval_mode": "gpu_remote",
                    "missing_requirements": [],
                    "docker_flags": [],
                    "reason": None,
                    "notes": [
                        "Dispatches CUDA/Triton kernel execution and timing to the configured remote GPU backend.",
                        "Local host does not require a physical NVIDIA GPU.",
                    ],
                }

            # 1b. Explicit CPU-only kernel precheck (nvcc compile gate + TRITON_INTERPRET=1)
            if cfg_gpu_low in ("cpu-kernel-precheck", "compile-only", "triton-interpret"):
                missing = [] if eff_docker else ["docker"]
                runnable = not missing
                return {
                    **base_plan,
                    "backend": "cpu-kernel-precheck",
                    "strategy": "cpu-compile-and-triton-interpret",
                    "runtime": "ContainerPool" if spec.network == "none" else "DockerRunner",
                    "configured_backend": cfg_gpu,
                    "runnable": runnable,
                    "gpu_timing_valid": False,
                    "eval_mode": "cpu_precheck",
                    "missing_requirements": missing,
                    "docker_flags": [],
                    "docker_env": {
                        "TRITON_INTERPRET": "1",
                        "DYNBENCH_KERNEL_MODE": "cpu_precheck",
                    },
                    "reason": None if runnable else "CPU kernel precheck requires Docker on this host.",
                    "notes": [
                        "Runs nvcc static compilation checks and Triton CPU-interpreter functional verification without a GPU.",
                        "GPU performance/speedup metrics (e.g. fast_p) are disabled; never mix cpu_precheck results into GPU speed leaderboards.",
                    ],
                }

            # 1c. Unrecognized explicit gpu_backend
            if cfg_gpu and cfg_gpu_low not in ("local", "docker-local", "docker-nvidia"):
                return {
                    **base_plan,
                    "backend": "unsupported",
                    "strategy": "unsupported-gpu-backend",
                    "runtime": "DockerRunner",
                    "configured_backend": cfg_gpu,
                    "runnable": False,
                    "gpu_timing_valid": False,
                    "missing_requirements": ["supported-gpu-backend"],
                    "docker_flags": [],
                    "reason": (
                        f"unsupported gpu_backend {cfg_gpu!r} for linux GPU workload "
                        "(supported: None/'docker-nvidia', 'remote-gpu-runner' / 'ssh://...' / 'https://...' / 'modal:...' / 'runpod:...', "
                        "or 'cpu-kernel-precheck')"
                    ),
                    "notes": [
                        "Configure DYNBENCH_GPU_BACKEND or --gpu-backend to a supported backend.",
                    ],
                }

        missing: list[str] = []
        if not eff_docker:
            missing.append("docker")
        if spec.gpus and not eff_gpu:
            missing.append("gpu")
        docker_flags = ["--gpus", "all"] if spec.gpus else []
        runnable = not missing
        reason = None
        if missing:
            reason = f"Host is missing required capabilities for linux execution: {', '.join(missing)}"
        extra: dict[str, Any] = {}
        if spec.gpus:
            extra["gpu_timing_valid"] = eff_gpu
            if not eff_gpu:
                extra["fallback_backends"] = ["remote-gpu-runner", "cpu-kernel-precheck"]
        return {
            **base_plan,
            **extra,
            "backend": "docker-local",
            "strategy": "local-buildkit-container",
            "runtime": "ContainerPool" if spec.network == "none" else "DockerRunner",
            "runnable": runnable,
            "missing_requirements": missing,
            "docker_flags": docker_flags,
            "reason": reason,
            "notes": [
                "Images are composed locally via BuildKit (or reuse GHCR prebuilt bases when configured).",
                *(["Passes --gpus all for NVIDIA CUDA workloads."] if spec.gpus else []),
                *(
                    [
                        "No local NVIDIA GPU detected: set --gpu-backend remote-gpu-runner (or DYNBENCH_GPU_BACKEND=ssh://...) for full GPU timing, or --gpu-backend cpu-kernel-precheck for nvcc compile & TRITON_INTERPRET=1 checks."
                    ]
                    if (spec.gpus and not eff_gpu)
                    else []
                ),
            ],
        }

    # 2. Linux Desktop (Docker Xvfb+XFCE+VNC by default, or KVM VM if requested)
    if spec.target_os == "linux-desktop":
        req_backend = (desktop_backend or "").strip().lower()
        if req_backend == "docker-kvm-linux":
            missing = []
            if eff_os != "linux":
                missing.append("linux-host")
            if not eff_docker:
                missing.append("docker")
            if not eff_kvm:
                missing.append("kvm")
            if spec.gpus and not eff_gpu:
                missing.append("gpu")
            runnable = not missing
            docker_flags = ["--device", "/dev/kvm"] + (["--gpus", "all"] if spec.gpus else [])
            return {
                **base_plan,
                "backend": "docker-kvm-linux",
                "strategy": "docker-wrapped-kvm-vm",
                "runtime": "QemuDockerVM",
                "runnable": runnable,
                "missing_requirements": missing,
                "docker_flags": docker_flags,
                "reason": None if runnable else f"KVM Linux desktop requires: {', '.join(missing)}",
                "notes": ["Runs full Linux desktop guest inside Docker-wrapped QEMU/KVM."],
            }
        if req_backend not in ("", "docker-linux", "docker-linux-desktop"):
            return {
                **base_plan,
                "backend": "unsupported",
                "strategy": "unsupported-desktop-backend",
                "runtime": "ContainerDesktop",
                "configured_backend": desktop_backend,
                "runnable": False,
                "missing_requirements": ["supported-desktop-backend"],
                "docker_flags": [],
                "reason": (
                    f"unsupported desktop_backend {desktop_backend!r} for linux-desktop "
                    "(supported: None, 'docker-linux', 'docker-kvm-linux')"
                ),
                "notes": [
                    "Pass desktop_backend='docker-linux' (default) for lightweight Xvfb/XFCE/VNC or 'docker-kvm-linux' for KVM.",
                ],
            }

        missing = [] if eff_docker else ["docker"]
        if spec.gpus and not eff_gpu:
            missing.append("gpu")
        runnable = not missing
        return {
            **base_plan,
            "backend": "docker-linux-desktop",
            "strategy": "docker-xvfb-xfce-vnc",
            "runtime": "ContainerDesktop",
            "runnable": runnable,
            "missing_requirements": missing,
            "docker_flags": ["--gpus", "all"] if spec.gpus else [],
            "reason": None if runnable else f"Linux desktop container requires: {', '.join(missing)}",
            "notes": [
                "Lightweight Xvfb + XFCE4 + x11vnc/noVNC container runs on any Docker host without KVM.",
                "Pass desktop_backend='docker-kvm-linux' on a Linux KVM host when full VM kernel isolation is required.",
            ],
        }

    # 3. Windows Desktop (Unified Docker-wrapped KVM guest backend)
    if spec.target_os == "windows-desktop":
        req_backend = (desktop_backend or "").strip().lower()
        if req_backend not in ("", "docker-kvm-windows"):
            return {
                **base_plan,
                "backend": "unsupported",
                "strategy": "unsupported-desktop-backend",
                "runtime": "WindowsVM",
                "configured_backend": desktop_backend,
                "runnable": False,
                "missing_requirements": ["supported-desktop-backend"],
                "docker_flags": [],
                "user_supplied_image_required": True,
                "reason": (
                    f"unsupported desktop_backend {desktop_backend!r} for windows-desktop "
                    "(supported: None, 'docker-kvm-windows')"
                ),
                "notes": [
                    "Runs Windows guest inside Docker-wrapped QEMU/KVM on a unified Linux host.",
                ],
            }
        missing = []
        if eff_os != "linux":
            missing.append("linux-host")
        if eff_arch != "x86_64":
            missing.append("x86_64")
        if not eff_docker:
            missing.append("docker")
        if not eff_kvm:
            missing.append("kvm")
        runnable = not missing
        return {
            **base_plan,
            "backend": "docker-kvm-windows",
            "strategy": "docker-wrapped-kvm-guest",
            "runtime": "WindowsVM",
            "runnable": runnable,
            "missing_requirements": missing,
            "docker_flags": ["--device", "/dev/kvm"],
            "user_supplied_image_required": True,
            "reason": (
                None
                if runnable
                else f"Windows desktop KVM guest requires Linux x86_64 + Docker + /dev/kvm (missing: {', '.join(missing)})"
            ),
            "notes": [
                "Runs Windows guest inside Docker-wrapped QEMU/KVM on a unified Linux host.",
                "DynBench does not bundle proprietary Windows OS images; operator supplies a pinned Windows base disk.",
            ],
        }

    # 4. Android Mobile Agent (KVM AVD QuickBoot snapshot, lightweight Redroid container, or remote runner)
    if spec.target_os == "android-emulator":
        cfg_android = (
            desktop_backend
            if desktop_backend is not None
            else os.environ.get("DYNBENCH_ANDROID_BACKEND", "")
        ).strip()
        cfg_android_low = cfg_android.lower()

        if cfg_android and (cfg_android_low == "remote-android-runner" or _is_valid_remote_macos_backend(cfg_android)):
            return {
                **base_plan,
                "backend": "remote-android-runner",
                "strategy": "remote-adb-avd-dispatch",
                "runtime": "RemoteAndroidRunner",
                "configured_backend": cfg_android,
                "runnable": True,
                "missing_requirements": [],
                "docker_flags": [],
                "reason": None,
                "notes": [
                    "Dispatches Android mobile-agent episodes to a remote ADB/AVD runner.",
                    "Supports QuickBoot snapshots and hidden ADB verifier channels without local KVM.",
                ],
            }

        if cfg_android_low in ("docker-redroid", "redroid", "android-container"):
            missing = []
            if eff_os != "linux":
                missing.append("linux-host")
            if not eff_docker:
                missing.append("docker")
            runnable = not missing
            return {
                **base_plan,
                "backend": "docker-redroid",
                "strategy": "native-linux-redroid-container",
                "runtime": "RedroidContainer",
                "configured_backend": cfg_android,
                "runnable": runnable,
                "missing_requirements": missing,
                "docker_flags": ["--device", "/dev/binder"],
                "lite_alignment_required": True,
                "reason": (
                    None
                    if runnable
                    else f"docker-redroid requires Linux + Docker + binder_linux (missing: {', '.join(missing)})"
                ),
                "notes": [
                    "Lightweight native-kernel Android container (Redroid): no QEMU overhead, ~5s boot, high concurrency.",
                    "Requires Linux binder_linux kernel module and Equivalence Alignment Gate before replacing KVM AVD.",
                ],
            }

        if cfg_android_low not in ("", "docker-kvm-android", "android-kvm", "kvm"):
            return {
                **base_plan,
                "backend": "unsupported",
                "strategy": "unsupported-desktop-backend",
                "runtime": "AndroidEmulatorVM",
                "configured_backend": cfg_android,
                "runnable": False,
                "missing_requirements": ["supported-desktop-backend"],
                "docker_flags": [],
                "reason": (
                    f"unsupported desktop_backend {cfg_android!r} for android-emulator "
                    "(supported: None/'docker-kvm-android', 'docker-redroid', or 'remote-android-runner' / 'ssh://...' / 'https://...')"
                ),
                "notes": [
                    "Use 'docker-kvm-android' (default KVM AVD + QuickBoot snapshot), 'docker-redroid' (lite Linux container), or 'remote-android-runner'.",
                ],
            }

        missing = []
        if eff_os != "linux":
            missing.append("linux-host")
        if not eff_docker:
            missing.append("docker")
        if not eff_kvm:
            missing.append("kvm")
        runnable = not missing
        return {
            **base_plan,
            "backend": "docker-kvm-android",
            "strategy": "kvm-avd-quickboot-snapshot",
            "runtime": "AndroidEmulatorVM",
            "runnable": runnable,
            "missing_requirements": missing,
            "docker_flags": ["--device", "/dev/kvm"],
            "snapshot_acceleration": "avd-quickboot-qcow2-overlay",
            "reason": (
                None
                if runnable
                else f"Android KVM AVD requires Linux + Docker + /dev/kvm (missing: {', '.join(missing)})"
            ),
            "notes": [
                "Runs open-source AOSP/AVD Android emulator under KVM with read-only QuickBoot snapshots + qcow2 overlay for 2-4s task reset.",
                "AVD system images are pulled on demand into host cache; lightweight ADB/SDK tooling is prebuilt in base-android-emulator.",
                *(
                    ["No local KVM: pass --desktop-backend docker-redroid (Linux binder_linux) or remote-android-runner."]
                    if not runnable
                    else []
                ),
            ],
        }

    # 5. macOS Desktop (Native Apple Silicon Tart OR pluggable user-configured KVM/Docker or remote runner)
    configured_backend = (
        desktop_backend
        if desktop_backend is not None
        else os.environ.get("DYNBENCH_MACOS_BACKEND", "")
    ).strip()
    configured_low = configured_backend.lower()

    # 4a. Remote runner backend (works from any host, including Linux KVM or non-KVM hosts)
    if configured_backend and _is_valid_remote_macos_backend(configured_backend):
        return {
            **base_plan,
            "backend": "remote-macos-runner",
            "strategy": "remote-macos-dispatch",
            "runtime": "RemoteMacOSRunner",
            "configured_backend": configured_backend,
            "runnable": True,
            "missing_requirements": [],
            "docker_flags": [],
            "user_supplied_image_required": True,
            "reason": None,
            "notes": [
                "Dispatches macOS desktop episodes to the user-configured remote macOS runner.",
                "DynBench does not bundle proprietary macOS images; the operator is responsible for guest image provisioning and licensing.",
            ],
        }

    # 4b. Explicit KVM/Docker macOS backend on Linux x86_64 KVM host
    if configured_low in ("docker-kvm-macos", "kvm", "kvm-docker", "qemu-docker"):
        missing = []
        if eff_os != "linux":
            missing.append("linux-host")
        if eff_arch != "x86_64":
            missing.append("x86_64")
        if not eff_docker:
            missing.append("docker")
        if not eff_kvm:
            missing.append("kvm")
        runnable = not missing
        return {
            **base_plan,
            "backend": "docker-kvm-macos",
            "strategy": "docker-wrapped-kvm-guest",
            "runtime": "MacOSVM",
            "configured_backend": configured_backend,
            "runnable": runnable,
            "missing_requirements": missing,
            "docker_flags": ["--device", "/dev/kvm"],
            "user_supplied_image_required": True,
            "reason": (
                None
                if runnable
                else f"docker-kvm-macos backend requires Linux x86_64 + Docker + /dev/kvm (missing: {', '.join(missing)})"
            ),
            "notes": [
                "Uses the user-configured Docker/KVM macOS backend on a unified Linux KVM host.",
                "DynBench does not bundle proprietary macOS images; the operator must supply a licensed macOS guest image.",
            ],
        }

    # 4c. Native Apple Silicon macOS Tart backend
    if eff_os == "darwin" and eff_arch == "arm64" and configured_low in ("", "tart", "macos-tart"):
        tart_ok = (shutil.which("tart") is not None) if host_os_auto else True
        missing = [] if tart_ok else ["tart"]
        return {
            **base_plan,
            "backend": "macos-tart",
            "strategy": "apple-virtualization-tart",
            "runtime": "TartMacDesktop",
            "runnable": tart_ok,
            "missing_requirements": missing,
            "docker_flags": [],
            "user_supplied_image_required": True,
            "reason": None if tart_ok else "Install 'tart' (Apple Virtualization.framework CLI) on Apple Silicon to run macos-tart",
            "notes": [
                "Native Apple Silicon Virtualization.framework guest via Tart (APFS CoW clones).",
                "DynBench does not bundle proprietary macOS images; base macOS VM is pulled/supplied by the operator.",
            ],
        }

    # 4d. Explicit but unrecognized or invalid desktop_backend / DYNBENCH_MACOS_BACKEND
    if configured_backend:
        return {
            **base_plan,
            "backend": "unsupported",
            "strategy": "unsupported-desktop-backend",
            "runtime": "MacOSVM",
            "configured_backend": configured_backend,
            "runnable": False,
            "missing_requirements": ["supported-desktop-backend"],
            "docker_flags": [],
            "user_supplied_image_required": True,
            "reason": (
                f"unsupported desktop_backend {configured_backend!r} for macos-desktop on {eff_os}/{eff_arch}; "
                "supported: 'docker-kvm-macos', 'remote-macos-runner' (or 'remote:<url>' / 'https://<host>' / 'ssh://<host>'), "
                "or 'macos-tart' on darwin/arm64"
            ),
            "notes": [
                "Supported backends: native 'macos-tart' on Apple Silicon, or user-configured 'docker-kvm-macos' / 'remote-macos-runner' via DYNBENCH_MACOS_BACKEND.",
                "DynBench does not bundle proprietary macOS images; operator supplies and licenses the guest image.",
            ],
        }

    # 4e. Linux KVM host without DYNBENCH_MACOS_BACKEND configured yet, or unsupported host
    missing = []
    if eff_os == "linux":
        if not eff_docker:
            missing.append("docker")
        if not eff_kvm:
            missing.append("kvm")
        missing.append("DYNBENCH_MACOS_BACKEND")
        reason = (
            "macOS desktop on Linux requires configuring DYNBENCH_MACOS_BACKEND (or desktop_backend) "
            "to a user-configured KVM/Docker backend ('docker-kvm-macos') or remote runner ('remote-macos-runner') "
            "with a user-supplied macOS image."
        )
    else:
        missing.append("apple-silicon-tart-or-configured-backend")
        reason = (
            f"macOS desktop requires Apple Silicon (macos-tart) or a configured DYNBENCH_MACOS_BACKEND "
            f"(not available natively on {eff_os}/{eff_arch})."
        )
    return {
        **base_plan,
        "backend": "macos-pluggable",
        "strategy": "pluggable-macos-backend",
        "runtime": "MacOSVM",
        "runnable": False,
        "missing_requirements": missing,
        "docker_flags": ["--device", "/dev/kvm"] if (eff_os == "linux" and eff_kvm) else [],
        "user_supplied_image_required": True,
        "reason": reason,
        "notes": [
            "Supported backends: native 'macos-tart' on Apple Silicon, or user-configured 'docker-kvm-macos' / 'remote-macos-runner' via DYNBENCH_MACOS_BACKEND.",
            "DynBench does not bundle proprietary macOS images; operator supplies and licenses the guest image.",
        ],
    }
