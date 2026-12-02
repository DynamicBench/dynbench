---
name: add-benchmark
description: Onboard one benchmark into DynBench (intake, hand-built kind, or re-pin) on its own branch, ending in a passing paid certify record and the merge gate. Use when asked to add, onboard, integrate or re-pin a benchmark, or when a worker is given a benchmark id/location and a budget.
---

# Add a benchmark

You are a worker onboarding **one** benchmark on **one** branch. The procedure is
[docs/arch/onboarding_sop.md](../../../docs/arch/onboarding_sop.md); read it first, then
[docs/arch/adding_benchmarks.md](../../../docs/arch/adding_benchmarks.md) and
[docs/arch/intake.md](../../../docs/arch/intake.md). This skill is the checklist around it. Done means
`bench certify` passes with a committed record and `scripts/ci/certify_changed.py` passes; not your opinion.

## Inputs (ask for any missing one before spending anything)

A dispatcher usually hands you one brief from `dynbench bench queue --only ready` (location, final id, path, kind,
judge, starting budget, base branch); the table below is what it fills in. A benchmark the queue lists under
`kinds` waits for its shared kind: do not start it. Before anything paid, do the brief's `prechecks` yourself
(license class, file sizes under the intake cap, and 3-5 upstream rows through `bench controls` offline: golds pass,
hedged and wrong answers fail, every answer format or checker exists). If one fails, stop and report it: that is a
useful result, not a failure of yours.

| input | example |
| --- | --- |
| benchmark location | `hf://datasets/allenai/ai2_arc`, `git+https://github.com/o/r` |
| final id | `arc-challenge-upstream` (`<name>-upstream` for upstream data) |
| base branch | `dev` |
| model config + cheap model | `.local/configs/models.local.toml`, `gemini-3.8-flash` |
| judge model (judge kinds only) | `gemini-3.8-flash` |
| budget | e.g. 10 intake agent calls, 20 judge calls, 4 smoke requests (2 rows + one retry) |

## Never

- push, merge, approve reviews, run `intake integrate`, publish, or edit another benchmark's files;
- edit shared files (`catalog.json`, `configs/sources.json`, `configs/inventory.json`,
  `configs/benchmarks/tracker.json`, `configs/i18n/en.json`, shared kind code).
  Only exception: registering a **new** kind (one line in `kinds/__init__.py`, one entry in
  `configs/capabilities.json`). If anything else in shared code needs to change, stop and report it;
- print a key, pass one on the command line, or copy `.env` into the branch;
- go over budget. Before each paid command, count the requests it will send; if the total would pass the
  budget, stop and report.

## Steps

