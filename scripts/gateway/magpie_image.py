"""Build the pinned magpie gateway image from configs/gateways/magpie.json.

The source is fetched by Docker straight from the pinned commit (or, with
--local-clone, by the host's git into a temporary checkout); nothing is
vendored into this repository. Prints the image tag and its local image ID.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import tempfile
from pathlib import Path

PIN = Path(__file__).resolve().parents[2] / "configs" / "gateways" / "magpie.json"


def build_command(pin: dict, network: str | None = None) -> list[str]:
    if not re.fullmatch(r"[0-9a-f]{40}", pin["commit"]) or not pin["repository"].startswith("https://"):
        raise ValueError("magpie pin needs an https repository and a full commit hash")
    command = ["docker", "build", "-t", pin["image_tag"]]
    if network:
        # e.g. "host" when the daemon's build proxy listens on the host's loopback.
        command += ["--network", network]
    for name, value in sorted(pin.get("build_args", {}).items()):
        command += ["--build-arg", f"{name}={value}"]
    # Same convention as the native task builds: DYNBENCH_BUILD_PROXY reaches the RUN steps
    # (go mod download needs proxy.golang.org and storage.googleapis.com).
    from dynbench.environments.swe_native import build_proxy_args
    command += build_proxy_args()
    return command + [f"{pin['repository']}#{pin['commit']}"]


def local_checkout(pin: dict, workdir: Path) -> None:
    """Clone with the host's git and check out exactly the pinned commit."""
    subprocess.run(["git", "clone", "-q", "--filter=blob:none", pin["repository"], str(workdir)], check=True)
    subprocess.run(["git", "-C", str(workdir), "checkout", "-q", "--detach", pin["commit"]], check=True)
    head = subprocess.run(["git", "-C", str(workdir), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    if head != pin["commit"]:
        raise SystemExit(f"checked out {head}, expected the pinned {pin['commit']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Print the docker command only")
    parser.add_argument("--network", help="Network for the build's RUN steps, e.g. host")
    parser.add_argument("--local-clone", action="store_true",
                        help="clone with the local git (honours its proxy settings) and build from that checkout, "
                             "for networks where Docker's own git fetch cannot reach the repository")
    args = parser.parse_args()
    pin = json.loads(PIN.read_text(encoding="utf-8"))
    command = build_command(pin, args.network)
    if args.dry_run:
        print(" ".join(command) + ("  (built from a local clone of the pinned commit)" if args.local_clone else ""))
        return 0
    if args.local_clone:
        with tempfile.TemporaryDirectory(prefix="magpie-src-") as workdir:
            local_checkout(pin, Path(workdir))
            subprocess.run(command[:-1] + [workdir], check=True)
    else:
        subprocess.run(command, check=True)
    image_id = subprocess.run(["docker", "image", "inspect", "-f", "{{.Id}}", pin["image_tag"]],
                              check=True, capture_output=True, text=True).stdout.strip()
    print(json.dumps({"image": pin["image_tag"], "image_id": image_id, "commit": pin["commit"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
