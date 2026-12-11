"""Unit tests for beyond-aime-upstream (ByteDance-Seed/BeyondAIME, 100 tasks, CC0-1.0)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from dynbench.adapters.benchmarks.container import ContainerTaskRecord
from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.execution.docker import DockerTask

ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = ROOT / "benchmarks" / "beyond-aime-upstream"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "beyond-aime-upstream.json"
SOURCE_PATH = BENCH_DIR / "source.json"
FETCH_PATH = BENCH_DIR / "fetch.py"


def _load_fetch():
    spec = importlib.util.spec_from_file_location("beyond_aime_fetch", FETCH_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_entry_and_source_contract():
    entry_doc = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))

    assert entry_doc["schema"] == "dynbench-benchmark/v1"
    cat = entry_doc["catalog"]
    assert cat["benchmark_id"] == "beyond-aime-upstream"
    assert cat["task_kind"] == "composed"
    assert cat["provenance"] == "upstream"
    assert cat["tasks"] == "data/benchmarks/beyond-aime-upstream/tasks.jsonl"
    assert "roles" not in cat or "judge" not in (cat.get("roles") or {})

    recipe = cat["data_recipe"]
    assert recipe["provider"] == "script"
    assert recipe["script"] == "benchmarks/beyond-aime-upstream/fetch.py"
    assert recipe["license_policy"] == "permissive"
    assert recipe["sha256"] == source["tasks_sha256"]
    assert len(recipe["sha256"]) == 64

    comp = cat["composition"]
    assert comp["interaction"]["type"] == "single"
    assert comp["answer"]["extract"] == "boxed"
    assert comp["grader"]["type"] == "number"
    assert "\\boxed{{}}" in comp["inputs"]["template"]
    assert "{question}" in comp["inputs"]["template"]

    upstream = entry_doc["upstream"]
    assert upstream["family"] == "beyond-aime"
    assert upstream["location"] == "hf://datasets/ByteDance-Seed/BeyondAIME"
    assert upstream["observer"] == "hf-dataset"
    assert upstream["adapter"] == "pinned-slice"
    assert upstream["license"] == "CC0-1.0"

    assert source["license"] == "CC0-1.0"
    assert source["license_policy"] == "permissive"
    assert len(source["revision"]) == 40
    assert source["asset_file"] == "data/test.parquet"
    assert len(source["asset_sha256"]) == 64
    assert source["task_count"] == 100
    assert source["tasks_count"] == 100
    assert source["upstream_rows"] == 100
    assert not (BENCH_DIR / "tasks.jsonl").exists()


def test_fetch_build_rows_deterministic_and_validated():
    fetch = _load_fetch()
    sample = [
        {"problem": "Find the minimal positive integer \\(k\\).", "answer": 3},
        {"problem": "Compute \\(1000000 + 234567\\).", "answer": 1234567},
    ]

    rows = fetch.build_rows(sample, strict_counts=False)
    assert [r["task_id"] for r in rows] == [
        "beyond-aime:test-001",
        "beyond-aime:test-002",
    ]
    for idx, r in enumerate(rows):
        assert r["source_revision"] == fetch.REVISION
        assert r["payload"]["row_index"] == idx
        assert "answer" not in r["payload"]
        assert r["payload"]["question_sha256"] == hashlib.sha256(r["payload"]["question"].encode("utf-8")).hexdigest()
        assert r["reference"]["answer"] == str(sample[idx]["answer"])
        assert r["reference"]["answer_sha256"] == hashlib.sha256(str(sample[idx]["answer"]).encode("utf-8")).hexdigest()
        assert r["reference"]["split"] == "test"

    assert fetch.render_jsonl(rows) == fetch.render_jsonl(rows)
    assert len(fetch.build_rows(sample, limit=1, strict_counts=False)) == 1

    with pytest.raises(RuntimeError, match="expected 100 rows"):
        fetch.build_rows(sample, strict_counts=True)

    with pytest.raises(RuntimeError, match="duplicate problem"):
        fetch.build_rows([sample[0], sample[0]], strict_counts=False)

    with pytest.raises(RuntimeError, match="positive int"):
        fetch.build_rows([{"problem": "Bad answer", "answer": 0}], strict_counts=False)

    with pytest.raises(RuntimeError, match="positive int"):
        fetch.build_rows([{"problem": "Bool answer", "answer": True}], strict_counts=False)


def test_composed_number_grader_controls(tmp_path):
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))["catalog"]
    kind = get_kind("composed")
    ctx = RunContext(ROOT, tmp_path)

    record = ContainerTaskRecord(
        task=DockerTask(
            task_id="beyond-aime:test-100",
            benchmark_id="beyond-aime-upstream",
            source_revision="c705198ae1043810b1e1693bd879250b51a7a523",
            payload={"row_index": 99, "question": "Find the positive integer."},
        ),
        reference={"answer": "33124147", "split": "test"},
    )

    assert kind.grade(ctx, entry, record, "Work.\nTherefore the answer is $\\boxed{33124147}$.").get("passed") is True
    assert kind.grade(ctx, entry, record, "Work.\n$\\boxed{33,124,147}$").get("passed") is True
    assert kind.grade(ctx, entry, record, "Work.\n$\\boxed{33124148}$").get("passed") is False
    assert kind.grade(ctx, entry, record, "Work.\n$\\boxed{33124147 \\text{ or } 33124148}$").get("passed") is False
    assert kind.grade(ctx, entry, record, "Work.\n$\\boxed{33124147.5}$").get("passed") is False
    assert kind.grade(ctx, entry, record, "I do not know.").get("passed") is False

    controls = kind.controls(ctx, entry, [record])
    assert controls
    assert all(c["ok"] for c in controls), controls
