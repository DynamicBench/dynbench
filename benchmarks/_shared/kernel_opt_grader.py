"""Shared containerized grader for ``kernel-opt`` operator optimization benchmarks.

Security model:
- Untrusted candidate code NEVER executes in the grader process; it runs inside an isolated
  child subprocess (``close_fds=True``) receiving ONLY serialized input cases via a temp file
  and returning serialized outputs + timing via a separate temp file. The candidate subprocess
  cannot access ``reference``, expected outputs, ``_check_allclose``, or ``script_grader.py``'s
  parent result pipe.
- Honest performance tiers:
  - ``gpu-timed``: executed inside a container where ``torch.cuda.is_available()`` is True;
    reports ``baseline_ms``, ``candidate_ms``, ``speedup``, and ``fast_p``.
  - ``cpu-functional``: executed numerically on CPU inside Docker; verifies exact shape, dtype,
    finiteness, and ``allclose`` equivalence plus CPU reference timing.
  - ``syntax-only-no-gpu``: when PyTorch/CUDA is absent and candidate requires GPU/PyTorch,
    performs AST/contract validation and returns ``passed: None`` (unscored — never ``True``).
"""
from __future__ import annotations

import ast
import copy
import json
import math
import pickle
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

_CHILD_CALLABLE_RUNNER = r"""
import copy, importlib.util, json, linecache, math, os, pickle, sys, time
try:
    import numpy as np
except ImportError:
    np = None

req_path, resp_path = sys.argv[1], sys.argv[2]
_work_dir = os.path.dirname(os.path.abspath(resp_path))
_jit_dir = os.path.join(_work_dir, "jit_cache")
os.makedirs(_jit_dir, exist_ok=True)
os.environ.setdefault("TORCH_EXTENSIONS_DIR", os.path.join(_jit_dir, "torch_ext"))
os.environ.setdefault("TRITON_CACHE_DIR", os.path.join(_jit_dir, "triton"))
os.environ.setdefault("TRITON_HOME", os.path.join(_jit_dir, "triton_home"))
os.environ.setdefault("TORCHINDUCTOR_CACHE_DIR", os.path.join(_jit_dir, "inductor"))
os.environ.setdefault("CUDA_CACHE_PATH", os.path.join(_jit_dir, "cuda"))
os.environ["TMPDIR"] = _work_dir

_npy_counter = [0]

def _to_wire(obj):
    if hasattr(obj, "detach"):
        obj = obj.detach().cpu().numpy()
    if np is not None and isinstance(obj, np.ndarray) and obj.dtype != object and obj.size >= 64:
        fname = f"out_{_npy_counter[0]}.npy"
        _npy_counter[0] += 1
        np.save(os.path.join(_work_dir, fname), obj, allow_pickle=False)
        return {"__dynbench_npy__": fname}
    if hasattr(obj, "tolist"):
        return _to_wire(obj.tolist())
    if isinstance(obj, (list, tuple)):
        return [_to_wire(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _to_wire(v) for k, v in obj.items()}
    if isinstance(obj, (bool, int, str)) or obj is None:
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    return str(obj)

def _reply(path, payload):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, allow_nan=False)

with open(req_path, "rb") as f:
    req = pickle.load(f)
try:
    os.remove(req_path)
except OSError:
    pass

code = req["code"]
entrypoint = req["entrypoint"]
cases = req["cases"]
warmup = max(1, int(req["warmup"]))
repeats = max(1, int(req["repeats"]))

_cand_mod_name = "dynbench_candidate_mod"
_cand_path = os.path.join(_work_dir, f"{_cand_mod_name}.py")
with open(_cand_path, "w", encoding="utf-8") as _cf:
    _cf.write(code)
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

outputs = []
total_ms = 0.0
for idx, case in enumerate(cases):
    args = case.get("args", [])
    kwargs = case.get("kwargs", {})
    try:
        out = None
        for _ in range(warmup):
            out = fn(*copy.deepcopy(args), **copy.deepcopy(kwargs))
        if torch_mod is not None:
            torch_mod.cuda.synchronize()
        t0 = time.perf_counter()
        for _ in range(repeats):
            out = fn(*copy.deepcopy(args), **copy.deepcopy(kwargs))
        if torch_mod is not None:
            torch_mod.cuda.synchronize()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0 / repeats
    except Exception as exc:
        _reply(resp_path, {"ok": False, "tier": "runtime-error", "reason": f"case[{idx}] runtime error: {type(exc).__name__}: {exc}"})
        sys.exit(0)
    outputs.append(_to_wire(out))
    total_ms += elapsed_ms

_reply(resp_path, {"ok": True, "outputs": outputs, "elapsed_ms": total_ms, "cuda_used": use_cuda})
"""

