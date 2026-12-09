"""Shared containerized grader for ``kernel-opt`` operator optimization benchmarks.

Security model:
- Untrusted candidate code NEVER executes in the grader process; it runs inside an isolated
  child subprocess (``close_fds=True``, passing ONLY a one-way write pipe fd) receiving ONLY
  serialized input cases / input factory code and returning metadata + chunked binary tensors
  over the one-way pipe (zero pickle, zero multi-GB ``/tmp`` tensor dumps). The candidate
  subprocess cannot access ``reference`` expected outputs, ``_check_allclose``, or
  ``script_grader.py``'s parent result pipe.
- Honest performance tiers:
  - ``gpu-timed``: executed inside a container where ``torch.cuda.is_available()`` is True;
    reports ``baseline_ms``, ``candidate_ms``, ``speedup``, and ``fast_p``.
  - ``cpu-functional``: executed numerically on CPU inside Docker; verifies exact shape, dtype,
    finiteness, and ``allclose`` equivalence plus CPU reference timing.
  - ``syntax-only-no-gpu``: when PyTorch/CUDA is absent and candidate requires GPU/PyTorch,
    performs AST/contract validation and returns ``passed: None`` (unscored — never ``True``).
  - ``grader-error``: grader-side IPC / filesystem errors (``OSError``, ``ENOSPC``, ``EFBIG``,
    ``SIGXFSZ``) ALWAYS fail closed as ``passed: None`` (unscored — never ``passed: False``).
"""
from __future__ import annotations

import ast
import copy
import errno
import json
import math
import os
import pickle
import re
import select
import signal
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

try:
    import numpy as np  # type: ignore
except ImportError:
    np = None  # type: ignore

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

_IPC_MAGIC = b"DBIPC001"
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
_ALLOWED_STREAM_DTYPES: dict[str, str] = {
    "bool": "bool",
    "int8": "int8",
    "int16": "int16",
    "int32": "int32",
    "int64": "int64",
    "uint8": "uint8",
    "uint16": "uint16",
    "uint32": "uint32",
    "uint64": "uint64",
    "float16": "float16",
    "float32": "float32",
    "float64": "float64",
    "complex64": "complex64",
    "complex128": "complex128",
}

_CHILD_IPC_PREAMBLE = r"""
_IPC_MAGIC = b"DBIPC001"
_TENSOR_MAGIC = b"DBTNSR01"
_IPC_ERR_MARKER = "__DYNBENCH_GRADER_IPC_ERROR__"
_IPC_ERR_EXIT = 86
_STREAM_CHUNK_ELEMS = 4_000_000
_ALLOWED_DTYPES = {
    "bool", "int8", "int16", "int32", "int64",
    "uint8", "uint16", "uint32", "uint64",
    "float16", "float32", "float64", "complex64", "complex128",
}

def _ipc_fail_exit(exc):
    err_no = getattr(exc, "errno", None)
    msg = f"grader IPC error: {type(exc).__name__}: {exc}"
    try:
        with open(resp_path, "w", encoding="utf-8") as _ef:
            json.dump({"ok": False, "tier": "grader-error", "reason": msg}, _ef, allow_nan=False)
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

def _prepare_wire(obj, stream_tensors):
    if hasattr(obj, "detach") and hasattr(obj, "shape") and hasattr(obj, "numel"):
        numel = int(obj.numel())
        dtype_name = str(obj.dtype).split(".")[-1]
        if np is not None and numel >= 64:
            wire_dtype = dtype_name if dtype_name in _ALLOWED_DTYPES else "float32"
            idx = len(stream_tensors)
            stream_tensors.append((obj.detach(), wire_dtype, dtype_name != wire_dtype))
            return {"__dynbench_stream__": idx, "shape": [int(d) for d in obj.shape], "dtype": wire_dtype}
        t_cpu = obj.detach().cpu()
        if dtype_name not in _ALLOWED_DTYPES and hasattr(t_cpu, "float"):
            t_cpu = t_cpu.float()
        return _prepare_wire(t_cpu.tolist(), stream_tensors)
    if np is not None and isinstance(obj, np.ndarray) and obj.dtype != object:
        if obj.size >= 64 and obj.dtype.name in _ALLOWED_DTYPES:
            idx = len(stream_tensors)
            stream_tensors.append((obj, obj.dtype.name, False))
            return {"__dynbench_stream__": idx, "shape": [int(d) for d in obj.shape], "dtype": obj.dtype.name}
        return _prepare_wire(obj.tolist(), stream_tensors)
    if hasattr(obj, "tolist"):
        return _prepare_wire(obj.tolist(), stream_tensors)
    if isinstance(obj, (list, tuple)):
        return [_prepare_wire(x, stream_tensors) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _prepare_wire(v, stream_tensors) for k, v in obj.items()}
    if isinstance(obj, (bool, int, str)) or obj is None:
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    return str(obj)

def _stream_single_tensor(fd, tensor_obj, wire_dtype, cast_f32):
    np_dtype = np.dtype(wire_dtype)
    if hasattr(tensor_obj, "detach") and hasattr(tensor_obj, "numel"):
        numel = int(tensor_obj.numel())
        total_nbytes = numel * np_dtype.itemsize
        _write_all(fd, _TENSOR_MAGIC + struct.pack(">Q", total_nbytes))
        if numel == 0:
            return
        if tensor_obj.is_contiguous():
            flat = tensor_obj.view(-1)
        else:
            try:
                flat = tensor_obj.contiguous().view(-1)
            except RuntimeError:
                flat = tensor_obj.cpu().contiguous().view(-1)
        for start in range(0, numel, _STREAM_CHUNK_ELEMS):
            chunk = flat[start:start + _STREAM_CHUNK_ELEMS]
            if cast_f32:
                chunk = chunk.float()
            arr = np.ascontiguousarray(chunk.cpu().numpy(), dtype=np_dtype)
            _write_all(fd, arr)
        return
    arr_obj = tensor_obj
    numel = int(arr_obj.size)
    total_nbytes = numel * np_dtype.itemsize
    _write_all(fd, _TENSOR_MAGIC + struct.pack(">Q", total_nbytes))
    if numel == 0:
        return
    flat = arr_obj.ravel() if arr_obj.flags["C_CONTIGUOUS"] else np.ascontiguousarray(arr_obj).ravel()
    for start in range(0, numel, _STREAM_CHUNK_ELEMS):
        chunk = np.ascontiguousarray(flat[start:start + _STREAM_CHUNK_ELEMS], dtype=np_dtype)
        _write_all(fd, chunk)

def _send_stream_payload(payload, stream_tensors):
    try:
        meta_bytes = json.dumps(payload, allow_nan=False).encode("utf-8")
        _write_all(ipc_fd, _IPC_MAGIC + struct.pack(">I", len(meta_bytes)))
        _write_all(ipc_fd, meta_bytes)
        for tensor_obj, wire_dtype, cast_f32 in stream_tensors:
            _stream_single_tensor(ipc_fd, tensor_obj, wire_dtype, cast_f32)
    except BrokenPipeError:
        sys.exit(0)
    except OSError as exc:
        if getattr(exc, "errno", None) == errno.EPIPE:
            sys.exit(0)
        _ipc_fail_exit(exc)

def _reply(path, payload):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, allow_nan=False)
    except OSError as exc:
        _ipc_fail_exit(exc)
"""

