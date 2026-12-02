"""Run a candidate through the intake stages and record every step in the registry."""
from __future__ import annotations

import json
import re
from pathlib import Path

from ..benchmarks import runner
from ..benchmarks.base import RunContext
from ..benchmarks.catalog import load_catalog
from ..core.io import file_digest, write_json
from . import agent
from .convert import benchmark_id_for, catalog_entry, convert
from .inspect import inspect as inspect_source
from .mapping import MappingError, check_mapping
from .registry import Registry

# judge-qa needs a judge prompt; intake reuses SimpleQA's pinned upstream template.
JUDGE_TEMPLATE = "benchmarks/simpleqa-upstream/grader_template.txt"


QUESTION_WORDS = re.compile(r"question|problem|prompt|query|instruction|input|stem|context|turns|task", re.I)
ANSWER_WORDS = re.compile(r"answer|label|target|gold|solution|output|correct|choice|expected|test|canonical|truth", re.I)
MIN_ROWS = 20


def screen_fields(inspection: dict) -> str | None:
    """A free check before spending an agent call: some file needs enough rows plus question- and answer-like fields."""
    readable = [f for f in inspection["files"] if "rows" in f]
    if not any(f["rows"] >= MIN_ROWS for f in readable):
        return f"fewer than {MIN_ROWS} rows in every data file"
    for f in readable:
        names = list(f["fields"])
        if f["rows"] >= MIN_ROWS and any(QUESTION_WORDS.search(n) for n in names) \
                and any(ANSWER_WORDS.search(n) for n in names):
            return None
    return "no file has both a question-like and an answer-like field (logs, traces or results, not tasks)"


def share_images(state_dir: Path) -> None:
    """Copy pinned images into the main state dir too, so `bench run` there finds them without a prepare."""
    from ..core.resources import default_state_dir
    main = default_state_dir() / "images"
    own = Path(state_dir) / "images"
    if main == own or not own.exists():
        return
    main.mkdir(parents=True, exist_ok=True)
    for path in own.iterdir():
        target = main / path.name
        if not target.exists():
            target.write_bytes(path.read_bytes())


def candidate_entry(root: Path, benchmark_id: str, out_dir: Path, kind: str) -> dict:
    entry = catalog_entry(benchmark_id, out_dir, root, kind)
    if kind == "judge-qa":
        entry.update(judge_template=JUDGE_TEMPLATE, judge_template_sha256=file_digest(root / JUDGE_TEMPLATE),
                     roles={"judge": {"protocol": "single-request text",
                                      "note": "SimpleQA's upstream grader template; a strong text model that is not the model under test"}})
    return entry


MAX_DROPPED_SHARE = 0.05
# math-expr golds come in free LaTeX (intervals, text, units); the normaliser rejecting a few in ten is a known
# limit of the grader, not a wrong mapping. Those tasks are dropped and listed; above this share the mapping fails.
MAX_DROPPED_SHARE_FREEFORM = 0.25
DROP_TOLERANT = {"math-expr"}


class EnvironmentProblem(RuntimeError):
    """The host, not the mapping, failed (an image cannot be built, Docker is down): never sent to the agent."""


def ensure_images(root: Path, state_dir: Path, kind_name: str) -> None:
    """Shared grader images the kind needs, found or built like ``env pull`` does."""
    from ..benchmarks import images
    from ..benchmarks.base import get_kind
    from ..core.resources import default_state_dir
    image = getattr(get_kind(kind_name), "image", None)
    if not image:
        return
    # An intake state dir is separate from the main one; reuse the main build lock instead of rebuilding.
    main_lock, own_lock = images.lock_path(default_state_dir()), images.lock_path(state_dir)
    if not own_lock.exists() and main_lock.exists() and main_lock != own_lock:
        own_lock.parent.mkdir(parents=True, exist_ok=True)
        own_lock.write_bytes(main_lock.read_bytes())
    try:
        images.resolve_image(image, root, state_dir)
    except ValueError:
        try:
            images.build_images(root, state_dir)
            images.resolve_image(image, root, state_dir)
        except Exception as error:
            raise EnvironmentProblem(f"grader image for {kind_name} unavailable: {error}") from None


