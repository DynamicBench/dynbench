"""Official SOL-ExecBench isolated containerized grader (aligned with NVIDIA/SOL-ExecBench, Apache-2.0).

Ports the official ``NVIDIA/SOL-ExecBench@a9fa0804c793d438e70850c33fe34426e66d53dd``
(Apache-2.0) evaluation stack directly into DynBench's ``kernel-opt`` container contract:
- Safe AST shape expression evaluator (``core/data/shapes.py``).
- Full PyTorch 2.8 dtype support including ``bfloat16``, ``float16``, ``float32``,
  ``float8_e4m3fn``, ``float4_e2m1fn_x2`` (NVFP4 packed), ``int32``, ``int64``, ``bool``.
- Official workload input generation (``core/bench/io.py``): heuristic tensor initialization
  (norm weights/biases, causal/binary masks, RoPE cos/sin, SSM decay, softmax weights, fan-in
  weights), scalar literals, and ``custom_inputs_entrypoint`` (``get_inputs(axes_and_scalars, device)``).
- Official numerical correctness verification (``core/bench/correctness.py``): NaN/Inf rejection
  (respecting ``allow_negative_inf``), all-zeros degenerate rejection, per-workload ``max_atol`` /
  ``max_rtol`` / ``required_match_ratio`` (default 0.99) / ``max_error_cap``.
- Security & isolation:
  - Parent reads root-only ``/input/task.json`` and drops privileges to UID ``52003`` before running
    the grader.
  - Untrusted candidate code executes in a separate isolated subprocess (``close_fds=True``)
    that regenerates inputs from the same fixed seed (avoiding CUDA IPC pickle errors), redirects
    fd 1 -> stderr so candidate stdout can never spoof results, and streams outputs one workload at
    a time in lockstep over a one-way pipe as chunked ``float32`` buffers compared incrementally
    against compact native-dtype CPU reference tensors (zero pickle deserialization, zero full-tensor
    CPU float32 copies, and zero ``/tmp`` tensor dumps).
- Honest performance tiers: ``gpu-timed`` (CUDA events on GPU hosts), ``cpu-functional`` (numeric
  CPU PyTorch check), or ``syntax-only-no-gpu`` (``passed: None`` when CUDA/Triton kernel cannot
  execute on a CPU-only host).
"""
from __future__ import annotations

import ast
import errno
import gc
import inspect
import json
import math
import operator as op
import os
import random
import re
import resource
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

UID = 52003
DEFAULT_MAX_WORKLOADS = 4
_IPC_MAGIC = b"DBSOL001"
_TENSOR_MAGIC = b"DBTNSR01"
_IPC_ERR_MARKER = "__DYNBENCH_GRADER_IPC_ERROR__"
_IPC_ERR_EXIT = 86
_STREAM_CHUNK_ELEMS = 4_000_000
_MAX_META_BYTES = 16 * 1024 * 1024
_IPC_OSERROR_RE = re.compile(
    r"(?:No space left on device|File too large|\bENOSPC\b|\bEFBIG\b|SIGXFSZ|"
    r"requested and \d+ written|__DYNBENCH_GRADER_IPC_ERROR__)",
    re.I,
)

CUDA_ONLY_MARKERS = (
    "load_inline",
    "triton.jit",
    "@triton",
    "__global__",
    "cuda_sources",
    "cupy",
    "cutlass",
    "cute.",
    "tl.program_id",
)

_BIN_OPS = {
    ast.Add: op.add,
    ast.Sub: op.sub,
    ast.Mult: op.mul,
    ast.Div: op.truediv,
    ast.FloorDiv: op.floordiv,
    ast.Mod: op.mod,
    ast.Pow: op.pow,
}
_UNARY_OPS = {
    ast.UAdd: op.pos,
    ast.USub: op.neg,
}


def resolve_shape_expression(expr: str, env: dict[str, int]) -> int:
    """Safely evaluate a simple arithmetic shape expression (NVIDIA/SOL-ExecBench shapes.py)."""
    def _eval(node):
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
                return node.value
            raise TypeError(f"Unsupported constant type: {type(node.value).__name__}")
        if isinstance(node, ast.Name):
            if node.id in env:
                v = env[node.id]
                if not isinstance(v, int):
                    raise TypeError(f"Variable {node.id!r} must be int")
                return v
            raise NameError(f"Unknown axis variable: {node.id!r}")
        if isinstance(node, ast.BinOp):
            if type(node.op) not in _BIN_OPS:
                raise TypeError(f"Unsupported operator: {type(node.op).__name__}")
            return _BIN_OPS[type(node.op)](_eval(node.left), _eval(node.right))
        if isinstance(node, ast.UnaryOp):
            if type(node.op) not in _UNARY_OPS:
                raise TypeError(f"Unsupported unary operator: {type(node.op).__name__}")
            return _UNARY_OPS[type(node.op)](_eval(node.operand))
        raise TypeError(f"Unsupported AST node in shape expression: {type(node).__name__}")

    tree = ast.parse(str(expr), mode="eval")
    val = _eval(tree.body)
    if isinstance(val, float) and val.is_integer():
        val = int(val)
    if not isinstance(val, int):
        raise TypeError(f"Expression {expr!r} did not evaluate to int (got {val!r})")
    return val


def resolve_axes(axes_def: dict[str, dict], wl_axes: dict[str, int]) -> dict[str, int]:
    """Resolve const, var, and expr axes for a concrete workload."""
    env: dict[str, int] = {}
    for k, spec in axes_def.items():
        if spec.get("type") == "const":
            env[k] = int(spec["value"])
        elif spec.get("type") == "var":
            env[k] = int(wl_axes[k])
    pending = [(k, str(spec["expression"])) for k, spec in axes_def.items() if spec.get("type") == "expr"]
    for _ in range(len(pending) + 1):
        rem = []
        for k, expr in pending:
            try:
                env[k] = resolve_shape_expression(expr, env)
            except NameError:
                rem.append((k, expr))
        pending = rem
        if not pending:
            break
    if pending:
        raise ValueError(f"Unresolved axis expressions: {pending}")
    return env


def resolve_tensor_shape(shape_spec: list | None, env: dict[str, int]) -> tuple[int, ...] | None:
    if shape_spec is None:
        return None
    dims: list[int] = []
    for d in shape_spec:
        if isinstance(d, int):
            dims.append(d)
        else:
            s = str(d).strip()
            dims.append(int(s) if s.isdigit() else resolve_shape_expression(s, env))
    return tuple(dims)


def select_workloads(definition: dict, workloads: list[dict], max_workloads: int = DEFAULT_MAX_WORKLOADS) -> list[dict]:
    """Deterministically select up to ``max_workloads`` spanning smallest to largest workload shapes."""
    if len(workloads) <= max_workloads:
        return list(workloads)
    axes_def = definition.get("axes") or {}
    inps_def = definition.get("inputs") or {}

    def _size_key(idx_wl):
        idx, wl = idx_wl
        try:
            env = resolve_axes(axes_def, wl.get("axes") or {})
            total = 0
            for spec in inps_def.values():
                sh = resolve_tensor_shape(spec.get("shape"), env)
                if sh is not None:
                    p = 1
                    for d in sh:
                        p *= max(1, d)
                    total += p
            return (total, idx)
        except Exception:
            return (0, idx)

    ordered = [wl for _, wl in sorted(enumerate(workloads), key=_size_key)]
    if max_workloads <= 1:
        return [ordered[0]]
    picks = []
    n = len(ordered)
    for i in range(max_workloads):
        pos = round(i * (n - 1) / (max_workloads - 1))
        picks.append(ordered[pos])
    return picks


def _is_cuda_only_source(code: str) -> bool:
    low = code.lower()
    return any(m.lower() in low for m in CUDA_ONLY_MARKERS)


