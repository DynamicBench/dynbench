"""Probe local Docker Desktop contexts without starting a benchmark task."""
from __future__ import annotations

import argparse
import json
import subprocess

from dynbench.execution import DockerContextBackend


def context_names() -> set[str]:
    try:
        output = subprocess.run(["docker", "context", "ls", "--format", "{{.Name}}"],
                                check=True, capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {line.strip() for line in output.splitlines() if line.strip()}


def probe(platform: str, context: str | None, known: set[str]) -> dict:
    if not context:
        return {"platform": platform, "ready": False, "status": "not_configured"}
    if context not in known:
        return {"platform": platform, "context": context, "ready": False, "status": "context_missing"}
    result = DockerContextBackend(platform, context).check()
    return {"platform": platform, "context": context, **result,
            "status": "ready" if result.get("ready") else "unavailable"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--windows-context")
    parser.add_argument("--macos-context")
    args = parser.parse_args()
    known = context_names()
    result = {"known_contexts": sorted(known), "probes": [
        probe("windows-host", args.windows_context, known),
        probe("macos-host", args.macos_context, known),
    ]}
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
