"""Onboarding board: every benchmark's certify state, verification level, coverage and lifecycle stage.

Shared by ``scripts/site/site_sync.py`` (the published status page, built before the package is installed) and
``dynbench console`` (the live view), so both say the same thing. Standard library only, and loadable by file
path: site_sync imports it with ``importlib`` and passes its own ``load`` (which translates configs for the
English site). The certify rules mirror ``dynbench.benchmarks.certify.fingerprint`` and
``gate.record_problems``; tests/test_site.py checks both give the same answers.

Also parses the roadmap documents (``docs/roadmap/product_plan.md`` section 三, ``implementation_status.md``)
into stages and items for the console's plan view.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Callable

try:  # package import
    from .dispatch import dispatch_of
except ImportError:  # loaded by file path from scripts/site/site_sync.py
    import importlib.util as _util
    _spec = _util.spec_from_file_location("dynbench_dispatch", Path(__file__).with_name("dispatch.py"))
    _module = _util.module_from_spec(_spec)
    _spec.loader.exec_module(_module)
    dispatch_of = _module.dispatch_of

Loader = Callable[[str], Any]

RECORDS = Path("configs/benchmarks/certified")
REVIEWS = Path("configs/benchmarks/reviews")
COVERAGE = Path("results/coverage/summary.json")
TRACKER = Path("configs/benchmarks/tracker.json")
CATALOG = "configs/benchmarks/catalog.json"

# Verification levels, cumulative: each needs the one before it.
#   1 tested   - a current certify record: offline checks + controls + a 2-task smoke run
#   2 compared - a real multi-task model run on the certified files (results/coverage)
#   3 agent    - an agent reviewed tasks and grading (configs/benchmarks/reviews/<id>.json, by: agent)
#   4 human    - a maintainer reviewed them (same file, by: human)
LEVELS = {0: "未验证", 1: "测试通过", 2: "真实对比", 3: "agent 检查", 4: "人工检查"}
COVERAGE_LABELS = {"none": "未测试", "partial": "部分测试", "full": "完整测试"}
STATE_ORDER = ["failed", "stale", "incomplete", "none", "certified"]
LIFECYCLE_ORDER = ["found", "paper", "released", "onboarding", "onboarded", "certified"]

CJK = re.compile(r"[\u4e00-\u9fff]")


def json_loader(root: Path) -> Loader:
    """A plain ``load(path)`` relative to ``root`` (no translation)."""
    return lambda path: json.loads((Path(root) / path).read_text(encoding="utf-8"))


def translate(value, table: dict, seen: dict | None = None):
    """Every Chinese string under ``value`` replaced from ``table``; ``_comment`` fields are left alone.

    ``seen`` ({"used": set, "missing": set}) collects which strings were found, for the sync report.
    """
    if isinstance(value, dict):
        return {k: v if k == "_comment" else translate(v, table, seen) for k, v in value.items()}
    if isinstance(value, list):
        return [translate(v, table, seen) for v in value]
    if isinstance(value, str) and CJK.search(value):
        if value in table:
            if seen is not None:
                seen["used"].add(value)
            return table[value]
        if seen is not None:
            seen["missing"].add(value)
    return value


# --- Catalog -------------------------------------------------------------------------------------------------

def catalog_entries(root: Path, load: Loader) -> list[dict]:
    """Catalog entries: inline ones plus one file per benchmark under ``entries_dir``.

    Each returned entry carries ``_upstream`` (the tracked upstream block, or None) for the site's tables.
    """
    index = load(CATALOG)
    entries = [{**e, "_upstream": None} for e in index.get("benchmarks", [])]
    folder = Path(root) / "configs" / "benchmarks" / index["entries_dir"] if index.get("entries_dir") else None
    for path in sorted(folder.glob("*.json")) if folder and folder.is_dir() else []:
        body = json.loads(path.read_text(encoding="utf-8"))
        if body.get("unlisted_fixture") is True:
            continue
        entries.append({**body["catalog"], "_upstream": body.get("upstream")})
    return entries


def count_lines(root: Path, path: str) -> int:
    target = _resolve_tasks_file(Path(root), {"tasks": path})
    if target is None or not target.is_file():
        return 0
    with open(target, encoding="utf-8") as handle:
        return sum(1 for line in handle if line.strip())


def license_bucket(license_: str | None) -> str:
    """Mirror of dynbench.selection.screen.license_class (what a release may ship)."""
    if not license_:
        return "unknown"
    text = license_.lower()
    if "none declared" in text or text == "none-declared":
        return "none-declared"
    if text.startswith("dynbench"):
        return "project"
    if re.search(r"(^|-)nc(-|$)", text) or re.search(r"(^|-)nd(-|$)", text):
        return "non-commercial"
    if re.match(r"(mit|apache|bsd|cc-by(-sa)?-\d|cc0|odc-by|odbl|cdla-permissive|gpl|lgpl|mpl|isc|unlicense|zlib)", text):
        return "permissive"
    return "unknown"


def catalog_rows(root: Path, load: Loader, entries: list[dict], desktop: dict) -> list[dict]:
    rows = []
    for entry in entries:
        row = {key: entry.get(key) for key in ("benchmark_id", "task_kind", "provenance", "tags", "default_limit")}
        source = load(entry["source"]) if entry.get("source") else {}
        if entry["task_kind"] == "desktop":
            # Only the task count and target OS; the desktop config holds local paths. An entry may carry its own
            # config (desktop_config), as the runner reads it; the shared configs/platforms/desktop.json otherwise.
            config = load(entry["desktop_config"]) if entry.get("desktop_config") else desktop
            row["tasks"] = len(config["adapters"][entry["adapter"]]["tasks"])
            row["environment"] = entry.get("environment")
        else:
            row["tasks"] = count_lines(root, entry["tasks"])
            if not row["tasks"]:
                sel = source.get("selection") or {}
                for candidate in (
                    source.get("tasks_count"),
                    source.get("total_tasks"),
                    sel.get("rows"),
                    sel.get("tasks_count"),
                    source.get("rows"),
                    source.get("rows_kept"),
                ):
                    if isinstance(candidate, int) and candidate > 0:
                        row["tasks"] = candidate
                        break
        assets = source.get("assets", {})
        tracked = entry.get("_upstream") or {}
        row["license"] = source.get("license") or assets.get("license") or tracked.get("license")
        row["tracked"] = bool(tracked)
        row["added_by"] = "intake" if "intake" in (entry.get("tags") or []) else "script"
        loc = source.get("location") or tracked.get("location")
        ds = source.get("dataset")
        if loc and str(loc).startswith(("hf://", "http://", "https://")):
            row["upstream"] = str(loc)
        elif ds and not str(ds).startswith(("hf://", "http://", "https://")) and tracked.get("observer") == "hf-dataset":
            row["upstream"] = f"hf://datasets/{ds}"
        else:
            row["upstream"] = ds or source.get("repo") or entry.get("upstream_repo")
        row["revision"] = source.get("revision") or entry.get("revision")
        selection = source.get("selection", {})
        row["selection"] = selection.get("strategy")
        row["upstream_rows"] = selection.get("upstream_rows") or source.get("rows_total")
        rows.append(row)
    return rows


# --- Certify records against the files on this branch --------------------------------------------------------

_SHA_CACHE: dict[tuple[str, int, int], str] = {}


def file_sha256(path: Path) -> str:
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
        cached = _SHA_CACHE.get(key)
        if cached is not None:
            return cached
    except OSError:
        key = None
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    hex_val = digest.hexdigest()
    if key is not None:
        if len(_SHA_CACHE) > 2048:
            _SHA_CACHE.clear()
        _SHA_CACHE[key] = hex_val
    return hex_val


_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _resolve_tasks_file(root: Path, entry: dict, *, state_dir: Path | None = None) -> Path | None:
    """Resolve ``entry['tasks']`` mirroring ``core.data.resolve_tasks_path`` (works standalone too)."""
    raw = entry.get("tasks")
    if not raw or not isinstance(raw, str):
        return None
    try:
        from ..core.data import DataRecipeError, resolve_tasks_path
        return resolve_tasks_path(Path(root), entry, state_dir=state_dir)
    except ImportError:
        pass
    except (DataRecipeError, ValueError, OSError):
        return None
    rel = Path(raw)
    root_resolved = Path(root).resolve()
    default_local = (root_resolved / ".local").resolve()
    override = os.environ.get("DYNBENCH_DATA_DIR")
    if state_dir is not None and Path(state_dir).resolve() != default_local:
        data_resolved = (Path(state_dir).resolve() / "data" / "benchmarks").resolve()
    elif override:
        data_resolved = Path(override).expanduser().resolve()
    else:
        data_resolved = (root_resolved / "data" / "benchmarks").resolve()
    if rel.is_absolute():
        target = rel.resolve()
        allowed_roots = [root_resolved, data_resolved]
        if state_dir is not None:
            allowed_roots.append(Path(state_dir).resolve())
        if any(target.is_relative_to(base) and target != base for base in allowed_roots):
            return target
        return None
    parts = rel.parts
    if len(parts) >= 3 and parts[0] == "data" and parts[1] == "benchmarks":
        target = data_resolved.joinpath(*parts[2:]).resolve()
        if target.is_relative_to(data_resolved) and target != data_resolved:
            return target
        return None
    target = (root_resolved / rel).resolve()
    if target.is_relative_to(root_resolved):
        return target
    return None


def pinned_tasks_sha256(root: Path, entry: dict) -> str | None:
    """Digest of the materialized task rows, from source metadata or a script output pin."""
    source = {}
    if entry.get("source"):
        src_path = Path(root) / entry["source"]
        if src_path.is_file():
            try:
                source = json.loads(src_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
    if not isinstance(source, dict):
        return None
    recipe = entry.get("data_recipe") or source.get("data_recipe")
    if isinstance(recipe, dict) and recipe.get("script") and recipe.get("provider", "script") == "script":
        sha = recipe.get("sha256")
        if isinstance(sha, str) and _HEX64.fullmatch(sha):
            return sha
    sha = source.get("tasks_sha256")
    return sha if isinstance(sha, str) and _HEX64.fullmatch(sha) else None


def current_fingerprint(root: Path, load: Loader, entry: dict, *, state_dir: Path | None = None) -> dict:
    root = Path(root)
    index = load(CATALOG)
    path = root / "configs" / "benchmarks" / index["entries_dir"] / f"{entry['benchmark_id']}.json" \
        if index.get("entries_dir") else None
    if not path or not path.is_file():
        return {}
    prints = {"entry": file_sha256(path)}
    if entry.get("tasks"):
        tpath = _resolve_tasks_file(root, entry, state_dir=state_dir)
        if tpath is not None and tpath.is_file():
            prints["tasks"] = file_sha256(tpath)
        else:
            sha = pinned_tasks_sha256(root, entry)
            if sha:
                prints["tasks"] = sha
    if entry.get("source") and (root / entry["source"]).is_file():
        prints["source"] = file_sha256(root / entry["source"])
    return prints


def record_state(record: dict | None, benchmark_id: str, current: dict, environment: str) -> tuple[str, list[str]]:
    """(state, reasons): certified | stale | incomplete | failed | none. Same rules as the CI merge gate."""
    if record is None:
        return "none", ["no certify record"]
    checks = {c.get("check"): c.get("status") for c in record.get("checks") or []}
    if record.get("schema") != "dynbench-certify/v1" or record.get("benchmark_id") != benchmark_id:
        return "failed", ["record is not a certify report for this benchmark"]
    if record.get("status") == "fail":
        return "failed", [f"failed: {', '.join(record.get('failed') or [])}"]
    reasons = []
    if checks.get("smoke") != "pass":
        reasons.append(f"smoke {checks.get('smoke')}")
    if checks.get("controls") != "pass" and not (checks.get("controls") == "skipped" and environment == "desktop-vm"):
        reasons.append(f"controls {checks.get('controls')}")
    if reasons:
        return "incomplete", reasons
    if record.get("fingerprint") != current:
        changed = sorted(k for k in set(current) | set(record.get("fingerprint") or {})
                         if current.get(k) != (record.get("fingerprint") or {}).get(k))
        return "stale", [f"{', '.join(changed)} changed since certify"]
    return "certified", []


def review_for(root: Path, bid: str, current: dict) -> dict | None:
    """The latest review whose fingerprint matches the files, so an edit after review drops the level."""
    path = Path(root) / REVIEWS / f"{bid}.json"
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    current_reviews = [r for r in data.get("reviews", []) if r.get("fingerprint") == current and r.get("verdict") == "ok"]
    return max(current_reviews, key=lambda r: (r.get("by") == "human", r.get("at", "")), default=None)


AREAS = {"knowledge": ("science", "qa", "knowledge"), "math": ("math",), "code": ("code",), "reasoning": ("reasoning", "music"),
         "instruction": ("instruction",), "factual": ("judge",), "multimodal": ("image", "multimodal"),
         "swe": ("swe", "terminal"), "gui": ("desktop", "gui")}


def area_of(entry: dict) -> str:
    """A coarse area for grouping, from the entry's kind and tags."""
    kind, tags = entry["task_kind"], set(entry.get("tags") or [])
    by_kind = {"math": "math", "math-expr": "math", "code": "code", "code-numpy": "code", "mcq-image": "multimodal",
               "instruction-following": "instruction", "swe-patch": "swe", "terminal": "swe", "desktop": "gui",
               "livebench-reasoning": "reasoning", "judge-qa": "factual", "mcq": "knowledge"}
    for area, words in AREAS.items():
        if area in ("math", "reasoning") and tags & set(words):
            return area
    return by_kind.get(kind, "knowledge")


