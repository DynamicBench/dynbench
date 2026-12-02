# Adding a benchmark

Every benchmark DynBench can run is one file, `configs/benchmarks/entries/<benchmark_id>.json`
(`dynbench-benchmark/v1`: the catalog entry plus its tracked upstream), listed by the catalog index
`configs/benchmarks/catalog.json` (`dynbench-catalog/v2`, `"entries_dir": "entries"`). One file per benchmark
means benchmarks added in parallel never edit the same file. `dynbench bench certify <id>` decides whether a
benchmark counts as added; [onboarding_sop.md](onboarding_sop.md) is the step-by-step procedure. Each entry names a **task kind**: a plugin class in
`src/dynbench/benchmarks/kinds/` that knows how to ask the model and how to grade.
All kinds go through one entry point and write the same result row, so
aggregation, cost accounting and audits do not depend on the benchmark.

```bash
dynbench bench kinds                                   # registered kinds
dynbench bench validate --select all                   # offline: hashes, answer isolation
dynbench bench plan     --select terminal              # what a run needs (images, judge, VM)
dynbench bench prepare  --select terminal              # one-time setup (build task images ...)
dynbench bench controls --select terminal              # model-free grader checks
dynbench bench run --config models.toml --models deepseek-flash --select default \
    --max-output-tokens 4096 --journal .local/journals/run.jsonl --resume
```

`--select` takes a benchmark id, a tag or `all` and can be repeated; without it
the entries tagged `default` run. `--journal ... --resume` appends every finished
row and skips rows already in the journal, so an interrupted run does not pay twice.

## Built-in kinds

| kind | grading | environment | used by |
| --- | --- | --- | --- |
| `mcq` | last `FINAL: <letter>` line | none | MMLU-Pro slices, SuperGPQA |
| `mcq-image` | as `mcq`; the images go to the model through the API and their sha256 enter the prompt hash | none | MMMU-Pro |
| `math` | last `FINAL: <integer>` line | none | GSM8K slices, AIME 2025 |
| `math-expr` | last `FINAL:` line (else last `\boxed{}`), equal to the reference after the hendrycks/math normalization, plus two additions (`\(...\)` / `\[...\]` delimiters and thousands separators are dropped) | none | MATH-500 |
| `instruction-following` | the upstream instruction checkers, re-implemented | none | IFEval |
| `code` | hidden tests in the privilege-separated Python grader container (`--network none`) | docker-grader | HumanEval, MBPP |
| `code-numpy` | as `code`, in a grader image that also has numpy | docker-grader | HumanEval+ |
| `judge-qa` | a judge model with the benchmark's own judge prompt | model-judge (`--judge`) | SimpleQA |
| `terminal` | the model drives a shell in the task's own container; upstream pytest tests run in that container afterwards | docker-task | Terminal-Bench |
| `swe-patch` | the model edits the repository in the official instance image; its diff is applied in a fresh container and FAIL_TO_PASS / PASS_TO_PASS decide | docker-task | SWE-bench Verified |
| `desktop` | the benchmark's own verifier after a screenshot-only episode in a KVM VM | desktop-vm | WAA, OSWorld, ported macOS |

## Case 1: a new dataset for an existing kind

For text, code and image multiple-choice datasets, start with the intake pipeline
([intake.md](intake.md)): `dynbench intake register <location>` then `intake run --agent <model>` inspects the
upstream data, has a cheap model draft a declarative mapping, converts it and runs the checks below. The steps
here are what it automates, and what to do by hand for the kinds it does not cover yet.

1. Write `benchmarks/<id>/tasks.jsonl`, one task per line:
   `{"task_id", "benchmark_id", "source_revision", "payload": {...}, "reference": {...}}`.
   `payload` is everything the model may see; `reference` is everything the grader
   needs. The loader keeps them apart and `bench validate` fails if a long
   reference string shows up in the model input.
2. Write `benchmarks/<id>/source.json` with the upstream URL, pinned revision,
   license, file sha256 and the selection rule. Keep the script that produced the
   slice (see `scripts/data/build_upstream_slices.py`, `scripts/data/build_catalog_sources.py`).
3. Write `configs/benchmarks/entries/<id>.json`: `{"schema": "dynbench-benchmark/v1", "catalog": {...},
   "upstream": {...}}`. The catalog part has `benchmark_id`, `task_kind`, `provenance`
   (`upstream`, `ported` or `authored-fixture`), `tasks`, `source`, `tags`,
   optional `default_limit`, optional `requires` (see below). The upstream part is what `maintain daily`
   watches (`family`, `location`, `observer`, `adapter: pinned-slice`, `license`), or `null` for fixtures.
4. Run `dynbench bench certify <id>` (validate and controls on every task, pins, tracking, license), and with
   `--config ... --models <cheap model>` a two-task smoke run.

## Capabilities: task, harness, model

Every run matches three parties (`src/dynbench/benchmarks/capabilities.py`):

