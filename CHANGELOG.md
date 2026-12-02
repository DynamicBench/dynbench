# Changelog

## Unreleased — intake and parallel onboarding

- `dynbench console`: a read-only local web console (standard library server, loopback only, port 4330) over the
  repository and the state directory — plan progress, the onboarding funnel and kanban, a benchmark × model pass
  matrix, dispatched onboarding workers with live, redacted log tails, and evaluation runs, refreshed every 5 s.
  The site's new Console page shows the same views from a build-time snapshot. Certify state, levels and the
  lifecycle moved to `dynbench.benchmarks.board`, shared by the console and `scripts/site/site_sync.py`
  (`public.json` unchanged apart from the new `console` block). See `docs/arch/console.md`.
- One file per benchmark: `configs/benchmarks/entries/<id>.json` (`dynbench-benchmark/v1`) holds the catalog entry
  and its tracked upstream; `configs/benchmarks/catalog.json` is the index (`entries_dir`). Inline catalogs still
  load. `scripts/data/split_catalog.py` migrated the 22 entries and 17 upstreams unchanged.
- `dynbench bench certify <id>`: entry file, catalog load, pinned files, validate and controls on every task,
  upstream tracking, license class, optional two-task smoke run; `pass`, `pass-with-skips` or `fail` per check.
- `dynbench intake`: register, inspect (Hugging Face, GitHub, HTTPS), free pre-check, a cheap model drafts a
  declarative mapping (never code), shared converter, validate / controls / answer-leak gates, staging;
  `intake daily` for scheduled runs; `intake integrate` writes only new files. Kinds: mcq, math, math-expr,
  judge-qa (judge calibrated before staging), code / code-numpy (each reference solution must pass its tests),
  mcq-image (images pinned by sha256).
- Onboarding SOP (`docs/arch/onboarding_sop.md`) for people and sub-agents: one benchmark, one branch, certify as
  the gate.
- `add-benchmark` skill (`.claude/skills/add-benchmark/SKILL.md`): a worker onboards one benchmark from the skill,
  its inputs and a budget, and hands back a report with paid requests and every point it needed help.
- Judge calibration's wrong answer keeps the gold's shape (upstream incorrect answer, changed number, or denial);
  an unrelated answer was read as NOT_ATTEMPTED and tested nothing.
- `--resume` retries rows left unscored by rate limits, transport errors or a throttled judge; screening counts one
  outcome per attempt key. Pass rates carry 95% Wilson intervals. `sota panel` freezes a model panel.
- Upstream slices at 100 tasks for MMLU-Pro, GSM8K, MBPP, SimpleQA, MATH-500, IFEval, MMMU-Pro (SuperGPQA 102).
- Site in Chinese and English: English under `/DynBench/en/`, a 中文 / EN switch on every page. Repository text is
  translated from `configs/i18n/en.json` (Chinese source string → English) into `public.en.json`; untranslated
  strings stay Chinese and are listed by the sync. Docs pages without an English version show the Chinese page.
- Benchmark status page as a tree table: group by area, stage or verification level, then benchmark, then its
  catalog entries; groups start open with the first five rows and a "show more", rows open into notes and entries.
- Homepage portraits are cut out (transparent background) and drawn solid in front of each other; the onboarded
  benchmarks section is always open.
- Site navigation: 首页 / 排行榜 / 接入状态 / 文档; the leaderboard no longer shows test progress (coverage lives on
  the onboarding status page). The status page groups by dispatch state and by year as well, and opens each tracked
  benchmark into its kind, access, size, license, reporting models and data location.
- `configs/benchmarks/tracker.json` v2: 85 tracked benchmarks (classic sets and the 2026 releases used by the
  Claude Opus 5.5, GPT-6.2, Gemini 4, Kimi K3, DeepSeek V4.1 and Qwen reports) with dispatch fields; `new_kinds`
  names the shared kinds still to build. `dynbench bench queue` prints add-benchmark briefs for the ready ones,
  the shared kinds by how many benchmarks they unlock, and what still needs research (SOP "Dispatching").
