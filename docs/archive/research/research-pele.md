# PELE research notes

- Benchmark: Physical-Engineering's Last Exam (PLE; upstream spells it PLE, not PELE)
- Source: Google, Nov 2026 (announced by Google AI and Infrastructure team with Mercor; blog Nov 3, 2026; arXiv 2610.30537)
- Homepage: https://ple-bench.com/
- GitHub: https://github.com/google-research/ple (Apache-2.0, 554 KB, created 2026-10-09, updated 2026-11-29, default branch main)
- Hugging Face dataset: https://huggingface.co/datasets/google/physical-engineerings-last-exam (gated auto-approval; license tag cc-by-4.0, API license field null; downloads 631094, likes 418, created 2026-10-18, lastModified 2026-11-25; tags include library:harbor, arxiv:2610.30537)

## Tasks

- 85 tasks total: 29 public dev + 56 hidden test.
- Full-85 discipline totals (README table): Structural 10, Civil 18, Electrical 27, Mechanical 30.
- Dev set (eval/dev_set.yaml, 11725 B, 29 ids): civil 9, electrical 9, mechanical 7, structural 4.
- Per-task horizon: up to 6 hours. Harness via WebSocket + shell/file/MCP (documents, spreadsheets, email, CAD). Upstream runs Harbor 0.20.0.
- Grading (counted from eval/dev_set.yaml): checks 12, rubric 14, checks-judge 3. Deliverable graded 0-1 by automated checks, LLM rubric judge, or both.

## Task format and size

- Layout: tasks/<id>/ with instruction.md + task.toml, environment/, tests/ (including tests/test.sh).
- Sampled tasks, all files < 64 MB:
  - lv-cable-sizing: 60 files, 3898155 B total, max 1305425 B (UFC_3-501-01_Electrical_Engineering_2024-11-27.pdf)
  - wind-diaphragm-shear: 65 files, 3964980 B, max 2690072 B (UFC_3-301-01 PDF)
  - fill-compaction-acceptance: HF tree listing truncated at 1000 entries, 397 files in truncated list, >=5877810 B, max 526784 B in that list
- HF root files: README.md 7645 B, eval.yaml 590 B, release.json 5590 B, task_cards.jsonl 408989 B, task_cards.parquet 144850 B.
- Gating: root tree listing works unauthenticated, but resolve/main file contents return 'Access to dataset ... is restricted. You must have access to it and be authenticated to access it. Please log in.' Intake therefore needs a gated HF token / approved access; do not assume unauthenticated download works.

## DynBench fit

- Kind: harbor (existing). src/dynbench/benchmarks/kinds/harbor.py, name='harbor', grader_id='docker/harbor-verifier/v1', supports hf://datasets/<repo> or git+https; tasks.jsonl rows harbor_task + tree_sha256/instruction_sha256.
- No new kind needed; the tracker guess new:agent-workspace is not required. No agent-workspace kind exists in DynBench.
- Caveats: long-horizon tasks (up to 6 h each) need timeout/budget care; 3 dev tasks use checks-judge and 14 use rubric, so a judge role is needed for part of the set; only the 29 dev tasks are public, the 56 hidden tasks cannot be onboarded from public data.

## Proposed tracker update

```json
{
  "location": "hf://datasets/google/physical-engineerings-last-exam",
  "access": "gated",
  "kind": "harbor",
  "tasks": 29,
  "license": "CC-BY-4.0",
  "priority": "medium",
  "note": "Google 2026-11 发布的机械、电气、土木、结构工程任务，公开 29 题（另有 56 题隐藏），Harbor 格式，含判分检查与 LLM  rubric，需 gated 授权与 judge。"
}
```

## Evidence

- https://github.com/google-research/ple
- https://huggingface.co/datasets/google/physical-engineerings-last-exam
- https://ple-bench.com/
- https://arxiv.org/abs/2610.30537
- GitHub API: google-research/ple, Apache-2.0, size 554 KB
- HF API: google/physical-engineerings-last-exam, gated='auto', license tag cc-by-4.0, downloads 631094
- eval/dev_set.yaml (11725 B): 29 ids, grading checks 12 / rubric 14 / checks-judge 3
- Sampled HF task trees: lv-cable-sizing, wind-diaphragm-shear, fill-compaction-acceptance (see sizes above)

## Help needed

- None for research. Intake will need: gated HF access approval, judge model choice for rubric/checks-judge tasks, and a long-horizon timeout/budget decision.
