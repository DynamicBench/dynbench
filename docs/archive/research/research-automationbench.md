# AutomationBench - research note

- Researched: 2026-11-30 (branch research/automationbench)
- Upstream: https://github.com/zapier/AutomationBench (clone HEAD 4a8e1061254004d9dac807054eed33fad7d1ff14, Add Opus 5 max public score to readme)
- Paper: https://arxiv.org/abs/2604.18934
- Access: public GitHub repo, no gating, no auth needed to clone. Runs locally against mock tools; no live SaaS keys.
- License: MIT (LICENSE in repo root, Copyright 2026 Zapier, Inc.; task files carry SPDX-License-Identifier MIT).
- Size: 690 files in the clone; largest file 2.7 MB (support tasks.py, 2791390 bytes); no file over 64 MB, so intake size limits are fine.

## Tasks

- Public set: 600 scored tasks, 100 per domain across 6 domains (finance, hr, marketing, operations, sales, support), plus 200 simple unscored tasks in the simple domain (800 total in the repo).
- Task format: Python dicts in per-domain tasks.py, returned by getter functions. Each dict has example_id, task, prompt (system plus user messages), answer (empty), and info with zapier_tools, initial_state, and assertions.
- Assertions live inside info, alongside initial_state. They are typed dicts, for example google_sheets_row_exists with spreadsheet_id, worksheet_id, and cell_contains. Per-app assertion helpers live under automationbench/rubric/assertions.
- Scoring: strict - a task passes only if every assertion passes; partial credit is secondary.
- A private held-out set exists per the brief; it is not in the public clone, so intake covers the public 600 scored tasks only.
- 47 simulated apps/tools back the tasks; the agent acts through mock tools and is graded on final service state, not on live SaaS.

## DynBench kind fit

- Proposed kind: composed (matches the trackers existing guess).
- Fit: the 47 mock apps map to composed named services, and the per-task assertions map to the env-state grader (check final state of the services after the agent runs).
- Caveat: no existing DynBench entry uses env-state yet, so onboarding AutomationBench is the first user of that grader path - expect shared-kind work before (or alongside) the benchmark itself, per the onboarding SOP (do not dispatch shared-kind work and its benchmarks at once).
- Intake note: tasks live in Python source, not data files, so the declarative mapping step must convert task dicts; file sizes and license are not blockers.

## Help needed

- None blocking. Maintainer to confirm whether the 200 simple unscored tasks should be excluded from the scored set (assumed yes) and whether the private holdout needs any tracking entry.

## Evidence

- Repo: https://github.com/zapier/AutomationBench
- Paper: https://arxiv.org/abs/2604.18934
- Clone layout: CHANGELOG.md, LICENSE, README.md, automationbench, pyproject.toml, tests, uv.lock, visualizer
- README confirms 600 scored + 200 simple tasks, 47 simulated tools, and links the paper.
