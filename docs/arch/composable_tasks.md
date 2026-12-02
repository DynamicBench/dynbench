# Composable tasks

A task kind used to fix four things at once: what the model is given, where it works, how it interacts and how the
answer is graded. Every new combination needed new code (the dispatch round of 2026-11-20 stopped on 27 such
combinations). A **composed** task declares the combination instead, from five registries of parts:

| part | question it answers | registry examples |
| --- | --- | --- |
| `assets` | what files the task needs, from where | `hf://datasets/<repo>@<rev>/<path>`, `https://...`, `git+https://...@<commit>#<path>`; each pinned by sha256, downloaded on first use into `<state>/assets/<sha256>`, never committed |
| `inputs` | what the model sees | prompt template over task fields and text assets; `images`; `audio`; `video` (deterministic frame extraction via `compose/media.py`); long documents; files placed in the environment |
| `environment` | where the attempt runs | `none`; a pinned image (`image@sha256` or a build recipe) with files injected, `--network none` by default; Harbor tasks, including multi-service compose stacks on an internal network; MCP servers (`network: "none" | "allowlist"`); later: gateway-only egress |
| `interaction` | how the model and the task talk | `single` (one request); `chat` (fixed message history); `multi-turn` (sequential follow-up turns with live assistant replies); `tools` (function calls against a sandboxed environment script or MCP servers, optional simulated user); `agent` (the bash loop in any pinned image, answer read from a file) |
| `answer` + `grader` | what counts as the answer and whether it is right | extractors (`final-line`, `boxed`, `json-field`, `last-line`, `regex`, `whole`, `code`); graders (`exact`, `choice`, `number`, `expr`, `set-f1`, `grid`, `similarity`, `abstain`, `bbox`, `ranking`, `safety-dual`; `judge` with verdict parsers, `rubric-judge`, `pairwise-judge`; `script`, `program` with optional isolated `checker`; for tool episodes `calls` and `env-state`) |

An entry sets `task_kind: "composed"` and a `composition` block; a task in `tasks.jsonl` may override any part
(`"composition": {...}`), so one benchmark can mix answer formats. The existing kinds stay as they are; they are
the hand-written special cases of the same idea and can be re-expressed later.

## Rules every part keeps

- **Pinned or nothing.** An asset without sha256, an image without a digest (or a pinned build recipe) is rejected
  at `bench validate`. Downloads use `DYNBENCH_DATA_PROXY` if set (data only; model calls never go through it) and
  `HF_TOKEN` for gated Hugging Face files.
- **Answer-blind input.** References and grader assets are never rendered into the model input or placed in the
  attempt's environment; `leaks` checks the rendered prompt as today.
- **Same row.** A composed task emits the common result row plus `composition_sha256`, so rows from different
  compositions never mix in screening.
- **Controls come with the grader.** Each grader declares model-free controls (gold passes; wrong, hedged and
  empty answers fail; for judges: calibration requests). `bench controls` and `certify` run them as for any kind.
- **Isolation.** Injected images run with no network, read-only root, limits and dropped capabilities unless the
  composition asks for gateway-only or allow-listed egress, which is recorded in the row.

## Status

- Phase 1 (core): done 2026-11-21. ARC-AGI-2 (167 tasks, grid grader) onboarded from a composition alone.
- Phase 2: `script` grader (pinned scorer in an isolated container, images built or pulled on demand) and the
  `harbor` kind (Harbor-format tasks from a pinned HF dataset or git commit: environment image, agent loop or
  injected harness, shared or separate verifier, reward files; controls: no-op fails, upstream `solve.sh` passes).
  Terminal-Bench 4.1 verified: controls 4/4, and a frontier model episode graded by the separate verifier. Then the
  `program` grader (stdin/stdout tests in seven language presets, or a test suite run by a command), SWE log parsing
  through the official `swebench` parsers, and Harbor compose stacks (every service built or pulled by digest, an
  internal network, `collect` hooks and service artifacts for the verifier). Harbor tasks whose verifier installs
  packages while grading (pip, npm, apt ... from a public registry) are refused, as their verifier can never pass with
  no network; they wait for egress. Image builds use `DYNBENCH_BUILD_PROXY` as build args (host network).
  Compose stacks verified on kv-live-surgery (2026-11-24): no-op reward 0, upstream `solve.sh` reward 1, separate
  verifier. Build time is capped at the task's `build_timeout_sec` + 1200 s; on a slow proxy large stacks exceed it.
