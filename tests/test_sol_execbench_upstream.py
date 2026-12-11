"""Offline unit tests for sol-execbench-upstream fetcher, official grader helpers, and pointer-only contract."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = ROOT / "benchmarks" / "sol-execbench-upstream"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "sol-execbench-upstream.json"
SOURCE_PATH = BENCH_DIR / "source.json"
FETCH_PATH = BENCH_DIR / "fetch.py"
GRADER_PATH = BENCH_DIR / "grader" / "sol_execbench_grader.py"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_shape_expression_evaluator_and_safety():
    g = _load_mod("sol_grader_test_shapes", GRADER_PATH)
    assert g.resolve_shape_expression("batch_size * seq_len", {"batch_size": 4, "seq_len": 16}) == 64
    assert g.resolve_shape_expression("(hidden_size // 2) + 8", {"hidden_size": 128}) == 72
    assert g.resolve_shape_expression("1", {}) == 1
    # Disallow calls / attribute access / imports.
    with pytest.raises(TypeError):
        g.resolve_shape_expression("__import__('os').system('id')", {})
    with pytest.raises(NameError):
        g.resolve_shape_expression("unknown_axis + 1", {})


def test_resolve_axes_and_workload_selection():
    g = _load_mod("sol_grader_test_axes", GRADER_PATH)
    axes_def = {
        "batch_size": {"type": "var"},
        "hidden": {"type": "const", "value": 64},
        "total": {"type": "expr", "expression": "batch_size * hidden"},
    }
    env = g.resolve_axes(axes_def, {"batch_size": 3})
    assert env == {"batch_size": 3, "hidden": 64, "total": 192}
    assert g.resolve_tensor_shape(["batch_size", "hidden", "1"], env) == (3, 64, 1)

    definition = {
        "axes": axes_def,
        "inputs": {"x": {"shape": ["batch_size", "hidden"], "dtype": "float32"}},
    }
    workloads = [{"axes": {"batch_size": b}, "inputs": {"x": {"type": "random"}}} for b in [8, 1, 4, 2, 16, 32]]
    picked = g.select_workloads(definition, workloads, max_workloads=3)
    assert len(picked) == 3
    assert picked[0]["axes"]["batch_size"] == 1
    assert picked[-1]["axes"]["batch_size"] == 32


def test_ast_contract_and_cuda_markers():
    g = _load_mod("sol_grader_test_ast", GRADER_PATH)
    assert g.ast_contract_check("def run(x):\n    return x\n")[0] is True
    assert g.ast_contract_check("def other(x):\n    return x\n")[0] is False
    assert g.ast_contract_check("def run(:\n")[0] is False
    assert g._is_cuda_only_source("@triton.jit\ndef k(): pass") is True
    assert g._is_cuda_only_source("import torch\ndef run(x): return x * 2") is False


def test_grade_syntax_only_fallback_when_no_torch():
    g = _load_mod("sol_grader_test_notorch", GRADER_PATH)
    ref = {
        "reference_code": "import torch\ndef run(x):\n    return x * 2\n",
        "definition": {
            "name": "scale",
            "axes": {"n": {"type": "var"}},
            "inputs": {"x": {"shape": ["n"], "dtype": "float32"}},
            "outputs": {"y": {"shape": ["n"], "dtype": "float32"}},
        },
        "workloads": [{"axes": {"n": 4}, "inputs": {"x": {"type": "random"}}}],
        "kernel_policy": {"entrypoint": "run", "hardware_backend": "cpu-docker"},
    }
    # Invalid AST always fails immediately even without torch.
    assert g.grade("def broken(x):\n    return x\n", ref, {})["passed"] is False
    assert g.grade("def run(:\n", ref, {})["passed"] is False
    # Triton candidate on CPU host returns honest unscored syntax-only-no-gpu (never passed=True).
    triton_cand = "import triton\n@triton.jit\ndef k(): pass\ndef run(x):\n    return x\n"
    res = g.grade(triton_cand, ref, {})
    assert res["passed"] is None
    assert res["detail"]["perf_tier"] == "syntax-only-no-gpu"


def test_fetch_helpers_and_pointer_only_contract():
    f = _load_mod("sol_fetch_test", FETCH_PATH)
    sig = f._extract_run_signature("import torch\ndef run(a, b, eps):\n    return a + b\n", ["x"])
    assert sig == "def run(a, b, eps):"
    assert f._uses_external_safetensors([{"inputs": {"q": {"type": "safetensors"}}}]) is True
    assert f._uses_external_safetensors([{"inputs": {"q": {"type": "random"}}}]) is False

    # Pointer-only guarantee: no committed tasks.jsonl inside benchmarks/sol-execbench-upstream/.
    assert not (BENCH_DIR / "tasks.jsonl").exists()

    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
    cat = entry["catalog"]
    assert cat["tasks"] == "data/benchmarks/sol-execbench-upstream/tasks.jsonl"
    assert cat["data_recipe"]["provider"] == "script"
    assert cat["data_recipe"]["script"] == "benchmarks/sol-execbench-upstream/fetch.py"
    assert cat["data_recipe"]["sha256"] == source["tasks_sha256"]
    assert source["tasks_count"] == 226
    assert source["selection"]["dropped"] == 9
    assert len(cat["certify_tasks"]) == 4
    assert "t0-probe" not in cat["tags"]


def test_input_and_output_order_survives_sorted_json_keys():
    # Regression test: docker /input/task.json serialization may sort dict keys alphabetically;
    # explicit input_order/output_order in definition preserves positional argument order.
    tasks_path = ROOT / "data" / "benchmarks" / "sol-execbench-upstream" / "tasks.jsonl"
    if not tasks_path.is_file():
        pytest.skip("on-demand tasks.jsonl not materialized locally")
    first_rows = [json.loads(line) for line in tasks_path.read_text(encoding="utf-8").splitlines()[:10] if line.strip()]
    for row in first_rows:
        defn = row["reference"]["definition"]
        assert isinstance(defn.get("input_order"), list) and len(defn["input_order"]) == len(defn["inputs"])
        assert isinstance(defn.get("output_order"), list) and len(defn["output_order"]) == len(defn["outputs"])
        # Even after round-tripping with sort_keys=True, input_order keeps the exact non-alphabetical order.
        roundtripped = json.loads(json.dumps(defn, sort_keys=True))
        assert roundtripped["input_order"] == defn["input_order"]
        assert roundtripped["output_order"] == defn["output_order"]


def test_required_match_ratio_key_and_deterministic_precision_flags():
    import types

    g = _load_mod("sol_grader_test_precision", GRADER_PATH)

    # Verify deterministic precision helper disables all 4 reduced-precision/TF32 flags.
    matmul = types.SimpleNamespace(
        allow_bf16_reduced_precision_reduction=True,
        allow_fp16_reduced_precision_reduction=True,
        allow_tf32=True,
    )
    cudnn = types.SimpleNamespace(allow_tf32=True)
    fake_torch = types.SimpleNamespace(
        backends=types.SimpleNamespace(cuda=types.SimpleNamespace(matmul=matmul), cudnn=cudnn)
    )
    g._configure_deterministic_precision(fake_torch)
    assert matmul.allow_bf16_reduced_precision_reduction is False
    assert matmul.allow_fp16_reduced_precision_reduction is False
    assert matmul.allow_tf32 is False
    assert cudnn.allow_tf32 is False
    assert "G._configure_deterministic_precision(torch)" in g._CHILD_RUNNER

    # Verify entry & Dockerfile pins (child_timeout=180, PyTorch 2.8.0 + Triton 3.9.0 + CUDA 12.8).
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    grader_cfg = entry["catalog"]["composition"]["grader"]
    assert grader_cfg["child_timeout"] == 180
    assert grader_cfg["timeout"] >= 300
    reqs = (BENCH_DIR / "grader" / "requirements.txt").read_text(encoding="utf-8")
    dockerfile = (BENCH_DIR / "grader" / "Dockerfile").read_text(encoding="utf-8")
    assert "torch==2.8.0" in reqs
    assert "triton==3.9.0" in dockerfile
    assert "cuda-nvcc-12-8" in dockerfile
    assert "assert tv >= (3, 9)" in dockerfile

    # Verify check_sol_correctness honors upstream required_match_ratio (0.98 on L2) when torch is available.
    try:
        import torch
    except ImportError:
        return
    ref = torch.ones(1000, dtype=torch.float32)
    sol = ref.clone()
    sol[:15] = 2.0  # 98.5% match ratio (passes 0.98, fails default 0.99)
    ok_98, _, _ = g.check_sol_correctness(sol, ref, {"max_atol": 1e-3, "max_rtol": 1e-3, "required_match_ratio": 0.98})
    ok_99, _, _ = g.check_sol_correctness(sol, ref, {"max_atol": 1e-3, "max_rtol": 1e-3})
    ok_legacy, _, _ = g.check_sol_correctness(
        sol, ref, {"max_atol": 1e-3, "max_rtol": 1e-3, "required_matched_ratio": 0.98}
    )
    assert ok_98 is True
    assert ok_99 is False
    assert ok_legacy is True


def _reference_full_fp32_check(sol_tensor, ref_tensor, tolerance):
    """Exact full-FP32 baseline of official correctness.py for chunked parity tests."""
    import torch

    fp4_type = getattr(torch, "float4_e2m1fn_x2", None)
    def _to_f32(t):
        if not isinstance(t, torch.Tensor):
            return torch.as_tensor(t, dtype=torch.float32)
        if fp4_type is not None and t.dtype == fp4_type:
            return t.view(torch.uint8).to(torch.float32)
        return t.detach().cpu().to(torch.float32)

    x = _to_f32(sol_tensor)
    y = _to_f32(ref_tensor)
    if x.shape != y.shape:
        return False, float("inf"), f"shape mismatch: got {tuple(x.shape)} vs expected {tuple(y.shape)}"
    allow_neg_inf = bool(tolerance.get("allow_negative_inf", False))
    ref_nf = ~torch.isfinite(y)
    sol_nf = ~torch.isfinite(x)
    if allow_neg_inf:
        both_ninf = (y == float("-inf")) & (x == float("-inf"))
        ref_nf = ref_nf & ~both_ninf
        sol_nf = sol_nf & ~both_ninf
    if bool(ref_nf.any().item() or sol_nf.any().item()):
        return False, float("inf"), "non-finite values (NaN or Inf)"
    ref_norm = float(torch.linalg.vector_norm(y.reshape(-1)).item())
    sol_norm = float(torch.linalg.vector_norm(x.reshape(-1)).item())
    if ref_norm > 0.0 and sol_norm == 0.0:
        return False, ref_norm, "degenerate all-zeros output for non-zero reference"
    if allow_neg_inf:
        mask = ~((y == float("-inf")) & (x == float("-inf")))
        x = x[mask]
        y = y[mask]
    if x.numel() == 0:
        return True, 0.0, "ok"
    max_atol = float(tolerance.get("max_atol", 1e-2))
    max_rtol = float(tolerance.get("max_rtol", 1e-2))
    req_ratio = float(tolerance.get("required_match_ratio", tolerance.get("required_matched_ratio", 0.99)))
    max_cap = tolerance.get("max_error_cap")
    abs_err = torch.abs(x - y)
    max_abs = float(abs_err.max().item())
    tol_bound = max_atol + max_rtol * torch.abs(y)
    exceeds = (abs_err > tol_bound) | ~torch.isfinite(abs_err)
    matched_ratio = max(0.0, min(1.0, 1.0 - float(exceeds.sum().item()) / float(abs_err.numel())))
    if matched_ratio < req_ratio:
        return False, max_abs, f"matched_ratio={matched_ratio:.4f}"
    if max_cap is not None and max_abs > float(max_cap):
        return False, max_abs, f"max_abs_err={max_abs:.6g}"
    return True, max_abs, "ok"


def test_chunked_streaming_correctness_exact_parity_and_compact_dtypes(monkeypatch):
    """Chunked streaming comparison must match full-FP32 math bit-for-bit while keeping ref tensors compact."""
    g = _load_mod("sol_grader_test_chunked", GRADER_PATH)

    # Structural guard: child runner uses lockstep ctrl_fd and chunked streaming (never full-tensor float32 accumulation).
    assert "ctrl_fd = int(sys.argv[5])" in g._CHILD_RUNNER
    assert "G._prepare_stream_tensor" in g._CHILD_RUNNER
    assert "G._chunk_to_f32_numpy" in g._CHILD_RUNNER
    assert "stream_tensors" not in g._CHILD_RUNNER

    try:
        import torch
    except ImportError:
        return

    # Force tiny chunks (17 elements) so every test case exercises multi-chunk boundaries.
    monkeypatch.setattr(g, "_STREAM_CHUNK_ELEMS", 17)

    # Compact CPU storage must preserve compact native dtypes (<=4 bytes/elem) instead of inflating to float32.
    assert g._to_compact_cpu_tensor(torch.randn(10, dtype=torch.bfloat16)).dtype == torch.bfloat16
    assert g._to_compact_cpu_tensor(torch.randn(10, dtype=torch.float16)).dtype == torch.float16
    assert g._to_compact_cpu_tensor(torch.ones(10, dtype=torch.bool)).dtype == torch.bool
    assert g._to_compact_cpu_tensor(torch.randn(10, dtype=torch.float64)).dtype == torch.float32
    assert g._to_compact_cpu_tensor(torch.arange(10, dtype=torch.int64)).dtype == torch.float32
    if hasattr(torch, "float8_e4m3fn"):
        assert g._to_compact_cpu_tensor(torch.zeros(10, dtype=torch.float8_e4m3fn)).dtype == torch.float8_e4m3fn
    if hasattr(torch, "float4_e2m1fn_x2"):
        fp4 = torch.zeros(10, dtype=torch.uint8).view(torch.float4_e2m1fn_x2)
        assert g._to_compact_cpu_tensor(fp4).dtype == torch.uint8

    torch.manual_seed(123)
    base_bf16 = torch.randn(100, dtype=torch.bfloat16)
    slightly_off = base_bf16.clone()
    slightly_off[73] = slightly_off[73] + 5.0  # fails in 5th chunk (> 17*4)
    ninf_ref = torch.randn(60, dtype=torch.float32)
    ninf_ref[:20] = float("-inf")  # full first chunk + spillover into second chunk
    ninf_sol = ninf_ref.clone()
    ninf_sol[40] += 1e-4
    nan_sol = base_bf16.clone()
    nan_sol[55] = float("nan")
    all_ninf = torch.full((40,), float("-inf"), dtype=torch.float32)

    cases = [
        (base_bf16, base_bf16, {"max_atol": 1e-3, "max_rtol": 1e-3}),
        (slightly_off, base_bf16, {"max_atol": 1e-3, "max_rtol": 1e-3, "required_match_ratio": 0.99}),
        (slightly_off, base_bf16, {"max_atol": 1e-3, "max_rtol": 1e-3, "required_match_ratio": 0.995}),
        (slightly_off, base_bf16, {"max_atol": 1e-3, "max_rtol": 1e-3, "required_match_ratio": 0.98, "max_error_cap": 1.0}),
        (nan_sol, base_bf16, {"max_atol": 1e-2, "max_rtol": 1e-2}),
        (torch.zeros_like(base_bf16), base_bf16, {"max_atol": 1e-2, "max_rtol": 1e-2}),
        (torch.zeros(50, dtype=torch.float32), torch.zeros(50, dtype=torch.float32), {"max_atol": 1e-2, "max_rtol": 1e-2}),
        (ninf_sol, ninf_ref, {"max_atol": 1e-2, "max_rtol": 1e-2, "allow_negative_inf": True}),
        (ninf_sol, ninf_ref, {"max_atol": 1e-2, "max_rtol": 1e-2, "allow_negative_inf": False}),
        (all_ninf, all_ninf, {"max_atol": 1e-2, "max_rtol": 1e-2, "allow_negative_inf": True}),
        (torch.empty((0, 4), dtype=torch.bfloat16), torch.empty((0, 4), dtype=torch.bfloat16), {}),
        (torch.tensor(3.5, dtype=torch.float16), torch.tensor(3.5, dtype=torch.float16), {}),
        (torch.randn(3, 5), torch.randn(5, 3), {}),
    ]
    for sol_t, ref_t, tol in cases:
        got_ok, got_err, _ = g.check_sol_correctness(sol_t, ref_t, tol)
        exp_ok, exp_err, _ = _reference_full_fp32_check(sol_t, ref_t, tol)
        assert got_ok is exp_ok, f"ok mismatch for tol={tol}: got {got_ok} vs {exp_ok}"
        if exp_err == float("inf"):
            assert got_err == float("inf")
        else:
            assert got_err == pytest.approx(exp_err, rel=1e-6, abs=1e-7)


def test_lockstep_streaming_grade_end_to_end():
    """Lockstep per-workload pipe IPC grades multi-workload multi-output tasks and handles early errors cleanly."""
    g = _load_mod("sol_grader_test_e2e", GRADER_PATH)
    try:
        import torch  # noqa: F401
    except ImportError:
        return

    ref = {
        "reference_code": (
            "import torch\n"
            "def run(x):\n"
            "    return (x * 2.0).to(torch.bfloat16), (x + 1.0).to(torch.bfloat16)\n"
        ),
        "definition": {
            "name": "dual_bf16_op",
            "axes": {"n": {"type": "var"}},
            "input_order": ["x"],
            "output_order": ["y0", "y1"],
            "inputs": {"x": {"shape": ["n"], "dtype": "bfloat16"}},
            "outputs": {
                "y0": {"shape": ["n"], "dtype": "bfloat16"},
                "y1": {"shape": ["n"], "dtype": "bfloat16"},
            },
        },
        "workloads": [
            {"axes": {"n": 64}, "inputs": {"x": {"type": "random"}}, "tolerance": {"max_atol": 1e-3, "max_rtol": 1e-3}},
            {"axes": {"n": 128}, "inputs": {"x": {"type": "random"}}, "tolerance": {"max_atol": 1e-3, "max_rtol": 1e-3}},
            {"axes": {"n": 256}, "inputs": {"x": {"type": "random"}}, "tolerance": {"max_atol": 1e-3, "max_rtol": 1e-3}},
        ],
        "kernel_policy": {"entrypoint": "run", "warmup": 1, "repeats": 1, "child_timeout": 30},
    }

    # 1. Exact candidate passes across all 3 workloads.
    res_ok = g.grade(ref["reference_code"], ref, {})
    assert res_ok["passed"] is True, str(res_ok)
    assert res_ok["detail"]["cases_passed"] == 3
    assert res_ok["detail"]["max_abs_err"] == 0.0

    # 2. DPS candidate (inputs + pre-allocated outputs) passes cleanly.
    dps_cand = (
        "import torch\n"
        "def run(x, y0, y1):\n"
        "    y0.copy_((x * 2.0).to(torch.bfloat16))\n"
        "    y1.copy_((x + 1.0).to(torch.bfloat16))\n"
    )
    res_dps = g.grade(dps_cand, ref, {})
    assert res_dps["passed"] is True, str(res_dps)
    assert res_dps["detail"]["dps"] is True

    # 3. Runtime error on workload[1] (later workload) cleanly returns runtime-error via resp.json.
    late_err = (
        "import torch\n"
        "def run(x):\n"
        "    if x.numel() > 100:\n"
        "        raise ValueError('boom on wl1')\n"
        "    return (x * 2.0).to(torch.bfloat16), (x + 1.0).to(torch.bfloat16)\n"
    )
    res_late = g.grade(late_err, ref, {})
    assert res_late["passed"] is False, str(res_late)
    assert res_late["detail"]["perf_tier"] == "runtime-error"
    assert "workload[1]" in res_late["detail"]["reason"]

    # 4. Early wrong-output on workload[0] fails cleanly without hanging child.
    bad_wl0 = (
        "import torch\n"
        "def run(x):\n"
        "    return torch.zeros_like(x), torch.zeros_like(x)\n"
    )
    res_bad = g.grade(bad_wl0, ref, {})
    assert res_bad["passed"] is False, str(res_bad)
    assert res_bad["detail"]["perf_tier"] == "wrong-output"
    assert "workload[0]" in res_bad["detail"]["reason"]

    # 5. Compile error before lockstep loop cleanly returns compile-error (BrokenPipe on ctrl_w handled).
    bad_import = "import nonexistent_module_xyz_12345\ndef run(x):\n    return x, x\n"
    res_imp = g.grade(bad_import, ref, {})
    assert res_imp["passed"] is False, str(res_imp)
    assert res_imp["detail"]["perf_tier"] == "compile-error"