def _reference_hardcodes_cuda(ref_code: str) -> bool:
    return ".cuda(" in ref_code or '"cuda"' in ref_code or "'cuda'" in ref_code


def ast_contract_check(code: str, entrypoint: str = "run") -> tuple[bool, str]:
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, f"syntax error at line {exc.lineno}: {exc.msg}"
    names = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    if entrypoint not in names:
        return False, f"missing required entrypoint {entrypoint!r}"
    return True, "ast_ok"


def _dtype_str_to_torch(dtype_str: str):
    import torch

    mapping = {
        "float64": torch.float64,
        "float32": torch.float32,
        "float16": torch.float16,
        "bfloat16": torch.bfloat16,
        "float8_e4m3fn": getattr(torch, "float8_e4m3fn", None),
        "float8_e5m2": getattr(torch, "float8_e5m2", None),
        "float4_e2m1": getattr(torch, "float4_e2m1fn_x2", None),
        "float4_e2m1fn_x2": getattr(torch, "float4_e2m1fn_x2", None),
        "int64": torch.int64,
        "int32": torch.int32,
        "int16": torch.int16,
        "int8": torch.int8,
        "bool": torch.bool,
    }
    dt = mapping.get(dtype_str)
    if dt is None:
        raise ValueError(f"Unsupported torch dtype {dtype_str!r} in PyTorch {torch.__version__}")
    return dt


def _cast_to_fp4x2(x):
    import torch

    result = torch.zeros_like(x, dtype=torch.uint8)
    result[(x >= 0.0) & (x <= 0.25)] = 0
    result[(x > 0.25) & (x < 0.75)] = 1
    result[(x >= 0.75) & (x <= 1.25)] = 2
    result[(x > 1.25) & (x < 1.75)] = 3
    result[(x >= 1.75) & (x <= 2.5)] = 4
    result[(x > 2.5) & (x < 3.5)] = 5
    result[(x >= 3.5) & (x <= 5.0)] = 6
    result[x > 5.0] = 7
    result[(x >= -0.25) & (x < 0.0)] = 8
    result[(x < -0.25) & (x > -0.75)] = 9
    result[(x <= -0.75) & (x >= -1.25)] = 10
    result[(x < -1.25) & (x > -1.75)] = 11
    result[(x <= -1.75) & (x >= -2.5)] = 12
    result[(x < -2.5) & (x > -3.5)] = 13
    result[(x <= -3.5) & (x >= -5.0)] = 14
    result[x < -5.0] = 15
    packed = result[..., ::2] + result[..., 1::2] * 16
    return packed.view(torch.float4_e2m1fn_x2)


def _rand_tensor(shape: tuple[int, ...], dtype, device):
    import torch

    fp8_types = tuple(t for t in (getattr(torch, "float8_e4m3fn", None), getattr(torch, "float8_e5m2", None)) if t is not None)
    fp4_type = getattr(torch, "float4_e2m1fn_x2", None)

    if dtype in (torch.float16, torch.bfloat16, torch.float32, torch.float64):
        return torch.randn(shape, dtype=dtype, device=device)
    if dtype in fp8_types:
        return torch.randn(shape, dtype=torch.float32, device=device).clamp_(-2.0, 2.0).to(dtype)
    if fp4_type is not None and dtype == fp4_type:
        full_shape = shape[:-1] + (shape[-1] * 2,) if shape else (2,)
        return _cast_to_fp4x2(torch.randn(full_shape, dtype=torch.float32, device=device))
    if dtype is torch.bool:
        return torch.randint(0, 2, shape, dtype=torch.bool, device=device)
    if dtype in (torch.int8, torch.int16, torch.int32, torch.int64):
        bounds = {torch.int8: (-128, 128), torch.int16: (-1024, 1024), torch.int32: (-1024, 1024), torch.int64: (-1024, 1024)}
        lo, hi = bounds[dtype]
        return torch.randint(lo, hi, shape, device=device, dtype=dtype)
    raise ValueError(f"Unsupported random dtype: {dtype}")


def _generate_heuristic_tensor(name: str, shape: tuple[int, ...], dtype, device, description: str | None = None):
    import torch

    if not dtype.is_floating_point:
        return None
    low_prec = tuple(t for t in (getattr(torch, "float8_e4m3fn", None), getattr(torch, "float8_e5m2", None), getattr(torch, "float4_e2m1fn_x2", None)) if t is not None)
    if dtype in low_prec:
        return None

    # Norm weight / bias
    if name == "norm_weight" or (name.endswith("_weight") and (name[:-7].endswith(("_norm", "_layernorm", "layernorm")) or name[:-7].rstrip("0123456789").endswith(("norm", "layernorm")))):
        return torch.ones(shape, dtype=dtype, device=device)
    if name == "norm_bias" or (name.endswith("_bias") and (name[:-5].endswith(("_norm", "_layernorm", "layernorm")) or name[:-5].rstrip("0123456789").endswith(("norm", "layernorm")))):
        return torch.zeros(shape, dtype=dtype, device=device)

    # Causal attention mask
    if len(shape) >= 2 and shape[-1] == shape[-2]:
        if name in ("attention_mask", "causal_mask") or (description and "attention mask" in description.lower() and "causal" in description.lower()):
            seq_len = shape[-1]
            mask = torch.zeros(shape, dtype=dtype, device=device)
            causal = torch.triu(torch.ones(seq_len, seq_len, device=device), diagonal=1).bool()
            mask[..., causal] = torch.finfo(dtype).min
            return mask

    # Binary mask
    if name in ("x_mask", "text_mask", "aspect_ratio_mask", "drop_mask", "attention_mask") or (
        name.endswith("_mask") and description and any(kw in description.lower() for kw in ("binary", "{0, 1}", "0 or 1", "1.0 for valid", "0.0 for masked"))
    ):
        return torch.randint(0, 2, shape, device=device).to(dtype)

    # RoPE cos / sin
    if name in ("cos", "sin", "cos_cached", "sin_cached", "rope_cos", "rope_sin"):
        t = torch.randn(shape, dtype=torch.float32, device=device).clamp_(-math.pi, math.pi)
        return (torch.cos(t) if "cos" in name else torch.sin(t)).to(dtype)

    # Positive tensors (std/var/rstd)
    base_pos = name.rstrip("0123456789")
    if name in ("rstd", "std", "variance", "var") or name.endswith(("_rstd", "_std", "_variance", "_var")) or base_pos in ("rstd", "std", "variance", "var") or base_pos.endswith(("_rstd", "_std", "_var")):
        return torch.randn(shape, dtype=dtype, device=device).abs() + 0.1

    # SSM decay
    if name == "A_cumsum":
        return torch.empty(shape, dtype=dtype, device=device).uniform_(-0.1, 0.0).cumsum(dim=-1)
    if name == "A_log":
        return torch.empty(shape, dtype=dtype, device=device).uniform_(-5.0, -1.0)
    if name == "A":
        return torch.empty(shape, dtype=dtype, device=device).uniform_(-1.0, -0.001)
    if name == "g":
        return torch.empty(shape, dtype=dtype, device=device).uniform_(-5.0, 0.0)

    # Softmax output
    if name in ("attn_weights", "attention_weights", "routing_weights") or (description and "softmax" in description.lower() and "output" in description.lower()):
        logits = torch.randn(shape, dtype=torch.float32, device=device)
        return torch.softmax(logits, dim=-1).to(dtype)

    # Weight matrices
    weight_suffixes = ("_weight", "_weights", "_proj", "_projs", "_proj_weight", "_proj_weights", "_weight_matrix")
    stripped = name.rstrip("0123456789")
    if len(shape) >= 2 and (name == "weight" or name.endswith(weight_suffixes) or stripped == "weight" or stripped.endswith(weight_suffixes)):
        return torch.randn(shape, dtype=dtype, device=device) / math.sqrt(max(1, shape[-1]))

    return None


