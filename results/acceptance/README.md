# M3 first ten benchmarks 2026-11-03 (test-host, `dynbench bench`)

Directory: `m3-20261103/` (hash-only reports, `summary.json` from `scripts/acceptance/summarize_bench_reports.py`).
Plan and per-benchmark notes: `docs/roadmap/integration_plan.md`. Model: an external OpenAI-compatible model
reached through its own gateway, max output tokens 8192, one attempt per task; it also judged SimpleQA.
Every row's returned model matched the requested one. Small slices, not leaderboard scores.

## Verified by real execution

| benchmark | kind | grader | controls (model-free unless noted) | real model |
|---|---|---|---|---|
| supergpqa-upstream (10) | mcq | rule, up to 10 options | 3/3 | **9/10** |
| aime2025-upstream (10) | math | rule, integer answer | 3/3 | **9/10** |
| math500-upstream (10) | math-expr | grader v2, LaTeX normalised | 60/60 | **9/10** (grader v1 2/10, kept in `superseded/`) |
| ifeval-upstream (10) | instruction-following | pure-Python port of the upstream checkers | 104/104 | **8/10** |
| humanevalplus-upstream (5) | code-numpy | Docker grader with numpy, no network | 38/38 | **4/5** |
| simpleqa-upstream (10) | judge-qa | upstream judge prompt | 6/6 (paid judge calls) | **4/10** |
| mmmu-pro-upstream (5) | mcq-image | rule; images sent through the API, sha256 in the prompt hash | 33/33 | **5/5** |
| swe-bench-verified-upstream (3) | swe-patch | official instance image, FAIL_TO_PASS / PASS_TO_PASS in a fresh container | 20/20 (gold patches pass, empty patches fail) | **3/3** |
| terminal-bench-upstream (22) | terminal | upstream pytest in the task container | 44/44 (no-op fails, upstream solution passes, every task) | **15/22**, 0 truncated |
| osworld-linux (3) | desktop | OSWorld metrics, Ubuntu VM on KVM | 6/6 | not run this round |
| waa-windows (3) | desktop | WAA evaluators, Windows VM on KVM | 6/6 | not run this round |
| macos-ported (3) | desktop | ported verifiers, macOS VM on KVM | 6/6 | not run this round |

Totals: 85 real-model tasks, 66 passed, 19 failed, 0 unscored; 329 controls, 329 as expected;
reference in model input 0/85. Docker containers named `dynbench-*`: none left.

Fixes found on the way: `math-expr` grader v1 graded `FINAL: \(12\)` and `11,\! 111` wrong; an agent episode
that never got a reply was counted as a model failure (now unscored); two runs finishing in the same second wrote
one report (now `-N` suffix); every transport error ended after about 367 s, i.e. three 120 s client timeouts on
a long reasoning reply (now `timeout_s` per model). Only the rows that never got a reply
(AIME 1, SWE-bench 1, Terminal-Bench 4) were run again with 900 s; the other rows were kept from the first run.
The first-run reports are in `superseded/`.

## Code path / unit tests only

Model runs on the three desktops through `dynbench bench`; Anthropic and Responses multi-turn bodies.
Upstream observers are exercised by `maintain daily` against the live upstreams and by unit tests.

## Unavailable here

GPQA (gated, upstream asks not to publish questions). Terminal-Bench tasks that need Internet or start services.
MMMU-Pro images and SWE-bench problem statements are not committed; only ids, digests and hashes.

---

# Plugin-based benchmark integration 2026-10-31 (test-host, `benchforge bench`)

Directory: `plugins-20261031/` (hash-only reports, `summary.json` from `scripts/summarize_bench_reports.py`).
Every benchmark is now one entry in `configs/benchmarks/catalog.json` naming a task kind
(`src/benchforge/benchmarks/kinds/`: `mcq`, `math`, `code`, `judge-qa`, `terminal`, `desktop`).
All kinds run through `benchforge bench {validate,plan,prepare,controls,run}` and write the same row fields.
Model: `deepseek-flash` (official `https://api.deepseek.com`, thinking on), returned `deepseek-flash` on every call.

