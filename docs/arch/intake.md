# Benchmark intake

`dynbench intake` turns a benchmark found upstream into a checked DynBench benchmark without a
per-benchmark script. An agent (a cheap model) only drafts a **declarative mapping**; code checks
everything it proposes, and the same gates a hand-added benchmark passes decide whether it is kept.

```
discover → register → inspect → (pre-check) → agent mapping → convert → validate + controls → staged → integrate (maintainer)
```

## Commands

```bash
dynbench intake register hf://datasets/<owner>/<name>          # or git+https://github.com/<owner>/<repo>, or https://…/file.jsonl
dynbench intake from-discover report.json --top 10 [--site github]
dynbench intake run [<candidate> ...] --config models.toml --agent <fast-model> [--judge <judge-model>]
dynbench intake daily --config models.toml --agent <fast-model> --judge <judge-model>   # discover + register + run + report
dynbench intake status | show <candidate> | reject <candidate> --reason "…"
dynbench intake integrate <candidate>                          # maintainer only: benchmarks/, catalog, configs/sources.json
```

State lives in `<state>/intake/`: one JSON per candidate (status + history + artifacts), `events.jsonl`,
`work/<candidate>/` (inspection, agent calls with the full replies, mapping, checks, the staged benchmark),
`reports/<date>.{json,md}`, and `files/<sha256>` (pinned upstream files).

Scheduling: `scripts/host/intake-daily.sh` runs `intake daily` and `maintain daily`, logging to
`<state>/intake/logs/`; `scripts/host/com.dynbench.intake-daily.plist.example` is a launchd job (06:30 daily).
A pass is safe to repeat: known candidates are never registered twice, only `registered` / `inspected` ones run,
and `--max-candidates` caps agent calls per pass.

## Stages

| stage | what happens | how it can stop |
| --- | --- | --- |
| inspect | pin the upstream revision (HF commit, git commit, or file sha256), download data files, profile fields, keep 5 sample rows | no readable jsonl / json / csv / parquet; repositories with one JSON per task are gathered into rows |
| pre-check | free: some file has ≥ 20 rows and both a question-like and an answer-like field | logs, traces, results dumps, tiny sets: no agent call is spent |
| agent | one JSON mapping in a fixed vocabulary, or `{"unsupported": reason}`; a rejected mapping goes back once with the error | unsupported (agent, interactive, open-ended …) |
| convert | the shared converter applies the mapping to the pinned file; ≤ 5% unmappable rows are skipped and listed | more unmappable rows: mapping rejected |
| checks | catalog load, `bench validate` (answer isolation), the kind's own controls on every task | see below |
| staged | tasks.jsonl, source.json (pins, mapping, everything dropped), catalog-entry draft | – |

Checks per kind:

* `mcq`, `math`: gold accepted, wrong answer and missing final line rejected.
* `math-expr`: gold, boxed gold, inline-math gold accepted; wrong rejected; upstream worked solution accepted when mapped.
  Up to 25% of tasks whose gold the normaliser cannot read are dropped and listed (free LaTeX); above that the mapping fails.
* `code`, `code-numpy`: empty and wrong submissions fail, and **every task's reference solution must pass its own hidden
  tests** in the network-less grader container.
* `judge-qa`: with `--judge`, the judge must call the gold CORRECT, a wrong answer INCORRECT (upstream incorrect answer,
  a changed number, or a direct denial) and a refusal NOT_ATTEMPTED. Without `--judge` the controls are skipped and say so.
* `mcq-image`: images are pinned by sha256 and kept out of the repository; every task's images must be on disk.
* all kinds: tasks whose model input already contains the gold answer are dropped (≤ 5%) or reject the mapping.

## Mapping vocabulary

```json
{"task_kind": "mcq | math | math-expr | judge-qa | code | code-numpy | mcq-image",
 "file": "<inspected file>", "id_field": "<stable id or null>",
 "payload": {"question": {"field": "q"}, "options": {"field": "choices"}},
 "reference": {"answer": {"options_letters": {"options": "choices", "gold": "label"}}},
 "filter": [{"field": "image", "present": true}, {"field": "split", "equals": "test"}],
 "selection": {"strategy": "first | sha256", "rows": 100}}
```

Field specs: `{"field": f}`, `{"path": [f, key, 0]}`, `{"concat": ["Context:", {"field": "c"}, {"field": "q"}], "separator": "\n"}`,
`{"options_letters": {...}}`, `{"image_fields": ["image"]}`, each with an optional transform:
`str, int_str, strip, letter_from_index, letter_upper, list, boxed, entry_point_from_tests`.

## The agent

Any configured model works (`--agent <config_id>`). A fast, low-cost model is recommended for mapping drafts. Measured on 51 real candidates: 39 agent calls, about 6k tokens
each. The agent never sees credentials, never writes code, and never edits the repository; its replies are stored
with the candidate.
