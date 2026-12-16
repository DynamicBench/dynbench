---
name: sota-fail-screen
description: Run DynBench's cost-optimal SOTA-Fail and Evolving screening pipeline from tiered cascade filtering and frozen multi-SOTA panel confirmation through false-negative verification, sharded dynamic state sync, and maintainer-gated release publishing. Use when screening benchmarks for SOTA-Fail candidates or updating Evolving state.
---

# SOTA-Fail & Evolving Screening Workflow

This skill guides the end-to-end SOTA-Fail and Evolving pipeline defined in
`docs/arch/sota_fail_sop.md`. Only benchmarks that have passed `verify-benchmark` (`certified`)
may enter screening.

## Governance Guardrail (Mandatory)

- **AI agents may run** screening, cascade filtering, panel freezing, `sota verify`,
  `sota sync-state`, `sota candidates`, and read-only maintenance planning
  (`dynbench.maintenance.build_maintenance_plan`), producing audited reports and staging archives
  with `human_review_required: true`.
- **AI agents must NEVER** run `dynbench review` to approve tasks, freeze final publishable
  collections without maintainer approval, or run `dynbench publish release` / push tags or
  Hugging Face datasets on their own. Stop at the review hand-off and present the candidate
  report to a human maintainer.

## Dual-Gate 0%-FN Screening Rules (Mandatory)

0. **Two-Tier Judge Policy & Cross-Gateway Handoff (`configs/benchmarks/judge_policy.json`)**:
   - Check every judge-using benchmark's `judge_tier` before launching:
     - `equivalence_checker`: use a standardized non-self-judging check model (e.g. `qwen-plus`,
       `deepseek-v4.1-flash`, or `gemini-4-hydrogen`); `merge-handoff` allows same-canonical-model
       cross-gateway merges and audited non-self-judging check-model substitutions while keeping core
       task/grader hashes strictly locked.
     - `rubric_scorer`: align final evaluation to `official_judge_models`; substituting a different
       judge model across stages strictly raises `ProtocolDriftError`.
   - Self-judging (candidate and judge in the same model family) is strictly forbidden.

1. **Gate 1 — Un-truncated Long-Context Endpoint Check (Pre-Run)**:
   - Before any large screening sweep, probe every panel and judge endpoint with long prompts and
     long responses to verify zero silent truncation.
   - **Explicit warning**: some proxies/gateways silently middle-truncate long inputs or tool
     outputs (e.g. injecting `[... bytes omitted ...]`) without returning an HTTP error. Silent
     middle-truncation systematically creates false negatives and corrupts SOTA-Fail candidates.
     If detected, stop immediately, switch to a verified un-truncated endpoint, and archive the
     tainted journal before re-running.
2. **Gate 2 — 0%-FN Forensic Taxonomy (Post-Run Audit)**:
   - Classify every `0/K` unanimous failure before forwarding to human review; **only class 5**
     may enter the SOTA-Fail candidate queue:
     1. `truncation` (`output_truncated: true` or silent middle-truncation) → raise
        `--max-output-tokens` or fix endpoint, then archive & clean re-run.
     2. `infra_oom` (container/KVM OOM, timeout, `passed: null` / `unscored`) → fix infra & re-run;
        never count as a model failure.
     3. `judge_fn` (extractor regex bug, unaccepted LaTeX/code equivalence, judge prompt ambiguity)
        → fix extractor/judge, re-certify, then archive & clean re-run.
     4. `upstream_defect` (broken ground truth, contradictory rubric, corrupt media) → mark
        `disputed`/`retired` and exclude.
     5. `true_sota_fail` (classes 1–4 ruled out, controls healthy, full panel valid `0/K` fail) →
        forward to human maintainer `dynbench review`.

## Post-Fix Archive + Clean Re-run & Periodic Cadence

- **Post-fix archive + clean re-run**: whenever a benchmark grader, extractor, endpoint truncation
  issue, or upstream revision pin is fixed, archive prior journals/caches first, then re-run on a
  fresh journal path and new `--cache` salt before freezing a new panel. Never mix pre-fix and
  post-fix rows in one panel.
- **Periodic cadence**:
  - **Weekly**: run upstream drift & certified fingerprint sweep (`dynbench maintain daily` +
    `dynbench.maintenance.build_maintenance_plan`) and `dynbench sota sync-state` (Evolving
    graduation strictly requires `output_truncated == false` and matching `task_revision`).
  - **Monthly / new flagship release**: re-evaluate `active` tasks older than 30 days under
    `BudgetAccount` guards to confirm `>= 2` independent passes for Evolving graduation.
  - **Quarterly**: prune T0/T1/T2 inventory/tracker tiers and refresh aging (> 90d) certify records.

## Step 0 (Optional): Pareto Cost Planning

Calibrate candidate models on a small slice (`--limit 1` to `5`) and build a cost-optimal
tiered screening plan:

```bash
dynbench bench run --select <benchmarks> --config .local/models.toml \
  --models <cheap_model> <mid_model> <frontier_model> [--judge <judge_model>] \
  --limit 2 --jobs 4 --keep-answers --cache pilot-v1 --journal .local/pilot.jsonl

dynbench sota pareto --journal .local/pilot.jsonl \
  --prices .local/prices.toml --target-tasks 1000 --panel-attempts 3 \
  --judge <judge_model> --archive-out .local/sota_archive_manifest.json \
  --output .local/pareto_plan.json
```

## Step 1: Tiered Cascade Filtering (`sota cascade`)