_CHILD_PYTORCH_RUNNER = r"""
import copy, importlib.util, json, linecache, math, os, pickle, sys, time

req_path, resp_path = sys.argv[1], sys.argv[2]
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

_npy_counter = [0]

def _to_wire(obj):
    if hasattr(obj, "detach"):
        obj = obj.detach().cpu().numpy()
    if np is not None and isinstance(obj, np.ndarray) and obj.dtype != object and obj.size >= 64:
        fname = f"out_{_npy_counter[0]}.npy"
        _npy_counter[0] += 1
        np.save(os.path.join(_work_dir, fname), obj, allow_pickle=False)
        return {"__dynbench_npy__": fname}
    if hasattr(obj, "tolist"):
        return _to_wire(obj.tolist())
    if isinstance(obj, (list, tuple)):
        return [_to_wire(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _to_wire(v) for k, v in obj.items()}
    if isinstance(obj, (bool, int, str)) or obj is None:
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    return str(obj)

def _reply(path, payload):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, allow_nan=False)

with open(req_path, "rb") as f:
    req = pickle.load(f)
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
with open(_cand_path, "w", encoding="utf-8") as _cf:
    _cf.write(code)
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
    with torch.no_grad():
        out = None
        for _ in range(warmup):
            out = cand_model(*_clone_obj(dev_inputs))
        if device == "cuda":
            torch.cuda.synchronize()
        t0 = time.perf_counter()
        for _ in range(repeats):
            out = cand_model(*_clone_obj(dev_inputs))
        if device == "cuda":
            torch.cuda.synchronize()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0 / repeats
    del dev_inputs, cand_model, init_inputs, state_dict
except Exception as exc:
    _reply(resp_path, {"ok": False, "tier": "runtime-error", "reason": f"runtime error: {type(exc).__name__}: {exc}"})
    sys.exit(0)

_reply(resp_path, {"ok": True, "output": _to_wire(out), "elapsed_ms": elapsed_ms, "cuda_used": (device == "cuda")})
"""


def _is_cuda_only_source(code: str) -> bool:
    low = code.lower()
    return any(m.lower() in low for m in CUDA_ONLY_MARKERS)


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
            got = got.detach().cpu().numpy()
        if hasattr(exp, "detach"):
            exp = exp.detach().cpu().numpy()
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
    # Chunked comparison avoids multi-GB float64 copies on large KernelBench L1 tensors (e.g. 512 MB float32).
    g_flat = g_raw.reshape(-1)
    e_flat = e_raw.reshape(-1)
    chunk = 4_000_000
    max_diff = 0.0
    all_ok = True
    for start in range(0, g_flat.size, chunk):
        g_c = np.asarray(g_flat[start:start + chunk], dtype=np.float64)
        e_c = np.asarray(e_flat[start:start + chunk], dtype=np.float64)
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
        arr = np.load(resolved, allow_pickle=False)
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