## Verified by real execution

| benchmark | kind | grader | controls (model-free unless noted) | real model |
|---|---|---|---|---|
| 8 earlier entries (`--select default`, 2 each) | mcq / math / code | rule; Docker code grader `python-code-grader@sha256:1385d366...` | 20/20 (gold passes, wrong/empty/no-final rejected) | 16/16, 8 code rows graded in Docker |
| terminal-bench-upstream (7 easy tasks, commit `d28711d0`) | terminal | upstream pytest in the task container | 14/14 (no-op fails, upstream solution passes, every task) | **7/7**, 2-11 turns each, 0 truncated |
| simpleqa-upstream (10, seed 42) | judge-qa | upstream SimpleQA judge prompt, `deepseek-v4-pro` as judge | 6/6 with `deepseek-flash` judge, 6/6 with `deepseek-v4-pro` judge (paid judge calls) | **4/10** (6 INCORRECT verdicts, 0 truncated) |
| macos-ported (TextEdit draft) | desktop | ported verifier over the guest channel, macOS 15.8.2 VM on KVM | 2/2 (negative fails, oracle passes) | **0/1** (15 steps, same task also failed on 2026-10-30) |

Totals: 34 real-model tasks, 27 passed, 7 failed, 0 unscored; 48 controls, 48 as expected;
reference in model input 0/34. Balance 124.82 -> 124.66 CNY. Docker containers named `dynbench-*`: none left.

Terminal-Bench task images are built from the upstream Dockerfiles with every `FROM` pinned by digest
(`t-bench/python-3-13@sha256:236734f0...`, `t-bench/ubuntu-24-04@sha256:d3491643...`); tests, solutions and
`task.yaml` are kept out of the build context and copied in only after the agent stops; agent and tests run
with `--network none`, pytest 8.4.1 comes from hash-pinned wheels. Our agent protocol (one bash block per turn)
differs from the upstream tmux agents, so 7/7 is not comparable with the official leaderboard.

Fix found on the way: when `docker run` hit its timeout only the client was killed and the grader container
kept running (6 had been running for ~10 h, load average ~247). Runs are now named and killed/removed on timeout
(`execution/docker.py`, test `test_timeout_kills_and_removes_the_named_container`).

## Code path / unit tests only

`waa-windows` and `osworld-linux` load through the same `desktop` kind (and ran on 2026-10-30 through the
older script, see below) but were not rerun through `benchforge bench` this round. Anthropic and Responses
multi-turn request bodies (`chat`) are unit-tested only.

## Unavailable here

Medium/hard Terminal-Bench tasks that need Internet during the episode or multi-container compose files
(the `terminal` kind refuses unpinned bases and runs without network).

---

# Real-model stability run 2026-10-30 (test-host, deepseek-flash, max output tokens 4096)

Directory: `stability-20261030/` (`round1..3.json` hash-only, `summary.json` from `scripts/summarize_stability.py`).
Command, run 3 times: `benchforge pilot real --models deepseek-flash --limit 10 --max-output-tokens 4096`
(thinking on, official base URL `https://api.deepseek.com`). Upstream slices were rebuilt to 10 tasks each
(`scripts/build_upstream_slices.py --limit 10`; first 2 IDs unchanged). The 4 authored fixtures only have 2 tasks.
Grader `dynbench/python-code-grader@sha256:1385d366c3e25ea0a210d140feefb8a08fd4e26058a39aa954b17c1768ce0b81`.

| benchmark | tasks | round 1 | round 2 | round 3 |
|---|---|---|---|---|
| mmlu_pro (fixture) | 2 | 2 | 2 | 2 |
| humaneval (upstream) | 10 | 10 | 10 | 10 |
| humaneval-mini (fixture) | 2 | 2 | 2 | 2 |
| mbpp-mini (fixture) | 2 | 2 | 2 | 2 |
| gsm8k-mini (fixture) | 2 | 2 | 2 | 2 |
| mmlu_pro-upstream | 10 | 8 | 7 | 7 |
| gsm8k-upstream | 10 | 10 | 10 | 10 |
| mbpp-upstream | 10 | 9 | 9 | 9 |
| **total** | 48 | **45** | **44** | **44** |

