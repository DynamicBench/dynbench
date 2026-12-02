# Benchmark onboarding SOP

One benchmark, one worker (a person or a sub-agent), one branch. Follow the steps in order; each ends in
something you can check. The definition of done is **`dynbench bench certify <id>`**, not a judgement.

Workers never: integrate a staged candidate on their own initiative, approve reviews, publish collections,
push to `main`, edit another benchmark's files, or put a key anywhere but `.env`.

## 0. Setup (once per worker)

```bash
git switch -c onboard/<benchmark-id> origin/dev     # one branch per benchmark; worktrees work too
python -m pip install -e '.[data]'                  # .env holds the model keys (key_env names only in configs)
```

Read: [adding_benchmarks.md](adding_benchmarks.md) (task kinds, rules every kind follows),
[intake.md](intake.md) (the automatic path), this page.

## 1. Pick the path

| the benchmark is | path |
| --- | --- |
| rows with a question and a gold answer / options / tests / images, on HF, GitHub or an HTTPS file | **A. intake** |
| tasks run in a container (shell, repository patch), a desktop, or grading needs a new rule | **B. hand-built** |
| already in the catalog, upstream moved (`maintain daily` → `review_required`) | **C. re-pin** |

## 2A. Intake (automatic)

```bash
dynbench intake register <hf://datasets/o/n | git+https://github.com/o/r | https://.../file.jsonl>
dynbench intake run <candidate> --config models.toml --agent <fast-model> [--judge <strong-model>]
dynbench intake show <candidate>          # status, history, agent replies, mapping, checks
```

* `staged`: go to step 3. The staged files are under `<state>/intake/work/<candidate>/benchmark/`.
* `needs_review`: read the note. If the mapping vocabulary cannot express the benchmark, write the mapping
  by hand and rerun with `--mapping mapping.json`; if the task kind does not exist, switch to path B.
  If the benchmark is unsuitable (logs, no gold answers, interactive without an environment), stop and report.
* The intake agent is a hint, not a verdict. It rejects some usable datasets (the music-reasoning pilot was
  rejected, then staged from a hand-written mapping). If the rows have a question and a gold answer, try a
  hand mapping before giving up.
* Rename the staged benchmark id to the final `<id>` before step 3, and commit the mapping (or a build script
  in `scripts/data/`) so the slice can be rebuilt for a re-pin (path C).

### Taking a subset

Onboard the part an existing kind grades correctly rather than forcing the rest through a kind that
grades it wrong. Typical cuts from the pilot: one answer mode out of 16 (only integer answers fit `math`),
text-only rows when no kind sends images for open-ended answers, rows whose gold answer the upstream scorer
itself rejects. Write the selection rule and the dropped count in `source.json` and the commit message, and
report the rest as a follow-up kind.

## 2B. Hand-built

1. `benchmarks/<id>/`: `tasks.jsonl` (`task_id, benchmark_id, source_revision, payload, reference`) and
   `source.json` (dataset URL, pinned revision, license, file sha256, selection rule, `tasks_sha256`, `task_count`).
   Keep the script that built them in `scripts/data/`; it must read only pinned, hash-checked files.
2. A new grading rule is a new kind (`src/dynbench/benchmarks/kinds/`, see "Case 2"): it must have `controls`
   that reject bad answers and, where an oracle exists, accept a good one; add tests with a fake model / Docker.
   Port the upstream scorer when there is one (pin its commit and license) instead of writing a new
   rule; keep the upstream score next to `passed` if it gives partial credit. Registering a kind is the one
   allowed edit to shared files: one line in `kinds/__init__.py` and its entry in `configs/capabilities.json`.
   Name both in the commit message.
3. If the dataset declares no license, commit only ids and sha256 hashes in `tasks.jsonl`; the kind reads
   the text from the pinned, hash-checked upstream file at run time.
4. Docker-task kinds pin every base image by digest and build offline-reproducibly; both a no-op and an
   oracle control per task.
5. `configs/benchmarks/entries/<id>.json`:

```json
{"schema": "dynbench-benchmark/v1",
 "catalog": {"benchmark_id": "<id>", "task_kind": "<kind>", "provenance": "upstream",
             "tasks": "benchmarks/<id>/tasks.jsonl", "source": "benchmarks/<id>/source.json",
             "default_limit": 10, "tags": ["upstream", "<area>"]},
 "upstream": {"family": "<project>", "location": "hf://datasets/o/n", "observer": "hf-dataset",
              "adapter": "pinned-slice", "license": "<SPDX or text>"}}
```

