"""Locally built, digest-pinned images shared by benchmark kinds.

Classic Docker builds are not bit-reproducible across machines, so each host
pins what it built in ``<state>/images.lock.json``; reports record the
build-context hash for traceability. A lock entry only wins when its context
hash still matches the repository copy.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

from ..execution.docker import HarnessSpec

IMAGE_CONTEXTS = {"pilot-harness": Path("benchmarks/pilot-harness"),
                  "python-code-grader": Path("benchmarks/python-code-grader"),
                  "script-grader": Path("benchmarks/script-grader"),
                  "python-code-grader-numpy": Path("benchmarks/python-code-grader")}
# Images built from another Dockerfile in a shared context (default: <context>/Dockerfile).
DOCKERFILES = {"python-code-grader-numpy": "Dockerfile.numpy"}
# Images that download hash-pinned wheels while building, through the host's proxy if one is set.
NETWORK_BUILDS = {"python-code-grader-numpy", "script-grader"}
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
DEFAULT_GRADER = "dynbench/python-code-grader@sha256:1385d366c3e25ea0a210d140feefb8a08fd4e26058a39aa954b17c1768ce0b81"
# No published pin: resolve_image finds it through the local build lock.
NUMPY_GRADER = "dynbench/python-code-grader-numpy:lock"


def _json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def context_digest(directory: Path, exclude: tuple[str, ...] = ()) -> str:
    h = hashlib.sha256()
    for path in sorted(p for p in directory.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        rel = path.relative_to(directory).as_posix()
        if rel.split("/", 1)[0] in exclude:
            continue
        h.update(rel.encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def lock_path(state_dir: Path) -> Path:
    return state_dir / "images.lock.json"


def _write_lock_atomic(path: Path, lock: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def build_images(root: Path, state_dir: Path, *, no_cache: bool = False, docker: str = "docker") -> dict:
    """Build the shared harness/grader images from the repo Dockerfiles and pin their IDs without clobbering custom lock entries."""
    import fcntl
    state_dir.mkdir(parents=True, exist_ok=True)
    path = lock_path(state_dir)
    built_map = {}
    for name, context in IMAGE_CONTEXTS.items():
        dockerfile = ["-f", str(root / context / DOCKERFILES[name])] if name in DOCKERFILES else []
        if name in NETWORK_BUILDS:
            # Docker leaves the predefined proxy build args out of the build cache key.
            dockerfile += ["--network", "host"] + [
                a for v in PROXY_VARIABLES if os.environ.get(v) for a in ("--build-arg", f"{v}={os.environ[v]}")]
        command = ([docker, "build", "-q", "-t", f"dynbench/{name}:lock"] + dockerfile +
                   (["--no-cache"] if no_cache else []) + [str(root / context)])
        built = subprocess.run(command, check=False, capture_output=True, text=True, timeout=1800)
        if built.returncode != 0:
            # Without the tail of docker's stderr a failed build says nothing about why (proxy, hash, arch).
            raise RuntimeError(f"docker build for {name} failed (exit {built.returncode}):\n{built.stderr[-2000:]}")
        lines = built.stdout.strip().splitlines()
        image_id = lines[-1] if lines else ""
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            raise ValueError(f"unexpected docker build output for {name}")
        built_map[name] = {"image": f"dynbench/{name}@{image_id}", "image_id": image_id,
                           "context": context.as_posix(), "context_sha256": context_digest(root / context),
                           "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "no_cache": no_cache}
    with open(state_dir / ".images.lock.flock", "w") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        lock = _json(path) if path.exists() else {}
        lock.update(built_map)
        _write_lock_atomic(path, lock)
    return {"lock": str(path), "images": built_map}


def ensure_shared_image(name: str, root: Path, state_dir: Path, *, docker: str = "docker") -> str:
    """Build or reuse a single named shared image from IMAGE_CONTEXTS without building unrelated images."""
    if name not in IMAGE_CONTEXTS:
        raise ValueError(f"unknown shared image: {name!r}")
    return ensure_built(root, state_dir, name, IMAGE_CONTEXTS[name], dockerfile=DOCKERFILES.get(name), docker=docker)


def ensure_built(root: Path, state_dir: Path, name: str, context: Path, *, dockerfile: str | None = None,
                 docker: str = "docker") -> str:
    """The image of one build context, built the first time it is needed and reused while the context is unchanged.

    For composed tasks (``composition.grader.image.build`` / ``environment.build``): a benchmark ships a Dockerfile
    whose base is pinned by digest and whose packages are pinned by version / hash. The lock entry is merged into
    ``<state>/images.lock.json`` like the shared images; ``DYNBENCH_BUILD_PROXY`` (or the proxy variables) is passed
    to the build only.
    """
    import fcntl
    path = lock_path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    root_resolved = root.resolve()
    ctx_resolved = (root / context).resolve()
    if not ctx_resolved.is_relative_to(root_resolved):
        raise ValueError(f"build context escapes repository root: {context}")
    if dockerfile:
        df_resolved = (ctx_resolved / dockerfile).resolve()
        if not df_resolved.is_relative_to(root_resolved):
            raise ValueError(f"dockerfile escapes repository root: {dockerfile}")
    digest = context_digest(ctx_resolved)
    with open(state_dir / ".images.lock.flock", "w") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        lock = _json(path) if path.exists() else {}
        entry = lock.get(name)
        if entry and entry.get("context_sha256") == digest and image_present(entry["image"], docker):
            return entry["image"]
        proxy = os.environ.get("DYNBENCH_BUILD_PROXY")
        args = ([a for v in ("HTTP_PROXY", "HTTPS_PROXY") for a in ("--build-arg", f"{v}={proxy}")] if proxy else
                [a for v in PROXY_VARIABLES if os.environ.get(v) for a in ("--build-arg", f"{v}={os.environ[v]}")])
        command = [docker, "build", "-q", "-t", f"dynbench/{name}:lock", "--network", "host", *args]
        if dockerfile:
            command += ["-f", str(root / context / dockerfile)]
        built = subprocess.run(command + [str(root / context)], check=False, capture_output=True, text=True,
                               timeout=3600)
        if built.returncode != 0:
            raise RuntimeError(f"docker build for {name} failed (exit {built.returncode}):\n{built.stderr[-2000:]}")
        lines = built.stdout.strip().splitlines()
        image_id = lines[-1] if lines else ""
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            raise ValueError(f"unexpected docker build output for {name}")
        lock[name] = {"image": f"dynbench/{name}@{image_id}", "image_id": image_id, "context": context.as_posix(),
                      "context_sha256": digest, "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "no_cache": False}
        _write_lock_atomic(path, lock)
        return lock[name]["image"]


def image_present(image: str, docker: str = "docker") -> bool:
    """Whether the daemon holds ``image``; a pinned ``name@sha256:H`` also counts when only its bare ID resolves."""
    candidates = [image] + ([image.rsplit("@", 1)[1]] if "@sha256:" in image else [])
    for candidate in candidates:
        try:
            done = subprocess.run([docker, "image", "inspect", "--format={{.Id}}", candidate], capture_output=True,
                                  text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return False
        if done.returncode == 0 and (candidate == image or done.stdout.strip() == candidate):
            return True
    return False


def resolve_image(image: str, root: Path, state_dir: Path) -> tuple[str, str]:
    """Return (image, source). A fresh local build lock wins over the example pin."""
    name = image.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0]
    path = lock_path(state_dir)
    if name in IMAGE_CONTEXTS and path.exists():
        entry = _json(path).get(name)
        if entry and entry.get("context_sha256") == context_digest(root / IMAGE_CONTEXTS[name]):
            if image_present(entry["image"]):
                return entry["image"], "local-build-lock"
    # A tag-only reference (``:lock``) has no published pin to fall back to.
    if "@sha256:" in image and image_present(image):
        return image, "config-pinned"
    raise ValueError(f"image {image} is not on this Docker host; run `dynbench pilot images` first")


def grader_spec(image: str) -> HarnessSpec:
    # v2 grader drops the submission and the test runner to separate UIDs; it
    # needs only these three capabilities, and /input stays root-readable only.
    return HarnessSpec("python-code-grader/v2", image, ("--",), network="none", result_mode="file",
                       max_seconds=60, cpus=1.0, memory_mb=1024, pids_limit=64, read_only_root=True,
                       cap_add=("SETUID", "SETGID", "DAC_READ_SEARCH"), private_input=True)