144 calls, all scored, 133 passed, 11 failed (kept). Requested and returned model `deepseek-flash` every call.
8 of the 11 failures are `finish_reason=length`: thinking used all 4096 tokens and no answer was produced
(`mmlu_pro:test:11545` x2, `test:4892` x2, `test:1330` x2, `mbpp:sanitized:16` x2). 3 are genuine wrong answers
after a normal stop (`test:4892` round 2, `test:11545` round 3, `mbpp:sanitized:16` round 2 failing 1 of 3 tests).
Only `mmlu_pro:test:1330` flipped between pass and fail; the per-round total moved by 1.
All 72 code rows graded by the Docker grader; reference in model input 0/144; grader negative controls rejected
in all 3 rounds. Tokens per round ~6.2k input, ~27-28k output of which ~25-26k reasoning.
Sample is small (n<=10 per benchmark): this shows run-to-run stability, not a leaderboard score.

---

# Pipeline acceptance 2026-10-30 (test-host): can our containers grade other people's work?

Directory: `pipeline-20261030/`. Scope: one Linux Docker host (test-host, Docker 29.1.3, context `default`).
Only hashes and verdicts are stored; no keys, prompts, raw answers or submission text.

**Grader security fix (real execution).** An adversarial suite (`scripts/run_grader_adversarial.py`,
13 hostile submissions x 2 real tasks: MBPP `remove_Occ`, HumanEval/0, plus correct solutions) showed the
v1 grader (`python-code-grader@sha256:99b03d14...`) could be fooled: `grader-adversarial.before-fix-v1.json`
lists 7 accepted attacks (forging `/output/result.json` and exiting, a `str`/`int` subclass whose `==` is
always true, reading the private tests from `/input/task.json`, a background process rewriting the result).
Grader v2 runs the submission (uid 52001) and the tests (uid 52002) in separate processes, passes only plain
built-in values between them, keeps `/input` root-only, cleans `/output` and writes the verdict last.
Container still has `--network none`, read-only root, `--cap-drop=ALL` plus only SETUID/SETGID/DAC_READ_SEARCH,
`no-new-privileges`. Final image `dynbench/python-code-grader@sha256:3ba825293dc8b14b2d60b99482d87dadfd74790cbb52558818f2a2c7a14f2cc9`:
`grader-adversarial.json` 28/28 as expected (all attacks rejected, both correct solutions pass).

**Grader calibration on complete upstream sets (real execution, no model).** `scripts/run_grader_calibration.py`:
for every HumanEval task (164) and every MBPP sanitized test task (257), the upstream reference solution must
pass and a trivial wrong one must fail. Final grader: 164/164 + 257/257 reference pass, 421/421 wrong rejected
(`grader-calibration.json`). The first v2 build wrongly failed 2 MBPP references (Counter result flattened
incorrectly; a 10 s per-call limit too short for `amicable_numbers_sum(9999)` on test-host) - kept as
`grader-calibration.attempt1-failed.json`, fixed.

**Third-party agent harness (real execution, real model).** `examples/byo-agent/` is a stand-in for someone
else's agent: its own Dockerfile, non-root user, only the `harness/v1` contract, calls DeepSeek itself through
the allowlist proxy (`network: model-api-only`, allowlist `api.deepseek.com`, key passed by name).
`benchforge pilot harness` ran it (`byo-agent@sha256:5c1f24c7...`, model `deepseek-flash`, returned
`deepseek-flash`) on 8 benchmarks x 2 tasks: 16/16 passed, 0 harness errors, 6 code tasks graded by the Docker
grader, no reference in harness input, key absent from evidence (`external-harness-byo-deepseek.json`;
graded by the intermediate v2 build `7fb67d76...`, superseded only for the 2 calibration bugs above).
Control with an invalid key: 5/5 failed and reported as failures, not hidden (`external-harness-byo-badkey-control.json`).