- A task whose data or environment cannot be reached is an unscored `environment_error` row and the run goes on;
  `--resume` also retries `model_error` and `harness_error` rows. An injected harness whose model call failed
  before it acted is now unscored (`model_error`), not a failure.
- math-expr grader v4: `n!^{k}` is read as `(n!)^{k}`, and math-verify matches of numeric values must also agree
  to a relative 1e-9 (its absolute tolerance accepted 9/(20!)^3 for 1/(20!)^3).
- `setup --select` takes ids, tags, `all` and comma lists like `bench`; desktop host needs follow the environment's
  backends (OSWorld's container backend needs only Docker; macOS takes KVM or tart).
- The tart backend creates its base VM from the pinned image the first time and says plainly when tart cannot run
  (for example a shell under Rosetta).
- Gated Hugging Face datasets: `HF_TOKEN` (from `.env`) is sent to huggingface.co only, as an unredirected header,
  by intake inspection, upstream observers and pinned downloads.
- Parallel workers no longer edit `tracker.json`, `inventory.json` or `configs/i18n/en.json`; they report those
  changes in the hand-back and the maintainer applies them at merge. `docs/arch/orchestrator_prompt.md` is the
  prompt for an agent that dispatches a round of workers.
- Dispatch round 1 (an external orchestrator, 5 batches, 23 benchmarks, 30 paid requests): onboarded SimpleQA
  Verified (999 tasks) and ArXivMath 2026-08 (55); the ARC-Challenge build now keeps all 1172 tasks. Its audits
  found shared grading holes, all fixed: final-letter v2 and final-integer v2 reject hedged FINAL lines
  ("B or A", "18 or 19", "18.5"); math-expr v5 rejects alternatives (`\text{ or }`, 或) and a stray percent outside
  percent questions; judge-qa v2 parses verdicts strictly (the upstream parser read "Answer: B" as CORRECT) and an
  unreadable judge reply is unscored; CDLA-Permissive is a permissive license. Controls gained hedge cases.
- Tracker updated from the worker reports: 20 items re-labelled (ready again after the fixes, or waiting on one of
  ten new shared kinds such as Harbor tasks, SWE log parsers, hash-only task text, large-file import). Queue briefs
  carry `prechecks` (license, file size, grader coverage) the dispatcher runs before handing out work.

## Unreleased — M3

- Track every catalog benchmark upstream: Hugging Face dataset, git remote, HTTPS file and folder observers in `maintain daily`; a pinned slice whose upstream moved blocks as `review_required`.
- Add six upstream slices (SuperGPQA, AIME 2025, MATH-500, IFEval, HumanEval+, MMMU-Pro) and the kinds `math-expr`, `instruction-following`, `code-numpy` and `mcq-image`; image parts reach the model through every protocol and their sha256 enter the prompt hash.
- Add SWE-bench Verified through the `swe-patch` kind: the model edits `/testbed` in the official instance image, the diff is graded in a fresh container with the upstream apply fallbacks and FAIL_TO_PASS / PASS_TO_PASS rule. Only ids, digests and hashes are committed.
- Grow the Terminal-Bench slice from 7 to 22 tasks; tasks whose image build needs a vanished source or whose compose command starts a service are dropped.
- `math-expr` grader v2: unwrap `\(...\)` / `\[...\]` on the FINAL line and drop thousands separators in plain numbers. v1 graded a correct `FINAL: \(12\)` wrong.
- `terminal` and `swe-patch` rows whose episode never got a reply stay unscored (`passed` = null) instead of counting as a model failure.
- Add the per-model `timeout_s` (default 120). The M3 transport errors all ended after about 367 s, which is three 120 s client timeouts plus backoff on a long reasoning reply.
- Grow the desktop slices: OSWorld 3 → 10, Windows Agent Arena 3 → 14, macOS ported tasks 3 → 8, each with an oracle. Infeasible tasks are graded as upstream: they pass only when the episode ends with `fail`, and a feasible task ending with `fail` scores 0. A dict oracle `{"final_action": "fail"}` is the positive control for them.
- The desktop kind passes the model's `timeout_s` to the episode client, which used a fixed 180 s before.
- `bench` reports finishing in the same second no longer overwrite each other; the default name gets a `-N` suffix.

## Unreleased — M1

- Add magpie as a third model gateway beside direct and ModelRouter, pinned by commit in `configs/gateways/magpie.json`; `scripts/gateway/magpie_image.py` builds the image from that commit without vendoring its source.
- Accept only one `provider/model` per magpie endpoint; routing groups, found groups and bare names are rejected when the config loads. Every reply must name the requested model in `X-Magpie-Model`, else it is a `fallback_error`.
- Record `served_model` on `ModelResponse` and every result row; gateway refusals become `gateway_refused` and spent budgets `budget_exhausted`, neither retried.
- Issue a temporary magpie key per run (exact models, TTL, optional token/cost budget), revoke it afterwards and check that the gateway refuses it; `dynbench pilot harness --gateway` hands a harness only the gateway address and that key, by env name.
- Add the `gateway-only` harness network: an internal Docker network shared only with the gateway; such runs cannot also pass host credentials through.

## Unreleased — M0

- Add the unified desktop platform (read-only base layer, adapter layer, per-episode overlay) for Windows, macOS and Linux guests, the desktop agent loop and the `dynbench pilot` entry point.
- Add grader v2 with privilege-separated submission and test workers, adversarial and full-set calibration suites, and the third-party `harness/v1` agent example.
- Add plugin-based benchmarks: catalog v2, the TaskKind registry and `dynbench bench`; integrate Terminal-Bench and SimpleQA.
- Add the Astro + Starlight docs site with a React homepage, goal pages, inventory and capability matching, previewed locally; Pages deploy is opt-in via `PAGES_ENABLED`.
- Add `docs/roadmap/goal_plan.md` (milestones M0–M6) driven by `configs/inventory.json`.
- Read desktop paths from `DYNBENCH_IMAGES` / `DYNBENCH_NATIVE` and private machine names from `DYNBENCH_PRIVATE_NAMES`; records keep placeholders and relative paths, and existing results are redacted with their hashes re-pinned.
- Rename the package and CLI from `benchforge` to `dynbench`; command-line code moves into `dynbench.cli`, the pilot into `dynbench.benchmarks.pilot`, and `scripts/` and `docs/` are grouped by area. Records under `results/` keep the paths and names they were written with.

## 0.3.0 — 2026-10-27

- Add typed extension contracts, JSON Schema exports and capability inspection.
- Add manifest/ETag observations, immutable versions, metadata-only reuse and leased extraction work queues.
- Add canonical JSONL import and authored offline demo tasks.
- Add conservative budget reservations, shared pacing, run locks and incremental/cascade scheduling interfaces.
- Add multi-judge rescoring under new protocols with role bindings and append-only observations.
- Add revision reviews, diversity-constrained failure snapshots, Control calibration/drift and independently retested evolution events.
- Add API-only Agent lifecycle, allowlisted tool loops, MCP tool bridges and generic multimodal input contracts.
- Add submission validation, reviewed public manifests, local static site/source packaging and GitHub workflow templates.

- Load literal local `.env` credentials without shell expansion; preserve existing environment variables.
- Add ModelRouter gateway configuration, native Claude Authorization, bounded paced retries and HTTP-200 gateway error handling.
- Disable automatic model fallback for evaluation, reject reported fallback, and retain only allowlisted model identity metadata.
- Preserve the private three-question smoke suite; real API validation still awaits credentials and connectivity.

## 0.2.0 — 2026-10-23

- Import pinned public MMLU-Pro output archives without model calls or executing upstream code.
- Preserve raw observations and upstream predictions separately from conservative local rescoring.
- Audit question, option and reference changes, missing records, duplicates and ambiguous outputs.
- Export historical common-failure indices, private review previews and fixed retest suites.
- Add `history fetch / import / export / inspect`, a 48-package inventory, and an initial four-package evidence collection.
- Retain historical observations as cross-protocol leads; do not infer current-SOTA failures or capability evolution from incomplete protocols.

## 0.1.0 — 2026-10-22

- Add pinned MMLU-Pro sampling, model configuration and three HTTP provider protocols.
- Add local execution, rule scoring, resumable attempts, append-only scores and public summaries.
- Complete the initial synthetic pipeline demonstration over real source questions.
