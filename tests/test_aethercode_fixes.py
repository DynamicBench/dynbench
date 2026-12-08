"""Unit tests for AetherCode PyArrow streaming, large-shard memory scaling, float comparators, and manifest filtering."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_aethercode_grader():
    spec = importlib.util.spec_from_file_location(
        "aethercode_grader_mod",
        ROOT / "benchmarks" / "aethercode-upstream" / "grader" / "aethercode_grader.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_aethercode_same_text_float_and_absfloat():
    mod = _load_aethercode_grader()
    assert mod._same_text("24.0000001", "24.0", "float:1e-6") is True
    assert mod._same_text("24.01", "24.0", "float:1e-6") is False
    assert mod._same_text("impossible", "impossible", "float:1e-6") is True
    assert mod._same_text("possible", "impossible", "float:1e-6") is False
    assert mod._same_text("300.00000000000006", "300.0", "float:1e-4") is True
    # absfloat checks strict absolute tolerance even when |y| >> 1
    assert mod._same_text("1000.0005", "1000.0", "absfloat:1e-3") is True
    assert mod._same_text("1000.002", "1000.0", "absfloat:1e-3") is False
    assert mod._same_text("1000.002", "1000.0", "float:1e-3") is True
    # IEEE-754 NaN / Inf must never pass float or absfloat checks
    for bad in ("nan", "NaN", "-nan", "inf", "-inf", "Infinity"):
        assert mod._same_text(bad, "24.0", "float:1e-6") is False
        assert mod._same_text(bad, "24.0", "absfloat:1e-3") is False
        assert mod._same_text("24.0", bad, "float:1e-6") is False


def test_parquet_row_and_rows_streaming(tmp_path: Path):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    from dynbench.compose import assets as asset_store

    pq_path = tmp_path / "sample.parquet"
    try:
        t1 = pa.Table.from_arrays(
            [pa.array([1, 2], type=pa.int64()), pa.array(["alpha", "beta"], type=pa.string())],
            names=["id", "text"],
        )
        t2 = pa.Table.from_arrays(
            [pa.array([3, 4], type=pa.int64()), pa.array(["gamma", "delta"], type=pa.string())],
            names=["id", "text"],
        )
    except ValueError as exc:
        if "binary incompatibility" in str(exc):
            pytest.skip(f"host pyarrow/pandas ABI mismatch: {exc}")
        raise
    with pq.ParquetWriter(pq_path, t1.schema) as writer:
        writer.write_table(t1)
        writer.write_table(t2)

    spec = {"source": str(pq_path), "columns": ["id", "text"]}
    assert asset_store.is_parquet(spec, pq_path) is True
    all_rows = asset_store.rows(pq_path, spec)
    assert [r["id"] for r in all_rows] == [1, 2, 3, 4]
    assert asset_store.parquet_row(pq_path, spec, 0) == {"id": 1, "text": "alpha"}
    assert asset_store.parquet_row(pq_path, spec, 2) == {"id": 3, "text": "gamma"}
    assert asset_store.parquet_row(pq_path, spec, 3) == {"id": 4, "text": "delta"}
    with pytest.raises(IndexError):
        asset_store.parquet_row(pq_path, spec, 4)
    with pytest.raises(IndexError):
        asset_store.parquet_row(pq_path, spec, -1)


def test_run_program_scales_memory_and_bypasses_pool_for_large_tests():
    from dynbench.compose.runners import run_program

    captured = {"pooled": False}

    class _FakePool:
        def execute_stateless(self, *args, **kwargs):
            captured["pooled"] = True
            raise AssertionError("large tests must bypass 64 MiB /input pool")

    class _FakeRunner:
        def run(self, spec, task, run_id, state_dir):
            captured["spec"] = spec
            return types.SimpleNamespace(
                status="completed",
                exit_code=0,
                image=spec.image,
                image_id="sha256:test",
                stderr="",
                result={"passed": True, "tests_run": 1, "tests_passed": 1, "first_failure": None},
            )

    img = "dynbench/aethercode@sha256:" + "b" * 64
    ctx = types.SimpleNamespace(
        options={"container_pool": _FakePool()},
        runner=_FakeRunner(),
        state_dir=Path("/tmp"),
    )
    # 70 MiB single test triggers both pool bypass (>=32 MiB) and memory scaling (>64 MiB).
    big_in = "x" * (70 * 1024 * 1024)
    job = {"code": "", "language": {}, "tests": [{"input": big_in, "output": "1"}], "memory_mb": 1024}
    res = run_program(ctx, img, job, "aethercode:60411", "r1", 120)
    assert res["passed"] is True
    assert captured["pooled"] is False
    assert captured["spec"].memory_mb >= 1024 + 1024 + 70 * 4


def test_aethercode_manifest_exclusions_float_overrides_and_sfinae():
    tasks_path = ROOT / "benchmarks" / "aethercode-upstream" / "tasks.jsonl"
    source = json.loads((ROOT / "benchmarks" / "aethercode-upstream" / "source.json").read_text(encoding="utf-8"))
    raw = tasks_path.read_bytes()
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    ids = {int(r["task_id"].split(":")[1]) for r in rows}

    assert len(rows) == 384
    assert source["tasks_count"] == 384
    assert source["tasks_sha256"] == hashlib.sha256(raw).hexdigest()
    for excluded in (
        60283, 60284, 60285, 60286, 60287, 60288,
        60366, 60396, 60674, 60677, 60678, 60683, 60684, 60693,
        60422, 60727,
    ):
        assert excluded not in ids

    by_id = {int(r["task_id"].split(":")[1]): r for r in rows}
    expected_floats = {
        60252: "float:1e-9",
        60290: "absfloat:1e-6",
        60296: "float:1e-6",
        60477: "float:1e-9",
        60487: "absfloat:1e-3",
        60682: "float:1e-4",
        60694: "float:1e-6",
    }
    for pid, mode in expected_floats.items():
        assert by_id[pid]["reference"]["composition"]["grader"]["compare"] == mode

    dockerfile = (ROOT / "benchmarks" / "aethercode-upstream" / "grader" / "Dockerfile").read_text(encoding="utf-8")
    assert "std::enable_if" in dockerfile
    assert "long long readLong(int minv, int maxv" not in dockerfile
