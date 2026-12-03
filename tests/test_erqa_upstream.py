"""Offline unit tests for erqa-upstream (Google DeepMind ERQA, 400 embodied reasoning tasks)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from dynbench.benchmarks.base import ContainerTaskRecord, RunContext, get_kind
from dynbench.benchmarks.catalog import load_catalog, select
from dynbench.execution.docker import DockerTask

ROOT = Path(__file__).resolve().parents[1]
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "erqa-upstream.json"
SOURCE_PATH = ROOT / "benchmarks" / "erqa-upstream" / "source.json"
FETCH_PATH = ROOT / "benchmarks" / "erqa-upstream" / "fetch.py"


def _load_fetch_module():
    spec = importlib.util.spec_from_file_location("erqa_fetch", FETCH_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_sample_parquet(path: Path, rows: list[dict]) -> None:
    schema = pa.schema(
        [
            ("question_id", pa.string()),
            ("question", pa.string()),
            ("question_type", pa.string()),
            ("answer", pa.string()),
            ("visual_indices", pa.list_(pa.int32())),
            ("images", pa.list_(pa.struct([("bytes", pa.binary()), ("path", pa.string())]))),
        ]
    )
    table = pa.Table.from_pylist(rows, schema=schema)
    pq.write_table(table, path)


def test_entry_and_source_contract():
    entry_doc = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    source_doc = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
    cat = entry_doc["catalog"]

    assert cat["benchmark_id"] == "erqa-upstream"
    assert cat["task_kind"] == "composed"
    assert cat["provenance"] == "upstream"
    assert cat["tasks"] == "data/benchmarks/erqa-upstream/tasks.jsonl"
    assert cat["data_recipe"]["provider"] == "script"
    assert cat["data_recipe"]["script"] == "benchmarks/erqa-upstream/fetch.py"
    assert cat["data_recipe"]["sha256"] == source_doc["tasks_sha256"]
    assert source_doc["tasks_count"] == 400
    assert source_doc["license"] == "CC-BY-4.0"
    assert entry_doc["upstream"]["license"] == "CC-BY-4.0"
    assert "t0-probe" not in cat["tags"]
    assert cat["requires"]["model"] == ["text", "image"]
    assert len(cat["certify_tasks"]) == 2
    assert "roles" not in cat  # deterministic choice grader, 0 judge

    comp = cat["composition"]
    assert "row_groups" not in comp["assets"]["dataset"]
    assert comp["assets"]["dataset"]["columns"] == ["images"]
    assert comp["interaction"]["type"] == "single"
    assert comp["answer"]["extract"] == "last-line"
    assert comp["grader"]["type"] == "choice"

    catalog = load_catalog(ROOT)
    selected = select(catalog, ["erqa-upstream"])
    assert len(selected) == 1


def test_format_interleaved_question():
    fetch = _load_fetch_module()

    q_plain = "What happens next? Choices: A. Up. B. Down. Please answer directly with only the letter."
    # Single image with empty or zero visual_indices -> verbatim
    assert fetch.format_interleaved_question(q_plain, [], 1) == q_plain
    assert fetch.format_interleaved_question(q_plain, [0], 1) == q_plain
    # Multi-image all at index 0 -> verbatim
    assert fetch.format_interleaved_question(q_plain, [0, 0], 2) == q_plain

    # Interleaved multi-image -> exact [Image 1]..[Image 4] placement
    q_inter = "Which of the following images matches the previous image? Choices: A. First. B. Second. C. Third. D. None."
    out = fetch.format_interleaved_question(q_inter, [0, 57, 57, 57], 4)
    assert out.startswith("Images are attached in order as [Image 1]..[Image 4], referenced inline below:\n")
    assert "[Image 1]Which of the following images matches the previous image?[Image 2][Image 3][Image 4] Choices:" in out


def test_fetch_materialize_determinism_and_validation(tmp_path: Path):
    fetch = _load_fetch_module()
    fake_jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 16
    sample = [
        {
            "question_id": "ERQA_1",
            "question": "Single image Q? Choices: A. X. B. Y. C. Z. D. W. Please answer directly with only the letter.",
            "question_type": "Trajectory Reasoning",
            "answer": "A",
            "visual_indices": [0],
            "images": [{"bytes": fake_jpg, "path": "img0.jpg"}],
        },
        {
            "question_id": "ERQA_116",
            "question": "Which matches? Choices: A. First. B. Second. C. Third. D. None.",
            "question_type": "Other",
            "answer": "B",
            "visual_indices": [0, 14, 14, 14],
            "images": [{"bytes": fake_jpg, "path": f"img{i}.jpg"} for i in range(4)],
        },
    ]
    pq_path = tmp_path / "sample.parquet"
    _write_sample_parquet(pq_path, sample)

    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"
    s1 = fetch.materialize(pq_path, out1, limit=2)
    s2 = fetch.materialize(pq_path, out2, limit=2)
    assert s1["tasks_sha256"] == s2["tasks_sha256"]
    assert s1["rows"] == 2
    assert s1["single_image_rows"] == 1
    assert s1["multi_image_rows"] == 1
    assert s1["interleaved_rows"] == 1

    rows = [json.loads(l) for l in (out1 / "tasks.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows[0]["task_id"] == "erqa:ERQA_1"
    assert rows[0]["payload"]["row"] == 0
    assert rows[0]["payload"]["question"] == sample[0]["question"]
    assert rows[0]["reference"]["answer"] == "A"

    assert rows[1]["task_id"] == "erqa:ERQA_116"
    assert rows[1]["payload"]["row"] == 1
    assert rows[1]["payload"]["num_images"] == 4
    assert "[Image 1]Which matches?[Image 2][Image 3][Image 4]" in rows[1]["payload"]["question"]
    assert rows[1]["reference"]["answer"] == "B"

    # Full build without limit enforces expected 400 rows
    with pytest.raises(ValueError, match="expected 400 ERQA rows"):
        fetch.build_rows(pq_path)

    # Rejects invalid answer letter
    bad_pq = tmp_path / "bad.parquet"
    _write_sample_parquet(bad_pq, [{**sample[0], "answer": "Z"}])
    with pytest.raises(ValueError, match="unexpected answer"):
        fetch.build_rows(bad_pq, limit=1)


def test_choice_grader_controls_and_zero_leak(tmp_path: Path):
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))["catalog"]
    kind = get_kind("composed")
    ctx = RunContext(root=ROOT, state_dir=tmp_path)
    record = ContainerTaskRecord(
        task=DockerTask(
            task_id="erqa:ERQA_1",
            benchmark_id="erqa-upstream",
            source_revision="6bf393250b0981c3f6dd77eb58b6d6879038633f",
            payload={
                "row": 0,
                "question_id": "ERQA_1",
                "question_type": "Trajectory Reasoning",
                "num_images": 1,
                "visual_indices": [0],
                "question": "If the robot moves up? Choices: A. Yes. B. No. C. Maybe. D. Unclear. Please answer directly with only the letter.",
                "raw_question": "If the robot moves up? Choices: A. Yes. B. No. C. Maybe. D. Unclear. Please answer directly with only the letter.",
                "question_sha256": "0" * 64,
            },
        ),
        reference={"answer": "A", "question_type": "Trajectory Reasoning"},
    )
    assert not kind.leaks(record, record.task.payload["question"])
    assert kind.grade(ctx, entry, record, "A")["passed"] is True
    assert kind.grade(ctx, entry, record, "A.")["passed"] is True
    assert kind.grade(ctx, entry, record, "Reasoning step...\n(A)")["passed"] is True
    assert kind.grade(ctx, entry, record, "B")["passed"] is False
    assert kind.grade(ctx, entry, record, "A or B")["passed"] is False
    assert kind.grade(ctx, entry, record, "")["passed"] is False
    controls = kind.controls(ctx, entry, (record,))
    assert len(controls) == 4
    assert all(c["ok"] for c in controls)
