"""Build a local read-only package tree from Dockerfile pins. See docs/arch/nondocker_runtime.md."""
from __future__ import annotations

import argparse
import compileall
import json
import py_compile
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from dynbench.core.io import file_digest
from dynbench.core.resources import data_root, default_state_dir
from dynbench.environments.agent import RECIPES, SITE_PACKAGES, cache_dir, recipe_digest, tree_digest

# digest of {relative path: sha256} at gaia2_filesystem@132e26376f5e963bb59f64bcccdd02188cb08dee
GAIA_TREE = "854fa4aed0be4835be20ddda4b0a0cf2fb9f5efaede9b90915ffc4d426c26c7a"


def unpack(archive, root, bid, recipe):
    source = json.loads((recipe / "source.json").read_text())
    pin = source.get("runtime_upstream") or source["assets"]
    if file_digest(archive) != pin["tarball_sha256"]:
        raise ValueError("Upstream archive digest mismatch")
    if bid == "tau2-bench-upstream":
        paths = {"src/tau2": "packages/tau2", "data/tau2/domains/telecom": "data/tau2/domains/telecom"}
    else:
        paths = {"gaia2-cli/core/gaia2_core": "packages/gaia2_core", "gaia2-cli/cli/gaia2_cli": "packages/gaia2_cli"}
    dockerfile = (recipe / "env/Dockerfile").read_text()
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            rel = Path(*Path(member.name).parts[1:])
            if ".." in rel.parts or rel.is_absolute():
                raise ValueError("Unsafe archive member")
            for prefix, target in paths.items():
                if not rel.is_relative_to(prefix):
                    continue
                if prefix.startswith("data/") and f"/{rel}'" not in dockerfile:
                    continue
                out = root / target / rel.relative_to(prefix)
                out.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(member) as src, out.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
    if not all((root / path).is_dir() for path in paths.values()):
        raise ValueError("Missing pinned upstream packages")


def prepare(bid, assets, state_dir):
    if sys.version_info[:2] != (3, 12) or sys.platform != "linux":
        raise SystemExit("The first two pinned recipes require Linux Python 3.12")
    root = data_root()
    recipe = root / "benchmarks" / bid
    name = bid.removesuffix("-upstream")
    dest = cache_dir(state_dir, bid, recipe_digest(root, bid))
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if dest.exists():
        if tree_digest(dest / "root") != (dest / "manifest.sha256").read_text().strip():
            raise ValueError("Invalid prepared environment")
        return dest
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "stage"
        tree = stage / "root"
        wheelhouse = assets / f"{name}-wheels"
        subprocess.run([sys.executable, "-Im", "pip", "install", "--disable-pip-version-check",
                        "--no-index", "--find-links", str(wheelhouse), "--only-binary=:all:", "--require-hashes",
                        "--no-compile", "--target", str(tree / "packages"),
                        "-r", str(recipe / "requirements-nondocker.txt")], check=True)
        unpack(assets / f"{name}.tar.gz", tree, bid, recipe)
        if bid == "gaia2-upstream":
            shutil.copytree(assets / "backing", tree / "data", symlinks=True)
            if tree_digest(tree / "data") != GAIA_TREE:
                raise ValueError("GAIA2 backing store digest mismatch")
        # The server has no write access to packages. Compile once with portable
        # filenames and checked hashes so cache entries cannot mask changed sources.
        packages = tree / "packages"
        if not compileall.compile_dir(packages, quiet=2, stripdir=str(packages), prependdir=SITE_PACKAGES,
                                      invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH):
            raise ValueError("Package precompilation failed")
        for path in tree.rglob("*"):
            if path.is_symlink():
                raise ValueError("Unexpected link in prepared tree")
            path.chmod(0o755 if path.is_dir() else 0o444)
        (stage / "manifest.sha256").write_text(tree_digest(tree) + "\n")
        stage.rename(dest)
    return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--select", required=True, choices=RECIPES)
    parser.add_argument("--assets", required=True, type=Path)
    parser.add_argument("--state-dir", type=Path, default=default_state_dir())
    args = parser.parse_args()
    print(json.dumps({"prepared": str(prepare(args.select, args.assets, args.state_dir))}))
