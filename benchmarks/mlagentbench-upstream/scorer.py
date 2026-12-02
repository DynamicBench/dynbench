"""MLAgentBench vectorization grader (snap-stanford/MLAgentBench).

Verifies a candidate NumPy-only vectorized implementation of Conv2DLayer from
MLAgentBench/benchmarks/vectorization/env/train.py against the pinned upstream
baseline for:
  1. No disallowed third-party ML/C-extension imports (AST + runtime import hook)
  2. Exact numerical equivalence (rtol=1e-4, atol=1e-5) across multiple configs
  3. Real vectorization speedup (>= 5.0x faster than the upstream 4-loop baseline)

Security model:
  Candidate code NEVER executes inside the grader process. It runs in an isolated
  child subprocess (``close_fds=True``, minimal env, runtime import allowlist) that
  receives only serialized inputs/weights (never reference outputs) and communicates
  a READY/GO/DONE handshake so wall-clock timing is owned strictly by the parent.
"""
from __future__ import annotations

import ast
import json
import os
import secrets
import select
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

FORBIDDEN_IMPORTS = frozenset({
    "torch", "tensorflow", "jax", "scipy", "cv2", "numba", "cython",
    "ctypes", "cffi", "subprocess", "multiprocessing", "concurrent",
})

_CHILD_RUNNER = r"""
import builtins, json, os, sys
import numpy as np

_proto_out = sys.stdout
_nonce = os.environ.pop("DYNBENCH_TIMING_NONCE")
sys.stdout = sys.stderr

FORBIDDEN = frozenset({
    "torch", "tensorflow", "jax", "scipy", "cv2", "numba", "cython",
    "ctypes", "cffi", "subprocess", "multiprocessing", "concurrent",
})

_orig_import = builtins.__import__
def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    root = (name or "").split(".", 1)[0]
    if root in FORBIDDEN:
        raise ImportError(f"disallowed import: {root}")
    return _orig_import(name, globals, locals, fromlist, level)

builtins.__import__ = _guarded_import

req_dir = sys.argv[1]
with open(f"{req_dir}/meta.json", "r", encoding="utf-8") as f:
    meta = json.load(f)
with open(f"{req_dir}/candidate.py", "r", encoding="utf-8") as f:
    cand_src = f.read()

ns = {"__name__": "mlagentbench_candidate"}
try:
    exec(compile(cand_src, "candidate.py", "exec"), ns)
except Exception as exc:
    with open(f"{req_dir}/err.txt", "w", encoding="utf-8") as f:
        f.write(f"load failed: {type(exc).__name__}: {exc}")
    sys.exit(2)

CandConv = ns.get("Conv2DLayer")
if CandConv is None:
    with open(f"{req_dir}/err.txt", "w", encoding="utf-8") as f:
        f.write("candidate did not define Conv2DLayer")
    sys.exit(2)

npz = np.load(f"{req_dir}/inputs.npz")
outputs = {}

for i, cfg in enumerate(meta["configs"]):
    ic, nf, ks, st, pad, act = cfg
    try:
        cand = CandConv(ic, nf, ks, st, pad, act)
        cand.kernel_matrices = npz[f"k_{i}"].copy()
        cand.biases = npz[f"b_{i}"].copy()
        got = cand.forward(npz[f"x_{i}"])
    except Exception as exc:
        with open(f"{req_dir}/err.txt", "w", encoding="utf-8") as f:
            f.write(f"forward failed on cfg[{i}]: {type(exc).__name__}: {exc}")
        sys.exit(3)
    if not isinstance(got, np.ndarray):
        with open(f"{req_dir}/err.txt", "w", encoding="utf-8") as f:
            f.write(f"non-ndarray return type: {type(got).__name__}")
        sys.exit(3)
    outputs[f"out_{i}"] = got

# Prepare timing instance before READY so parent measures pure forward() wall-clock.
ic, nf, ks, st, pad, act = meta["bench_cfg"]
try:
    bench_cand = CandConv(ic, nf, ks, st, pad, act)
    bench_cand.kernel_matrices = npz["bench_k"].copy()
    bench_cand.biases = npz["bench_b"].copy()
    bench_x = npz["bench_x"]
except Exception as exc:
    with open(f"{req_dir}/err.txt", "w", encoding="utf-8") as f:
        f.write(f"bench init failed: {type(exc).__name__}: {exc}")
    sys.exit(3)

_proto_out.write(f"READY:{_nonce}\n")
_proto_out.flush()
line = sys.stdin.readline()
if not line.startswith("GO"):
    sys.exit(4)

try:
    bench_out = bench_cand.forward(bench_x)
except Exception as exc:
    with open(f"{req_dir}/err.txt", "w", encoding="utf-8") as f:
        f.write(f"bench forward failed: {type(exc).__name__}: {exc}")
    sys.exit(3)

_proto_out.write(f"DONE:{_nonce}\n")
_proto_out.flush()

if not isinstance(bench_out, np.ndarray):
    with open(f"{req_dir}/err.txt", "w", encoding="utf-8") as f:
        f.write(f"bench non-ndarray return type: {type(bench_out).__name__}")
    sys.exit(3)

outputs["bench_out"] = bench_out
np.savez(f"{req_dir}/outputs.npz", **outputs)
"""


