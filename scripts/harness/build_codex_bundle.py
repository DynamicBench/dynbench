"""Build the Codex harness bundle image for this Docker host's architecture.

Downloads the release asset pinned in examples/harnesses/codex/codex.lock.json, checks its sha256,
copies the binary into the bundle context and builds ``dynbench/codex-bundle:<release>``.
Prints the image ID to put into the harness JSON.
"""
import argparse
import hashlib
import json
import platform
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONTEXT = ROOT / "examples" / "harnesses" / "codex"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--arch", choices=["arm64", "amd64"], help="default: the Docker server's architecture")
    args = parser.parse_args()
    lock = json.loads((CONTEXT / "codex.lock.json").read_text())
    arch = args.arch or subprocess.run(["docker", "info", "--format", "{{.Architecture}}"], capture_output=True,
                                       text=True, check=True).stdout.strip()
    arch = {"aarch64": "arm64", "x86_64": "amd64"}.get(arch, arch)
    asset = lock["assets"][arch]
    url = f"https://github.com/openai/codex/releases/download/{lock['release']}/{asset['name']}"
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / asset["name"]
        with urllib.request.urlopen(url, timeout=600) as response, archive.open("wb") as out:
            shutil.copyfileobj(response, out)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        if digest != asset["sha256"]:
            raise SystemExit(f"{asset['name']}: sha256 {digest} does not match the lock")
        context = Path(tmp) / "ctx"
        shutil.copytree(CONTEXT, context, ignore=shutil.ignore_patterns("*.json", "*.md"))
        with tarfile.open(archive) as tar:
            members = {m.name.removeprefix("./"): m for m in tar.getmembers() if m.isfile()}
            for source, dest in lock["files"].items():
                if source not in members:
                    raise SystemExit(f"{asset['name']} has no {source}")
                target = context / dest
                target.write_bytes(tar.extractfile(members[source]).read())
                target.chmod(0o755)
        tag = f"dynbench/codex-bundle:{lock['release']}-{arch}"
        subprocess.run(["docker", "build", "-q", "--platform", f"linux/{arch}", "-t", tag, str(context)], check=True)
    image_id = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", tag], capture_output=True,
                              text=True, check=True).stdout.strip()
    print(json.dumps({"tag": tag, "image": f"dynbench/codex-bundle@{image_id}", "release": lock["release"], "arch": arch}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
