# HLE-Diamond — research note

Benchmark: `hle-diamond` (HLE-Diamond)
Upstream: HLE team, 2026-09. 1000-question curated subset of Humanity's Last Exam (HLE), released as HLE approaches its noise ceiling; intended as its successor.
Date verified: 2026-11-29/30 (HF API + README + file tree, unauthenticated).

## Location

- Hugging Face dataset: `cais/hle-diamond`
  - https://huggingface.co/datasets/cais/hle-diamond
  - API: https://huggingface.co/api/datasets/cais/hle-diamond
- Upstream code / judge: https://github.com/centerforaisafety/hle
  - Judge script: `hle_eval/run_judge_results.py` (model-judge grading, same approach as HLE)
- No other mirror found; no separate website / paper download. The dataset lives only on HF.

## Access

- **Gated (auto-approved), not public.** HF API returns `gated: auto`, `private: false`.
- Confirmed live: unauthenticated download of the parquet returns **401** — access requires an HF account that has accepted the gated terms.
- Tracker currently says `access: unknown`; correct value is `gated`.

## License

- **MIT** — HF `cardData.license: MIT`, confirmed in the README.
- No additional use restriction stated in the card. The HLE canary string is present in the README (same canary as HLE); keep it out of training / grading prompts as upstream intends.

## Size and files

- **1000 tasks, single `test` split.**
- File tree (HF `siblings`, 3 files only):
  - `README.md`
  - single parquet file (LFS), **224,204,778 bytes (~224 MB)**
  - `.gitattributes` (LFS pointer)
- **Intake blocker: the single file is 224 MB, well over the 64 MB-per-file intake limit.** Intake cannot fetch it as-is; it needs a split / streaming / chunked-download approach, or a maintainer decision to handle the gated download outside intake. Do not assume the file can be vendored.
- No per-partition files: reasoning / knowledge is a `partition` column, not separate files.

## Task format

- Same schema as HLE: short-answer questions with `question`, `answer`, (rationale / explanation fields) and **image fields** — a subset of questions carry images.
- Split by README / partition column: **500 reasoning + 500 knowledge**.
- Answers are exact short answers (numbers, names, short phrases) — not multiple choice. Grading is by a model judge comparing the model's final answer with the reference answer, as in HLE.
- Load example in README: 1000 rows via `load_dataset("cais/hle-diamond")` (gated auth required).

## Which kind could grade it

- **`judge-qa` fits the text subset.** `JudgedShortAnswer` in `src/dynbench/benchmarks/kinds/judge.py`: short-answer QA graded by a model judge; requires a judge template file + a judge model.
- Precedent in-tree: `simpleqa`, `theoremqa` (theoremqa reuses SimpleQA's grader template, same sha256). HLE-Diamond onboarding should follow the SimpleQA entry pattern and adapt the upstream HLE judge prompt (`hle_eval/run_judge_results.py`) into a DynBench judge template.
- **Image subset has no existing kind.** The existing vision kind is MCQ-only (`mcq-image`); there is no judge+image kind. Options: (a) onboard the text-only subset first, (b) build a new judge+image kind. That is a maintainer decision — see Help needed.
- Judge role required at run time (`--role judge=<config_id>` / `--judge`), as for other `judge-qa` benchmarks.

## Proposed tracker update (do NOT apply here — tracker.json not edited)

```json
{
  "location": "cais/hle-diamond (Hugging Face)",
  "access": "gated",
  "kind": "judge-qa",
  "tasks": 1000,
  "license": "MIT",
  "priority": 1,
  "note": "HLE 团队 2026-09 发布的 1000 题精选集（推理、知识各半），HLE 接近噪声上限后的接替。HF gated（auto），单 parquet 文件 224 MB，超 64 MB 上限，需拆分/流式处理；含图片题目，现有 judge-qa 仅覆盖纯文本子集，图片子集需新 kind 或先只做文本。"
}
```

Tracker today already has `hle-diamond` as `released` / `access: unknown` / `judge-qa` / priority 1; the only changes proposed are `access: unknown -> gated` plus filling in location / tasks / license / note. No `hle*` entry file exists yet under `configs/benchmarks/entries/`.

## Evidence

- HF API `cais/hle-diamond`: `gated: auto`, license MIT, 1000-row `test` split.
- HF file tree: 3 files; parquet LFS 224,204,778 bytes; unauthenticated parquet fetch -> 401.
- README: 500 reasoning + 500 knowledge, partition column, HLE format, canary string, MIT.
- Upstream judge: `centerforaisafety/hle`, `hle_eval/run_judge_results.py`.
- Kind: `src/dynbench/benchmarks/kinds/judge.py`, `JudgedShortAnswer`; precedents `simpleqa`, `theoremqa`.

## Help needed

- Who holds / will provide the HF account that accepts the auto-gated terms and can download the 224 MB parquet? Intake cannot proceed unauthenticated.
- Maintainer decision on the 224 MB single file vs the 64 MB intake limit (split / stream / external download).
- Maintainer decision on the image subset: text-only first, or a new judge+image kind before onboarding.