def alignment_for(root: Path, bid: str, current: dict) -> dict | None:
    """Official score alignment record under configs/benchmarks/aligned/<id>.json (dynbench-alignment/v1)."""
    path = Path(root) / "configs" / "benchmarks" / "aligned" / f"{bid}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if data.get("schema") != "dynbench-alignment/v1" or data.get("benchmark_id") != bid:
        return None
    if data.get("status") != "aligned":
        return None
    if not current or data.get("fingerprint") != current:
        return None
    return data


def benchmark_status(root: Path, load: Loader, entries: list[dict], catalog: list[dict]) -> list[dict]:
    root = Path(root)
    caps = load("configs/capabilities.json")["kinds"]
    rows = {r["benchmark_id"]: r for r in catalog}
    coverage = load(str(COVERAGE)).get("benchmarks", {}) if (root / COVERAGE).is_file() else {}
    out = []
    for entry in entries:
        bid = entry["benchmark_id"]
        path = root / RECORDS / f"{bid}.json"
        record = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        environment = (caps.get(entry["task_kind"]) or {}).get("environment", "")
        current = current_fingerprint(root, load, entry)
        state, reasons = record_state(record, bid, current, environment)
        checks = {c.get("check"): c for c in (record or {}).get("checks") or []}
        license_ = rows.get(bid, {}).get("license")
        run = (record or {}).get("run") or {}
        tasks = rows.get(bid, {}).get("tasks")
        cov = coverage.get(bid) or {}
        tested = min(cov.get("tasks_tested", 0), tasks or 0)
        cov_state = "none" if not tested else "full" if tasks and tested >= tasks else "partial"
        # The coverage summary already drops rows from older task files; desktop sets have no tasks file.
        compared = tested > 2
        review = review_for(root, bid, current)
        alignment = alignment_for(root, bid, current)
        level = 0
        if state == "certified":
            level = 1
            if compared:
                level = 2
                if review:
                    level = 4 if review.get("by") == "human" else 3
        out.append({"benchmark_id": bid, "task_kind": entry["task_kind"], "provenance": entry["provenance"],
                    "tasks": tasks, "state": state, "reasons": reasons, "area": area_of(entry),
                    "certified_at": run.get("certified_at"), "models": run.get("models") or [],
                    "judge": run.get("judge"), "license": license_, "license_class": license_bucket(license_),
                    "tracked": bool(entry.get("_upstream")) or entry["provenance"] != "upstream",
                    "smoke": (checks.get("smoke") or {}).get("detail"),
                    "aligned": bool(alignment), "alignment": alignment,
                    "level": level, "coverage": cov_state, "tasks_tested": tested,
                    "tested_models": cov.get("models", []), "stage": "onboarded"})
    return sorted(out, key=lambda r: (STATE_ORDER.index(r["state"]), r["benchmark_id"]))