def set_seed(seed: int) -> None:
    import torch

    random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def _configure_deterministic_precision(torch_mod) -> None:
    """Disable TF32 and reduced-precision FP16/BF16 matmul reductions for exact reference/candidate parity."""
    backends = getattr(torch_mod, "backends", None)
    if backends is None:
        return
    cuda_be = getattr(backends, "cuda", None)
    matmul = getattr(cuda_be, "matmul", None) if cuda_be is not None else None
    if matmul is not None:
        for attr in (
            "allow_bf16_reduced_precision_reduction",
            "allow_fp16_reduced_precision_reduction",
            "allow_tf32",
        ):
            if hasattr(matmul, attr):
                setattr(matmul, attr, False)
    cudnn = getattr(backends, "cudnn", None)
    if cudnn is not None and hasattr(cudnn, "allow_tf32"):
        cudnn.allow_tf32 = False


def gen_workload_inputs(definition: dict, workload: dict, device: str, ref_ns: dict[str, Any], seed: int) -> list[Any]:
    import torch

    set_seed(seed)
    dev = torch.device(device)
    axes_def = definition.get("axes") or {}
    inps_def = definition.get("inputs") or {}
    wl_axes = workload.get("axes") or {}
    wl_inputs = workload.get("inputs") or {}
    resolved_axes = resolve_axes(axes_def, wl_axes)

    custom_ep = definition.get("custom_inputs_entrypoint")
    custom_tensors = None
    if custom_ep and custom_ep in ref_ns and callable(ref_ns[custom_ep]):
        scalars = {k: v["value"] for k, v in wl_inputs.items() if isinstance(v, dict) and v.get("type") == "scalar"}
        axes_and_scalars = {**resolved_axes, **scalars}
        custom_tensors = ref_ns[custom_ep](axes_and_scalars, dev)

    out: list[Any] = []
    input_order = list(definition.get("input_order") or inps_def.keys())
    for name in input_order:
        spec = inps_def[name]
        dtype = _dtype_str_to_torch(str(spec["dtype"]))
        wspec = wl_inputs.get(name) or {"type": "random"}
        wtype = wspec.get("type", "random")
        if wtype == "scalar":
            out.append(wspec["value"])
        elif wtype == "custom":
            if custom_tensors is None or name not in custom_tensors:
                raise RuntimeError(f"Missing custom input {name!r} from {custom_ep!r}")
            val = custom_tensors[name]
            out.append(val.to(device=dev) if isinstance(val, torch.Tensor) else val)
        elif wtype == "safetensors":
            raise RuntimeError(f"External safetensors input {name!r} is unsupported in offline mode")
        else:
            shape = resolve_tensor_shape(spec.get("shape"), resolved_axes)
            if shape is None:
                out.append(_rand_tensor((), dtype, dev).item())
            else:
                t = _generate_heuristic_tensor(name, shape, dtype, dev, spec.get("description"))
                if t is None:
                    t = _rand_tensor(shape, dtype, dev)
                out.append(t)
    return out


def allocate_workload_outputs(definition: dict, workload: dict, device: str) -> list[Any]:
    import torch

    dev = torch.device(device)
    resolved_axes = resolve_axes(definition.get("axes") or {}, workload.get("axes") or {})
    outs = []
    outs_def = definition.get("outputs") or {}
    output_order = list(definition.get("output_order") or outs_def.keys())
    for _name in output_order:
        spec = outs_def[_name]
        dtype = _dtype_str_to_torch(str(spec["dtype"]))
        shape = resolve_tensor_shape(spec.get("shape"), resolved_axes) or ()
        outs.append(torch.empty(shape, dtype=dtype, device=dev))
    return outs


def normalize_outputs(result: Any, output_names: list[str]) -> list[Any]:
    import torch

    if isinstance(result, dict):
        return [result[n] for n in output_names]
    if len(output_names) == 1:
        if isinstance(result, (tuple, list)) and len(result) == 1 and isinstance(result[0], torch.Tensor):
            return [result[0]]
        return [result]
    if isinstance(result, (tuple, list)) and len(result) == len(output_names):
        return list(result)
    raise ValueError(f"Expected {len(output_names)} outputs ({output_names}), got {type(result).__name__}")


def _to_float32_tensor(t):
    import torch

    if not isinstance(t, torch.Tensor):
        return torch.as_tensor(t, dtype=torch.float32)
    fp4_type = getattr(torch, "float4_e2m1fn_x2", None)
    if fp4_type is not None and t.dtype == fp4_type:
        return t.view(torch.uint8).to(torch.float32)
    return t.detach().cpu().to(torch.float32)


def _prepare_stream_tensor(t):
    """Return a contiguous tensor in compact native dtype (no device move, no float32 inflation)."""
    import torch

    if not isinstance(t, torch.Tensor):
        return torch.as_tensor(t, dtype=torch.float32)
    td = t.detach()
    fp4_type = getattr(torch, "float4_e2m1fn_x2", None)
    if fp4_type is not None and td.dtype == fp4_type:
        return td.contiguous().view(torch.uint8)
    return td if td.is_contiguous() else td.contiguous()


def _to_compact_cpu_tensor(t):
    """Move tensor to CPU in compact native dtype (<=4 bytes/elem) without full float32 inflation."""
    import torch

    if not isinstance(t, torch.Tensor):
        return torch.as_tensor(t, dtype=torch.float32)
    td = t.detach()
    fp4_type = getattr(torch, "float4_e2m1fn_x2", None)
    if fp4_type is not None and td.dtype == fp4_type:
        return td.contiguous().view(torch.uint8).cpu()
    if td.dtype in (torch.float64, torch.int64):
        # Downcast 8-byte dtypes to float32 in bounded chunks (exact parity with _to_float32_tensor at half RAM).
        shape = tuple(td.shape)
        flat = td.contiguous().reshape(-1)
        numel = int(flat.numel())
        out = torch.empty(numel, dtype=torch.float32)
        for start in range(0, numel, _STREAM_CHUNK_ELEMS):
            end = min(start + _STREAM_CHUNK_ELEMS, numel)
            out[start:end] = flat[start:end].to(torch.float32).cpu()
        return out.reshape(shape)
    return td.contiguous().cpu()


def _chunk_to_f32_numpy(chunk):
    """Convert one bounded tensor chunk (<=_STREAM_CHUNK_ELEMS) to contiguous CPU float32 numpy array."""
    import numpy as np
    import torch

    c = chunk.detach()
    if c.dtype != torch.float32:
        c = c.to(torch.float32)
    if c.device.type != "cpu":
        c = c.cpu()
    return np.ascontiguousarray(c.numpy(), dtype=np.float32)