* the task kind needs model inputs (`needs_model`, e.g. `text`, `image`) and
  actions (`needs_actions`, e.g. `shell`, `gui`); an entry can ask for more with
  `"requires": {"model": ["image"], "actions": []}`;
* the kind's harness can send certain inputs and expose certain actions
  (`HARNESSES`);
* the model endpoint declares what it accepts (`capabilities` in the models TOML).

The catalog loader rejects an entry its harness cannot serve, and `bench run`
rejects a model that lacks a needed input before any request. A benchmark that
needs something no harness offers yet stays `planned` in
`configs/inventory.json`, with the gap written down. After changing kinds or
harnesses, regenerate `configs/capabilities.json` with
`PYTHONPATH=src python -m dynbench bench kinds > configs/capabilities.json`;
`scripts/ci/check_contracts.py` fails if it is stale.

## Case 2: a new way of grading (a new kind)

Subclass `TaskKind` (`src/dynbench/benchmarks/base.py`) and decorate it with
`@register`; import the module in `kinds/__init__.py`.

| method | default | override when |
| --- | --- | --- |
| `check_entry` | needs `tasks` | the entry needs extra keys (judge template, upstream commit, image pins) |
| `load` | JSONL with payload/reference split | tasks live elsewhere (desktop task files) |
| `question` / `prompt_template` | `payload.question` | the model input is assembled differently |
| `leaks` | long reference strings in the prompt | the reference has a different shape |
| `run_task` | one request, then `grade` | the task is interactive (agent loop) |
| `grade` | required for single-shot kinds | always for single-shot kinds |
| `controls` | none | always: show the grader rejects bad answers and, where an oracle exists, accepts a good one |
| `prepare` / `requirements` | nothing | images, checkouts, toolchains, VMs |

Rules every kind follows:

* Store hashes only: prompt, response, command and output hashes; never the
  prompt, raw answer, extracted answer or a key.
* Keep failed calls as rows (`status` = the error class, `passed` = null) and mark
  truncation (`output_truncated`); never retry silently into a pass.
* Grading runs outside the model's reach: hidden tests are copied in only after
  the agent stops, judges see the gold answer but the candidate never does.
* Every result row carries `ROW_FIELDS`; extra fields are fine.
* Add unit tests with a fake model and a fake Docker (`tests/test_benchmarks.py`).

## Terminal-Bench specifics

The `terminal` kind follows the Terminal-Bench task shape (pinned commit of
`laude-institute/terminal-bench`): image from the upstream Dockerfile, tests from
the upstream `tests/`, resolved only if every test passes (upstream pytest
summary rules). Differences, recorded in every row:

* the agent container has no network; pytest comes from pinned wheels copied in
  at grading time instead of being installed from the Internet;
* every `FROM` must resolve to a pinned digest (`base_image_pins`);
* `tests/`, `solution.*`, `run-tests.sh` and `task.yaml` are not in the build
  context, so the agent cannot read them;
* the agent protocol is ours (one bash block per turn, `DONE` to stop) rather than
  the upstream tmux agents, so scores are not comparable with the official board.

Controls: `no_op` (grade an untouched container, must fail) and `oracle` (run the
upstream solution, must pass), for every task. A task joins the slice only if its
image builds offline-reproducibly and both controls hold; tasks whose build fetches
from a source that no longer exists, or whose compose `command` starts a service
beside `sleep infinity`, are dropped (see `TB_TASKS` in
`scripts/data/build_catalog_sources.py`).

## SWE-bench specifics

The `swe-patch` kind follows the SWE-bench harness (`swebench` 4.1.0,
`harness/run_evaluation.py`, `harness/grading.py`), re-implemented, not vendored:

* the environment is the official `swebench/sweb.eval.x86_64.<id>` image, pulled
  by the digest the slice pins; the agent works in `/testbed` with no network;
* the submission is the working-tree diff against the starting commit; it is
  applied in a *fresh* container with the upstream `git apply` / `--reject` /
  `patch --fuzz=5` fallbacks, then the dataset's `eval_script` runs the tests;
* resolved means every FAIL_TO_PASS and PASS_TO_PASS test is PASSED or XFAIL; an
  empty patch never resolves;
* the eval script's `pip install -e .` runs offline (`--no-index --no-deps
  --no-build-isolation`), recorded in every row as `eval_script_changes`.

The dataset declares no license, so the tasks file holds instance ids, image
digests and sha256 hashes only; `bench prepare` downloads the pinned parquet and
refuses any field whose hash differs. Controls: `empty_patch` (must fail, and the
FAIL_TO_PASS tests must really fail) and `gold_patch` (must resolve).
### Harbor tag-only images

Harbor slices may contain public registry tags (for example SWE-bench Pro V2). Before
building, call `dynbench.benchmarks.kinds.harbor.pin_slice` and store its returned
`image_pins` in each task reference. The helper performs the anonymous OCI bearer-token
handshake, records the multi-arch index digest and platform digests, and retries
transient failures. Builds rewrite matching `FROM` lines and use `repo@sha256:...`;
tags without a recorded pin remain an error.