_CHILD_CALLABLE_RUNNER = (
    r"""
import copy, errno, importlib.util, json, linecache, math, os, pickle, struct, sys, time
try:
    import numpy as np
except ImportError:
    np = None

req_path, resp_path, ipc_fd_str = sys.argv[1], sys.argv[2], sys.argv[3]
ipc_fd = int(ipc_fd_str)
_work_dir = os.path.dirname(os.path.abspath(resp_path))
_jit_dir = os.path.join(_work_dir, "jit_cache")
os.makedirs(_jit_dir, exist_ok=True)
os.environ.setdefault("TORCH_EXTENSIONS_DIR", os.path.join(_jit_dir, "torch_ext"))
os.environ.setdefault("TRITON_CACHE_DIR", os.path.join(_jit_dir, "triton"))
os.environ.setdefault("TRITON_HOME", os.path.join(_jit_dir, "triton_home"))
os.environ.setdefault("TORCHINDUCTOR_CACHE_DIR", os.path.join(_jit_dir, "inductor"))
os.environ.setdefault("CUDA_CACHE_PATH", os.path.join(_jit_dir, "cuda"))
os.environ["TMPDIR"] = _work_dir
"""
    + _CHILD_IPC_PREAMBLE
    + r"""
try:
    with open(req_path, "rb") as f:
        req = pickle.load(f)
except OSError as exc:
    _ipc_fail_exit(exc)
try:
    os.remove(req_path)
except OSError:
    pass

code = req["code"]
entrypoint = req["entrypoint"]
cases = req["cases"]
warmup = max(1, int(req["warmup"]))
repeats = max(1, int(req["repeats"]))

def _clone_arg(obj):
    if hasattr(obj, "clone"):
        return obj.clone()
    if np is not None and isinstance(obj, np.ndarray):
        return obj.copy()
    if isinstance(obj, list):
        return [_clone_arg(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(_clone_arg(x) for x in obj)
    if isinstance(obj, dict):
        return {k: _clone_arg(v) for k, v in obj.items()}
    return copy.deepcopy(obj)

_cand_mod_name = "dynbench_candidate_mod"
_cand_path = os.path.join(_work_dir, f"{_cand_mod_name}.py")
try:
    with open(_cand_path, "w", encoding="utf-8") as _cf:
        _cf.write(code)
except OSError as exc:
    _ipc_fail_exit(exc)
linecache.checkcache(_cand_path)
try:
    _spec = importlib.util.spec_from_file_location(_cand_mod_name, _cand_path)
    if _spec is None or _spec.loader is None:
        raise RuntimeError(f"failed to create module spec for {_cand_path}")
    _cand_mod = importlib.util.module_from_spec(_spec)
    _cand_mod.__dict__["np"] = np
    _cand_mod.__dict__["math"] = math
    sys.modules[_cand_mod_name] = _cand_mod
    _spec.loader.exec_module(_cand_mod)
    ns = _cand_mod.__dict__
except Exception as exc:
    _reply(resp_path, {"ok": False, "tier": "compile-error", "reason": f"candidate exec error: {type(exc).__name__}: {exc}"})
    sys.exit(0)

if entrypoint not in ns or not callable(ns[entrypoint]):
    _reply(resp_path, {"ok": False, "tier": "missing-entrypoint", "reason": f"missing callable {entrypoint!r}"})
    sys.exit(0)

fn = ns[entrypoint]
torch_mod = None
use_cuda = False
try:
    import torch as _t
    if _t.cuda.is_available():
        torch_mod = _t
        use_cuda = True
except Exception:
    pass

raw_outputs = []
total_ms = 0.0
for idx, case in enumerate(cases):
    args = case.get("args", [])
    kwargs = case.get("kwargs", {})
    try:
        out = None
        for _ in range(warmup):
            out = None
            iter_args = _clone_arg(args)
            iter_kwargs = _clone_arg(kwargs)
            out = fn(*iter_args, **iter_kwargs)
            del iter_args, iter_kwargs
        if torch_mod is not None:
            start_evt = torch_mod.cuda.Event(enable_timing=True)
            end_evt = torch_mod.cuda.Event(enable_timing=True)
            case_ms = 0.0
            for _ in range(repeats):
                out = None
                iter_args = _clone_arg(args)
                iter_kwargs = _clone_arg(kwargs)
                torch_mod.cuda.synchronize()
                start_evt.record()
                out = fn(*iter_args, **iter_kwargs)
                end_evt.record()
                torch_mod.cuda.synchronize()
                case_ms += float(start_evt.elapsed_time(end_evt))
                del iter_args, iter_kwargs
            elapsed_ms = case_ms / repeats
        else:
            case_ms = 0.0
            for _ in range(repeats):
                out = None
                iter_args = _clone_arg(args)
                iter_kwargs = _clone_arg(kwargs)
                t0 = time.perf_counter()
                out = fn(*iter_args, **iter_kwargs)
                case_ms += (time.perf_counter() - t0) * 1000.0
                del iter_args, iter_kwargs
            elapsed_ms = case_ms / repeats
    except Exception as exc:
        _reply(resp_path, {"ok": False, "tier": "runtime-error", "reason": f"case[{idx}] runtime error: {type(exc).__name__}: {exc}"})
        sys.exit(0)
    raw_outputs.append(out)
    total_ms += elapsed_ms

stream_tensors = []
wire_outputs = [_prepare_wire(o, stream_tensors) for o in raw_outputs]
_send_stream_payload({"ok": True, "outputs": wire_outputs, "elapsed_ms": total_ms, "cuda_used": use_cuda}, stream_tensors)
"""
)