class _StreamingCorrectnessChecker:
    """Chunked exact-FP32 implementation of official NVIDIA/SOL-ExecBench correctness.py semantics."""

    def __init__(self, ref_tensor, tolerance: dict[str, Any]):
        self._ref_flat = _prepare_stream_tensor(ref_tensor).reshape(-1)
        self.total_numel = int(self._ref_flat.numel())
        self.offset = 0
        self.allow_neg_inf = bool(tolerance.get("allow_negative_inf", False))
        self.max_atol = float(tolerance.get("max_atol", 1e-2))
        self.max_rtol = float(tolerance.get("max_rtol", 1e-2))
        self.req_ratio = float(tolerance.get("required_match_ratio", tolerance.get("required_matched_ratio", 0.99)))
        self.max_cap = tolerance.get("max_error_cap")
        self.has_nonfinite = False
        self.ref_norm = 0.0
        self.sol_nonzero = False
        self.valid_numel = 0
        self.exceeds_count = 0
        self.max_abs = 0.0

    def update(self, sol_f32_chunk) -> bool:
        """Process one 1-D CPU float32 candidate chunk; returns False on fail-fast non-finite detection."""
        import torch

        n = int(sol_f32_chunk.numel())
        if n == 0:
            return True
        end = self.offset + n
        if end > self.total_numel:
            raise _IPCProtocolError(f"stream overflow: received {end} > {self.total_numel} elements")
        y_c = self._ref_flat[self.offset:end]
        self.offset = end
        if y_c.dtype != torch.float32:
            y_c = y_c.to(torch.float32)
        if y_c.device.type != "cpu":
            y_c = y_c.cpu()
        x_c = sol_f32_chunk

        ref_nf = ~torch.isfinite(y_c)
        sol_nf = ~torch.isfinite(x_c)
        both_ninf = None
        if self.allow_neg_inf:
            both_ninf = (y_c == float("-inf")) & (x_c == float("-inf"))
            ref_nf = ref_nf & ~both_ninf
            sol_nf = sol_nf & ~both_ninf
        if bool(ref_nf.any().item() or sol_nf.any().item()):
            self.has_nonfinite = True
            return False

        # All-zeros degenerate check stats (matches official correctness.py check_tensor_sanity).
        chunk_ref_norm = float(torch.linalg.vector_norm(y_c).item())
        self.ref_norm = math.hypot(self.ref_norm, chunk_ref_norm)
        if not self.sol_nonzero and bool(torch.any(x_c != 0.0).item()):
            self.sol_nonzero = True

        if self.allow_neg_inf and both_ninf is not None:
            mask = ~both_ninf
            x_c = x_c[mask]
            y_c = y_c[mask]

        n_valid = int(x_c.numel())
        if n_valid == 0:
            return True

        self.valid_numel += n_valid
        abs_err = torch.abs(x_c - y_c)
        chunk_max = float(abs_err.max().item())
        if math.isnan(chunk_max) or chunk_max > self.max_abs:
            self.max_abs = chunk_max
        tol_bound = self.max_atol + self.max_rtol * torch.abs(y_c)
        exceeds_mask = (abs_err > tol_bound) | ~torch.isfinite(abs_err)
        self.exceeds_count += int(exceeds_mask.sum().item())
        return True

    def finalize(self) -> tuple[bool, float, str]:
        if self.has_nonfinite:
            return False, float("inf"), "non-finite values (NaN or Inf)"
        if self.offset != self.total_numel:
            raise _IPCProtocolError(f"incomplete tensor stream: read {self.offset}/{self.total_numel} elements")
        if self.ref_norm > 0.0 and not self.sol_nonzero:
            return False, self.ref_norm, "degenerate all-zeros output for non-zero reference"
        if self.valid_numel == 0:
            return True, 0.0, "ok"

        matched_ratio = max(0.0, min(1.0, 1.0 - float(self.exceeds_count) / float(self.valid_numel)))
        if matched_ratio < self.req_ratio:
            return False, self.max_abs, (
                f"matched_ratio={matched_ratio:.4f} < {self.req_ratio} "
                f"(max_abs_err={self.max_abs:.6g}, atol={self.max_atol}, rtol={self.max_rtol})"
            )
        if self.max_cap is not None and self.max_abs > float(self.max_cap):
            return False, self.max_abs, f"max_abs_err={self.max_abs:.6g} > max_error_cap={self.max_cap}"
        return True, self.max_abs, "ok"


def check_sol_correctness(sol_tensor, ref_tensor, tolerance: dict[str, Any]) -> tuple[bool, float, str]:
    """Official NVIDIA/SOL-ExecBench correctness.py semantics (sanity + matched_ratio + max_error_cap)."""
    import torch

    x = _prepare_stream_tensor(sol_tensor)
    y = _prepare_stream_tensor(ref_tensor)

    if x.shape != y.shape:
        return False, float("inf"), f"shape mismatch: got {tuple(x.shape)} vs expected {tuple(y.shape)}"

    checker = _StreamingCorrectnessChecker(y, tolerance)
    x_flat = x.reshape(-1)
    numel = int(x_flat.numel())
    for start in range(0, numel, _STREAM_CHUNK_ELEMS):
        end = min(start + _STREAM_CHUNK_ELEMS, numel)
        xc = x_flat[start:end]
        if xc.dtype != torch.float32:
            xc = xc.to(torch.float32)
        if xc.device.type != "cpu":
            xc = xc.cpu()
        if not checker.update(xc):
            break
    return checker.finalize()


def _clone_inputs(items: list[Any]) -> list[Any]:
    import torch

    return [x.clone() if isinstance(x, torch.Tensor) else x for x in items]


def _run_and_time(fn, inputs: list[Any], *, warmup: int, repeats: int, use_cuda: bool, dps_outputs: list[Any] | None = None):
    import torch

    out = None
    reps = max(1, repeats)
    if dps_outputs is not None:
        for _ in range(max(1, warmup)):
            out = None
            iter_inputs = _clone_inputs(inputs)
            outs = [o.clone() for o in dps_outputs]
            fn(*iter_inputs, *outs)
            out = outs
            del iter_inputs
        if use_cuda:
            start_ev = torch.cuda.Event(enable_timing=True)
            end_ev = torch.cuda.Event(enable_timing=True)
            total_ms = 0.0
            for _ in range(reps):
                out = None
                iter_inputs = _clone_inputs(inputs)
                outs = [o.clone() for o in dps_outputs]
                torch.cuda.synchronize()
                start_ev.record()
                fn(*iter_inputs, *outs)
                end_ev.record()
                torch.cuda.synchronize()
                total_ms += float(start_ev.elapsed_time(end_ev))
                out = outs
                del iter_inputs
            elapsed_ms = total_ms / reps
        else:
            total_ms = 0.0
            for _ in range(reps):
                out = None
                iter_inputs = _clone_inputs(inputs)
                outs = [o.clone() for o in dps_outputs]
                t0 = time.perf_counter()
                fn(*iter_inputs, *outs)
                total_ms += (time.perf_counter() - t0) * 1000.0
                out = outs
                del iter_inputs
            elapsed_ms = total_ms / reps
        return out, elapsed_ms

    for _ in range(max(1, warmup)):
        out = None
        iter_inputs = _clone_inputs(inputs)
        out = fn(*iter_inputs)
        del iter_inputs
    if use_cuda:
        start_ev = torch.cuda.Event(enable_timing=True)
        end_ev = torch.cuda.Event(enable_timing=True)
        total_ms = 0.0
        for _ in range(reps):
            out = None
            iter_inputs = _clone_inputs(inputs)
            torch.cuda.synchronize()
            start_ev.record()
            out = fn(*iter_inputs)
            end_ev.record()
            torch.cuda.synchronize()
            total_ms += float(start_ev.elapsed_time(end_ev))
            del iter_inputs
        elapsed_ms = total_ms / reps
    else:
        total_ms = 0.0
        for _ in range(reps):
            out = None
            iter_inputs = _clone_inputs(inputs)
            t0 = time.perf_counter()
            out = fn(*iter_inputs)
            total_ms += (time.perf_counter() - t0) * 1000.0
            del iter_inputs
        elapsed_ms = total_ms / reps
    return out, elapsed_ms