def lifecycle(load: Loader, status_rows: list[dict]) -> dict:
    """Every benchmark we follow, by stage: onboarded catalog entries plus configs/benchmarks/tracker.json.

    Raises SystemExit on an invalid tracker, so a broken file never reaches the site.
    """
    tracker = load(str(TRACKER))
    stages = tracker["stages"]
    known = {r["benchmark_id"] for r in status_rows}
    problems = [f"tracker {i['id']}: stage {i['stage']!r} is not one of {sorted(stages)}"
                for i in tracker["items"] if i["stage"] not in stages or i["stage"] == "onboarded"]
    problems += [f"tracker {i['id']}: unknown catalog id {c}" for i in tracker["items"] for c in i.get("catalog", [])
                 if c not in known]
    ids = [i["id"] for i in tracker["items"]]
    problems += [f"tracker {i} listed twice" for i in sorted(set(ids)) if ids.count(i) > 1]
    # v2 dispatch fields: a kind is a registered one or new:<id> from new_kinds; access and priority from fixed sets.
    kinds = set(load("configs/capabilities.json")["kinds"])
    access, new_kinds = tracker.get("access", {}), tracker.get("new_kinds", {})
    problems += [f"tracker new_kinds.{k}: needs a label and a detail" for k, v in new_kinds.items()
                 if not isinstance(v, dict) or not v.get("label") or not v.get("detail")]
    for i in tracker["items"]:
        kind = i.get("kind")
        if kind and kind not in kinds and not (kind.startswith("new:") and kind[4:] in new_kinds):
            problems.append(f"tracker {i['id']}: kind {kind!r} is neither a registered kind nor new:<id> in new_kinds")
        if i.get("access") and i["access"] not in access:
            problems.append(f"tracker {i['id']}: access {i['access']!r} is not one of {sorted(access)}")
        if i.get("priority") not in (None, 1, 2, 3):
            problems.append(f"tracker {i['id']}: priority must be 1, 2 or 3")
        if i.get("tier") not in (None, "T0", "T1", "T2", "T3", "S0"):
            problems.append(f"tracker {i['id']}: tier must be T0, T1, T2 or T3")
    if problems:
        raise SystemExit("configs/benchmarks/tracker.json:\n  " + "\n  ".join(problems))
    items = [{**i, "upstream": i.get("upstream"), "dispatch": dispatch_of(i)} for i in tracker["items"]]
    counts = {s: sum(1 for i in items if i["stage"] == s) for s in stages}
    counts["onboarded"] = len(status_rows)
    return {"stages": stages, "items": items, "counts": counts, "access": access,
            "new_kinds": new_kinds, "tiers": tracker.get("tiers", {})}


