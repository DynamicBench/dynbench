#!/usr/bin/env python3
"""Dispatch a wave of onboarding workers as headless Codex sessions.

Each worker gets one benchmark (or one shared kind, or one research item), its own git worktree and branch,
and a prompt built from the `dynbench bench queue` brief plus the `add-benchmark` skill. The dispatcher keeps
`<state>/dispatch/<wave>/<id>/status.json` current (contract: docs/arch/console.md) so `dynbench console`
can show the wave live, then runs the free checks (offline certify, merge gate) on what the worker committed.

The worker's model is chosen per run with Codex `-c` overrides (no global config is touched). With the
defaults, Codex talks to the local magpie gateway through an OpenAI-compatible provider whose key is read
from the environment variable named by --key-env (loaded from the checkout's .env; never printed).

    python scripts/dispatch/codex_wave.py prepare --wave wave-6 --select aa-lcr chartography --kind-worker browsing
    python scripts/dispatch/codex_wave.py run --wave wave-6 --concurrency 3
    python scripts/dispatch/codex_wave.py status --wave wave-6
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = ROOT / ".venv" / "bin" / "python"
STATE = ROOT / ".local"
WORKTREES = ROOT / ".claude" / "worktrees"
SUPPORTED_AGENTS = ("codex", "claude", "cursor", "antigravity")
DEFAULTS = {
    "agent": os.environ.get("DYNBENCH_WAVE_AGENT", "codex"),
    "model": os.environ.get("DYNBENCH_WAVE_MODEL", "cheap-model"),
    "provider_url": os.environ.get("DYNBENCH_WAVE_PROVIDER_URL", "https://api.example.com/v1"),
    "key_env": os.environ.get("DYNBENCH_WAVE_KEY_ENV", "OPENAI_API_KEY"),
    "model_config": os.environ.get("DYNBENCH_WAVE_MODEL_CONFIG", str(STATE / "models.toml")),
    "config_id": os.environ.get("DYNBENCH_WAVE_CONFIG_ID", "cheap-model"),
}
FINAL = {"done", "failed", "blocked"}
_lock = threading.Lock()


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def sh(cmd, cwd=ROOT, env=None, timeout=None, check=False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, env=env, timeout=timeout, check=check, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def load_env_file(path: Path, names: tuple[str, ...]) -> dict[str, str]:
    """Only the named variables, so nothing else from .env reaches the worker's environment by accident."""
    out = {}
    if path.is_file():
        for raw_line in path.read_text().splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            m = re.match(r"([A-Z0-9_]+)\s*=\s*(.*)$", line)
            if m and m.group(1) in names:
                val = m.group(2).strip()
                if val and val[0] in ("'", '"') and val[-1:] == val[0] and len(val) >= 2:
                    val = val[1:-1]
                elif " #" in val:
                    val = val.split(" #", 1)[0].strip()
                if val:
                    out[m.group(1)] = val
    return out


def dynbench(*args, cwd=ROOT) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=str(Path(cwd) / "src"))
    return sh([str(PY), "-m", "dynbench", "--env-file", str(ROOT / ".env"), *args], cwd=cwd, env=env)


def queue(only: str) -> list[dict]:
    res = dynbench("bench", "queue", "--only", only)
    if res.returncode:
        raise SystemExit(f"bench queue --only {only} failed:\n{res.stdout[-2000:]}")
    data = json.loads(res.stdout)
    return data if isinstance(data, list) else data.get(only, [])


# ---------------------------------------------------------------- status files
def wave_dir(wave: str) -> Path:
    return STATE / "dispatch" / wave


def read_status(wave: str, wid: str) -> dict:
    return json.loads((wave_dir(wave) / wid / "status.json").read_text())


def write_status(_wave: str, _wid: str, **changes) -> dict:
    path = wave_dir(_wave) / _wid / "status.json"
    with _lock:
        data = json.loads(path.read_text()) if path.exists() else {}
        data.update(changes)
        data["updated_at"] = now()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        tmp.replace(path)
    return data


# ---------------------------------------------------------------- prompts
COMMON = """\
## Environment (read carefully)
- Main checkout: {root}. Your worktree: {worktree} (branch `{branch}`, from `{base}`). Work only in your worktree.
- Run the CLI from the main venv against your worktree's code, with the wave's scoped .env:
  `PYTHONPATH=src {py} -m dynbench --env-file {env_file} <command> ...`
  Do not `pip install` anything into the main venv. Your state dir is your worktree's own `.local/`.
- Model config for every paid command: `{model_config}`; cheap model and judge: config id `{config_id}`
  (it is the same model you are running on, served by a local gateway). Requests take 10-60 s each; use `--jobs 1`.
- Never print, echo, cat or copy `.env` or any key. Never pass a key on the command line.
- You have no human to ask. If a decision is ambiguous, pick the conservative option and record it under "Help needed".
- Do not push, merge, approve reviews, publish, run `intake integrate`, or edit shared status files
  (tracker.json, inventory.json, catalog.json, sources.json, i18n/en.json) or other benchmarks' files.
- Keep going until the work is done or you are truly blocked; do not stop to ask for confirmation, and do not end a
  turn with a progress note: every message that is not the final report must come with a tool call.
- Call tools only through the function-calling interface, one call per step; a tool call written as text is not run.
- The ONLY machine is the one behind the provided `exec_command` / `apply_patch` tools (the user's Mac, where your
  worktree is). If you also see a sandbox, code interpreter, VM or file tool of your own, do NOT use it: it is a different
  machine, the worktree does not exist there, and anything you write there is lost.
- Before your final message, write `.local/handback.json` in your worktree (machine-readable; the dispatcher's harvest
  step applies it), schema `dynbench-handback/v1`:
  {{"schema": "dynbench-handback/v1", "status": "done|blocked|failed", "reason": str|null,
   "tracker": {{"id": "<tracker item id>", <only fields to change: stage, location, upstream, access, kind, tasks,
               license, tier, priority (1|2|3), catalog, note (Chinese)>, "note_en": "<English of note>"}} | null,
   "inventory": {{"group": "<one of: knowledge|instruction|math|code|factual|multimodal|swe|gui>", "item": {{...inventory line...}}, "note_en": str}} | null,
   "files": ["paths you added or changed"], "paid_requests": [{{"command": str, "model": str, "requests": int}}],
   "help_needed": [str]}}
- Your FINAL message must start with one line `STATUS: done`, `STATUS: blocked: <reason>` or `STATUS: failed: <reason>`,
  followed by the hand-back report.
"""

