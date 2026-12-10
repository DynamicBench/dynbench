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


