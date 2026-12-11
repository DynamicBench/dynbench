"""Equivalence, safety, and speedup tests for fused ContainerPool post-exec and parallel rubric/pairwise judges."""
from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from dynbench.benchmarks.base import ModelHandle, RunContext
from dynbench.compose.judges import pairwise_judge, rubric_judge
from dynbench.core.layer_contracts import ContainerBaseSpec
from dynbench.core.models import ModelResponse
from dynbench.execution.pool import ContainerPool, _POST_EXEC_VERIFY_READ_SCRUB_PY


class FusedContainerPoolTests(unittest.TestCase):
    def test_fused_post_exec_script_compiles_and_uses_three_execs_per_job(self) -> None:
        compile(_POST_EXEC_VERIFY_READ_SCRUB_PY, "<pool_fused_post>", "exec")
        self.assertIn("O_NOFOLLOW", _POST_EXEC_VERIFY_READ_SCRUB_PY)
        self.assertIn("keeper_seen", _POST_EXEC_VERIFY_READ_SCRUB_PY)
        self.assertIn("os.setuid(uid)", _POST_EXEC_VERIFY_READ_SCRUB_PY)

        exec_calls: list[list[str]] = []
        inspect_calls = 0

        def fake_run(cmd, **kwargs):
            nonlocal inspect_calls
            if cmd[:3] == ["docker", "image", "inspect"]:
                inspect_calls += 1
                if "--format={{json .Config.Entrypoint}}" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, '["python3", "/opt/script_grader.py"]\n', "")
                return subprocess.CompletedProcess(cmd, 0, "sha256:" + "a" * 64 + "\n", "")
            if cmd[:2] == ["docker", "run"]:
                return subprocess.CompletedProcess(cmd, 0, "cid\n", "")
            if cmd[:2] == ["docker", "exec"]:
                exec_calls.append(list(cmd))
                if any("result.json" in str(a) for a in cmd):
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"passed": True, "score": 1.0, "error": None}).encode("utf-8"), b"",
                    )
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        spec = ContainerBaseSpec(image="dynbench/control-arena@sha256:" + "a" * 64)
        with ContainerPool(max_per_image=2, run=fake_run) as pool:
            r1 = pool.execute_stateless(spec, {"script": "pass"}, task_id="t1", timeout=30)
            r2 = pool.execute_stateless(spec, {"script": "pass"}, task_id="t2", timeout=30)
            self.assertEqual(r1["status"], "completed")
            self.assertEqual(r2["status"], "completed")
            self.assertTrue(r2["pool_reused"])
        # Exactly 3 docker exec calls per job (prep + entrypoint + fused verify/read/scrub) = 6 total.
        self.assertEqual(len(exec_calls), 6)
        # Fused post-exec matches image's python3 binary.
        post_calls = [c for c in exec_calls if any("result.json" in str(a) for a in c)]
        self.assertEqual(len(post_calls), 2)
        for c in post_calls:
            self.assertIn("python3", c)

    def test_fused_post_exec_evicts_on_stray_oversize_and_dirty_scrub(self) -> None:
        mode = {"rc": 0}

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["docker", "image", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, "sha256:" + "b" * 64 + "\n", "")
            if cmd[:2] == ["docker", "exec"] and any("result.json" in str(a) for a in cmd):
                payload = json.dumps({"passed": True, "score": 1.0, "error": None}).encode("utf-8")
                return subprocess.CompletedProcess(cmd, mode["rc"], payload if mode["rc"] in (0, 12) else b"", b"")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        spec = ContainerBaseSpec(image="dynbench/script-grader@sha256:" + "b" * 64)
        with ContainerPool(max_per_image=2, run=fake_run) as pool:
            # rc=10: stray process -> protocol_error + evicted
            mode["rc"] = 10
            r_stray = pool.execute_stateless(spec, {"script": "x"}, task_id="t-stray", timeout=30)
            self.assertEqual(r_stray["status"], "protocol_error")
            self.assertIn("stray background process", r_stray["stderr"])
            self.assertEqual(pool.stats()["evicted"], 1)

            # rc=11: missing/symlink/oversize result -> protocol_error + evicted
            mode["rc"] = 11
            r_bad = pool.execute_stateless(spec, {"script": "x"}, task_id="t-bad", timeout=30)
            self.assertEqual(r_bad["status"], "protocol_error")
            self.assertEqual(pool.stats()["evicted"], 2)

            # rc=12: valid result read, but scrub left files -> completed result returned AND container evicted
            mode["rc"] = 12
            r_dirty = pool.execute_stateless(spec, {"script": "x"}, task_id="t-dirty", timeout=30)
            self.assertEqual(r_dirty["status"], "completed")
            self.assertTrue(r_dirty["result"]["passed"])
            self.assertEqual(pool.stats()["evicted"], 3)
            self.assertEqual(pool.stats()["live"], 0)