_CHILD_PYTORCH_RUNNER = (
    r"""
import copy, errno, importlib.util, json, linecache, math, os, pickle, struct, sys, time

req_path, resp_path, ipc_fd_str = sys.argv[1], sys.argv[2], sys.argv[3]
ipc_fd = int(ipc_fd_str)
_work_dir = os.path.dirname(os.path.abspath(resp_path))
_jit_dir = os.path.join(_work_dir, "jit_cache")
os.makedirs(_jit_dir, exist_ok=True)
os.environ.setdefault("TORCH_EXTENSIONS_DIR", os.path.join(_jit_dir, "torch_ext"))
os.environ.setdefault("TRITON_CACHE_DIR", os.path.join(_jit_dir, "triton"))
os.environ.setdefault("TRITON_HOME", os.path.join(_jit_dir, "triton_home"))
os.environ.setdefault("TORCHINDUCTOR_CACHE_DIR", os.path.join(_jit_dir, "inductor"))
os.environ.setdefault("CUDA_CACHE_PATH", os.path.join(_jit_dir, "cuda"))
os.environ["TMPDIR"] = _work_dir

import torch
try:
    import numpy as np
except ImportError:
    np = None
"""
    + _CHILD_IPC_PREAMBLE
    + r"""
try:
    with open(req_path, "rb") as f:
        req = pickle.load(f)
except OSError as exc:
    _ipc_fail_exit(exc)
try:
    os.remove(req_path)
except OSError:
    pass

code = req["code"]
entrypoint = req["entrypoint"]
ref_code = req.get("ref_code")
if ref_code:
    _ref_ns = {"torch": torch, "np": np}
    exec(compile(ref_code, "<inputs>", "exec"), _ref_ns)
    torch.manual_seed(0)
    if np is not None:
        np.random.seed(0)
    init_inputs = list(_ref_ns["get_init_inputs"]()) if "get_init_inputs" in _ref_ns else []
    inputs = list(_ref_ns["get_inputs"]()) if "get_inputs" in _ref_ns else []
    del _ref_ns
else:
    init_inputs = req["init_inputs"]
    inputs = req["inputs"]
state_dict = req.get("state_dict")
warmup = max(1, int(req["warmup"]))
repeats = max(1, int(req["repeats"]))
device = "cuda" if torch.cuda.is_available() else "cpu"

def _to_dev(obj):
    if hasattr(obj, "to"):
        return obj.to(device)
    if isinstance(obj, (list, tuple)):
        return type(obj)(_to_dev(x) for x in obj)
    return obj

def _clone_obj(obj):
    if hasattr(obj, "clone"):
        return obj.clone()
    if isinstance(obj, (list, tuple)):
        return type(obj)(_clone_obj(x) for x in obj)
    return copy.deepcopy(obj)

_cand_mod_name = "dynbench_candidate_mod"
_cand_path = os.path.join(_work_dir, f"{_cand_mod_name}.py")
try:
    with open(_cand_path, "w", encoding="utf-8") as _cf:
        _cf.write(code)
except OSError as exc:
    _ipc_fail_exit(exc)
linecache.checkcache(_cand_path)
try:
    _spec = importlib.util.spec_from_file_location(_cand_mod_name, _cand_path)
    if _spec is None or _spec.loader is None:
        raise RuntimeError(f"failed to create module spec for {_cand_path}")
    _cand_mod = importlib.util.module_from_spec(_spec)
    _cand_mod.__dict__["torch"] = torch
    _cand_mod.__dict__["np"] = np
    sys.modules[_cand_mod_name] = _cand_mod
    _spec.loader.exec_module(_cand_mod)
    ns = _cand_mod.__dict__
except Exception as exc:
    _reply(resp_path, {"ok": False, "tier": "compile-error", "reason": f"candidate exec error: {type(exc).__name__}: {exc}"})
    sys.exit(0)

if entrypoint not in ns:
    _reply(resp_path, {"ok": False, "tier": "missing-entrypoint", "reason": f"missing {entrypoint!r}"})
    sys.exit(0)

try:
    torch.manual_seed(0)
    cand_model = ns[entrypoint](*_to_dev(_clone_obj(init_inputs))).to(device).eval()
    if state_dict and hasattr(cand_model, "load_state_dict"):
        try:
            cand_model.load_state_dict(state_dict, strict=False)
        except Exception:
            pass
    dev_inputs = _to_dev(inputs)
    del inputs
    import gc as _gc
    _gc.collect()
    with torch.no_grad():
        out = None
        for _ in range(warmup):
            out = None
            iter_inputs = _clone_obj(dev_inputs)
            out = cand_model(*iter_inputs)
            del iter_inputs
        if device == "cuda":
            start_evt = torch.cuda.Event(enable_timing=True)
            end_evt = torch.cuda.Event(enable_timing=True)
            total_ms = 0.0
            for _ in range(repeats):
                out = None
                iter_inputs = _clone_obj(dev_inputs)
                torch.cuda.synchronize()
                start_evt.record()
                out = cand_model(*iter_inputs)
                end_evt.record()
                torch.cuda.synchronize()
                total_ms += float(start_evt.elapsed_time(end_evt))
                del iter_inputs
            elapsed_ms = total_ms / repeats
        else:
            total_ms = 0.0
            for _ in range(repeats):
                out = None
                iter_inputs = _clone_obj(dev_inputs)
                t0 = time.perf_counter()
                out = cand_model(*iter_inputs)
                total_ms += (time.perf_counter() - t0) * 1000.0
                del iter_inputs
            elapsed_ms = total_ms / repeats
    del dev_inputs, cand_model, init_inputs, state_dict
except Exception as exc:
    _reply(resp_path, {"ok": False, "tier": "runtime-error", "reason": f"runtime error: {type(exc).__name__}: {exc}"})
    sys.exit(0)

stream_tensors = []
wire_out = _prepare_wire(out, stream_tensors)
_send_stream_payload({"ok": True, "output": wire_out, "elapsed_ms": elapsed_ms, "cuda_used": (device == "cuda")}, stream_tensors)
"""
)


class _IPCTimeoutError(Exception):
    pass


class _IPCProtocolError(Exception):
    pass


class _IPCGraderError(Exception):
    pass


class _PipeReader:
    """Deadline-enforced exact reader over the child's one-way IPC pipe."""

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


def _is_cuda_only_source(code: str) -> bool:
    low = code.lower()
    return any(m.lower() in low for m in CUDA_ONLY_MARKERS)


def _is_grader_ipc_exit(returncode: int | None, log_tail: str) -> bool:
    sigxfsz = getattr(signal, "SIGXFSZ", 25)
    if returncode in (_IPC_ERR_EXIT, -sigxfsz, 128 + sigxfsz):
        return True
    return bool(_IPC_OSERROR_RE.search(log_tail or ""))


def _grader_error_result(reason: str) -> dict[str, Any]:
    return {
        "passed": None,
        "score": None,
        "error": reason,
        "perf_tier": "grader-error",
        "reason": reason,
    }


def _py_allclose(got: Any, exp: Any, rtol: float, atol: float) -> tuple[bool, float, str]:
    if isinstance(exp, (list, tuple)) and isinstance(got, (list, tuple)):
        if len(exp) != len(got):
            return False, float("inf"), f"length mismatch: {len(got)} vs {len(exp)}"
        max_err = 0.0
        for g_i, e_i in zip(got, exp):
            ok, err, msg = _py_allclose(g_i, e_i, rtol, atol)
            max_err = max(max_err, err)
            if not ok:
                return False, max_err, msg
        return True, max_err, "ok"
    if isinstance(exp, (int, float)) and isinstance(got, (int, float)) and not isinstance(exp, bool) and not isinstance(got, bool):
        g_f, e_f = float(got), float(exp)
        if not (math.isfinite(g_f) and math.isfinite(e_f)):
            return False, float("inf"), "non-finite values (NaN or Inf)"
        diff = abs(g_f - e_f)
        ok = diff <= atol + rtol * abs(e_f)
        return ok, diff, "ok" if ok else f"max_abs_err={diff:.6g} exceeds rtol={rtol}, atol={atol}"
    eq = bool(got == exp)
    return eq, 0.0, "ok" if eq else f"mismatch: {got!r} != {exp!r}"


