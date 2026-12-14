"""Offline unit tests for mmsi-bench-upstream and mmau-mini-upstream (zero raw payloads committed)."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from dynbench.adapters.models.api import content_for
from dynbench.benchmarks.base import ContainerTaskRecord, RunContext, get_kind
from dynbench.benchmarks.catalog import load_catalog, select
from dynbench.compose import graders as G
from dynbench.execution.docker import DockerTask
from dynbench.setup.scan import tone_wav

ROOT = Path(__file__).resolve().parents[1]

MMSI_ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "mmsi-bench-upstream.json"
MMSI_SOURCE_PATH = ROOT / "benchmarks" / "mmsi-bench-upstream" / "source.json"
MMSI_FETCH_PATH = ROOT / "benchmarks" / "mmsi-bench-upstream" / "fetch.py"

MMAU_ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "mmau-mini-upstream.json"
MMAU_SOURCE_PATH = ROOT / "benchmarks" / "mmau-mini-upstream" / "source.json"
MMAU_FETCH_PATH = ROOT / "benchmarks" / "mmau-mini-upstream" / "fetch.py"

FAKE_JPG = b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF\x00\x01" + b"\xab" * 32
FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\xcd" * 32
FAKE_MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x0f" + b"\xff\xfb\x90\x64" + b"\x00" * 64


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_synthetic_mmsi_parquet(path: Path, records: list[dict]) -> str:
    schema = pa.schema(
        [
            ("id", pa.int64()),
            ("images", pa.list_(pa.binary())),
            ("question_type", pa.string()),
            ("question", pa.string()),
            ("answer", pa.string()),
            ("thought", pa.string()),
            ("mean_normed_duration_seconds", pa.float64()),
            ("difficulty", pa.string()),
        ]
    )
    table = pa.Table.from_pylist(records, schema=schema)
    pq.write_table(table, path)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_synthetic_mmau_parquet(path: Path, records: list[dict]) -> str:
    table = pa.table(
        {
            "context": [{"bytes": r["audio"], "path": r.get("path")} for r in records],
            "instruction": [r["instruction"] for r in records],
            "choices": [r["choices"] for r in records],
            "answer": [r["answer"] for r in records],
            "other_attributes": [json.dumps(r["attrs"]) for r in records],
        }
    )
    pq.write_table(table, path, row_group_size=2)
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _FakeAdapter:
    def __init__(self, reply: str):
        self.reply = reply
        self.seen: list[list[dict]] = []

    def chat(self, messages, spec, tools=None):
        from dynbench.core.models import ModelResponse

        self.seen.append(messages)
        return ModelResponse(self.reply, "fake-multimodal", {"input_tokens": 16, "output_tokens": 4}, "stop")


def _fake_model(reply: str):
    adapter = _FakeAdapter(reply)
    model = SimpleNamespace(
        endpoint=SimpleNamespace(
            config_id="fake-multimodal",
            model_name="fake-multimodal",
            family="test",
            revision="1",
            protocol="openai_compatible",
            reasoning_effort=None,
        ),
        adapter=adapter,
        fingerprint="fp-test",
    )
    return model, adapter


# ------------------------------------------------------------------ contracts


def test_mmsi_entry_and_source_contract():
    entry_doc = json.loads(MMSI_ENTRY_PATH.read_text(encoding="utf-8"))
    source_doc = json.loads(MMSI_SOURCE_PATH.read_text(encoding="utf-8"))
    cat = entry_doc["catalog"]

    assert cat["benchmark_id"] == "mmsi-bench-upstream"
    assert cat["task_kind"] == "composed"
    assert cat["provenance"] == "upstream"
    assert cat["tasks"] == "data/benchmarks/mmsi-bench-upstream/tasks.jsonl"
    assert not (ROOT / "benchmarks" / "mmsi-bench-upstream" / "tasks.jsonl").exists()
    assert cat["data_recipe"]["provider"] == "script"
    assert cat["data_recipe"]["script"] == "benchmarks/mmsi-bench-upstream/fetch.py"
    assert cat["data_recipe"]["sha256"] == source_doc["tasks_sha256"]
    assert source_doc["tasks_count"] == 1000
    assert source_doc["dropped_rows"] == 0
    assert source_doc["pointer_only"] is True
    assert source_doc["license"] == "CC-BY-4.0"
    assert entry_doc["upstream"]["license"] == "CC-BY-4.0"
    assert entry_doc["upstream"]["adapter"] == "pinned-slice"
    assert "t0-probe" not in cat["tags"]
    assert cat["requires"]["model"] == ["text", "image"]
    assert len(cat["certify_tasks"]) == 2
    assert "roles" not in cat

    comp = cat["composition"]
    assert comp["assets"]["dataset"]["columns"] == ["images"]
    assert "row_groups" not in comp["assets"]["dataset"]
    assert comp["interaction"]["type"] == "single"
    assert comp["answer"]["extract"] == "last-line"
    assert comp["grader"]["type"] == "choice"

    catalog = load_catalog(ROOT)
    assert len(select(catalog, ["mmsi-bench-upstream"])) == 1


def test_mmau_mini_entry_and_source_contract():
    entry_doc = json.loads(MMAU_ENTRY_PATH.read_text(encoding="utf-8"))
    source_doc = json.loads(MMAU_SOURCE_PATH.read_text(encoding="utf-8"))
    cat = entry_doc["catalog"]

    assert cat["benchmark_id"] == "mmau-mini-upstream"
    assert cat["task_kind"] == "composed"
    assert cat["provenance"] == "upstream"
    assert cat["tasks"] == "data/benchmarks/mmau-mini-upstream/tasks.jsonl"
    assert not (ROOT / "benchmarks" / "mmau-mini-upstream" / "tasks.jsonl").exists()
    assert cat["data_recipe"]["provider"] == "script"
    assert cat["data_recipe"]["script"] == "benchmarks/mmau-mini-upstream/fetch.py"
    assert cat["data_recipe"]["sha256"] == source_doc["tasks_sha256"]
    assert source_doc["tasks_count"] == 1000
    assert source_doc["dropped_rows"] == 0
    assert source_doc["by_task"] == {"music": 334, "sound": 333, "speech": 333}
    assert source_doc["pointer_only"] is True
    assert source_doc["license"] == "CC-BY-NC-4.0"
    assert entry_doc["upstream"]["license"] == "CC-BY-NC-4.0"
    assert entry_doc["upstream"]["adapter"] == "pinned-slice"
    assert "t0-probe" not in cat["tags"]
    assert cat["requires"]["model"] == ["text", "audio"]
    assert len(cat["certify_tasks"]) == 2
    assert "roles" not in cat

    comp = cat["composition"]
    assert comp["assets"]["dataset"]["columns"] == ["context"]
    assert comp["inputs"]["audio"][0]["sha256"] == "payload.audio_sha256"
    assert comp["interaction"]["type"] == "single"
    assert comp["answer"]["extract"] == "last-line"
    assert comp["grader"]["type"] == "choice"

    catalog = load_catalog(ROOT)
    assert len(select(catalog, ["mmau-mini-upstream"])) == 1


# ------------------------------------------------------------------ security


@pytest.mark.parametrize(
    "mod_name,fetch_path,sample_url",
    [
        (
            "mmsi_fetch_sec",
            MMSI_FETCH_PATH,
            "https://huggingface.co/datasets/RunsenXu/MMSI-Bench/resolve/rev/MMSI_Bench.parquet",
        ),
        (
            "mmau_fetch_sec",
            MMAU_FETCH_PATH,
            "https://huggingface.co/datasets/gamma-lab-umd/MMAU-test-mini/resolve/rev/test_mini.parquet",
        ),
    ],
)
def test_no_downgrade_redirect_security(mod_name: str, fetch_path: Path, sample_url: str):
    mod = _load_module(mod_name, fetch_path)
    handler = mod._NoDowngradeRedirect()
    req = urllib.request.Request(sample_url, headers={"Authorization": "Bearer hf_secret_token"})

    with pytest.raises(RuntimeError, match="downgrade"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://cdn.example.com/file.parquet")

    http_req = urllib.request.Request("http://example.com/start")
    with pytest.raises(RuntimeError, match="unsupported scheme"):
        handler.redirect_request(http_req, None, 302, "Found", {}, "ftp://cdn.example.com/file.parquet")

    nxt = handler.redirect_request(req, None, 302, "Found", {}, "https://cdn-lfs.hf.co/blob/abc")
    assert nxt is not None
    assert nxt.get_header("Authorization") is None


# ------------------------------------------------------------------ MMSI-Bench hydration & end-to-end


def test_mmsi_fetch_materialize_end_to_end_and_zero_leak(tmp_path: Path):
    mod = _load_module("mmsi_fetch_e2e", MMSI_FETCH_PATH)
    sample = [
        {
            "id": 0,
            "images": [FAKE_JPG, FAKE_PNG],
            "question_type": "Motion (Cam.)",
            "question": "Synthetic camera motion test?\nOptions: A: Left, B: Right, C: Forward, D: Back",
            "answer": "C",
            "thought": "SECRET GROUND TRUTH THOUGHT MUST NEVER LEAK INTO PAYLOAD",
            "mean_normed_duration_seconds": 0.1,
            "difficulty": "medium",
        },
        {
            "id": 13,
            "images": [FAKE_JPG, FAKE_PNG, FAKE_JPG, FAKE_PNG],
            "question_type": "MSR",
            "question": "Synthetic 4-image spatial test?\nOptions: A: North, B: South, C: East, D: West",
            "answer": "D",
            "thought": "ANOTHER SECRET REASONING TRACE",
            "mean_normed_duration_seconds": 0.4,
            "difficulty": "hard",
        },
    ]
    pq_path = tmp_path / "MMSI_Bench.parquet"
    pq_sha = _write_synthetic_mmsi_parquet(pq_path, sample)

    # Full build without limit enforces official 1,000-row count
    with pytest.raises(ValueError, match="expected 1000 MMSI-Bench rows"):
        mod.build_rows(pq_path)

    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"
    s1 = mod.materialize(pq_path, out1, limit=2)
    s2 = mod.materialize(pq_path, out2, limit=2)
    assert s1["tasks_sha256"] == s2["tasks_sha256"]
    assert s1["rows"] == 2
    assert s1["total_images"] == 6

    rows = [json.loads(line) for line in (out1 / "tasks.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["task_id"] for r in rows] == ["mmsi-bench:0", "mmsi-bench:13"]
    for r in rows:
        assert "thought" not in r["payload"]
        assert "answer" not in r["payload"]
        assert "reference" not in r["payload"]
        assert "SECRET" not in json.dumps(r["payload"])

    # Rejects invalid answer letter and empty image bytes
    bad_ans = tmp_path / "bad_ans.parquet"
    _write_synthetic_mmsi_parquet(bad_ans, [{**sample[0], "answer": "Z"}])
    with pytest.raises(ValueError, match="unexpected answer"):
        mod.build_rows(bad_ans, limit=1)

    bad_img = tmp_path / "bad_img.parquet"
    _write_synthetic_mmsi_parquet(bad_img, [{**sample[0], "images": [b"NOT_AN_IMAGE"]}])
    with pytest.raises(ValueError, match="unexpected image magic bytes"):
        mod.build_rows(bad_img, limit=1)

    # End-to-end Composed multi-image rendering + grading + controls
    entry_cfg = json.loads(MMSI_ENTRY_PATH.read_text(encoding="utf-8"))["catalog"]
    entry_cfg["composition"]["assets"]["dataset"] = {
        "source": f"file:{pq_path.name}",
        "sha256": pq_sha,
        "columns": ["images"],
    }
    kind = get_kind("composed")
    ctx = RunContext(tmp_path, tmp_path / "state")
    ctx.state_dir.mkdir()

    rec1 = ContainerTaskRecord(
        task=DockerTask(
            task_id=rows[1]["task_id"],
            benchmark_id="mmsi-bench-upstream",
            source_revision=mod.HF_REVISION,
            payload=rows[1]["payload"],
        ),
        reference=rows[1]["reference"],
    )
    model, adapter = _fake_model("Step-by-step spatial reasoning...\nD")
    res = kind.run_task(ctx, entry_cfg, rec1, model)
    assert res["passed"] is True
    assert len(res["input_image_sha256"]) == 4
    content = adapter.seen[0][0]["content"]
    assert [p["type"] for p in content] == ["text", "image_url", "image_url", "image_url", "image_url"]
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert content[2]["image_url"]["url"].startswith("data:image/png;base64,")

    ctrls = kind.controls(ctx, entry_cfg, [rec1])
    assert len(ctrls) == 8
    assert all(c["ok"] for c in ctrls), ctrls


# ------------------------------------------------------------------ MMAU test-mini hydration & end-to-end


def test_mmau_mini_fetch_materialize_end_to_end_and_zero_leak(tmp_path: Path):
    mod = _load_module("mmau_fetch_e2e", MMAU_FETCH_PATH)
    wav0 = tone_wav(440.0, 0.05, 16000)
    wav2 = tone_wav(660.0, 0.05, 16000)
    sample = [
        {
            "audio": wav0,
            "instruction": "Synthetic sound clip: identify the acoustic source.",
            "choices": ["(A) Siren", "(B) Bell", "(C) Dog", "(D) Wind"],
            "answer": "(D) Wind",
            "attrs": {
                "id": "synth-uuid-sound-0",
                "dataset": "AudioSet",
                "task": "sound",
                "split": "test-mini",
                "category": "Reasoning",
                "sub-category": "Acoustic Source Inference",
                "difficulty": "medium",
            },
        },
        {
            "audio": FAKE_MP3,
            "instruction": "Synthetic music clip: identify the instrumentation.",
            "choices": ["(A) Solo piano", "(B) Full orchestra"],
            "answer": "(A) Solo piano",
            "attrs": {
                "id": "synth-uuid-music-1",
                "dataset": "MusicCaps",
                "task": "music",
                "split": "test-mini",
                "category": "Reasoning",
                "sub-category": "Instrumentation",
                "difficulty": "hard",
            },
        },
        {
            "audio": wav2,
            "instruction": "Synthetic speech clip: identify the speaker emotion.",
            "choices": ["(A) Happy", "(B) Sad", "(C) Neutral", "(D) Angry", "(E) Surprised"],
            "answer": "(B) Sad",
            "attrs": {
                "id": "synth-uuid-speech-2",
                "dataset": "IEMOCAP",
                "task": "speech",
                "split": "test-mini",
                "category": "Reasoning",
                "sub-category": "Emotion",
                "difficulty": "easy",
            },
        },
    ]
    pq_path = tmp_path / "test_mini.parquet"
    pq_sha = _write_synthetic_mmau_parquet(pq_path, sample)

    # Full build without limit enforces official 1,000-row count
    with pytest.raises(ValueError, match="expected 1000 MMAU test-mini rows"):
        mod.build_rows(pq_path)

    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"
    s1 = mod.materialize(pq_path, out1, limit=3)
    s2 = mod.materialize(pq_path, out2, limit=3)
    assert s1["tasks_sha256"] == s2["tasks_sha256"]
    assert s1["rows"] == 3
    assert s1["by_task"] == {"music": 1, "sound": 1, "speech": 1}
    assert s1["by_audio_format"] == {"mp3": 1, "wav": 2}

    rows = [json.loads(line) for line in (out1 / "tasks.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["task_id"] for r in rows] == [
        "mmau-mini:synth-uuid-sound-0",
        "mmau-mini:synth-uuid-music-1",
        "mmau-mini:synth-uuid-speech-2",
    ]
    assert (rows[2]["payload"]["row"], rows[2]["payload"]["row_group"], rows[2]["payload"]["row_in_rg"]) == (2, 1, 0)
    for r in rows:
        assert "answer" not in r["payload"]
        assert "reference" not in r["payload"]

    # Rejects invalid audio header, invalid domain, and misaligned answer
    bad_audio = tmp_path / "bad_audio.parquet"
    _write_synthetic_mmau_parquet(bad_audio, [{**sample[0], "audio": b"NOT_AUDIO_BYTES"}])
    with pytest.raises(ValueError, match="unsupported audio header"):
        mod.build_rows(bad_audio, limit=1)

    bad_domain = tmp_path / "bad_domain.parquet"
    _write_synthetic_mmau_parquet(bad_domain, [{**sample[0], "attrs": {**sample[0]["attrs"], "task": "video"}}])
    with pytest.raises(ValueError, match="unexpected task domain"):
        mod.build_rows(bad_domain, limit=1)

    bad_align = tmp_path / "bad_align.parquet"
    _write_synthetic_mmau_parquet(bad_align, [{**sample[0], "answer": "(D) Wrong Text"}])
    with pytest.raises(ValueError, match="not aligned with choices"):
        mod.build_rows(bad_align, limit=1)

    # End-to-end Composed audio loading (WAV + MP3), sha256 verification, data URI formatting, and controls
    entry_cfg = json.loads(MMAU_ENTRY_PATH.read_text(encoding="utf-8"))["catalog"]
    entry_cfg["composition"]["assets"]["dataset"] = {
        "source": f"file:{pq_path.name}",
        "sha256": pq_sha,
        "columns": ["context"],
    }
    kind = get_kind("composed")
    ctx = RunContext(tmp_path, tmp_path / "state")
    ctx.state_dir.mkdir()

    # Check WAV task (row 0, answer D)
    rec0 = ContainerTaskRecord(
        task=DockerTask(
            task_id=rows[0]["task_id"],
            benchmark_id="mmau-mini-upstream",
            source_revision=mod.HF_REVISION,
            payload=rows[0]["payload"],
        ),
        reference=rows[0]["reference"],
    )
    model0, adapter0 = _fake_model("Listening closely...\nD")
    res0 = kind.run_task(ctx, entry_cfg, rec0, model0)
    assert res0["passed"] is True
    assert res0["input_audio_sha256"] == [hashlib.sha256(wav0).hexdigest()]
    c0 = adapter0.seen[0][0]["content"]
    assert [p["type"] for p in c0] == ["text", "input_audio"]
    assert c0[1]["input_audio"]["format"] == "wav"
    assert base64.b64decode(c0[1]["input_audio"]["data"]) == wav0
    wired0 = content_for("openai_compatible", c0, audio_data_uri=True)
    assert wired0[1]["input_audio"]["data"].startswith("data:audio/wav;base64,")

    # Check MP3 task (row 1, answer A)
    rec1 = ContainerTaskRecord(
        task=DockerTask(
            task_id=rows[1]["task_id"],
            benchmark_id="mmau-mini-upstream",
            source_revision=mod.HF_REVISION,
            payload=rows[1]["payload"],
        ),
        reference=rows[1]["reference"],
    )
    model1, adapter1 = _fake_model("FINAL: (A)")
    res1 = kind.run_task(ctx, entry_cfg, rec1, model1)
    assert res1["passed"] is True
    assert res1["input_audio_sha256"] == [hashlib.sha256(FAKE_MP3).hexdigest()]
    c1 = adapter1.seen[0][0]["content"]
    assert c1[1]["input_audio"]["format"] == "mp3"
    assert base64.b64decode(c1[1]["input_audio"]["data"]) == FAKE_MP3
    wired1 = content_for("openai_compatible", c1, audio_data_uri=True)
    assert wired1[1]["input_audio"]["data"].startswith("data:audio/mpeg;base64,")

    ctrls = kind.controls(ctx, entry_cfg, [rec0, rec1])
    assert len(ctrls) == 16
    assert all(c["ok"] for c in ctrls), ctrls


# ------------------------------------------------------------------ grader hardening


def test_choice_grader_controls_and_leak_guards():
    grader = G.GRADERS["choice"].grade
    ref = {"answer": "C"}
    assert grader("C", ref, {}, {})["passed"] is True
    assert grader("(C)", ref, {}, {})["passed"] is True
    assert grader("FINAL: C", ref, {}, {})["passed"] is True
    assert grader("B", ref, {}, {})["passed"] is False
    assert grader("A or C", ref, {}, {})["passed"] is False
    assert grader("(A), (B), (C), (D)", ref, {}, {})["passed"] is False
    assert grader("???", ref, {}, {})["passed"] is False
    assert grader("", ref, {}, {})["passed"] is False
    assert grader("C " + "x" * 2500, ref, {}, {})["passed"] is False
    assert grader(None, ref, {}, {})["passed"] is False
