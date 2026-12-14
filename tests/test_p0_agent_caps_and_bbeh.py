"""Tests for P0 agent step caps, composed tool/agent turn overrides, video frame floor, and BBEH leak guard."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from dynbench.adapters.benchmarks.container import ContainerTaskRecord
from dynbench.benchmarks.base import ModelHandle, RunContext, get_kind
from dynbench.benchmarks.kinds.composed import Composed, _gold_leaked_in_prompt
from dynbench.benchmarks.kinds.featurebench import FeatureBenchTask
from dynbench.benchmarks.kinds.harbor import HarborTask
from dynbench.benchmarks.kinds.terminal import TerminalTask
from dynbench.core.models import ModelResponse
from dynbench.execution.docker import DockerTask

ROOT = Path(__file__).resolve().parents[1]


def _make_record(payload: dict, reference: dict, task_id: str = "t-0", benchmark_id: str = "bench-test"):
    return ContainerTaskRecord(
        task=DockerTask(task_id=task_id, benchmark_id=benchmark_id, source_revision="rev-test", payload=payload),
        reference=reference,
    )


def _fake_model(replies: list[str], *, config_id: str = "fake-model", model_name: str = "fake/model"):
    queue = list(replies)

    class _Adapter:
        def chat(self, messages, spec, tools=None):
            text = queue.pop(0) if queue else "DONE"
            return ModelResponse(text, model_name, {"prompt_tokens": 10, "completion_tokens": 5}, "stop")

    endpoint = SimpleNamespace(
        config_id=config_id,
        model_name=model_name,
        reasoning_effort=None,
        protocol="openai_compatible",
    )
    return ModelHandle(endpoint=endpoint, adapter=_Adapter(), fingerprint="fp-test")


# ---------------------------------------------------------------------------
# 1. P0 Terminal & Harbor max_steps ceiling
# ---------------------------------------------------------------------------


def test_terminal_and_harbor_default_max_steps_raised_to_100(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DYNBENCH_MAX_STEPS", raising=False)
    term = get_kind("terminal")
    harbor = get_kind("harbor")
    assert isinstance(term, TerminalTask)
    assert isinstance(harbor, HarborTask)
    assert term.max_steps == 100
    assert harbor.max_steps == 100

    ctx = RunContext(ROOT, tmp_path)
    assert term.resolve_max_steps(ctx, {"benchmark_id": "tb-test"}) == 100
    assert harbor.resolve_max_steps(ctx, {"benchmark_id": "swe-bench-pro-upstream", "harbor": {}}) == 100


def test_terminal_and_harbor_max_steps_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DYNBENCH_MAX_STEPS", raising=False)
    term = TerminalTask()
    harbor = HarborTask()
    ctx = RunContext(ROOT, tmp_path)

    # Entry-level max_steps (top-level or nested under harbor)
    assert term.resolve_max_steps(ctx, {"max_steps": 45}) == 45
    assert harbor.resolve_max_steps(ctx, {"harbor": {"max_steps": 120}}) == 120

    # DYNBENCH_MAX_STEPS overrides entry & class default
    monkeypatch.setenv("DYNBENCH_MAX_STEPS", "75")
    assert term.resolve_max_steps(ctx, {"max_steps": 45}) == 75
    assert harbor.resolve_max_steps(ctx, {"harbor": {"max_steps": 120}}) == 75

    # Explicit ctx.options['max_steps'] overrides DYNBENCH_MAX_STEPS
    ctx_opt = RunContext(ROOT, tmp_path, options={"max_steps": 12})
    assert term.resolve_max_steps(ctx_opt, {"max_steps": 45}) == 12
    assert harbor.resolve_max_steps(ctx_opt, {"harbor": {"max_steps": 120}}) == 12


def test_terminal_max_steps_invalid_env_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    term = TerminalTask()
    ctx = RunContext(ROOT, tmp_path)
    for bad in ("0", "-3", "not-a-number"):
        monkeypatch.setenv("DYNBENCH_MAX_STEPS", bad)
        with pytest.raises(ValueError, match="DYNBENCH_MAX_STEPS"):
            term.resolve_max_steps(ctx, {})


def test_harbor_run_task_records_default_100_and_env_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    harbor = HarborTask()
    entry = {"benchmark_id": "swe-bench-pro-upstream", "provenance": "upstream", "harbor": {}}
    rec = _make_record({"harbor_task": "tasks/t1"}, {"harbor_task": "tasks/t1", "tree_sha256": "a" * 64})
    info = {"image": "img:1", "image_id": "sha256:1", "context_sha256": "b" * 64, "base_images": ["img:1"]}
    grading = {"grader_executed_in_docker": True, "passed": True, "reward": 1.0}

    captured_steps: list[int] = []

    def fake_episode(self, ctx, model, spec, messages, name, steps):
        captured_steps.append(steps)
        assert f"at most {steps} turns" in messages[0]["content"]
        return {"trace": [{"step": 0, "action": "done", "response_sha256": "x"}],
                "usage": {}, "returned": {"fake/model"}, "served": {"fake/model"}, "final": "done", "cached_turns": 0}

    with (
        mock.patch.object(HarborTask, "instruction", return_value="Fix the bug."),
        mock.patch.object(HarborTask, "task_image", return_value=info),
        mock.patch.object(HarborTask, "_start"),
        mock.patch.object(HarborTask, "_stop"),
        mock.patch.object(HarborTask, "_grade_container", return_value=grading),
        mock.patch.object(TerminalTask, "episode", fake_episode),
    ):
        monkeypatch.delenv("DYNBENCH_MAX_STEPS", raising=False)
        row_default = harbor.run_task(RunContext(ROOT, tmp_path), entry, rec, _fake_model(["DONE"]))
        assert row_default["max_steps"] == 100
        assert captured_steps[-1] == 100

        monkeypatch.setenv("DYNBENCH_MAX_STEPS", "64")
        row_env = harbor.run_task(RunContext(ROOT, tmp_path), entry, rec, _fake_model(["DONE"]))
        assert row_env["max_steps"] == 64
        assert captured_steps[-1] == 64


# ---------------------------------------------------------------------------
# 2. P0 FeatureBench & Composed multi-step tool/agent budget overrides
# ---------------------------------------------------------------------------


def test_featurebench_default_max_steps_80_and_env_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("DYNBENCH_MAX_STEPS", raising=False)
    fb = get_kind("featurebench")
    assert isinstance(fb, FeatureBenchTask)
    assert fb.max_steps == 80

    ctx = RunContext(ROOT, tmp_path)
    assert fb.resolve_max_steps(ctx, {"benchmark_id": "featurebench-upstream"}) == 80
    assert fb.resolve_max_steps(ctx, {"benchmark_id": "featurebench-upstream", "max_steps": 50}) == 50

    monkeypatch.setenv("DYNBENCH_MAX_STEPS", "110")
    assert fb.resolve_max_steps(ctx, {"benchmark_id": "featurebench-upstream", "max_steps": 50}) == 110

    ctx_opt = RunContext(ROOT, tmp_path, options={"max_steps": 25})
    assert fb.resolve_max_steps(ctx_opt, {"benchmark_id": "featurebench-upstream"}) == 25


def test_composed_tool_max_turns_overrides_and_floors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for var in ("DYNBENCH_MAX_TURNS", "DYNBENCH_MIN_TURNS", "DYNBENCH_MAX_STEPS", "DYNBENCH_MIN_STEPS"):
        monkeypatch.delenv(var, raising=False)

    kind = Composed()
    ctx = RunContext(ROOT, tmp_path)
    gaia2 = {"type": "tools", "max_turns": 30}
    devrev = {"type": "tools", "max_turns": 60}
    mcpmark = {"type": "tools", "max_turns": 200}

    # Exact certified defaults preserved with no env vars
    assert kind._resolve_tool_max_turns(ctx, gaia2) == 30
    assert kind._resolve_tool_max_turns(ctx, devrev) == 60
    assert kind._resolve_tool_max_turns(ctx, mcpmark) == 200

    # DYNBENCH_MIN_TURNS raises low budgets without downgrading higher ones
    monkeypatch.setenv("DYNBENCH_MIN_TURNS", "100")
    assert kind._resolve_tool_max_turns(ctx, gaia2) == 100
    assert kind._resolve_tool_max_turns(ctx, devrev) == 100
    assert kind._resolve_tool_max_turns(ctx, mcpmark) == 200

    # DYNBENCH_MAX_TURNS sets explicit value (and still honors DYNBENCH_MIN_TURNS floor)
    monkeypatch.delenv("DYNBENCH_MIN_TURNS", raising=False)
    monkeypatch.setenv("DYNBENCH_MAX_TURNS", "120")
    assert kind._resolve_tool_max_turns(ctx, gaia2) == 120
    assert kind._resolve_tool_max_turns(ctx, devrev) == 120
    assert kind._resolve_tool_max_turns(ctx, mcpmark) == 120

    # DYNBENCH_MAX_STEPS raises tools max_turns as a floor when DYNBENCH_MAX_TURNS is unset
    monkeypatch.delenv("DYNBENCH_MAX_TURNS", raising=False)
    monkeypatch.setenv("DYNBENCH_MAX_STEPS", "100")
    assert kind._resolve_tool_max_turns(ctx, gaia2) == 100
    assert kind._resolve_tool_max_turns(ctx, devrev) == 100
    assert kind._resolve_tool_max_turns(ctx, mcpmark) == 200


def test_composed_agent_max_steps_overrides_and_floors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for var in ("DYNBENCH_MAX_TURNS", "DYNBENCH_MIN_TURNS", "DYNBENCH_MAX_STEPS", "DYNBENCH_MIN_STEPS"):
        monkeypatch.delenv(var, raising=False)

    kind = Composed()
    ctx = RunContext(ROOT, tmp_path)
    spreadsheet = {"type": "agent", "max_steps": 30}
    default_agent = {"type": "agent"}

    assert kind._resolve_agent_max_steps(ctx, spreadsheet) == 30
    assert kind._resolve_agent_max_steps(ctx, default_agent) == 100

    # DYNBENCH_MAX_STEPS raises spreadsheetbench-2 (30 -> 80)
    monkeypatch.setenv("DYNBENCH_MAX_STEPS", "80")
    assert kind._resolve_agent_max_steps(ctx, spreadsheet) == 80

    # DYNBENCH_MIN_TURNS also raises spreadsheetbench-2 (30 -> 80) when DYNBENCH_MAX_STEPS is unset
    monkeypatch.delenv("DYNBENCH_MAX_STEPS", raising=False)
    monkeypatch.setenv("DYNBENCH_MIN_TURNS", "80")
    assert kind._resolve_agent_max_steps(ctx, spreadsheet) == 80
    assert kind._resolve_agent_max_steps(ctx, default_agent) == 100


def test_composed_run_tools_and_run_agent_apply_overrides_without_mutating_comp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for var in ("DYNBENCH_MAX_TURNS", "DYNBENCH_MIN_TURNS", "DYNBENCH_MAX_STEPS", "DYNBENCH_MIN_STEPS"):
        monkeypatch.delenv(var, raising=False)

    kind = Composed()
    ctx = RunContext(ROOT, tmp_path)
    entry = {"benchmark_id": "gaia2-upstream", "provenance": "upstream"}
    rec = _make_record({"question": "Find Alice"}, {"answer": "Alice"})
    model = _fake_model(["Alice"])

    # --- run_tools ---
    comp_tools = {
        "interaction": {"type": "tools", "max_turns": 30},
        "answer": {"extract": "whole"},
        "grader": {"type": "exact"},
    }
    entry_tools = {**entry, "composition": comp_tools}
    seen_tools_interaction: list[dict] = []

    class _FakeSandbox:
        def close(self):
            pass

    def fake_episode(ctx_, model_, spec_, sandbox_, messages_, interaction_, reference_, template_):
        seen_tools_interaction.append(dict(interaction_))
        return {
            "trace": [],
            "final_text": "Alice",
            "transcript": "Alice",
            "state": {},
            "status": "answered",
            "finish_reason": "stop",
            "usage": {},
            "turns": 1,
            "transcript_sha256": "a" * 64,
        }

    monkeypatch.setenv("DYNBENCH_MIN_TURNS", "100")
    with (
        mock.patch.object(Composed, "_sandbox", return_value=_FakeSandbox()),
        mock.patch("dynbench.compose.tools.episode", side_effect=fake_episode),
    ):
        row = kind.run_tools(ctx, entry_tools, rec, model, comp_tools, {}, [{"role": "user", "content": "Find Alice"}])

    assert seen_tools_interaction[-1]["max_turns"] == 100
    assert row["max_turns"] == 100
    assert row["passed"] is True
    # Original composition dict must NOT be mutated (preserves composition_sha256 & certified fingerprints)
    assert comp_tools["interaction"]["max_turns"] == 30

    # --- run_agent ---
    monkeypatch.delenv("DYNBENCH_MIN_TURNS", raising=False)
    monkeypatch.setenv("DYNBENCH_MAX_STEPS", "80")
    comp_agent = {
        "interaction": {"type": "agent", "image": {"image": "python@sha256:" + "0" * 64}, "max_steps": 30},
        "answer": {"extract": "whole"},
        "grader": {"type": "exact"},
    }
    entry_agent = {**entry, "composition": comp_agent}
    seen_agent_interaction: list[dict] = []

    def fake_agent_run(ctx_, model_, spec_, ref_, prompt_, interaction_, files_, tag_, images_, services_):
        seen_agent_interaction.append(dict(interaction_))
        return {
            "status": "agent_episode",
            "finish_reason": "done",
            "usage": {},
            "agent_steps": 1,
            "answer": "Alice",
            "state": {},
            "delivered": {},
            "seconds": 0.1,
        }

    fake_runner = SimpleNamespace(resolved_ref=lambda ref: ref)
    ctx._runner = fake_runner
    with (
        mock.patch("dynbench.compose.runners.image", return_value="python@sha256:" + "0" * 64),
        mock.patch("dynbench.compose.agent.run", side_effect=fake_agent_run),
    ):
        row_agent = kind.run_agent(ctx, entry_agent, rec, model, comp_agent, {}, "Solve", [])

    assert seen_agent_interaction[-1]["max_steps"] == 80
    assert row_agent["max_steps"] == 80
    assert row_agent["passed"] is True
    assert comp_agent["interaction"]["max_steps"] == 30

    # Scripted controls must ignore DYNBENCH_MAX_STEPS so low smoke caps cannot break controls
    from dynbench.compose.agent import Scripted

    monkeypatch.setenv("DYNBENCH_MAX_STEPS", "1")
    scripted_comp = {**comp_agent, "interaction": {**comp_agent["interaction"], "max_steps": 5}}
    with (
        mock.patch("dynbench.compose.runners.image", return_value="python@sha256:" + "0" * 64),
        mock.patch("dynbench.compose.agent.run", side_effect=fake_agent_run),
    ):
        kind.run_agent(ctx, entry_agent, rec, Scripted(["echo hi", "echo ok"]), scripted_comp, {}, "Solve", [])
    assert seen_agent_interaction[-1]["max_steps"] == 5


# ---------------------------------------------------------------------------
# 3. P1 Video frame sampling floor for long videos (video-mme-v2 / vsi-bench)
# ---------------------------------------------------------------------------


def test_video_frame_floor_preserves_explicit_and_bumps_long_or_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("DYNBENCH_VIDEO_MIN_FRAMES", raising=False)
    kind = Composed()
    ctx = RunContext(ROOT, tmp_path)
    fake_video = tmp_path / "clip.mp4"
    fake_video.write_bytes(b"fake-mp4")

    # Explicit small num_frames is preserved verbatim when DYNBENCH_VIDEO_MIN_FRAMES is unset
    with mock.patch.object(Composed, "_probe_video_duration", return_value=600.0) as probe:
        assert kind._resolve_video_num_frames(ctx, fake_video, {"num_frames": 4}) == 4
        assert kind._resolve_video_num_frames(ctx, fake_video, {"num_frames": 16}) == 16
        probe.assert_not_called()

    # Unspecified num_frames: short video (<= 60s) stays at 8; long video (> 60s) bumps to 32
    with mock.patch.object(Composed, "_probe_video_duration", return_value=45.0):
        assert kind._resolve_video_num_frames(ctx, fake_video, {}) == 8
    with mock.patch.object(Composed, "_probe_video_duration", return_value=60.0):
        assert kind._resolve_video_num_frames(ctx, fake_video, {}) == 8
    with mock.patch.object(Composed, "_probe_video_duration", return_value=180.0):
        assert kind._resolve_video_num_frames(ctx, fake_video, {}) == 32

    # Opt-in DYNBENCH_VIDEO_MIN_FRAMES=32 raises video-mme-v2 / vsi-bench (16 -> 32) without downgrading 64
    monkeypatch.setenv("DYNBENCH_VIDEO_MIN_FRAMES", "32")
    assert kind._resolve_video_num_frames(ctx, fake_video, {"num_frames": 16}) == 32
    assert kind._resolve_video_num_frames(ctx, fake_video, {"num_frames": 64}) == 64

    # Invalid env values fail loudly
    for bad in ("0", "129", "abc"):
        monkeypatch.setenv("DYNBENCH_VIDEO_MIN_FRAMES", bad)
        with pytest.raises(ValueError, match="DYNBENCH_VIDEO_MIN_FRAMES"):
            kind._resolve_video_num_frames(ctx, fake_video, {"num_frames": 16})


def test_video_frame_floor_consistent_between_prepare_and_render(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DYNBENCH_VIDEO_MIN_FRAMES", "32")
    kind = Composed()
    ctx = RunContext(ROOT, tmp_path)
    video_file = tmp_path / "sample.mp4"
    video_file.write_bytes(b"video-bytes")
    sha256_hex = "c" * 64

    entry = {
        "benchmark_id": "video-mme-v2-upstream",
        "provenance": "upstream",
        "composition": {
            "inputs": {
                "template": "{prompt}",
                "video": [{"asset": "payload.video_asset", "num_frames": 16, "max_dim": 768}],
            },
            "interaction": {"type": "single"},
            "answer": {"extract": "last-line"},
            "grader": {"type": "exact"},
        },
    }
    rec = _make_record(
        {
            "prompt": "What happens in the clip?",
            "video_asset": "vid_0",
            "_assets": {"vid_0": {"source": "file:sample.mp4", "sha256": sha256_hex}},
        },
        {"answer": "A"},
        task_id="video-mme-v2:082-1",
    )

    prep_seen: list[int] = []
    render_seen: list[int] = []

    def fake_batch(requests, state_dir, max_workers=4):
        prep_seen.extend(r["num_frames"] for r in requests)
        return [[b"jpg"] * r["num_frames"] for r in requests]

    def fake_extract(vpath, state_dir, *, num_frames=8, fps=None, max_dim=768, image_format="jpg", src_sha256=None):
        render_seen.append(num_frames)
        return [b"jpg"] * num_frames

    with (
        mock.patch.object(Composed, "_fetch", return_value=video_file),
        mock.patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        mock.patch("dynbench.compose.media.extract_video_frames_batch", side_effect=fake_batch),
        mock.patch("dynbench.compose.media.extract_video_frames", side_effect=fake_extract),
    ):
        kind.prepare(ctx, entry, [rec])
        _, images, _ = kind.render(ctx, entry, rec)

    assert prep_seen == [32]
    assert render_seen == [32]
    assert len(images) == 32


# ---------------------------------------------------------------------------
# 4. P1 BBEH entity-choice leak-guard refinement
# ---------------------------------------------------------------------------


def test_bbeh_spatial_reasoning_entity_choice_not_flagged_as_leak(tmp_path: Path) -> None:
    kind = Composed()
    bbeh_entry = json.loads((ROOT / "configs/benchmarks/entries/bbeh-upstream.json").read_text(encoding="utf-8"))["catalog"]
    puzzle_input = (
        "You are given a spatial reasoning puzzle describing several animals in a grid.\n"
        "The southern black widow is directly north of the African bush elephant.\n"
        "The bald eagle is directly east of the southern black widow.\n"
        "The monarch butterfly is directly south of the bald eagle.\n"
        "Which animal is directly west of the bald eagle?"
    )
    rec = _make_record(
        {"input": puzzle_input},
        {"answer": "southern black widow"},
        task_id="bbeh_spatial_reasoning-0000",
    )
    rendered = f"{puzzle_input}\n\nEnd with exactly one line: FINAL: <answer>."

    assert kind.leaks(rec, rendered) is False

    # End-to-end Composed.run_task must NOT crash with rc=2 / ValueError
    ctx = RunContext(ROOT, tmp_path)
    model = _fake_model(["FINAL: southern black widow"])
    row = kind.run_task(ctx, bbeh_entry, rec, model)
    assert row["reference_in_model_input"] is False
    assert row["passed"] is True


@pytest.mark.parametrize(
    "gold,prompt",
    [
        # BBEH spatial reasoning entity mention
        (
            "African bush elephant",
            "In a wildlife sanctuary, the African bush elephant stands north of the southern black widow "
            "and east of the snow leopard. Which animal is south of the snow leopard?\n\nEnd with FINAL: <answer>.",
        ),
        # MCQ option list containing the full gold text
        (
            "Mineral deficiency in leaf tissue",
            "Which diagnosis best fits the observed symptoms?\n"
            "A. Mineral deficiency in leaf tissue\n"
            "B. Bacterial blight in stem\n"
            "C. Fungal root rot\n"
            "D. Viral mosaic infection",
        ),
        # MCQ header with "Choose the correct answer:" followed by unnumbered list
        (
            "southern black widow",
            "Choose the correct answer:\n"
            "southern black widow\n"
            "African bush elephant\n"
            "bald eagle",
        ),
        # Extractive reading comprehension passage
        (
            "Treaty of Westphalia",
            "Read the passage carefully.\n"
            "The Thirty Years' War was concluded in 1648 by the Treaty of Westphalia, which established "
            "principles of territorial sovereignty across Europe.\n"
            "Question: Which treaty ended the conflict?",
        ),
        # Puzzle prose containing "gold" as a color adjective or "reference" / "target" in normal prose
        (
            "pocket watch",
            "In the museum display case, the gold pocket watch sits beside the silver compass and brass astrolabe. "
            "Which item is on the left?",
        ),
        (
            "southern black widow",
            "The object to the left of the reference is southern black widow, while the object to the right "
            "is African bush elephant. Which animal is furthest west?",
        ),
    ],
)
def test_legitimate_entity_choice_and_extractive_prompts_are_not_leaks(gold: str, prompt: str) -> None:
    kind = Composed()
    rec = _make_record({"question": prompt}, {"answer": gold})
    assert _gold_leaked_in_prompt(gold, prompt) is False
    assert kind.leaks(rec, prompt) is False


@pytest.mark.parametrize(
    "gold,prompt",
    [
        # Existing composed leak test parity
        ("supercalifragilistic", "the answer is supercalifragilistic"),
        # Explicit Answer: cue (even when entity also appears earlier in puzzle!)
        (
            "southern black widow",
            "The southern black widow is north of the African bush elephant. Which animal is north?\n"
            "Answer: southern black widow",
        ),
        # Prose disclosure with article
        (
            "southern black widow",
            "The southern black widow is north of the elephant. By the way, the correct answer is the southern black widow.",
        ),
        # Structured JSON / key-value leaks
        (
            "southern black widow",
            'Solve this puzzle: {"question": "Which animal?", "correct_answer": "southern black widow"}',
        ),
        (
            "southern black widow",
            "Solve this puzzle about animals in a grid. correct_answer: southern black widow",
        ),
        (
            "southern black widow",
            "Solve this puzzle about animals in a grid. gold: southern black widow",
        ),
        (
            "southern black widow",
            "Solve this puzzle about animals in a grid. gold = southern black widow",
        ),
        (
            "southern black widow",
            "Solve this puzzle about animals in a grid. ground_truth: southern black widow",
        ),
        (
            "southern black widow",
            "Solve this puzzle about animals in a grid.\nFINAL: southern black widow",
        ),
        (
            "southern black widow",
            "Solve this puzzle about animals in a grid. Hint: southern black widow",
        ),
        # Standalone header across newline
        (
            "southern black widow",
            "Solve this puzzle about animals in a grid.\nAnswer:\nsouthern black widow",
        ),
        # Bare/degenerate prompt consisting of gold itself
        ("southern black widow", "southern black widow"),
        # Long verbatim reference prose (>= 80 chars) without any cue prefix
        (
            "Because the northern boundary shifts by three units after rotation, the resulting coordinate becomes (14, -7).",
            "Read the context carefully. "
            "Because the northern boundary shifts by three units after rotation, the resulting coordinate becomes (14, -7). "
            "Explain the coordinate shift in detail.",
        ),
        # Multi-line reference solution (>= 40 chars) without cue prefix
        (
            "Step 1: compute the determinant.\nStep 2: divide by two.",
            "Solve the linear algebra problem carefully and explain your reasoning.\n"
            "Step 1: compute the determinant.\nStep 2: divide by two.\n"
            "Provide the final numeric value.",
        ),
    ],
)
def test_genuine_answer_leaks_are_always_caught(gold: str, prompt: str) -> None:
    kind = Composed()
    rec = _make_record({"question": prompt}, {"answer": gold})
    assert _gold_leaked_in_prompt(gold, prompt) is True
    assert kind.leaks(rec, prompt) is True


def test_composed_run_task_blocks_system_prompt_and_payload_reference_leaks(tmp_path: Path) -> None:
    kind = Composed()
    ctx = RunContext(ROOT, tmp_path)
    model = _fake_model(["FINAL: southern black widow"])

    entry_sys_leak = {
        "benchmark_id": "bbeh-upstream",
        "provenance": "upstream",
        "composition": {
            "inputs": {
                "system": "Remember, gold: southern black widow",
                "template": "{input}",
            },
            "interaction": {"type": "single"},
            "answer": {"extract": "final-line"},
            "grader": {"type": "bbeh"},
        },
    }
    rec = _make_record(
        {"input": "Which animal is furthest west among the southern black widow and African bush elephant?"},
        {"answer": "southern black widow"},
    )
    with pytest.raises(ValueError, match="reference leaked into model input"):
        kind.run_task(ctx, entry_sys_leak, rec, model)

    rec_payload_ref = _make_record(
        {"input": "Which animal?", "reference": {"answer": "southern black widow"}},
        {"answer": "southern black widow"},
    )
    assert kind.leaks(rec_payload_ref, "Which animal?") is True