def _check_imports(source: str) -> list[str]:
    tree = ast.parse(source)
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in FORBIDDEN_IMPORTS:
                    bad.append(root)
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            if root in FORBIDDEN_IMPORTS:
                bad.append(root)
    return sorted(set(bad))


def _load_baseline_class(source: str):
    ns = {"__name__": "mlagentbench_baseline"}
    exec(compile(source, "baseline.py", "exec"), ns)
    cls = ns.get("Conv2DLayer")
    if cls is None:
        raise ValueError("baseline did not define Conv2DLayer")
    return cls


def grade(answer: str, reference: dict, task: dict) -> dict:
    try:
        bad = _check_imports(answer)
    except SyntaxError as exc:
        return {"passed": False, "score": 0.0, "detail": {"error": f"SyntaxError: {exc}"}}
    if bad:
        return {"passed": False, "score": 0.0, "detail": {"error": f"disallowed imports: {bad}"}}

    baseline_code = str(reference["baseline_code"])
    BaseConv = _load_baseline_class(baseline_code)

    rng = np.random.default_rng(42)
    configs = [
        (3, 8, 3, 2, 2, "relu", (4, 16, 16, 3)),
        (4, 6, 3, 1, 0, None, (2, 10, 10, 4)),
    ]
    ref_outputs: list[np.ndarray] = []
    npz_inputs: dict[str, np.ndarray] = {}
    meta_configs = []
    for i, (ic, nf, ks, st, pad, act, shape) in enumerate(configs):
        x = rng.standard_normal(shape)
        base = BaseConv(ic, nf, ks, st, pad, act)
        ref_outputs.append(base.forward(x))
        npz_inputs[f"x_{i}"] = x
        npz_inputs[f"k_{i}"] = base.kernel_matrices.copy()
        npz_inputs[f"b_{i}"] = base.biases.copy()
        meta_configs.append([ic, nf, ks, st, pad, act])

    # Timing benchmark on (16, 32, 32, 3) with Conv2DLayer(3, 8, 3, 2, 2, 'relu')
    bench_cfg = [3, 8, 3, 2, 2, "relu"]
    bench_x = rng.standard_normal((16, 32, 32, 3))
    bench_base = BaseConv(*bench_cfg)
    t0 = time.perf_counter()
    bench_ref_out = bench_base.forward(bench_x)
    base_s = time.perf_counter() - t0
    npz_inputs["bench_x"] = bench_x
    npz_inputs["bench_k"] = bench_base.kernel_matrices.copy()
    npz_inputs["bench_b"] = bench_base.biases.copy()

    with tempfile.TemporaryDirectory(prefix="mlagent-cand-") as td:
        tdir = Path(td)
        (tdir / "candidate.py").write_text(answer, encoding="utf-8")
        (tdir / "runner.py").write_text(_CHILD_RUNNER, encoding="utf-8")
        (tdir / "meta.json").write_text(
            json.dumps({"configs": meta_configs, "bench_cfg": bench_cfg}), encoding="utf-8"
        )
        np.savez(tdir / "inputs.npz", **npz_inputs)
        nonce = secrets.token_hex(12)
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "DYNBENCH_TIMING_NONCE": nonce,
        }
        proc = subprocess.Popen(
            [sys.executable, "-I", str(tdir / "runner.py"), str(tdir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            close_fds=True,
        )
        try:
            assert proc.stdout is not None and proc.stdin is not None
            rlist, _, _ = select.select([proc.stdout], [], [], 25.0)
            if not rlist:
                raise subprocess.TimeoutExpired(proc.args, 25.0)
            ready = proc.stdout.readline()
            if ready.strip() != f"READY:{nonce}":
                proc.wait(timeout=10)
                err_file = tdir / "err.txt"
                msg = err_file.read_text(encoding="utf-8") if err_file.exists() else (
                    (proc.stderr.read() if proc.stderr else "")[-300:] or f"child exited {proc.returncode}"
                )
                return {"passed": False, "score": 0.0, "detail": {"error": msg}}

            t1 = time.perf_counter()
            proc.stdin.write("GO\n")
            proc.stdin.flush()
            rlist, _, _ = select.select([proc.stdout], [], [], 25.0)
            if not rlist:
                raise subprocess.TimeoutExpired(proc.args, 25.0)
            done = proc.stdout.readline()
            cand_s = time.perf_counter() - t1

            proc.wait(timeout=20)
            if done.strip() != f"DONE:{nonce}" or proc.returncode != 0:
                err_file = tdir / "err.txt"
                msg = err_file.read_text(encoding="utf-8") if err_file.exists() else f"child failed rc={proc.returncode}"
                return {"passed": False, "score": 0.0, "detail": {"error": msg}}
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            return {"passed": False, "score": 0.0, "detail": {"error": "candidate timed out"}}
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        out_path = tdir / "outputs.npz"
        if not out_path.exists():
            return {"passed": False, "score": 0.0, "detail": {"error": "candidate produced no outputs"}}
        got_npz = np.load(out_path)
        for i, ref_out in enumerate(ref_outputs):
            got_out = got_npz[f"out_{i}"]
            if got_out.shape != ref_out.shape:
                return {
                    "passed": False,
                    "score": 0.0,
                    "detail": {"error": f"shape mismatch: got {got_out.shape}, want {ref_out.shape}"},
                }
            if not np.allclose(got_out, ref_out, rtol=1e-4, atol=1e-5):
                max_diff = float(np.max(np.abs(got_out - ref_out)))
                return {"passed": False, "score": 0.0, "detail": {"error": f"numerical mismatch (max_diff={max_diff:.6g})"}}

        bench_got = got_npz["bench_out"]
        if bench_got.shape != bench_ref_out.shape or not np.allclose(bench_got, bench_ref_out, rtol=1e-4, atol=1e-5):
            return {"passed": False, "score": 0.0, "detail": {"error": "benchmark numerical mismatch"}}

    speedup = base_s / max(cand_s, 1e-9)
    min_speedup = float(reference.get("min_speedup", 5.0))
    passed = speedup >= min_speedup
    return {
        "passed": passed,
        "score": round(min(1.0, speedup / min_speedup), 4),
        "detail": {
            "baseline_s": round(base_s, 5),
            "candidate_s": round(cand_s, 5),
            "speedup": round(speedup, 2),
            "min_speedup": min_speedup,
        },
    }