def _run_isolated_child(runner_src: str, req: dict[str, Any], timeout_s: int = 90) -> dict[str, Any]:
    """Execute untrusted candidate code in a separate child process with close_fds=True.

    The child's response is strictly deserialized as JSON + ``np.load(..., allow_pickle=False)``
    binary ``.npy`` tensors (never pickle) so untrusted candidate code cannot execute arbitrary
    code in the parent grader process.
    """
    with tempfile.TemporaryDirectory(prefix="kopt-cand-") as td:
        base_dir = Path(td)
        req_p = base_dir / "req.pkl"
        resp_p = base_dir / "resp.json"
        runner_p = base_dir / "runner.py"
        runner_p.write_text(runner_src, encoding="utf-8")
        with req_p.open("wb") as fh:
            pickle.dump(req, fh)
        try:
            proc = subprocess.run(
                [sys.executable, str(runner_p), str(req_p), str(resp_p)],
                capture_output=True, text=True, timeout=timeout_s, close_fds=True,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "tier": "timeout", "reason": f"candidate timed out after {timeout_s}s"}
        if not resp_p.is_file():
            tail = (proc.stderr or proc.stdout or "").strip()[-240:]
            return {"ok": False, "tier": "crash", "reason": f"candidate exited ({proc.returncode}): {tail}"}
        try:
            parsed = json.loads(resp_p.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "tier": "invalid-response", "reason": f"non-JSON child output: {type(exc).__name__}"}
        if not isinstance(parsed, dict):
            return {"ok": False, "tier": "invalid-response", "reason": "child output must be a JSON object"}
        try:
            parsed = _decode_wire(parsed, base_dir)
        except Exception as exc:
            return {"ok": False, "tier": "invalid-response", "reason": f"invalid binary tensor IPC: {type(exc).__name__}: {exc}"}
        return parsed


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
        out = fn(*copy.deepcopy(args), **copy.deepcopy(kwargs))
    if torch_mod is not None:
        torch_mod.cuda.synchronize()
    t0 = time.perf_counter()
    for _ in range(max(1, repeats)):
        out = fn(*copy.deepcopy(args), **copy.deepcopy(kwargs))
    if torch_mod is not None:
        torch_mod.cuda.synchronize()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0 / max(1, repeats)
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
    for idx, case in enumerate(norm_cases):
        exp_out, b_ms = _time_callable(ref_fn, case["args"], case["kwargs"], warmup, repeats, use_cuda_sync=container_cuda)
        if hasattr(exp_out, "detach"):
            exp_out = exp_out.detach().cpu().numpy()
        exp_outputs.append(exp_out)
        base_ms_total += b_ms

    cand_res = _run_isolated_child(
        _CHILD_CALLABLE_RUNNER,
        {"code": answer, "entrypoint": entrypoint, "cases": norm_cases, "warmup": warmup, "repeats": repeats},
        timeout_s=max(10, int(policy.get("child_timeout", 90))),
    )
    if not cand_res.get("ok"):
        return {
            "passed": False,
            "score": 0.0,
            "perf_tier": cand_res.get("tier", "runtime-error"),
            "reason": cand_res.get("reason", "candidate failed"),
        }

    got_outputs = cand_res["outputs"]
    cand_ms_total = float(cand_res["elapsed_ms"])
    max_err = 0.0
    for idx, (got_out, exp_out) in enumerate(zip(got_outputs, exp_outputs)):
        ok, err, msg = _check_allclose(got_out, exp_out, rtol, atol)
        max_err = max(max_err, err)
        if not ok:
            return {"passed": False, "score": 0.0, "max_abs_err": max_err, "perf_tier": "wrong-output", "reason": f"case[{idx}]: {msg}"}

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
    with torch.no_grad():
        exp_out = None
        for _ in range(max(1, warmup)):
            exp_out = ref_model(*_clone_obj(dev_inputs))
        if device == "cuda":
            torch.cuda.synchronize()
        t0 = time.perf_counter()
        for _ in range(max(1, repeats)):
            exp_out = ref_model(*_clone_obj(dev_inputs))
        if device == "cuda":
            torch.cuda.synchronize()
        b_ms = (time.perf_counter() - t0) * 1000.0 / max(1, repeats)

    exp_out_cpu = _to_cpu(exp_out)
    del exp_out, ref_model, dev_inputs, init_inputs, ref_ns
    import gc
    gc.collect()
    if device == "cuda":
        torch.cuda.empty_cache()

    cand_res = _run_isolated_child(
        _CHILD_PYTORCH_RUNNER,
        {
            "code": answer,
            "entrypoint": entrypoint,
            "ref_code": ref_code,
            "state_dict": ref_sd,
            "warmup": warmup,
            "repeats": repeats,
        },
        timeout_s=max(10, int(policy.get("child_timeout", 90))),
    )
    if not cand_res.get("ok"):
        return {
            "passed": False,
            "score": 0.0,
            "perf_tier": cand_res.get("tier", "runtime-error"),
            "reason": cand_res.get("reason", "candidate failed"),
        }

    ok, err, msg = _check_allclose(cand_res["output"], exp_out_cpu, rtol, atol)
    if not ok:
        return {"passed": False, "score": 0.0, "max_abs_err": err, "perf_tier": "wrong-output", "reason": msg}

    is_gpu_timed = bool(device == "cuda" and cand_res.get("cuda_used"))
    c_ms = float(cand_res["elapsed_ms"])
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
    detail = {k: v for k, v in raw.items() if k not in ("passed", "score")}
    return {"passed": raw.get("passed"), "score": raw.get("score"), "detail": detail}