_CHILD_RUNNER = r'''
import errno, gc, importlib.util, inspect, json, linecache, os, struct, sys
from pathlib import Path

# Redirect stdout (fd 1) -> stderr (fd 2) so candidate prints/logs can never corrupt IPC.
os.dup2(2, 1)
sys.stdout = sys.stderr

req_path = Path(sys.argv[1])
resp_path = Path(sys.argv[2])
grader_dir = sys.argv[3]
ipc_fd = int(sys.argv[4])
ctrl_fd = int(sys.argv[5])
sys.path.insert(0, grader_dir)

work_dir = resp_path.parent
jit_dir = work_dir / "jit_cache"
jit_dir.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("TORCH_EXTENSIONS_DIR", str(jit_dir / "torch_ext"))
os.environ.setdefault("TRITON_CACHE_DIR", str(jit_dir / "triton"))
os.environ.setdefault("TRITON_HOME", str(jit_dir / "triton_home"))
os.environ.setdefault("TORCHINDUCTOR_CACHE_DIR", str(jit_dir / "inductor"))
os.environ.setdefault("CUDA_CACHE_PATH", str(jit_dir / "cuda"))
os.environ["TMPDIR"] = str(work_dir)

import numpy as np
import torch
import sol_execbench_grader as G

G._configure_deterministic_precision(torch)

_IPC_MAGIC = b"DBSOL001"
_TENSOR_MAGIC = b"DBTNSR01"
_IPC_ERR_MARKER = "__DYNBENCH_GRADER_IPC_ERROR__"
_IPC_ERR_EXIT = 86
_STREAM_CHUNK_ELEMS = 4_000_000


def _ipc_fail_exit(exc):
    err_no = getattr(exc, "errno", None)
    msg = f"grader IPC error: {type(exc).__name__}: {exc}"
    try:
        resp_path.write_text(json.dumps({"ok": False, "tier": "grader-error", "reason": msg}, allow_nan=False), encoding="utf-8")
    except OSError:
        pass
    try:
        sys.stderr.write(f"{_IPC_ERR_MARKER}:{err_no}:{type(exc).__name__}:{exc}\n")
        sys.stderr.flush()
    except OSError:
        pass
    sys.exit(_IPC_ERR_EXIT)


def _write_all(fd, data):
    view = memoryview(data).cast("B")
    total = len(view)
    sent = 0
    while sent < total:
        n = os.write(fd, view[sent:sent + 1048576])
        if n <= 0:
            raise OSError(errno.EIO, "short write on IPC pipe")
        sent += n


def _reply(obj):
    try:
        resp_path.write_text(json.dumps(obj, allow_nan=False), encoding="utf-8")
    except OSError as exc:
        _ipc_fail_exit(exc)


try:
    req = json.loads(req_path.read_text(encoding="utf-8"))
except OSError as exc:
    _ipc_fail_exit(exc)
try:
    req_path.unlink()
except OSError:
    pass

code = req["code"]
ref_code = req["ref_code"]
definition = req["definition"]
workloads = req["workloads"]
entrypoint = req["entrypoint"]
warmup = int(req["warmup"])
repeats = int(req["repeats"])
use_cuda = bool(torch.cuda.is_available())
device = "cuda" if use_cuda else "cpu"

ref_ns = {"torch": torch}
try:
    exec(compile(ref_code, "<inputs>", "exec"), ref_ns)
except Exception as exc:
    _reply({"ok": False, "tier": "grader-error", "reason": f"input factory exec error: {type(exc).__name__}: {exc}"})
    sys.exit(0)

_cand_mod_name = "dynbench_candidate_mod"
_cand_path = work_dir / f"{_cand_mod_name}.py"
try:
    _cand_path.write_text(code, encoding="utf-8")
except OSError as exc:
    _ipc_fail_exit(exc)
linecache.checkcache(str(_cand_path))
try:
    _spec = importlib.util.spec_from_file_location(_cand_mod_name, str(_cand_path))
    if _spec is None or _spec.loader is None:
        raise RuntimeError(f"failed to create module spec for {_cand_path}")
    _cand_mod = importlib.util.module_from_spec(_spec)
    _cand_mod.__dict__["torch"] = torch
    _cand_mod.__dict__["np"] = np
    sys.modules[_cand_mod_name] = _cand_mod
    _spec.loader.exec_module(_cand_mod)
    cand_ns = _cand_mod.__dict__
except Exception as exc:
    _reply({"ok": False, "tier": "compile-error", "reason": f"candidate exec error: {type(exc).__name__}: {exc}"})
    sys.exit(0)

if entrypoint not in cand_ns or not callable(cand_ns[entrypoint]):
    _reply({"ok": False, "tier": "missing-entrypoint", "reason": f"missing callable {entrypoint!r}"})
    sys.exit(0)

fn = cand_ns[entrypoint]
output_names = list(definition.get("output_order") or (definition.get("outputs") or {}).keys())
input_names = list(definition.get("input_order") or (definition.get("inputs") or {}).keys())

# Detect optional DPS convention (inputs + pre-allocated outputs as positional params).
use_dps = False
try:
    sig = inspect.signature(fn)
    pos_params = [
        p for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    if not has_varargs and len(pos_params) == len(input_names) + len(output_names) and len(output_names) > 0:
        use_dps = True
except (TypeError, ValueError):
    use_dps = False

for idx, wl in enumerate(workloads):
    # Wait for parent lockstep GO byte so parent & child never contend on GPU or hold multiple workloads in RAM.
    try:
        cmd = os.read(ctrl_fd, 1)
    except OSError:
        sys.exit(0)
    if not cmd:
        sys.exit(0)
    try:
        inputs = G.gen_workload_inputs(definition, wl, device, ref_ns, seed=42 + idx)
        dps_outs = G.allocate_workload_outputs(definition, wl, device) if use_dps else None
        with torch.no_grad():
            raw_out, elapsed_ms = G._run_and_time(
                fn, inputs, warmup=warmup, repeats=repeats, use_cuda=use_cuda, dps_outputs=dps_outs
            )
        norm_outs = raw_out if use_dps else G.normalize_outputs(raw_out, output_names)
        del inputs, raw_out, dps_outs
        prepared = []
        descs = []
        for t in norm_outs:
            pt = G._prepare_stream_tensor(t)
            descs.append({"shape": [int(d) for d in pt.shape]})
            prepared.append(pt)
        del norm_outs
    except Exception as exc:
        _reply({"ok": False, "tier": "runtime-error", "reason": f"workload[{idx}] runtime error: {type(exc).__name__}: {exc}"})
        sys.exit(0)

    try:
        meta_bytes = json.dumps(
            {
                "ok": True,
                "wl_idx": idx,
                "outputs": descs,
                "elapsed_ms": elapsed_ms,
                "cuda_used": use_cuda,
                "dps": use_dps,
            },
            allow_nan=False,
        ).encode("utf-8")
        _write_all(ipc_fd, _IPC_MAGIC + struct.pack(">I", len(meta_bytes)))
        _write_all(ipc_fd, meta_bytes)
        for out_i in range(len(prepared)):
            pt = prepared[out_i]
            prepared[out_i] = None
            flat = pt.reshape(-1)
            numel = int(flat.numel())
            _write_all(ipc_fd, _TENSOR_MAGIC + struct.pack(">Q", numel * 4))
            for start in range(0, numel, _STREAM_CHUNK_ELEMS):
                chunk = flat[start:start + _STREAM_CHUNK_ELEMS]
                arr = G._chunk_to_f32_numpy(chunk)
                _write_all(ipc_fd, arr)
                del chunk, arr
            del flat, pt
        del prepared
        gc.collect()
        if use_cuda:
            torch.cuda.empty_cache()
    except BrokenPipeError:
        sys.exit(0)
    except OSError as exc:
        if getattr(exc, "errno", None) == errno.EPIPE:
            sys.exit(0)
        _ipc_fail_exit(exc)
'''


class _IPCTimeoutError(Exception):
    pass


class _IPCProtocolError(Exception):
    pass


class _PipeReader:
    def __init__(self, fd: int, deadline: float):
        self.fd = fd
        self.deadline = deadline
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                os.close(self.fd)
            except OSError:
                pass

    def read_exact(self, n: int, *, allow_empty_eof: bool = False) -> bytearray:
        buf = bytearray(n)
        view = memoryview(buf)
        got = 0
        while got < n:
            rem = self.deadline - time.monotonic()
            if rem <= 0:
                raise _IPCTimeoutError("timed out waiting for child IPC stream")
            rlist, _, _ = select.select([self.fd], [], [], min(rem, 0.5))
            if not rlist:
                continue
            chunk = os.read(self.fd, min(n - got, 1048576))
            if not chunk:
                if allow_empty_eof and got == 0:
                    return bytearray()
                raise _IPCProtocolError(f"unexpected EOF on IPC pipe after {got}/{n} bytes")
            view[got : got + len(chunk)] = chunk
            got += len(chunk)
        return buf