- Phase 3: tool calling in one shape across the three wire formats; the `tools` interaction (environment script in
  a sandbox container, `calls` / `env-state` graders, simulated user as the `user_simulator` role); MCP servers
  (stdio JSON-RPC, tools named `<server>__<tool>`, an optional `state_tool` hidden from the model for `env-state`,
  `score_key` for environments that score themselves); the `agent` interaction (bash loop in any pinned image,
  answer from `answer_file`); `pairwise-judge` (the answer against a reference deliverable, both orders, win 1 /
  tie 0.5).
- Issue screenshots reach the SWE kind as pinned `payload.images`; the agent interaction passes input images too.
- Agent tasks with sidecar services (pinned containers on the episode's internal network, health-checked; each
  `state_command` prints the state `env-state` grades; controls replay `reference.solution_commands`), office
  deliverables (copied out and rendered to text in the grader image: docx, xlsx, pptx, PDF text layers, text formats), and
  the `all` grader (every part must pass, e.g. service state and a judge).
- Still open: allow-listed egress (phase 4); page images of deliverables (charts, layout); Lean images; GUI
  workspaces beyond the desktop kind.

## Phases (each ends with real benchmarks certified on it)

1. **Core**: composed kind; asset resolver (hash-pinned, on demand, data proxy, HF token, streamed large files);
   inputs (template, text and image assets, long documents); interactions `single` and `chat`; extractors; graders
   `exact`, `choice`, `number`, `expr`, `set-f1`, `grid`, `similarity`, `judge` (letter / word / JSON / named field,
   separate judge input), `rubric-judge`, `abstain`. Unlocks: GraphWalks, MRCR, BBEH, ARC-AGI-2, ZebraLogic,
   AA-Omniscience, AA-LCR, Chartography, CharXiv, TheoremQA images, Omni-MATH prose, CL-bench, HealthBench, MASK,
   MultiChallenge, MathArena hash-only sets, LongBench v2, video (frames as images).
2. **Environments**: pinned image + file injection for any task; `container-tests` and `script` graders (pinned
   upstream scorers, IFBench checkers, LiveBench math, SWE log parsers, stdin/stdout contests, numeric fixtures,
   dependency-rich code); Harbor task import (task.toml, image, verifier) on top of the terminal / SWE execution;
   per-entry desktop task lists. Unlocks: LiveCodeBench (Pro), BigCodeBench, Aider Polyglot, SciCode, SWE-bench
   Multilingual / Multimodal, DeepSWE, SWE-bench Pro V2, Terminal-Bench 4.1 / Science, OSWorld 2.x.
3. **Tools and services**: `tools` interaction (function schemas, tool executors in the sandbox, user simulator as a
   model role); sidecar services (MCP servers, simulated business apps, game servers). Unlocks: BFCL, τ²/τ³-bench,
   MCP-Atlas, Claw-Eval-Live, ARC-AGI-3, Agents' Last Exam (CLI subset).
4. **Web**: allow-listed egress through a recording proxy (pages kept as evidence; replay for re-grading).
   Unlocks: BrowseComp, GAIA, SealQA, WebArena; pairwise-judge deliverables (GDPval).

### Phase 4 web egress

A tools interaction may set `web: {"mode": "record|replay|live", "allowlist": ["example.com"], "search_backend_env": "SEARCH_URL"}`. `web_fetch` and `web_search` are exposed through the same tools protocol; hosts are denied by default (including private and loopback addresses), responses are size/time limited, and evidence is stored under the run state directory. Record mode writes content-addressed response records, replay serves only those records and reports a clear miss, and live mode permits the same allow-listed requests. Search backends are named by environment variable so credentials never enter entries.

The web composition fully supplies the controlled transport for BrowseComp and SealQA. GAIA still needs its task assets and answer mappings; WebArena needs its browser environment and state grader; MCP-Atlas needs its MCP server declarations and service-specific controls.