def funnel(lc: dict, status_rows: list[dict]) -> list[dict]:
    """Lifecycle funnel found → paper → released → onboarding → onboarded → certified, each with its count.

    ``certified`` counts onboarded catalog entries with a current certify record; it is a subset of onboarded.
    """
    counts = dict(lc["counts"])
    counts["certified"] = sum(1 for r in status_rows if r["state"] == "certified")
    return [{"stage": s, "count": counts.get(s, 0)} for s in LIFECYCLE_ORDER]


# --- Roadmap documents ---------------------------------------------------------------------------------------

PLAN_MARKS = {"✅": "done", "🟢": "usable", "🟡": "partial", "⬜": "todo"}
_STAGE = re.compile(r"^###\s+阶段\s*([A-Z])\s*[：:]\s*(.+?)\s*$")
_ITEM_ID = re.compile(r"^\*{0,2}([A-Z]\d+[a-z]?)\b")


def _status_of(text: str) -> tuple[str, str]:
    """(status, note) from a status cell or the start of a bullet: the first marker wins; '不做' is skipped."""
    found = [(text.find(m), s) for m, s in PLAN_MARKS.items() if m in text]
    if found:
        status = min(found)[1]
    elif text.strip().startswith("不做"):
        status = "skipped"
    else:
        status = "unknown"
    note = text
    for mark in PLAN_MARKS:
        note = note.replace(mark, "")
    note = note.strip().lstrip("；;，, ").strip()
    if note.startswith(("（", "(")) and note.endswith(("）", ")")):
        note = note[1:-1].strip()
    return status, _clean(note)