BENCH = """\
You are an onboarding worker for DynBench. Onboard exactly ONE benchmark, following the `add-benchmark` skill:
read `{skill_path}` first and follow it step by step (it links the SOP).

## Your brief (from `dynbench bench queue --only ready`)
```json
{brief}
```
Budget: the brief's budget, plus at most one smoke retry (2 requests); if a `composed` benchmark uses a `judge` or `rubric-judge` grader, you also have 20 judge calls for calibration controls and smoke. Count requests before each paid command.
Start with the brief's prechecks (free). Important SOP rules before calling a precheck blocked:
- License `unknown` / `none-declared` or non-commercial does NOT block onboarding: follow SKILL.md step 3 (commit ids and hashes only, never question text) unless the data itself is unreachable.
- Files over 64 MB only block Path A (`intake`); Path D (`composed`) supports hash-pinned remote assets / streaming build scripts (see docs/arch/composable_tasks.md).
- Tag-only public container images (e.g. `ghcr.io/...:tag`) can be pinned by digest at slice-build time via `dynbench.benchmarks.kinds.harbor.pin_slice`.
- Check `src/dynbench/compose/judges.py` and `graders.py` before assuming a verdict format (such as Omni-Judge `format: "field"`, `Equivalence Judgement`) is missing.
If a precheck genuinely blocks onboarding, stop with `STATUS: blocked: <precheck>` and say what would unblock it.
""" + COMMON

KIND = """\
You are a shared-kind worker for DynBench. Build the shared kind `{kind}` so the benchmarks it unlocks
({unlocks}) can be onboarded afterwards by other workers. Read `{worktree}/docs/arch/onboarding_sop.md`
("Dispatching", the `needs:<kind>` row) and `{worktree}/docs/arch/adding_benchmarks.md` and look at how existing
kinds are built and registered (`src/dynbench/**/kinds/`, `configs/capabilities.json`, their tests and controls).

## Brief
```json
{brief}
```
Deliver on branch `{branch}`: the kind module, its registration (`kinds/__init__.py`, `configs/capabilities.json`),
unit tests, offline controls that show golds pass and wrong/hedged answers fail, and a short doc section.
Offline only unless a smoke against the cheap model is needed to prove the protocol (at most 4 requests).
Do not onboard the unlocked benchmarks themselves. Run `python -m pytest -q` and `python scripts/ci/check_contracts.py`
(with PYTHONPATH=src and the main venv's python) and commit. Hand-back: files, tests, controls, what each unlocked
benchmark still needs.
""" + COMMON

RESEARCH = """\
You are a research worker for DynBench. Study ONE tracked benchmark that is in state `research`: confirm where the data
lives, whether it is public / gated / private, its license, size (files under 64 MB each for intake?), task format and
which registered kind could grade it (or which new kind it needs). Free work only: no model requests.

## Brief
```json
{brief}
```
Do not edit tracker.json yourself. Write your findings with evidence (URLs, file listings) to
`docs/archive/research/{slug}.md` and commit it on branch `{branch}`. Put the proposed tracker item update in
`.local/handback.json` (`tracker`: stage, location, upstream, access, kind, tasks, license, priority, note in Chinese
plus note_en); set stage to `released` if data is public or gated-but-downloadable, `paper` if not released, `rejected`
with the reason if unusable.
""" + COMMON


def resolve_add_benchmark_skill(worktree: Path) -> Path:
    """Prefer single-source `skills/add-benchmark/SKILL.md`, falling back to `.claude/skills/add-benchmark/SKILL.md`."""
    primary = worktree / "skills" / "add-benchmark" / "SKILL.md"
    if primary.is_file():
        return primary
    fallback = worktree / ".claude" / "skills" / "add-benchmark" / "SKILL.md"
    if fallback.is_file():
        return fallback
    return primary


def build_prompt(kind: str, brief: dict, wid: str, branch: str, worktree: Path, base: str, env_file: Path | None = None) -> str:
    fmt = dict(root=ROOT, worktree=worktree, branch=branch, base=base, py=PY,
               skill_path=resolve_add_benchmark_skill(worktree),
               env_file=env_file or (ROOT / ".env"),
               model_config=DEFAULTS["model_config"], config_id=DEFAULTS["config_id"],
               brief=json.dumps(brief, ensure_ascii=False, indent=2), id=wid,
               slug=wid.removeprefix("research-").removeprefix("kind-"),
               kind=brief.get("kind", wid), unlocks=", ".join(brief.get("unlocks", [])))
    return {"benchmark": BENCH, "shared-kind": KIND, "research": RESEARCH}[kind].format(**fmt)


