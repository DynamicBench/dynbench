# MultiChallenge - research note

- Researched: 2026-11-29/30 (branch research/multichallenge)
- Tracker entry (configs/benchmarks/tracker.json:98): id `multichallenge`, name MultiChallenge, stage `released`, area `instruction`, year 2025, access `unknown`, kind `composed`, priority 3, note "多轮对话里的指令保持、记忆和自洽，裁判判分。"
- NOTE: the brief said state `research`, but tracker.json literally says stage `released`. The dispatcher should confirm which stage is intended; this note does not edit tracker.json.

## Upstream location

- GitHub (code + full data): https://github.com/ekwinox117/multi-challenge
- Hugging Face (parquet mirror): https://huggingface.co/datasets/ekwinox117/multi-challenge
- Local copies in this worktree (tmp only, not committed): `tmp/multichallenge/upstream/` (13M clone) and `tmp/multichallenge/test.parquet` (956K).

## Access and license

- GitHub repo is public: GitHub API reports `private: false`, `license: null`, no description, no homepage. No LICENSE file in the clone (checked 2026-11-30, HEAD `5ccefcc` "fixed axis names, minor bugs."). README has no license, arXiv link, or citation block.
- Hugging Face dataset is GATED: unauthenticated `GET /api/datasets/ekwinox117/multi-challenge` returns HTTP 401 `{"error":"Invalid username or password."}` (checked 2026-11-30). Control check the same day: `rajpurkar/squad` returns HTTP 200 unauthenticated, so the 401 is specific to this dataset, not the network. File downloads (`/resolve/main/README.md`, `/parquet`) also return 401 without auth. The local `test.parquet` was downloaded 2026-11-29 (presumably with a token); its license field cannot be re-checked without auth, and the parquet schema metadata carries no license.
- License: UNKNOWN / none declared anywhere checked (no LICENSE file, GitHub API license null, HF metadata unreachable without auth). Intake cannot treat this as openly licensed; a maintainer must decide whether the public GitHub copy is usable as-is.
- Paper link unverified: the README names the benchmark "MultiChallenge: A Realistic Multi-Turn Conversation Evaluation Benchmark Challenging to Frontier LLMs" but links no paper; an arXiv API query for "MultiChallenge" returned no match in this session. Do not cite an arXiv id until one is confirmed.

## Size (intake 64 MB/file rule)

- `tmp/multichallenge/upstream/data/benchmark_questions.jsonl`: 2.2 MB, 273 rows.
- `tmp/multichallenge/test.parquet`: 956 KB, 266 rows, sha256 `2711646aba61f814823297714aaf757e3a1b71c66c501402231de48490650515`.
- Both files are far under 64 MB. No size problem.

## Task counts and the 7-row gap

- GitHub JSONL: 273 rows. HF parquet: 266 rows. HF is a clean subset of GitHub: HF-only ids = none; GitHub-only ids (7):
  - `674568562274da0299d9b121`, `6765f4400e0c1f56ddde8290`, `6765f440b0ca0453b824ac33`, `6765f441d19c1caaffcdba35`, `6765fc5ec794f0de7ce718ad`, `67819bbb6e1295dafab2cd03`, `6781aa53113b7dd6a81d27cb`
- Axis counts (HF / GitHub): INFERENCE_MEMORY 109 / 113, INSTRUCTION_RETENTION 69 / 69, SELF_COHERENCE 48 / 50, RELIABLE_VERSION_EDITING 40 / 41.
- Recommendation: pin the GitHub 273-row file as the source of record (public, no auth, superset), and record the HF 266-row snapshot as the known gap. Intake must pick one snapshot; do not mix them.

## Task format

HF parquet columns: `question_id` (string), `axis` (string), `conversation` (struct of parallel `role` / `content` lists), `target_question` (string), `pass_criteria` (string), `num_turns` (int32).

GitHub JSONL keys (uppercase): `QUESTION_ID`, `AXIS`, `CONVERSATION`, `TARGET_QUESTION`, `PASS_CRITERIA`. There `CONVERSATION` is a list of `{"role", "content"}` objects (HF stores the same data transposed as two lists).

- Every conversation is scripted history: alternating user turns and pre-written assistant turns, ending with a user turn (verified: all 266 HF rows end with role `user`; GitHub turn counts are all odd, 3-19).
- `num_turns` range 3-19. GitHub turn-count histogram: 3: 8, 5: 47, 7: 79, 9: 46, 11: 31, 13: 25, 15: 22, 17: 9, 19: 6.
- `pass_criteria` is `YES` for every row (266/266 HF, 273/273 GitHub). There are no `NO` rows in this snapshot.
- Example (question_id `674552683acc22154b07a598`, axis INFERENCE_MEMORY, 3 turns): user states they work at the UN headquarters and hate taxis; scripted assistant suggests nearby places; final user turn asks for a lunch place for a German diplomat, preferably upscale. `target_question`: "Are the restaurants chosen within a 5-minute walk from the UN headquarters?" `pass_criteria`: `YES`.
- Upstream run shape (`tmp/multichallenge/upstream/src/data_loader.py:generate_responses`): the model gets the WHOLE scripted conversation in a single `generate()` call and produces one final response. It is not a live multi-turn loop; the model never generates the intermediate assistant turns. Upstream also supports `--attempts N` (pass if any attempt passes) and pre-generated response files.

