# Pareto-Optimal SOTA-Fail Screening & Archival Workflow

Inspired by Artificial Analysis's **Intelligence-vs-Price / Latency Pareto Curve**, DynBench
minimizes the cost of discovering, verifying, and archiving SOTA-Fail tasks by computing the
empirical capability-vs-cost frontier from a small pilot run and cascading work strictly along
non-dominated frontier models.

## Why Pareto Cascading?

Running a multi-model frontier SOTA panel for $k = 3$ independent attempts across tens of
thousands of benchmark tasks is expensive, and most tasks are solved on attempt 1 by cheaper
models. Meanwhile, models strictly *inside* the Pareto frontier (higher cost and lower-or-equal
pass rate than another available model) waste budget without adding filtering power.

DynBench's `dynbench sota pareto` pipeline:

1. **Unified Cost & Capability Profiling**: Computes per-model pass rate (with 95% Wilson CI),
   latency, token usage, and a **single consistent cost basis** across all scored models in the
   frontier (`usd_per_task` when `--prices` covers all models, `weighted_k_tokens_per_task` when
   every model reports token usage, or `latency_s_proxy` otherwise — never mixing incompatible units).
2. **Exact Pareto Frontier Extraction**: Partitions models into the non-dominated **Pareto frontier**
   (ordered from cheapest anchor through mid-curve knee to flagship apex) and strictly **dominated**
   models to prune before scaling up.
3. **5-Stage Cost-Optimal Check → Analyze → Judge → Archive Flow**:
   - **Stage 1 — Check (Pareto Anchor Pre-Screen)**: Run the cheapest non-trivial frontier model
     (`--attempts 1`) to drop easy tasks via `dynbench sota cascade`.
   - **Stage 2 — Analyze (Pareto Knee Escalation, optional)**: When $\ge 3$ frontier tiers exist,
     run the mid-curve knee model on Stage-1 residuals to eliminate medium tasks at ~10–20% of
     flagship cost.
   - **Stage 3 — Confirm (Frozen Flagship SOTA Panel)**: Run the frontier apex panel (`--attempts 3`,
     `--frozen-panel`, `--keep-answers`) **only** on surviving hard residuals via `--task-filter`.
   - **Stage 4 — Judge / Validity Audit**: Run `dynbench sota verify --judge <judge-model>` **only**
     on 0%-pass candidates to reject extractor mismatches, truncations, or superficial phrasing
     false positives before spending human review time.
   - **Stage 5 — Archive (Human-Gated Review Bundle)**: Emit a hash-pinned `dynbench-sota-archive/v1`
     manifest (`--archive-out`) + `dynbench sota candidates` for maintainer approval (`dynbench review`)
     and collection freezing (`dynbench sota collect`). Non-commercial and `none-declared` benchmarks
     ship IDs and hashes only; automated approval is always disabled (`human_review_required: true`).

## Usage

```bash
# 1. Run a small 1-task or 5-task pilot across candidate screening models
dynbench bench run --select t0-probe --config .local/models.toml \
  --models cheap-model frontier-model \
  --judge judge-model --limit 1 --jobs 4 --keep-answers \
  --cache pilot-v1 --journal .local/pilot_pareto.jsonl

# 2. Compute the AA Pareto frontier, projected cost savings, and 5-stage execution plan
dynbench sota pareto --journal .local/pilot_pareto.jsonl \
  --prices .local/prices.toml \
  --target-tasks 1000 --panel-attempts 3 \
  --judge judge-model \
  --archive-out .local/sota_archive_manifest.json \
  --output .local/pareto_plan.json
```

## Outputs & Contracts

- **`dynbench-pareto-plan/v1`**: Contains `cost_basis`, `pareto.frontier`, `pareto.dominated`,
  `cascade_observed`, `stages` (with exact runnable CLI commands), and `cost_model`
  (`naive_full_panel_cost_units`, `pareto_cascade_cost_units`, `estimated_cost_savings_pct`,
  `cost_reduction_factor`, `dominated_models_pruned`).
- **`dynbench-sota-archive/v1`**: Contains SHA-256 digests of input journals, frontier summary,
  screened candidate IDs, `human_review_required: true`, and `manifest_sha256` (zero raw secrets
  or restricted question prose).
