# LiveCodeBench Pro — research note

- Benchmark: LiveCodeBench Pro (`livecodebench-pro`), 2025, area `code`
- Tracker state at research time: stage `released`, access `unknown`, tasks 500, kind `composed`, priority 2, reported_by [Sakana Fugu]
- Brief: 500+ 道 ICPC / IOI 级竞赛题，按季度切片防污染；严格隐藏测试。
- Researched: 2026-11-29. Free work only, no model requests.

## Upstream

- Official repo / toolkit: https://github.com/GavinZhengOI/LiveCodeBench-Pro
  - README confirms C++ extraction, LightCPVerifier judge (submodule), Docker / go-judge, and loading both HF datasets below.
- Paper: no arXiv title hit found during research (search came back empty); do not cite a paper link until intake finds one.

## Data location and access

- Main dataset: `hf://datasets/QAQAQAQAQ/LiveCodeBench-Pro`
  - https://huggingface.co/datasets/QAQAQAQAQ/LiveCodeBench-Pro
  - Access: **gated** (auto-approval). Unauthenticated parquet downloads return 401, confirming the gate.
  - License: **Apache-2.0**.
  - Downloads 3282, likes 10 (at research time).
  - 6 quarterly / biannual parquet files under `data/`, total 1,579,582 bytes (~1.58 MB), largest 417,827 bytes — every file well under the 64 MB intake limit.
  - README splits: quater_2024_10_12 (207), biannual_2024_7_12 (387), quater_2025_1_3 (166), quater_2025_4_6 (167), biannual_2025_1_6 (333), quater_2025_7_9 (144). The split counts sum to 1404, so splits overlap or are cumulative — do NOT claim 1404 tasks. Unique task count needs dedup by `problem_id` at intake; tracker keeps 500 until intake counts it.
  - Fields: `problem_id`, `problem_title`, `difficulty`, `problem_statement`, `platform`, `link`, `time_limit`, `memory_limit`.
- Testcase companion: `hf://datasets/QAQAQAQAQ/LiveCodeBench-Pro-Testcase`
  - https://huggingface.co/datasets/QAQAQAQAQ/LiveCodeBench-Pro-Testcase
  - Access: **public** (gated False), license: none declared.
  - Downloads 5851 (at research time). 707 files, 706 per-problem zips, total 15,264,611,131 bytes (~15.3 GB), largest single zip 394,943,318 bytes (~395 MB).
  - **Far over the 64 MB/file intake limit**: the companion cannot be ingested whole as assets. Intake must fetch testcases selectively / per problem, or the grader must download them externally at run time.

## Task format

- Whole-program competitive-programming tasks (ICPC / IOI level), primarily C++.
- Each task: problem statement + platform/link + time and memory limits; the model must produce a complete program reading stdin and writing stdout.
- Grading: hidden tests from the Testcase companion, run through the official LightCPVerifier-style judge (compile + run against hidden input/output, with time/memory limits). Strict hidden tests — answers are not in the main dataset.
- Quarterly / biannual slicing by release date is the anti-contamination mechanism.

## Which kind could grade it

- **Kind: `composed`** (already the tracker value; no new kind needed at the kind level).
- `composed` supports container graders (`CONTAINER_GRADERS = ("script", "program")` in `src/dynbench/benchmarks/kinds/composed.py`), so a composed `program` grader can compile and run a candidate program against hidden tests.
- The existing `code` kind does NOT fit: it is Python function synthesis via a Docker grader, not stdin/stdout whole-program grading.
- Precedent: the original LiveCodeBench (`livecodebench`, 2024) is already `composed`, `hf://datasets/livecodebench/code_generation_lite`, public, with the note "需要 stdin/stdout 式测试的代码判分器" — Pro needs the same stdin/stdout program grader, for C++ instead of Python, plus the hidden-test handling above.
- What intake still has to build: a composed `program` grader for C++ stdin/stdout + LightCPVerifier-style hidden-test execution (compile, run, time/memory limits), and a testcase strategy (selective per-problem fetch or external download in the grader, since the 15.3 GB companion cannot be vendored as assets).

## Intake blockers and notes

- Gated main dataset: intake needs an HF account + auto-approval before any download.
- Testcase companion size (15.3 GB total, max zip ~395 MB) breaks the 64 MB/file intake rule; do not vendor it whole.
- Unique task count is unverified: split rows sum to 1404 but overlap; dedup by `problem_id` at intake and only then correct the tracker `tasks` value.
- No paper link found; do not add one without evidence.

## Proposed tracker item update

```json
{
  "id": "livecodebench-pro",
  "location": "hf://datasets/QAQAQAQAQ/LiveCodeBench-Pro",
  "access": "gated",
  "kind": "composed",
  "tasks": 500,
  "license": "Apache-2.0",
  "priority": 2,
  "note": "500+ 道 ICPC / IOI 级竞赛题，按季度切片防污染；严格隐藏测试。主数据集 gated（自动审批）、Apache-2.0，6 个 parquet 共 1.58 MB；测试用例伴生集公开但共 15.3 GB、单文件最大约 395 MB，超 64 MB 上限，需按题取用或判分器外取；需 composed program 判分器做 C++ stdin/stdout + 隐藏测试判分。"
}
```

(Tracker itself not edited here — maintainer edit. `tasks` stays 500 until intake dedups by `problem_id`.)

## Help needed

- None for research. Intake decisions (HF gated access, testcase fetch strategy, C++ program grader) belong to the intake worker / maintainer.
