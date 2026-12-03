"""Offline unit tests for gaia2-upstream (Meta GAIA2 Search validation split, 160 tasks)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from dynbench.benchmarks.base import ContainerTaskRecord, RunContext, get_kind
from dynbench.benchmarks.catalog import load_catalog, select
from dynbench.compose.judges import judge
from dynbench.core.models import ModelResponse
from dynbench.execution.docker import DockerTask

ROOT = Path(__file__).resolve().parents[1]
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "gaia2-upstream.json"
SOURCE_PATH = ROOT / "benchmarks" / "gaia2-upstream" / "source.json"
ENV_PATH = ROOT / "benchmarks" / "gaia2-upstream" / "env.py"
PROMPT_PATH = ROOT / "benchmarks" / "gaia2-upstream" / "judge_prompt.txt"
FETCH_PATH = ROOT / "benchmarks" / "gaia2-upstream" / "fetch.py"


def _load_fetch_module():
    spec = importlib.util.spec_from_file_location("gaia2_fetch", FETCH_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _ScriptedJudgeAdapter:
    def __init__(self, replies: list[str]):
        self.replies = list(replies)
        self.prompts: list[str] = []

    def generate(self, task_input, spec, attempt):
        self.prompts.append(task_input.question)
        text = self.replies.pop(0)
        return ModelResponse(
            text=text,
            finish_reason="stop",
            returned_model="fake-judge",
            served_model="fake-judge",
            usage={"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100},
            http_requests=1,
            cache_hit=False,
        )


def _fake_judge_ctx(tmp_path: Path, replies: list[str]):
    adapter = _ScriptedJudgeAdapter(replies)
    handle = SimpleNamespace(
        adapter=adapter,
        endpoint=SimpleNamespace(config_id="fake-judge", model_name="fake-judge"),
        describe=lambda: {"config_id": "fake-judge", "model": "fake-judge"},
    )
    return RunContext(root=ROOT, state_dir=tmp_path, judge=handle), adapter


def _sample_scenario(question: str, answer: str, *, include_env: bool = False) -> dict:
    events = [
        {
            "event_type": "USER",
            "event_id": "Event-USER-1",
            "action": {
                "app": "AgentUserInterface",
                "function": "send_message_to_agent",
                "args": [{"name": "content", "value": question}],
            },
        },
        {
            "event_type": "AGENT",
            "event_id": "OracleEvent-AGENT-1",
            "action": {
                "app": "AgentUserInterface",
                "function": "send_message_to_user",
                "args": [{"name": "content", "value": answer}],
            },
        },
    ]
    if include_env:
        events.append({"event_type": "ENV", "event_id": "Event-ENV-1", "action": {"app": "Emails", "function": "x", "args": []}})
    return {
        "metadata": {"definition": {"scenario_id": "scenario_test_1", "start_time": 1728975600.0}},
        "apps": [{"name": "Contacts", "class_name": "ContactsApp", "app_state": {"contacts": {}}}],
        "events": events,
        "execution_trace": [{"secret": "oracle"}],
        "version": "1.0",
    }


def test_entry_and_source_contract():
    entry_doc = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    source_doc = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
    cat = entry_doc["catalog"]

    assert cat["benchmark_id"] == "gaia2-upstream"
    assert cat["task_kind"] == "composed"
    assert cat["provenance"] == "upstream"
    assert cat["tasks"] == "data/benchmarks/gaia2-upstream/tasks.jsonl"
    assert cat["data_recipe"]["provider"] == "script"
    assert cat["data_recipe"]["script"] == "benchmarks/gaia2-upstream/fetch.py"
    assert cat["data_recipe"]["sha256"] == source_doc["tasks_sha256"]
    assert source_doc["tasks_count"] == 160
    assert source_doc["license"] == "CC-BY-4.0"
    assert entry_doc["upstream"]["license"] == "CC-BY-4.0"
    assert "t0-probe" not in cat["tags"]
    assert cat["host_needs"] == ["docker"]
    assert cat["requires"]["model"] == ["text", "tools"]
    assert "judge" in cat["roles"]
    assert len(cat["certify_tasks"]) == 2

    comp = cat["composition"]
    assert comp["interaction"]["type"] == "tools"
    assert comp["interaction"]["image"]["build"] == "benchmarks/gaia2-upstream/env"
    assert comp["interaction"]["environment"]["sha256"] == hashlib.sha256(ENV_PATH.read_bytes()).hexdigest()
    assert comp["grader"]["type"] == "judge"
    assert comp["grader"]["template"]["sha256"] == hashlib.sha256(PROMPT_PATH.read_bytes()).hexdigest()
    assert comp["grader"]["verdict"] == {"format": "json", "field": "verdict", "pass": ["SUCCESS"], "fail": ["FAILURE"]}

    # Legacy 1-row stubs must be removed (pointer-only compliance)
    assert not (ROOT / "benchmarks" / "gaia2-upstream" / "tasks.jsonl").exists()
    assert not (ROOT / "benchmarks" / "gaia2-upstream" / "scenario_state.json").exists()

    catalog = load_catalog(ROOT)
    selected = select(catalog, ["gaia2-upstream"])
    assert len(selected) == 1


def test_fetch_strips_oracle_events_and_is_deterministic(tmp_path: Path):
    fetch = _load_fetch_module()
    sc = _sample_scenario("How many contacts live in Dublin?", "42")
    pq_path = tmp_path / "search.parquet"
    table = pa.Table.from_pylist(
        [
            {
                "id": "0006_hemtb6lwn3izyke84qxmwp2t1nrzoe2y",
                "scenario_id": "scenario_test_1",
                "split": "validation",
                "data": json.dumps(sc),
            }
        ]
    )
    pq.write_table(table, pq_path)

    raw1, out1, cache1 = tmp_path / "r1", tmp_path / "o1", tmp_path / "c1"
    raw2, out2, cache2 = tmp_path / "r2", tmp_path / "o2", tmp_path / "c2"
    s1 = fetch.materialize(pq_path, out1, raw_dir=raw1, asset_cache_dir=cache1, limit=1)
    s2 = fetch.materialize(pq_path, out2, raw_dir=raw2, asset_cache_dir=cache2, limit=1)
    assert s1["tasks_sha256"] == s2["tasks_sha256"]

    row = json.loads((out1 / "tasks.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["task_id"] == "gaia2-search:0006_hemtb6lwn3izyke84qxmwp2t1nrzoe2y"
    assert row["payload"]["today_date"] == "2024-10-15"
    assert row["reference"]["answer"] == "42"
    assert row["reference"]["solution_calls"][-1]["final_text"] == "42"
    assert row["reference"]["call_controls"][0]["expected"] is False

    # Verify sanitized scenario JSON contains ZERO oracle events or execution_trace
    sc_file = raw1 / "scenarios" / "0006_hemtb6lwn3izyke84qxmwp2t1nrzoe2y.json"
    sanitized = json.loads(sc_file.read_text(encoding="utf-8"))
    assert "events" not in sanitized
    assert "execution_trace" not in sanitized
    assert "42" not in sc_file.read_text(encoding="utf-8")
    sha = row["payload"]["_assets"]["scenario_state"]["sha256"]
    assert (cache1 / sha).is_file()

    # Rejects ENV events in Search scenarios
    bad_sc = _sample_scenario("Q?", "A", include_env=True)
    with pytest.raises(ValueError, match="unexpected ENV events"):
        fetch.extract_qa(bad_sc, "bad_row")


def test_judge_prompt_and_zero_leak(tmp_path: Path):
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))["catalog"]
    kind = get_kind("composed")
    template = PROMPT_PATH.read_text(encoding="utf-8")
    options = {
        "fields": {"question": "payload.question", "today_date": "payload.today_date", "target": "reference.answer"},
        "verdict": {"format": "json", "field": "verdict", "pass": ["SUCCESS"], "fail": ["FAILURE"]},
    }
    payload = {"question": "What is the square footage?", "today_date": "2024-10-15"}
    reference = {"answer": "2700 sqft"}

    ctx_ok, adapter_ok = _fake_judge_ctx(tmp_path, ['{"reasoning": "Exact match.", "verdict": "SUCCESS"}'])
    res_ok = judge("The property is 2700 sqft.", reference, payload, options, ctx_ok, "gaia2-search:test", template)
    assert res_ok["passed"] is True
    assert "2700 sqft" in adapter_ok.prompts[0]

    ctx_bad, _ = _fake_judge_ctx(tmp_path, ['{"reasoning": "Wrong number.", "verdict": "FAILURE"}'])
    res_bad = judge("1200 sqft", reference, payload, options, ctx_bad, "gaia2-search:test", template)
    assert res_bad["passed"] is False

    record = ContainerTaskRecord(
        task=DockerTask(
            task_id="gaia2-search:test",
            benchmark_id="gaia2-upstream",
            source_revision="78ea3bdbdeec2bdcd6afa5420915d8a22f23ed99",
            payload={
                "id": "test",
                "scenario_id": "scenario_test_1",
                "current_time": "Tuesday, 2024-10-15 07:00:00 UTC",
                "today_date": "2024-10-15",
                "question": "Find the phone number of the oldest email sender.",
            },
        ),
        reference={"answer": "+5541988881234, 5 conversations."},
    )
    text, _, _ = kind.render(RunContext(root=ROOT, state_dir=tmp_path), entry, record)
    assert "+5541988881234" not in text
    assert not kind.leaks(record, text)
