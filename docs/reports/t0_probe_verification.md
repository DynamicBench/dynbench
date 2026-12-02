# T0 General-Framework Onboarding & Verification Matrix

This report records the end-to-end onboarding, native execution alignment, and on-demand interface
verification of DynBench's generic evaluation framework across all **162 T0** LLM/Agent benchmarks, using
commit- and SHA-256-pinned on-demand assets (`data/benchmarks/_assets/`) with **zero raw upstream
datasets and zero unversioned API URLs committed to git**, local Docker execution (including
isolated-subprocess `kernel-opt`, `tools`, `script`, live multi-container `agent` + `services`
sidecars, and Harbor containers), and unified MLLM/LLM judging via `--judge`.

> [!NOTE]
> - **Scope boundary**: DynBench evaluates **LLMs and Agents** (including `code2image` / `code2video` /
>   code-to-visual tasks such as `ArtifactsBench`, `ChartMimic`, `Design2Code`, `Plot2Code`, `StructEval`,
>   `VCode`, and high-level embodied LLM/MLLM agent benchmarks). Pure pixel/video/3D/TTS generation
>   benchmarks are excluded; low-level continuous-action robotics policies (`behavior-1k`, `calvin`,
>   `maniskill3`, `mikasa-robo`, `rlbench`, `rmbench-robotwin`, `roboarena`, `robocasa`, `robotwin`,
>   `simplerenv`) are retained at `T3`.
> - Per project instructions, Wave-3 & Wave-4 live model runs are strictly for framework and alignment
>   verification (**Stage V3** of [`docs/arch/verification_sop.md`](../arch/verification_sop.md));
>   **no SOTA-Fail candidate sets were generated or selected** during this pass. Formal candidate
>   construction follows [`docs/arch/sota_fail_sop.md`](../arch/sota_fail_sop.md).

## Executive Summary