def _is_grader_ipc_exit(returncode: int | None, log_tail: str) -> bool:
    sigxfsz = getattr(signal, "SIGXFSZ", 25)
    if returncode in (_IPC_ERR_EXIT, -sigxfsz, 128 + sigxfsz):
        return True
    return bool(_IPC_OSERROR_RE.search(log_tail or ""))


def _read_log_tail(log_path: Path, limit: int = 300) -> str:
    try:
        size = log_path.stat().st_size
        with log_path.open("rb") as fh:
            if size > 4096:
                fh.seek(size - 4096)
            data = fh.read()
        return data.decode("utf-8", "replace").strip()[-limit:]
    except OSError:
        return ""


def _read_and_check_stream_f32_tensor(
    reader: _PipeReader,
    shape: list[int],
    ref_tensor,
    tolerance: dict[str, Any],
) -> tuple[bool, float, str]:
    """Stream float32 tensor chunks from child pipe and check exact FP32 correctness with bounded RAM."""
    import numpy as np
    import torch

    if not isinstance(shape, list) or len(shape) > 32 or any(type(d) is not int or d < 0 for d in shape):
        raise _IPCProtocolError(f"invalid stream shape: {shape!r}")
    hdr = reader.read_exact(16)
    if bytes(hdr[:8]) != _TENSOR_MAGIC:
        raise _IPCProtocolError("invalid binary tensor stream magic header")
    (total_nbytes,) = struct.unpack(">Q", hdr[8:16])
    numel = 1
    for d in shape:
        numel *= d
    if total_nbytes != numel * 4:
        raise _IPCProtocolError(f"stream byte count mismatch: got {total_nbytes}, expected {numel * 4}")
    if tuple(shape) != tuple(ref_tensor.shape):
        return False, float("inf"), f"shape mismatch: got {tuple(shape)} vs expected {tuple(ref_tensor.shape)}"

    checker = _StreamingCorrectnessChecker(ref_tensor, tolerance)
    start = 0
    while start < numel:
        n_elems = min(_STREAM_CHUNK_ELEMS, numel - start)
        raw = reader.read_exact(n_elems * 4)
        chunk = torch.from_numpy(np.frombuffer(raw, dtype=np.float32))
        ok_chunk = checker.update(chunk)
        del chunk, raw
        if not ok_chunk:
            break
        start += n_elems
    return checker.finalize()


def _load_safe_npy(base_dir: Path, fname: str):
    import numpy as np

    if not isinstance(fname, str) or not fname.endswith(".npy") or Path(fname).name != fname:
        raise ValueError(f"unsafe npy filename: {fname!r}")
    target = base_dir / fname
    if target.is_symlink() or not target.is_file():
        raise ValueError(f"missing or symlinked npy output: {fname!r}")
    resolved = target.resolve()
    if resolved.parent != base_dir.resolve():
        raise ValueError(f"npy path escaped scratch dir: {fname!r}")
    arr = np.load(resolved, allow_pickle=False)
    try:
        resolved.unlink()
    except OSError:
        pass
    if not isinstance(arr, np.ndarray) or arr.dtype == object:
        raise ValueError("object arrays forbidden in tensor IPC")
    return arr