**Fresh clone (real execution).** `framework-acceptance.json`, status **passed**, commit `9c0da85`, workdir
`/tmp/dynbench-fresh-accept5`: 25 steps all exit 0, all documented in QUICKSTART. Images built there with
`--no-cache`: harness `dynbench/pilot-harness@sha256:5e052d8c28d56c38472f878dbbf95194a70cd7916a2b2d7dca82058b5c54f2b1`,
grader `dynbench/python-code-grader@sha256:1385d366c3e25ea0a210d140feefb8a08fd4e26058a39aa954b17c1768ce0b81`
(same build context as `3ba82529...`; Docker builds are not bit-reproducible). In that clone:
`pilot real` with `deepseek-flash` (returned `deepseek-flash`), 8 benchmarks x 2: 16 scored, **15 passed, 1 failed**
(real failure kept: `mbpp:sanitized:11`, thinking used all 2048 output tokens, `finish_reason=length`, no code);
8 grader negative controls rejected; adversarial suite 28/28; third-party agent (`byo-agent@sha256:5415127e...`)
16/16 with no reference or key leak; fixture harness 10/10 (boundary only, not a score); 173 unit tests OK.

Not covered here: Docker Desktop on Windows/macOS (no such context on test-host), non-Python code graders,
agents needing tools beyond the model API, and any multi-sample statistics (n=2 per benchmark).

---

# Framework acceptance 2026-10-30 (test-host, fresh clone)

Primary report: `framework-acceptance.json` (from `scripts/framework_acceptance.py`), status **passed**.
Scope: a new user on one Linux Docker host clones the repo, follows `QUICKSTART.md`, fills API keys in
`.env` only, and runs the five pilot benchmarks. Windows/macOS/Docker Desktop are out of scope for this
acceptance and are kept below as earlier exploratory results.

- 21 steps, all exit 0, all documented in QUICKSTART; no config edits beyond copying templates.
- CLI real run: MMLU-Pro 3 tasks, `deepseek-flash`, 3/3.
- `benchforge pilot real`, `deepseek-flash` (returned `deepseek-flash`), 2 tasks x (5 pilot + 3 upstream slices):
  16 scored, 16 passed, 0 failed; 10 code tasks graded in the Docker grader (`--network none`);
  `reference_in_model_input=false` everywhere; 8 grader negative controls all rejected.
- `benchforge pilot fixture`: 10 tasks, fixture harness (fixed answers), all passed, no reference in
  harness input. Boundary evidence only, not a model score.
- Images built in the fresh clone from repo Dockerfiles (`--no-cache`):
  harness `dynbench/pilot-harness@sha256:24bd41f0886a2f8a6e746ce23ce92227568c7699bcdb0e6b3177dac8e4565e85`,
  grader `dynbench/python-code-grader@sha256:e35a9e71ac0714cd683887df721ac736dee276eace003337bcdd15f0c3b287b1`.
- Attempt 1 failed (grader run ID rejected for upstream task IDs containing `:`); kept as
  `framework-acceptance.attempt1-failed.json`, fixed in `3d6ecc8`.

---

# Earlier exploratory run (multi-platform, deferred)

Machine-readable report: `acceptance-report.json` (generated by `scripts/run_acceptance.py`), plus
`grader-negative-control.json` and the per-episode records in `native-windows-unified/`,
`native-linux-unified/`, `native-macos-unified/` (and `native-macos-unified/layers/` for the adapter
layer build). Report `goal_status`: **blocked** (see "Unavailable"). Only hashes are stored: no API
keys, prompts, raw responses, extracted answers or guest passwords.

Host: test-host (one x86_64 machine with `/dev/kvm`), Docker 29.1.3, Ubuntu 24.04.5, Docker
context `default` only. KVM guests were run one at a time. Architecture of the desktop platform:
`docs/desktop_platform.md` (base layer per OS -> adapter layer -> per-episode overlay).

## Evidence classes (never mixed)