Drop easy and medium tasks cheaply before sending hard residual tasks to frontier models.
Repeat Weak → Mid → Strong tiers, feeding each output into `--task-filter`:

```bash
# Weak tier (attempts=1)
dynbench bench run --select <benchmarks> --config .local/models.toml \
  --models <weak_model> [--judge <judge_model>] --attempts 1 --jobs 8 \
  --cache sota-s1 --journal .local/sota_s1.jsonl

dynbench sota cascade --journal .local/sota_s1.jsonl \
  --models <weak_model> --output .local/sota_s1_keep.json

# Mid / Strong tiers (chain --task-filter from previous cascade output)
dynbench bench run --select <benchmarks> --config .local/models.toml \
  --models <strong_model> [--judge <judge_model>] \
  --task-filter .local/sota_s1_keep.json --attempts 2 --keep-answers --jobs 4 \
  --cache sota-s3 --journal .local/sota_s3.jsonl

dynbench sota cascade --journal .local/sota_s3.jsonl \
  --models <strong_model> --output .local/sota_s3_keep.json
```

Always report estimated request count before launching large runs.

## Step 2: Cross-Family Multi-SOTA Panel & Freeze (`sota panel`)

Run at least **3 distinct model families** on the filtered residual tasks with independent
attempts (`--attempts 3`, distinct cache salts per attempt, `--keep-answers` enabled for
auditing), then freeze the panel protocol fingerprint (immutable — never overwritten):

```bash
dynbench bench run --select <benchmarks> --config .local/models.toml \
  --models <sota_a> <sota_b> <sota_c> [--judge <judge_model>] \
  --task-filter .local/sota_s3_keep.json --attempts 3 --keep-answers --jobs 4 \
  --journal .local/sota_panel.jsonl

dynbench sota panel --journal .local/sota_panel.jsonl \
  --panel <sota_a> <sota_b> <sota_c> --min-attempts 3 \
  --output .local/frozen_panel.json
```

All downstream commands take `--frozen-panel .local/frozen_panel.json` so rows from mismatched
protocols are dropped (and counted) instead of mixed.

## Step 3: False-Negative Verification (`sota verify`)

Audit candidate `0/K` failures for extractor bugs, truncation, protocol mismatches, or
equivalent unaccepted answers using an independent judge:

```bash
dynbench sota verify --journal .local/sota_panel.jsonl \
  --frozen-panel .local/frozen_panel.json --config .local/models.toml \
  --judge <independent_judge> --output .local/sota_verify.json
```

Inspect every flagged/suspect candidate before forwarding to human review.

## Step 4: Sharded Dynamic State & HF Staging (`sota sync-state`)

Update the sharded SOTA-Fail / Evolving state store (tracking active SOTA-Fail tasks and
graduating tasks confirmed solved with `--confirm-passes 2` into Evolving) and optionally
stage Hugging Face Parquet + JSONL tables:

```bash
dynbench sota sync-state --journal .local/sota_panel.jsonl \
  --frozen-panel .local/frozen_panel.json --verify .local/sota_verify.json \
  --confirm-passes 2 --export-hf-dir .local/hf-sota-fail \
  --hf-org DynamicBench --hf-repo sota-fail
```

Generate the human review candidate list (with 95% Wilson intervals and revision IDs):

```bash
dynbench sota candidates --journal .local/sota_panel.jsonl \
  --frozen-panel .local/frozen_panel.json --verify .local/sota_verify.json
```

> **AI agents stop here** and hand the verify report, candidate list, and staged export path to
> a human maintainer.

## Step 5 (Maintainer Only): Human Review (`review`)

The human maintainer inspects suspect/candidate tasks and approves or rejects each revision:

```bash
dynbench review --kind task --entity-id <revision_hash> \
  --decision approved --reviewer <maintainer_name> --reason "<verification note>"
```

## Step 6 (Maintainer Only): Collect & Publish Release (`sota collect` → `publish release`)

Freeze the verified collection (automatically excluding any candidate flagged in
`--verify`) and publish the release while updating the leaderboard manifest:

```bash
dynbench sota collect --journal .local/sota_panel.jsonl \
  --frozen-panel .local/frozen_panel.json --verify .local/sota_verify.json

dynbench publish release --snapshot <state>/collections/<snapshot>.json \
  --output-dir <release_dir> \
  --update-leaderboard results/leaderboard/releases.json \
  --issue-id <YYYY-Www> \
  --hf-uri hf://datasets/DynamicBench/sota-fail@<rev>
```

To update the static WebUI lifecycle stages 04–06 and per-benchmark `EvolutionPanel`
(`results/sota/summary.json` + sharded `results/sota/tasks/<catalog_id>.jsonl`), a human
maintainer runs the zero-model-call `publish-site` command, inspects the diff, and commits
`results/sota/` manually (AI agents must NEVER generate and commit `results/sota/`):

```bash
dynbench sota publish-site \
  --sota-state-dir .local/sota-state \
  --frozen-panel .local/frozen_panel.json \
  --screen .local/sota_s4_screen.json \
  --verify .local/sota_s5_verify.json \
  --hf-bundle-manifest .local/hf-bundle/manifest.json \
  --output results/sota
```

`publish-site` is read-only on `--sota-state-dir`, excludes all `status == "candidate"` rows
(G4), anonymizes `first_solver` (G6), enforces the pointer-only key whitelist + leak scan, and
never auto-commits or auto-approves.

Non-commercial and `none-declared` benchmarks publish IDs, hashes, and statistical intervals
only — never raw question or answer text.