`observer` is `hf-dataset`, `git-remote` (`git+https://...`), `https-file` or `directory`.

## 2C. Re-pin

Rebuild the slice with its script against the new upstream revision, update `source.json`, rerun step 3,
and state in the commit what changed upstream (rows added, answers corrected).

## 2D. Composed (no new code)

For a benchmark whose parts exist as composable parts (`docs/arch/composable_tasks.md`): write a build script that
turns the pinned upstream into `benchmarks/<id>/tasks.jsonl` (payload fields shown to the model, reference for the
grader; or ids plus sha256 pins and `answer.from` for hash-only sets), and an entry with `task_kind: "composed"` and a
`composition` block: assets (each with sha256), inputs template, interaction, answer extractor, grader. Judge and
rubric-judge graders need a pinned template asset and `roles.judge` in the entry. `bench certify` runs the grader's
own controls (gold passes; wrong, hedged and empty answers fail; judge calibration with `--judge`). Example:
`configs/benchmarks/entries/arc-agi-2-upstream.json` + `scripts/data/build_arc_agi_2.py`. If a part is missing,
stop and report which one; do not write a new kind for it.

## 3. Certify (the gate)

```bash
dynbench bench certify <id>                                                     # offline checks, free
dynbench bench certify <id> --config models.toml --models <cheap model> --limit 2 [--judge <model>] \
    --output configs/benchmarks/certified/<id>.json                             # the certify record
```

The record is the paid certify's JSON. It holds a fingerprint (sha256 of the entry, tasks and source files),
the models and judge used, and the date; no keys. Make it last, after the benchmark's files are final: any
later edit to them makes it stale and the merge gate rejects it.

Required: `status` is `pass`, or `pass-with-skips` where every skip is explained:

| skip | acceptable when |
| --- | --- |
| `controls` (judge kind) | never for a final certify: pass `--judge` |
| `controls` (desktop) | the host has no desktop backend; say so, a maintainer certifies on one that does |
| `upstream` | provenance is `authored-fixture` or `ported` |
| `smoke` | never for a final certify: run it with a cheap model (2 tasks) |

Terminal / SWE controls run an oracle per task (minutes each): `--controls-limit N` samples N tasks;
report the number.
Hard math / long-reasoning benchmarks need `--max-output-tokens 16384`: the 4096 default truncated an
Omni-MATH row and smoke failed (smoke fails on truncated or unscored rows, not on wrong answers). Never commit
a record whose status is `fail`.

Intake controls only check that each gold matches itself. A staged `math` / `math-expr` slice can keep golds
no answer could match (prose, "x or y", equations, `\text{...}`, `$` / `\boxed` wrappers): read a sample
and rebuild with a script if needed.

## 4. Hand back

Commit only your benchmark's files: `benchmarks/<id>/`, `configs/benchmarks/entries/<id>.json`, its certify
record `configs/benchmarks/certified/<id>.json`, its build script, and kind code + tests if you added a kind.
Then run the repository checks, including the merge gate CI runs on the pull request:

```bash
python -m pytest -q && python scripts/ci/check_contracts.py
python scripts/ci/certify_changed.py --base origin/dev       # the branch you will merge into
```

Report, in this order: the certify JSON, task count and selection rule, license class (non-commercial or
undeclared means a release may ship ids and hashes only), what you could not check and why, and the paid
requests you made. A maintainer merges the branch.

### The merge gate

The `benchmarks` CI job runs `scripts/ci/certify_changed.py` on every pull request, with no keys and no
model requests. For each benchmark whose entry, task folder or record the branch changes, it reruns the offline
certify checks and requires a current record: same benchmark, smoke `pass`, controls `pass` (skipped only for
desktop kinds), fingerprint equal to the files on the branch. Terminal, SWE and code-grader controls are not
rerun in CI (no task images there); the record covers them. A change to a kind's code reruns the offline checks
of every benchmark of that kind but asks for no new records. Benchmarks added before the gate have no record;
the first pull request that changes one must add it. Open the pull request with the template's checklist.

## 5. Status after hand-back

The site's **onboarding status** page (接入状态) (`/benchmarks/`) shows every benchmark we follow. It is built on each site
build from files in the repository, so it updates when a branch merges into `main`:

| what | from | values |
| --- | --- | --- |
| lifecycle stage | onboarded: `configs/benchmarks/entries/`; the rest: `configs/benchmarks/tracker.json` | found (not studied) · paper (data not released) · released (not onboarded) · onboarding (onboarding or adapting) · onboarded · rejected |
| verification level (onboarded only, cumulative) | certify record, coverage summary, review file | L1 tested: current certify record · L2 compared: real multi-task model run on the current tasks · L3 agent check · L4 human check |
| test coverage | `results/coverage/summary.json` | none · partial · full: share of tasks with scored real-model rows on the current tasks file |
| certify record | `configs/benchmarks/certified/<id>.json` | certified · stale · incomplete · failed · none, same rules as the merge gate |

What a worker or maintainer changes to move a benchmark along:

- **Found something new, or a benchmark changed stage** (paper released its data, adaptation of a partial
  benchmark started): edit its item in `tracker.json` (maintainer, or a worker working alone; parallel workers
  report it instead, see "Running several workers"). When it is onboarded, delete the tracker item unless part
  of it is still being adapted; then keep the item at `onboarding` with `catalog` naming the entry.
- **L2 and coverage**: after a real run (`bench run --journal ...`), regenerate the summary with
  `python scripts/data/build_coverage.py` and commit `results/coverage/summary.json`. Only counts are written.
  Runs on an older tasks file stop counting after a re-pin.
- **L3 / L4**: a reviewer checks a sample of tasks, gold answers and the grading, then appends to
  `configs/benchmarks/reviews/<id>.json`:

  ```json
  {"reviews": [{"by": "agent", "at": "2026-11-19", "verdict": "ok", "sampled": 20,
                "fingerprint": {"entry": "...", "tasks": "...", "source": "..."}, "notes": "..."}]}
  ```

  `fingerprint` is the one in the current certify record. `by: human` is a maintainer's review and gives L4; an
  agent never writes `by: human`. A review stops counting when the files change.

The per-record detail (reasons, smoke rows) is also on the docs page **认证记录明细** (`arch/status`).

## Running several workers

Each benchmark touches only its own folder and entry file, so branches merge without conflicts. Give each
worker one benchmark, a budget (agent calls, smoke requests), and the `add-benchmark` skill
(`.claude/skills/add-benchmark/SKILL.md`: inputs, rules, steps, and a hand-back report listing paid requests and
every point where the worker needed help). Shared files a worker must not
edit: `configs/benchmarks/catalog.json`, `configs/sources.json`, `configs/inventory.json`,
`configs/benchmarks/tracker.json`, `configs/i18n/en.json`, other entries. A worker reports the tracker and
inventory changes in its hand-back; the maintainer applies them when merging (the site build fails while an
onboarded entry is missing from `configs/inventory.json`, so a merge is not done until that line is in).
If a change to shared code is needed (a new transform, a kind fix), the worker stops and reports it instead.
Registering a new kind (step 2B.2) is the exception.

Give each worker a final step: run the paid certify (judge controls and a 2-task smoke) before handing back.
In the pilot, only one of three hand-backs recorded a paid certify; the others need a maintainer rerun.

## Dispatching: the onboarding queue

`configs/benchmarks/tracker.json` (v2) lists every benchmark we follow but have not fully onboarded, with what a
worker needs: `location`, `access` (public / gated / private / unknown), `kind` (a registered kind it can reuse, or
`new:<id>` from `new_kinds`), `tasks`, `license`, `priority` (1–3), `year` and `reported_by`.
`dynbench bench queue` turns it into work (the status page's 按可分发 / "By dispatch" view uses the same rules,
`dynbench.benchmarks.dispatch.dispatch_of`):

| state | meaning | who picks it up |
| --- | --- | --- |
| `ready` | data reachable and a registered kind grades it | one worker per benchmark with the `add-benchmark` skill; `bench queue --only ready` prints the skill's inputs (location, final id, path, judge, starting budget) |
| `needs:<kind>` | a shared kind must be built first | one worker per kind on `kind/<id>` (shared code: kind module, `kinds/__init__.py`, `configs/capabilities.json`, tests, controls); a maintainer merges it, then the benchmarks it `unlocks` become `ready` |
| `research` | availability or format not studied | a cheap check, no paid requests: confirm data location, license and size, then update the tracker item |
| `unavailable` | data not public (paper only, private set) | nobody; tracked so reports can be read |
| `rejected` | saturated, duplicate or unusable | nobody |

Before handing out a `ready` brief, run its `prechecks` (free). In round 1 (2026-11-20) a registered kind with the
right name was not enough: most workers stopped on an unrecognized license, a file over intake's size cap, or an
upstream answer format / checker the kind does not have. A failed precheck moves the item back to `needs:<kind>`
or `research` in the tracker (maintainer edit), not to a worker.

