# Generic Kernel & Operator Optimization Framework (`kernel-opt`)

DynBench provides a hardware-abstracted, declarative grading framework (`grader.type: "kernel-opt"`)
for GPU / accelerator kernel and operator optimization benchmarks such as **KernelBench**,
**FlashInfer-Bench**, and **SOL-ExecBench** — without writing benchmark-specific harnesses.

## Architecture

1. **Hardware Backend Abstraction (`src/dynbench/compose/kernels.py`)**:
   - Auto-detects host accelerator (`cuda`, `rocm`, `cpu-docker`) or honors `--env-profile` (`cuda` / `rocm` / `cpu-docker`), `ctx.options["kernel_backend"]`, or `grader.backend`.
   - When CUDA is active on a GPU host, `DockerRunner` passes `--gpus all` to the grader container.
   - Every graded row records `hardware_backend`, `perf_tier`, and (when GPU-backed) `gpu_name`, so CPU functional checks or AST-only checks are never conflated with GPU-timed `fast_p` / `% of SOL` metrics.
2. **Subprocess-Isolated Execution (`benchmarks/_shared/kernel_opt_grader.py`)**:
   - Untrusted candidate code never runs in the grader process; it executes inside a separate child subprocess (`close_fds=True`) receiving only cloned input cases and returning only outputs + timings, preventing reference snooping or monkey-patching.
   - `mode: "pytorch_module"` (KernelBench style): validates `class ModelNew` + `forward()` against reference `Model` + `get_inputs()` / `get_init_inputs()` with seeded weight alignment and cloned inputs.
   - `mode: "callable"` (FlashInfer / SOL-ExecBench / NumPy / Triton style): executes `reference` vs candidate `entrypoint` over deterministic seeded test cases, checking shape, finiteness (no NaN/Inf), and `allclose(rtol, atol)`.
   - Defaults to the lightweight `benchmarks/script-grader` container (pure Python); benchmarks requiring PyTorch / NumPy / CUDA attach a digest-pinned or built `grader.image`.
3. **Honest Performance Tiers (`perf_tier`)**:
   - `gpu-timed`: executed inside a container where `torch.cuda.is_available()` is `True`, with `torch.cuda.synchronize()`; reports `baseline_ms`, `candidate_ms`, `speedup`, and `fast_p` (`speedup >= target_speedup`).
   - `cpu-functional`: executed numerically inside isolated Docker on a CPU host; verifies full numerical correctness plus CPU reference timing.
   - `syntax-only-no-gpu`: when PyTorch/CUDA is absent and the candidate requires GPU/PyTorch, verifies AST & interface contract and returns **`passed: null`** (unscored — never counted as a pass or failure).

## Example Composition

```json
{
  "answer": { "extract": "code", "fence": "python" },
  "grader": {
    "type": "kernel-opt",
    "mode": "pytorch_module",
    "entrypoint": "ModelNew",
    "rtol": 1e-3,
    "atol": 1e-3,
    "target_speedup": 1.0
  }
}
```
