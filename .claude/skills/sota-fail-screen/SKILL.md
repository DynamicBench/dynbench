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
  `sota sync-state`, and `sota candidates`, producing audited reports and staging archives with
  `human_review_required: true`.
- **AI agents must NEVER** run `dynbench review` to approve tasks, freeze final publishable
  collections without maintainer approval, or run `dynbench publish release` / push tags or
  Hugging Face datasets on their own. Stop at the review hand-off and present the candidate
  report to a human maintainer.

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

Non-commercial and `none-declared` benchmarks publish IDs, hashes, and statistical intervals
only — never raw question or answer text.
