"""Unit tests for first-class native audio evaluation in DynBench (composed, media, api, scan)."""
from __future__ import annotations

import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from dynbench.adapters.models.api import APIModelAdapter, ModelError, content_for
from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.benchmarks.capabilities import check_entry
from dynbench.compose import assets as asset_store
from dynbench.compose import media
from dynbench.core.config import ModelEndpoint, load_config
from dynbench.core.models import ModelResponse
from dynbench.setup import scan


def _make_handle(replies: list[str], *, protocol: str = "openai_compatible"):
    class FakeAdapter:
        def __init__(self):
            self.seen_messages = []
            self._it = iter(replies)

        def chat(self, messages, spec, tools=None):
            self.seen_messages.append(messages)
            return ModelResponse(next(self._it), "audio-test-model", {"input_tokens": 12, "output_tokens": 4}, "stop")

    adapter = FakeAdapter()
    endpoint = SimpleNamespace(
        config_id="audio-test-model",
        model_name="audio-test-model",
        family="test",
        revision="v1",
        protocol=protocol,
        reasoning_effort=None,
    )
    return SimpleNamespace(endpoint=endpoint, adapter=adapter, fingerprint="audio-test-fp")


class TestAudioMediaNormalization(unittest.TestCase):
    def test_tone_wav_and_format_detection(self):
        wav_bytes = scan.tone_wav(440.0, 0.25, 16000)
        self.assertTrue(wav_bytes.startswith(b"RIFF"))
        self.assertEqual(wav_bytes[8:12], b"WAVE")
        self.assertEqual(asset_store.audio_format(wav_bytes), "wav")
        self.assertEqual(asset_store.audio_format(b"fLaC\x00\x00\x00\x22"), "flac")
        self.assertEqual(asset_store.audio_format(b"OggS\x00\x02"), "ogg")
        self.assertEqual(asset_store.audio_format(b"ID3\x03\x00"), "mp3")
        self.assertEqual(asset_store.audio_format(b"\x00\x00\x00\x18ftypM4A "), "m4a")

    def test_normalize_audio_bytes_passthrough_and_validation(self):
        wav_bytes = scan.tone_wav(440.0, 0.1, 16000)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            out, fmt = media.normalize_audio_bytes(
                wav_bytes, state, sample_rate=None, channels=None,
                target_format="wav", passthrough_if_matching=True,
            )
            self.assertEqual(out, wav_bytes)
            self.assertEqual(fmt, "wav")

            with self.assertRaises(ValueError):
                media.normalize_audio_bytes(b"", state)
            with self.assertRaises(ValueError):
                media.normalize_audio_bytes(wav_bytes, state, target_format="ogg")
            with self.assertRaises(ValueError):
                media.normalize_audio_bytes(wav_bytes, state, sample_rate=4000)
            with self.assertRaises(ValueError):
                media.normalize_audio_bytes(wav_bytes, state, channels=6)
            with self.assertRaises(media.MediaError):
                with mock.patch("shutil.which", return_value=None):
                    media.normalize_audio_bytes(wav_bytes, state, max_bytes=16, passthrough_if_no_ffmpeg=True)

    def test_normalize_audio_bytes_caches_ffmpeg_output(self):
        wav_bytes = scan.tone_wav(440.0, 0.1, 16000)
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            out_file = Path(cmd[-1])
            out_file.write_bytes(b"ID3fake-mp3-bytes")
            return SimpleNamespace(returncode=0, stderr="", stdout="")

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with mock.patch("shutil.which", return_value="/usr/bin/ffmpeg"), \
                    mock.patch("subprocess.run", side_effect=fake_run):
                out1, fmt1 = media.normalize_audio_bytes(wav_bytes, state, target_format="mp3", sample_rate=16000, channels=1)
                out2, fmt2 = media.normalize_audio_bytes(wav_bytes, state, target_format="mp3", sample_rate=16000, channels=1)
            self.assertEqual((out1, fmt1), (b"ID3fake-mp3-bytes", "mp3"))
            self.assertEqual((out2, fmt2), (b"ID3fake-mp3-bytes", "mp3"))
            self.assertEqual(len(calls), 1)

    def test_normalize_audio_enforces_max_bytes_before_replace_and_cleans_temps(self):
        wav_bytes = scan.tone_wav(440.0, 0.1, 16000)

        def fake_oversized_run(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"ID3" + b"x" * 64)
            return SimpleNamespace(returncode=0, stderr="", stdout="")

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            src = Path(tmp) / "clip.wav"
            src.write_bytes(wav_bytes)
            cache_dir = state / "media" / "audio"

            with mock.patch("shutil.which", return_value="/usr/bin/ffmpeg"), \
                    mock.patch("subprocess.run", side_effect=fake_oversized_run):
                with self.assertRaisesRegex(media.MediaError, "exceeds max_bytes=16"):
                    media.normalize_audio_bytes(wav_bytes, state, target_format="mp3", max_bytes=16)
                self.assertEqual(list(cache_dir.iterdir()), [])

                with self.assertRaisesRegex(media.MediaError, "exceeds max_bytes=16"):
                    media.normalize_audio(src, state, target_format="mp3", max_bytes=16)
                self.assertEqual(list(cache_dir.iterdir()), [])

    def test_normalize_audio_cleans_mkstemp_files_on_exception_paths(self):
        wav_bytes = scan.tone_wav(440.0, 0.1, 16000)
        real_mkstemp = tempfile.mkstemp

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            src = Path(tmp) / "clip.wav"
            src.write_bytes(wav_bytes)
            cache_dir = state / "media" / "audio"

            # Second mkstemp fails after first temp file was created
            call_count = 0

            def fail_second_mkstemp(*args, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 2:
                    raise OSError("disk full")
                return real_mkstemp(*args, **kwargs)

            with mock.patch("shutil.which", return_value="/usr/bin/ffmpeg"), \
                    mock.patch("tempfile.mkstemp", side_effect=fail_second_mkstemp):
                with self.assertRaisesRegex(OSError, "disk full"):
                    media.normalize_audio_bytes(wav_bytes, state, target_format="mp3")
            self.assertEqual(list(cache_dir.iterdir()), [])

            # subprocess.run raises mid-flight in both normalize_audio_bytes and normalize_audio
            with mock.patch("shutil.which", return_value="/usr/bin/ffmpeg"), \
                    mock.patch("subprocess.run", side_effect=RuntimeError("ffmpeg crashed")):
                with self.assertRaisesRegex(RuntimeError, "ffmpeg crashed"):
                    media.normalize_audio_bytes(wav_bytes, state, target_format="mp3")
                self.assertEqual(list(cache_dir.iterdir()), [])

                with self.assertRaisesRegex(RuntimeError, "ffmpeg crashed"):
                    media.normalize_audio(src, state, target_format="mp3")
                self.assertEqual(list(cache_dir.iterdir()), [])


class TestComposedAudioPipeline(unittest.TestCase):
    def test_check_entry_validates_audio_specs(self):
        kind = get_kind("composed")
        base_entry = {
            "benchmark_id": "audio-check",
            "provenance": "test",
            "task_kind": "composed",
            "tasks": "tasks.jsonl",
            "requires": {"model": ["text", "audio"]},
            "composition": {
                "inputs": {
                    "template": "Q: {question}\nFINAL: <letter>",
                    "audio": [{"asset": "payload.shard_asset", "row": "payload.row", "column": "context", "format": "wav"}],
                },
                "answer": {"extract": "final-line"},
                "grader": {"type": "choice"},
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kind.check_entry(root, base_entry)

            # Reject bad format
            bad_fmt = json.loads(json.dumps(base_entry))
            bad_fmt["composition"]["inputs"]["audio"][0]["format"] = "ogg"
            with self.assertRaisesRegex(ValueError, "unsupported audio format"):
                kind.check_entry(root, bad_fmt)

            # Reject reference read in audio spec
            bad_ref = json.loads(json.dumps(base_entry))
            bad_ref["composition"]["inputs"]["audio"][0]["row"] = "reference.row"
            with self.assertRaisesRegex(ValueError, "cannot read from reference"):
                kind.check_entry(root, bad_ref)

            # Reject missing asset key
            bad_asset = json.loads(json.dumps(base_entry))
            bad_asset["composition"]["inputs"]["audio"] = [{"format": "wav"}]
            with self.assertRaisesRegex(ValueError, "needs an 'asset'"):
                kind.check_entry(root, bad_asset)

    def test_composed_raw_dict_and_dynamic_tabular_audio_specs(self):
        wav_bytes = scan.tone_wav(440.0, 0.1, 16000)
        wav_sha = hashlib.sha256(wav_bytes).hexdigest()
        rows_data = [{"id": 0, "context": {"bytes": base64.b64encode(wav_bytes).decode()}}]
        # Store as JSON with base64 string inside context, exercising _unwrap_media_bytes + dynamic payload asset
        rows_json = json.dumps([{"id": 0, "context": f"data:audio/wav;base64,{base64.b64encode(wav_bytes).decode()}"}]).encode()
        rows_sha = hashlib.sha256(rows_json).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "clip.wav").write_bytes(wav_bytes)
            (root / "shard0.json").write_bytes(rows_json)
            (root / "tasks.jsonl").write_text("{}\n", encoding="utf-8")
            kind = get_kind("composed")

            # 1. Raw file dict spec (no 'column') with payload.audio_asset + max_bytes
            raw_entry = {
                "benchmark_id": "audio-raw-dict",
                "provenance": "test",
                "task_kind": "composed",
                "tasks": "tasks.jsonl",
                "requires": {"model": ["text", "audio"]},
                "composition": {
                    "inputs": {
                        "template": "{question}\nFINAL: <letter>",
                        "audio": {"asset": "payload.audio_asset", "format": "wav", "max_bytes": 100000},
                    },
                    "answer": {"extract": "final-line"},
                    "grader": {"type": "choice"},
                },
            }
            check_entry(kind, raw_entry)
            kind.check_entry(root, raw_entry)
            rec = SimpleNamespace(
                task=SimpleNamespace(
                    task_id="raw:0", benchmark_id="audio-raw-dict", source_revision="r1",
                    payload={
                        "question": "Pick A.",
                        "audio_asset": "clip",
                        "_assets": {"clip": {"source": "file:clip.wav", "sha256": wav_sha}},
                    },
                ),
                reference={"answer": "A"},
            )
            ctx = RunContext(root, root / "state")
            ctx.state_dir.mkdir()
            h = _make_handle(["FINAL: A"])
            row = kind.run_task(ctx, raw_entry, rec, h)
            self.assertIs(row["passed"], True)
            self.assertEqual(row["input_audio_sha256"], [wav_sha])
            part = h.adapter.seen_messages[0][0]["content"][1]
            self.assertEqual(part["type"], "input_audio")
            self.assertEqual(part["input_audio"]["format"], "wav")
            self.assertEqual(base64.b64decode(part["input_audio"]["data"]), wav_bytes)

            # 2. Tabular dict spec with dynamic payload.shard_asset
            tab_entry = {
                "benchmark_id": "audio-tabular-dyn",
                "provenance": "test",
                "task_kind": "composed",
                "tasks": "tasks.jsonl",
                "requires": {"model": ["text", "audio"]},
                "composition": {
                    "assets": {"shard0": {"source": "file:shard0.json", "sha256": rows_sha}},
                    "inputs": {
                        "template": "{question}\nFINAL: <letter>",
                        "audio": [{"asset": "payload.shard_asset", "row": "payload.row", "column": "context"}],
                    },
                    "answer": {"extract": "final-line"},
                    "grader": {"type": "choice"},
                },
            }
            kind.check_entry(root, tab_entry)
            rec2 = SimpleNamespace(
                task=SimpleNamespace(
                    task_id="tab:0", benchmark_id="audio-tabular-dyn", source_revision="r1",
                    payload={"question": "Pick B.", "shard_asset": "shard0", "row": 0},
                ),
                reference={"answer": "B"},
            )
            h2 = _make_handle(["FINAL: B"])
            row2 = kind.run_task(ctx, tab_entry, rec2, h2)
            self.assertIs(row2["passed"], True)
            self.assertEqual(row2["input_audio_sha256"], [wav_sha])

    def test_anthropic_protocol_rejects_audio_as_configuration_error(self):
        wav_bytes = scan.tone_wav(440.0, 0.05, 16000)
        parts = asset_store.content("Listen.", [], [wav_bytes])
        ep = ModelEndpoint(
            config_id="claude-test",
            model_name="claude-test",
            url="https://example.invalid/v1",
            key_env="DUMMY",
            protocol="anthropic_messages",
            auth="none",
        )
        adapter = APIModelAdapter(ep)
        with self.assertRaises(ModelError) as exc:
            adapter.chat([{"role": "user", "content": parts}], SimpleNamespace(temperature=None, max_output_tokens=32, reasoning_effort=None))
        self.assertEqual(exc.exception.status, "configuration_error")
        # OpenAI compatible & responses preserve input_audio
        self.assertEqual(content_for("openai_compatible", parts)[1]["input_audio"]["format"], "wav")
        self.assertEqual(content_for("openai_responses", parts)[1]["type"], "input_audio")


class TestAudioScanProbe(unittest.TestCase):
    def test_audio_probe_detects_real_hearing_vs_gateway_placeholder(self):
        def transport(url, headers, body, timeout):
            if body is None:
                return 200, {"data": [{"id": "real-audio"}, {"id": "stripped-gateway"}, {"id": "hallucinator"}]}
            model = body["model"]
            content = body["messages"][0]["content"]
            is_audio = isinstance(content, list) and any(p.get("type") == "input_audio" for p in content)
            if not is_audio:
                return 200, {"choices": [{"message": {"content": "pong"}}]}
            if model == "real-audio":
                return 200, {"choices": [{"message": {"content": "I hear a steady 440 Hz sine tone beep."}}]}
            if model == "stripped-gateway":
                return 200, {"choices": [{"message": {"content": "No audio received; only [attachment audio/wav] placeholder text."}}]}
            return 200, {"choices": [{"message": {"content": "Rapid typing on a keyboard."}}]}

        report = scan.scan("https://h/v1", "sk-test", probes=("text", "audio"), transport=transport)
        by = {m["model"]: m for m in report["models"]}
        self.assertEqual(by["real-audio"]["capabilities"], ["text", "audio"])
        self.assertEqual(by["stripped-gateway"]["capabilities"], ["text"])
        self.assertEqual(by["stripped-gateway"]["probes"]["audio"]["reason"], "audio_not_heard")
        self.assertEqual(by["hallucinator"]["capabilities"], ["text"])
        self.assertEqual(by["hallucinator"]["probes"]["audio"]["reason"], "audio_not_heard")

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "models.toml"
            cfg.write_text(scan.to_toml(report, "TEST_KEY"), encoding="utf-8")
            loaded = {m.model_name: m for m in load_config(cfg)}
        self.assertIn("audio", loaded["real-audio"].capabilities)
        self.assertNotIn("audio", loaded["stripped-gateway"].capabilities)

    def test_audio_probe_uses_word_boundaries_for_tone_words(self):
        false_positives = [
            "A human voice reading a business report.",
            "Someone flipping through a notebook near a stone milestone.",
            "A buzzword highlight from the follow-up meeting.",
            "Footnotes denote several unrelated points.",
        ]
        for text in false_positives:
            ok, reason = scan._judge("audio", {"choices": [{"message": {"content": text}}]})
            self.assertFalse(ok, f"unexpected false match on: {text!r}")
            self.assertEqual(reason, "audio_not_heard")

        true_positives = [
            "I hear a steady 440 Hz sine tone.",
            "A continuous 440Hz humming sound.",
            "A high-pitched beeping whistle.",
            "A single musical note.",
        ]
        for text in true_positives:
            ok, reason = scan._judge("audio", {"choices": [{"message": {"content": text}}]})
            self.assertTrue(ok, f"expected match on: {text!r}")
            self.assertEqual(reason, "ok")


if __name__ == "__main__":
    unittest.main()