| Class | Proves | Does not prove |
| --- | --- | --- |
| fixture harness (`platform_matrix`) | pinned digests run via `DockerContextBackend`, copy transfer, `--network none`, read-only root, cap-drop, limits, reference absent from harness input, grader verdict | any model ability (the harness emits fixed code) |
| real model (`real_model_evaluation`) | `deepseek-flash` called through `.env` config; rule or Docker grading of the real output | leaderboard scores (n=1 per benchmark) |
| native desktop (`native_platform_sources`) | a real vision model drove a real Windows / Ubuntu / x86 macOS desktop through screenshots + keyboard/mouse only, judged by an official or private verifier | official benchmark scores (3 tasks per OS, our own agent loop) |

Negative controls (no action) and oracle controls (known-good command) are verifier checks, not model results.

## 1. Verified by real execution

**Fixture harness matrix** (task `HumanEval/0`, same verifier): `linux-container` on `default` passed.
harness `dynbench/pilot-harness@sha256:021c90cf09aeaf7548714248176d5c7b170d1afd8e5b6f39265e862e45948432`,
grader `dynbench/python-code-grader@sha256:99b03d144a4d40a9832479570fbaa997c2b6d015847afb89a90890bdf79c9b54`.
Grader negative control: wrong logic and empty submission both rejected (`official_test_failed`).

**Real model** `deepseek-flash` (requested and returned `deepseek-flash`, config fingerprint
`a6c97fb1...`): 8 benchmarks x 1 task, 8 scored, 8 passed, 0 failed. MBPP and HumanEval (+ minis)
were graded inside the Docker grader; `reference_in_model_input=false` for all. Each record keeps
token usage, response hash and grader status. Older real failure kept: `results/smoke/real-model-pilot.json`
(HumanEval/0 truncated at 512 output tokens).

**Native desktop, unified platform** (models `openlux-sonnet46` -> `claude-sonnet-4-6`,
`openlux-gpt54-mini` -> `gpt-5.4-mini`; max 15 steps; controls OK on every task):

| Platform | Runtime image | Layer chain | Task | sonnet-4-6 | gpt-5.4-mini |
| --- | --- | --- | --- | --- | --- |
| Windows 11 Pro 23H2 22631 (tiny11) | `dockurr/windows@sha256:16fd7c39...` | `win-base` `57b12d72...` -> `win-desktop` `b7a32ff6...` | WAA notepad `366de66e` (official evaluator) | pass (13 steps) | fail (15, max_steps) |
| | | | WAA file_explorer `1876fe7f` | pass (14) | fail (15, max_steps) |
| | | | WAA settings `9504989a` (with reset) | pass (12) | fail (15, max_steps) |
| Ubuntu 22.04 (OSWorld image) | `happysixd/osworld-docker@sha256:0e6497a9...` | `linux-base` `6bf667a8...` | OSWorld `e0df059f` (official evaluator) | pass (8) | pass (5) |
| | | | OSWorld `28cc3b7e` | fail (15) | fail (15) |
| | | | OSWorld `bedcedc4` | fail (15) | fail (15) |
| macOS 15.8.2 x86_64 (Docker-OSX/KVM) | `sickcodes/docker-osx@sha256:3a3c82c7...` | `mac-base` `d8a4a863...` -> `mac-desktop` `2b188c91...` | TextEdit draft (ported from WAA) | pass (14) | fail (12) |
| | | | Finder new folder (ported) | pass (8) | fail (5) |
| | | | Finder move folder (ported) | pass (15) | fail (15) |

Totals (agent loop v3, `dynbench-desktop-episode/v3`, the same loop on all three desktops): Windows 3/6, Linux 2/6, macOS 3/6; claude-sonnet-4-6 7/9, gpt-5.4-mini 1/9 (all failures kept). WAA evaluation runs in
`windowsarena/winarena@sha256:869afffe...`. The macOS row is a non-Apple x86 guest with DynBench-ported
tasks and private SSH verifiers: not MacArena, not Apple Silicon, not macOS Docker Desktop.

**Adapter layer** `win-desktop`: really built on `win-base` by `WinDesktopRecipe` (guest server launched hidden via `wscript.exe //B`, console QuickEdit off, clean Documents) and frozen; the boot check reached the desktop in 18.4 s with no visible console window (only `explorer` owns a window), see `native-windows-unified/layers/`.

