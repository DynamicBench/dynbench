# ProgramBench — research note

- Benchmark: ProgramBench (programbench), 2026, area swe
- Tracker state at research time: stage found, access unknown, tasks unknown, kind harbor (guessed), priority 2, reported_by [Claude Opus 5.5, Kimi K3]
- Brief: 从零重建完整程序（John Yang 等，arXiv 2605.03546）；未研究数据和判分方式。
- Researched: 2026-11-29. Free work only, no model requests.

## Upstream

- Paper: https://arxiv.org/abs/2605.03546
- Official repo: https://github.com/facebookresearch/ProgramBench
- HF dataset: https://huggingface.co/datasets/programbench/ProgramBench-Tests
- Evaluator source: eval.py in the repo (41 KB, saved to .local/eval.py)

## Data location and access

- Main dataset: hf://datasets/programbench/ProgramBench-Tests
- Access: public (private false, gated false)
- License: MIT (Meta)
- Downloads 139k, lastModified 2026-10-30T23:01:17Z, size_categories n<1K (at research time)
- HF README says 200 tasks; HF tree is paginated at 1000 entries but covers all 200 tasks, max file 54.8 MB, under the 64 MB intake limit
- GitHub repo counts 201 tasks: 201 task.yaml plus 201 tests.json, max file 2.9 MB
- Count discrepancy: HF says 200, GitHub counts 201. Do NOT claim a final count until intake recounts both sources.

## Task format

- Each task rebuilds a complete program from scratch in a container, starting from a pinned repo commit.
- Per-task dir on GitHub is just task.yaml plus tests.json; on HF each task also has a tests/ dir with actual test code.
- task.yaml gives repository, commit, language, difficulty, and eval_clean_hashes.
- tests.json maps a branch hash to pytest-style test names, with ignored and ignore_reason flags per branch.
- Sample task: src/programbench/data/tasks/abishekvashok__cmatrix.5c082c6/
  - repository: abishekvashok/cmatrix
  - commit: 5c082c64a1296859a11bee60c8c086655953a416
  - language: c
  - difficulty: easy
  - eval_clean_hashes: 776f1c415ab5cb4e73320eb016f8627ae1fc2364c308dace7794989e9fb4a210
  - tests.json branch 79b69dd3fd98, ignored false, tests include tests.test_basic_invocation.test_help_exits_immediately and tests.test_character_styling.test_all_bold_characters_flag

## Scoring

- Source: eval.py, class EvaluationResult (saved to .local/eval.py).
- is_resolved is true only when status equals passed.
- n_resolved counts tests where is_resolved is true.
- score equals n_resolved divided by len(self), or 0.0 when there are no tests.
- Score is the fraction of tests passed per task; a test counts only when its status is passed, not skipped or failed.

## Which kind could grade it

- Kind: harbor is the closest existing workflow (terminal agent plus container verifier), but it is NOT a direct fit.
- Harbor expects task.toml / instruction.md / tests/test.sh, which ProgramBench does not ship.
- composed is a direct-API kind with no container agent environment, so it does not fit a rebuild-in-Docker task.
- LiveCodeBench-Pro precedent points at composed with a program container grader for whole-program grading, but composed lacks the container agent environment ProgramBench needs.
- new_kinds is a dict of not-yet-built kinds, so a new kind is a real option; the likely outcome is a new kind or a harbor adapter, not a direct harbor fit.

## Blockers and help needed

- Task count discrepancy: HF README says 200 tasks; GitHub tree has 201 task dirs (201 task.yaml + 201 tests.json). Needs a maintainer decision on which count is canonical.
- Kind decision needed: new kind vs harbor adapter. No existing kind grades a from-scratch rebuild in a container directly.
- No model requests were made; all findings are from public files (free work only).

## Proposed tracker update

```json
{
  "location": "https://github.com/facebookresearch/ProgramBench",
  "access": "public",
  "kind": "harbor",
  "tasks": 200,
  "license": "MIT",
  "priority": 2,
  "note": "从零重建完整程序（John Yang 等，arXiv 2605.03546）；HF 数据集公开、MIT，200 个任务（GitHub 为 201 个，待核对）；判分为通过测试占比；无现有 kind 可直接判分，最接近 harbor 但需新 kind 或 harbor 适配器。"
}
```

## Evidence

- Paper: https://arxiv.org/abs/2605.03546
- GitHub: https://github.com/facebookresearch/ProgramBench (201 tasks: 201 task.yaml + 201 tests.json; max file 2.9 MB)
- HF dataset: https://huggingface.co/datasets/programbench/ProgramBench-Tests (public, MIT, 139k downloads, private false, gated false, lastModified 2026-10-30T23:01:17Z; HF tree covers all 200 tasks, max file 54.8 MB, under 64 MB)
- Sample task: https://raw.githubusercontent.com/facebookresearch/ProgramBench/main/src/programbench/data/tasks/abishekvashok__cmatrix.5c082c6/task.yaml
- Scoring source: .local/eval.py (class EvaluationResult; score = n_resolved / len(self))
- Local saved evidence: .local/eval.py, .local/gh-tree.json, .local/hf-tree.json
