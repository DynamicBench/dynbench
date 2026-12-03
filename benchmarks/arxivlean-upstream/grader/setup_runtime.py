#!/usr/bin/env python3
"""Build the pinned MathArena ArXivLean September 2026 Lean 4.34.1 + Comparator runtime.

Aligned 100% with eth-sri/matharena arxivmath/scripts/lean/setup_conjecture_runtime.py
and configs/competitions/arxivlean/september.yaml.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

LEAN_VERSION = "4.34.1"
TOOLCHAIN = f"leanprover/lean4:v{LEAN_VERSION}"
MATHLIB_REV = "d13f23b723b8a846827a245b89c10fc7d3f11612"
EXPECTED_LAKEFILE_SHA256 = "50e05b964813ec231b946f589e6b07de7a9ff89d18c80cb3933eebc0dc9cf516"
EXPECTED_MANIFEST_SHA256 = "9cdb0207e7a4904227af35eef1ddf5186f80cd1deef409fee3f6e0bfc8d07bfd"
DEPENDENCIES = {
    "comparator": "d03acab154d269c06e60e4de7e4cc85deebff94b",
    "lean4export": "076e8e57707e813375e8f9da8bf989799ace9680",
}


def run(args: list[str | Path], *, cwd: Path | None = None) -> None:
    cmd = [str(a) for a in args]
    print("+ " + " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=cwd, check=True)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def elf_interpreter(executable: Path) -> Path:
    headers = subprocess.check_output(["readelf", "-l", str(executable)], text=True)
    match = re.search(r"\[Requesting program interpreter: ([^\]\n]+)\]", headers)
    if not match or not Path(match[1]).is_absolute() or not Path(match[1]).is_file():
        raise RuntimeError("Cannot identify the Lean ELF loader for the sandbox allowlist")
    return Path(match[1]).resolve()


def allow_elf_interpreter(main_file: Path, interpreter: Path) -> None:
    # Landrun's ldd parser omits the ELF interpreter on this toolchain.
    # Permit only that loader, matching MathArena setup_conjecture_runtime.py.
    original = 'let args := #["--best-effort", "--ro", "/", "--rw", "/dev", "-ldd", "-add-exec"]'
    patched = original[:-1] + ', "--rox", ' + json.dumps(str(interpreter)) + "]"
    source = main_file.read_text(encoding="utf-8")
    if patched in source:
        return
    if source.count(original) != 1:
        raise RuntimeError("Unexpected upstream comparator sandbox configuration")
    main_file.write_text(source.replace(original, patched), encoding="utf-8")


def main() -> None:
    root = Path(sys.argv[1]).resolve()
    elan_bin = Path(sys.argv[2]).resolve()
    landrun_src = Path(sys.argv[3]).resolve()

    root.mkdir(parents=True, exist_ok=True)
    external = root / "external"
    external.mkdir(exist_ok=True)
    os.environ["ELAN_HOME"] = str(root / "elan")
    os.environ["XDG_CACHE_HOME"] = str(root / "cache")
    os.environ["PATH"] = f"{elan_bin.parent}:{os.environ['PATH']}"

    run([elan_bin, "toolchain", "install", TOOLCHAIN])
    run([elan_bin, "default", TOOLCHAIN])
    lean_bin = root / "elan" / "toolchains" / f"leanprover--lean4---v{LEAN_VERSION}" / "bin"
    os.environ["PATH"] = f"{lean_bin}:{os.environ['PATH']}"
    run([lean_bin / "lean", "--version"])
    interpreter = elf_interpreter(lean_bin / "lake")

    for name, revision in DEPENDENCIES.items():
        directory = external / name
        if not directory.exists():
            run(["git", "clone", "--depth", "1", "--branch", "v4.34.0",
                 f"https://github.com/leanprover/{name}", directory])
        actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=directory, text=True).strip()
        if actual != revision:
            raise RuntimeError(f"Refusing unexpected {name} revision: {actual} != {revision}")
        (directory / "lean-toolchain").write_text(TOOLCHAIN + "\n", encoding="utf-8")
        if name == "comparator":
            allow_elf_interpreter(directory / "Main.lean", interpreter)
        run(["lake", "build"], cwd=directory)

    landrun = external / "landrun" / "bin" / "landrun"
    landrun.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(landrun_src, landrun)
    os.chmod(landrun, 0o755)

    project = external / "comparator_project"
    project.mkdir(exist_ok=True)
    (project / "lean-toolchain").write_text(TOOLCHAIN + "\n", encoding="utf-8")
    (project / "lakefile.lean").write_text(
        "import Lake\nopen Lake DSL\n\npackage comparatorcheck where\n\n"
        "require mathlib from git\n"
        f'  "https://github.com/leanprover-community/mathlib4" @ "{MATHLIB_REV}"\n\n'
        "lean_lib Challenge where\n  roots := #[`Challenge]\n\n"
        "lean_lib Solution where\n  roots := #[`Solution]\n",
        encoding="utf-8",
    )
    lakefile_hash = sha256(project / "lakefile.lean")
    if lakefile_hash != EXPECTED_LAKEFILE_SHA256:
        raise RuntimeError(f"lakefile.lean hash mismatch: {lakefile_hash} != {EXPECTED_LAKEFILE_SHA256}")

    for mod in ("Challenge", "Solution"):
        (project / f"{mod}.lean").write_text(
            "import Mathlib\n\ntheorem comparator_template_challenge : True := by trivial\n",
            encoding="utf-8",
        )
    run(["lake", "update"], cwd=project)
    manifest_hash = sha256(project / "lake-manifest.json")
    if manifest_hash != EXPECTED_MANIFEST_SHA256:
        raise RuntimeError(f"lake-manifest.json hash mismatch: {manifest_hash} != {EXPECTED_MANIFEST_SHA256}")

    run(["lake", "exe", "cache", "get"], cwd=project)
    run(["lake", "build", "Challenge", "Solution"], cwd=project)

    # Remove downloaded mathlib cache tarballs to keep the image lean while preserving built .olean packages.
    cache_dir = root / "cache"
    if cache_dir.exists():
        shutil.rmtree(cache_dir)

    receipt = {
        "toolchain": TOOLCHAIN,
        "mathlib_revision": MATHLIB_REV,
        "lakefile_sha256": lakefile_hash,
        "manifest_sha256": manifest_hash,
        "dependencies": DEPENDENCIES,
        "sandbox_elf_interpreter": str(interpreter),
    }
    (root / "runtime.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, indent=2), flush=True)


if __name__ == "__main__":
    main()
