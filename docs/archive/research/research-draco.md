# DRACO — research note

- Benchmark: DRACO (Deep Research Accuracy, Completeness, and Objectivity)
- Upstream paper: https://arxiv.org/abs/2602.11685 (arXiv:2602.11685)
- Dataset: https://huggingface.co/datasets/perplexity-ai/draco
- Researched: 2026-11-29, branch `research/draco`. Free work only; no model requests.

## Location and access

- Hugging Face dataset `perplexity-ai/draco`, public, not gated, not private, not disabled.
  HF API (2026-02-20 snapshot, sha `ce076749809027649ebd331bcb70f42bf720d387`):
  `private:false, gated:false, downloads:7697, likes:118, createdAt:2026-02-04`.
- Files (siblings): `.gitattributes`, `LICENSE`, `README.md`, `test.jsonl` only.
  `usedStorage: 403911`; local copy `.local/draco_test.jsonl` is 888K, 100 lines — well under the 64 MB intake limit per file.
- No train/dev split; only `test.jsonl` (100 tasks).

## License

- MIT. HF `cardData.license: mit`, tag `license:mit`; local `LICENSE` is the MIT text,
  "Copyright 2026 Perplexity AI, Inc." No license conflict for intake.

## Size and task format

- 100 tasks, one JSONL row each. Row fields: `id` (UUID string), `problem` (string, e.g. 998 chars in row 1), `answer` (JSON string), `domain` (string).
- `answer` parses to `{"id": <rubric slug>, "sections": [...]}`. Each section: `id` (one of
  `factual-accuracy`, `breadth-and-depth-of-analysis`, `presentation-quality`, `citation-quality`),
  `title`, `criteria: [{id, weight: int, requirement: string}]`.
- Domains (100 total): Finance 20, Shopping/Product Comparison 16, Academic 12, Technology 10,
  General Knowledge 9, UX Design 9, Personalized Assistant 6, Medicine 6, Needle in a Haystack 6, Law 6.
  README: 10 domains, sources from 40 countries; tasks originated as real Perplexity Deep Research user
  queries, reformulated/augmented, PII-filtered; rubrics built/validated by 26 domain experts.
- Rubric size: 3,934 criteria total (README Evaluation section, verified against the file in earlier sessions:
  3,519 positive-weight, 415 negative-weight; ~39.3 per task). Axis averages per README:
  factual accuracy 20.5, breadth/depth 8.6, presentation 5.6, citation 4.8 criteria/task.
  Weight ranges: factual accuracy -500..+20, breadth/depth -100..+10, presentation -50..+20,
  citation -150..+10. Most severe negatives are harmful medical content (-50 harmful clinical guidance
  to -500 dangerous recommendations); non-medical penalties typically -10..-25.

## Grading

- Upstream protocol (README Evaluation Methodology): LLM-as-a-judge, one binary verdict (MET/UNMET)
  per criterion, given query + response + single criterion, low-temperature capable judge.
  Positive weight: MET = requirement satisfied. Negative weight: MET = the described error *is present*
  (penalty). Scoring: `raw = sum(v_i * w_i)`, `normalized = clamp(raw / sum(w_i for w_i > 0), 0, 1) * 100%`.
- Saturation: rubrics revised if the best system scored >90%; ~45% revised at least once; current
  best-system saturation ~71% (README) — substantial headroom, not saturated.
- DynBench fit: `rubric-judge` (`src/dynbench/compose/judges.py:125`, `rubric_judge`) fits directly.
  It already treats negative weights as penalties and computes `score = max(0, gained / total-positive)`,
  matching the upstream normalized score; `reference.rubrics` would be mapped from
  `answer.sections[].criteria[]` as `{"text": requirement, "weight": weight}`.
  Caveat: its `passed` is threshold-based (default threshold 1.0 = all items), so onboarding should
  report the continuous `score` and set a threshold deliberately, not rely on the default pass.
  Per-item mode would cost ~39 judge requests per task (~3,934 for the full set); batch mode costs 1
  per task but needs a JSON list of booleans of exactly the rubric length.

## Kind / blocker

- No browsing kind exists yet. `src/dynbench/benchmarks/kinds/` contains: code, composed, desktop,
  harbor, instructions, judge, latex, livebench, rule, swe, terminal, vision — no `browsing` kind, and
  `grep -rn browsing src/dynbench` returns nothing.
- DRACO is a deep-research benchmark by design: tasks demand multi-hop agentic retrieval, synthesis
  across heterogeneous sources, and cited reports. A prompt-only run without web access would not
  measure what the benchmark measures. Onboarding therefore needs a new controlled-browsing kind
  (the wave-6 shared `browsing` kind build is itself blocked — see MEMORY.md) or an equivalent
  harness that gives the agent controlled web access inside the task container.
- Until that kind exists, DRACO cannot be onboarded as a faithful benchmark, even though data, license
  and grading are all ready.

## Proposed tracker update

```json
{
  "location": "https://huggingface.co/datasets/perplexity-ai/draco (test.jsonl, 100 tasks)",
  "access": "public",
  "kind": "rubric-judge (needs new controlled-browsing kind)",
  "tasks": 100,
  "license": "MIT",
  "priority": "medium",
  "note": "深度研究报告的准确、完整、客观三方面评测（arXiv 2602.11685）；数据公开、MIT 许可，100 题、3,934 条 rubric 标准（正 3,519、负 415），rubric-judge 已可判分且负权重计分与上游一致；缺受控联网 kind，须等 browsing kind 才能如实 onboarding。"
}
```

## Evidence

- HF metadata: `.local/draco_hf.json` (`perplexity-ai/draco`, `license:mit`, `size_categories:n<1K`)
- License text: `.local/draco_license.txt` (MIT, Perplexity AI, 2026)
- Dataset file: `.local/draco_test.jsonl` (888K, 100 lines)
- Dataset README: `.local/draco_readme.md` (task characteristics, rubric table, data format, grading protocol, scoring formula)
- Paper: `.local/draco_paper.html`, abstract `.local/draco_abs.html`, arXiv API `.local/draco_arxiv_api.xml`
- Judge code: `src/dynbench/compose/judges.py:125-171` (`rubric_judge`, negative-weight handling)

## Help needed

- None for research. Onboarding decision for the dispatcher/maintainer: whether DRACO waits for the
  shared `browsing` kind, or is onboarded prompt-only with an explicit caveat that it does not measure
  deep-research retrieval (not recommended — it would misrepresent the benchmark).
