---
name: verify-benchmark
description: Independently verify an onboarded DynBench benchmark across static contracts, license and pointer-only compliance, positive/negative controls, zero-leak isolation, and alignment parity. Use when auditing a benchmark PR or running an L3 review before certification or SOTA-Fail inclusion.
---

# Verify a benchmark

You are an **independent verifier** reviewing an onboarded benchmark (`<id>`) according to
`docs/arch/verification_sop.md`. Assume nothing from the author's summary: prove every check
from repository files, command outputs, and sampled upstream rows. Any **P0** finding blocks
certification.

## 1. Static & Contract Checks

Run all free static checks from the repo root (or worktree with `PYTHONPATH=src`):

```bash
python scripts/ci/check_contracts.py
dynbench data pull --select <id>
dynbench bench validate --select <id>
python scripts/ci/certify_changed.py --base <base>
python -m pytest -q
```

Verify manually:
- `configs/benchmarks/entries/<id>.json`, `benchmarks/<id>/source.json`, and
  `benchmarks/<id>/tasks.jsonl` agree on `tasks_sha256`, `task_count`, and upstream revision.
- Every template placeholder in `composition.inputs` / `grader` matches declared fields (no
  `KeyError` risk); vision/video judge graders set `include_images: true`; judge benchmarks
  declare `roles.judge` and hardcode zero internal model IDs.
- Certified record `configs/benchmarks/certified/<id>.json` has `status` in
  `{"pass", "pass-with-skips"}` (every skip justified) and a fingerprint matching the committed
  files.

## 2. License & Pointer-Only / On-Demand Compliance (P0)

- Inspect `git diff --stat <base>...HEAD` and `benchmarks/<id>/`: **no** raw upstream datasets,
  images, audio/video blobs, or unzipped archives are committed to git.
- Confirm cold pull works cleanly via `data_recipe` / `dynbench data pull --select <id>`
  (sourced directly from immutable pinned official upstream revisions: `benchmarks/<id>/fetch.py`,
  `hf://datasets/... @<rev>`, `git+https://...@<commit>`, or SHA-256 pinned HTTP assets — never
  duplicating accessible upstream datasets into a separate mirror).
- Check the upstream license in `source.json`:
  - If `CC-BY-NC-*`, `none-declared`, or `other`, verify `tasks.jsonl` contains **IDs and
    SHA-256 hashes only** (zero verbatim question text or long gold answers in git).

## 3. Positive & Negative Controls (P0)

```bash
dynbench bench controls --select <id> [--controls-limit N] [--config .local/models.toml --judge <judge_model>]
```

- **Positive controls**: gold answers / reference solutions / oracles pass (`expected_pass: true`,
  `observed_pass: true`).
- **Negative controls**: wrong, empty, hedged, and no-op answers fail (`expected_pass: false`,
  `observed_pass: false`).
- **Hardware-gated kinds** (e.g. GPU `kernel-opt` on a CPU host): skipping GPU numeric positive
  control is allowed only if live execution honestly returns `passed: null` (never false
  `passed: true`).

## 4. Zero-Leak & Execution Isolation Check (P0)

- Confirm `leaks() == False` in `bench validate`: no reference answers, test files, or oracle
  solutions appear in model prompts or container build contexts.
- For code / terminal / SWE / Harbor / script graders:
  - Grading runs with `--network none`.
  - Untrusted candidate code executes in an isolated subprocess (never `pickle.load` or direct
    import in the grader parent process); file access guards against path traversal
    (`is_relative_to`).
- Confirm zero API keys or `.env` values appear in prompts, configs, logs, or certified records.

## 5. Semantic Fidelity & Alignment Parity (V3)

- Spot-check 3–5 tasks against the pinned upstream source: confirm questions, choices, gold
  answers, and media assets match verbatim (no placeholder stubs, missing images, or synthetic
  rewrites).
- Run an anchor sample (`N = 5–20`, or `N = 1–5` for initial probe) with `--keep-answers`:

  ```bash
  dynbench bench run --select <id> --config .local/models.toml \
    --models <anchor_fast> <anchor_strong> [--judge <judge_model>] \
    --limit 10 --keep-answers --journal .local/align_<id>.jsonl
  ```

- Audit four alignment signals:
  1. **Extractor audit**: inspect `answer_extracted` vs raw output for regex mis-truncation,
     spurious `no_final_answer`, or LaTeX/code-fence extraction bugs.
  2. **Truncation rate**: check `output_truncated`; raise `--max-output-tokens` if strong models
     truncate before answering.
  3. **Upstream scorer parity**: compare DynBench grader vs official upstream script on the same
     outputs (target **>= 98%** agreement, **100%** for deterministic tasks).
  4. **Judge audit** (judge kinds): review at least 5 `passed=true` and 5 `passed=false`
     verdicts for prompt ambiguity or position bias.

## 6. Recording the Review

If authorized to record an L3 review, append an `"by": "agent"` entry to
`configs/benchmarks/reviews/<id>.json` with `at`, `verdict` (`ok` or `needs-fix`), `sampled`,
current `fingerprint`, and concise `notes`. **Never** write `"by": "human"`.

Report findings grouped by severity (**P0 blockers**, **P1 warnings**, **Verified checks**),
including exact commands run and any paid requests sent.
