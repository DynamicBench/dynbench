# WANDR - research note

- Researched: 2026-11-30 (branch research/wandr)
- Upstream dataset: https://huggingface.co/datasets/perplexity-ai/wandr
- Upstream repo: https://github.com/perplexityai/wandr
- Paper: https://arxiv.org/abs/2608.14747
- Blog: https://www.perplexity.ai/hub/blog/wandr-benchmark-evaluating-research-agents-that-must-search-wide-and-deep
- Evaluator repo (pinned): https://github.com/perplexityai/wandr/tree/ccb0baeb96f1c77a48e47f92122c57479ee99700

## Access

- Public, ungated. HF API on 2026-11-30: private false, gated false, disabled false, sha 066ee3d71cd332cb2fb4f49146cad7f9c7249f86, lastModified 2026-09-06T19:50:28Z, downloads 823, likes 3.
- Files were downloaded unauthenticated with plain curl, no HF token.
- Contradiction to flag at intake: release-manifest.json says intended_visibility private, while the HF API and the unauthenticated download say public. Treat as public in practice, but recheck visibility before onboarding.
- GitHub HEAD on 2026-11-30 was 9ea23c7f24d0aaabc2c87b26815a513001b2e7ce, which is newer than the pinned source commit ccb0baeb96f1c77a48e47f92122c57479ee99700 used by the dataset. Pin the evaluator to the source commit at intake, do not track HEAD.

## License

- HF license field: other, license_name wandr-apache-2.0-with-third-party-notices, license_link LICENSE.
- LICENSE in the repo is Apache License 2.0 (11,357 bytes), plus NOTICE and THIRD_PARTY.md files.
- Record as: other (wandr-apache-2.0-with-third-party-notices).

## Size

- HF tree: 20 files. Largest file data/test.jsonl is 8,078,135 bytes (about 7.7 MB), well under the 64 MB intake limit.
- Next largest: auxiliary/source-bundles/part-00000.jsonl 4,995,327 bytes, part-00001.jsonl 4,993,988 bytes, part-00002.jsonl 3,233,101 bytes, auxiliary/source-files.jsonl 1,932,657 bytes, evaluator/index.jsonl 681,373 bytes.
- Every file in the HF tree is under 64 MB.

## Tasks and format

- 500 scored test roots in data/test.jsonl, plus 1 unscored smoke row in data/smoke.jsonl (framework task, not part of scoring).
- The 501 roots expand to 609 ordered task-tree nodes, 608 scored. 85 scored roots have subtasks.
- Instructions: 496 of 500 test rows include instruction text; 4 are withheld (instruction null, instruction_status withheld). The README says for a withheld row to review the pinned source under its applicable terms via instruction_source_url.
- Row fields: task_id, source_commit, source_url, instruction, instruction_sha256, instruction_status, instruction_source_url, required_output_files, task_tree_json, metadata_json, submission_contract_json, evaluator_index_path, source_bundle_path, external_dependencies_json, self_contained, scored.
- Each task requires the solver to produce JSONL output files listed in required_output_files (for example results_abm_provider_commercial_provenance.jsonl plus a subtask file). task_tree_json preserves the ordered hierarchy, required counts, item fields and output filenames. submission_contract_json describes the common row envelope.
- self_contained true means the row has no dependency on an excluded local task artifact. It does not mean the task runs offline: the task needs the live web.
- Verticals are multi-label and overlap, so counts do not sum to 100 percent: general 254, legal 168, e-com 99, tech 66, events 55, finance 37.
- Sample first row: task_id abm_provider_commercial_provenance, instruction about 11,442 characters, instruction_status included, task_tree with 2 nodes.

## Grading

- No gold answers and no static rubric in the dataset. Evaluation refetches cited pages and judges submitted records against task-specific, reference-free specifications.
- The evaluator runtime is NOT bundled in the HF dataset. evaluator/index.jsonl only points at evaluator-source provenance. The authoritative runtime is on GitHub/Harbor.
- Pipeline (pinned): adapters/wandr/src/wandr/origin/wandr_core/src/pipeline.py loads the task-owned submission JSONL, validates and fetches cited HTTP(S) pages, triages page usability, canonicalizes entity keys, deduplicates evidence, and applies the task-specific judge. A confident judgment contributes two leaf signals: the full verdict and whether all task requirements are satisfied by the fetched page. Judgment schema: adapters/wandr/src/wandr/origin/wandr_core/src/schemas/judgment.py.
- Scoring (pinned): adapters/wandr/src/wandr/origin/wandr_core/src/metrics.py rolls signals through each task key hierarchy. Precision averages supplied records. Recall deduplicates entities using the worst duplicate score, then truncates or zero-pads to the required count. Soft scores retain partial rates; hard scores require complete qualification at non-root key levels. F1 derives from each precision/recall pair. Subtask composition multiplies matching parent and child entity scores before re-rolling ancestors.
- A valid completed run writes reward.json; error.json means the verifier failed to produce a valid score, not a score of zero.
- README run instruction: execute the generated Harbor/GitHub task packages, not HF rows or the source bundle directly. Pinned quickstart needs Python 3.12, uv, and a running Docker daemon.

## Which kind could grade it

- None registered today can grade it alone. src/dynbench/benchmarks/kinds/__init__.py registers rule, code, judge, terminal, desktop, latex, instructions, vision, swe, livebench, composed, harbor. There is no browsing kind yet.
- Proposed kind: new:browsing, matching the tracker guess. The tracker already defines browsing as controlled network access (browsing, search, external API calls, with access records kept as evidence, replayable re-grading; MCP servers and browser tasks share it). BrowseComp, MCP Atlas, GAIA, WebArena and DRACO are in the same waiting group.
- Closest existing path is harbor: Harbor tasks are directories with task.toml, instruction.md, environment, and tests/test.sh writing reward.json, and DynBench already has a harbor kind. WANDR's own README says to run its generated Harbor/GitHub task packages. But a plain harbor run is not enough: the agent needs controlled live-web access to research dozens to hundreds of entities per task, and the verifier needs to fetch cited pages, so the onboarding must combine harbor execution with the new browsing kind (agent network and verifier network policy to be decided at onboarding, not guessed here).
- A judge-only mapping would be wrong: grading needs the live fetch, deduplication, entity canonicalization and task-specific judge in the pinned pipeline, not just a generic rubric judge.

## Help needed

- Confirm the intended_visibility private versus public contradiction with the maintainer at intake.
- Decide how to handle the 4 withheld-instruction tasks: skip them, or review each pinned source under its applicable terms.
- Decide at onboarding whether WANDR is implemented as harbor plus browsing, or as a new browsing kind that reuses the Harbor task packages and the pinned evaluator.

## Evidence

- HF API: https://huggingface.co/api/datasets/perplexity-ai/wandr
- HF tree: https://huggingface.co/api/datasets/perplexity-ai/wandr/tree/main?recursive=true
- HF files downloaded unauthenticated to .local/wandr (README.md, LICENSE, release-manifest.json, evaluator-index.jsonl, test.jsonl, smoke.jsonl) and verified locally: 500 rows in test.jsonl, 496 instructions present.
- Manifest counts: bundled_source_files 4916, excluded_artifacts 13, scored_nodes 608, scored_roots_with_subtasks 85, smoke_tasks 1, task_source_files 4914, test_tasks 500, tree_nodes 609, withheld_instructions 4, format_version 1, source_commit ccb0baeb96f1c77a48e47f92122c57479ee99700, source_repository https://github.com/perplexityai/wandr.