def _check_allclose(got: Any, exp: Any, rtol: float, atol: float) -> tuple[bool, float, str]:
    if isinstance(exp, (tuple, list)) and isinstance(got, (tuple, list)) and len(exp) == len(got):
        max_err = 0.0
        for g_i, e_i in zip(got, exp):
            ok, err, msg = _check_allclose(g_i, e_i, rtol, atol)
            max_err = max(max_err, err)
            if not ok:
                return False, max_err, msg
        return True, max_err, "ok"
    if np is None:
        return _py_allclose(got, exp, rtol, atol)
    try:
        if hasattr(got, "detach"):
            got = got.detach().cpu().float().numpy() if str(getattr(got, "dtype", "")).endswith("bfloat16") else got.detach().cpu().numpy()
        if hasattr(exp, "detach"):
            exp = exp.detach().cpu().float().numpy() if str(getattr(exp, "dtype", "")).endswith("bfloat16") else exp.detach().cpu().numpy()
        g_raw = np.asarray(got)
        e_raw = np.asarray(exp)
        if not (np.issubdtype(g_raw.dtype, np.number) or np.issubdtype(g_raw.dtype, np.bool_)):
            raise TypeError(f"non-numeric got dtype {g_raw.dtype}")
        if not (np.issubdtype(e_raw.dtype, np.number) or np.issubdtype(e_raw.dtype, np.bool_)):
            raise TypeError(f"non-numeric exp dtype {e_raw.dtype}")
    except Exception as exc:
        try:
            eq = bool(np.array_equal(got, exp))
        except Exception:
            eq = bool(got == exp)
        return eq, 0.0, f"non-numeric compare ({type(exc).__name__})"
    if g_raw.shape != e_raw.shape:
        return False, float("inf"), f"shape mismatch: got {g_raw.shape} vs expected {e_raw.shape}"
    if g_raw.size == 0:
        return True, 0.0, "ok"
    g_flat = g_raw.reshape(-1)
    e_flat = e_raw.reshape(-1)
    max_diff = 0.0
    all_ok = True
    for start in range(0, g_flat.size, _STREAM_CHUNK_ELEMS):
        g_c = np.asarray(g_flat[start:start + _STREAM_CHUNK_ELEMS], dtype=np.float64)
        e_c = np.asarray(e_flat[start:start + _STREAM_CHUNK_ELEMS], dtype=np.float64)
        if not (np.all(np.isfinite(g_c)) and np.all(np.isfinite(e_c))):
            return False, float("inf"), "non-finite values (NaN or Inf)"
        diff_c = float(np.max(np.abs(g_c - e_c)))
        if diff_c > max_diff:
            max_diff = diff_c
        if all_ok and not bool(np.allclose(g_c, e_c, rtol=rtol, atol=atol)):
            all_ok = False
    return all_ok, max_diff, "ok" if all_ok else f"max_abs_err={max_diff:.6g} exceeds rtol={rtol}, atol={atol}"


def _ast_contract_check(code: str, mode: str, entrypoint: str, required_symbols: list[str]) -> tuple[bool, str]:
    """Static Python AST validation for candidate kernel implementations."""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, f"syntax error at line {exc.lineno}: {exc.msg}"

    top_classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    top_funcs = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    all_names = set(top_classes) | set(top_funcs)

    if mode == "pytorch_module":
        cls = top_classes.get(entrypoint)
        if cls is None:
            return False, f"missing required class {entrypoint!r}"
        methods = {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        if "forward" not in methods:
            return False, f"class {entrypoint!r} missing required method 'forward'"
    else:
        if entrypoint not in all_names:
            return False, f"missing required entrypoint {entrypoint!r}"

    missing = [sym for sym in required_symbols if sym not in all_names]
    if missing:
        return False, f"missing required symbols: {missing}"
    return True, "ast_ok"


def _decode_wire(obj: Any, base_dir: Path) -> Any:
    """Resolve binary ``.npy`` references written by the isolated child with zero pickle."""
    if isinstance(obj, dict) and set(obj.keys()) == {"__dynbench_npy__"}:
        if np is None:
            raise ValueError("numpy required to read binary tensor IPC")
        fname = obj["__dynbench_npy__"]
        if not isinstance(fname, str) or not fname.endswith(".npy") or Path(fname).name != fname:
            raise ValueError(f"unsafe npy filename: {fname!r}")
        target = base_dir / fname
        if target.is_symlink() or not target.is_file():
            raise ValueError(f"missing or symlinked npy output: {fname!r}")
        resolved = target.resolve()
        if resolved.parent != base_dir.resolve():
            raise ValueError(f"npy output escaped temp dir: {fname!r}")
        try:
            arr = np.load(resolved, allow_pickle=False)
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EFBIG, errno.EIO) or _IPC_OSERROR_RE.search(str(exc)):
                raise _IPCGraderError(f"grader IPC npy read error: {type(exc).__name__}: {exc}") from None
            raise ValueError(f"failed to load npy output: {type(exc).__name__}: {exc}") from None
        try:
            resolved.unlink()
        except OSError:
            pass
        if not isinstance(arr, np.ndarray) or arr.dtype == object:
            raise ValueError("object arrays are forbidden in binary tensor IPC")
        return arr
    if isinstance(obj, list):
        return [_decode_wire(x, base_dir) for x in obj]
    if isinstance(obj, dict):
        return {k: _decode_wire(v, base_dir) for k, v in obj.items()}
    return obj