1. **Branch.** `git worktree add .claude/worktrees/<id> -b onboard/<id> <base>` (or work in a checkout you
   were given). In a worktree, do not `pip install`; run the CLI from the main checkout's venv against the
   worktree's code, with the wave's scoped `.wave.env` (or main checkout's `.env` for standalone runs):

   ```bash
   PYTHONPATH=src <main>/.venv/bin/python -m dynbench --env-file <wave-or-main-env> <command> ...
   ```

   The worktree's state dir is its own `.local/` (not committed).
2. **Pick the path** (SOP §1): A intake, B hand-built, C re-pin, D composed (`docs/arch/composable_tasks.md` — preferred for multimodal, judge/rubric, web/MCP/agent, and hash-only non-commercial datasets).
3. **Build it** (SOP §2A / §2B / §2C / Path D `docs/arch/composable_tasks.md`). Things the pilot workers got wrong:
   - the intake agent is a hint: `needs_review` on rows with a question and a gold answer means try a
     hand-written mapping (`--mapping`), not give up. When the inspection already shows the fields,
     writing the mapping by hand first (`--until inspected`, then `--mapping`) is fine and costs no calls;
   - slice size: take the whole split the kind grades correctly (pilots: 128 to 1150 tasks); `default_limit`
     in the entry keeps runs small. Sample only if upstream is very large, and write the rule down;
   - take the subset an existing kind grades correctly (SOP "Taking a subset"); write the rule and the
     dropped count in `source.json`;
   - rename the staged id to the final id and copy the staged files to `benchmarks/<id>/` and
     `configs/benchmarks/entries/<id>.json` yourself (in the per-file entry format of the SOP); keep the
     mapping or build script in the branch so the slice can be rebuilt;
   - port an upstream scorer when one exists, pinned by commit and license;
   - license undeclared or non-commercial: commit ids and hashes only;
   - intake controls only check that the gold matches itself, so a staged `math` / `math-expr` slice can
     keep golds no answer could match (prose, "x or y", equations, `\text{...}`, `$`/`\boxed` wrappers).
     Read a sample of staged golds; drop or rebuild with a script if they are not plain expressions.
4. **Offline certify** until it passes: `dynbench bench certify <id>`. Free; repeat as often as needed.
5. **Paid certify, last** (after the files are final):

   ```bash
   dynbench bench certify <id> --config <config> --models <cheap model> --limit 2 [--judge <model>] \
       --output configs/benchmarks/certified/<id>.json
   ```

   Judge kinds need `--judge` (controls otherwise skip and the gate rejects the record). Terminal / SWE: add
   `--controls-limit N` and report N. Hard math / long-reasoning benchmarks: add
   `--max-output-tokens 16384` (the 4096 default truncated an Omni-MATH row and failed smoke). Smoke
   fails on truncated or unscored rows, not on wrong answers; if it fails, one retry with the fix (2 more
   requests) is within budget: say so in the report. Never commit a record whose status is `fail`.
   Any edit to the entry, tasks or source afterwards makes the record stale: rerun this step.
6. **Commit** only this benchmark's files (SOP §4), message names the id, task count, path and any kind
   registration. Do not push.
7. **Checks** (after the commit: the gate compares commits, so uncommitted files show as "no benchmark
   changes").

   ```bash
   python -m pytest -q && python scripts/ci/check_contracts.py
   python scripts/ci/certify_changed.py --base <base>
   ```

   In a worktree, prefix each with `PYTHONPATH=src` and use `<main>/.venv/bin/python`.
   The gate must print `"ok": true` with your benchmark listed. If a check fails, fix, rerun step 5 if
   the benchmark's files changed, and amend the commit.
8. **Status files: report, do not edit.** `configs/benchmarks/tracker.json`, `configs/inventory.json` and
   `configs/i18n/en.json` are shared by every worker; parallel edits conflict. The maintainer applies these at
   merge from your hand-back (item 8 below): the tracker item to delete or move to `onboarding`, the inventory
   line (area, name, upstream, a one-line Chinese note and its English). If you were asked to review a
   benchmark (L3), append an `"by": "agent"` review to `configs/benchmarks/reviews/<id>.json` (your own file)
   with the record's fingerprint. Never write `"by": "human"`.

## Hand-back report (your final message, in this order)

When a dispatcher runs you (`scripts/dispatch/codex_wave.py`, SOP "Automated waves"), also write the same content
machine-readably to `.local/handback.json` (`dynbench-handback/v1`) before the final message, and start the final
message with `STATUS: done`, `STATUS: blocked: <reason>` or `STATUS: failed: <reason>`.

1. Branch and commit; gate result.
2. Certify record summary: status, each check, models, judge.
3. Task count, selection rule, dropped rows with counts.
4. License class (permissive / non-commercial / none-declared).
5. What you could not check, and why.
6. **Paid requests**, one line per paid command: command, model, requests sent.
7. **Help needed**: every point where you were stuck, guessed, or the SOP / this skill was wrong or
   missing something, with what you did. Write "none" if there were none. Maintainers use this to fix
   the SOP.
8. **Status changes for the maintainer**: the tracker item (delete, or stage `onboarding` + `catalog`), and the
   inventory line: `{"id", "year", "name", "status": "integrated", "tier": "T0|T1|T2|T3", "priority": 1|2|3, "catalog": ["<id>"], "upstream", "note"}` with
   one of the 8 valid inventory groups (`knowledge`, `instruction`, `math`, `code`, `factual`, `multimodal`, `swe`, `gui`), plus the note's English.
