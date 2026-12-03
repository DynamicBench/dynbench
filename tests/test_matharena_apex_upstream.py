"""Unit tests for matharena-apex-upstream (MathArena APEX 2025 & Shortlist, 59 tasks)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from dynbench.adapters.benchmarks.container import ContainerTaskRecord
from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.execution.docker import DockerTask

ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = ROOT / "benchmarks" / "matharena-apex-upstream"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "matharena-apex-upstream.json"
SOURCE_PATH = BENCH_DIR / "source.json"
FETCH_PATH = BENCH_DIR / "fetch.py"


def _load_fetch():
    spec = importlib.util.spec_from_file_location("matharena_apex_fetch", FETCH_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_entry_and_source_contract():
    entry_doc = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))

    assert entry_doc["schema"] == "dynbench-benchmark/v1"
    cat = entry_doc["catalog"]
    assert cat["benchmark_id"] == "matharena-apex-upstream"
    assert cat["task_kind"] == "composed"
    assert cat["provenance"] == "upstream"
    assert cat["tasks"] == "data/benchmarks/matharena-apex-upstream/tasks.jsonl"
    assert "t0-probe" not in cat["tags"]
    assert "roles" not in cat or "judge" not in (cat.get("roles") or {})

    recipe = cat["data_recipe"]
    assert recipe["provider"] == "script"
    assert recipe["script"] == "benchmarks/matharena-apex-upstream/fetch.py"
    assert recipe["sha256"] == source["tasks_sha256"]
    assert len(recipe["sha256"]) == 64

    comp = cat["composition"]
    assert comp["interaction"]["type"] == "single"
    assert comp["answer"]["extract"] == "boxed"
    assert comp["grader"]["type"] == "expr"
    assert "\\boxed{{}}" in comp["inputs"]["template"]
    assert "{question}" in comp["inputs"]["template"]

    # Non-commercial CC-BY-NC-SA-4.0 pointer-only compliance: zero committed tasks.jsonl.
    assert entry_doc["upstream"]["license"] == "CC-BY-NC-SA-4.0"
    assert source["license"] == "CC-BY-NC-SA-4.0"
    assert source["license_policy"] == "pointer_only"
    assert not (BENCH_DIR / "tasks.jsonl").exists()
    assert source["tasks_count"] == 59
    assert source["task_count"] == 59
    assert len(source["datasets"]) == 2
    assert sum(d["rows"] for d in source["datasets"]) == 59


def test_fetch_build_rows_deterministic_and_validated():
    fetch = _load_fetch()
    ds_apex, ds_short = fetch.DATASETS

    tables = [
        (
            ds_apex,
            [
                {"problem_idx": 2, "problem": "Find $x$ such that $2x = 1$.", "answer": "1/2", "source": "Test A2"},
                {"problem_idx": 1, "problem": "Compute $2024 + 2025$.", "answer": "4049", "source": "Test A1"},
            ],
        ),
        (
            ds_short,
            [
                {"problem_idx": 1, "problem": "Let $n \\ge 3$. Find $n-1$.", "answer": "n-1", "source": "Test S1"},
            ],
        ),
    ]

    rows = fetch.build_rows_from_tables(tables, strict_counts=False)
    assert [r["task_id"] for r in rows] == [
        "matharena-apex:2025-1",
        "matharena-apex:2025-2",
        "matharena-apex:shortlist-1",
    ]
    for r in rows:
        assert r["source_revision"] == fetch.PRIMARY_REVISION
        assert "source" not in r["payload"]
        assert "answer" not in r["payload"]
        assert r["payload"]["question_sha256"] == hashlib.sha256(r["payload"]["question"].encode("utf-8")).hexdigest()
        assert r["reference"]["answer_sha256"] == hashlib.sha256(r["reference"]["answer"].encode("utf-8")).hexdigest()
        assert r["reference"]["dataset_repo"] in {"MathArena/apex_2025", "MathArena/apex-shortlist"}

    # Deterministic JSONL rendering and --limit support.
    assert fetch.render_jsonl(rows) == fetch.render_jsonl(rows)
    limited = fetch.build_rows_from_tables(tables, limit=2, strict_counts=False)
    assert len(limited) == 2

    # Strict row-count check rejects partial tables.
    with pytest.raises(RuntimeError, match="expected 12 rows"):
        fetch.build_rows_from_tables(tables, strict_counts=True)

    # Duplicate problem across subsets is rejected.
    dup_tables = [
        (ds_apex, [{"problem_idx": 1, "problem": "Same problem", "answer": "1", "source": "A"}]),
        (ds_short, [{"problem_idx": 1, "problem": "Same problem", "answer": "1", "source": "B"}]),
    ]
    with pytest.raises(RuntimeError, match="duplicate problem"):
        fetch.build_rows_from_tables(dup_tables, strict_counts=False)

    # Duplicate problem_idx within a subset is rejected.
    dup_idx = [
        (
            ds_apex,
            [
                {"problem_idx": 1, "problem": "Prob 1", "answer": "1", "source": "A"},
                {"problem_idx": 1, "problem": "Prob 2", "answer": "2", "source": "B"},
            ],
        ),
    ]
    with pytest.raises(RuntimeError, match="duplicate problem_idx"):
        fetch.build_rows_from_tables(dup_idx, strict_counts=False)


def test_fetch_materialize_offline_from_cached_parquet(tmp_path, monkeypatch):
    pyarrow = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")

    fetch = _load_fetch()
    raw_dir = tmp_path / "raw"
    out_dir = tmp_path / "out"
    raw_dir.mkdir()

    p1 = raw_dir / "a.parquet"
    pq.write_table(
        pyarrow.Table.from_pylist(
            [{"problem_idx": 1, "problem": "Find $1+1$.", "answer": "2", "source": "Synthetic A"}]
        ),
        p1,
    )
    p2 = raw_dir / "b.parquet"
    pq.write_table(
        pyarrow.Table.from_pylist(
            [{"problem_idx": 1, "problem": "Find $2+2$.", "answer": "4", "source": "Synthetic B"}]
        ),
        p2,
    )

    spec1 = fetch.DatasetSpec(
        subset="apex_2025",
        id_prefix="2025",
        repo="MathArena/apex_2025",
        revision="ac8a641db12cc87be39e61ea89f2e04c80c5f2e7",
        filename="data/train-00000-of-00001.parquet",
        cache_name="a.parquet",
        sha256=fetch._sha256_file(p1),
        expected_rows=1,
    )
    spec2 = fetch.DatasetSpec(
        subset="apex_shortlist",
        id_prefix="shortlist",
        repo="MathArena/apex-shortlist",
        revision="f3efdf224ef665f129ddaae37699f6098c65781b",
        filename="data/train-00000-of-00001.parquet",
        cache_name="b.parquet",
        sha256=fetch._sha256_file(p2),
        expected_rows=1,
    )
    monkeypatch.setattr(fetch, "DATASETS", (spec1, spec2))
    monkeypatch.setattr(fetch, "EXPECTED_TOTAL_ROWS", 2)

    res = fetch.materialize(raw_dir, out_dir)
    assert res["tasks"] == 2
    out_file = out_dir / "tasks.jsonl"
    assert out_file.is_file()
    assert fetch._sha256_file(out_file) == res["tasks_sha256"]
    loaded = [json.loads(line) for line in out_file.read_text(encoding="utf-8").splitlines()]
    assert [r["task_id"] for r in loaded] == ["matharena-apex:2025-1", "matharena-apex:shortlist-1"]


@pytest.mark.parametrize(
    ("gold", "reply", "expected"),
    [
        ("4049", r"Therefore the answer is $\boxed{4049}$.", True),
        ("1/2", r"Final result: $\boxed{\frac{1}{2}}$.", True),
        ("1/2", r"Final result: $\boxed{0.5}$.", True),
        (r"2 \sqrt{3}+\frac{8 \pi}{3}", r"We obtain $\boxed{\frac{8\pi}{3} + 2\sqrt{3}}$.", True),
        ("2^{20} - 1", r"Evaluating gives $\boxed{1048575}$.", True),
        ("n(n-1)/2", r"The minimum is $\boxed{\frac{n^2 - n}{2}}$.", True),
        (
            r"\frac{1}{46}\binom{2024}{990}+\frac{1}{2}",
            r"Thus $\boxed{\frac{\binom{2024}{990}}{46} + \frac{1}{2}}$.",
            True,
        ),
        (r"180 + 2023 \cdot \frac{180}{2025}", r"So $\boxed{\frac{16192}{45}}$.", True),
        ("4049", r"Therefore $\boxed{4050}$.", False),
        ("4049", r"Either $\boxed{4049 \text{ or } 4050}$.", False),
        ("4049", "The answer is 4049 without a box.", False),
        ("4049", r"$\boxed{4049\%}$", False),
    ],
)
def test_composed_prompt_and_expr_grading_parity(tmp_path, gold, reply, expected):
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))["catalog"]
    kind = get_kind("composed")
    ctx = RunContext(ROOT, tmp_path)
    record = ContainerTaskRecord(
        task=DockerTask(
            task_id="matharena-apex:2025-1",
            payload={"subset": "apex_2025", "problem_idx": 1, "question": "Compute the exact value."},
            benchmark_id="matharena-apex-upstream",
            source_revision="f3efdf224ef665f129ddaae37699f6098c65781b",
        ),
        reference={"answer": gold},
    )
    prompt, images, messages = kind.render(ctx, entry, record)
    assert prompt == "Put your final answer within \\boxed{}.\n\nCompute the exact value."
    assert images == []
    assert messages == []
    assert not kind.leaks(record, prompt)

    graded = kind.grade(ctx, entry, record, reply)
    assert graded["passed"] is expected
