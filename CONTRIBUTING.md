# Contributing to DynBench

Thank you for your interest in contributing to **DynBench**! DynBench is designed so both human contributors and AI coding agents follow one clean, verifiable workflow.

## Ways to Contribute

1. **Onboard a new benchmark** — One benchmark = one entry file `configs/benchmarks/entries/<id>.json` + one folder `benchmarks/<id>/`.
2. **Add or improve a harness / environment adapter** — Extend the six-layer injection interfaces (`Data`, `Model`, `Harness`, `Container`, `Environment`, `Grader`).
3. **Improve documentation, tests, or WebUI visualizations**.
4. **Report bugs or verify SOTA-Fail / Evolving results** via GitHub Issues.

## Local Development Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[data,dev]'
```

Keep API keys strictly in `.env` (`chmod 600 .env`) or environment variables. **Never commit `.env`, `.local/`, `data/benchmarks/`, or any credential.**

## Onboarding a New Benchmark

See [docs/arch/onboarding_sop.md](docs/arch/onboarding_sop.md) and [docs/arch/verification_sop.md](docs/arch/verification_sop.md) for the complete specification. In short:

1. Check readiness in the queue: `dynbench bench queue`
2. Add `configs/benchmarks/entries/<id>.json` and `benchmarks/<id>/` (pinned upstream source SHA; never commit raw benchmark datasets).
3. Run offline validation & model-free controls (0 paid API calls):
   ```bash
   dynbench bench validate --select <id>
   dynbench bench controls --select <id> --limit 2
   ```
4. Certify with a real model smoke run (`--limit 2`):
   ```bash
   dynbench bench certify <id>
   ```
5. **Do not edit** `configs/benchmarks/catalog.json`, `configs/sources.json`, or unrelated benchmarks' entries in the same PR.

## Two-Developer / Multi-Contributor Workflow

DynBench is structured so a second developer (or parallel coding agents) can join in under 5 minutes without merge conflicts or host interference:

1. **Trunk-Based `main` PR Workflow**:
   - Branch off `main` (`git checkout -b feat/<topic>` or `bench/<benchmark-id>`), keep PRs focused, and merge back via reviewed pull requests once CI passes. Never force-push `main`.
2. **1-Benchmark-1-Entry Conflict-Free Rule**:
   - Every benchmark lives strictly inside its own `configs/benchmarks/entries/<id>.json`, `configs/benchmarks/certified/<id>.json`, and `benchmarks/<id>/` directory.
   - Because sharded SOTA-Fail state (`<sota-state-dir>/tasks/<benchmark_id>.jsonl`) and benchmark entries are both per-benchmark, two developers can onboard, certify, and screen different benchmarks concurrently with zero merge conflicts.
   - Record verified 0%-FN benchmark/grader defect fixes in `configs/benchmarks/errata.json` (`dynbench-errata/v1`) and verified profiling/equivalence speedups in `configs/benchmarks/acceleration.json` (`dynbench-acceleration/v1`), strictly pointer-only.
3. **Shared GPU / KVM Host Etiquette**:
   - Never disturb another developer's active Docker containers, KVM VMs, or `.local/` run journals. Keep your runs in a dedicated `--journal` path and distinct `--cache` salt.
   - Use `GPUAllocator` / `--grade-jobs` (or explicit `CUDA_VISIBLE_DEVICES` assignment) so CUDA kernel benchmarks (`kernelbench-upstream`, `sol-execbench-upstream`, `phibench-upstream`) hold exclusive GPU slots without timing cross-talk.
   - Respect shared API gateway RPM limits and run small `--limit 2` preflights before launching multi-hundred-task sweeps.
4. **Cross-Maintainer `dynbench review` Gate**:
   - Benchmark onboarding requires passing `dynbench bench certify <id>` and `python scripts/ci/certify_changed.py --base main`.
   - SOTA-Fail candidate approvals (`dynbench review --kind task|release --decision approved ...`) and formal release publishing require an independent human maintainer review — AI agents and automated pipelines must never self-approve or publish.
5. **One-Way GitHub → Hugging Face Data Plane Sync (`dynbench publish export-hf`)**:
   - **GitHub is the single source of truth**; Hugging Face (`DynamicBench/dynbench` / `DynamicBench/sota-fail`) is a strictly one-way, pointer-only public read mirror (never edit rows directly on HF).
   - After merging changes to `main`, a human maintainer stages all 4 standardized Parquet/JSONL tables locally with built-in privacy/leak checks:
     ```bash
     dynbench publish export-hf \
       --output .local/hf-bundle \
       --sota-state-dir .local/sota-state \
       --hf-org DynamicBench --hf-repo dynbench
     ```
   - Unreviewed `status == "candidate"` SOTA-Fail rows are excluded by default (`preview_only: false`). Pass `--include-candidates` **only** for local maintainer review previews (which stamps `preview_only: true` in `manifest.json`).
   - Verify `manifest.json` reports `"privacy_check": "passed"` and `"preview_only": false`, then explicitly upload the staged directory to Hugging Face using your maintainer credentials (`hf upload` / `huggingface-cli upload`).

## Pre-PR Verification Checklist

Before opening a pull request, run:

```bash
python -m unittest discover -s tests -q
python scripts/ci/check_contracts.py
```

If you changed a dataclass in `src/dynbench/core/contracts.py` or `src/dynbench/core/models.py`, regenerate schemas with:

```bash
dynbench schema export
```

If you updated documentation or WebUI files under `site/` or `docs/`, verify the site build and leak gate:

```bash
(cd site && npm ci && SITE_BASE=/ npm run build)
python scripts/site/site_sync.py --leak-check site/dist
```

## Licensing & Governance

All code and documentation contributions are licensed under the **Apache License 2.0** (see [LICENSE](LICENSE)). Please follow our [Code of Conduct](CODE_OF_CONDUCT.md) and review [SECURITY.md](SECURITY.md) before reporting vulnerabilities.
