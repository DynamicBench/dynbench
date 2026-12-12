"""Equivalence, isolation, thread-safety, and speedup tests for RBA-1 throughput optimizations.

Covers all three RBA-1 Profiling-First optimizations:
1. Deterministic cross-attempt / cross-model Answer-Hash Judge Memoization
   (``src/dynbench/execution/judge_cache.py`` + ``Composed.grade`` hook).
2. Decoupled non-blocking model-vs-judge pipeline, straggler protection (bounded & adaptive
   timeouts + hedged retry), and per-lane adaptive AIMD control
   (``src/dynbench/execution/scheduler.py``).
3. Per-benchmark circuit-breaker quarantine for multi-benchmark cascade runs
   (``src/dynbench/selection/quarantine.py``, ``src/dynbench/selection/cascade.py``,
   ``src/dynbench/setup/cli.py``).
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from types import SimpleNamespace

from dynbench.adapters.benchmarks.container import ContainerTaskRecord
from dynbench.benchmarks.base import ModelHandle, RunContext, sha
from dynbench.benchmarks.kinds.composed import Composed
from dynbench.benchmarks.runner import retry_on_resume
from dynbench.core.layer_contracts import GradeResult
from dynbench.core.models import ModelResponse
from dynbench.execution.docker import DockerTask
from dynbench.execution.judge_cache import (
    JUDGE_CACHE_SCHEMA,
    AnswerHashJudgeCache,
    JudgeCacheKey,
    hash_answer,
    is_deterministic_judge,
)
from dynbench.execution.scheduler import (
    AdaptiveAIMDController,
    AdaptiveAIMDRegistry,
    DecoupledEvalPipeline,
    StragglerGuard,
    StragglerTimeoutError,
)
from dynbench.selection.cascade import cascade_filter
from dynbench.selection.quarantine import (
    FORBIDDEN_ACCOUNT_EXIT_CODE,
    POLICY_HALT_EXIT_CODE,
    QUARANTINE_SCHEMA,
    QUOTA_DROP_EXIT_CODE,
    BenchmarkCircuitBreaker,
    BenchmarkOutcome,
    CascadeHardHaltError,
    QuarantinePolicy,
    run_multi_benchmark_batch,
)


def _make_record(task_id: str, payload: dict, reference: dict, *, rev: str = "rev-1") -> ContainerTaskRecord:
    return ContainerTaskRecord(
        task=DockerTask(
            benchmark_id="rba-bench",
            task_id=task_id,
            source_revision=rev,
            payload=payload,
        ),
        reference=reference,
    )


def _make_judge_handle(
    reply_fn,
    *,
    config_id: str = "judge-fast",
    model_name: str = "fast-judge-v1",
    fingerprint: str | None = None,
    temperature: float | None = None,
) -> tuple[ModelHandle, dict]:
    state = {"calls": 0, "lock": threading.Lock()}

    class _Adapter:
        def generate(self, task_input, spec, seed):
            with state["lock"]:
                state["calls"] += 1
            text, finish = reply_fn(task_input.task_id, task_input.question)
            return ModelResponse(
                text=text,
                returned_model=model_name,
                usage={"input_tokens": 120, "output_tokens": 12},
                finish_reason=finish,
            )

        def chat(self, messages, spec, tools=None):
            with state["lock"]:
                state["calls"] += 1
            text, finish = reply_fn("chat", json.dumps(messages, default=str))
            return ModelResponse(
                text=text,
                returned_model=model_name,
                usage={"input_tokens": 150, "output_tokens": 15},
                finish_reason=finish,
            )

    endpoint = SimpleNamespace(
        config_id=config_id,
        model_name=model_name,
        temperature=temperature,
    )
    fp = fingerprint or sha(f"{config_id}:{model_name}:{temperature}")
    return ModelHandle(endpoint=endpoint, adapter=_Adapter(), fingerprint=fp), state


class TestAnswerHashJudgeCache(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.kind = Composed()
        self.template_path = self.root / "judge.txt"
        self.template_path.write_text(
            "Question: {question}\nTarget: {target}\nCandidate: {predicted_answer}\nVerdict JSON:",
            encoding="utf-8",
        )
        self.template_spec = {
            "source": "file:judge.txt",
            "sha256": sha(self.template_path.read_bytes()),
        }
        self.entry = {
            "benchmark_id": "rba-bench",
            "provenance": "upstream",
            "task_kind": "composed",
            "tasks": "tasks.jsonl",
            "roles": {"judge": {}},
            "composition": {
                "inputs": {"template": "{question}"},
                "answer": {"extract": "final-line"},
                "grader": {
                    "type": "judge",
                    "template": self.template_spec,
                    "fields": {"question": "payload.question", "target": "reference.answer"},
                    "verdict": {"format": "json", "field": "verdict"},
                },
            },
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cross_attempt_and_cross_model_equivalence_and_call_reduction(self) -> None:
        """90 evaluations (3 models x 3 attempts x 10 tasks) with shared extracted answers -> 25 judge calls (3.6x)."""
        tasks = [
            _make_record(f"t-{i}", {"question": f"Compute f({i})"}, {"answer": str(i * 10)})
            for i in range(10)
        ]
        # Deterministic simulated answers across 3 models x 3 attempts with realistic answer convergence:
        # 25 unique (task_idx, answer) pairs across 90 total model attempts.
        answers_plan: list[tuple[int, str, str]] = []
        for t_idx in range(10):
            gold = str(t_idx * 10)
            alt1 = str(t_idx * 10 + 1)
            alt2 = str(t_idx * 10 + 2)
            # 3 models x 3 attempts = 9 evaluations per task; tasks 0..4 share 2 distinct answers,
            # tasks 5..9 share 3 distinct answers => 5*2 + 5*3 = 25 unique (task, answer) pairs.
            seq = (
                [gold, gold, gold, gold, alt1, gold, alt1, gold, gold]
                if t_idx < 5
                else [gold, alt1, alt2, gold, alt1, gold, alt2, alt1, gold]
            )
            for idx_m, ans in enumerate(seq):
                answers_plan.append((t_idx, f"model-{idx_m // 3}", f"Reasoning...\nFINAL: {ans}"))

        def judge_reply(_tid: str, prompt: str) -> tuple[str, str]:
            time.sleep(0.008)
            lines = {k.strip(): v.strip() for line in prompt.splitlines() if ":" in line for k, v in [line.split(":", 1)]}
            ok = lines.get("Target") == lines.get("Candidate")
            return json.dumps({"verdict": "CORRECT" if ok else "INCORRECT"}), "stop"

        # 1) Uncached baseline
        judge_base, state_base = _make_judge_handle(judge_reply)
        ctx_base = RunContext(self.root, self.root / "state", judge=judge_base, options={"judge_cache": False})
        t0 = time.perf_counter()
        base_rows = [
            self.kind.grade(ctx_base, self.entry, tasks[t_idx], reply)
            for t_idx, _m, reply in answers_plan
        ]
        base_wall_s = time.perf_counter() - t0

        # 2) Cached with AnswerHashJudgeCache
        cache = AnswerHashJudgeCache()
        judge_opt, state_opt = _make_judge_handle(judge_reply)
        ctx_opt = RunContext(self.root, self.root / "state", judge=judge_opt, options={"judge_cache": cache})
        t1 = time.perf_counter()
        opt_rows = [
            self.kind.grade(ctx_opt, self.entry, tasks[t_idx], reply)
            for t_idx, _m, reply in answers_plan
        ]
        opt_wall_s = time.perf_counter() - t1

        # Exact bit-for-bit scoring equivalence across all 90 evaluations
        for b_row, o_row in zip(base_rows, opt_rows):
            for field in (
                "passed",
                "extraction_status",
                "answer_extracted_sha256",
                "judge_status",
                "judge_prompt_sha256",
                "judge_response_sha256",
                "judge_returned_model",
                "judge_model_config_fingerprint",
            ):
                self.assertEqual(b_row[field], o_row[field], f"mismatch on {field}")

        # Exact call reduction: 90 -> 25 (3.60x reduction, 65 hits, 25 misses)
        self.assertEqual(state_base["calls"], 90)
        self.assertEqual(state_opt["calls"], 25)
        self.assertEqual(sum(1 for r in opt_rows if r.get("judge_cache_hit") is True), 65)
        self.assertEqual(sum(1 for r in opt_rows if r.get("judge_cache_hit") is False), 25)
        for r in opt_rows:
            if r.get("judge_cache_hit"):
                self.assertEqual(r["judge_usage"], {})
                self.assertEqual(r["judge_latency_s"], 0.0)
        stats = cache.stats()
        self.assertEqual(stats["hits"], 65)
        self.assertEqual(stats["misses"], 25)
        self.assertEqual(stats["stores"], 25)
        self.assertLess(opt_wall_s, base_wall_s * 0.55, f"expected speedup: opt={opt_wall_s:.3f}s vs base={base_wall_s:.3f}s")

    def test_zero_false_hits_on_protocol_prompt_model_or_answer_change(self) -> None:
        cache = AnswerHashJudgeCache()
        rec = _make_record("t-iso", {"question": "What is 2+2?"}, {"answer": "4"})

        def judge_reply(_tid: str, _prompt: str) -> tuple[str, str]:
            return '{"verdict": "CORRECT"}', "stop"

        # Baseline call (miss -> stored)
        j1, s1 = _make_judge_handle(judge_reply, config_id="j1", fingerprint="fp-judge-1")
        ctx = RunContext(self.root, self.root / "state", max_output_tokens=2048, judge=j1, options={"judge_cache": cache})
        r1 = self.kind.grade(ctx, self.entry, rec, "FINAL: 4")
        self.assertFalse(r1["judge_cache_hit"])
        self.assertEqual(s1["calls"], 1)

        # Identical second call -> HIT
        r1_hit = self.kind.grade(ctx, self.entry, rec, "FINAL: 4")
        self.assertTrue(r1_hit["judge_cache_hit"])
        self.assertEqual(s1["calls"], 1)

        # 1) Change task_protocol_hash (max_output_tokens changes) -> MUST MISS
        ctx_proto = RunContext(self.root, self.root / "state", max_output_tokens=4096, judge=j1, options={"judge_cache": cache})
        r_proto = self.kind.grade(ctx_proto, self.entry, rec, "FINAL: 4")
        self.assertFalse(r_proto["judge_cache_hit"])
        self.assertEqual(s1["calls"], 2)

        # 2) Change explicit task_protocol_hash option -> MUST MISS
        ctx_proto2 = RunContext(
            self.root, self.root / "state", max_output_tokens=2048, judge=j1,
            options={"judge_cache": cache, "task_protocol_hash": "custom-proto-v2"},
        )
        r_proto2 = self.kind.grade(ctx_proto2, self.entry, rec, "FINAL: 4")
        self.assertFalse(r_proto2["judge_cache_hit"])
        self.assertEqual(s1["calls"], 3)

        # 3) Change judge_model_config_fingerprint -> MUST MISS
        j2, s2 = _make_judge_handle(judge_reply, config_id="j2", fingerprint="fp-judge-2")
        ctx_j2 = RunContext(self.root, self.root / "state", max_output_tokens=2048, judge=j2, options={"judge_cache": cache})
        r_j2 = self.kind.grade(ctx_j2, self.entry, rec, "FINAL: 4")
        self.assertFalse(r_j2["judge_cache_hit"])
        self.assertEqual(s2["calls"], 1)

        # 4) Change judge_prompt_sha256 (different template) -> MUST MISS
        tpl2 = self.root / "judge2.txt"
        tpl2.write_text("STRICT JUDGE\nQ: {question}\nGold: {target}\nAns: {predicted_answer}", encoding="utf-8")
        entry_tpl2 = json.loads(json.dumps(self.entry))
        entry_tpl2["composition"]["grader"]["template"] = {"source": "file:judge2.txt", "sha256": sha(tpl2.read_bytes())}
        r_tpl2 = self.kind.grade(ctx, entry_tpl2, rec, "FINAL: 4")
        self.assertFalse(r_tpl2["judge_cache_hit"])
        self.assertEqual(s1["calls"], 4)

        # 5) Change answer_hash -> MUST MISS
        r_ans = self.kind.grade(ctx, self.entry, rec, "FINAL: 5")
        self.assertFalse(r_ans["judge_cache_hit"])
        self.assertEqual(s1["calls"], 5)

        # 6) Change task_id -> MUST MISS
        rec_other = _make_record("t-iso-2", {"question": "What is 2+2?"}, {"answer": "4"})
        r_tid = self.kind.grade(ctx, self.entry, rec_other, "FINAL: 4")
        self.assertFalse(r_tid["judge_cache_hit"])
        self.assertEqual(s1["calls"], 6)

    def test_nondeterministic_judge_bypasses_cache_and_errors_never_cached(self) -> None:
        cache = AnswerHashJudgeCache()
        rec = _make_record("t-det", {"question": "Q?"}, {"answer": "A"})

        # Non-zero temperature -> deterministic check returns False -> always bypasses cache
        j_stoch, s_stoch = _make_judge_handle(lambda _t, _p: ('{"verdict": "CORRECT"}', "stop"), temperature=0.7)
        self.assertFalse(is_deterministic_judge(j_stoch))
        ctx_stoch = RunContext(self.root, self.root / "state", judge=j_stoch, options={"judge_cache": cache})
        r1 = self.kind.grade(ctx_stoch, self.entry, rec, "FINAL: A")
        r2 = self.kind.grade(ctx_stoch, self.entry, rec, "FINAL: A")
        self.assertFalse(r1["judge_cache_hit"])
        self.assertFalse(r2["judge_cache_hit"])
        self.assertEqual(s_stoch["calls"], 2)
        self.assertEqual(cache.stats()["bypasses"], 2)

        # Explicit temperature=0.0 IS deterministic
        j_det, _ = _make_judge_handle(lambda _t, _p: ('{"verdict": "CORRECT"}', "stop"), temperature=0.0)
        self.assertTrue(is_deterministic_judge(j_det))

        # Unscored / unparsed / truncated verdicts are NEVER cached
        outcomes = iter([("unparseable", "stop"), ('{"verdict": "CORRECT"}', "length"), ('{"verdict": "CORRECT"}', "stop")])
        j_err, s_err = _make_judge_handle(lambda _t, _p: next(outcomes), temperature=0.0)
        ctx_err = RunContext(self.root, self.root / "state", judge=j_err, options={"judge_cache": cache})
        e1 = self.kind.grade(ctx_err, self.entry, rec, "FINAL: A")
        self.assertIsNone(e1["passed"])
        self.assertEqual(e1["judge_status"], "judge_unparsed")
        e2 = self.kind.grade(ctx_err, self.entry, rec, "FINAL: A")
        self.assertIsNone(e2["passed"])
        self.assertEqual(e2["judge_status"], "judge_truncated")
        e3 = self.kind.grade(ctx_err, self.entry, rec, "FINAL: A")
        self.assertTrue(e3["passed"])
        self.assertFalse(e3["judge_cache_hit"])
        self.assertEqual(s_err["calls"], 3)
        # Now clean verdict IS cached
        e4 = self.kind.grade(ctx_err, self.entry, rec, "FINAL: A")
        self.assertTrue(e4["passed"])
        self.assertTrue(e4["judge_cache_hit"])
        self.assertEqual(s_err["calls"], 3)

    def test_thread_safety_singleflight_and_disk_persistence_zero_leak(self) -> None:
        disk_path = self.root / "cache" / "judge_cache.jsonl"
        cache = AnswerHashJudgeCache(disk_path)
        rec = _make_record("t-conc", {"question": "Secret prompt text"}, {"answer": "Secret gold text"})

        def slow_judge(_tid: str, _prompt: str) -> tuple[str, str]:
            time.sleep(0.06)
            return '{"verdict": "CORRECT", "reason": "Secret judge rationale"}', "stop"

        j, state = _make_judge_handle(slow_judge)
        ctx = RunContext(
            self.root, self.root / "state", judge=j,
            options={"judge_cache": cache, "keep_answers": True},
        )

        # 16 concurrent threads grade the exact same answer simultaneously -> single-flight fires ONLY 1 judge call!
        with ThreadPoolExecutor(max_workers=16) as pool:
            futs = [pool.submit(self.kind.grade, ctx, self.entry, rec, "FINAL: Secret candidate") for _ in range(16)]
            results = [f.result() for f in as_completed(futs)]

        self.assertEqual(state["calls"], 1)
        self.assertEqual(sum(1 for r in results if r["passed"] is True), 16)
        self.assertEqual(sum(1 for r in results if r.get("judge_cache_hit") is True), 15)
        self.assertGreaterEqual(cache.stats()["singleflight_hits"], 1)

        # Disk JSONL must be strictly pointer/hash/verdict-only (ZERO raw payload leakage!)
        raw_disk = disk_path.read_text(encoding="utf-8")
        self.assertIn(JUDGE_CACHE_SCHEMA, raw_disk)
        for secret in ("Secret prompt text", "Secret gold text", "Secret candidate", "Secret judge rationale"):
            self.assertNotIn(secret, raw_disk)

        # Reload into a brand-new cache instance from disk -> instant cache hit with 0 judge calls!
        reloaded = AnswerHashJudgeCache(disk_path)
        self.assertEqual(reloaded.stats()["disk_loaded"], 1)
        j_reload, state_reload = _make_judge_handle(slow_judge)
        ctx_reload = RunContext(self.root, self.root / "state", judge=j_reload, options={"judge_cache": reloaded})
        hit = self.kind.grade(ctx_reload, self.entry, rec, "FINAL: Secret candidate")
        self.assertTrue(hit["passed"])
        self.assertTrue(hit["judge_cache_hit"])
        self.assertEqual(hit["judge_usage"], {})
        self.assertEqual(state_reload["calls"], 0)

    def test_rubric_and_pairwise_judge_memoization(self) -> None:
        rubric_tpl = self.root / "rubric.txt"
        rubric_tpl.write_text("Q: {question}\nR: {rubric}\nA: {predicted_answer}\nYES/NO", encoding="utf-8")
        rubric_entry = {
            "benchmark_id": "rba-rubric",
            "provenance": "upstream",
            "task_kind": "composed",
            "tasks": "tasks.jsonl",
            "roles": {"judge": {}},
            "composition": {
                "answer": {"extract": "whole"},
                "grader": {
                    "type": "rubric-judge",
                    "template": {"source": "file:rubric.txt", "sha256": sha(rubric_tpl.read_bytes())},
                    "threshold": 0.5,
                },
            },
        }
        rec = _make_record("rb-1", {"question": "Advise"}, {"rubrics": [{"text": "c1", "weight": 1}, {"text": "c2", "weight": 1}]})
        cache = AnswerHashJudgeCache()
        j, st = _make_judge_handle(lambda tid, _p: ("YES" if tid.endswith("#0") else "NO", "stop"))
        ctx = RunContext(self.root, self.root / "state", judge=j, options={"judge_cache": cache})
        g1 = self.kind.grade(ctx, rubric_entry, rec, "Take rest.")
        g2 = self.kind.grade(ctx, rubric_entry, rec, "Take rest.")
        self.assertEqual(st["calls"], 2)  # 2 rubric criteria on first call, 0 on second!
        self.assertFalse(g1["judge_cache_hit"])
        self.assertTrue(g2["judge_cache_hit"])
        self.assertEqual(g1["score"], g2["score"])
        self.assertEqual(g1["passed"], g2["passed"])

        # Pairwise judge
        pair_tpl = self.root / "pair.txt"
        pair_tpl.write_text("Q: {question}\nA: {response_a}\nB: {response_b}", encoding="utf-8")
        pair_entry = {
            "benchmark_id": "rba-pair",
            "provenance": "upstream",
            "task_kind": "composed",
            "tasks": "tasks.jsonl",
            "roles": {"judge": {}},
            "composition": {
                "answer": {"extract": "whole"},
                "grader": {
                    "type": "pairwise-judge",
                    "template": {"source": "file:pair.txt", "sha256": sha(pair_tpl.read_bytes())},
                },
            },
        }
        prec = _make_record("pw-1", {"question": "Draft"}, {"answer": "Expert draft"})
        jp, stp = _make_judge_handle(lambda tid, _p: ("A" if tid.endswith("#0") else "B", "stop"))
        ctxp = RunContext(self.root, self.root / "state", judge=jp, options={"judge_cache": cache})
        p1 = self.kind.grade(ctxp, pair_entry, prec, "Candidate draft")
        p2 = self.kind.grade(ctxp, pair_entry, prec, "Candidate draft")
        self.assertEqual(stp["calls"], 2)
        self.assertTrue(p2["judge_cache_hit"])
        self.assertEqual(p1["passed"], p2["passed"])
        self.assertEqual(p1["score"], p2["score"])

        # Direct JudgeCacheKey validation
        bad_key = JudgeCacheKey(task_protocol_hash="", judge_model_config_fingerprint="f", judge_prompt_sha256="p", answer_hash="a")
        self.assertFalse(bad_key.is_valid())
        self.assertEqual(hash_answer("  hi \r\n", mode="strip"), hash_answer("hi", mode="strip"))
        self.assertNotEqual(hash_answer("  hi ", mode="exact"), hash_answer("hi", mode="exact"))


class TestDecoupledSchedulerAndStragglerGuard(unittest.TestCase):
    def test_decoupled_pipeline_equivalence_nonblocking_flush_and_speedup(self) -> None:
        """Fast tasks finish grading and flush while stragglers are still generating; bit-exact results."""
        # 12 tasks: indices 0, 1 are heavy model stragglers (0.35s); indices 2..11 are fast (0.02s gen + 0.04s grade).
        items = [
            {"id": i, "gen_s": 0.35 if i < 2 else 0.02, "grade_s": 0.04, "expect": (i % 2 == 0)}
            for i in range(12)
        ]

        def gen_fn(item: dict) -> dict:
            time.sleep(item["gen_s"])
            return {"task_id": f"t-{item['id']}", "answer": "yes" if item["expect"] else "no"}

        def grade_fn(item: dict, gen_out: dict) -> dict:
            time.sleep(item["grade_s"])
            return {
                "task_id": gen_out["task_id"],
                "status": "model_response",
                "passed": gen_out["answer"] == "yes",
                "score": 1.0 if gen_out["answer"] == "yes" else 0.0,
            }

        # Coupled baseline with jobs=2 (mimicking small --jobs pool where stragglers at 0,1 cause HOL blocking)
        t_base0 = time.perf_counter()
        coupled_flushes: list[tuple[int, float]] = []
        coupled_lock = threading.Lock()

        def coupled_run(item: dict) -> dict:
            out = grade_fn(item, gen_fn(item))
            with coupled_lock:
                coupled_flushes.append((item["id"], time.perf_counter() - t_base0))
            return out

        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = {pool.submit(coupled_run, it): idx for idx, it in enumerate(items)}
            coupled_map = {futs[f]: f.result() for f in as_completed(futs)}
        coupled_rows = [coupled_map[i] for i in range(len(items))]
        coupled_wall = time.perf_counter() - t_base0

        # Decoupled pipeline: model_jobs=4, grade_jobs=4 (lossless — NO timeout!)
        decoupled_flushes: list[tuple[int, float]] = []
        pipeline = DecoupledEvalPipeline(model_jobs=4, grade_jobs=4)
        t_opt0 = time.perf_counter()
        decoupled_rows = pipeline.execute(
            items,
            generate_fn=gen_fn,
            grade_fn=grade_fn,
            on_result=lambda idx, _row: decoupled_flushes.append((idx, time.perf_counter() - t_opt0)),
        )
        decoupled_wall = time.perf_counter() - t_opt0

        # 1) 100% bit-for-bit identical output rows in deterministic order [0..11]
        self.assertEqual(coupled_rows, decoupled_rows)

        # 2) Non-blocking flush proof: fast tasks flush WELL BEFORE stragglers (0, 1) complete at 0.35s
        fast_flushes = [t for idx, t in decoupled_flushes if idx >= 2]
        straggler_flushes = [t for idx, t in decoupled_flushes if idx < 2]
        self.assertEqual(len(fast_flushes), 10)
        self.assertLess(max(fast_flushes), min(straggler_flushes))
        self.assertLess(pipeline.last_stats["first_flush_s"], 0.15)
        self.assertLess(decoupled_wall, coupled_wall * 0.72, f"decoupled={decoupled_wall:.3f}s vs coupled={coupled_wall:.3f}s")

    def test_straggler_timeout_preserves_unscored_invariant_and_accelerates_batch(self) -> None:
        """Bounded straggler timeout emits passed=None (unscored, retry_on_resume=True) and yields >2.5x speedup."""
        # 12 tasks: 2 runaway stragglers (0.60s) + 10 fast normal tasks (0.02s gen + 0.01s grade).
        items = [{"id": i, "gen_s": 0.60 if i < 2 else 0.02} for i in range(12)]

        def gen_fn(item: dict) -> str:
            time.sleep(item["gen_s"])
            return f"ok-{item['id']}"

        def grade_fn(item: dict, text: str) -> dict:
            time.sleep(0.01)
            return {"task_id": f"t-{item['id']}", "status": "model_response", "passed": True, "text_len": len(text)}

        # Unbounded baseline (jobs=4, no timeout -> waits for 0.60s stragglers)
        p_base = DecoupledEvalPipeline(model_jobs=4, grade_jobs=4)
        t0 = time.perf_counter()
        base_rows = p_base.execute(items, generate_fn=gen_fn, grade_fn=grade_fn)
        base_wall = time.perf_counter() - t0

        # Guarded pipeline with bounded request_timeout_s=0.14s
        guard = StragglerGuard(request_timeout_s=0.14)
        p_opt = DecoupledEvalPipeline(model_jobs=4, grade_jobs=4, straggler_guard=guard)
        t1 = time.perf_counter()
        opt_rows = p_opt.execute(items, generate_fn=gen_fn, grade_fn=grade_fn)
        opt_wall = time.perf_counter() - t1

        self.assertEqual(len(base_rows), 12)
        self.assertEqual(len(opt_rows), 12)
        # Stragglers (0, 1) timed out cleanly as UNSCORED (passed=None, NEVER False!)
        for idx in (0, 1):
            row = opt_rows[idx]
            self.assertIsNone(row["passed"])
            self.assertEqual(row["status"], "timeout")
            self.assertTrue(row["timed_out"])
            GradeResult.validate_run_row(row)
            self.assertTrue(retry_on_resume(row))
        # Healthy tasks (2..11) are 100% identical to baseline
        self.assertEqual(opt_rows[2:], base_rows[2:])
        self.assertEqual(p_opt.last_stats["timeouts"], 2)
        self.assertEqual(p_opt.last_stats["completed"], 10)
        self.assertLess(opt_wall, base_wall * 0.45, f"guarded={opt_wall:.3f}s vs unguarded={base_wall:.3f}s")

    def test_adaptive_straggler_timeout_and_hedged_retry(self) -> None:
        # Adaptive timeout: after 5 samples around 0.02s, multiplier=4.0 -> ~0.08s
        guard = StragglerGuard(adaptive_multiplier=4.0, min_samples=5, min_timeout_s=0.05, max_timeout_s=0.5)
        self.assertIsNone(guard.effective_timeout_s())
        for _ in range(5):
            guard.run(lambda: (time.sleep(0.02), "ok")[1])
        eff = guard.effective_timeout_s()
        self.assertIsNotNone(eff)
        self.assertGreaterEqual(eff, 0.05)
        self.assertLess(eff, 0.25)

        with self.assertRaises(StragglerTimeoutError):
            guard.run(lambda: time.sleep(0.40))
        self.assertEqual(guard.stats()["timeouts"], 1)

        # Hedged retry: primary stalls 0.40s, hedge launches at 0.04s and finishes in 0.01s
        hedge_guard = StragglerGuard(request_timeout_s=0.50, hedge_after_s=0.04, max_hedge_rate=0.5)
        attempt_counter = {"n": 0, "lock": threading.Lock()}

        def flaky_primary() -> str:
            with attempt_counter["lock"]:
                attempt_counter["n"] += 1
                n = attempt_counter["n"]
            if n == 1:
                time.sleep(0.40)
                return "primary-late"
            time.sleep(0.01)
            return "hedge-fast"

        t0 = time.perf_counter()
        result = hedge_guard.run(flaky_primary, hedgeable=True)
        elapsed = time.perf_counter() - t0
        self.assertEqual(result, "hedge-fast")
        self.assertLess(elapsed, 0.20)
        self.assertEqual(hedge_guard.stats()["hedges_launched"], 1)
        self.assertEqual(hedge_guard.stats()["hedge_wins"], 1)

    def test_adaptive_aimd_backoff_does_not_freeze_healthy_lanes(self) -> None:
        registry = AdaptiveAIMDRegistry(
            default_max_concurrency=8,
            min_concurrency=1,
            decrease_factor=0.5,
            increase_window=2,
            backoff_base_s=0.04,
            backoff_max_s=0.20,
        )
        lane_throttled = registry.for_lane("provider-a")
        lane_healthy = registry.for_lane("provider-b")

        # 429 on lane A cuts its effective concurrency 8 -> 4 -> 2 and starts a short cooldown
        d1 = lane_throttled.record_throttle("rate_limited")
        self.assertEqual(lane_throttled.effective_limit, 4)
        self.assertAlmostEqual(d1, 0.04, places=3)
        d2 = lane_throttled.record_throttle("rate_limited")
        self.assertEqual(lane_throttled.effective_limit, 2)
        self.assertAlmostEqual(d2, 0.08, places=3)

        # Meanwhile lane B stays at full concurrency=8 with ZERO cooldown wait!
        t0 = time.perf_counter()
        with lane_healthy.acquire() as lim:
            self.assertEqual(lim, 8)
            lane_healthy.record_success(0.01)
        self.assertLess(time.perf_counter() - t0, 0.03)
        self.assertEqual(lane_healthy.stats()["cooldown_waits"], 0)

        # Additive recovery on lane A after clean completions (2 successes -> +1)
        lane_throttled.record_success()
        self.assertEqual(lane_throttled.effective_limit, 2)
        lane_throttled.record_success()
        self.assertEqual(lane_throttled.effective_limit, 3)
        lane_throttled.record_success()
        lane_throttled.record_success()
        self.assertEqual(lane_throttled.effective_limit, 4)

        # Direct controller validation
        ctrl = AdaptiveAIMDController(4, min_concurrency=1, backoff_base_s=0.0)
        ctrl.record_server_error("api_error")
        self.assertEqual(ctrl.effective_limit, 3)


class TestPerBenchmarkQuarantine(unittest.TestCase):
    def _row(self, bid: str, tid: str, passed, *, status: str = "model_response", model: str = "m1") -> dict:
        return {
            "benchmark_id": bid,
            "task_id": tid,
            "model_config_id": model,
            "attempt": 0,
            "status": status,
            "passed": passed,
        }

    def test_single_benchmark_quota_drop_rc43_quarantines_while_peers_proceed(self) -> None:
        benchmarks = ["bench-ok-1", "bench-quota-drop", "bench-ok-2", "bench-ok-3"]
        quarantined_events: list[dict] = []

        def run_bench(bid: str) -> BenchmarkOutcome:
            if bid == "bench-quota-drop":
                return BenchmarkOutcome(
                    rows=[self._row(bid, "t0", False)],
                    exit_code=QUOTA_DROP_EXIT_CODE,
                    quota_drop_alerts=[{"provider": "codex", "window": "5h", "drop_pct": 22.5, "threshold_pct": 15.0}],
                )
            return BenchmarkOutcome(
                rows=[self._row(bid, "t0", True), self._row(bid, "t1", False)],
                exit_code=0,
            )

        res = run_multi_benchmark_batch(
            benchmarks,
            run_bench,
            policy=QuarantinePolicy(quarantine_on_quota_drop=True),
            on_quarantine=quarantined_events.append,
        )
        self.assertEqual(res["exit_code"], 0)
        self.assertFalse(res["halted"])
        self.assertEqual(res["skipped_due_to_halt"], [])
        self.assertEqual(res["quarantine_report"]["schema"], QUARANTINE_SCHEMA)
        self.assertEqual(res["quarantine_report"]["healthy_benchmarks"], ["bench-ok-1", "bench-ok-2", "bench-ok-3"])
        self.assertEqual([q["benchmark_id"] for q in res["quarantine_report"]["quarantined"]], ["bench-quota-drop"])
        self.assertEqual(res["quarantine_report"]["quarantined"][0]["reason"], "rapid_quota_drop")
        self.assertEqual(res["quarantine_report"]["quarantined"][0]["source_exit_code"], QUOTA_DROP_EXIT_CODE)
        self.assertEqual(len(quarantined_events), 1)
        # All 6 rows from the 3 healthy benchmarks preserved cleanly
        self.assertEqual(len(res["healthy_rows"]), 6)
        self.assertEqual(sorted({r["benchmark_id"] for r in res["healthy_rows"]}), ["bench-ok-1", "bench-ok-2", "bench-ok-3"])

    def test_single_benchmark_transient_model_error_quarantine(self) -> None:
        benchmarks = ["bench-healthy", "bench-flaky-errors", "bench-healthy-2"]

        def run_bench(bid: str) -> BenchmarkOutcome:
            if bid == "bench-flaky-errors":
                return BenchmarkOutcome(
                    rows=[
                        self._row(bid, f"t{i}", None, status="model_error")
                        for i in range(4)
                    ],
                    exit_code=1,
                )
            return BenchmarkOutcome(
                rows=[self._row(bid, "t0", True), self._row(bid, "t1", False)],
                exit_code=0,
            )

        res = run_multi_benchmark_batch(
            benchmarks,
            run_bench,
            policy=QuarantinePolicy(max_error_rate=0.5, min_tasks=3, max_consecutive_errors=5),
        )
        self.assertFalse(res["halted"])
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["quarantine_report"]["healthy_benchmarks"], ["bench-healthy", "bench-healthy-2"])
        self.assertEqual(len(res["quarantine_report"]["quarantined"]), 1)
        q = res["quarantine_report"]["quarantined"][0]
        self.assertEqual(q["benchmark_id"], "bench-flaky-errors")
        self.assertEqual(q["reason"], "excessive_transient_error_rate")
        self.assertEqual(q["error_rate"], 1.0)
        self.assertEqual(q["status_counts"], {"model_error": 4})

    def test_hard_policy_and_forbidden_account_still_halt_immediately(self) -> None:
        # 1) Forbidden account (rc=42) -> MUST halt immediately, never quarantine!
        executed: list[str] = []

        def run_forbidden(bid: str) -> BenchmarkOutcome:
            executed.append(bid)
            if bid == "bench-2":
                return BenchmarkOutcome(
                    rows=[],
                    exit_code=FORBIDDEN_ACCOUNT_EXIT_CODE,
                    policy_violations=[{"account": "codex:forbidden@example.com", "metric": "last_served_at_changed"}],
                )
            return BenchmarkOutcome(rows=[self._row(bid, "t0", True)], exit_code=0)

        res42 = run_multi_benchmark_batch(["bench-1", "bench-2", "bench-3"], run_forbidden)
        self.assertTrue(res42["halted"])
        self.assertEqual(res42["exit_code"], FORBIDDEN_ACCOUNT_EXIT_CODE)
        self.assertEqual(res42["halt_reason"], "forbidden_account_used")
        self.assertEqual(executed, ["bench-1", "bench-2"])
        self.assertEqual(res42["skipped_due_to_halt"], ["bench-3"])
        self.assertEqual(res42["quarantine_report"]["quarantined"], [])

        # 2) Hard policy / auth error row -> MUST halt immediately (rc=44), never quarantine!
        executed_pol: list[str] = []

        def run_policy(bid: str) -> BenchmarkOutcome:
            executed_pol.append(bid)
            if bid == "bench-policy":
                return BenchmarkOutcome(
                    rows=[self._row(bid, "t0", None, status="upstream_policy_refusal")],
                    exit_code=1,
                )
            return BenchmarkOutcome(rows=[self._row(bid, "t0", True)], exit_code=0)

        res44 = run_multi_benchmark_batch(["bench-a", "bench-policy", "bench-c"], run_policy)
        self.assertTrue(res44["halted"])
        self.assertEqual(res44["exit_code"], POLICY_HALT_EXIT_CODE)
        self.assertEqual(res44["halt_reason"], "upstream_policy_refusal")
        self.assertEqual(executed_pol, ["bench-a", "bench-policy"])
        self.assertEqual(res44["skipped_due_to_halt"], ["bench-c"])

    def test_lane_wide_outage_cap_escalates_to_halt(self) -> None:
        breaker = BenchmarkCircuitBreaker(QuarantinePolicy(max_quarantined_benchmarks=2))
        d1 = breaker.evaluate_benchmark("b1", [], exit_code=QUOTA_DROP_EXIT_CODE)
        self.assertEqual(d1["action"], "quarantine")
        self.assertFalse(breaker.halted)
        d2 = breaker.evaluate_benchmark("b2", [], exit_code=QUOTA_DROP_EXIT_CODE)
        self.assertEqual(d2["action"], "halt")
        self.assertEqual(d2["reason"], "lane_wide_outage")
        self.assertTrue(breaker.halted)

    def test_cascade_filter_and_cli_quarantine_integration(self) -> None:
        rows = [
            # Healthy benchmark: t0 solved (dropped), t1 failed (kept)
            self._row("bench-healthy", "t0", True),
            self._row("bench-healthy", "t1", False),
            # Unhealthy benchmark: 4 consecutive model_error rows -> quarantined
            self._row("bench-broken", "t0", None, status="model_error"),
            self._row("bench-broken", "t1", None, status="model_error"),
            self._row("bench-broken", "t2", None, status="model_error"),
            self._row("bench-broken", "t3", None, status="model_error"),
        ]

        # Default cascade_filter (no quarantine_policy): 100% backward compatible
        plan_default = cascade_filter(rows, models=["m1"])
        self.assertNotIn("quarantine", plan_default)
        self.assertEqual(plan_default["only_tasks"]["bench-healthy"], ["t1"])
        self.assertEqual(len(plan_default["only_tasks"]["bench-broken"]), 4)

        # With quarantine_policy: bench-broken is quarantined & dropped from frontier only_tasks; bench-healthy unchanged
        plan_q = cascade_filter(
            rows,
            models=["m1"],
            quarantine_policy=QuarantinePolicy(max_error_rate=0.5, min_tasks=3),
        )
        self.assertEqual(plan_q["only_tasks"], {"bench-healthy": ["t1"]})
        self.assertEqual(plan_q["summary"]["quarantined_benchmarks"], 1)
        self.assertEqual(plan_q["summary"]["dropped_quarantined"], 4)
        self.assertEqual(plan_q["quarantine"]["schema"], QUARANTINE_SCHEMA)
        self.assertEqual(plan_q["quarantine"]["healthy_benchmarks"], ["bench-healthy"])
        self.assertEqual([q["benchmark_id"] for q in plan_q["quarantine"]["quarantined"]], ["bench-broken"])

        # Hard auth_error raises CascadeHardHaltError instead of quarantining
        rows_auth = rows + [self._row("bench-auth", "t0", None, status="auth_error")]
        with self.assertRaises(CascadeHardHaltError) as ctx:
            cascade_filter(rows_auth, models=["m1"], quarantine_policy=QuarantinePolicy())
        self.assertEqual(ctx.exception.exit_code, POLICY_HALT_EXIT_CODE)
        self.assertEqual(ctx.exception.reason, "auth_error")

        # CLI wiring test: `dynbench sota cascade --quarantine-max-error-rate 0.5 --quarantine-report ...`
        from dynbench.cli.main import parser as build_parser
        from dynbench.setup.cli import run_sota

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            jpath = tdir / "cheap.jsonl"
            jpath.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            out_plan = tdir / "plan.json"
            out_q = tdir / "quarantine.json"
            cli_parser = build_parser()
            args = cli_parser.parse_args([
                "sota", "cascade",
                "--journal", str(jpath),
                "--models", "m1",
                "--quarantine-max-error-rate", "0.5",
                "--quarantine-min-tasks", "3",
                "--quarantine-report", str(out_q),
                "--output", str(out_plan),
            ])
            rc = run_sota(args)
            self.assertEqual(rc, 0)
            saved_plan = json.loads(out_plan.read_text(encoding="utf-8"))
            saved_q = json.loads(out_q.read_text(encoding="utf-8"))
            self.assertEqual(saved_plan["only_tasks"], {"bench-healthy": ["t1"]})
            self.assertEqual(saved_q["schema"], QUARANTINE_SCHEMA)
            self.assertEqual([q["benchmark_id"] for q in saved_q["quarantined"]], ["bench-broken"])

            # CLI hard-halt returns POLICY_HALT_EXIT_CODE (44) and writes halt report
            j_auth = tdir / "auth.jsonl"
            j_auth.write_text("".join(json.dumps(r) + "\n" for r in rows_auth), encoding="utf-8")
            out_halt = tdir / "halt.json"
            args_halt = cli_parser.parse_args([
                "sota", "cascade",
                "--journal", str(j_auth),
                "--models", "m1",
                "--quarantine-max-error-rate", "0.5",
                "--quarantine-report", str(out_halt),
            ])
            rc_halt = run_sota(args_halt)
            self.assertEqual(rc_halt, POLICY_HALT_EXIT_CODE)
            saved_halt = json.loads(out_halt.read_text(encoding="utf-8"))
            self.assertTrue(saved_halt["halted"])
            self.assertEqual(saved_halt["halt_reason"], "auth_error")


if __name__ == "__main__":
    unittest.main()
