# On-Demand Benchmark Data Directory (`data/benchmarks/`)

This directory is **gitignored** (except this `README.md`) and holds benchmark datasets,
hash-pinned remote assets, and materialized task files downloaded **on demand** when you
prepare or run a benchmark.

## Why on-demand?

DynBench keeps the git repository lightweight and license-clean:
- The repository commits only lightweight benchmark definitions (`configs/benchmarks/entries/<id>.json`),
  pinned revisions/hashes (`benchmarks/<id>/source.json`), and fetch recipes/scripts (`fetch.py` or `data_recipe`).
- Raw benchmark payloads (parquets, images, audio, git repos, archives) are fetched into
  `data/benchmarks/` on first use and verified against pinned SHA-256 digests.

## Commands

```bash
# Check what is downloaded vs. available on-demand
dynbench data status

# Download & verify data for selected benchmarks (or a tag like t0-probe / upstream)
dynbench data pull --select aime2026-upstream gpqa-diamond-upstream

# Clean downloaded cache for specific benchmarks (never touches git-tracked files)
dynbench data clean --select aime2026-upstream
```

## Layout

- `data/benchmarks/_assets/<sha256>` — content-addressed remote files (`hf://`, `https://`, `git+https://`) shared across benchmarks.
- `data/benchmarks/<benchmark_id>/raw/` — raw downloaded archives or upstream snapshots for a benchmark's `data_recipe`.
- `data/benchmarks/<benchmark_id>/tasks.jsonl` — on-demand materialized task file (when not committed in git).

## Environment Variables

- `DYNBENCH_DATA_DIR`: override the default `data/benchmarks/` location (e.g., to put datasets on a larger volume).
- `DYNBENCH_DATA_PROXY`: optional HTTP(S) proxy used for dataset downloads (Hugging Face / GitHub) without affecting model API endpoints.
- `HF_TOKEN`: sent only to `huggingface.co` for gated datasets.
