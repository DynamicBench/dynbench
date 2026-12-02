from __future__ import annotations

import hashlib
import os
import re
import zipfile
from pathlib import Path


def package_source(root: Path, output: Path) -> dict:
    root = root.resolve()
    if output.suffix != ".zip":
        raise ValueError("Source archive output must end with .zip")
    if not (root / "pyproject.toml").is_file() or not (root / "src/dynbench").is_dir():
        raise ValueError("Run packaging from the DynBench source root")
    selected = [
        root / name
        for name in (
            "README.md",
            "QUICKSTART.md",
            "AGENTS.md",
            "CONTRIBUTING.md",
            "SECURITY.md",
            "CODE_OF_CONDUCT.md",
            "LICENSE",
            "NOTICE",
            "CHANGELOG.md",
            "pyproject.toml",
            "setup.py",
            "MANIFEST.in",
            ".gitignore",
            ".dockerignore",
            ".env.example",
            "requirements-ci.lock",
        )
        if (root / name).is_file()
    ]
    if (root / ".github/CODEOWNERS").exists():
        selected.append(root / ".github/CODEOWNERS")
    if (root / "data/benchmarks/README.md").is_file():
        selected.append(root / "data/benchmarks/README.md")
    for directory, extensions in (
        ("src", {".py"}),
        ("tests", {".py"}),
        ("configs", {".toml", ".json", ".md"}),
        ("benchmarks", {".json", ".jsonl", ".py", ".md", ".txt", ".sh", ".bin", ".conf", ".lean4", ".numpy", ".pkla", ".service"}),
        ("registry", {".json", ".jsonl"}),
        ("schemas", {".json"}),
        ("examples", {".json", ".jsonl", ".md", ".py", ".sh"}),
        ("docs", {".md"}),
        (".github", {".yml", ".yaml", ".md"}),
        ("scripts", {".py", ".sh"}),
        ("results/demo", {".json", ".md"}),
        ("results/history", {".json", ".md", ".jsonl"}),
    ):
        base = root / directory
        if not base.is_dir():
            continue
        selected.extend(
            p
            for p in base.rglob("*")
            if p.is_file()
            and (p.suffix in extensions or p.name in {"Dockerfile", "agent", "healthcheck", "run"})
            and "__pycache__" not in p.parts
        )
    secrets = [v.encode() for k, v in os.environ.items() if re.search(r"KEY|TOKEN|SECRET|PASSWORD", k, re.I) and len(v) >= 12]
    contents = {}
    for path in sorted(set(selected)):
        relative = path.relative_to(root)
        if path.is_symlink() or not path.resolve().is_relative_to(root) or any(part in {".local", ".venv", ".git", "dist", "build", "__pycache__"} for part in relative.parts):
            raise ValueError("Private or symlink path in source selection")
        if ".local." in path.name or (path.name.startswith(".env") and path.name != ".env.example"):
            raise ValueError("Private configuration in source selection")
        data = path.read_bytes()
        if any(secret in data for secret in secrets):
            raise ValueError("Potential credential in selected source files")
        contents[relative.as_posix()] = data
    for line in contents[".env.example"].decode().splitlines():
        if line.strip() and not line.lstrip().startswith("#") and line.partition("=")[2].strip():
            raise ValueError("Environment example must contain empty values only")
    contents["SOURCE_MANIFEST.sha256"] = "".join(hashlib.sha256(data).hexdigest() + "  " + name + "\n"
                                                  for name, data in contents.items()).encode()
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, data in contents.items():
            entry = zipfile.ZipInfo("DynBench/" + name, (2026, 10, 27, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, data)
    with zipfile.ZipFile(temporary) as archive:
        if archive.testzip() is not None:
            raise ValueError("ZIP integrity check failed")
    temporary.replace(output)
    checksum = hashlib.sha256(output.read_bytes()).hexdigest()
    output.with_suffix(output.suffix + ".sha256").write_text(checksum + "  " + output.name + "\n")
    return {"zip": str(output), "files": len(contents), "bytes": output.stat().st_size, "sha256": checksum}