def grade(answer: str, reference: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    policy = reference.get("kernel_policy") or {}
    entrypoint = str(policy.get("entrypoint") or "run")
    warmup = max(1, int(policy.get("warmup", 1)))
    repeats = max(1, int(policy.get("repeats", 3)))
    target_speedup = float(policy.get("target_speedup", 0.0))
    max_workloads = int(policy.get("max_workloads") or DEFAULT_MAX_WORKLOADS)

    ok_ast, ast_msg = ast_contract_check(answer, entrypoint)
    if not ok_ast:
        return {"passed": False, "score": 0.0, "detail": {"perf_tier": "invalid-ast", "reason": ast_msg}}

    try:
        import torch
    except ImportError:
        torch = None

    ref_code = str(reference.get("reference_code") or "")
    definition = reference.get("definition") or {}
    all_workloads = reference.get("workloads") or []
    if not ref_code.strip() or not definition or not all_workloads:
        return {"passed": None, "score": None, "error": "missing SOL-ExecBench reference_code, definition, or workloads"}

    container_cuda = bool(torch is not None and torch.cuda.is_available())
    if torch is None or (not container_cuda and (_is_cuda_only_source(answer) or _reference_hardcodes_cuda(ref_code))):
        return {
            "passed": None,
            "score": None,
            "detail": {
                "ast_valid": True,
                "perf_tier": "syntax-only-no-gpu",
                "hardware_backend": policy.get("hardware_backend", "cpu-docker"),
                "reason": "Kernel passed AST/interface verification; CUDA GPU container required for numerical execution",
            },
        }

    workloads = select_workloads(definition, all_workloads, max_workloads=max_workloads)
    device = "cuda" if container_cuda else "cpu"
    output_names = list(definition.get("output_order") or (definition.get("outputs") or {}).keys())

    _configure_deterministic_precision(torch)
    ref_ns: dict[str, Any] = {"torch": torch}
    exec(compile(ref_code, "<reference>", "exec"), ref_ns)
    if "run" not in ref_ns or not callable(ref_ns["run"]):
        return {"passed": None, "score": None, "error": "reference missing callable 'run'"}
    ref_fn = ref_ns["run"]

    # Run candidate in isolated subprocess (lockstep per-workload streaming pipe IPC,
    # compact native-dtype CPU reference storage, bounded-RAM chunked FP32 comparison, zero pickle, zero /tmp dumps).
    grader_dir = str(Path(__file__).resolve().parent)
    child_timeout = max(20, int(policy.get("child_timeout", 180)))
    try:
        td_obj = tempfile.TemporaryDirectory(prefix="sol-cand-")
    except OSError as exc:
        msg = f"grader IPC tempdir error: {type(exc).__name__}: {exc}"
        return {"passed": None, "score": None, "error": msg, "detail": {"perf_tier": "grader-error", "reason": msg}}

    base_ms_total = 0.0
    cand_ms_total = 0.0
    cand_cuda_used = True
    cand_dps = False
    max_err = 0.0

    def _run_ref_workload(wl_idx: int, wl: dict[str, Any]) -> tuple[list[Any], float]:
        inputs = gen_workload_inputs(definition, wl, device, ref_ns, seed=42 + wl_idx)
        with torch.no_grad():
            raw_out, b_ms = _run_and_time(ref_fn, inputs, warmup=warmup, repeats=repeats, use_cuda=container_cuda)
        norm_outs = normalize_outputs(raw_out, output_names)
        ref_compact = [_to_compact_cpu_tensor(t) for t in norm_outs]
        del inputs, raw_out, norm_outs
        gc.collect()
        if container_cuda:
            torch.cuda.empty_cache()
        return ref_compact, b_ms

    with td_obj as td:
        base_dir = Path(td)
        req_p = base_dir / "req.json"
        resp_p = base_dir / "resp.json"
        runner_p = base_dir / "runner.py"
        log_p = base_dir / "child.log"
        ipc_r = ipc_w = ctrl_r = ctrl_w = -1
        try:
            runner_p.write_text(_CHILD_RUNNER, encoding="utf-8")
            req_p.write_text(
                json.dumps(
                    {
                        "code": answer,
                        "ref_code": ref_code,
                        "definition": definition,
                        "workloads": workloads,
                        "entrypoint": entrypoint,
                        "warmup": warmup,
                        "repeats": repeats,
                    }
                ),
                encoding="utf-8",
            )
            ipc_r, ipc_w = os.pipe()
            ctrl_r, ctrl_w = os.pipe()
        except OSError as exc:
            for fd in (ipc_r, ipc_w, ctrl_r, ctrl_w):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            msg = f"grader IPC setup error: {type(exc).__name__}: {exc}"
            return {"passed": None, "score": None, "error": msg, "detail": {"perf_tier": "grader-error", "reason": msg}}

        reader = _PipeReader(ipc_r, deadline=time.monotonic() + child_timeout)
        proc: subprocess.Popen | None = None

        def _close_ctrl() -> None:
            nonlocal ctrl_w
            if ctrl_w >= 0:
                fd = ctrl_w
                ctrl_w = -1
                try:
                    os.close(fd)
                except OSError:
                    pass

        try:
            with log_p.open("wb") as log_fh:
                proc = subprocess.Popen(
                    [sys.executable, str(runner_p), str(req_p), str(resp_p), grader_dir, str(ipc_w), str(ctrl_r)],
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    close_fds=True,
                    pass_fds=(ipc_w, ctrl_r),
                )
        except OSError as exc:
            reader.close()
            _close_ctrl()
            msg = f"grader IPC spawn error: {type(exc).__name__}: {exc}"
            return {"passed": None, "score": None, "error": msg, "detail": {"perf_tier": "grader-error", "reason": msg}}
        finally:
            for fd in (ipc_w, ctrl_r):
                try:
                    os.close(fd)
                except OSError:
                    pass

        def _reap(grace_s: float = 5.0) -> int | None:
            if proc is None:
                return None
            if proc.poll() is None:
                try:
                    proc.wait(timeout=max(0.1, grace_s))
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            return proc.returncode

        child_time_remaining = float(child_timeout)
        try:
            for wl_idx, wl in enumerate(workloads):
                ref_outs, b_ms = _run_ref_workload(wl_idx, wl)
                base_ms_total += b_ms

                if child_time_remaining <= 0.0:
                    raise _IPCTimeoutError("candidate timeout budget exhausted")
                t_child_start = time.monotonic()
                reader.deadline = t_child_start + child_time_remaining

                # Release child to run workload[wl_idx] exclusively on GPU and stream outputs.
                if ctrl_w >= 0:
                    try:
                        os.write(ctrl_w, b"R")
                    except BrokenPipeError:
                        pass
                    except OSError as exc:
                        if getattr(exc, "errno", None) != errno.EPIPE:
                            raise

                magic = reader.read_exact(8, allow_empty_eof=True)
                if not magic:
                    reader.close()
                    _close_ctrl()
                    rem = max(0.2, reader.deadline - time.monotonic())
                    try:
                        proc.wait(timeout=rem)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                        return {
                            "passed": False,
                            "score": 0.0,
                            "detail": {"perf_tier": "timeout", "reason": f"candidate timed out after {child_timeout}s"},
                        }
                    tail = _read_log_tail(log_p)
                    if not resp_p.is_file():
                        if _is_grader_ipc_exit(proc.returncode, tail):
                            msg = f"grader IPC failure ({proc.returncode}): {tail}"
                            return {"passed": None, "score": None, "error": msg, "detail": {"perf_tier": "grader-error", "reason": msg}}
                        return {
                            "passed": False,
                            "score": 0.0,
                            "detail": {"perf_tier": "crash", "reason": f"candidate exited ({proc.returncode}): {tail}"},
                        }
                    try:
                        cand_res = json.loads(resp_p.read_text(encoding="utf-8"))
                    except OSError as exc:
                        msg = f"grader IPC response read error: {type(exc).__name__}: {exc}"
                        return {"passed": None, "score": None, "error": msg, "detail": {"perf_tier": "grader-error", "reason": msg}}
                    except Exception as exc:
                        return {
                            "passed": False,
                            "score": 0.0,
                            "detail": {"perf_tier": "invalid-response", "reason": f"non-JSON child output: {type(exc).__name__}"},
                        }
                    if not isinstance(cand_res, dict) or not cand_res.get("ok"):
                        tier = str((cand_res or {}).get("tier") or "runtime-error") if isinstance(cand_res, dict) else "invalid-response"
                        reason = str((cand_res or {}).get("reason") or "candidate failed") if isinstance(cand_res, dict) else "child output must be a JSON object"
                        if tier == "grader-error":
                            return {"passed": None, "score": None, "error": reason, "detail": {"perf_tier": "grader-error", "reason": reason}}
                        return {"passed": False, "score": 0.0, "detail": {"perf_tier": tier, "reason": reason}}
                    # Legacy .npy fallback path (for any test writing resp.json directly on wl_idx == 0).
                    if wl_idx != 0:
                        return {"passed": False, "score": 0.0, "detail": {"perf_tier": "invalid-response", "reason": "unexpected EOF on subsequent workload"}}
                    cand_files_list = cand_res.get("outputs") or []
                    if len(cand_files_list) != len(workloads):
                        return {"passed": False, "score": 0.0, "detail": {"perf_tier": "wrong-output", "reason": "workload output count mismatch"}}
                    for leg_idx, (files, leg_wl) in enumerate(zip(cand_files_list, workloads)):
                        if leg_idx == 0:
                            exp_list = ref_outs
                        else:
                            exp_list, leg_b_ms = _run_ref_workload(leg_idx, leg_wl)
                            base_ms_total += leg_b_ms
                        if len(files) != len(exp_list):
                            return {"passed": False, "score": 0.0, "detail": {"perf_tier": "wrong-output", "reason": f"workload[{leg_idx}] output arity mismatch"}}
                        tol = leg_wl.get("tolerance") or {}
                        for out_idx, fname in enumerate(files):
                            exp_t = exp_list[out_idx]
                            exp_list[out_idx] = None
                            try:
                                got_arr = _load_safe_npy(base_dir, fname)
                            except ValueError as exc:
                                return {"passed": False, "score": 0.0, "detail": {"perf_tier": "invalid-response", "reason": str(exc)}}
                            ok, err, msg = check_sol_correctness(torch.from_numpy(got_arr), exp_t, tol)
                            del got_arr, exp_t
                            if math.isfinite(err):
                                max_err = max(max_err, err)
                            if not ok:
                                return {
                                    "passed": False,
                                    "score": 0.0,
                                    "detail": {
                                        "max_abs_err": err if math.isfinite(err) else None,
                                        "perf_tier": "wrong-output",
                                        "reason": f"workload[{leg_idx}].out[{out_idx}]: {msg}",
                                    },
                                }
                        del exp_list
                    cand_ms_total = float(cand_res.get("elapsed_ms") or 0.0)
                    cand_cuda_used = bool(cand_res.get("cuda_used"))
                    cand_dps = bool(cand_res.get("dps"))
                    break

                if bytes(magic) != _IPC_MAGIC:
                    reader.close()
                    _close_ctrl()
                    proc.kill()
                    proc.wait()
                    return {"passed": False, "score": 0.0, "detail": {"perf_tier": "invalid-response", "reason": "invalid IPC stream magic header"}}
                (meta_len,) = struct.unpack(">I", reader.read_exact(4))
                if meta_len <= 0 or meta_len > _MAX_META_BYTES:
                    reader.close()
                    _close_ctrl()
                    proc.kill()
                    proc.wait()
                    return {"passed": False, "score": 0.0, "detail": {"perf_tier": "invalid-response", "reason": f"invalid IPC metadata length: {meta_len}"}}
                meta_raw = reader.read_exact(meta_len)
                try:
                    cand_res = json.loads(meta_raw.decode("utf-8"))
                except Exception as exc:
                    reader.close()
                    _close_ctrl()
                    proc.kill()
                    proc.wait()
                    return {"passed": False, "score": 0.0, "detail": {"perf_tier": "invalid-response", "reason": f"non-JSON IPC metadata: {type(exc).__name__}"}}
                if not isinstance(cand_res, dict) or not cand_res.get("ok"):
                    reader.close()
                    _close_ctrl()
                    _reap(5.0)
                    tier = str((cand_res or {}).get("tier") or "runtime-error") if isinstance(cand_res, dict) else "invalid-response"
                    reason = str((cand_res or {}).get("reason") or "candidate failed") if isinstance(cand_res, dict) else "IPC metadata must be a JSON object"
                    if tier == "grader-error":
                        return {"passed": None, "score": None, "error": reason, "detail": {"perf_tier": "grader-error", "reason": reason}}
                    return {"passed": False, "score": 0.0, "detail": {"perf_tier": tier, "reason": reason}}

                if cand_res.get("wl_idx") != wl_idx:
                    reader.close()
                    _close_ctrl()
                    _reap(5.0)
                    return {"passed": False, "score": 0.0, "detail": {"perf_tier": "invalid-response", "reason": f"workload index mismatch: got {cand_res.get('wl_idx')!r}, expected {wl_idx}"}}

                descs = cand_res.get("outputs") or []
                if len(descs) != len(ref_outs):
                    reader.close()
                    _close_ctrl()
                    _reap(5.0)
                    return {"passed": False, "score": 0.0, "detail": {"perf_tier": "wrong-output", "reason": f"workload[{wl_idx}] output arity mismatch"}}

                tol = wl.get("tolerance") or {}
                for out_idx, desc in enumerate(descs):
                    exp_t = ref_outs[out_idx]
                    ref_outs[out_idx] = None
                    if not isinstance(desc, dict) or "shape" not in desc:
                        reader.close()
                        _close_ctrl()
                        _reap(5.0)
                        return {"passed": False, "score": 0.0, "detail": {"perf_tier": "invalid-response", "reason": "malformed stream descriptor"}}
                    got_shape = tuple(desc["shape"])
                    if got_shape != tuple(exp_t.shape):
                        reader.close()
                        _close_ctrl()
                        _reap(5.0)
                        return {
                            "passed": False,
                            "score": 0.0,
                            "detail": {
                                "max_abs_err": None,
                                "perf_tier": "wrong-output",
                                "reason": f"workload[{wl_idx}].out[{out_idx}]: shape mismatch: got {got_shape} vs expected {tuple(exp_t.shape)}",
                            },
                        }
                    ok, err, msg = _read_and_check_stream_f32_tensor(reader, desc["shape"], exp_t, tol)
                    del exp_t
                    if math.isfinite(err):
                        max_err = max(max_err, err)
                    if not ok:
                        reader.close()
                        _close_ctrl()
                        _reap(5.0)
                        return {
                            "passed": False,
                            "score": 0.0,
                            "detail": {
                                "max_abs_err": err if math.isfinite(err) else None,
                                "perf_tier": "wrong-output",
                                "reason": f"workload[{wl_idx}].out[{out_idx}]: {msg}",
                            },
                        }
                del ref_outs
                gc.collect()
                cand_ms_total += float(cand_res.get("elapsed_ms") or 0.0)
                cand_cuda_used = cand_cuda_used and bool(cand_res.get("cuda_used"))
                cand_dps = bool(cand_res.get("dps"))
                child_time_remaining = max(0.0, child_time_remaining - (time.monotonic() - t_child_start))
            _close_ctrl()
            reader.close()
            _reap(5.0)
        except _IPCTimeoutError:
            reader.close()
            _close_ctrl()
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
            return {"passed": False, "score": 0.0, "detail": {"perf_tier": "timeout", "reason": f"candidate timed out after {child_timeout}s"}}
        except _IPCProtocolError as exc:
            reader.close()
            _close_ctrl()
            rc = _reap(2.0)
            tail = _read_log_tail(log_p)
            if _is_grader_ipc_exit(rc, tail):
                msg = f"grader IPC failure ({rc}): {tail}"
                return {"passed": None, "score": None, "error": msg, "detail": {"perf_tier": "grader-error", "reason": msg}}
            return {"passed": False, "score": 0.0, "detail": {"perf_tier": "invalid-response", "reason": f"invalid binary tensor IPC: {exc}"}}
        except OSError as exc:
            reader.close()
            _close_ctrl()
            _reap(2.0)
            msg = f"grader IPC OS error: {type(exc).__name__}: {exc}"
            return {"passed": None, "score": None, "error": msg, "detail": {"perf_tier": "grader-error", "reason": msg}}
        finally:
            reader.close()
            _close_ctrl()

    is_gpu_timed = bool(container_cuda and cand_cuda_used)
    speedup = round(base_ms_total / max(cand_ms_total, 1e-9), 4)
    fast_p = bool(speedup >= max(1.0, target_speedup))
    perf_tier = "gpu-timed" if is_gpu_timed else "cpu-functional"
    passed = bool(speedup >= target_speedup) if (is_gpu_timed and target_speedup > 0) else True
    return {
        "passed": passed,
        "score": 1.0 if passed else 0.0,
        "detail": {
            "correct": True,
            "fast_p": fast_p,
            "speedup": speedup,
            "baseline_ms": round(base_ms_total, 4),
            "candidate_ms": round(cand_ms_total, 4),
            "max_abs_err": round(max_err, 8),
            "cases_passed": len(workloads),
            "workloads_total": len(all_workloads),
            "dps": cand_dps,
            "perf_tier": perf_tier,
            "hardware_backend": "cuda" if is_gpu_timed else policy.get("hardware_backend", "cpu-docker"),
        },
    }


def _child_main(read_fd: int, write_fd: int) -> None:
    if os.geteuid() == 0:
        os.setsid()
        os.setgroups([])
        os.setgid(UID)
        os.setuid(UID)
    env_limit = int(os.environ.get("GRADER_MEMORY", str(32 << 30)))
    fsize_limit = int(os.environ.get("GRADER_FSIZE", str(2 << 30)))
    with os.fdopen(read_fd) as stream:
        job = json.load(stream)
    timeout = int(job.get("timeout", 120))
    signal.signal(signal.SIGALRM, lambda *_: os._exit(124))
    signal.alarm(timeout + 2)
    req_mb = int(job.get("memory_mb") or 0)
    limit = max(env_limit, min(req_mb, 32768) << 20)
    try:
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    except (ValueError, OSError):
        pass
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_limit, fsize_limit))
    except (ValueError, OSError):
        pass

    out: dict[str, Any] = {"passed": None, "score": None, "detail": None, "error": None}
    try:
        value = grade(job["answer"], job["reference"], job["task"])
        out.update(
            passed=value.get("passed"),
            score=value.get("score"),
            detail=value.get("detail"),
            error=value.get("error"),
        )
    except Exception as error:
        out.update(passed=None, error=f"{type(error).__name__}: {str(error)[:300]}")
    with os.fdopen(write_fd, "w") as stream:
        json.dump(out, stream)
    os._exit(0)


def main() -> None:
    with open("/input/task.json", encoding="utf-8") as stream:
        job = json.load(stream)["payload"]
    timeout = int(job.get("timeout", 120))
    to_child, from_parent = os.pipe()
    from_child, to_parent = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(from_parent)
        os.close(from_child)
        _child_main(to_child, to_parent)
    os.close(to_child)
    os.close(to_parent)
    with os.fdopen(from_parent, "w") as stream:
        json.dump(job, stream)

    def _on_alarm(*_):
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(timeout + 10)
    with os.fdopen(from_child) as stream:
        raw = stream.read()
    signal.alarm(0)
    os.waitpid(pid, 0)
    try:
        result = json.loads(raw) if raw else {"passed": None, "error": "scorer produced no result (timeout or crash)"}
    except ValueError:
        result = {"passed": None, "error": "scorer result was not JSON"}
    os.makedirs("/output", exist_ok=True)
    with open("/output/result.json", "w", encoding="utf-8") as stream:
        json.dump({**result, "version": "script-grader/v1"}, stream)


if __name__ == "__main__":
    main()
