"""``dynbench bench certify``: the one definition of "this benchmark is added".

A benchmark is certified when every check below passes. Agents onboarding a benchmark run this and
report its JSON, instead of judging their own work:

* ``entry``      the benchmark has its own file ``configs/benchmarks/entries/<id>.json`` (schema, name);
* ``catalog``    the full catalog loads with it (kind plugin, capability declarations, judge template pin);
* ``files``      task file and source file exist; the source pins a revision and a license; the tasks hash and
                 count recorded in source.json match the file (when recorded);
* ``validate``   ``bench validate``: references never in the payload or the model input;
* ``controls``   ``bench controls`` on every task: the grader accepts the gold answer and rejects wrong ones
                 (judge-graded kinds need ``--judge``; without it the check is ``skipped``, not passed);
* ``upstream``   upstream benchmarks are tracked (an ``upstream`` block, or an entry in configs/sources.json);
* ``license``    the license is classified; non-commercial or undeclared licenses are reported as a note;
* ``smoke``      with ``--models``, a real run of ``--limit`` tasks: every row scored (passed true/false),
                 no truncation. Its pass rate is not a score.

Paid requests happen only in ``controls`` for judge kinds (6 judge calls) and in ``smoke`` (limit x models).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from . import runner
from .base import RunContext, get_kind
from .catalog import DEFAULT_CATALOG, ENTRY_SCHEMA, entries_dir, load_catalog, select

logger = logging.getLogger(__name__)


def _check(name: str, ok: bool | None, detail=None) -> dict:
    return {"check": name, "status": "skipped" if ok is None else "pass" if ok else "fail", "detail": detail}


RECORDS_DIR = Path("configs/benchmarks/certified")


def fingerprint(root: Path, benchmark_id: str, catalog_path: Path = DEFAULT_CATALOG, *,
                state_dir: Path | None = None,
                entries_folder: Path | None = None,
                entry: dict | None = None) -> dict:
    """sha256 of the files a certify vouches for: entry file, tasks, source. A record is current while these match."""
    from .board import pinned_tasks_sha256
    from ..core.data import resolve_tasks_path
    from ..core.io import file_digest
    if entries_folder is None:
        index_path = catalog_path if catalog_path.is_absolute() else root / catalog_path
        entries_folder = entries_dir(index_path, json.loads(index_path.read_text(encoding="utf-8")))
    entry_file = entries_folder / f"{benchmark_id}.json" if entries_folder else None
    if not entry_file or not entry_file.is_file():
        return {}
    if entry is None:
        entry = json.loads(entry_file.read_text(encoding="utf-8")).get("catalog", {})
    prints = {"entry": file_digest(entry_file)}
    if entry.get("tasks"):
        tpath = resolve_tasks_path(root, entry, state_dir=state_dir)
        if tpath.is_file():
            prints["tasks"] = file_digest(tpath)
        else:
            sha = pinned_tasks_sha256(root, entry)
            if sha:
                prints["tasks"] = sha
    if entry.get("source") and (root / entry["source"]).is_file():
        prints["source"] = file_digest(root / entry["source"])
    return prints


def certify(root: Path, ctx: RunContext, benchmark_id: str, *, catalog_path: Path = DEFAULT_CATALOG,
            endpoints=None, limit: int = 2, controls_limit: int | None = None, controls: bool = True,
            allow_unmaterialized: bool = False) -> dict:
    report = _certify(root, ctx, benchmark_id, catalog_path=catalog_path, endpoints=endpoints, limit=limit,
                      controls_limit=controls_limit, controls=controls, allow_unmaterialized=allow_unmaterialized)
    from datetime import datetime, timezone
    report["fingerprint"] = fingerprint(root, benchmark_id, catalog_path, state_dir=ctx.state_dir)
    report["run"] = {"certified_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "models": [e.config_id for e in endpoints or []], "limit": limit if endpoints else None,
                     "judge": ctx.judge.endpoint.config_id if ctx.judge else None, "controls_limit": controls_limit}
    return report


def _certify(root: Path, ctx: RunContext, benchmark_id: str, *, catalog_path: Path, endpoints, limit: int,
             controls_limit: int | None, controls: bool, allow_unmaterialized: bool) -> dict:
    from ..core.io import file_digest
    from ..discovery.service import source_rows
    from ..selection.screen import license_class
    checks = []
    index_path = catalog_path if catalog_path.is_absolute() else root / catalog_path
    index = json.loads(index_path.read_text(encoding="utf-8"))
    folder = entries_dir(index_path, index)
    entry_file = folder / f"{benchmark_id}.json" if folder else None
    if entry_file and entry_file.exists():
        body = json.loads(entry_file.read_text(encoding="utf-8"))
        ok = body.get("schema") == ENTRY_SCHEMA and body.get("catalog", {}).get("benchmark_id") == benchmark_id
        checks.append(_check("entry", ok, str(entry_file.relative_to(root)) if entry_file.is_relative_to(root) else str(entry_file)))
    else:
        checks.append(_check("entry", False, f"no configs/benchmarks/entries/{benchmark_id}.json"))
    try:
        catalog = load_catalog(root, catalog_path)
        entry = select(catalog, [benchmark_id])[0]
        checks.append(_check("catalog", True, {"task_kind": entry["task_kind"], "provenance": entry["provenance"]}))
    except (ValueError, KeyError, IndexError, OSError) as error:
        checks.append(_check("catalog", False, f"{type(error).__name__}: {error}"[:500]))
        return _verdict(benchmark_id, checks)
    kind = get_kind(entry["task_kind"])
    # Controls and smoke use the representative tasks the entry names (cheap to build, covering its shapes) when it
    # names some; otherwise the first tasks of the file.
    sampled_entry = {**entry, "only_tasks": entry["certify_tasks"]} if entry.get("certify_tasks") else entry
    from ..core.data import ensure_tasks, get_recipe, resolve_tasks_path
    tasks_path = None
    pending_recipe = None
    if entry.get("tasks"):
        tasks_path = resolve_tasks_path(root, entry, state_dir=ctx.state_dir)
        if allow_unmaterialized and not endpoints and not tasks_path.is_file():
            pending_recipe = get_recipe(root, entry)
        elif not tasks_path.is_file():
            try:
                tasks_path = ensure_tasks(root, ctx.state_dir, entry)
            except Exception as exc:
                logger.debug("ensure_tasks failed for %s during certify precheck: %s", benchmark_id, exc)
    # Every task, not the entry's default_limit (validate and controls take a per-benchmark limit).
    every = max(1, min(100000, sum(1 for line in tasks_path.read_text(encoding="utf-8").splitlines()
                                   if line.strip()))) if tasks_path and tasks_path.is_file() else None

    problems, source = [], {}
    if entry.get("tasks") and not pending_recipe and not (tasks_path and tasks_path.is_file()):
        problems.append(f"tasks file missing: {entry['tasks']}")
    if entry.get("source"):
        try:
            source = json.loads((root / entry["source"]).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            problems.append(f"source file unreadable: {error}")
    upstream = entry["provenance"] == "upstream"
    if upstream and entry.get("tasks"):
        if not entry.get("source"):
            problems.append("upstream benchmark without a source.json")
        elif not (source.get("revision") or entry.get("upstream_commit")):
            problems.append("source.json pins no revision")
        if source.get("tasks_sha256") and tasks_path and tasks_path.is_file() \
                and source["tasks_sha256"] != file_digest(tasks_path):
            problems.append("tasks file changed since source.json recorded its hash")
    if pending_recipe:
        from .board import pinned_tasks_sha256
        if pending_recipe["provider"] == "script":
            script = (root / pending_recipe["script"]).resolve()
            if not script.is_relative_to(root.resolve()) or not script.is_file():
                problems.append("pinned fetch script missing from checkout")
        task_pin = source.get("tasks_sha256")
        recipe_pin = pending_recipe.get("sha256") if pending_recipe["provider"] == "script" else None
        if not pinned_tasks_sha256(root, entry) or (task_pin and recipe_pin and task_pin != recipe_pin):
            problems.append("unmaterialized task slice has no matching sha256 pin")
    checks.append(_check("files", not problems, problems or ("recipe and pins checked" if pending_recipe else "ok")))

    desktop_missing_root = (
        kind.environment == "desktop-vm"
        and not kind.requirements(root, entry).get("task_root_present")
    )
    if pending_recipe:
        checks.append(_check("validate", None, "pinned on-demand data not materialized on this host"))
    elif desktop_missing_root:
        checks.append(_check("validate", None, "desktop: external task_root (${DYNBENCH_NATIVE}) not present on this host"))
    else:
        try:
            validated_tasks = runner.validate(root, catalog, [entry], every, state_dir=ctx.state_dir)["benchmarks"][0]["tasks"]
            comp = entry.get("composition") or {}
            grader = comp.get("grader") or {}
            g_kinds = (
                {p.get("type") for p in grader.get("of") or [] if isinstance(p, dict)}
                if grader.get("type") == "all"
                else {grader.get("type")}
            )
            episode_only = bool(g_kinds) and g_kinds <= {"calls", "env-state"}
            ext = (comp.get("answer") or {}).get("extract", "final-line") if entry["task_kind"] == "composed" and not episode_only else None
            inputs = comp.get("inputs") or {}
            prompt_blob = f"{inputs.get('system') or ''}\n{inputs.get('template') or ''}".lower()
            if ext == "final-line" and "final:" not in prompt_blob:
                checks.append(_check("validate", False, "answer.extract is 'final-line' but inputs.template/system never asks for 'FINAL:'"))
            elif ext == "boxed" and "boxed" not in prompt_blob:
                checks.append(_check("validate", False, "answer.extract is 'boxed' but inputs.template/system never asks for '\\boxed{}'"))
            else:
                checks.append(_check("validate", True, validated_tasks))
        except (ValueError, KeyError, OSError) as error:
            checks.append(_check("validate", False, f"{type(error).__name__}: {error}"[:500]))

    def _uses_judge(grader: dict | None) -> bool:
        if not isinstance(grader, dict):
            return False
        gtype = grader.get("type")
        if gtype in {"judge", "rubric-judge", "pairwise-judge"}:
            return True
        if gtype == "all":
            return any(_uses_judge(part) for part in grader.get("of") or [])
        return False

    needs_judge = (
        kind.environment == "model-judge"
        or "judge" in (entry.get("roles") or {})
        or _uses_judge((entry.get("composition") or {}).get("grader"))
    )
    if pending_recipe:
        checks.append(_check("controls", None, "pinned on-demand data not materialized on this host"))
    elif needs_judge and ctx.judge is None:
        checks.append(_check("controls", None, "judge-graded: pass --config and --judge to calibrate the judge"))
    elif desktop_missing_root:
        checks.append(_check("controls", None, "desktop: external task_root (${DYNBENCH_NATIVE}) not present on this host"))
    elif kind.environment == "desktop-vm" and not desktop_backend(root, entry):
        checks.append(_check("controls", None, "desktop: no desktop backend on this host (KVM, tart or a container "
                                                "image for this environment); run certify on one that has it"))
    elif not controls:
        checks.append(_check("controls", None, f"{kind.environment}: controls not run here; the committed certify record covers them"))
    else:
        try:
            # Judge calibration samples two tasks itself; rule and code kinds check every task.
            # Docker-task kinds (terminal, SWE) run an oracle per task, minutes each: --controls-limit samples them.
            sample = min(every, controls_limit) if every and controls_limit else every
            result = runner.controls(ctx, [sampled_entry], sample)["benchmarks"][0]
            failed = [f"{c.get('control')}:{c.get('task_id')}" for c in result["controls"] if not c["ok"]]
            if not result["controls"]:
                checks.append(_check("controls", False, "the task kind defines no controls"))
            else:
                checks.append(_check("controls", result["ok"], {"controls": len(result["controls"]), "failed": failed[:10],
                                                                **({"tasks_sampled": sample, "tasks": every}
                                                                   if sample != every else {}),
                                                                **({"certify_tasks": entry["certify_tasks"][:sample]}
                                                                   if entry.get("certify_tasks") else {})}))
        except Exception as error:  # a grader or image problem is a failed check, not a crash
            checks.append(_check("controls", False, f"{type(error).__name__}: {error}"[:500]))

    tracked = {row["benchmark_id"]: row for row, _ in source_rows(root / "configs" / "sources.json")}
    if upstream:
        from ..discovery.observers import default_observers
        valid_observers = set(default_observers()) | {"manifest"}
        row_info = tracked.get(benchmark_id)
        observer = (row_info or {}).get("observer")
        if not row_info:
            checks.append(_check("upstream", False, "not tracked: add an upstream block to the entry file"))
        elif observer and observer not in valid_observers:
            checks.append(_check("upstream", False, f"invalid observer {observer!r}; valid: {sorted(valid_observers)}"))
        else:
            checks.append(_check("upstream", True, row_info["location"]))
    else:
        checks.append(_check("upstream", None, f"provenance {entry['provenance']}: not tracked upstream"))
    license_ = (tracked.get(benchmark_id) or {}).get("license") or source.get("license") or (source.get("assets") or {}).get("license")
    klass = license_class(license_)
    raw_text_violation = False
    from ..core.resources import default_data_dir
    data_dir_resolved = default_data_dir(root, ctx.state_dir).resolve()
    in_ondemand_data_dir = bool(tasks_path and tasks_path.resolve().is_relative_to(data_dir_resolved))
    if upstream and klass in ("non-commercial", "none-declared") and tasks_path and tasks_path.is_file() \
            and not in_ondemand_data_dir:
        text_payload_keys = ("question", "prompt", "problem_statement", "instruction", "context", "passage")
        prose_ref_keys = ("solution", "rubrics", "exemplar")
        for line in tasks_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row_obj = json.loads(line)
            payload = row_obj.get("payload") or {}
            ref = row_obj.get("reference") or {}
            has_payload_text = any(isinstance(payload.get(k), str) and payload[k].strip() for k in text_payload_keys)
            has_messages = isinstance(payload.get("messages"), list) and any(
                isinstance(m, dict) and isinstance(m.get("content"), str) and m["content"].strip()
                for m in payload["messages"]
            )
            has_turns = isinstance(payload.get("turns"), list) and any(
                isinstance(t, str) and t.strip() for t in payload["turns"]
            )
            has_options = isinstance(payload.get("options"), list) and len(payload["options"]) > 0
            has_prose_ref = any(
                (isinstance(ref.get(k), str) and ref[k].strip())
                or (isinstance(ref.get(k), list) and len(ref[k]) > 0)
                for k in prose_ref_keys
            )
            # Short scalar grading keys (e.g. "70", "B", "\\frac{3}{4}") are factual; block long/multiline prose answers.
            ans = ref.get("answer")
            has_long_answer = (
                (isinstance(ans, str) and (len(ans.strip()) > 120 or "\n" in ans.strip()))
                or (isinstance(ans, list) and any(isinstance(x, str) and (len(x.strip()) > 120 or "\n" in x.strip()) for x in ans))
            )
            if has_payload_text or has_messages or has_turns or has_options or has_prose_ref or has_long_answer:
                raw_text_violation = True
                break
    license_ok = (klass != "unknown" or not upstream) and not raw_text_violation
    checks.append(_check("license", license_ok,
                         {"license": license_, "class": klass,
                          **({"error": "non-commercial / none-declared license cannot commit raw question text; ship ids and hashes only"}
                             if raw_text_violation else
                             {"note": "release may ship ids and hashes only"} if klass in ("non-commercial", "none-declared") else {})}))

    if endpoints:
        rows = runner.run(ctx, catalog, [sampled_entry], endpoints, limit=limit, log=lambda _: None)
        results = [r for m in rows["models"] for r in m["results"]]
        unscored = [f"{r['task_id']}:{r['status']}" for r in results if r.get("passed") is None]
        truncated = [r["task_id"] for r in results if r.get("output_truncated")]
        checks.append(_check("smoke", bool(results) and not unscored and not truncated,
                             {"rows": len(results), "passed": sum(r.get("passed") is True for r in results),
                              "unscored": unscored[:10], "truncated": truncated[:10],
                              "note": "a smoke run checks the protocol end to end; its pass rate is not a score"}))
    else:
        checks.append(_check("smoke", None, "pass --config and --models for a real run of --limit tasks"))
    report = _verdict(benchmark_id, checks)
    if pending_recipe:
        report["needs_data_pull"] = True
    return report


def desktop_backend(root: Path, entry: dict) -> str | None:
    """The desktop backend this host can run the entry's environment on, or None (platforms.choose_backend)."""
    from ..platforms.environments import EnvironmentError_, choose_backend, kvm_available
    config = json.loads((root / entry["desktop_config"]).read_text(encoding="utf-8"))
    try:
        backend = choose_backend(config["environments"][entry["environment"]])
    except EnvironmentError_:
        return None
    # An environment without a backend list names a VM runtime, which needs KVM.
    return None if backend == "vm" and not kvm_available() else backend


def _verdict(benchmark_id: str, checks: list[dict]) -> dict:
    failed = [c["check"] for c in checks if c["status"] == "fail"]
    skipped = [c["check"] for c in checks if c["status"] == "skipped"]
    status = "fail" if failed else "pass" if not skipped else "pass-with-skips"
    return {"schema": "dynbench-certify/v1", "benchmark_id": benchmark_id, "status": status,
            "failed": failed, "skipped": skipped, "checks": checks}
