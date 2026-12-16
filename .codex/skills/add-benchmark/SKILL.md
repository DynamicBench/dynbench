---
name: add-benchmark
description: Onboard one benchmark into DynBench (intake, composed, hand-built kind, or re-pin) on its own branch, ending in a passing paid certify record and the merge gate. Use when asked to add, onboard, integrate or re-pin a benchmark, or when a worker is given a benchmark id/location and a budget.
---

# Add a benchmark

You are a worker onboarding **one** benchmark on **one** branch. Read `docs/arch/onboarding_sop.md`
first, then `docs/arch/composable_tasks.md` and `docs/arch/verification_sop.md`. This skill is the checklist around those SOPs. Done means
`dynbench bench certify` passes with a committed certify record and
`scripts/ci/certify_changed.py` passes — not your opinion.

## Inputs (ask for any missing one before spending anything)

A dispatcher usually hands you one brief from `dynbench bench queue --only ready` (location,
final id, path, kind, judge, starting budget, base branch). A benchmark listed under `kinds`
waits for its shared kind: do not start it. Before any paid call, run the brief's `prechecks`
yourself (license class, file sizes, on-demand/pointer-only compliance, and 3–5 upstream rows
through `bench controls` offline: golds pass, hedged and wrong answers fail, every checker
exists). If a precheck genuinely blocks onboarding, stop and report it.

| input | example |
| --- | --- |
| benchmark location | `hf://datasets/<org>/<repo>`, `git+https://github.com/<org>/<repo>` |
| final id | `<name>-upstream` (`<name>-upstream` for upstream data) |
| base branch | `main` |
| model config + cheap model | `.local/models.toml`, `<cheap_model>` |
| judge model (judge kinds only) | `<judge_model>` |
| budget | e.g. 10 intake agent calls, 20 judge calls, 4 smoke requests (2 rows + 1 retry) |

## Never

- Push, merge, approve reviews, run `intake integrate`, publish releases, or edit another
  benchmark's files.
- Edit shared files (`configs/benchmarks/catalog.json`, `configs/sources.json`,
  `configs/inventory.json`, `configs/benchmarks/tracker.json`, `configs/i18n/en.json`, shared
  kind code). Only exception: registering a **new** kind (one line in
  `src/dynbench/benchmarks/kinds/__init__.py` and one entry in `configs/capabilities.json`).
- Commit raw benchmark datasets, large media archives, `.env`, `.local/`, or any secret value.
  Never print a key or pass one on the command line.
- Exceed the stated request budget. Count requests before every paid command; if the total
  would exceed budget, stop and report.

## Steps

1. **Branch or worktree (agent-agnostic).** Work on a dedicated branch `onboard/<id>` branched
   from `<base>` (either a git worktree such as `git worktree add .local/worktrees/<id> -b onboard/<id> <base>`,
   or an existing worker worktree provided by the dispatcher). In a worktree, do not `pip install`;
   run the CLI from the main checkout's virtualenv against the worktree's source:

   ```bash
   PYTHONPATH=src <main>/.venv/bin/python -m dynbench --env-file <env-file> <command> ...
   ```

   Keep temporary downloads and state inside the worktree's `.local/` (never committed).

2. **Respect the T0-only & on-demand catalog rules.**
   - Commit only lightweight integration logic, hash manifests, and acceleration recipes:
     `configs/benchmarks/entries/<id>.json`, `benchmarks/<id>/source.json`, and an upstream-direct
     `data_recipe` (`benchmarks/<id>/fetch.py` or pinned `hf-dataset` / `asset` pointing directly
     to the official upstream commit — never re-upload accessible upstream data to a mirror).
   - Do **not** check raw upstream datasets or media blobs into git. Verify cold pull works via
     `dynbench data pull --select <id>` (populated under gitignored `data/benchmarks/`).
   - For non-commercial (`CC-BY-NC-*`) or `none-declared` / `other` licenses, commit IDs and
     SHA-256 hashes only — never raw question or answer text. Use Path D (`composed`) with
     `inputs.fields` + `reference.<key>.from` hash pinning.

3. **Pick the path & reuse registered `TaskKind`s** (`docs/arch/onboarding_sop.md` §1–2, `configs/capabilities.json`):
   - **A (intake)**: tabular QA / MCQ / math / code datasets on HF, GitHub, or HTTPS.
   - **B (composed, preferred)**: zero-code declarative tasks (`task_kind: "composed"`) covering single/multi-turn text, image, **audio**, **video**, tools/MCP, sidecars, kernel-opt, judge/rubric graders, and hash-only pointer-only datasets (`docs/arch/composable_tasks.md`).
   - **C (registered or new `TaskKind`)**: reuse existing interactive/sandbox kinds before writing a new one — **19 registered kinds**: `composed`, `desktop` (4-OS Linux KVM: Linux OSWorld-Verified, Windows 11 WAA, macOS KVM Path B MacAgentBench, Android AVD/KVM AndroidWorld), `harbor`, `repo-patch`, `livecve`, `featurebench`, `phibench`, `webarena`, `swe-patch`, `terminal`, `code`, `code-numpy`, `mcq`, `mcq-image`, `math`, `math-expr`, `instruction-following`, `judge-qa`, `livebench-reasoning`.
   - **D (re-pin & periodic refresh)**: update an already-onboarded benchmark to a new pinned upstream revision and refresh its certified record.