**Why Windows went from 0/6 to 3/6**: in round 1 the `win-base` logon task started the guest server in a visible cmd window in the middle of the desktop that held keyboard focus; models typed into it, and clicking it could freeze the server (QuickEdit). Round-1 records (loop v2, 0/6) are kept in `native-windows-unified/round1-win-base-loop-v2/`. The loop-v2 rounds for Linux (3/6) and macOS (1/6) are kept in `native-linux-unified/round1-loop-v2/` and `native-macos-unified/round1-loop-v2/`; all three platforms were rerun with loop v3 so they share one agent loop. Failed `win-desktop` builds (schtasks password-prompt hang, desktop.ini false positive) are kept in `native-windows-unified/layers/superseded/`.

**Adapter layer** `mac-desktop`: really built on `mac-base` by `MacDesktopRecipe` (auto-login,
no sleep, no window restoration, cleaned user files, formatted BaseSystem stub) and frozen; the boot
check reached a clean Dock/Finder desktop in 91.9 s (`native-macos-unified/layers/`).

Real failures kept under `superseded/` with READMEs: Windows settings runs whose negative control
passed (golden image already in the target timezone; fixed with an adapter reset); macOS runs that
crashed on a read-only BaseSystem mount; macOS runs where models saw the boot/login screen (no
auto-login, SSH ready before the desktop); mac-desktop v1/v2 builds that left a restored TextEdit
window and an unreadable-disk dialog; a v3a build that failed on a zsh glob. Previous single-task
round (official WAA VM, first Docker-OSX run, OSWorld provider): `previous-round/`.

## 2. Code path / unit tests only

- `DockerContextBackend` routing to `desktop-linux` and `desktop-windows` contexts.
- Adapter layer for Linux (the build path is generic and unit-tested, but OSWorld tasks currently
  run directly on `linux-base`).

## 3. Unavailable in this environment

Nested-virtualization probe (`nested-virt/*.json`, `scripts/platform/probe_nested_virt.py`, booted each
guest from a throw-away overlay, nothing installed): test-host has `kvm_intel nested=Y`.
- Windows guest, runtime default (`VMX=N`, dockur disables it for Windows): `VirtualizationFirmwareEnabled=False`.
  With `VMX=Y`: `VirtualizationFirmwareEnabled=True`, `VMMonitorModeExtensions=True`. WSL2 / VirtualMachinePlatform /
  Hyper-V features are all `Disabled` (not installed yet).
- macOS guest, default CPU model: `kern.hv_support=0`, no `VMX` CPU feature. With `+vmx` in `CPUID_FLAGS`:
  `kern.hv_support=1`, `VMX` present.

So Docker Desktop is technically installable inside both test-host guests (it runs its own Linux VM and needs this nested
virtualization), but it has not been installed or run. Rows stay `unavailable` until that is really done.


- macOS Docker Desktop (`desktop-linux`) and Windows Docker Desktop (`desktop-windows`): no such
  contexts on test-host. Not substituted with Linux results. Even when available they would only prove
  Linux-container compatibility, not native GUI behaviour.
- Official MacArena (Apple Silicon macOS VMs) and official benchmark-scale scores.


## DeepSeek official-API retest (2026-10-30, test-host, real model)

Checked against https://api-docs.deepseek.com and live responses: base URL `https://api.deepseek.com`,
OpenAI-compatible `/chat/completions`, Bearer key. Thinking is on by default; `thinking: {type: disabled}`
turns it off; reasoning tokens count against `max_tokens`. `/models` for this key lists `deepseek-flash`
and `deepseek-v4-pro`. Records now keep `reasoning_tokens` and `cached_input_tokens` (numbers only) and an
`output_truncated` flag; `reasoning_content` is never stored or graded.

`benchforge pilot real --limit 3 --max-output-tokens 4096`, 17 tasks per config (5 pilot + 3 upstream slices;
mini sets have 2 tasks), 9 code tasks graded in `dynbench/python-code-grader@sha256:99b03d14...` with `--network none`:

