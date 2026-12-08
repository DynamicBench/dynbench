"""Synthetic unit tests for audiobench-upstream (zero real upstream rows or audio committed)."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import tempfile
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.compose import graders as G
from dynbench.setup.scan import tone_wav

ROOT = Path(__file__).resolve().parents[1]
FETCH_PATH = ROOT / "benchmarks" / "audiobench-upstream" / "fetch.py"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "audiobench-upstream.json"


def _load_fetch():
    spec = importlib.util.spec_from_file_location("audiobench_upstream_fetch", FETCH_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _write_synthetic_parquet(path: Path, records: list[dict]) -> str:
    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pa.table({
        "context": [{"bytes": r["wav"], "path": None} for r in records],
        "instruction": [r["instruction"] for r in records],
        "choices": [r["choices"] for r in records],
        "answer": [r["answer"] for r in records],
    })
    pq.write_table(table, path, row_group_size=2)
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestAudiobenchUpstream(unittest.TestCase):
    def test_entry_contract_and_no_t0_probe(self):
        entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
        cat = entry["catalog"]
        self.assertEqual(cat["benchmark_id"], "audiobench-upstream")
        self.assertEqual(cat["task_kind"], "composed")
        self.assertEqual(cat["tasks"], "data/benchmarks/audiobench-upstream/tasks.jsonl")
        self.assertNotIn("t0-probe", cat.get("tags", []))
        self.assertEqual(cat["requires"]["model"], ["text", "audio"])
        self.assertEqual(cat["composition"]["grader"]["type"], "choice")
        self.assertFalse((ROOT / "benchmarks" / "audiobench-upstream" / "tasks.jsonl").exists())

    def test_no_downgrade_redirect_security(self):
        mod = _load_fetch()
        handler = mod._NoDowngradeRedirect()
        req = urllib.request.Request(
            "https://huggingface.co/datasets/AudioLLMs/dream_tts_mcq_test/resolve/rev/a.parquet",
            headers={"Authorization": "Bearer hf_secret"},
        )
        with self.assertRaisesRegex(RuntimeError, "downgrade"):
            handler.redirect_request(req, None, 302, "Found", {}, "http://cdn.example.com/file")
        nxt = handler.redirect_request(req, None, 302, "Found", {}, "https://cdn-lfs.hf.co/blob/123")
        self.assertIsNotNone(nxt)
        self.assertIsNone(nxt.get_header("Authorization"))

    def test_build_rows_zero_leak_and_end_to_end_composed_audio(self):
        mod = _load_fetch()
        wav0 = tone_wav(440.0, 0.05, 16000)
        wav1 = tone_wav(880.0, 0.05, 16000)
        wav2 = tone_wav(660.0, 0.05, 16000)
        synth_records = [
            {
                "wav": wav0,
                "instruction": "What pitch plays in synthetic clip 0?",
                "choices": "(A) Low\n(B) Medium\n(C) High",
                "answer": "(C) High",
            },
            {
                "wav": wav1,
                "instruction": "Which synthetic option matches clip 1?",
                "choices": "(A) Alpha\n(B) Beta\n(C) Gamma",
                "answer": "(B) Beta",
            },
            {
                "wav": wav2,
                "instruction": "Which synthetic option matches clip 2?",
                "choices": "(A) One\n(B) Two\n(C) Three",
                "answer": "(A) One",
            },
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pq_path = tdir / "test-00000-of-00005.parquet"
            pq_sha = _write_synthetic_parquet(pq_path, synth_records)
            spec = {
                "index": 0,
                "relpath": "data/test-00000-of-00005.parquet",
                "filename": "test-00000-of-00005.parquet",
                "sha256": pq_sha,
                "expected_rows": 3,
            }
            rows = mod.build_rows([(spec, pq_path)], check_expected_counts=False)
            self.assertEqual(len(rows), 3)
            self.assertEqual([r["task_id"] for r in rows], ["audiobench:dream-0000", "audiobench:dream-0001", "audiobench:dream-0002"])
            # Row 2 lands in row_group 1, row_in_rg 0 (row_group_size=2)
            self.assertEqual((rows[2]["payload"]["row_group"], rows[2]["payload"]["row_in_rg"]), (1, 0))
            self.assertEqual(rows[0]["reference"]["answer"], "C")
            self.assertEqual(rows[1]["reference"]["answer"], "B")
            self.assertEqual(rows[2]["reference"]["answer"], "A")

            # Strict zero-leak check: no answer field in payload
            for r in rows:
                self.assertNotIn("answer", r["payload"])
                self.assertNotIn("reference", r["payload"])

            # Verify Composed end-to-end audio loading + sha256 verification + deterministic grading
            entry_cfg = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))["catalog"]
            # Rewrite per-task asset source to local file for offline synthetic execution
            for r in rows:
                r["payload"]["_assets"]["shard"]["source"] = f"file:{pq_path.name}"
            kind = get_kind("composed")
            ctx = RunContext(tdir, tdir / "state")
            ctx.state_dir.mkdir()

            class FakeAdapter:
                def __init__(self, reply: str):
                    self.reply = reply
                    self.seen = []

                def chat(self, messages, spec, tools=None):
                    self.seen.append(messages)
                    from dynbench.core.models import ModelResponse
                    return ModelResponse(self.reply, "fake-audio", {"input_tokens": 10, "output_tokens": 3}, "stop")

            rec0 = SimpleNamespace(
                task=SimpleNamespace(task_id=rows[0]["task_id"], benchmark_id="audiobench-upstream",
                                     source_revision="rev", payload=rows[0]["payload"]),
                reference=rows[0]["reference"],
            )
            adapter = FakeAdapter("Based on the audio.\nFINAL: C")
            model = SimpleNamespace(
                endpoint=SimpleNamespace(config_id="fake-audio", model_name="fake-audio", family="t", revision="1",
                                         protocol="openai_compatible", reasoning_effort=None),
                adapter=adapter,
                fingerprint="fp",
            )
            res = kind.run_task(ctx, entry_cfg, rec0, model)
            self.assertIs(res["passed"], True)
            self.assertEqual(res["input_audio_sha256"], [hashlib.sha256(wav0).hexdigest()])
            content = adapter.seen[0][0]["content"]
            self.assertEqual([p["type"] for p in content], ["text", "input_audio"])
            self.assertEqual(content[1]["input_audio"]["format"], "wav")
            self.assertEqual(base64.b64decode(content[1]["input_audio"]["data"]), wav0)

            # Verify controls pass (gold, gold_parens, wrong, hedged, hedged_multi, malformed, overlong, empty)
            ctrl_rows = kind.controls(ctx, entry_cfg, [rec0])
            self.assertGreaterEqual(len(ctrl_rows), 8)
            self.assertTrue(all(c["ok"] for c in ctrl_rows), ctrl_rows)

    def test_choice_grader_hardening_against_malformed_and_overlong(self):
        grader = G.GRADERS["choice"].grade
        ref = {"answer": "C"}
        self.assertIs(grader("C", ref, {}, {})["passed"], True)
        self.assertIs(grader("(C)", ref, {}, {})["passed"], True)
        self.assertIs(grader("B", ref, {}, {})["passed"], False)
        self.assertIs(grader("C or B", ref, {}, {})["passed"], False)
        self.assertIs(grader("(A), (B), (C)", ref, {}, {})["passed"], False)
        self.assertIs(grader("???", ref, {}, {})["passed"], False)
        self.assertIs(grader("", ref, {}, {})["passed"], False)
        self.assertIs(grader("C " + "x" * 2500, ref, {}, {})["passed"], False)
        self.assertIs(grader(None, ref, {}, {})["passed"], False)
        self.assertIs(grader(123, ref, {}, {})["passed"], False)


if __name__ == "__main__":
    unittest.main()
