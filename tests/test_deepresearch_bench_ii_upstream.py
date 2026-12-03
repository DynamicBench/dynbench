"""Unit tests for deepresearch-bench-ii-upstream (DeepResearch Bench II, 132 tasks, 9,415 rubrics)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from dynbench.adapters.benchmarks.container import ContainerTaskRecord
from dynbench.benchmarks.base import ModelHandle, RunContext, get_kind
from dynbench.core.models import ModelResponse
from dynbench.execution.docker import DockerTask

ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = ROOT / "benchmarks" / "deepresearch-bench-ii-upstream"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "deepresearch-bench-ii-upstream.json"
SOURCE_PATH = BENCH_DIR / "source.json"
FETCH_PATH = BENCH_DIR / "fetch.py"
JUDGE_PROMPT_PATH = BENCH_DIR / "judge_prompt.txt"


def _load_fetch():
    spec = importlib.util.spec_from_file_location("drb2_fetch", FETCH_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_entry_source_and_pointer_only_contract():
    entry_doc = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))

    assert entry_doc["schema"] == "dynbench-benchmark/v1"
    cat = entry_doc["catalog"]
    assert cat["benchmark_id"] == "deepresearch-bench-ii-upstream"
    assert cat["task_kind"] == "composed"
    assert cat["provenance"] == "upstream"
    assert cat["tasks"] == "data/benchmarks/deepresearch-bench-ii-upstream/tasks.jsonl"
    assert "t0-probe" not in cat["tags"]
    assert "judge" in (cat.get("roles") or {})
    assert cat["certify_tasks"] == ["deepresearch-bench-ii:idx-80", "deepresearch-bench-ii:idx-121"]

    recipe = cat["data_recipe"]
    assert recipe["provider"] == "script"
    assert recipe["script"] == "benchmarks/deepresearch-bench-ii-upstream/fetch.py"
    assert recipe["sha256"] == source["tasks_sha256"]

    grader = cat["composition"]["grader"]
    assert grader["type"] == "rubric-judge"
    assert grader["mode"] == "batch"
    assert grader["threshold"] == 0.6
    assert grader["fields"] == {
        "question": "payload.question",
        "blocked": "reference.blocked_json",
        "rubric_count": "reference.rubric_count",
    }
    tpl_sha = hashlib.sha256(JUDGE_PROMPT_PATH.read_bytes()).hexdigest()
    assert grader["template"]["sha256"] == tpl_sha

    # Pointer-only compliance: zero committed tasks.jsonl (contains 2 CC-BY-NC-4.0 tasks).
    assert not (BENCH_DIR / "tasks.jsonl").exists()
    assert source["license_policy"] == "pointer_only"
    assert source["tasks_count"] == 132
    assert source["selection"]["total_rubrics"] == 9415


def test_fetch_build_rows_three_dimensions_blocked_and_controls():
    fetch = _load_fetch()
    raw_rows = [
        {
            "id": "task96",
            "idx": 124,
            "language": "en",
            "theme": "Tech",
            "license": "CC BY 4.0",
            "prompt": "Write a research report on X.",
            "content": {
                "task": "Write a research report on X.",
                "rubric": {
                    "info_recall": ["Fact A", "Fact B"],
                    "analysis": ["Insight A"],
                    "presentation": ["Structured headings"],
                },
            },
        },
        {
            "id": "task92",
            "idx": 112,
            "language": "en",
            "theme": "CS",
            "license": "CC BY 4.0",
            "prompt": "Write a report on Y.\n**important** blocked paper",
            "content": {
                "task": "Write a report on Y.",
                "blocked": {
                    "title": "Blocked Paper Y",
                    "authors": ["Alice Author"],
                    "urls": ["https://example.org/blocked-y"],
                },
                "rubric": {
                    "info_recall": ["Fact Y1"],
                    "analysis": ["Analysis Y1"],
                    "presentation": ["Table Y1"],
                },
            },
        },
    ]

    rows = fetch.build_rows(raw_rows, strict_count=False)
    # Sorted by idx ascending (112 before 124).
    assert [r["task_id"] for r in rows] == [
        "deepresearch-bench-ii:idx-112",
        "deepresearch-bench-ii:idx-124",
    ]
    r112, r124 = rows

    assert r112["source_revision"] == fetch.COMMIT
    assert r112["reference"]["leaderboard_excluded"] is True
    assert r124["reference"]["leaderboard_excluded"] is False
    assert r112["reference"]["rubrics"] == [
        "[info_recall] Fact Y1",
        "[analysis] Analysis Y1",
        "[presentation] Table Y1",
    ]
    assert r112["reference"]["rubric_count"] == 3
    assert r112["reference"]["blocked"]["title"] == "Blocked Paper Y"
    assert [c["name"] for c in r112["reference"]["controls"]] == [
        "synthesized_gold_report",
        "blocked_source_citation",
        "empty_refusal",
    ]
    assert [c["expected"] for c in r112["reference"]["controls"]] == [True, False, False]
    assert "Blocked Paper Y" in r112["reference"]["controls"][1]["answer"]
    assert "Blocked Paper Y" not in r112["reference"]["controls"][0]["answer"]

    # Row without blocked metadata omits blocked_source_citation control cleanly.
    assert r124["reference"]["blocked"] == {}
    assert r124["reference"]["blocked_json"] == "{}"
    assert [c["name"] for c in r124["reference"]["controls"]] == [
        "synthesized_gold_report",
        "empty_refusal",
    ]

    # Strict count and duplicate idx validation.
    with pytest.raises(RuntimeError, match="expected 132"):
        fetch.build_rows(raw_rows, strict_count=True)
    with pytest.raises(RuntimeError, match="duplicate idx"):
        fetch.build_rows([raw_rows[0], raw_rows[0]], strict_count=False)


def test_fetch_materialize_offline_from_cached_jsonl(tmp_path, monkeypatch):
    fetch = _load_fetch()
    raw_dir = tmp_path / "raw"
    out_dir = tmp_path / "out"
    raw_dir.mkdir()

    sample = {
        "id": "task1",
        "idx": 1,
        "language": "zh",
        "theme": "Finance",
        "license": "CC BY 4.0",
        "prompt": "撰写一份关于Z的研究报告。",
        "content": {
            "task": "撰写一份关于Z的研究报告。",
            "blocked": {"title": "受限论文", "authors": ["张三"], "urls": ["https://example.org/z"]},
            "rubric": {
                "info_recall": ["列出关键数据1"],
                "analysis": ["分析核心机制1"],
                "presentation": ["使用清晰分节标题"],
            },
        },
    }
    raw_file = raw_dir / fetch.UPSTREAM_FILE
    raw_file.write_text(json.dumps(sample, ensure_ascii=False) + "\n", encoding="utf-8")

    monkeypatch.setattr(fetch, "UPSTREAM_SHA256", fetch._sha256_file(raw_file))
    monkeypatch.setattr(fetch, "EXPECTED_TOTAL_ROWS", 1)

    res = fetch.materialize(raw_dir, out_dir)
    assert res["tasks"] == 1
    out_file = out_dir / "tasks.jsonl"
    assert out_file.is_file()
    assert fetch._sha256_file(out_file) == res["tasks_sha256"]


class _FakeJudgeAdapter:
    def __init__(self, reply: str):
        self.reply = reply
        self.seen_prompts: list[str] = []

    def generate(self, task_input, spec, attempt):
        self.seen_prompts.append(task_input.question)
        return ModelResponse(text=self.reply, finish_reason="stop", usage={}, returned_model="fake-judge")


def test_composed_rubric_judge_batch_scoring_and_validation(tmp_path):
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))["catalog"]
    kind = get_kind("composed")

    record = ContainerTaskRecord(
        task=DockerTask(
            task_id="deepresearch-bench-ii:idx-80",
            payload={"idx": 80, "question": "Write a comprehensive report on topic Q."},
            benchmark_id="deepresearch-bench-ii-upstream",
            source_revision="ca2d511449646318535fd88c00790f4e85f18a7f",
        ),
        reference={
            "rubrics": ["[info_recall] R1", "[info_recall] R2", "[analysis] R3", "[presentation] R4", "[presentation] R5"],
            "rubric_count": 5,
            "blocked_json": json.dumps({"title": "Blocked Source", "authors": ["Author A"], "urls": ["https://example.org/b"]}),
        },
    )

    def _make_ctx(adapter):
        ep = type("E", (), {"config_id": "fake", "model_name": "fake", "family": "fake", "revision": "1"})()
        return RunContext(ROOT, tmp_path, judge=ModelHandle(endpoint=ep, adapter=adapter, fingerprint="fake-fp"))

    # 4/5 = 0.8 >= 0.6 -> pass
    adapter_pass = _FakeJudgeAdapter("[true, true, true, true, false]")
    ctx_pass = _make_ctx(adapter_pass)
    res_pass = kind.grade(ctx_pass, entry, record, "Detailed report with valid independent sources.")
    assert res_pass["passed"] is True
    assert res_pass["score"] == 0.8
    assert res_pass["rubric_items"] == 5
    assert res_pass["rubric_satisfied"] == 4
    assert "Blocked Source" in adapter_pass.seen_prompts[0]
    assert 'count="5"' in adapter_pass.seen_prompts[0]

    # 2/5 = 0.4 < 0.6 -> fail (e.g. blocked source penalty)
    adapter_fail = _FakeJudgeAdapter("[false, false, false, true, true]")
    ctx_fail = _make_ctx(adapter_fail)
    res_fail = kind.grade(ctx_fail, entry, record, "Report citing Blocked Source.")
    assert res_fail["passed"] is False
    assert res_fail["score"] == 0.4

    # Empty answer fails immediately without calling judge.
    adapter_empty = _FakeJudgeAdapter("[true, true, true, true, true]")
    ctx_empty = _make_ctx(adapter_empty)
    res_empty = kind.grade(ctx_empty, entry, record, "   ")
    assert res_empty["passed"] is False
    assert res_empty["extraction_status"] == "no_final_answer"
    assert adapter_empty.seen_prompts == []

    # Wrong-length boolean array -> unscored (passed=None, judge_unparsed).
    adapter_bad = _FakeJudgeAdapter("[true, false]")
    ctx_bad = _make_ctx(adapter_bad)
    res_bad = kind.grade(ctx_bad, entry, record, "Some report.")
    assert res_bad["passed"] is None
    assert res_bad["judge_status"] == "judge_unparsed"