class ParallelJudgeTests(unittest.TestCase):
    def _make_ctx(self, reply_fn, *, grade_jobs: int | None = None, rubric_jobs: int | None = None) -> RunContext:
        class _Adapter:
            def generate(self, task_input, spec, seed):
                text = reply_fn(task_input.task_id, task_input.question)
                return ModelResponse(
                    text=text,
                    returned_model="fast-judge-v1",
                    usage={"input_tokens": 10, "output_tokens": 2},
                    finish_reason="stop",
                )

        handle = ModelHandle(
            endpoint=SimpleNamespace(config_id="fast-judge", model_name="fast-judge-v1"),
            adapter=_Adapter(),
            fingerprint="f" * 64,
        )
        opts = {}
        if grade_jobs is not None:
            opts["grade_jobs"] = grade_jobs
        if rubric_jobs is not None:
            opts["rubric_jobs"] = rubric_jobs
        return RunContext(Path("."), Path(tempfile.gettempdir()), judge=handle, options=opts)

    def test_parallel_rubric_judge_equivalence_and_speedup(self) -> None:
        rubrics = [
            {"text": f"criterion_{i}", "weight": 2.0 if i % 2 == 0 else -1.0}
            for i in range(8)
        ]
        reference = {"rubrics": rubrics}
        payload = {"question": "Patient asks about symptoms."}
        options = {"mode": "per-item", "threshold": 0.5, "verdict": {"format": "word", "pass": ["YES"], "fail": ["NO"]}}
        template = "Q: {question}\nA: {predicted_answer}\nR: {rubric}\nYES or NO?"

        def reply_fn(tid: str, prompt: str) -> str:
            time.sleep(0.06)
            idx = int(tid.rsplit("#", 1)[1])
            return "YES" if idx in (0, 2, 4, 6) else "NO"

        ctx_seq = self._make_ctx(reply_fn, grade_jobs=1)
        t0 = time.perf_counter()
        res_seq = rubric_judge("Consult your physician.", reference, payload, options, ctx_seq, "hb:1", template)
        seq_s = time.perf_counter() - t0

        ctx_par = self._make_ctx(reply_fn, grade_jobs=4)
        t1 = time.perf_counter()
        res_par = rubric_judge("Consult your physician.", reference, payload, options, ctx_par, "hb:1", template)
        par_s = time.perf_counter() - t1

        # Exact bit-for-bit scoring equivalence
        for key in ("passed", "score", "rubric_satisfied", "rubric_items", "judge_status", "judge_usage", "metric_kind"):
            self.assertEqual(res_seq[key], res_par[key], f"mismatch on {key}")
        self.assertEqual(res_par["judge_parallel_workers"], 4)
        self.assertLess(par_s, seq_s * 0.65, f"expected parallel speedup: par={par_s:.3f}s vs seq={seq_s:.3f}s")

    def test_parallel_rubric_judge_preserves_first_failing_index(self) -> None:
        rubrics = [{"text": f"c{i}", "weight": 1.0} for i in range(6)]
        reference = {"rubrics": rubrics}
        payload = {"question": "Q"}
        options = {"mode": "per-item", "verdict": {"format": "word", "pass": ["YES"], "fail": ["NO"]}}
        template = "{question} {predicted_answer} {rubric}"

        def reply_fn(tid: str, prompt: str) -> str:
            idx = int(tid.rsplit("#", 1)[1])
            # Make later index finish first to verify deterministic index-order error reporting.
            time.sleep(0.02 * (6 - idx))
            if idx in (2, 4):
                return "MAYBE"
            return "YES"

        res_seq = rubric_judge("ans", reference, payload, options, self._make_ctx(reply_fn, grade_jobs=1), "hb:2", template)
        res_par = rubric_judge("ans", reference, payload, options, self._make_ctx(reply_fn, grade_jobs=4), "hb:2", template)
        self.assertIsNone(res_seq["passed"])
        self.assertIsNone(res_par["passed"])
        self.assertEqual(res_seq["judge_status"], "judge_unparsed")
        self.assertEqual(res_par["judge_status"], "judge_unparsed")
        self.assertEqual(res_seq["rubric_items_judged"], 2)
        self.assertEqual(res_par["rubric_items_judged"], 2)

    def test_parallel_pairwise_judge_equivalence_and_speedup(self) -> None:
        reference = {"answer": "baseline reference answer"}
        payload = {"question": "Compare these answers."}
        options = {"orders": "both", "verdict": {"format": "word", "a": ["A"], "b": ["B"], "tie": ["TIE"]}}
        template = "Q: {question}\nA: {response_a}\nB: {response_b}"

        active = 0
        max_active = 0
        lock = threading.Lock()

        def reply_fn(tid: str, prompt: str) -> str:
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.06)
            with lock:
                active -= 1
            return "A" if tid.endswith("#0") else "B"

        res_seq = pairwise_judge("candidate answer", reference, payload, options, self._make_ctx(reply_fn, grade_jobs=1), "pw:1", template)
        max_active = 0
        res_par = pairwise_judge("candidate answer", reference, payload, options, self._make_ctx(reply_fn, grade_jobs=2), "pw:1", template)

        self.assertEqual(max_active, 2)
        for key in ("passed", "score", "pairwise_winners", "pairwise_raw_choices", "position_consistent", "position_bias_detected", "judge_usage"):
            self.assertEqual(res_seq[key], res_par[key], f"mismatch on {key}")
        self.assertEqual(res_par["judge_parallel_workers"], 2)


if __name__ == "__main__":
    unittest.main()