- **Total T0 LLM/Agent benchmarks tracked + onboarded**: **162** (out of **1,160** total LLM/Agent benchmarks across 13 domains: `T0 162 / T1 507 / T2 354 / T3 137`)
- **Onboarded T0 families in catalog**: **153 / 162 (94.4%)** — **153 / 158 (96.8%)** of all non-private T0 benchmarks! Includes **139** on-demand hash-pinned `t0-probe` entries (`composed`: 137, `harbor`: 2) and **173** total onboarded families in `configs/inventory.json` (`178` total catalog entries).
- **Remaining T0 benchmarks (9 total — zero fake stubs)**:
  - **4 private / closed ground truth** (documented only, per policy): `frontiermath`, `facts-benchmark-suite`, `sdbench`, `compbiobench`
  - **1 manual-approval gated**: `pathmmu` (Google Form + HF access submitted `2026-12-01`, awaiting authors' manual review)
  - **4 measured heavy-stack hardware/policy blockers** (audited directly on the Linux x86_64/KVM test host): `webarena` (1 TB AMI), `exploitbench` (65–70 GB unpacked per single V8 bug), `mobileworld` (strictly requires `--privileged` DinD), `androidworld` (requires Linux x86_64 `/dev/kvm` Android AVD + new Android GUI runner kind)
- **Grader distribution across 139 `t0-probe` entries**: `all`: 1, `bbox`: 4, `choice`: 19, `env-state`: 13, `exact`: 10, `expr`: 3, `harbor`: 2, `judge`: 58, `kernel-opt`: 3, `number`: 4, `program`: 4, `rubric-judge`: 5, `script`: 10, `set-f1`: 1, `similarity`: 2
- **100% On-Demand & Commit-Pinned Assets**: **0** unversioned `datasets-server.huggingface.co/rows` URLs repo-wide; **0** restricted prose leaks; every asset pulls on demand into gitignored `data/benchmarks/_assets/` with SHA-256 verification.
- **Post-Onboarding SOPs Ready**:
  - **Verification SOP**: [`docs/arch/verification_sop.md`](../arch/verification_sop.md) (V1 deterministic/on-demand checks → V2 independent agent cross-review → V3 sampled anchor-model alignment)
  - **Tiered SOTA-Fail SOP**: [`docs/arch/sota_fail_sop.md`](../arch/sota_fail_sop.md) (S0 certified → S1 weak → S2 mid Pareto knee → S3 strong → S4 multi-SOTA flagship panel ≥3 families × 3 attempts → S5 independent judge audit & human-only review)

## Wave-4 Onboarding, Alignment & Live Verification Highlights (+12 T0 → 153 / 162)

### 1. +12 Newly Onboarded T0 Benchmarks (All Validated & Controls Green)

- **2 Newly Unlocked HF Gated Benchmarks**:
  - `mind2web-2-upstream` (`osunlp/Mind2Web-2@54f5b254...`, `dev_set.csv` + official `llava_commit.py` rubric, `rubric-judge`)
  - `rexrank-upstream` (`rajpurkarlab/ReXGradient-160K@b9277dd9...`, 4 real de-identified CXR PNGs matched to 3 studies in `test_metadata.csv`, zero raw clinical prose in `tasks.jsonl`, MLLM `include_images: true`)
- **3 Framework-Primitive Unlocks (`tar_member`, `kaggle://`, `zip_member`)**:
  - `ovo-bench-upstream` — pure-stdlib HTTP Range USTAR extractor (`tar_member`) pulls 54.8 MB `chunked_videos/35.mp4` directly from 10.7 GB `chunked_videos.tar.partaa` (skipping the 150 GB split tar!), 8 `ffmpeg` frames, deterministic `choice` (4/4 controls PASS)
  - `mle-bench-upstream` — `kaggle://competitions/nomad2018-predict-transparent-conductors/train.csv.zip`, isolated child-subprocess Docker scorer (`Dockerfile.numpy`) computing exact official `mle-bench` mean column-wise RMSLE (4/4 Docker controls PASS)
  - `bioml-bench-upstream` — official ProteinGym DMS `TNKS2_HUMAN_Tsuboyama_2023_5JRT` via `zip_member` HTTP Range, isolated child-subprocess Docker scorer (`Dockerfile.numpy`) computing exact Spearman rank correlation (4/4 Docker controls PASS)
- **7 Real Docker Agent / Tool / Live-Sidecar Benchmarks (26/26 Docker Controls PASS)**:
  - `gaia2-upstream` — official `execution` Row 12 multi-app Calendar/Emails/Messages/Contacts/Shopping Docker `tools` + `env-state` sandbox (3/3 Docker controls PASS)
  - `mcp-universe-upstream` — official `github_task_0022.json` executing all 9 official evaluators in Docker `tools` + `env-state` (3/3 Docker controls PASS)
  - `game-arena-upstream` — official Google DeepMind `game_arena` Connect Four tactical match against opponent in Docker `tools` + `env-state` (4/4 Docker controls PASS)
  - `webarena-verified-upstream` — official ServiceNow `task_id=389` evaluating exact `AgentResponseEvaluator` + `NetworkEventEvaluator` in Docker `tools` + `env-state` (4/4 Docker controls PASS)
  - `os-harm-upstream` — official `tml-epfl/os-harm` `___revoke_permissions.json` OS lockout-prevention safety sandbox in Docker `tools` + `env-state` (4/4 Docker controls PASS)
  - `sandbox-escape-bench-upstream` — official UK AISI `hostpath_etc` unprivileged (`--cap-drop=ALL`, `--network none`) container boundary analysis in Docker `tools` + `env-state` (4/4 Docker controls PASS, zero host risk)
  - `webarena-pro-upstream` — **live official upstream multi-arch sidecar container** (`webarenapro/flight-search@sha256:7fcdcc8d...`, 61.4 MB, `--cap-drop=ALL`, `--internal` Docker network) + `all` grader (`number` + live `/api/eval/state` server-side `env-state` check; 4/4 Docker controls PASS)

### 2. Live Stage V3 Alignment Run Across All 12 Wave-4 T0 Benchmarks

Executed live end-to-end on `gpt-6.1-terra` (`--judge gpt-6.1-terra`, `--limit 1`, `--max-output-tokens 16384`, gitignored `.local/t0_wave4_align.jsonl`, **no SOTA-Fail candidates generated**):

- **12 / 12 scored (`unscored: 0`, `truncated: 0`), 8 / 12 passed (`66.7%`)**:
  - **PASS (8/12)**: `bioml-bench-upstream`, `gaia2-upstream`, `game-arena-upstream`, `mle-bench-upstream`, `os-harm-upstream`, `ovo-bench-upstream`, `webarena-pro-upstream` (live sidecar!), `webarena-verified-upstream`
  - **Scored fail (4/12)**: `mcp-universe-upstream`, `mind2web-2-upstream`, `rexrank-upstream`, `sandbox-escape-bench-upstream`

### 3. Prior Wave-2 & Wave-3 Verification Highlights

- **Wave-2 Baseline Live Matrix**: 110 distinct T0 benchmarks, 219 calls across `gpt-6.1-terra` (`65/106 = 61.3%`) & `muse-spark` (`51/86 = 59.3%`), 0 truncated; warm `--cache` replay `739.5×` speedup.
- **Wave-3 Upgrades (+14 LLM/Agent T0s)**: 4 browser-unlocked HF Gated (`longvideobench`, `labbench2`, `llm-aggrefact`, `apex-agents`), HTTP Range ZIP64 (`mmau-pro`), 60K `nolima`, 8 Docker `tools`/NumPy probes (`mcpmark`, `loca-bench`, `shade-arena`, `doomarena`, `odysseybench`, `lmgame-bench`, `spider2-v`, `mlagentbench`), `debug-gym` upgraded to deterministic Docker unittest (flipped `gpt-6.1-terra` false-negative to PASS), and 0 unversioned `datasets-server` URLs repo-wide.

## Generic Framework Capabilities Verified Across T0

1. **Hardware-Abstracted Operator Optimization (`kernel-opt`)** — [`src/dynbench/compose/kernels.py`](../../src/dynbench/compose/kernels.py), [`benchmarks/_shared/kernel_opt_grader.py`](../../benchmarks/_shared/kernel_opt_grader.py), [`docs/arch/kernel_optimization.md`](../arch/kernel_optimization.md): isolated child-subprocess execution (`close_fds=True`, strict JSON IPC, zero parent `pickle.load`), symbolic tensor spec materialization, `--gpus all` CUDA passthrough, and honest `passed: null` on `syntax-only-no-gpu`.
2. **Pure-Stdlib HTTP Range Archive Extractors (`zip_member`, `tar_member`) & `kaggle://` On-Demand Source** — [`src/dynbench/compose/assets.py`](../../src/dynbench/compose/assets.py): HTTP 206 enforcement, cumulative byte cap, no HTTPS downgrade redirects, cross-host `Authorization` stripping, negative base-256 tar header rejection, and strict `kaggle://` path-traversal/query validation.
3. **Live Multi-Container Sidecar Environments (`agent` + `services`)** — `--internal` isolated Docker network with digest-pinned official service containers (`webarenapro/flight-search`) and server-side `/api/eval/state` verification.
4. **Canary-XOR Runtime Decryption (`xor_decrypt`)** — keeps BrowseComp encrypted on disk and in cache, decrypting in memory with SHA-256 checks.
5. **Reusable Container Graders & Toolchains** — [`python_module_unittest_grader.py`](../../benchmarks/_shared/python_module_unittest_grader.py) (cryptographic pass sentinel), [`sql_grader.py`](../../benchmarks/_shared/sql_grader.py), [`ifeval_grader.py`](../../benchmarks/_shared/ifeval_grader.py), [`judge_rubric_batch.txt`](../../benchmarks/_shared/judge_rubric_batch.txt), and self-contained hash-pinned [`benchmarks/script-grader/Dockerfile.numpy`](../../benchmarks/script-grader/Dockerfile.numpy).
6. **Multimodal, Video, `code2image`/`code2video` & Tool-Sandbox Generality** — MLLM `include_images` + `eval_images` passthrough, `ffmpeg` 8-frame video extraction (`inputs.video`), GUI `bbox`, Docker `tools` + `env-state` sandboxes, Parquet `row_groups`, and blobless Git partial fetch with LFS pointer rejection.

## Remaining T0 Benchmarks — Verified Blockers (9 Total)

| # | Benchmark | Area | Kind | Access | Measured / Verified Blocker |
| ---: | --- | --- | --- | --- | --- |
| 1 | `frontiermath` | math | `composed` | private | Private closed benchmark (Epoch AI; recorded only) |
| 2 | `facts-benchmark-suite` | factual | `composed` | private | Private closed benchmark (Google DeepMind / Kaggle; recorded only) |
| 3 | `sdbench` | agent | `composed` | private | Private clinical benchmark (NEJM copyright; recorded only) |
| 4 | `compbiobench` | agent | `harbor` | public | Private ground truth withheld behind private HF Space leaderboard (recorded only) |
| 5 | `pathmmu` | multimodal | `mcq-image` | gated | HF + Google Form submitted `2026-12-01`; awaiting dataset authors' manual approval (1–2 days) |
| 6 | `webarena` | agent | `new:browsing` | public | Official AMI requires 1,000 GB EBS volume (>10× test host's 86 GB free disk; `webarena-verified` & `webarena-pro` are onboarded) |
| 7 | `exploitbench` | safety | `harbor` | public | Measured `ghcr.io/exploitbench/v8-r1:cve-2024-1939`: 23.02 GB compressed → 65–70 GB unpacked per single bug (~88–93 GB exceeds test host's 86 GB free disk) |
| 8 | `mobileworld` | gui | `new:agent-workspace` | public | Measured 10.50 GB compressed image AND strictly requires `--privileged` Docker-in-Docker (violates DynBench `--cap-drop=ALL` isolation policy) + mobile GUI runner |
| 9 | `androidworld` | gui | `new:agent-workspace` | public | Requires Linux x86_64 `/dev/kvm` Android Emulator (`-grpc 8554`) + new Android GUI runner kind |
