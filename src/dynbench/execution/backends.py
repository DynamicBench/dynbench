"""Execution backend registry for reviewed container and local sandbox environments."""
from __future__ import annotations

from dataclasses import replace
from typing import Protocol

from ..core.contracts import DependencyUnavailable
from .docker import SANDBOX_PLATFORMS, DockerRunner, DockerTask, HarnessSpec, RunEvidence


class ExecutionBackend(Protocol):
    platform: str

    def check(self) -> dict: ...

    def run(self, spec: HarnessSpec, task: DockerTask, *, run_id: str | None = None,
            state_dir=None) -> RunEvidence: ...


class DockerContextBackend:
    """Docker CLI backend for a named local Docker context (Engine or Docker Desktop).

    The host platform label is intentionally separate from the container
    environment: Linux Engine and Windows/macOS Docker Desktop contexts can all run
    the same pinned Linux image, while the context name remains in the protocol
    fingerprint and evidence path.
    """

    def __init__(self, platform: str, context: str, runner: DockerRunner | None = None):
        if platform not in {"windows-host", "macos-host", "linux-container"}:
            raise ValueError("Unsupported Docker context platform")
        self.platform = platform
        self.context = context
        self.runner = runner or DockerRunner()

    def check(self) -> dict:
        return self.runner.check(self.context)

    def run(self, spec: HarnessSpec, task: DockerTask, *, run_id: str | None = None,
            state_dir=None) -> RunEvidence:
        configured = replace(spec, docker_context=self.context)
        return self.runner.run(configured, task, run_id=run_id, state_dir=state_dir)


class BackendRegistry:
    """Route a harness to a reviewed backend without platform assumptions."""

    def __init__(self):
        self._backends: dict[str, ExecutionBackend] = {}

    def register(self, platform: str, backend: ExecutionBackend) -> None:
        if platform not in {"linux-container", "windows-host", "macos-host"} | SANDBOX_PLATFORMS:
            raise ValueError("Unsupported execution platform")
        if platform in self._backends or getattr(backend, "platform", platform) != platform:
            raise ValueError("Duplicate or mismatched execution backend")
        self._backends[platform] = backend

    def check(self, platform: str) -> dict:
        backend = self._backends.get(platform)
        if backend is None:
            return {"ready": False, "platform": platform,
                    "missing": [f"Register a reviewed {platform} execution backend"]}
        return {"platform": platform, **backend.check()}

    def run(self, spec: HarnessSpec, task: DockerTask, *, run_id: str | None = None,
            state_dir=None) -> RunEvidence:
        backend = self._backends.get(spec.environment)
        if backend is None:
            raise DependencyUnavailable(f"No execution backend registered for {spec.environment}")
        return backend.run(spec, task, run_id=run_id, state_dir=state_dir)
