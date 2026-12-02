# DynBench for agents

This file is for AI agents that set up and run DynBench for a user, or that work on this
repository. Every command below is non-interactive and prints JSON.

## Set up and run for a user

1. **Install.** From a checkout: `python -m pip install -e '.[data]'`. From a wheel:
   `pip install 'dynbench[data]'`. Docker is needed for code, terminal and SWE tasks.
2. **Store the key.** Write it to `.env` as `NAME=value` (`chmod 600 .env`), or export it.
   Never pass a key on the command line and never print it. Configs only name the variable.
3. **Find benchmarks.** `dynbench bench search <words>` lists matching benchmarks with
   `roles` (for example `judge`), `model_needs` (`text`, `image`) and `host_needs`
   (`docker`, `x86_64`, `kvm`).
4. **Find models.** `dynbench models scan --url <base_url> --key-env NAME --write-config models.toml`
   lists `/models`, sends one small request per model and capability (`text`, `image`, `tools`) and writes
   the callable models to a config. It costs up to 3 requests per listed model; use `--models` to limit it.
   Report a model with reason `upstream_policy_refusal` or `auth_error` to the user: it is listed but cannot be used.
5. **Check the selection.** `dynbench setup --non-interactive --select <id> ... --url <base_url> --key-env NAME
   --judge <model>` writes `.local/dynbench-setup.json` (in a checkout) and states, per benchmark, whether it can run
   here and why not. Fix every `problems` entry before running.
6. **Prepare.** `dynbench env pull --select <id> ...` builds or finds the shared grader images, downloads pinned
   data and builds task images; benchmarks this host cannot run are listed under `skipped` with the reason.
   Per-task build failures are reported in `failed` instead of stopping.
7. **Run.** `dynbench bench run --select <id> ... --config models.toml --models <config_id> --journal run.jsonl`
   - `--role judge=<config_id>` (or `--judge`) for benchmarks that list a `judge` role; the run refuses to
     start without it, before any paid request.
   - `--jobs N` runs tasks in parallel; the model's `requests_per_minute` still holds.
   - `--resume` with the same `--journal` skips finished rows after an interruption.
   - `--cache SALT` reuses replies for identical requests (re-grading, re-running). Different attempts must use
     different salts; cached rows say `cache_hit` and cost nothing.
   - `--harness bundle.json` runs an injected agent inside terminal / SWE task containers
     (see `docs/arch/harnesses.md` and `examples/harnesses/mini-agent`).
8. **Read results.** The run prints per-benchmark `passed/calls`; rows are in the journal. `passed: null` means
   unscored (model, harness or grader error), not a failure. Small samples are not scores: say how many tasks ran.
   - `--attempts N` makes N independent attempts per task (screening uses `--min-attempts`); `--keep-answers`
     keeps each row's extracted final answer in the local journal so a reviewer can check a candidate's grading.
9. **Screen for SOTA-Fail candidates.** `dynbench sota screen --journal run.jsonl ...` lists tasks no panel model
   solved and rates each benchmark; `sota candidates` gives the revision ids a maintainer approves with
   `dynbench review`, and `sota collect` freezes a candidate collection. Do not approve reviews yourself.
   - `sota panel --journal ... --panel <ids> --min-attempts N --output panel.json` freezes the panel (each model's
     config fingerprint and output budget). Pass `--frozen-panel panel.json` to `screen` / `candidates` / `collect`
     so rows from another protocol are dropped (and counted) instead of mixed in. Pass rates come with 95% intervals.

## MCP

`dynbench serve` is an MCP server over stdio with tools `search_benchmarks`, `scan_models`, `check_setup`,
`start_run` (background; returns a `run_id`), `run_status` and `screen`. `dynbench serve --http PORT` offers the
same tools on `http://127.0.0.1:PORT/tools/<name>`. Keys are never tool arguments: pass the variable name.

New benchmarks to consider: `dynbench discover` searches Hugging Face and GitHub and prints a review list
(`kind_guess` is only a hint). `dynbench intake from-discover report.json` registers candidates, and
`dynbench intake run --config models.toml --agent <cheap model>` inspects each one, has the model draft a declarative
mapping, converts it and runs `bench validate` / `bench controls`; a candidate ends `staged` or `needs_review` with the
reason. `intake integrate` (catalog + upstream tracking) is a maintainer step: do not run it yourself.

## Rules for agents

- Do not commit `.env`, `.local/` or anything containing a key. Configs use `key_env`, never the value.
- Do not mark a task reviewed, publish a collection or push releases; those need a maintainer.
- Spend little: start with `--limit 2`, and say how many requests a command will send before a large run.
- x86_64-only task images (SWE-bench) run under Docker's amd64 emulation on ARM hosts; rows record
  `emulated: true` and wall-clock limits are stretched. Say so when reporting timings.
- Desktop benchmarks need a VM backend for this host (see `docs/roadmap/product_plan.md`, A5); if
  `setup` lists a desktop problem, report it instead of improvising another hypervisor setup.

## Working on the repository

- Tests: `python -m pytest -q`. Contract checks: `python scripts/ci/check_contracts.py`.
  After changing a dataclass in `core/contracts.py` or `core/models.py`, run `dynbench schema export`.
- What to onboard next: `dynbench bench queue` (from `configs/benchmarks/tracker.json`) lists benchmarks ready
  for a worker with the skill's inputs, the shared kinds to build first and what still needs research
  (`docs/arch/onboarding_sop.md`, "Dispatching"). Do not dispatch shared-kind work and its benchmarks at once.
- New benchmark: use the `add-benchmark` skill (`.claude/skills/add-benchmark/SKILL.md`), which wraps
  `docs/arch/onboarding_sop.md`. A benchmark is one file
  `configs/benchmarks/entries/<id>.json` plus `benchmarks/<id>/`; it counts as added when
  `dynbench bench certify <id>` reports `pass` (or `pass-with-skips` with every skip explained).
  Do not edit `configs/benchmarks/catalog.json`, `configs/sources.json` or other benchmarks' entries.
- Site text is Chinese first. When you add or change Chinese text in `configs/inventory.json` or
  `configs/benchmarks/tracker.json`, add its English to `configs/i18n/en.json` (same `{tokens}` and `code`);
  `scripts/site/site_sync.py` lists what is still untranslated. See `site/README.md`.
- Plans and status: `docs/roadmap/product_plan.md` (what we are building, in order),
  `docs/roadmap/implementation_status.md` (what is verified).