def _clean(text: str) -> str:
    text = re.sub(r"(?<!!)\[([^\]]+)\]\([^)\s]+\)", r"\1", text)
    return re.sub(r"\*\*(.+?)\*\*", r"\1", text).strip()


def parse_plan(text: str) -> dict:
    """Section 三 of docs/roadmap/product_plan.md → {stages: [{id, title, items: [{id, title, status, note,
    acceptance}], counts}]}. Items are table rows (项 | 状态 | 验收) and top-level bullets that start with a marker."""
    section = re.search(r"^##\s+三、.*?$(.*?)(?=^##\s+[^#])", text, re.M | re.S)
    body = section.group(1) if section else ""
    stages: list[dict] = []
    current = None
    for line in body.splitlines():
        head = _STAGE.match(line)
        if head:
            current = {"id": head.group(1), "title": head.group(2), "items": []}
            stages.append(current)
            continue
        if current is None:
            continue
        if line.startswith("|") and not re.match(r"^\|\s*-", line):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) < 3 or cells[0] in ("项", "Item"):
                continue
            title = _clean(cells[0])
            status, note = _status_of(cells[1])
            found = _ITEM_ID.match(title)
            item_id = found.group(1) if found else f"{current['id']}{len(current['items']) + 1}"
            if found:
                title = title[len(item_id):].strip()
            current["items"].append({"id": item_id, "title": title, "status": status, "note": note,
                                     "acceptance": _clean(" | ".join(cells[2:]))})
            continue
        bullet = re.match(r"^- (✅|🟢|🟡|⬜)\s*(.+)$", line)
        if bullet:
            status = PLAN_MARKS[bullet.group(1)]
            title = _clean(bullet.group(2))
            found = _ITEM_ID.match(title)
            item_id = found.group(1) if found else f"{current['id']}{len(current['items']) + 1}"
            if found:
                title = title[len(item_id):].strip()
            current["items"].append({"id": item_id, "title": title, "status": status, "note": "", "acceptance": ""})
        elif current["items"] and re.match(r"^\s{2,}\S", line) and not current["items"][-1]["acceptance"]:
            # Continuation of a bullet item: the line holding 验收 is its acceptance, the rest extends the title.
            extra = _clean(line)
            if extra.startswith("验收"):
                current["items"][-1]["acceptance"] = re.sub(r"^验收[：:]\s*", "", extra)
    for stage in stages:
        stage["counts"] = {s: sum(1 for i in stage["items"] if i["status"] == s)
                           for s in ("done", "usable", "partial", "todo", "skipped", "unknown")}
    return {"stages": stages}


def checklist(text: str) -> dict:
    """``- [x]`` / ``- [ ]`` counts per H3 section of docs/roadmap/implementation_status.md."""
    sections: list[dict] = []
    group = ""
    for line in text.splitlines():
        if line.startswith("## "):
            group = line[3:].strip()
        elif line.startswith("### "):
            sections.append({"group": group, "title": line[4:].strip(), "done": 0, "todo": 0})
        elif sections and re.match(r"^\s*- \[[xX]\]", line):
            sections[-1]["done"] += 1
        elif sections and re.match(r"^\s*- \[ \]", line):
            sections[-1]["todo"] += 1
    return {"sections": sections, "done": sum(s["done"] for s in sections), "todo": sum(s["todo"] for s in sections)}