# ---------------------------------------------------------------- prepare
def branch_exists(name: str) -> bool:
    return sh(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"]).returncode == 0


def active_wave_benchmarks() -> set[str]:
    """Benchmarks queued/running/certifying or finished-but-unharvested in any wave (prevents double-dispatch)."""
    root = STATE / "dispatch"
    active: set[str] = set()
    if not root.is_dir():
        return active
    for sf in root.glob("*/*/status.json"):
        try:
            st = json.loads(sf.read_text())
        except (OSError, ValueError):
            continue
        in_flight = st.get("state") in ("queued", "running", "certifying") or (
            st.get("state") == "done" and not st.get("harvested")
        )
        if in_flight and st.get("benchmark"):
            active.add(st["benchmark"])
    return active


WORKER_ENV_VARS = (DEFAULTS["key_env"], "HF_TOKEN", "DYNBENCH_DATA_PROXY", "DYNBENCH_BUILD_PROXY")


def write_scoped_wave_env(wd: Path) -> Path:
    """Create a minimal mode-0600 .env for this wave containing ONLY worker-allowed keys and proxy settings."""
    allowed = load_env_file(ROOT / ".env", WORKER_ENV_VARS)
    env_file = wd / ".wave.env"
    content = "".join(f"{k}={v}\n" for k, v in sorted(allowed.items()))
    fd: int | None = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fh = os.fdopen(fd, "w", encoding="utf-8")
        fd = None  # ownership transferred to fh
        with fh:
            fh.write(content)
    finally:
        if fd is not None:
            os.close(fd)
    return env_file


def prepare(args) -> None:
    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit must be >= 1")
    base = args.base
    base_sha = sh(["git", "rev-parse", "--short", base], check=True).stdout.strip()
    wd = wave_dir(args.wave)
    wd.mkdir(parents=True, exist_ok=True)
    scoped_env = write_scoped_wave_env(wd)
    in_flight = active_wave_benchmarks()
    plan: list[tuple[str, str, dict]] = []
    if args.select or args.tier:
        ready_list = queue("ready")
        ready = {b["benchmark"]: b for b in ready_list}
        selected = list(args.select)
        if args.tier:
            picked = [
                b["benchmark"] for b in ready_list
                if b.get("tier") == args.tier and b["benchmark"] not in in_flight and b["benchmark"] not in selected
            ]
            if args.limit is not None:
                picked = picked[:args.limit]
            selected.extend(picked)
        for bid in selected:
            if bid not in ready:
                raise SystemExit(f"{bid} is not in `bench queue --only ready`")
            if bid in in_flight and not args.allow_duplicate:
                raise SystemExit(f"{bid} is already active in another wave (pass --allow-duplicate to override)")
            plan.append(("benchmark", bid, ready[bid]))
    if args.kind_worker:
        kinds = {k["kind"]: k for k in queue("kinds")}
        for k in args.kind_worker:
            if k not in kinds:
                raise SystemExit(f"kind {k} is not in `bench queue --only kinds`")
            plan.append(("shared-kind", f"kind-{k}", kinds[k]))
    if args.research:
        research = {r.get("benchmark") or r.get("id"): r for r in queue("research")}
        for rid in (list(research) if args.research == ["all"] else args.research):
            plan.append(("research", f"research-{rid}", research[rid]))

    for spec in args.custom_kind:
        name, _, path = spec.partition("=")
        plan.append(("shared-kind", f"kind-{name}", json.loads(Path(path).read_text())))

    agent_name = getattr(args, "agent", None) or DEFAULTS["agent"]
    wave_file = wd / "wave.json"
    wave = json.loads(wave_file.read_text()) if wave_file.exists() else {
        "schema": "dynbench-dispatch-wave/v1", "wave": args.wave, "created_at": now(),
        "agent": agent_name, "agent_version": agent_version(agent_name), "model": args.worker_model,
        "concurrency": args.concurrency, "base": f"{base}@{base_sha}", "workers": [], "kind_workers": [],
        "research_workers": []}
    for kind, wid, brief in plan:
        slug = wid.removeprefix("kind-").removeprefix("research-")
        prefix = {"benchmark": "onboard", "shared-kind": "kind", "research": "research"}[kind]
        branch = f"{prefix}/{slug}"
        if branch_exists(branch) and not (WORKTREES / f"{args.wave}-{wid}").exists():
            branch = f"{branch}-{args.wave}"
        worktree = WORKTREES / f"{args.wave}-{wid}"
        if not worktree.exists():
            res = sh(["git", "worktree", "add", str(worktree), "-b", branch, base])
            if res.returncode:
                raise SystemExit(res.stdout)
        folder = wd / wid
        folder.mkdir(exist_ok=True)
        (folder / "brief.json").write_text(json.dumps(brief, ensure_ascii=False, indent=2) + "\n")
        (folder / "prompt.md").write_text(build_prompt(kind, brief, wid, branch, worktree, base, env_file=scoped_env))
        if not (folder / "status.json").exists():
            write_status(args.wave, wid, schema="dynbench-dispatch-worker/v1", wave=args.wave, id=wid, kind=kind,
                         benchmark=brief.get("benchmark", slug), final_id=brief.get("final_id"), branch=branch,
                         worktree=str(worktree), agent=agent_name, model=args.worker_model, state="queued",
                         started_at=None, finished_at=None, exit_code=None, turns=0, tool_calls=0, commits=[],
                         certify={"result": None, "at": None, "record": None}, gate={"result": None},
                         requests={"model": None}, summary="", blocked_on=None, log="codex.jsonl", report=None)
        key = {"benchmark": "workers", "shared-kind": "kind_workers", "research": "research_workers"}[kind]
        if wid not in wave.setdefault(key, []):
            wave[key].append(wid)
        print(f"prepared {wid}: {branch} at {worktree}")
    wave_file.write_text(json.dumps(wave, ensure_ascii=False, indent=2) + "\n")


_AGENT_VERSION_CMD = {
    "codex": ["codex", "--version"],
    "claude": ["claude", "--version"],
    "cursor": ["cursor-agent", "--version"],
    "antigravity": ["agy", "--version"],
}


def agent_version(agent: str = "codex") -> str:
    cmd = _AGENT_VERSION_CMD.get(agent)
    if not cmd:
        return "unknown"
    try:
        res = sh(cmd)
    except FileNotFoundError:
        return "unknown"
    return res.stdout.strip().split()[-1] if res.returncode == 0 and res.stdout.strip() else "unknown"


# ---------------------------------------------------------------- run
PROVIDER = [
    "-c", "model_provider=dynbench_magpie",
    "-c", 'model_providers.dynbench_magpie.name="magpie"',
    "-c", f'model_providers.dynbench_magpie.base_url="{DEFAULTS["provider_url"]}"',
    "-c", f'model_providers.dynbench_magpie.env_key="{DEFAULTS["key_env"]}"',
    "-c", 'model_providers.dynbench_magpie.wire_api="responses"',
    "-c", 'sandbox_mode="danger-full-access"',
    "-c", 'approval_policy="never"',
]
# Gateway models may have no Codex metadata; without a window Codex stops with "ran out of room in the model's
# context window" instead of compacting. Override via DYNBENCH_MODEL_CONTEXT_WINDOW if needed.
CONTEXT: dict[str, int] = {}

# The worker model often ends a turn with a progress note ("Checking X next.") or writes a tool call as text
# instead of calling it. Codex then treats the note as the final answer. The dispatcher resumes the same
# session with this nudge until the worker writes its STATUS line or runs out of continuations / time.
NUDGE = (
    "You stopped without a final `STATUS:` line, so the task is not finished. If your last message contained a tool "
    "call written as text, it was NOT executed: call tools only through the function-calling interface, one call at "
    "a time. Continue the work now from where you are (check `git status` and your notes if unsure). Only end your "
    "turn with the final report starting with `STATUS: done`, `STATUS: blocked: <reason>` or `STATUS: failed: <reason>`."
)


def recap(log: Path, n: int, messages: int = 24, commands: int = 10) -> str:
    """What earlier sessions of this worker did, for a fresh continuation session."""
    msgs, cmds = [], []
    if log.exists():
        for line in log.read_text(errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            item = ev.get("item", {}) if ev.get("type") == "item.completed" else {}
            if item.get("type") == "agent_message" and item.get("text"):
                msgs.append(item["text"].strip()[:400])
            elif item.get("type") == "command_execution" and item.get("command"):
                cmds.append(f"{item['command'][:240]}  -> exit {item.get('exit_code')}")
    lines = [f"\n## Continuation {n}\n",
             "Earlier sessions of this same task ended without the final STATUS line. That session is gone; you are a "
             "fresh session in the same worktree. The facts below were already verified: TRUST them, do not re-check "
             "them, and do not spend this session writing notes (the dispatcher keeps this recap for you). Start the "
             "next unfinished step with your first tool call, through the provided exec_command / apply_patch tools "
             "only (never a sandbox of your own). Make a concrete change to the worktree in this session (write code, "
             "files, run a check) and append one line per finished step to `.local/worker-notes.md` as you go. If the "
             "task cannot be done with what the SOP allows (a shared part is missing), stop now with "
             "`STATUS: blocked: <what is missing>`. Earlier sessions' last messages, oldest first:\n"]
    lines += [f"- {m}" for m in msgs[-messages:]]
    lines += ["\nTheir last commands:\n"] + [f"- `{c}`" for c in cmds[-commands:]]
    notes = log.parent / "worker-notes.md"
    if notes.exists():
        lines += ["\nYour notes file so far:\n```", notes.read_text()[-6000:], "```"]
    lines += ["\n" + NUDGE]
    return "\n".join(lines) + "\n"


def codex_cmd(worktree: Path, folder: Path, thread: str | None, model: str | None = None) -> list[str]:
    model = model or DEFAULTS["model"]
    window = CONTEXT.get(model, 128000)
    common = ["--json", "--skip-git-repo-check", "--ignore-user-config", *PROVIDER,
              "-c", f"model_context_window={window}", "-c", f"model_auto_compact_token_limit={int(window * 0.75)}",
              "-m", model,
              "-o", str(folder / "last_message.md")]
    if thread:
        return ["codex", "exec", "resume", *common, thread, "-"]
    return ["codex", "exec", *common, "-C", str(worktree), "--sandbox", "danger-full-access", "-"]


def agent_cmd(agent: str, worktree: Path, folder: Path, thread: str | None, model: str | None = None) -> list[str]:
    """Build the headless CLI command for one of the 4 supported coding agents."""
    if agent not in SUPPORTED_AGENTS:
        raise ValueError(f"unsupported agent {agent!r}; expected one of {SUPPORTED_AGENTS}")
    model = model or DEFAULTS["model"]
    if agent == "codex":
        return codex_cmd(worktree, folder, thread, model)
    if agent == "claude":
        return ["claude", "-p", "--output-format", "stream-json", "--dangerously-skip-permissions", "--model", model]
    if agent == "cursor":
        return ["cursor-agent", "-p", "--force", "--output-format", "json", "--model", model]
    return ["agy", "run", "--json", "--model", model]


def scan_log(path: Path) -> dict:
    turns = tools = 0
    last = ""
    thread = None
    errors = []
    if path.exists():
        for line in path.read_text(errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            t = ev.get("type", "")
            if t == "thread.started" and ev.get("thread_id"):
                thread = ev["thread_id"]
            if t == "turn.started":
                turns += 1
            elif t == "item.completed":
                item = ev.get("item", {})
                it = item.get("type") or item.get("item_type")
                if it in ("command_execution", "file_change", "mcp_tool_call", "web_search"):
                    tools += 1
                elif it == "agent_message":
                    last = item.get("text", "") or last
            elif t in ("error", "turn.failed"):
                errors.append(str(ev.get("message") or ev.get("error") or ev)[:300])
            elif t == "result" and isinstance(ev.get("result"), str):
                last = ev["result"] or last
                turns = max(turns, 1)
            elif isinstance(ev.get("text"), str) and not t:
                last = ev["text"] or last
    return {"turns": turns, "tool_calls": tools, "summary": last[-2000:], "errors": errors[-3:], "thread": thread}


def commits(branch: str, base: str) -> list[dict]:
    res = sh(["git", "log", "--format=%h\t%s", f"{base}..{branch}"])
    return [dict(zip(("sha", "subject"), l.split("\t", 1))) for l in res.stdout.splitlines() if "\t" in l]


FORBIDDEN_WORKER_PATHS = {
    "configs/benchmarks/tracker.json",
    "configs/inventory.json",
    "configs/benchmarks/catalog.json",
    "configs/sources.json",
    "configs/i18n/en.json",
}


def post_checks(st: dict, base: str, claimed: str = "done") -> dict:
    """Free checks on what the worker committed: clean tree, diff allowlist, offline certify, and merge gate."""
    out: dict = {}
    wt = Path(st["worktree"])
    if st["kind"] == "benchmark" and st.get("final_id") and claimed == "done":
        fid = st["final_id"]
        dirty = [line for line in sh(["git", "status", "--porcelain"], cwd=wt).stdout.splitlines() if line.strip()]
        changed = [
            line.strip()
            for line in sh(["git", "diff", "--name-only", f"{base}...HEAD"], cwd=wt).stdout.splitlines()
            if line.strip()
        ]
        forbidden = [p for p in changed if p in FORBIDDEN_WORKER_PATHS]
        record = wt / "configs" / "benchmarks" / "certified" / f"{fid}.json"
        record_committed = f"configs/benchmarks/certified/{fid}.json" in changed
        env = dict(os.environ, PYTHONPATH=str(wt / "src"))
        try:
            res = sh([str(PY), "-m", "dynbench", "--env-file", str(ROOT / ".env"),
                      "bench", "certify", fid, "--controls-limit", "5"], cwd=wt, env=env, timeout=300)
        except subprocess.TimeoutExpired:
            res = subprocess.CompletedProcess([], 124, stdout='{"status": "timeout"}')
        status = None
        try:
            status = json.loads(res.stdout[res.stdout.find("{"):]).get("status")
        except ValueError:
            status = "fail" if res.returncode else None
        out["certify"] = {"result": status, "at": now(), "record": str(record) if record.exists() else None,
                          "paid_record": json.loads(record.read_text()).get("status") if (record.exists() and record_committed) else None}
        env = dict(os.environ, PYTHONPATH=str(wt / "src"))
        gate = sh([str(PY), "scripts/ci/certify_changed.py", "--base", base], cwd=wt, env=env)
        gate_ok = False
        gate_problems: list[str] = []
        if dirty:
            gate_problems.append(f"uncommitted files in worktree ({len(dirty)})")
        if forbidden:
            gate_problems.append(f"worker edited forbidden shared files: {', '.join(forbidden)}")
        try:
            report = json.loads(gate.stdout[gate.stdout.find("{"):])
            listed_ids = {b.get("benchmark_id") for b in report.get("benchmarks") or []}
            if not report.get("ok"):
                gate_problems.append("certify_changed reported ok=false")
            if fid not in listed_ids:
                gate_problems.append(f"{fid} not present in committed certify_changed benchmarks")
            gate_ok = bool(report.get("ok")) and fid in listed_ids and not dirty and not forbidden
        except ValueError:
            gate_problems.append("certify_changed output is not valid JSON")
        out["gate"] = {"result": "ok" if gate_ok else "fail", "problems": gate_problems, "tail": gate.stdout[-1500:]}
    return out


STATUS_RE = re.compile(r"\s*STATUS:\s*(done|blocked|failed)\s*:?\s*(.*)")


def run_one(wave: str, wid: str, base: str, env: dict, limit_s: float, max_continues: int) -> None:
    folder = wave_dir(wave) / wid
    st = read_status(wave, wid)
    if st["state"] in FINAL:
        return
    worktree = Path(st["worktree"])
    log = folder / "codex.jsonl"
    last_file = folder / "last_message.md"
    # Checks from an earlier attempt describe old files; clear them so the board does not show a stale result.
    write_status(wave, wid, state="running", started_at=st.get("started_at") or now(),
                 certify={"result": None, "at": None, "record": None}, gate={"result": None})
    start = time.time()
    continues = st.get("continues", 0)
    code = None
    last = ""
    while True:
        # A resumed Codex session on the gateway model stops calling tools (it only narrates), so every
        # continuation is a fresh session that gets the original prompt plus a recap of the earlier ones.
        thread = None
        if last_file.exists():
            last_file.unlink()
        prompt = (folder / "prompt.md").read_text()
        wt_notes = worktree / ".local" / "worker-notes.md"
        if wt_notes.exists():
            (folder / "worker-notes.md").write_text(wt_notes.read_text(errors="replace"))
        if continues:
            prompt += recap(log, continues)
        with open(log, "a") as out:
            cur_st = read_status(wave, wid)
            agent_name = cur_st.get("agent") or DEFAULTS["agent"]
            with subprocess.Popen(agent_cmd(agent_name, worktree, folder, thread, cur_st.get("model")), cwd=worktree, env=env,
                                  stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT, text=True,
                                  start_new_session=True) as proc:
                try:
                    proc.stdin.write(prompt)
                except BrokenPipeError:
                    pass
                finally:
                    proc.stdin.close()
                write_status(wave, wid, pid=proc.pid, thread=thread)
                while proc.poll() is None:
                    time.sleep(15)
                    info = scan_log(log)
                    write_status(wave, wid, turns=info["turns"], tool_calls=info["tool_calls"], summary=info["summary"],
                                 errors=info["errors"], thread=info["thread"], commits=commits(st["branch"], base))
                    if time.time() - start > limit_s:
                        try:
                            os.killpg(proc.pid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                        time.sleep(10)
                        if proc.poll() is None:
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                code = proc.returncode
        info = scan_log(log)
        last = last_file.read_text() if last_file.exists() else info["summary"]
        if STATUS_RE.match(last or "") or time.time() - start > limit_s or continues >= max_continues:
            break
        if code and not info["thread"]:
            break  # codex could not even start a session; retrying will not help
        continues += 1
        write_status(wave, wid, continues=continues)
    info = scan_log(log)
    (folder / "report.md").write_text(last or "")
    m = STATUS_RE.match(last or "")
    if m:
        claimed, reason = m.group(1), (m.group(2).splitlines()[0][:300] if m.group(2) else None)
    elif time.time() - start > limit_s:
        claimed, reason = "failed", f"wall-clock limit {limit_s:.0f}s"
    else:
        claimed, reason = "failed", f"no STATUS line after {continues} continuations"
    write_status(wave, wid, state="certifying", exit_code=code, turns=info["turns"], tool_calls=info["tool_calls"],
                 summary=(last or "")[-2000:], report="report.md", commits=commits(st["branch"], base))
    checks = post_checks(read_status(wave, wid), base, claimed=claimed)
    state = claimed
    if claimed == "done" and st["kind"] == "benchmark":
        ok = checks.get("gate", {}).get("result") == "ok" and \
            checks.get("certify", {}).get("paid_record") in ("pass", "pass-with-skips")
        if not ok:
            state, reason = "failed", "claimed done but certify record or gate did not pass"
    write_status(wave, wid, state=state, blocked_on=reason if state != "done" else None, finished_at=now(), **checks)
    print(f"{wid}: {state} {reason or ''}", flush=True)


def run(args) -> None:
    wave = json.loads((wave_dir(args.wave) / "wave.json").read_text())
    base = wave["base"].split("@")[0]
    env = dict(os.environ)
    env.update(load_env_file(ROOT / ".env", WORKER_ENV_VARS))
    if not env.get(DEFAULTS["key_env"]):
        raise SystemExit(f"{DEFAULTS['key_env']} is not set (put it in {ROOT}/.env)")
    ids = args.only or (wave.get("kind_workers", []) + wave.get("workers", []) + wave.get("research_workers", []))
    pending = [w for w in ids if read_status(args.wave, w)["state"] not in FINAL or args.retry]
    if args.retry:
        for w in pending:
            write_status(args.wave, w, state="queued", finished_at=None, exit_code=None, blocked_on=None)
    sem = threading.Semaphore(args.concurrency)

    def worker(w):
        with sem:
            try:
                run_one(args.wave, w, base, env, args.limit_hours * 3600, args.max_continues)
            except Exception as exc:  # keep the wave going; record the dispatcher error on the worker
                write_status(args.wave, w, state="failed", blocked_on=f"dispatcher error: {exc}"[:300], finished_at=now())

    threads = [threading.Thread(target=worker, args=(w,), daemon=False) for w in pending]
    for t in threads:
        t.start()
        time.sleep(5)
    for t in threads:
        t.join()


def status(args) -> None:
    wd = wave_dir(args.wave)
    for f in sorted(wd.glob("*/status.json")):
        s = json.loads(f.read_text())
        print(f"{s['id']:<28} {s['state']:<11} turns={s.get('turns', 0):<4} tools={s.get('tool_calls', 0):<4} "
              f"certify={s.get('certify', {}).get('result')} gate={s.get('gate', {}).get('result')} "
              f"{(s.get('blocked_on') or '')[:80]}")


# ---------------------------------------------------------------- harvest
TRACKER_FIELDS = {"stage", "location", "upstream", "access", "kind", "tasks", "license", "tier", "priority", "catalog", "note"}


def handback(st: dict, folder: Path) -> dict | None:
    """The worker's .local/handback.json, else a tracker proposal found as a JSON object in its report."""
    path = Path(st["worktree"]) / ".local" / "handback.json"
    if path.exists():
        try:
            return json.loads(path.read_text())
        except ValueError:
            pass
    report = (folder / "report.md").read_text() if (folder / "report.md").exists() else ""
    for m in re.finditer(r"\{[^{}]*\}", report, re.S):
        try:
            obj = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(obj, dict) and {"stage", "access", "kind", "location"} & set(obj):
            obj.setdefault("id", st["benchmark"])
            return {"schema": "dynbench-handback/v1", "status": st["state"], "tracker": obj, "source": "report"}
    return None


def apply_tracker(update: dict, log: list) -> bool:
    path = ROOT / "configs" / "benchmarks" / "tracker.json"
    data = json.loads(path.read_text())
    item = next((i for i in data["items"] if i["id"] == update.get("id")), None)
    if item is None:
        log.append(f"tracker: no item {update.get('id')}")
        return False
    changes = {k: v for k, v in update.items() if k in TRACKER_FIELDS and v not in (None, "") and item.get(k) != v}
    if "location" in changes and not re.match(r"^(hf://|git\+https://|https://)", str(changes["location"])):
        changes.pop("location")  # tracker locations are URLs the intake understands; keep prose in the note
    if "priority" in changes and (type(changes["priority"]) is not int or changes["priority"] not in (1, 2, 3)):
        changes.pop("priority")
    if "tier" in changes and changes["tier"] not in ("T0", "T1", "T2", "T3", "S0"):
        changes.pop("tier")
    if "access" in changes and changes["access"] not in ("public", "gated", "private", "unknown"):
        changes.pop("access")
    if "catalog" in changes and (not isinstance(changes["catalog"], list) or not all(isinstance(c, str) and c for c in changes["catalog"])):
        changes.pop("catalog")
    if "tasks" in changes and (type(changes["tasks"]) is not int or changes["tasks"] < 0):
        changes.pop("tasks")
    if "stage" in changes and (changes["stage"] not in data.get("stages", {}) or changes["stage"] == "onboarded"):
        changes.pop("stage")
    if not changes:
        return False
    old_note = item.get("note")
    item.update(changes)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    if "note" in changes and update.get("note_en"):
        i18n = ROOT / "configs" / "i18n" / "en.json"
        table = json.loads(i18n.read_text())
        target = table.get("strings", table) if isinstance(table.get("strings"), dict) else table
        target[changes["note"]] = update["note_en"]
        if old_note and not any(i.get("note") == old_note for i in data["items"]):
            target.pop(old_note, None)
        i18n.write_text(json.dumps(table, ensure_ascii=False, indent=1) + "\n")
    log.append(f"tracker {item['id']}: " + ", ".join(sorted(changes)))
    return True


def merge(branch: str, log: list) -> bool:
    if sh(["git", "rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip() != "main":
        log.append("merge skipped: main checkout is not on main")
        return False
    res = sh(["git", "merge", "--no-ff", "--no-edit", branch])
    if res.returncode:
        sh(["git", "merge", "--abort"])
        log.append(f"merge {branch} failed: {res.stdout[-300:]}")
        return False
    log.append(f"merged {branch}")
    return True


def validate_inventory_proposal(proposal: dict, *, worktree: Path | None = None) -> tuple[bool, str]:
    """Pre-merge validation so an invalid inventory proposal never merges an orphaned entry onto dev."""
    group_id = proposal.get("group")
    item = proposal.get("item")
    if not group_id or not isinstance(item, dict) or not item.get("id") or not item.get("catalog"):
        return False, "inventory proposal incomplete (needs group + item{id, catalog})"
    raw_cat = item["catalog"]
    if isinstance(raw_cat, str):
        cat_ids = [raw_cat]
    elif isinstance(raw_cat, list) and all(isinstance(c, str) and c for c in raw_cat):
        cat_ids = list(raw_cat)
    else:
        return False, f"inventory: catalog must be a non-empty string or list of strings, got {raw_cat!r}"
    if not cat_ids:
        return False, "inventory: catalog must not be empty"
    base_root = worktree or ROOT
    missing = [cid for cid in cat_ids if not (base_root / "configs" / "benchmarks" / "entries" / f"{cid}.json").is_file()]
    if missing:
        return False, f"inventory: catalog entry file missing for {missing}"
    inv = json.loads((ROOT / "configs" / "inventory.json").read_text(encoding="utf-8"))
    if not any(g.get("id") == group_id for g in inv.get("benchmarks", [])):
        valid = [g.get("id") for g in inv.get("benchmarks", [])]
        return False, f"inventory: unknown group {group_id!r} (valid: {valid})"
    if any(b.get("id") == item["id"] for g in inv.get("benchmarks", []) for b in g.get("items", [])):
        return False, f"inventory: {item['id']} already exists"
    return True, "ok"


def apply_inventory(proposal: dict, tracker_id: str | None, log: list, *, keep_tracker: bool = False) -> bool:
    """Apply a validated inventory line proposal + optionally remove onboarded item from tracker.json + update en.json."""
    ok, msg = validate_inventory_proposal(proposal)
    if not ok:
        log.append(msg)
        return False
    group_id = proposal["group"]
    item = dict(proposal["item"])
    cat_ids = [item["catalog"]] if isinstance(item["catalog"], str) else list(item["catalog"])
    missing = [cid for cid in cat_ids if not (ROOT / "configs" / "benchmarks" / "entries" / f"{cid}.json").is_file()]
    if not cat_ids or missing:
        log.append(f"inventory: catalog entry file missing on disk for {missing or item['catalog']}")
        return False
    item["catalog"] = cat_ids
    item.setdefault("status", "integrated")
    inv_path = ROOT / "configs" / "inventory.json"
    inv = json.loads(inv_path.read_text(encoding="utf-8"))
    group = next(g for g in inv["benchmarks"] if g.get("id") == group_id)
    group.setdefault("items", []).append(item)
    inv_path.write_text(json.dumps(inv, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if item.get("note") and proposal.get("note_en"):
        i18n = ROOT / "configs" / "i18n" / "en.json"
        table = json.loads(i18n.read_text(encoding="utf-8"))
        target = table.get("strings", table) if isinstance(table.get("strings"), dict) else table
        target[item["note"]] = proposal["note_en"]
        i18n.write_text(json.dumps(table, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if tracker_id and not keep_tracker:
        trk_path = ROOT / "configs" / "benchmarks" / "tracker.json"
        trk = json.loads(trk_path.read_text(encoding="utf-8"))
        before = len(trk["items"])
        trk["items"] = [i for i in trk["items"] if i.get("id") != tracker_id]
        if len(trk["items"]) < before:
            trk_path.write_text(json.dumps(trk, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log.append(f"inventory {group_id} += {item['id']}")
    return True


def harvest(args) -> None:
    """Collect finished workers: commit research notes, merge branches whose checks passed, apply tracker updates.

    Without --apply it only writes the plan (harvest.md); with --apply it changes dev (and never pushes).
    """
    wd = wave_dir(args.wave)
    base = json.loads((wd / "wave.json").read_text())["base"].split("@")[0]
    rows = []
    for f in sorted(wd.glob("*/status.json")):
        st = json.loads(f.read_text())
        if st["state"] not in FINAL or (st.get("harvested") and not args.again):
            continue
        folder, log, wt = f.parent, [], Path(st["worktree"])
        hb = handback(st, folder)
        action, applied_ok = "report only", True
        if st["kind"] == "research" and st["state"] == "done":
            research_rel = "docs/archive/research" if (wt / "docs" / "archive" / "research").exists() else "docs/research"
            notes = sorted((wt / research_rel).glob("*.md")) if (wt / research_rel).exists() else []
            if args.apply and notes and sh(["git", "status", "--porcelain", research_rel], cwd=wt).stdout.strip():
                sh(["git", "add", research_rel], cwd=wt)
                sh(["git", "commit", "-qm", f"Research: {st['benchmark']} (wave {args.wave}, {st['agent']} on {st['model']})"], cwd=wt)
            action = "merge research note + tracker"
            if args.apply:
                needs_merge = bool(commits(st["branch"], base) or commits(st["branch"], "main"))
                merged_ok = merge(st["branch"], log) if needs_merge else True
                applied_ok = merged_ok
                if merged_ok and hb and hb.get("tracker"):
                    apply_tracker(hb["tracker"], log)
        elif st["state"] == "done" and st["kind"] == "benchmark":
            action = "merge benchmark"
            ok = st.get("gate", {}).get("result") == "ok" and st.get("certify", {}).get("paid_record") in ("pass", "pass-with-skips")
            if args.apply and ok:
                if hb and hb.get("inventory"):
                    inv_ok, inv_msg = validate_inventory_proposal(hb["inventory"], worktree=wt)
                    if not inv_ok:
                        log.append("not merged: " + inv_msg)
                        applied_ok = False
                if applied_ok and merge(st["branch"], log):
                    partial = bool(hb and (hb.get("tracker") or {}).get("stage") == "onboarding")
                    if hb and hb.get("inventory"):
                        applied_ok = apply_inventory(hb["inventory"], st.get("benchmark"), log, keep_tracker=partial)
                    if hb and hb.get("tracker") and (partial or not hb.get("inventory")):
                        apply_tracker(hb["tracker"], log)
                elif applied_ok:
                    applied_ok = False
            elif not ok:
                log.append("not merged: gate or paid certify record missing")
                applied_ok = False
        elif st["state"] == "done" and st["kind"] == "shared-kind":
            action = "merge shared kind after tests"
            if args.apply:
                env = dict(os.environ, PYTHONPATH=str(wt / "src"))
                tests = sh([str(PY), "-m", "pytest", "-q", "-x"], cwd=wt, env=env, timeout=1800)
                if tests.returncode == 0:
                    applied_ok = merge(st["branch"], log)
                else:
                    log.append("not merged: tests failed: " + tests.stdout[-300:])
                    applied_ok = False
        else:  # blocked / failed: keep the branch, record why, apply a tracker note if the worker proposed one
            action = f"{st['state']}: {st.get('blocked_on')}"
            if args.apply and hb and hb.get("tracker") and st["kind"] in ("research", "benchmark"):
                apply_tracker(hb["tracker"], log)
        rows.append({"id": st["id"], "state": st["state"], "action": action, "log": log,
                     "help_needed": (hb or {}).get("help_needed", [])})
        if args.apply and applied_ok:
            write_status(args.wave, st["id"], harvested={"at": now(), "action": action, "log": log})
    if args.apply and sh(["git", "status", "--porcelain", "configs/benchmarks/tracker.json", "configs/inventory.json", "configs/i18n/en.json"]).stdout.strip():
        sync = sh([str(PY), "scripts/site/site_sync.py", "--data-only"], cwd=ROOT)
        if sync.returncode != 0:
            print("ERROR: site_sync --data-only failed after harvest; NOT committing broken metadata:\n" + sync.stdout[-800:], file=sys.stderr)
            raise SystemExit(1)
        tracked_files = ["configs/benchmarks/tracker.json", "configs/inventory.json", "configs/i18n/en.json"]
        sh(["git", "add", "--", *tracked_files])
        sh(["git", "commit", "-qm", f"Tracker & Inventory: apply wave {args.wave} hand-backs", "--", *tracked_files])
    md = [f"# Harvest · {args.wave} · {now()}", "", "| worker | state | action | result |", "|---|---|---|---|"]
    md += [f"| {r['id']} | {r['state']} | {r['action']} | {'; '.join(r['log']) or '—'} |" for r in rows]
    help_rows = [(r["id"], h) for r in rows for h in r["help_needed"]]
    if help_rows:
        md += ["", "## Help needed", ""] + [f"- **{i}**: {h}" for i, h in help_rows]
    out = wd / "harvest.md"
    out.write_text("\n".join(md) + "\n")
    (wd / "harvest.json").write_text(json.dumps({"at": now(), "applied": args.apply, "rows": rows}, ensure_ascii=False, indent=2) + "\n")
    print(out.read_text())


def review(args) -> None:
    """Send a finished worker back with maintainer feedback: appended to its prompt, it runs again on its branch."""
    folder = wave_dir(args.wave) / args.id
    try:
        is_file = len(args.feedback) < 255 and Path(args.feedback).is_file()
    except OSError:
        is_file = False
    feedback = Path(args.feedback).read_text() if is_file else args.feedback
    with open(folder / "prompt.md", "a") as f:
        f.write(f"\n## Maintainer review ({now()})\n\nYour previous hand-back was reviewed and NOT accepted. Your "
                f"earlier commits are on your branch; build on them. Fix every point below, then hand back again.\n\n"
                f"{feedback}\n")
    write_status(args.wave, args.id, state="queued", finished_at=None, exit_code=None, blocked_on=None,
                 harvested=None, continues=0, review={"at": now(), "feedback": feedback[:2000]})
    print(f"{args.id}: queued again with review feedback")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("prepare")
    a.add_argument("--wave", required=True)
    a.add_argument("--base", default="main")
    a.add_argument("--select", nargs="*", default=[])
    a.add_argument("--tier", choices=["T0", "T1", "T2", "T3", "S0"], help="auto-select ready benchmarks from this tier")
    a.add_argument("--limit", type=int, help="cap auto-selected benchmarks when --tier is set")
    a.add_argument("--allow-duplicate", action="store_true", help="allow preparing a benchmark active in another wave")
    a.add_argument("--kind-worker", nargs="*", default=[])
    a.add_argument("--research", nargs="*", default=[])
    a.add_argument("--custom-kind", nargs="*", default=[], metavar="NAME=BRIEF.json",
                   help="a shared-code worker with a hand-written brief (kind, unlocks, task, acceptance)")
    a.add_argument("--concurrency", type=int, default=3)
    a.add_argument("--agent", choices=list(SUPPORTED_AGENTS), default=DEFAULTS["agent"],
                   help="headless coding agent CLI to dispatch (codex, claude, cursor, antigravity)")
    a.add_argument("--worker-model", default=DEFAULTS["model"],
                   help="model the worker agent runs on (smoke / judge requests in the prompt stay on the daily model)")
    a.set_defaults(fn=prepare)
    m = sub.add_parser("set-model", help="move workers to another worker model (takes effect at their next session)")
    m.add_argument("--wave", required=True)
    m.add_argument("--only", nargs="+", required=True)
    m.add_argument("--model", required=True)
    m.set_defaults(fn=lambda a: [print(w, write_status(a.wave, w, model=a.model)["model"]) for w in a.only])
    r = sub.add_parser("run")
    r.add_argument("--wave", required=True)
    r.add_argument("--concurrency", type=int, default=3)
    r.add_argument("--limit-hours", type=float, default=4)
    r.add_argument("--only", nargs="*")
    r.add_argument("--max-continues", type=int, default=60)
    r.add_argument("--retry", action="store_true", help="run workers again even if they finished")
    r.set_defaults(fn=run)
    h = sub.add_parser("harvest", help="collect finished workers (plan only unless --apply)")
    h.add_argument("--wave", required=True)
    h.add_argument("--apply", action="store_true")
    h.add_argument("--again", action="store_true", help="also workers harvested before")
    h.set_defaults(fn=harvest)
    v = sub.add_parser("review", help="send a finished worker back with feedback (file path or text)")
    v.add_argument("--wave", required=True)
    v.add_argument("--id", required=True)
    v.add_argument("--feedback", required=True)
    v.set_defaults(fn=review)
    s = sub.add_parser("status")
    s.add_argument("--wave", required=True)
    s.set_defaults(fn=status)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