def _gates(root: Path, state_dir: Path, entry: dict, out_dir: Path, count: int, judge=None) -> tuple[dict, dict | None]:
    ensure_images(root, state_dir, entry["task_kind"])
    catalog_path = out_dir / "catalog.candidate.json"
    write_json(catalog_path, {"schema": "dynbench-catalog/v2", "catalog_id": "intake-candidate", "benchmarks": [entry]})
    loaded = load_catalog(root, catalog_path)
    validation = runner.validate(root, loaded, loaded["benchmarks"], limit=count, state_dir=state_dir)["benchmarks"][0]
    if entry["task_kind"] == "judge-qa":
        if judge is None:
            return validation, None
        # Judge calibration (gold CORRECT, another task's gold INCORRECT, refusal NOT_ATTEMPTED): 6 judge calls.
        ctx = RunContext(root, state_dir, judge=judge, max_output_tokens=2048)
        return validation, runner.controls(ctx, loaded["benchmarks"], limit=count)["benchmarks"][0]
    return validation, runner.controls(RunContext(root, state_dir), loaded["benchmarks"], limit=count)["benchmarks"][0]


def checks(root: Path, state_dir: Path, entry: dict, out_dir: Path, judge=None) -> dict:
    """The gates a hand-added benchmark passes, on every converted task: catalog load, validate, controls.

    Tasks whose own controls fail (the grader cannot confirm the gold answer, e.g. an answer the
    normaliser does not accept) are dropped and listed, as the hand-written slice scripts do;
    above MAX_DROPPED_SHARE the mapping itself is rejected.
    """
    tasks_path = out_dir / "tasks.jsonl"
    lines = [line for line in tasks_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    # Tasks whose model input already contains the gold answer (e.g. a format example that equals it)
    # cannot be kept; a few are dropped like control failures, many mean the mapping is wrong.
    leaked = _leaking(root, state_dir, entry, out_dir, len(lines))
    if leaked and len(leaked) / len(lines) <= MAX_DROPPED_SHARE:
        lines = _drop(out_dir, lines, set(leaked), "dropped_answer_in_prompt")
    elif leaked:
        raise MappingError(f"{len(leaked)} of {len(lines)} tasks show the gold answer in the model input: {leaked[:3]}")
    validation, controls = _gates(root, state_dir, entry, out_dir, len(lines), judge)
    if controls is None:
        return {"ok": True, "validate": validation, "dropped": leaked,
                "controls": {"skipped": "no judge model given (intake run --judge); run bench controls --judge before integrating"}}
    if entry["task_kind"] == "judge-qa":
        # A judge that cannot tell gold from a wrong answer makes the benchmark unusable, whatever the mapping.
        return {"ok": controls["ok"], "validate": validation, "controls": controls, "dropped": leaked}
    if entry["task_kind"] in ("code", "code-numpy"):
        # Oracle: each task's reference solution must pass its own hidden tests in the grader container.
        controls = {**controls, "controls": controls["controls"] + oracle(root, state_dir, entry, out_dir, len(lines))}
        controls["ok"] = all(c["ok"] for c in controls["controls"])
    bad = sorted({c["task_id"] for c in controls["controls"] if not c["ok"] and c.get("task_id")})
    limit = MAX_DROPPED_SHARE if entry["task_kind"] not in DROP_TOLERANT else MAX_DROPPED_SHARE_FREEFORM
    if controls["ok"] or not bad or len(bad) / len(lines) > limit:
        return {"ok": controls["ok"], "validate": validation, "controls": controls, "dropped": leaked}
    kept = _drop(out_dir, lines, set(bad), "dropped_by_controls")
    validation, controls = _gates(root, state_dir, entry, out_dir, len(kept))
    if entry["task_kind"] in ("code", "code-numpy"):
        controls = {**controls, "controls": controls["controls"] + oracle(root, state_dir, entry, out_dir, len(kept))}
        controls["ok"] = all(c["ok"] for c in controls["controls"])
    return {"ok": controls["ok"], "validate": validation, "controls": controls, "dropped": leaked + bad}


def oracle(root: Path, state_dir: Path, entry: dict, out_dir: Path, count: int) -> list[dict]:
    from ..benchmarks.base import get_kind, run_id, sha
    kind = get_kind(entry["task_kind"])
    local = {**entry, "tasks": str(out_dir / "tasks.jsonl"), "source": str(out_dir / "source.json")}
    ctx = RunContext(root, state_dir)
    rows = []
    for record in kind.load(root, local, count, state_dir=state_dir):
        solution = record.reference["canonical_solution"]
        # HumanEval style stores the body only; MBPP style a whole function.
        code = solution if f"def {record.task.payload['entry_point']}" in solution else record.task.payload["prompt"] + solution
        graded = kind.grade_submission(ctx, record, code, run_id("oracle", ctx.stamp, entry["benchmark_id"], record.task.task_id))
        rows.append({"control": "reference_solution", "task_id": record.task.task_id, "expected_pass": True,
                     "observed_pass": graded["passed"], "submission_sha256": sha(code), "ok": graded["passed"] is True})
    return rows


def _leaking(root: Path, state_dir: Path, entry: dict, out_dir: Path, count: int) -> list[str]:
    from ..benchmarks.base import get_kind
    kind = get_kind(entry["task_kind"])
    records = kind.load(root, {**entry, "tasks": str(out_dir / "tasks.jsonl"), "source": str(out_dir / "source.json")},
                        count, state_dir=state_dir)
    spec = kind.task_spec(2048)
    return [r.task.task_id for r in records if kind.leaks(r, spec.render(kind.task_input(r)))]


def _drop(out_dir: Path, lines: list[str], ids: set, reason: str) -> list[str]:
    tasks_path = out_dir / "tasks.jsonl"
    kept = [line for line in lines if json.loads(line)["task_id"] not in ids]
    tasks_path.write_text("".join(line + "\n" for line in kept), encoding="utf-8")
    source = json.loads((out_dir / "source.json").read_text(encoding="utf-8"))
    source.update(tasks_sha256=file_digest(tasks_path), task_count=len(kept), **{reason: sorted(ids)})
    (out_dir / "source.json").write_text(json.dumps(source, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                                         encoding="utf-8")
    return kept


def run(root: Path, state_dir: Path, cid: str, *, adapter=None, rows: int = 100, retries: int = 1,
        mapping: dict | None = None, until: str = "staged", judge=None) -> dict:
    """Advance one candidate as far as it can go (inspect -> map -> convert -> check -> stage)."""
    registry = Registry(state_dir)
    record = registry.get(cid)
    store = registry.root / "files"
    work = registry.root / "work" / cid

    if record["status"] == "registered" or "inspection" not in record["artifacts"]:
        try:
            inspection = inspect_source(record["location"], store)
        except Exception as error:
            return registry.update(record, "needs_review", note=f"inspect failed: {type(error).__name__}: {error}")
        write_json(work / "inspection.json", inspection)
        record = registry.update(record, "inspected", inspection=str(work / "inspection.json"),
                                 note=f"revision {inspection['revision'][:12]}, files "
                                      + ", ".join(f"{f['name']}({f.get('rows', 'error')})" for f in inspection["files"]))
    inspection = json.loads(Path(record["artifacts"]["inspection"]).read_text(encoding="utf-8"))
    if until == "inspected":
        return record
    if mapping is None:
        reason = screen_fields(inspection)
        if reason:
            return registry.update(record, "needs_review", note=f"pre-check (no agent call): {reason}")

    calls, feedback = [], None
    for attempt in range(retries + 1):
        if mapping is None:
            if adapter is None:
                return registry.update(record, "needs_review", note="no mapping and no agent model configured")
            try:
                proposed, call = agent.draft(adapter, record, inspection, rows, feedback)
            except agent.DraftError as error:
                calls.append({**error.call, "error": str(error)[:500]})
                feedback = str(error)
                continue
            except Exception as error:  # transport / provider errors
                calls.append({"error": f"{type(error).__name__}: {error}"[:300]})
                feedback = f"the request failed ({type(error).__name__}); reply with the JSON mapping only"
                continue
            calls.append(call)
        else:
            proposed = mapping
        if "unsupported" in proposed:
            write_json(work / "agent_calls.json", calls)
            return registry.update(record, "needs_review", agent_calls=str(work / "agent_calls.json"),
                                   note=f"agent: unsupported ({str(proposed['unsupported'])[:200]})")
        try:
            checked = check_mapping(proposed, inspection)
            out_dir = work / "benchmark"
            # Images go where the run looks for them (<state>/images): this state dir and the main one.
            converted = convert(record, inspection, checked, store, out_dir, images_dir=state_dir / "images")
            if checked["task_kind"] == "mcq-image":
                share_images(state_dir)
            entry = candidate_entry(root, converted["benchmark_id"], out_dir, checked["task_kind"])
            gate = checks(root, state_dir, entry, out_dir, judge)
            if not gate["ok"]:
                failed = [{k: c.get(k) for k in ("control", "task_id", "expected_verdict", "observed_verdict",
                                                 "expected_pass", "observed_pass")}
                          for c in gate["controls"]["controls"] if not c["ok"]][:3]
                if checked["task_kind"] == "judge-qa":
                    raise EnvironmentProblem(f"judge calibration failed: {failed}")
                raise MappingError(f"grader controls failed on the converted tasks: {failed}")
        except EnvironmentProblem as error:
            write_json(work / "agent_calls.json", calls)
            return registry.update(record, "needs_review", agent_calls=str(work / "agent_calls.json"),
                                   note=f"environment, not the mapping: {error}"[:500])
        except (MappingError, ValueError, KeyError) as error:
            feedback = f"{type(error).__name__}: {error}"
            if mapping is not None:
                break
            continue
        write_json(work / "mapping.json", checked)
        write_json(work / "agent_calls.json", calls)
        write_json(work / "checks.json", gate)
        write_json(work / "catalog_entry.json", entry)
        record = registry.update(record, "checked", mapping=str(work / "mapping.json"),
                                 agent_calls=str(work / "agent_calls.json"), checks=str(work / "checks.json"),
                                 benchmark_dir=str(out_dir), catalog_entry=str(work / "catalog_entry.json"),
                                 note=f"{checked['task_kind']}: {converted['tasks'] - len(gate['dropped'])} tasks, "
                                      f"{converted['skipped']} rows unmappable, {len(gate['dropped'])} dropped by controls, "
                                      f"validate ok, controls "
                                      + ("skipped (no judge)" if "skipped" in gate["controls"] else "ok")
                                      + (f", after {attempt + 1} agent attempts" if mapping is None else ""))
        return registry.update(record, "staged", note="staged; adding to the catalog is a maintainer step "
                                                      "(dynbench intake integrate)")
    write_json(work / "agent_calls.json", calls)
    return registry.update(record, "needs_review", agent_calls=str(work / "agent_calls.json"),
                           note=f"mapping rejected after {len(calls) or 1} attempt(s): {feedback}")


def integrate(root: Path, state_dir: Path, cid: str, *, catalog: Path | None = None) -> dict:
    """Maintainer step: copy a staged benchmark into benchmarks/<id>/ and write configs/benchmarks/entries/<id>.json.

    Only new files are written (one benchmark folder, one entry file holding the catalog entry and the tracked
    upstream), so integrations done in parallel branches never touch the same file.
    """
    from ..benchmarks.catalog import ENTRY_SCHEMA, entries_dir
    registry = Registry(state_dir)
    record = registry.get(cid)
    if record["status"] != "staged":
        raise ValueError(f"{cid} is {record['status']}, not staged")
    entry = json.loads(Path(record["artifacts"]["catalog_entry"]).read_text(encoding="utf-8"))
    bid = entry["benchmark_id"]
    index_path = catalog or root / "configs" / "benchmarks" / "catalog.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    folder = entries_dir(index_path, index)
    if folder is None:
        raise ValueError(f"{index_path} has no entries_dir; run scripts/data/split_catalog.py first")
    if any(e["benchmark_id"] == bid for e in load_catalog(root, index_path)["benchmarks"]):
        raise ValueError(f"{bid} is already in the catalog")
    target, entry_file = root / "benchmarks" / bid, folder / f"{bid}.json"
    if target.exists() or entry_file.exists():
        raise ValueError(f"{target} or {entry_file} already exists")
    source_dir = Path(record["artifacts"]["benchmark_dir"])
    target.mkdir(parents=True)
    for name in ("tasks.jsonl", "source.json"):
        (target / name).write_bytes((source_dir / name).read_bytes())
    entry = {**entry, "source": f"benchmarks/{bid}/source.json", "tasks": f"benchmarks/{bid}/tasks.jsonl"}
    location = record["location"]
    observer = "hf-dataset" if location.startswith("hf://") else "git-remote" if location.startswith("git+") else "https-file"
    license_ = json.loads((target / "source.json").read_text(encoding="utf-8")).get("license", "unknown")
    # Family: one id per upstream project (lab/name -> lab-name), so dedup and quotas group re-uploads together.
    family = re.sub(r"[^a-z0-9_.-]+", "-", record["identifier"].lower()).strip("-.")[:100] or bid
    upstream = {"family": family, "location": location, "observer": observer,
                "adapter": "pinned-slice", "license": license_}
    folder.mkdir(parents=True, exist_ok=True)
    entry_file.write_text(json.dumps({"schema": ENTRY_SCHEMA, "catalog": entry, "upstream": upstream},
                                     indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        load_catalog(root, index_path)  # the real catalog must still load
    except Exception:
        entry_file.unlink()
        import shutil
        shutil.rmtree(target)
        raise
    return registry.update(record, "integrated", note=f"added as {entry_file.relative_to(root)} and benchmarks/{bid}/")


__all__ = ["run", "integrate", "benchmark_id_for"]
