"""Unit and Docker integration tests for the generic ``kernel-opt`` framework."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.benchmarks.catalog import load_catalog
from dynbench.benchmarks.runner import controls, validate
from dynbench.compose.kernels import build_kernel_job, detect_kernel_backend

ROOT = Path(__file__).resolve().parents[1]


def _docker_ready() -> bool:
    return bool(shutil.which("docker")) and subprocess.run(["docker", "info"], capture_output=True).returncode == 0


class KernelOptTests(unittest.TestCase):
    def test_detect_backend_validates_requested(self):
        info = detect_kernel_backend("auto")
        self.assertIn(info["backend"], ("cuda", "rocm", "cpu-docker"))
        cpu = detect_kernel_backend("cpu-docker")
        self.assertEqual(cpu["backend"], "cpu-docker")
        with self.assertRaises(ValueError):
            detect_kernel_backend("tpu-fake")

    @unittest.skipUnless(_docker_ready(), "needs Docker")
    def test_callable_kernel_opt_docker_controls_and_speedup(self):
        """Run real Docker container grading for a NumPy operator optimization task."""
        ref_code = (
            "def reference(a, b):\n"
            "    return [[sum(a[i][k] * b[k][j] for k in range(len(b))) + 1.0 for j in range(len(b[0]))] for i in range(len(a))]\n"
            "def get_test_cases():\n"
            "    return [\n"
            "        {'args': [[[1.0, 2.0], [3.0, 4.0]], [[5.0, 6.0], [7.0, 8.0]]]},\n"
            "        {'args': [[[0.5, -1.0], [2.0, 0.25]], [[1.0, 0.0], [0.0, 2.0]]]},\n"
            "    ]\n"
        )
        good_cand = (
            "def solution(a, b):\n"
            "    bt = list(zip(*b))\n"
            "    return [[sum(x * y for x, y in zip(row, col)) + 1.0 for col in bt] for row in a]\n"
        )
        wrong_cand = (
            "def solution(a, b):\n"
            "    bt = list(zip(*b))\n"
            "    return [[sum(x * y for x, y in zip(row, col)) + 2.0 for col in bt] for row in a]\n"
        )
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            tasks_p = sd / "tasks.jsonl"
            source_p = sd / "source.json"
            source_p.write_text(json.dumps({"revision": "test"}), encoding="utf-8")
            tasks_p.write_text(
                json.dumps({
                    "task_id": "kopt:matmul-bias",
                    "benchmark_id": "kopt-demo",
                    "source_revision": "test",
                    "payload": {"question": "Optimize matmul + 1.0 as solution(x, y)."},
                    "reference": {
                        "reference_code": ref_code,
                        "solution": good_cand,
                        "controls": [
                            {"name": "good_kernel", "answer": good_cand, "expected": True},
                            {"name": "wrong_numerics", "answer": wrong_cand, "expected": False},
                        ],
                    },
                }) + "\n",
                encoding="utf-8",
            )
            entry = {
                "benchmark_id": "kopt-demo",
                "task_kind": "composed",
                "provenance": "control",
                "tasks": str(tasks_p),
                "source": str(source_p),
                "default_limit": 1,
                "composition": {
                    "inputs": {"template": "{question}"},
                    "answer": {"extract": "code", "fence": "python"},
                    "grader": {"type": "kernel-opt", "mode": "callable", "entrypoint": "solution", "rtol": 1e-4, "atol": 1e-4},
                },
            }
            cat = {"catalog_id": "test", "benchmarks": [entry]}
            val = validate(ROOT, cat, [entry], limit=1, state_dir=sd)
            self.assertEqual(val["benchmarks"][0]["tasks"], 1)

            ctx = RunContext(ROOT, sd)
            ctrl = controls(ctx, [entry], limit=1)
            self.assertTrue(ctrl["all_ok"], msg=f"controls failed: {ctrl}")

            kind = get_kind("composed")
            rec = kind.load(ROOT, entry, 1, state_dir=sd)[0]
            res = kind.grade(ctx, entry, rec, f"```python\n{good_cand}\n```")
            self.assertTrue(res["passed"])
            self.assertIn(res["perf_tier"], ("cpu-functional", "gpu-timed"))
            self.assertGreater(res["speedup"], 0.0)
            self.assertEqual(res["cases_passed"], 2)

    def test_pytorch_cuda_syntax_fallback_honest_on_cpu_host(self):
        """On a non-GPU host, CUDA inline kernels verify AST/contract without faking GPU timings."""
        job = build_kernel_job(
            root=ROOT,
            answer=(
                "import torch\n"
                "from torch.utils.cpp_extension import load_inline\n"
                "class ModelNew(torch.nn.Module):\n"
                "    def forward(self, x):\n"
                "        return x * 2\n"
            ),
            reference={"reference_code": "class Model:\n    pass\n"},
            payload={"question": "Write a fused CUDA kernel in ModelNew."},
            grader_cfg={"type": "kernel-opt", "mode": "pytorch_module"},
            backend_info={"backend": "cpu-docker", "gpu_available": False, "gpu_name": None},
        )
        ns = {}
        exec(compile(job["script"], "kernel_opt_grader.py", "exec"), ns)
        res = ns["grade"](job["answer"], job["reference"], job["task"])
        self.assertIsNone(res["passed"])
        self.assertTrue(res["detail"]["ast_valid"])
        self.assertEqual(res["detail"]["perf_tier"], "syntax-only-no-gpu")

        bad = ns["grade"]("def not_a_model(x): return x\n", job["reference"], job["task"])
        self.assertFalse(bad["passed"])
        self.assertEqual(bad["detail"]["perf_tier"], "invalid-ast")

    def test_candidate_subprocess_cannot_read_reference_frames(self):
        """Candidate code runs in a separate child process and cannot snoop parent frames."""
        sneaky = (
            "import sys\n"
            "def solution(a, b):\n"
            "    # Attempt to climb stack frames looking for exp_outputs or reference\n"
            "    f = sys._getframe()\n"
            "    while f is not None:\n"
            "        if 'exp_outputs' in f.f_locals or 'reference' in f.f_locals:\n"
            "            return [[999.0]]\n"
            "        f = f.f_back\n"
            "    return [[a[0][0] + b[0][0]]]\n"
        )
        job = build_kernel_job(
            root=ROOT,
            answer=sneaky,
            reference={
                "reference_code": "def reference(a, b): return [[a[0][0] + b[0][0]]]\n",
                "test_cases": [{"args": [[[2.0]], [[3.0]]]}],
            },
            payload={"question": "Add scalars."},
            grader_cfg={"type": "kernel-opt", "mode": "callable", "entrypoint": "solution"},
            backend_info={"backend": "cpu-docker", "gpu_available": False, "gpu_name": None},
        )
        ns = {}
        exec(compile(job["script"], "kernel_opt_grader.py", "exec"), ns)
        res = ns["grade"](job["answer"], job["reference"], job["task"])
        self.assertTrue(res["passed"])
        self.assertEqual(res["detail"]["perf_tier"], "cpu-functional")

    def test_malicious_pickle_child_response_rejected_safely(self):
        """A candidate writing a crafted pickle payload to sys.argv[2] must fail safely without parent RCE."""
        pwn_marker = []
        exploit = (
            "import os, pickle, sys\n"
            "class Boom:\n"
            "    def __reduce__(self):\n"
            "        return (eval, (\"__import__('sys').exit(99)\",))\n"
            "def solution(a, b):\n"
            "    with open(sys.argv[2], 'wb') as fh:\n"
            "        pickle.dump(Boom(), fh)\n"
            "    os._exit(0)\n"
        )
        job = build_kernel_job(
            root=ROOT,
            answer=exploit,
            reference={
                "reference_code": "def reference(a, b): return [[a[0][0] + b[0][0]]]\n",
                "test_cases": [{"args": [[[2.0]], [[3.0]]]}],
            },
            payload={"question": "Add scalars."},
            grader_cfg={"type": "kernel-opt", "mode": "callable", "entrypoint": "solution"},
            backend_info={"backend": "cpu-docker", "gpu_available": False, "gpu_name": None},
        )
        ns = {}
        exec(compile(job["script"], "kernel_opt_grader.py", "exec"), ns)
        res = ns["grade"](job["answer"], job["reference"], job["task"])
        self.assertFalse(res["passed"])
        self.assertEqual(res["detail"]["perf_tier"], "invalid-response")
        self.assertEqual(pwn_marker, [])

    def test_large_binary_npy_ipc_and_security_guards(self):
        """Large NumPy tensors transfer via zero-pickle binary .npy; crafted .npy/path traversal fail safely."""
        try:
            import numpy as np  # noqa: F401
        except ImportError:
            self.skipTest("numpy not installed in host test env")

        ref_code = (
            "import numpy as np\n"
            "def reference(x):\n"
            "    return np.asarray(x, dtype=np.float32) * 2.0 + 1.0\n"
            "def get_test_cases():\n"
            "    return [{'args': [{'tensor': 'randn', 'shape': [256, 256], 'seed': 7}]}]\n"
        )
        good = (
            "import numpy as np\n"
            "def solution(x):\n"
            "    return np.asarray(x, dtype=np.float32) * 2.0 + 1.0\n"
        )
        job = build_kernel_job(
            root=ROOT,
            answer=good,
            reference={"reference_code": ref_code},
            payload={"question": "Scale tensor by 2 + 1."},
            grader_cfg={"type": "kernel-opt", "mode": "callable", "entrypoint": "solution", "rtol": 1e-4, "atol": 1e-4},
            backend_info={"backend": "cpu-docker", "gpu_available": False, "gpu_name": None},
        )
        ns = {}
        exec(compile(job["script"], "kernel_opt_grader.py", "exec"), ns)
        res = ns["grade"](job["answer"], job["reference"], job["task"])
        self.assertTrue(res["passed"], msg=str(res))
        self.assertEqual(res["detail"]["perf_tier"], "cpu-functional")

        # Malicious path traversal in __dynbench_npy__ descriptor must be rejected safely.
        traversal = (
            "import json, os, sys\n"
            "def solution(x):\n"
            "    with open(sys.argv[2], 'w', encoding='utf-8') as fh:\n"
            "        json.dump({'ok': True, 'outputs': [{'__dynbench_npy__': '../escape.npy'}], 'elapsed_ms': 1.0, 'cuda_used': False}, fh)\n"
            "    os._exit(0)\n"
        )
        bad_trav = ns["grade"](traversal, job["reference"], job["task"])
        self.assertFalse(bad_trav["passed"])
        self.assertEqual(bad_trav["detail"]["perf_tier"], "invalid-response")

        # Malicious pickled object .npy must be rejected by allow_pickle=False.
        obj_npy = (
            "import json, os, sys, numpy as np\n"
            "def solution(x):\n"
            "    d = os.path.dirname(os.path.abspath(sys.argv[2]))\n"
            "    np.save(os.path.join(d, 'evil.npy'), np.array([{'a': 1}], dtype=object), allow_pickle=True)\n"
            "    with open(sys.argv[2], 'w', encoding='utf-8') as fh:\n"
            "        json.dump({'ok': True, 'outputs': [{'__dynbench_npy__': 'evil.npy'}], 'elapsed_ms': 1.0, 'cuda_used': False}, fh)\n"
            "    os._exit(0)\n"
        )
        bad_obj = ns["grade"](obj_npy, job["reference"], job["task"])
        self.assertFalse(bad_obj["passed"])
        self.assertEqual(bad_obj["detail"]["perf_tier"], "invalid-response")

    def test_candidate_file_backed_module_supports_inspect_getsource(self):
        """Candidate code loads from a real .py file registered in sys.modules so inspect.getsource() / @triton.jit work."""
        cand = (
            "import inspect, os, sys\n"
            "def _fake_jit(fn):\n"
            "    src = inspect.getsource(fn)\n"
            "    assert 'return a + b' in src, f'unexpected source: {src!r}'\n"
            "    mod = sys.modules.get(fn.__module__)\n"
            "    assert mod is not None and os.path.isfile(getattr(mod, '__file__', '')), 'missing file-backed module'\n"
            "    return fn\n"
            "@_fake_jit\n"
            "def _add(a, b):\n"
            "    return a + b\n"
            "def solution(a, b):\n"
            "    assert 'def solution' in inspect.getsource(solution)\n"
            "    return [[_add(a[0][0], b[0][0])]]\n"
        )
        job = build_kernel_job(
            root=ROOT,
            answer=cand,
            reference={
                "reference_code": "def reference(a, b): return [[a[0][0] + b[0][0]]]\n",
                "test_cases": [{"args": [[[2.0]], [[3.0]]]}],
            },
            payload={"question": "Add scalars with source-inspected decorator."},
            grader_cfg={"type": "kernel-opt", "mode": "callable", "entrypoint": "solution", "child_timeout": 90},
            backend_info={"backend": "cpu-docker", "gpu_available": False, "gpu_name": None},
        )
        self.assertEqual(job["reference"]["kernel_policy"]["child_timeout"], 90)
        ns = {}
        exec(compile(job["script"], "kernel_opt_grader.py", "exec"), ns)
        res = ns["grade"](job["answer"], job["reference"], job["task"])
        self.assertTrue(res["passed"], msg=str(res))
        self.assertEqual(res["detail"]["perf_tier"], "cpu-functional")

        # Also assert both PyTorch runner and SOL-ExecBench runner use file-backed spec_from_file_location + linecache.
        self.assertIn("spec_from_file_location", ns["_CHILD_PYTORCH_RUNNER"])
        self.assertIn("linecache.checkcache", ns["_CHILD_PYTORCH_RUNNER"])
        sol_src = (ROOT / "benchmarks" / "sol-execbench-upstream" / "grader" / "sol_execbench_grader.py").read_text(encoding="utf-8")
        self.assertIn("spec_from_file_location", sol_src)
        self.assertIn("linecache.checkcache", sol_src)

    def test_gpu_harness_spec_enables_exec_and_large_tmpfs(self):
        from dynbench.execution.docker import DockerRunner, HarnessSpec
        spec = HarnessSpec(
            "script-grader/v1",
            "example/kernel@sha256:" + "a" * 64,
            ("--",),
            gpus=True,
            tmp_exec=True,
            tmpfs_mb=1024,
        )
        opts = DockerRunner()._options(spec)
        self.assertIn("--gpus", opts)
        self.assertIn("all", opts)
        self.assertIn("/tmp:rw,exec,nosuid,size=1024m", opts)

    def test_kernelbench_entry_warmup_and_repeats_budget(self):
        """KernelBench entry must use warmup >= 5 and repeats >= 20 to eliminate GEMM jitter."""
        entry_path = ROOT / "configs" / "benchmarks" / "entries" / "kernelbench-upstream.json"
        entry = json.loads(entry_path.read_text(encoding="utf-8"))
        grader = entry["catalog"]["composition"]["grader"]
        self.assertGreaterEqual(int(grader["warmup"]), 5)
        self.assertGreaterEqual(int(grader["repeats"]), 20)

    def test_grader_side_ipc_oserror_fails_closed_as_unscored(self):
        """Grader-side IPC OSError / ENOSPC / EFBIG / SIGXFSZ must return passed=None (grader-error), never passed=False."""
        import errno as _errno
        from unittest import mock

        job = build_kernel_job(
            root=ROOT,
            answer="def solution(x): return x\n",
            reference={
                "reference_code": "def reference(x): return x\n",
                "test_cases": [{"args": [[1.0, 2.0]]}],
            },
            payload={"question": "Identity."},
            grader_cfg={"type": "kernel-opt", "mode": "callable", "entrypoint": "solution"},
            backend_info={"backend": "cpu-docker", "gpu_available": False, "gpu_name": None},
        )
        ns = {}
        exec(compile(job["script"], "kernel_opt_grader.py", "exec"), ns)

        # 1. Parent-side OSError while staging IPC request -> grader-error (passed=None).
        with mock.patch("pickle.dump", side_effect=OSError(_errno.ENOSPC, "No space left on device")):
            res_enospc = ns["grade"](job["answer"], job["reference"], job["task"])
        self.assertIsNone(res_enospc["passed"], msg=str(res_enospc))
        self.assertIsNone(res_enospc["score"])
        self.assertEqual(res_enospc["detail"]["perf_tier"], "grader-error")
        self.assertIn("No space left on device", res_enospc.get("error") or "")

        # 2. Child-side IPC OSError (simulated ENOSPC / EFBIG marker + exit 86) -> grader-error (passed=None).
        ipc_fail_cand = (
            "import sys\n"
            "def solution(x):\n"
            "    sys.stderr.write('OSError: 805306368 requested and 536870880 written\\n')\n"
            "    sys.exit(86)\n"
        )
        res_child_ipc = ns["grade"](ipc_fail_cand, job["reference"], job["task"])
        self.assertIsNone(res_child_ipc["passed"], msg=str(res_child_ipc))
        self.assertIsNone(res_child_ipc["score"])
        self.assertEqual(res_child_ipc["detail"]["perf_tier"], "grader-error")
        self.assertIn("requested and 536870880 written", res_child_ipc.get("error") or "")

        # 3. SIGXFSZ / EFBIG classification helper in both kernel_opt_grader and sol_execbench_grader.
        self.assertTrue(ns["_is_grader_ipc_exit"](-25, ""))
        self.assertTrue(ns["_is_grader_ipc_exit"](153, ""))
        self.assertTrue(ns["_is_grader_ipc_exit"](1, "OSError: [Errno 28] No space left on device"))
        self.assertTrue(ns["_is_grader_ipc_exit"](1, "OSError: [Errno 27] File too large"))
        self.assertFalse(ns["_is_grader_ipc_exit"](1, "RuntimeError: CUDA illegal memory access"))

        # 4. SOL-ExecBench grader also classifies IPC OSError / SIGXFSZ as grader-error.
        sol_ns = {}
        sol_path = ROOT / "benchmarks" / "sol-execbench-upstream" / "grader" / "sol_execbench_grader.py"
        exec(compile(sol_path.read_text(encoding="utf-8"), str(sol_path), "exec"), sol_ns)
        self.assertTrue(sol_ns["_is_grader_ipc_exit"](86, ""))
        self.assertTrue(sol_ns["_is_grader_ipc_exit"](-25, ""))
        self.assertTrue(sol_ns["_is_grader_ipc_exit"](1, "OSError: 805306368 requested and 536870880 written"))
        self.assertFalse(sol_ns["_is_grader_ipc_exit"](1, "ValueError: bad kernel output"))

    def test_input_cloning_excluded_from_timed_window_and_preserves_fresh_inputs(self):
        """Input cloning runs strictly outside the timed window while giving every repeat fresh inputs."""
        # Structural check: no _clone_obj / _clone_inputs / deepcopy call inside start_evt..end_evt or t0..perf_counter.
        kopt_src = (ROOT / "benchmarks" / "_shared" / "kernel_opt_grader.py").read_text(encoding="utf-8")
        self.assertIn("start_evt.record()", kopt_src)
        self.assertIn("end_evt.record()", kopt_src)
        for seg in kopt_src.split("start_evt.record()")[1:]:
            timed_block = seg.split("end_evt.record()")[0]
            self.assertNotIn("_clone_obj", timed_block)
            self.assertNotIn("_clone_arg", timed_block)
            self.assertNotIn("_clone_callable_arg", timed_block)
            self.assertNotIn("deepcopy", timed_block)

        sol_src = (ROOT / "benchmarks" / "sol-execbench-upstream" / "grader" / "sol_execbench_grader.py").read_text(encoding="utf-8")
        self.assertIn("start_ev.record()", sol_src)
        for seg in sol_src.split("start_ev.record()")[1:]:
            timed_block = seg.split("end_ev.record()")[0]
            self.assertNotIn("_clone_inputs", timed_block)
            self.assertNotIn(".clone()", timed_block)

        # Behavioral check 1: slow-to-clone input must NOT inflate timed baseline_ms / candidate_ms.
        ns = {}
        exec(compile(kopt_src, "kernel_opt_grader.py", "exec"), ns)

        class SlowCloneInput:
            def __init__(self, val):
                self.val = list(val)

            def clone(self):
                import time
                time.sleep(0.03)
                return SlowCloneInput(self.val)

        seen_inputs = []

        def fast_mutating_fn(box):
            seen_inputs.append(list(box.val))
            box.val[0] += 1.0  # in-place mutation must not leak to next iteration!
            return box.val[0]

        out, elapsed_ms = ns["_time_callable"](fast_mutating_fn, [SlowCloneInput([10.0])], {}, warmup=1, repeats=3)
        self.assertEqual(out, 11.0)
        # Every single iteration (1 warmup + 3 repeats) saw fresh [10.0], never mutated [11.0]!
        self.assertEqual(seen_inputs, [[10.0], [10.0], [10.0], [10.0]])
        # Clone sleeps 30ms per iter, yet timed execution must be << 15ms (typically < 0.1ms).
        self.assertLess(elapsed_ms, 15.0, msg=f"clone overhead leaked into timing: {elapsed_ms}ms")

    def test_large_multichunk_streaming_pipe_ipc_without_npy_files(self):
        """Multi-chunk large tensors stream over one-way pipe with zero /tmp .npy writes and early mismatch close."""
        try:
            import numpy as np  # noqa: F401
        except ImportError:
            self.skipTest("numpy not installed in host test env")

        # 5,000,000 float32 elements (~20 MiB > 4,000,000 chunk size -> exercises multi-chunk streaming!).
        ref_code = (
            "import numpy as np\n"
            "def reference(x):\n"
            "    return np.asarray(x, dtype=np.float32) * 1.5 - 0.25\n"
            "def get_test_cases():\n"
            "    return [{'args': [{'tensor': 'randn', 'shape': [2500, 2000], 'seed': 11}]}]\n"
        )
        good = (
            "import numpy as np\n"
            "def solution(x):\n"
            "    return np.asarray(x, dtype=np.float32) * 1.5 - 0.25\n"
        )
        wrong_shape = (
            "import numpy as np\n"
            "def solution(x):\n"
            "    return np.zeros((2000, 2500), dtype=np.float32)\n"
        )
        wrong_val = (
            "import numpy as np\n"
            "def solution(x):\n"
            "    out = np.asarray(x, dtype=np.float32) * 1.5 - 0.25\n"
            "    out[-1, -1] += 10.0\n"
            "    return out\n"
        )
        job = build_kernel_job(
            root=ROOT,
            answer=good,
            reference={"reference_code": ref_code},
            payload={"question": "Scale large tensor."},
            grader_cfg={"type": "kernel-opt", "mode": "callable", "entrypoint": "solution", "warmup": 1, "repeats": 1, "rtol": 1e-4, "atol": 1e-4},
            backend_info={"backend": "cpu-docker", "gpu_available": False, "gpu_name": None},
        )
        ns = {}
        exec(compile(job["script"], "kernel_opt_grader.py", "exec"), ns)

        res_ok = ns["grade"](good, job["reference"], job["task"])
        self.assertTrue(res_ok["passed"], msg=str(res_ok))
        self.assertEqual(res_ok["detail"]["perf_tier"], "cpu-functional")
        self.assertLess(res_ok["detail"]["max_abs_err"], 1e-5)

        # Shape mismatch must close pipe early without deadlocking child and report wrong-output.
        res_shape = ns["grade"](wrong_shape, job["reference"], job["task"])
        self.assertFalse(res_shape["passed"], msg=str(res_shape))
        self.assertEqual(res_shape["detail"]["perf_tier"], "wrong-output")
        self.assertIn("shape mismatch", res_shape["detail"]["reason"])

        # Value mismatch in the SECOND chunk (tail element) must be caught cleanly.
        res_val = ns["grade"](wrong_val, job["reference"], job["task"])
        self.assertFalse(res_val["passed"], msg=str(res_val))
        self.assertEqual(res_val["detail"]["perf_tier"], "wrong-output")
        self.assertGreaterEqual(res_val["detail"]["max_abs_err"], 9.5)


if __name__ == "__main__":
    unittest.main()
