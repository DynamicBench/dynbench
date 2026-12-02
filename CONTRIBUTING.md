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

See [docs/arch/onboarding_sop.md](docs/arch/onboarding_sop.md) and [docs/arch/adding_benchmarks.md](docs/arch/adding_benchmarks.md) for the complete specification. In short:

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