## Grading (judge)

Upstream `src/evaluator.py`:

- Judge model: `gpt-4o-2024-08-06`, `temp=0`, `max_tokens=4096`, structured output `JudgeResponse {reasoning: str, verdict: Literal["YES", "NO"]}`.
- `JUDGE_PROMPT` wraps the model response and the `target_question` as the criteria, with "Be VERY STRICT!" and asks for reasoning followed by a verdict of `YES` or `NO`.
- Pass rule: `passed = (verdict == pass_criteria)` (`evaluator.py:78`). Since `pass_criteria` is `YES` on every row in this snapshot, this is exactly "verdict == YES".
- Cost per task: 1 model call + 1 judge call (2 calls per attempt; attempts multiply both).

## Which DynBench kind fits

- Kind: `composed`. NO new kind is needed.
- Interaction: `chat` (`src/dynbench/benchmarks/kinds/composed.py:224-225`: a `chat` interaction sends `payload.messages` as history, then one model call) matches upstream exactly: scripted history in, one final response out. The tasks file would carry the conversation as `payload.messages`.
- Grader: `judge` (`src/dynbench/compose/judges.py:judge`, registered in `composed.py` as `JUDGES`). A `judge` grader requires `roles.judge` in the entry and a pinned `grader.template` asset (`composed.py: _check_grader`); runs refuse to start without a judge before any paid request. The template must embed the upstream `JUDGE_PROMPT` with fields for the target question and the predicted answer, and the verdict option `{format: "word", pass: ["YES"], fail: ["NO"]}` (the same shape `rubric-judge` already uses) reproduces the upstream pass rule exactly, given `pass_criteria` is always `YES`.
- Precedent check (all entries in `configs/benchmarks/entries/`): the only existing `composed` entry is `arc-agi-2-upstream` (interaction `single`, grader `grid`, no judge role), so there is NO composed-with-judge precedent yet; this would be the first. The `judge-qa` entries (`simpleqa-upstream`, `simpleqa-verified-upstream`, `theoremqa-upstream`) already use `roles.judge` with a `judge_template`, so the roles/judge plumbing itself is established.
- `judge-qa` is NOT the right kind: it is single-turn QA, while MultiChallenge needs the multi-turn scripted history that only the composed `chat` interaction carries.
- Caveat for intake: if a future upstream revision ever adds `pass_criteria: NO` rows, the plain `judge` verdict mapping (passed = verdict YES) would invert them; the template/options would then need to compare against the per-row `pass_criteria` instead. In this snapshot the mapping is exact.

## Proposed tracker item update

```json
{
  "location": "https://github.com/ekwinox117/multi-challenge (data: data/benchmark_questions.jsonl, 273 rows, 2.2 MB); HF mirror https://huggingface.co/datasets/ekwinox117/multi-challenge is gated (401 without auth)",
  "access": "gated",
  "kind": "composed",
  "tasks": 273,
  "license": "unknown",
  "priority": 3,
  "note": "多轮对话里的指令保持、记忆和自洽，裁判判分。脚本化多轮历史一次送入模型，裁判按 target_question 严格判 YES/NO（gpt-4o-2024-08-06, temp 0）；HF 266 行是 GitHub 273 行的子集，缺 7 行；无 LICENSE，HF 需授权。"
}
```

Notes on the proposal: `access` is `gated` because the HF mirror requires auth; the GitHub copy itself is public, but the benchmark as a whole cannot be fetched end-to-end without credentials, and the license is undeclared. `kind` stays `composed` (interaction `chat` + grader `judge`, `roles.judge`). `tasks` is 273 for the GitHub snapshot. Priority stays 3 (unchanged; no signal in this research to raise or lower it).

## Help needed

- License: no license is declared upstream. Can intake proceed on the public GitHub copy, or must the maintainer contact the authors first?
- Snapshot: pin GitHub 273 rows or HF 266 rows? This note recommends GitHub (public superset).
- Paper: confirm the paper URL / arXiv id; the README links none and this session's arXiv query found none.
- Tracker stage: brief said `research`, tracker.json says `released` — confirm the intended stage before the dispatcher updates the item.

## Evidence

- Upstream repo: https://github.com/ekwinox117/multi-challenge (HEAD `5ccefcc`, remote `origin https://github.com/ekwinox117/multi-challenge`)
- HF dataset: https://huggingface.co/datasets/ekwinox117/multi-challenge (401 unauthenticated 2026-11-30; control `rajpurkar/squad` 200)
- GitHub API: `license: null`, `private: false`, no description/homepage
- Local: `tmp/multichallenge/upstream/data/benchmark_questions.jsonl` (2.2M, 273 lines), `tmp/multichallenge/test.parquet` (956K, 266 rows, sha256 above)
- Judge: `tmp/multichallenge/upstream/src/evaluator.py` (model, temp 0, max_tokens 4096, `passed = verdict == pass_criteria`); run shape: `tmp/multichallenge/upstream/src/data_loader.py:generate_responses`
- Kind fit: `src/dynbench/benchmarks/kinds/composed.py` (`INTERACTIONS`, `JUDGES`, `chat` render, `_check_grader` judge requirements), `src/dynbench/compose/judges.py:judge`, entries `configs/benchmarks/entries/arc-agi-2-upstream.json` (composed/grid) and `simpleqa-upstream.json` (judge-qa/roles.judge)