4. **Build, pin, and track cleanly.**
   - Treat the intake agent as a hint: if `needs_review` occurs on rows with a valid question
     and gold answer, write a declarative `--mapping` by hand (`--until inspected`, then
     `--mapping`) at zero model cost.
   - Keep the full split that the kind grades accurately (`default_limit` in the entry keeps
     routine runs small). If taking a subset, document the selection rule and dropped count in
     `benchmarks/<id>/source.json`.
   - Pin immutable upstream artifacts in `source.json` (40-char commit `revision`, file SHA-256 via
     `files` / `asset_file`+`asset_sha256` / `asset_files` / `upstream_files` / `shards` /
     `parquet_path`+`parquet_sha256` / `assets`, and OCI digest manifests `image_digests_file` /
     `image_pins_file` / `base_image_pins` or Harbor `@sha256:` digests — never mutable tags).
   - Set `upstream.adapter` to `"pinned-slice"` (never invent an unregistered adapter name) and
     verify periodic tracking coverage (`dynbench maintain daily` / `dynbench.maintenance.build_maintenance_plan`).
   - Port an upstream scorer when available (pin commit and license).
   - **Environment ladder & judge policy**: pick the lightest valid runtime on
     `none -> nondocker-sandbox -> docker -> kvm` (never depend on external Harbor or ad-hoc runtimes; prefer
     no container or the generic Non-Docker sandbox whenever an isolated workspace/Python runtime
     suffices). If the benchmark declares `roles.judge`, inspect the upstream repo/paper and add
     a `configs/benchmarks/judge_policy.json` entry classifying it as either
     `equivalence_checker` (check-model placeholder, non-self-judging) or `rubric_scorer` (value
     model with explicit `official_judge_models` required for final scoring).
   - Commit the build script (`scripts/data/`) or mapping so the slice can be deterministically
     rebuilt during weekly drift sweeps or quarterly T0/T1/T2 inventory pruning.
   - **Post-fix archive + clean re-run**: after fixing any grader, extractor, or upstream pin,
     archive old local run journals/caches before re-running with a fresh `--cache` salt and
     re-running `bench certify`.
   - Inspect a sample of staged `math` / `math-expr` golds to ensure they are clean expressions
     (drop or normalize prose, multi-answer prose, or malformed wrappers).

5. **On-demand pull, validate, controls, and offline certify** (all free; repeat until green):

   ```bash
   dynbench data pull --select <id>
   dynbench bench validate --select <id>
   dynbench bench controls --select <id>
   dynbench bench certify <id>
   ```

6. **Paid certify, last** (only after benchmark files are final):

   ```bash
   dynbench bench certify <id> --config .local/models.toml --models <cheap_model> --limit 2 \
     [--judge <judge_model>] --output configs/benchmarks/certified/<id>.json
   ```

   - Judge kinds require `--judge` (otherwise controls skip and the merge gate rejects).
   - Terminal / SWE / Harbor kinds: pass `--controls-limit N` and report `N`.
   - Long-reasoning / hard math benchmarks: pass `--max-output-tokens 16384` so smoke rows do
     not fail on truncation (smoke fails on truncated/unscored rows, not wrong answers). One
     retry (2 extra requests) is allowed after fixing a truncation or config bug.
   - Never commit a certify record whose `status` is `fail`. Any edit to the entry, tasks, or
     source invalidates the fingerprint — rerun this step if you modify them.

7. **Commit only this benchmark's files** (entry, `benchmarks/<id>/`, certified record, build
   script, and new kind code/tests if applicable). Message must state the benchmark id, task
   count, path, and any kind registration. Do not push.

8. **Run repository checks after committing** (the merge gate compares committed git diffs):

   ```bash
   python -m pytest -q && python scripts/ci/check_contracts.py
   python scripts/ci/certify_changed.py --base <base>
   ```

   Confirm `certify_changed.py` prints `"ok": true` with `<id>` listed. If anything fails,
   fix it, rerun step 6 if benchmark files changed, and amend the commit.

9. **Status files: report, do not edit.** Never edit `configs/benchmarks/tracker.json`,
   `configs/inventory.json`, or `configs/i18n/en.json` directly on a worker branch. Include the
   proposed updates in your hand-back report for the maintainer to apply at merge. If asked for
   an independent L3 review, append an `"by": "agent"` entry to
   `configs/benchmarks/reviews/<id>.json` with the current fingerprint; never write `"by": "human"`.

## Hand-back report (final message, in this order)

When dispatched by `scripts/dispatch/codex_wave.py`, also write the structured hand-back to
`.local/handback.json` (`dynbench-handback/v1`) before your final message, and begin the final
message with `STATUS: done`, `STATUS: blocked: <reason>`, or `STATUS: failed: <reason>`.

1. Branch, commit SHA, and merge gate result.
2. Certify record summary: status, each check, models, judge.
3. Task count, `data_recipe` / on-demand status, selection rule, and dropped row counts.
4. License class (`permissive` / `non-commercial` / `none-declared`) and pointer-only confirmation.
5. Anything you could not verify and why.
6. **Paid requests**: one line per paid command (`command`, `model`, `requests`).
7. **Help needed**: every ambiguity, blocker, or SOP gap encountered (or `none`).
8. **Status changes for the maintainer**: tracker update (`delete` or `onboarding` + `catalog`)
   and inventory line (`id`, `year`, `name`, `status: "integrated"`, `tier`, `priority`,
   `catalog`, `upstream`, Chinese `note` + English `note_en`, valid group in
   `knowledge|instruction|math|code|factual|multimodal|swe|gui`).
