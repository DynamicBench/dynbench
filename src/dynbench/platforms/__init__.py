"""Unified desktop platform layer.

One model for every guest OS (Windows, macOS, Linux) running as a QEMU/KVM
guest inside a pinned Docker image on a single host:

* ``layers``        -- base image -> benchmark adapter layer -> per-task overlay
* ``environments``  -- ``DesktopEnvironment`` base class with OS subclasses
* ``qmp``           -- hypervisor-level screenshot / keyboard / mouse (same for all OSes)
* ``guest``         -- verifier-only command channels (HTTP guest server or SSH)
* ``adapters``      -- ``BenchmarkAdapter`` base with WAA / OSWorld / ported-task subclasses
* ``agent``         -- one model-driven episode loop and ``dynbench-desktop-episode/v2`` record
"""

from .actions import Action, ActionError, parse_action
from .layers import DiskChain, LayerSpec, QemuImg
from .environments import (ContainerDesktop, DesktopEnvironment, LinuxVM, MacOSVM, QemuDockerVM, WindowsVM, choose_backend,
                           environment_from_config)
from .adapters import (BenchmarkAdapter, GradeResult, OSWorldAdapter, PortedTaskAdapter, WAAAdapter,
                       adapter_from_config)
from .agent import ModelClient, run_episode

__all__ = [
    "Action", "ActionError", "parse_action",
    "DiskChain", "LayerSpec", "QemuImg",
    "ContainerDesktop", "choose_backend", "DesktopEnvironment", "QemuDockerVM", "WindowsVM", "MacOSVM", "LinuxVM", "environment_from_config",
    "BenchmarkAdapter", "GradeResult", "WAAAdapter", "OSWorldAdapter", "PortedTaskAdapter",
    "adapter_from_config",
    "ModelClient", "run_episode",
]
