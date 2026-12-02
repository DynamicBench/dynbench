"""Model endpoints served from local containers (judges, reward models, local subjects).

An endpoint with ``container_image`` is started for the run: the pinned image runs with its
``container_port`` published on 127.0.0.1 only, DynBench waits until ``GET /v1/models`` answers,
and the endpoint's ``url`` is set to that address. Every container is removed when the run ends,
also when it fails.
"""
from __future__ import annotations

import subprocess
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import replace
from typing import Callable, Iterator, Sequence

Docker = Callable[[list[str]], subprocess.CompletedProcess]


def _docker(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=600)


def _ready(url: str) -> bool:
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/models", timeout=5) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError):
        return False


@contextmanager
def managed_endpoints(endpoints: Sequence, *, docker: Docker = _docker, ready: Callable[[str], bool] = _ready,
                      timeout: float = 600, sleep=time.sleep) -> Iterator[dict]:
    """Yield {config_id: endpoint with a live url}; endpoints without a container pass through."""
    started, resolved = [], {}
    try:
        for endpoint in endpoints:
            if not getattr(endpoint, "container_image", None) or endpoint.config_id in resolved:
                resolved.setdefault(endpoint.config_id, endpoint)
                continue
            name = f"dynbench-model-{endpoint.config_id[:40]}-{uuid.uuid4().hex[:8]}"
            done = docker(["run", "-d", "--name", name, "--label", "dynbench=model-endpoint",
                           "-p", f"127.0.0.1::{endpoint.container_port}", endpoint.container_image,
                           *endpoint.container_args])
            if done.returncode != 0:
                raise RuntimeError(f"{endpoint.config_id}: model container did not start: {(done.stderr or '')[-300:]}")
            started.append(name)
            mapped = docker(["port", name, f"{endpoint.container_port}/tcp"]).stdout.strip().splitlines()[0]
            url = f"http://127.0.0.1:{mapped.rsplit(':', 1)[1]}/v1"
            deadline = time.monotonic() + timeout
            while not ready(url):
                if time.monotonic() > deadline:
                    raise RuntimeError(f"{endpoint.config_id}: model container not ready after {timeout:.0f}s")
                sleep(2)
            resolved[endpoint.config_id] = replace(endpoint, url=url)
        yield resolved
    finally:
        for name in started:
            docker(["rm", "-f", "-v", name])