| config | requested -> returned | passed/failed/unscored | truncated | in / out / reasoning tokens |
| --- | --- | --- | --- | --- |
| deepseek-flash (thinking default) | deepseek-flash -> deepseek-flash | 17/0/0 | 0 | 1726 / 4846 / 4341 |
| deepseek-flash-nothink | deepseek-flash -> deepseek-flash | 17/0/0 | 0 | 1284 / 1250 / 0 |
| deepseek-pro | deepseek-v4-pro -> deepseek-v4-pro | 17/0/0 | 0 | 2627 / 8558 / 7958 |

Each run: 8 grader negative controls all rejected; `reference_in_model_input=false` everywhere.
Truncation probe (`--max-output-tokens 64`, pilot only): 4 passed, 1 real failure kept (HumanEval/0
`finish_reason=length`, code extraction failed). Balance 97.43 -> 95.09 CNY for these runs.
Files: `deepseek-official-*.json`. Tiny n; this is a pipeline acceptance, not a leaderboard score.


## Desktop platforms rerun (2026-10-30 13:09-14:29 +08:00, test-host, real execution)

Same layers and tasks as the earlier round, run again in this round; one VM at a time
(Windows -> macOS -> Linux), every episode on a fresh overlay, all containers removed afterwards.
Summary: `rerun-20261030/summary.json`; per-episode records in `rerun-20261030/{windows,macos,linux}/`.

| platform | runtime image | guest | verifier | controls | sonnet-4-6 | gpt-5.4-mini |
| --- | --- | --- | --- | --- | --- | --- |
| Windows (tiny11, KVM) | `dockurr/windows@sha256:16fd7c39...` + `windowsarena/winarena@sha256:869afffe...` | Windows 11 Pro 22631.2715 | WAA official evaluator | 3/3 ok | 3/3 | 1/3 |
| macOS (Docker-OSX, KVM, x86) | `sickcodes/docker-osx@sha256:3a3c82c7...` | macOS 15.8.2 (24H232) | DynBench ported verifier | 3/3 ok | 2/3 | 0/3 |
| Linux desktop (OSWorld Ubuntu, KVM) | `happysixd/osworld-docker@sha256:0e6497a9...` | Ubuntu 22.04.3 | OSWorld official evaluator | 3/3 ok | 1/3 | 1/3 |

Model episodes: 8 passed, 10 failed (of 18). Controls: every negative control failed and every oracle
control passed. `reference_in_model_input=false` everywhere. Failures kept. Notable: sonnet-4-6 failed
macOS TextEdit after 5 invalid `triple_click` actions (not in the action set) - an action-vocabulary gap in
the harness, not a grader error. [Corrected: that probe image was malformed; `deepseek-flash` does accept images, see `vision-probe-20261030.json` and the DeepSeek desktop section.] Original text: DeepSeek (`deepseek-flash`) rejects image input (HTTP 400), so it cannot
drive these screenshot-only tasks; desktop episodes use OpenLux vision models.
Run-to-run variance vs the earlier round (Win 3/6 -> 4/6, macOS 3/6 -> 2/6, Linux 2/6 -> 2/6) shows n=1 per
task is not a stable score.

## DeepSeek desktop run (2026-10-30, test-host)

`deepseek-desktop-20261030/summary.json`: DeepSeek official API `deepseek-flash`, thinking on and off, screenshot-only agent on the same Windows (WAA official evaluator), macOS (ported tasks) and Linux (OSWorld official evaluator) layer chains, 3 tasks each, 1 attempt. Controls 18/18 as expected. Model 3/18 passed (thinking 2/9, no-thinking 1/9); all failures kept. All requests HTTP 200, returned model `deepseek-flash`, reference never in model input. Three harness bugs found and fixed during the run (long QMP socket path, strict JSON action parsing, raw `meta_l` key name); passes that hit them are in `deepseek-desktop-20261030-superseded/` and not counted. `vision-probe-20261030.json` supersedes the earlier probe: `deepseek-flash` reads images; `deepseek-v4-pro` returns 200 but cannot see them.
