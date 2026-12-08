"""Generic hardware-abstracted kernel and operator optimization grading support.

Supports operator / kernel benchmarks such as KernelBench, FlashInfer-Bench, and SOL-ExecBench
through a single declarative ``grader: {"type": "kernel-opt", ...}`` specification:

- **Hardware backend abstraction** (``cuda``, ``rocm``, ``mps``, ``cpu-docker``): detects host
  accelerator availability automatically (or honors ``--env-profile`` / ``backend`` override) and
  records ``hardware_backend`` and ``perf_tier`` on every result row so functional CPU checks are
  never conflated with GPU-timed ``fast_p`` / ``% of SOL`` metrics.
- **Unified execution modes**:
  - ``pytorch_module`` (KernelBench style: reference ``Model`` + ``get_inputs`` / ``get_init_inputs``
    compared against candidate ``ModelNew``).
  - ``callable`` (FlashInfer / SOL-ExecBench / NumPy / Triton style: reference function compared
    against candidate entrypoint over deterministic seeded inputs).
- **Honest CPU-only fallback**: When a host has no GPU and a candidate uses CUDA/Triton inline
  kernels that cannot execute on CPU, the container grader performs real AST / syntax / interface
  contract verification and reports ``perf_tier: "syntax-only-no-gpu"`` (never fabricated timings).
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..benchmarks.base import sha
from ..core.resources import data_root
from ..execution.gpu import detect_cuda_arch_list, detect_gpu_ids

DEFAULT_KERNEL_GRADER_SCRIPT = "benchmarks/_shared/kernel_opt_grader.py"
VALID_MODES = ("pytorch_module", "callable")
VALID_BACKENDS = ("auto", "cuda", "rocm", "mps", "cpu-docker")


def detect_kernel_backend(requested: str = "auto") -> dict[str, Any]:
    """Detect the best available kernel execution backend on this host."""
    req = (requested or "auto").strip().lower()
    if req not in VALID_BACKENDS:
        raise ValueError(f"unsupported kernel backend {requested!r}; expected one of {VALID_BACKENDS}")

    has_cuda = False
    gpu_name: str | None = None
    if shutil.which("nvidia-smi"):
        try:
            proc = subprocess.run(
                ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                has_cuda = True
                gpu_name = proc.stdout.strip().splitlines()[0].strip()
        except (OSError, subprocess.SubprocessError):
            pass

    has_rocm = os.path.exists("/dev/kfd") or bool(shutil.which("rocm-smi"))
    has_mps = os.uname().sysname == "Darwin" and os.uname().machine in ("arm64", "aarch64")

    if req == "auto":
        if has_cuda:
            backend = "cuda"
        elif has_rocm:
            backend = "rocm"
        else:
            backend = "cpu-docker"
    else:
        backend = req

    gpu_ids = detect_gpu_ids() if has_cuda else ()
    cuda_arch_list = detect_cuda_arch_list() if has_cuda else None
    return {
        "backend": backend,
        "requested": req,
        "gpu_available": has_cuda or has_rocm,
        "cuda_available": has_cuda,
        "rocm_available": has_rocm,
        "mps_host_available": has_mps,
        "gpu_name": gpu_name,
        "gpu_count": len(gpu_ids),
        "gpu_ids": list(gpu_ids),
        "cuda_arch_list": cuda_arch_list,
    }


def load_shared_grader_script(root: Path | None = None) -> tuple[str, str]:
    """Read the shared kernel-opt grader script and its SHA-256."""
    base = root if root is not None else data_root()
    path = (base / DEFAULT_KERNEL_GRADER_SCRIPT).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"shared kernel-opt grader script missing: {path}")
    text = path.read_text(encoding="utf-8")
    return text, sha(text)


def build_kernel_job(
    *,
    root: Path,
    answer: str,
    reference: dict[str, Any],
    payload: dict[str, Any],
    grader_cfg: dict[str, Any],
    backend_info: dict[str, Any],
) -> dict[str, Any]:
    """Assemble a container job payload for ``run_script`` executing ``kernel_opt_grader.py``."""
    mode = str(grader_cfg.get("mode") or reference.get("kernel_mode") or "callable")
    if mode not in VALID_MODES:
        raise ValueError(f"kernel-opt mode must be one of {VALID_MODES}, got {mode!r}")

    script_text, script_sha = load_shared_grader_script(root)
    policy = {
        "mode": mode,
        "entrypoint": grader_cfg.get("entrypoint") or reference.get("entrypoint") or (
            "ModelNew" if mode == "pytorch_module" else "solution"
        ),
        "reference_entrypoint": grader_cfg.get("reference_entrypoint") or reference.get("reference_entrypoint") or (
            "Model" if mode == "pytorch_module" else "reference"
        ),
        "rtol": float(grader_cfg.get("rtol", 1e-3)),
        "atol": float(grader_cfg.get("atol", 1e-3)),
        "warmup": int(grader_cfg.get("warmup", 2)),
        "repeats": int(grader_cfg.get("repeats", 5)),
        "target_speedup": float(grader_cfg.get("target_speedup", 1.0)),
        "allow_syntax_fallback_no_gpu": bool(grader_cfg.get("allow_syntax_fallback_no_gpu", True)),
        "required_symbols": list(grader_cfg.get("required_symbols") or []),
        "hardware_backend": backend_info["backend"],
        "gpu_available": bool(backend_info["gpu_available"]),
        "gpu_name": backend_info.get("gpu_name"),
    }
    if grader_cfg.get("child_timeout") is not None:
        policy["child_timeout"] = int(grader_cfg["child_timeout"])

    clean_ref = {k: v for k, v in reference.items() if k not in ("composition", "controls")}
    clean_ref["kernel_policy"] = policy
    clean_task = {k: v for k, v in payload.items() if not k.startswith("_")}
    return {
        "script": script_text,
        "script_sha256": script_sha,
        "function": "grade",
        "answer": answer,
        "reference": clean_ref,
        "task": clean_task,
        "timeout": int(grader_cfg.get("timeout", 90)),
    }


def normalize_kernel_result(raw: dict[str, Any], backend_info: dict[str, Any]) -> dict[str, Any]:
    """Attach canonical kernel-optimization metadata fields to a graded result row."""
    out = dict(raw)
    detail = out.get("grader_detail")
    if isinstance(detail, dict):
        for key in ("perf_tier", "speedup", "fast_p", "baseline_ms", "candidate_ms",
                    "max_abs_err", "cases_passed", "correct", "reason"):
            if key in detail and key not in out:
                out[key] = detail[key]
    out.setdefault("hardware_backend", backend_info["backend"])
    if backend_info.get("gpu_name"):
        out.setdefault("gpu_name", backend_info["gpu_name"])
    if raw.get("grader_gpu_id") is not None and "gpu_id" not in out:
        out["gpu_id"] = raw["grader_gpu_id"]
    if backend_info.get("cuda_arch_list"):
        out.setdefault("cuda_arch_list", backend_info["cuda_arch_list"])
    out.setdefault("perf_tier", "gpu-timed" if backend_info["gpu_available"] else "cpu-functional")
    return out