def _contains_wire_marker(obj: Any) -> bool:
    if isinstance(obj, dict):
        if "__dynbench_stream__" in obj or "__dynbench_npy__" in obj:
            return True
        return any(_contains_wire_marker(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_wire_marker(x) for x in obj)
    return False


def _compare_stream_tensor(
    got_desc: dict[str, Any],
    exp: Any,
    rtol: float,
    atol: float,
    reader: _PipeReader | None,
    stream_state: dict[str, int],
) -> tuple[bool, float, str]:
    if reader is None or np is None:
        raise _IPCProtocolError("binary tensor stream descriptor received without active pipe reader")
    if set(got_desc.keys()) != {"__dynbench_stream__", "shape", "dtype"}:
        raise _IPCProtocolError(f"malformed stream descriptor keys: {sorted(got_desc.keys())}")
    idx = got_desc["__dynbench_stream__"]
    if type(idx) is not int or idx != stream_state["next_idx"]:
        raise _IPCProtocolError(f"out-of-order stream tensor index: got {idx!r}, expected {stream_state['next_idx']}")
    stream_state["next_idx"] += 1

    dtype_str = got_desc["dtype"]
    if not isinstance(dtype_str, str) or dtype_str not in _ALLOWED_STREAM_DTYPES:
        raise _IPCProtocolError(f"disallowed stream tensor dtype: {dtype_str!r}")
    raw_shape = got_desc["shape"]
    if (
        not isinstance(raw_shape, list)
        or len(raw_shape) > 32
        or any(type(d) is not int or d < 0 for d in raw_shape)
    ):
        raise _IPCProtocolError(f"invalid stream tensor shape: {raw_shape!r}")
    got_shape = tuple(raw_shape)

    exp_is_torch_cast = False
    if hasattr(exp, "detach") and hasattr(exp, "shape") and hasattr(exp, "numel"):
        exp_shape = tuple(int(d) for d in exp.shape)
        if got_shape != exp_shape:
            return False, float("inf"), f"shape mismatch: got {got_shape} vs expected {exp_shape}"
        exp_dtype_name = str(exp.dtype).split(".")[-1]
        if exp_dtype_name not in _ALLOWED_STREAM_DTYPES:
            exp_is_torch_cast = True
            exp_flat = exp.detach().cpu().reshape(-1)
        else:
            exp_flat = exp.detach().cpu().numpy().reshape(-1)
    else:
        try:
            e_raw = np.asarray(exp)
        except Exception as exc:
            return False, float("inf"), f"expected value is not array-compatible ({type(exc).__name__})"
        if not (np.issubdtype(e_raw.dtype, np.number) or np.issubdtype(e_raw.dtype, np.bool_)):
            return False, float("inf"), f"expected non-numeric dtype {e_raw.dtype}"
        if got_shape != e_raw.shape:
            return False, float("inf"), f"shape mismatch: got {got_shape} vs expected {e_raw.shape}"
        exp_flat = e_raw.reshape(-1)

    hdr = reader.read_exact(16)
    if bytes(hdr[:8]) != _TENSOR_MAGIC:
        raise _IPCProtocolError("invalid binary tensor stream magic header")
    (total_nbytes,) = struct.unpack(">Q", hdr[8:16])
    np_dtype = np.dtype(_ALLOWED_STREAM_DTYPES[dtype_str])
    numel = 1
    for d in got_shape:
        numel *= d
    expected_nbytes = numel * np_dtype.itemsize
    if total_nbytes != expected_nbytes:
        raise _IPCProtocolError(f"stream tensor byte count mismatch: got {total_nbytes}, expected {expected_nbytes}")
    if numel == 0:
        return True, 0.0, "ok"

    max_diff = 0.0
    all_ok = True
    start = 0
    while start < numel:
        n_elems = min(_STREAM_CHUNK_ELEMS, numel - start)
        raw_chunk = reader.read_exact(n_elems * np_dtype.itemsize)
        calc_dtype = np.complex128 if np.issubdtype(np_dtype, np.complexfloating) else np.float64
        g_c = np.asarray(np.frombuffer(raw_chunk, dtype=np_dtype), dtype=calc_dtype)
        e_slice = exp_flat[start:start + n_elems]
        if exp_is_torch_cast:
            e_c = np.asarray(e_slice.float().numpy(), dtype=calc_dtype)
        else:
            e_c = np.asarray(e_slice, dtype=calc_dtype)
        if not (np.all(np.isfinite(g_c)) and np.all(np.isfinite(e_c))):
            return False, float("inf"), "non-finite values (NaN or Inf)"
        diff_c = float(np.max(np.abs(g_c - e_c)))
        if diff_c > max_diff:
            max_diff = diff_c
        if all_ok and not bool(np.allclose(g_c, e_c, rtol=rtol, atol=atol)):
            all_ok = False
        start += n_elems
    return all_ok, max_diff, "ok" if all_ok else f"max_abs_err={max_diff:.6g} exceeds rtol={rtol}, atol={atol}"


def _compare_wire_stream(
    got: Any,
    exp: Any,
    rtol: float,
    atol: float,
    reader: _PipeReader | None,
    base_dir: Path,
    stream_state: dict[str, int],
) -> tuple[bool, float, str]:
    if isinstance(got, dict) and "__dynbench_stream__" in got:
        return _compare_stream_tensor(got, exp, rtol, atol, reader, stream_state)
    if isinstance(got, dict) and set(got.keys()) == {"__dynbench_npy__"}:
        decoded = _decode_wire(got, base_dir)
        return _check_allclose(decoded, exp, rtol, atol)
    if isinstance(exp, (tuple, list)) and isinstance(got, (tuple, list)):
        if len(exp) != len(got):
            return False, float("inf"), f"length mismatch: {len(got)} vs {len(exp)}"
        max_err = 0.0
        for g_i, e_i in zip(got, exp):
            ok, err, msg = _compare_wire_stream(g_i, e_i, rtol, atol, reader, base_dir, stream_state)
            max_err = max(max_err, err)
            if not ok:
                return False, max_err, msg
        return True, max_err, "ok"
    if isinstance(exp, dict) and isinstance(got, dict):
        if set(exp.keys()) != set(got.keys()):
            return False, float("inf"), f"dict keys mismatch: {sorted(got.keys())} vs {sorted(exp.keys())}"
        max_err = 0.0
        for k in sorted(exp.keys()):
            ok, err, msg = _compare_wire_stream(got[k], exp[k], rtol, atol, reader, base_dir, stream_state)
            max_err = max(max_err, err)
            if not ok:
                return False, max_err, msg
        return True, max_err, "ok"
    if _contains_wire_marker(got):
        # Validate any legacy __dynbench_npy__ descriptors (e.g. malicious path traversal tests)
        # before reporting structure mismatch.
        _decode_wire(got, base_dir)
        return False, float("inf"), f"structure mismatch: got {type(got).__name__} vs expected {type(exp).__name__}"
    return _check_allclose(got, exp, rtol, atol)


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


def _run_isolated_child_and_compare(
    runner_src: str,
    req: dict[str, Any],
    *,
    expected: Any,
    output_key: str,
    rtol: float,
    atol: float,
    timeout_s: int = 90,
) -> dict[str, Any]:
    """Execute untrusted candidate code in a separate child process with one-way streaming IPC.

    The child receives ONLY a write-only pipe fd (``pass_fds=(ipc_w,)`` with ``close_fds=True``)
    and never sees expected reference outputs. Large tensors stream in fixed 16 MiB chunks and are
    compared directly against ``expected`` without writing multi-GB ``.npy`` files to ``/tmp``.
    Grader-side IPC ``OSError`` / ``ENOSPC`` / ``EFBIG`` / ``SIGXFSZ`` failures always return
    ``tier="grader-error"`` so callers report ``passed: None`` (unscored), never ``passed: False``.
    """
    try:
        td_obj = tempfile.TemporaryDirectory(prefix="kopt-cand-")
    except OSError as exc:
        return {"ok": False, "tier": "grader-error", "reason": f"grader IPC tempdir error: {type(exc).__name__}: {exc}"}

    with td_obj as td:
        base_dir = Path(td)
        req_p = base_dir / "req.pkl"
        resp_p = base_dir / "resp.json"
        runner_p = base_dir / "runner.py"
        log_p = base_dir / "child.log"
        try:
            runner_p.write_text(runner_src, encoding="utf-8")
            with req_p.open("wb") as fh:
                pickle.dump(req, fh)
        except OSError as exc:
            return {"ok": False, "tier": "grader-error", "reason": f"grader IPC request write error: {type(exc).__name__}: {exc}"}

        try:
            ipc_r, ipc_w = os.pipe()
        except OSError as exc:
            return {"ok": False, "tier": "grader-error", "reason": f"grader IPC pipe error: {type(exc).__name__}: {exc}"}

        proc: subprocess.Popen | None = None
        reader = _PipeReader(ipc_r, deadline=time.monotonic() + timeout_s)
        try:
            with log_p.open("wb") as log_fh:
                proc = subprocess.Popen(
                    [sys.executable, str(runner_p), str(req_p), str(resp_p), str(ipc_w)],
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    close_fds=True,
                    pass_fds=(ipc_w,),
                )
        except OSError as exc:
            reader.close()
            try:
                os.close(ipc_w)
            except OSError:
                pass
            return {"ok": False, "tier": "grader-error", "reason": f"grader IPC spawn error: {type(exc).__name__}: {exc}"}
        finally:
            try:
                os.close(ipc_w)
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

        try:
            magic = reader.read_exact(8, allow_empty_eof=True)
            if not magic:
                # Child did not write to streaming pipe (normal error reply in resp.json,
                # crash, or malicious candidate writing resp.json directly).
                reader.close()
                rem = max(0.2, reader.deadline - time.monotonic())
                try:
                    proc.wait(timeout=rem)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    return {"ok": False, "tier": "timeout", "reason": f"candidate timed out after {timeout_s}s"}
                tail = _read_log_tail(log_p)
                if not resp_p.is_file():
                    if _is_grader_ipc_exit(proc.returncode, tail):
                        return {"ok": False, "tier": "grader-error", "reason": f"grader IPC failure ({proc.returncode}): {tail}"}
                    return {"ok": False, "tier": "crash", "reason": f"candidate exited ({proc.returncode}): {tail}"}
                try:
                    parsed = json.loads(resp_p.read_text(encoding="utf-8"))
                except OSError as exc:
                    return {"ok": False, "tier": "grader-error", "reason": f"grader IPC response read error: {type(exc).__name__}: {exc}"}
                except Exception as exc:
                    return {"ok": False, "tier": "invalid-response", "reason": f"non-JSON child output: {type(exc).__name__}"}
                if not isinstance(parsed, dict):
                    return {"ok": False, "tier": "invalid-response", "reason": "child output must be a JSON object"}
                if not parsed.get("ok"):
                    return parsed
                if output_key not in parsed:
                    return {"ok": False, "tier": "invalid-response", "reason": f"missing {output_key!r} in child output"}
                try:
                    stream_state = {"next_idx": 0}
                    ok, max_err, msg = _compare_wire_stream(
                        parsed[output_key], expected, rtol, atol, None, base_dir, stream_state
                    )
                except _IPCGraderError as exc:
                    return {"ok": False, "tier": "grader-error", "reason": str(exc)}
                except (ValueError, _IPCProtocolError) as exc:
                    return {"ok": False, "tier": "invalid-response", "reason": f"invalid binary tensor IPC: {type(exc).__name__}: {exc}"}
                parsed["compare_ok"] = ok
                parsed["max_abs_err"] = max_err
                parsed["compare_msg"] = msg
                return parsed

            if bytes(magic) != _IPC_MAGIC:
                reader.close()
                proc.kill()
                proc.wait()
                return {"ok": False, "tier": "invalid-response", "reason": "invalid IPC stream magic header"}

            (meta_len,) = struct.unpack(">I", reader.read_exact(4))
            if meta_len <= 0 or meta_len > _MAX_META_BYTES:
                reader.close()
                proc.kill()
                proc.wait()
                return {"ok": False, "tier": "invalid-response", "reason": f"invalid IPC metadata length: {meta_len}"}
            meta_raw = reader.read_exact(meta_len)
            try:
                parsed = json.loads(meta_raw.decode("utf-8"))
            except Exception as exc:
                reader.close()
                proc.kill()
                proc.wait()
                return {"ok": False, "tier": "invalid-response", "reason": f"non-JSON IPC metadata: {type(exc).__name__}"}
            if not isinstance(parsed, dict):
                reader.close()
                proc.kill()
                proc.wait()
                return {"ok": False, "tier": "invalid-response", "reason": "IPC metadata must be a JSON object"}
            if not parsed.get("ok"):
                reader.close()
                _reap(5.0)
                return parsed
            if output_key not in parsed:
                reader.close()
                _reap(5.0)
                return {"ok": False, "tier": "invalid-response", "reason": f"missing {output_key!r} in IPC metadata"}

            stream_state = {"next_idx": 0}
            if output_key == "outputs":
                got_list = parsed["outputs"]
                if not isinstance(got_list, list) or len(got_list) != len(expected):
                    reader.close()
                    _reap(5.0)
                    return {
                        "ok": True,
                        "compare_ok": False,
                        "max_abs_err": float("inf"),
                        "compare_msg": f"case count mismatch: got {len(got_list) if isinstance(got_list, list) else type(got_list).__name__} vs {len(expected)}",
                        "elapsed_ms": parsed.get("elapsed_ms", 0.0),
                        "cuda_used": parsed.get("cuda_used", False),
                    }
                max_err = 0.0
                for idx, (got_out, exp_out) in enumerate(zip(got_list, expected)):
                    ok, err, msg = _compare_wire_stream(got_out, exp_out, rtol, atol, reader, base_dir, stream_state)
                    max_err = max(max_err, err)
                    if not ok:
                        reader.close()
                        _reap(5.0)
                        parsed["compare_ok"] = False
                        parsed["max_abs_err"] = max_err
                        parsed["compare_msg"] = f"case[{idx}]: {msg}"
                        return parsed
                parsed["compare_ok"] = True
                parsed["max_abs_err"] = max_err
                parsed["compare_msg"] = "ok"
            else:
                ok, max_err, msg = _compare_wire_stream(
                    parsed[output_key], expected, rtol, atol, reader, base_dir, stream_state
                )
                parsed["compare_ok"] = ok
                parsed["max_abs_err"] = max_err
                parsed["compare_msg"] = msg

            reader.close()
            _reap(5.0)
            return parsed

        except _IPCTimeoutError:
            reader.close()
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
            return {"ok": False, "tier": "timeout", "reason": f"candidate timed out after {timeout_s}s"}
        except _IPCGraderError as exc:
            reader.close()
            _reap(2.0)
            return {"ok": False, "tier": "grader-error", "reason": str(exc)}
        except (ValueError, _IPCProtocolError) as exc:
            reader.close()
            rc = _reap(2.0)
            tail = _read_log_tail(log_p)
            if _is_grader_ipc_exit(rc, tail):
                return {"ok": False, "tier": "grader-error", "reason": f"grader IPC failure ({rc}): {tail}"}
            return {"ok": False, "tier": "invalid-response", "reason": f"invalid binary tensor IPC: {type(exc).__name__}: {exc}"}
        except OSError as exc:
            reader.close()
            _reap(2.0)
            return {"ok": False, "tier": "grader-error", "reason": f"grader IPC OS error: {type(exc).__name__}: {exc}"}


def _clone_callable_arg(obj: Any) -> Any:
    if hasattr(obj, "clone"):
        return obj.clone()
    if np is not None and isinstance(obj, np.ndarray):
        return obj.copy()
    if isinstance(obj, list):
        return [_clone_callable_arg(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(_clone_callable_arg(x) for x in obj)
    if isinstance(obj, dict):
        return {k: _clone_callable_arg(v) for k, v in obj.items()}
    return copy.deepcopy(obj)


def _time_callable(fn, args, kwargs, warmup: int, repeats: int, use_cuda_sync: bool = False) -> tuple[Any, float]:
    torch_mod = None
    if use_cuda_sync:
        try:
            import torch as _torch
            if _torch.cuda.is_available():
                torch_mod = _torch
        except Exception:
            torch_mod = None

    out = None
    for _ in range(max(1, warmup)):
        out = None
        iter_args = _clone_callable_arg(args)
        iter_kwargs = _clone_callable_arg(kwargs)
        out = fn(*iter_args, **iter_kwargs)
        del iter_args, iter_kwargs
    reps = max(1, repeats)
    if torch_mod is not None:
        start_evt = torch_mod.cuda.Event(enable_timing=True)
        end_evt = torch_mod.cuda.Event(enable_timing=True)
        total_ms = 0.0
        for _ in range(reps):
            out = None
            iter_args = _clone_callable_arg(args)
            iter_kwargs = _clone_callable_arg(kwargs)
            torch_mod.cuda.synchronize()
            start_evt.record()
            out = fn(*iter_args, **iter_kwargs)
            end_evt.record()
            torch_mod.cuda.synchronize()
            total_ms += float(start_evt.elapsed_time(end_evt))
            del iter_args, iter_kwargs
        elapsed_ms = total_ms / reps
    else:
        total_ms = 0.0
        for _ in range(reps):
            out = None
            iter_args = _clone_callable_arg(args)
            iter_kwargs = _clone_callable_arg(kwargs)
            t0 = time.perf_counter()
            out = fn(*iter_args, **iter_kwargs)
            total_ms += (time.perf_counter() - t0) * 1000.0
            del iter_args, iter_kwargs
        elapsed_ms = total_ms / reps
    return out, elapsed_ms


def _run_callable_mode(answer: str, reference: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    entrypoint = policy["entrypoint"]
    ref_entry = policy["reference_entrypoint"]
    rtol = float(policy["rtol"])
    atol = float(policy["atol"])
    warmup = int(policy["warmup"])
    repeats = int(policy["repeats"])
    target_speedup = float(policy["target_speedup"])

    ok_ast, ast_msg = _ast_contract_check(answer, "callable", entrypoint, policy.get("required_symbols") or [])
    if not ok_ast:
        return {"passed": False, "score": 0.0, "perf_tier": "invalid-ast", "reason": ast_msg}

    ref_code = reference.get("reference_code") or reference.get("code") or ""
    needs_torch = ("import torch" in answer or "from torch" in answer or "import torch" in ref_code or "from torch" in ref_code)
    container_cuda = False
    has_torch = False
    try:
        import torch as _t  # type: ignore
        has_torch = True
        container_cuda = bool(_t.cuda.is_available())
    except ImportError:
        has_torch = False

    # Honest unscored fallback: NEVER report passed=True without executing candidate numerics.
    if (not container_cuda and _is_cuda_only_source(answer)) or (needs_torch and not has_torch):
        return {
            "passed": None,
            "score": None,
            "ast_valid": True,
            "perf_tier": "syntax-only-no-gpu",
            "hardware_backend": policy["hardware_backend"],
            "reason": "Kernel passed AST/interface verification; PyTorch/GPU container required for execution & scoring",
        }

    ref_ns: dict[str, Any] = {"np": np, "math": math}
    try:
        exec(compile(ref_code, "<reference>", "exec"), ref_ns)
    except Exception as exc:
        raise RuntimeError(f"reference exec error: {type(exc).__name__}: {exc}") from None

    if ref_entry not in ref_ns or not callable(ref_ns[ref_entry]):
        raise RuntimeError(f"reference missing callable {ref_entry!r}")

    test_cases = reference.get("test_cases") or []
    if not test_cases and "get_test_cases" in ref_ns:
        test_cases = list(ref_ns["get_test_cases"]())
    if not test_cases:
        raise RuntimeError("no test_cases provided")

    def _materialize_arg(val):
        if isinstance(val, dict) and "tensor" in val and isinstance(val.get("shape"), list):
            kind = str(val["tensor"])
            shape = [int(d) for d in val["shape"]]
            seed = int(val.get("seed", 0))
            if has_torch:
                import torch as _t  # type: ignore
                dev = "cuda" if container_cuda else "cpu"
                gen = _t.Generator(device="cpu").manual_seed(seed)
                if kind == "ones":
                    return _t.ones(shape, dtype=_t.float32, device=dev)
                if kind == "zeros":
                    return _t.zeros(shape, dtype=_t.float32, device=dev)
                return _t.randn(shape, generator=gen, dtype=_t.float32).to(dev)
            if np is not None:
                rng = np.random.default_rng(seed)
                if kind == "ones":
                    return np.ones(shape, dtype=np.float32)
                if kind == "zeros":
                    return np.zeros(shape, dtype=np.float32)
                return rng.standard_normal(shape).astype(np.float32)
            return val
        if isinstance(val, list):
            return [_materialize_arg(x) for x in val]
        if isinstance(val, dict):
            return {k: _materialize_arg(v) for k, v in val.items()}
        return val

    norm_cases = []
    for case in test_cases:
        if isinstance(case, dict):
            norm_cases.append({
                "args": [_materialize_arg(a) for a in case.get("args", [])],
                "kwargs": {k: _materialize_arg(v) for k, v in (case.get("kwargs") or {}).items()},
            })
        elif isinstance(case, (list, tuple)):
            norm_cases.append({"args": [_materialize_arg(a) for a in case], "kwargs": {}})
        else:
            norm_cases.append({"args": [_materialize_arg(case)], "kwargs": {}})

    ref_fn = ref_ns[ref_entry]
    exp_outputs = []
    base_ms_total = 0.0
    for case in norm_cases:
        exp_out, b_ms = _time_callable(ref_fn, case["args"], case["kwargs"], warmup, repeats, use_cuda_sync=container_cuda)
        if hasattr(exp_out, "detach"):
            exp_out = exp_out.detach().cpu()
        exp_outputs.append(exp_out)
        base_ms_total += b_ms

    cand_res = _run_isolated_child_and_compare(
        _CHILD_CALLABLE_RUNNER,
        {"code": answer, "entrypoint": entrypoint, "cases": norm_cases, "warmup": warmup, "repeats": repeats},
        expected=exp_outputs,
        output_key="outputs",
        rtol=rtol,
        atol=atol,
        timeout_s=max(10, int(policy.get("child_timeout", 90))),
    )
    if not cand_res.get("ok"):
        tier = str(cand_res.get("tier") or "runtime-error")
        reason = str(cand_res.get("reason") or "candidate failed")
        if tier == "grader-error":
            return _grader_error_result(reason)
        return {
            "passed": False,
            "score": 0.0,
            "perf_tier": tier,
            "reason": reason,
        }

    if not cand_res.get("compare_ok"):
        return {
            "passed": False,
            "score": 0.0,
            "max_abs_err": cand_res.get("max_abs_err", float("inf")),
            "perf_tier": "wrong-output",
            "reason": str(cand_res.get("compare_msg") or "output mismatch"),
        }

    cand_ms_total = float(cand_res["elapsed_ms"])
    max_err = float(cand_res.get("max_abs_err", 0.0))
    is_gpu_timed = bool(container_cuda and cand_res.get("cuda_used"))
    speedup = round(base_ms_total / max(cand_ms_total, 1e-9), 4)
    fast_p = bool(speedup >= target_speedup)
    perf_tier = "gpu-timed" if is_gpu_timed else "cpu-functional"
    passed = fast_p if (is_gpu_timed and target_speedup > 0) else True
    return {
        "passed": passed,
        "score": 1.0 if passed else 0.0,
        "correct": True,
        "fast_p": fast_p,
        "speedup": speedup,
        "baseline_ms": round(base_ms_total, 4),
        "candidate_ms": round(cand_ms_total, 4),
        "max_abs_err": max_err,
        "cases_passed": len(norm_cases),
        "perf_tier": perf_tier,
        "hardware_backend": "cuda" if is_gpu_timed else policy["hardware_backend"],
    }


def _run_pytorch_mode(answer: str, reference: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    entrypoint = policy["entrypoint"]
    ref_entry = policy["reference_entrypoint"]
    rtol = float(policy["rtol"])
    atol = float(policy["atol"])
    warmup = int(policy["warmup"])
    repeats = int(policy["repeats"])
    target_speedup = float(policy["target_speedup"])

    ok_ast, ast_msg = _ast_contract_check(answer, "pytorch_module", entrypoint, policy.get("required_symbols") or [])
    if not ok_ast:
        return {"passed": False, "score": 0.0, "perf_tier": "invalid-ast", "reason": ast_msg}

    try:
        import torch  # type: ignore
    except ImportError:
        torch = None

    container_cuda = bool(torch is not None and torch.cuda.is_available())
    if torch is None or (not container_cuda and _is_cuda_only_source(answer)):
        return {
            "passed": None,
            "score": None,
            "ast_valid": True,
            "perf_tier": "syntax-only-no-gpu",
            "hardware_backend": policy["hardware_backend"],
            "reason": "ModelNew passed AST/interface verification; PyTorch/GPU container required for execution & scoring",
        }

    ref_code = reference.get("reference_code") or reference.get("code") or ""
    ref_ns: dict[str, Any] = {"torch": torch, "np": np}
    try:
        exec(compile(ref_code, "<reference>", "exec"), ref_ns)
    except Exception as exc:
        raise RuntimeError(f"reference exec error: {type(exc).__name__}: {exc}") from None

    if ref_entry not in ref_ns:
        raise RuntimeError(f"reference missing {ref_entry!r}")

    device = "cuda" if container_cuda else "cpu"

    def _to_dev(obj):
        if hasattr(obj, "to"):
            return obj.to(device)
        if isinstance(obj, (list, tuple)):
            return type(obj)(_to_dev(x) for x in obj)
        return obj

    def _clone_obj(obj):
        if hasattr(obj, "clone"):
            return obj.clone()
        if isinstance(obj, (list, tuple)):
            return type(obj)(_clone_obj(x) for x in obj)
        return copy.deepcopy(obj)

    def _to_cpu(obj):
        if hasattr(obj, "detach"):
            return obj.detach().cpu()
        if isinstance(obj, (list, tuple)):
            return type(obj)(_to_cpu(x) for x in obj)
        return copy.deepcopy(obj)

    torch.manual_seed(0)
    if np is not None:
        np.random.seed(0)
    init_inputs = list(ref_ns["get_init_inputs"]()) if "get_init_inputs" in ref_ns else []
    inputs = list(ref_ns["get_inputs"]()) if "get_inputs" in ref_ns else []

    torch.manual_seed(0)
    ref_model = ref_ns[ref_entry](*_to_dev(_clone_obj(init_inputs))).to(device).eval()
    ref_sd = {k: v.detach().cpu() for k, v in ref_model.state_dict().items()} if hasattr(ref_model, "state_dict") else None
    dev_inputs = _to_dev(inputs)
    del inputs
    import gc as _gc
    _gc.collect()
    reps = max(1, repeats)
    with torch.no_grad():
        exp_out = None
        for _ in range(max(1, warmup)):
            exp_out = None
            iter_inputs = _clone_obj(dev_inputs)
            exp_out = ref_model(*iter_inputs)
            del iter_inputs
        if device == "cuda":
            start_evt = torch.cuda.Event(enable_timing=True)
            end_evt = torch.cuda.Event(enable_timing=True)
            total_ms = 0.0
            for _ in range(reps):
                exp_out = None
                iter_inputs = _clone_obj(dev_inputs)
                torch.cuda.synchronize()
                start_evt.record()
                exp_out = ref_model(*iter_inputs)
                end_evt.record()
                torch.cuda.synchronize()
                total_ms += float(start_evt.elapsed_time(end_evt))
                del iter_inputs
            b_ms = total_ms / reps
        else:
            total_ms = 0.0
            for _ in range(reps):
                exp_out = None
                iter_inputs = _clone_obj(dev_inputs)
                t0 = time.perf_counter()
                exp_out = ref_model(*iter_inputs)
                total_ms += (time.perf_counter() - t0) * 1000.0
                del iter_inputs
            b_ms = total_ms / reps

    exp_out_cpu = _to_cpu(exp_out)
    del exp_out, ref_model, dev_inputs, init_inputs, ref_ns
    import gc
    gc.collect()
    if device == "cuda":
        torch.cuda.empty_cache()

    cand_res = _run_isolated_child_and_compare(
        _CHILD_PYTORCH_RUNNER,
        {
            "code": answer,
            "entrypoint": entrypoint,
            "ref_code": ref_code,
            "state_dict": ref_sd,
            "warmup": warmup,
            "repeats": repeats,
        },
        expected=exp_out_cpu,
        output_key="output",
        rtol=rtol,
        atol=atol,
        timeout_s=max(10, int(policy.get("child_timeout", 90))),
    )
    if not cand_res.get("ok"):
        tier = str(cand_res.get("tier") or "runtime-error")
        reason = str(cand_res.get("reason") or "candidate failed")
        if tier == "grader-error":
            return _grader_error_result(reason)
        return {
            "passed": False,
            "score": 0.0,
            "perf_tier": tier,
            "reason": reason,
        }

    if not cand_res.get("compare_ok"):
        return {
            "passed": False,
            "score": 0.0,
            "max_abs_err": cand_res.get("max_abs_err", float("inf")),
            "perf_tier": "wrong-output",
            "reason": str(cand_res.get("compare_msg") or "output mismatch"),
        }

    is_gpu_timed = bool(device == "cuda" and cand_res.get("cuda_used"))
    c_ms = float(cand_res["elapsed_ms"])
    err = float(cand_res.get("max_abs_err", 0.0))
    speedup = round(b_ms / max(c_ms, 1e-9), 4)
    fast_p = bool(speedup >= target_speedup)
    passed = fast_p if (is_gpu_timed and target_speedup > 0) else True
    return {
        "passed": passed,
        "score": 1.0 if passed else 0.0,
        "correct": True,
        "fast_p": fast_p,
        "speedup": speedup,
        "baseline_ms": round(b_ms, 4),
        "candidate_ms": round(c_ms, 4),
        "max_abs_err": err,
        "perf_tier": "gpu-timed" if is_gpu_timed else "cpu-functional",
        "hardware_backend": "cuda" if is_gpu_timed else policy["hardware_backend"],
    }


def grade(answer: str, reference: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    policy = reference.get("kernel_policy") or {}
    mode = policy.get("mode", "callable")
    raw = _run_pytorch_mode(answer, reference, policy) if mode == "pytorch_module" else _run_callable_mode(answer, reference, policy)
    detail = {k: v for k, v in raw.items() if k not in ("passed", "score", "error")}
    out: dict[str, Any] = {"passed": raw.get("passed"), "score": raw.get("score"), "detail": detail}
    if raw.get("error") is not None:
        out["error"] = raw["error"]
    return out