Order of work: `ready` by priority, in parallel (one branch each, they never conflict); in parallel with that, the
shared kinds that unlock the most benchmarks (`bench queue --only kinds` is sorted that way); `research` items as
filler. Gated data (`needs_credentials: true`) needs the maintainer's Hugging Face token in the worker's `.env`.

A dispatcher (a person or an orchestrating agent) runs:

```bash
dynbench bench queue --only ready --priority 1     # briefs for the first wave
dynbench bench queue --only kinds                  # shared kinds, most-unlocking first
```

and gives each worker its brief plus a model config. The brief's budget is a starting point: judge kinds add judge
calls for controls; terminal / SWE / desktop briefs budget two 30-step episodes for smoke.

#### Harbor tag-only images

When a Harbor task names `registry/repo:tag`, resolve and persist an OCI digest with
`dynbench.benchmarks.kinds.harbor.pin_slice` while creating the slice references. The Harbor builder accepts only those
pins, rewrites Dockerfile `FROM` entries in a temporary copy to digest form, and rejects any unpinned tag.

### Automated waves: `scripts/dispatch/codex_wave.py`

Workers can be dispatched in parallel headless sessions with isolated git worktrees; their model is configured per run via `--worker-model` or environment variables (`DYNBENCH_WAVE_MODEL`, `DYNBENCH_WAVE_PROVIDER_URL`, `DYNBENCH_WAVE_KEY_ENV`) without mutating global CLI configuration.

```bash
python scripts/dispatch/codex_wave.py prepare --wave wave-7 --select <ready ids> \
    [--kind-worker <kind>] [--research all] [--custom-kind NAME=brief.json]
python scripts/dispatch/codex_wave.py run --wave wave-7 --concurrency 4 --limit-hours 6 --max-continues 120
python scripts/dispatch/codex_wave.py status --wave wave-7      # or watch it in `dynbench console` → 分发
python scripts/dispatch/codex_wave.py harvest --wave wave-7     # plan; add --apply to change dev
```

| step | what it does |
| --- | --- |
| `prepare` | one worktree `.claude/worktrees/<wave>-<id>` and branch (`onboard/`, `kind/`, `research/`; `-<wave>` suffix if the name is taken) per worker; writes `brief.json`, `prompt.md` and `status.json` under `.local/dispatch/<wave>/<id>/` |
| `run` | runs workers with a concurrency limit; keeps `status.json` current (contract in [console.md](console.md)); after a worker ends, runs offline `bench certify` and `scripts/ci/certify_changed.py` in its worktree |
| `harvest` | for finished workers: commits research notes and merges `research/*`; merges `onboard/*` only with gate `ok` and a passing paid certify record; merges `kind/*` only after the full test suite passes in the worktree; applies the worker's tracker update (only `stage, location, upstream, access, kind, tasks, license, priority, note`, plus `note_en` into `configs/i18n/en.json`); writes `harvest.md` / `harvest.json` with what it did and every "help needed" point. It never pushes and never approves reviews |

Every worker writes `.local/handback.json` (`dynbench-handback/v1`: status, reason, tracker update, inventory line,
files, paid requests, help needed) before its final message, which starts with `STATUS: done|blocked|failed`. The
dispatcher trusts neither alone: a `done` benchmark without a passing paid record and gate is recorded as `failed`.

What wave runs taught about weaker/smaller worker models through Codex:

- It often ends a turn with a progress note ("Checking X next.") or writes a tool call as text. Codex takes that as
  the final answer. The dispatcher therefore continues any worker without a `STATUS:` line.
- Resuming the Codex session (`codex exec resume`) does not work with this model: resumed sessions only narrate and
  never call tools. Each continuation is a **fresh** session with the original prompt plus a recap (the earlier
  sessions' last messages and commands and the worker's `.local/worker-notes.md`), told to trust the recap, write
  the notes file first and keep it current. Without that, research workers re-verified the same facts for dozens of
  sessions.
- The gateway model has no Codex metadata: set `model_context_window` / `model_auto_compact_token_limit` (the
  dispatcher does) or Codex stops with "ran out of room in the model's context window".
- Expect 3–6 tool calls per session and tens of sessions per benchmark; a research item takes about an hour, an
  onboarding several. Budget wall-clock, not requests: the requests are cheap, the latency (10–60 s) is not.
- Valid early stops seen in wave 6, all correct: data gated without a token (chartography), shared-kind gap (Harbor
  tag-only prebuilt images, swe-bench-pro → `kind/harbor-digest`). Fix the shared gap first, then re-dispatch.
