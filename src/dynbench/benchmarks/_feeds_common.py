"""Shared constants, loaders, and pure helpers for DynBench WebUI JSON feeds."""
from __future__ import annotations

import importlib.util
import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def load_sibling(name: str):
    """Load a sibling module under ``dynbench.benchmarks`` in both package and file-path modes."""
    if __package__:
        return __import__(f"{__package__}.{name}", fromlist=[name])
    key = f"dynbench_benchmarks_{name}"
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


board = load_sibling("board")
ledgers = load_sibling("ledgers")


def _load_json_dict(path: Path | None) -> dict | None:
    """Read a JSON object from disk, returning ``None`` on missing or malformed files."""
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _build_entry_to_family(inv_groups: list[dict] | None) -> dict[str, str]:
    """Map every catalog entry id declared in inventory groups to its family id."""
    mapping: dict[str, str] = {}
    for group in inv_groups or []:
        for item in group.get("items") or []:
            fid = item.get("id")
            if not fid:
                continue
            for cid in item.get("catalog") or []:
                mapping[str(cid)] = str(fid)
    return mapping


def _clean_prose(text: str) -> str:
    """Enforce site prose punctuation: only commas, periods, colons, and middle dots · (no semicolons or parentheses)."""
    if not text:
        return text
    s = text.replace("；", "，").replace(";", ",")
    s = re.sub(r"（([^）]+)）", r" · \1", s)
    s = re.sub(r"\(([^)]+)\)", r" · \1", s)
    s = re.sub(r"\s*·\s*([，。,.：:])", r"\1", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s

_PUBLIC_MODEL_PREFIX = re.compile(
    r"^(?:vps-[a-z0-9]+-(?:web|cli|api)-|vps-[a-z0-9]+-|auto-(?=(?:gpt|claude|gemini|deepseek|o[134]|qwen|kimi|muse)\b)|gateway-|proxy-|openlux-)",
    re.I,
)

def _public_model_label(name: str | None) -> str:
    """Strip internal gateway/routing prefixes (e.g. ``vps-*-``, ``auto-``) from public model labels."""
    if not name:
        return ""
    val = str(name).strip()
    while True:
        cleaned = _PUBLIC_MODEL_PREFIX.sub("", val)
        if cleaned == val or not cleaned:
            return val
        val = cleaned

REPO_ROOT = Path(__file__).resolve().parents[3]

MANIFEST_SCHEMA = "dynbench-site-manifest/v1"

OVERVIEW_SCHEMA = "dynbench-site-overview/v1"

INDEX_SCHEMA = "dynbench-benchmarks-index/v1"

MATRIX_SCHEMA = "dynbench-matrix/v1"

LEADERBOARD_SCHEMA = "dynbench-leaderboard/v1"

PLAN_SCHEMA = "dynbench-plan/v1"

PIPELINE_SCHEMA = "dynbench-pipeline/v1"

DETAIL_SCHEMA_V3 = "dynbench-benchmark-detail/v3"

DETAIL_PROTOCOL_SCHEMA = "dynbench-benchmark-protocol/v1"

DETAIL_ENGINEERING_SCHEMA = "dynbench-benchmark-engineering/v1"

SOTA_SHOWCASE_SCHEMA = "dynbench-sota-fail-showcase/v1"

TASK_INDEX_SCHEMA = "dynbench-benchmark-tasks/v1"

PUBLIC_SOTA_SCHEMA = "dynbench-public-sota/v1"

FEEDS_VERSION = "3"

STAGE_ORDER = ("onboarded", "onboarding", "released", "paper", "found", "rejected")

TIER_ORDER = ("T0", "T1", "T2", "T3", "S0")

RUNG_ORDER = ("certified", "aligned", "runnable", "blocked", "researched")

RECIPE_SLOT_ORDER = ("data", "model", "harness", "container", "environment", "judge")

RUNG_LABELS: dict[str, dict[str, str]] = {
    "zh": {
        "certified": "已认证",
        "aligned": "已对齐",
        "runnable": "可运行",
        "blocked": "受阻",
        "researched": "已调研",
    },
    "en": {
        "certified": "Certified",
        "aligned": "Aligned",
        "runnable": "Runnable",
        "blocked": "Blocked",
        "researched": "Researched",
    },
}

BLOCKER_LABELS: dict[str, dict[str, str]] = {
    "zh": {"private": "闭源", "hardware": "硬件", "approval": "待审批"},
    "en": {"private": "Private", "hardware": "Hardware", "approval": "Pending"},
}

RECIPE_SLOT_LABELS: dict[str, dict[str, str]] = {
    "zh": {
        "data": "数据",
        "model": "模型",
        "harness": "Harness",
        "container": "容器底座",
        "environment": "任务环境",
        "judge": "评分器",
    },
    "en": {
        "data": "Data",
        "model": "Model",
        "harness": "Harness",
        "container": "Container Base",
        "environment": "Task Env",
        "judge": "Judge",
    },
}

SHOWCASE_RECIPE_IDS = ("beyond-aime", "kernelbench", "gaia2", "webarena-pro", "osworld")

DOCKER_TASK_KINDS = (
    "terminal",
    "swe-patch",
    "harbor",
    "featurebench",
    "livecve",
    "phibench",
    "repo-patch",
    "webarena",
)

WORKSPACE_TASK_KINDS = (
    "swe-patch",
    "harbor",
    "terminal",
    "featurebench",
    "livecve",
    "phibench",
    "repo-patch",
)

LIFECYCLE_STAGES = ("onboarded", "optimized", "evaluated", "audited", "archived", "sota_fail")

LIFECYCLE_OPTIONAL = frozenset({"optimized"})

LIFECYCLE_LABELS: dict[str, dict[str, str]] = {
    "zh": {
        "onboarded": "已接入",
        "optimized": "已优化",
        "evaluated": "已测试",
        "audited": "已核查",
        "archived": "已归档",
        "sota_fail": "已提交 SOTA-Fail",
    },
    "en": {
        "onboarded": "Onboarded",
        "optimized": "Optimized",
        "evaluated": "Evaluated",
        "audited": "0%-FN Audited",
        "archived": "Archived",
        "sota_fail": "SOTA-Fail",
    },
}

PUBLIC_SOTA_DIR = Path("results/sota")

PUBLIC_SOTA_STATES = ("active", "graduated", "disputed", "retired")  # candidate is never public (G4)

PUBLIC_SOTA_TASK_KEYS = frozenset({
    "canonical_key",
    "benchmark_id",
    "task_id",
    "revision_hash",
    "status",
    "activated_at",
    "graduated_at",
    "first_solver",
    "confirm_passes",
    "failure_category",
    "failure_mode",
    "errata_id",
    "area",
    "review_ref",
    "model_outcomes",
    "diagnosis",
    "upstream_row_url",
})

PUBLIC_SOTA_MODEL_OUTCOME_KEYS = frozenset({"model", "attempts", "passed", "scored", "truncated"})

PUBLIC_SHOWCASE_INPUT_KEYS = frozenset({"task_id", "failure_mode", "diagnosis", "upstream_row_url", "errata_id"})

PUBLIC_SHOWCASE_KEYS = frozenset({
    "key",
    "family_id",
    "catalog_id",
    "task_id",
    "revision_short",
    "status",
    "review_state",
    "area",
    "failure_mode",
    "diagnosis",
    "models",
    "audit",
    "license",
    "upstream",
    "excerpt",
    "console",
})

PUBLIC_SOTA_SOURCE_KEYS = ("state_schema", "panel_fingerprint", "panel_size", "min_attempts", "panel_models", "hf_bundle")

SOTA_TASK_SHARD_SIZE = 2000

ROUTE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

RESERVED_ROUTE_IDS = frozenset({"index", "_", "pipeline"})

_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")

_SHOWCASE_STATUS_ORDER = {"active": 0, "graduated": 1, "disputed": 2, "retired": 3}

def _blocker_obj(category: str, detail_zh: str, detail_en: str, lang: str) -> dict[str, str]:
    labels = BLOCKER_LABELS.get(lang, BLOCKER_LABELS["zh"])
    return {
        "category": category,
        "label": labels.get(category, category),
        "detail": detail_zh if lang == "zh" else detail_en,
    }

def _derive_onboarded_rung(
    bid: str,
    own_status: list[dict],
    raw_entries: list[dict],
    lang: str,
) -> tuple[str, dict[str, str] | None]:
    """Single-axis status ladder for onboarded benchmarks: certified -> aligned -> runnable -> blocked."""
    if any(e.get("state") == "certified" for e in own_status):
        return "certified", None
    if any(bool(e.get("aligned")) for e in own_status):
        return "aligned", None
    tested_total = sum(int(e.get("tasks_tested") or e.get("tested") or 0) for e in own_status)
    ms = _models_summary(own_status)
    if tested_total >= 1 or (ms and int(ms.get("tasks") or 0) >= 1):
        return "runnable", None

    # Onboarded in config & controls, but 0 live scored model rows -> honestly report hardware/modality block
    needs_audio = any("audio" in ((e.get("requires") or {}).get("model") or []) for e in raw_entries)
    needs_gpu = any(
        (((e.get("composition") or {}).get("grader") or {}).get("type") == "kernel-opt")
        or ("gpu" in (e.get("host_needs") or []))
        for e in raw_entries
    )
    is_desktop = any(e.get("task_kind") == "desktop" for e in raw_entries)
    if needs_audio:
        return "blocked", _blocker_obj(
            "hardware",
            "已接入并通过无模型对照，待配置支持音频输入的模型端点后实跑出分。",
            "Onboarded with controls passing, awaiting an audio-input model endpoint for live scoring.",
            lang,
        )
    if needs_gpu:
        return "blocked", _blocker_obj(
            "hardware",
            "已接入并通过无模型对照，需要 NVIDIA CUDA GPU 宿主机实测核函数加速比。",
            "Onboarded with controls passing, requires an NVIDIA CUDA GPU host for live kernel speedup scoring.",
            lang,
        )
    if is_desktop:
        return "blocked", _blocker_obj(
            "hardware",
            "已接入配置，需要对应桌面虚拟机或宿主机环境实跑出分。",
            "Onboarded in config, requires a matching desktop VM or host backend for live scoring.",
            lang,
        )
    return "blocked", _blocker_obj(
        "hardware",
        "已接入配置，尚无真实模型出分记录。",
        "Onboarded in config, no live scored model run recorded yet.",
        lang,
    )

def _derive_tracked_rung(raw: dict, lang: str) -> tuple[str, dict[str, str] | None]:
    """Single-axis status ladder for tracked (not yet onboarded) benchmarks: blocked vs researched."""
    stage = str(raw.get("stage") or "")
    access = str(raw.get("access") or "")
    kind = str(raw.get("kind") or "")
    blocker = str(raw.get("blocker") or "")
    note = _clip(raw.get("note") or "", 110)

    if stage == "rejected":
        return "blocked", _blocker_obj(
            "private",
            note or "已标记为不接入。",
            note or "Marked as out of scope / not onboarding.",
            lang,
        )
    if access == "private" or stage == "paper":
        return "blocked", _blocker_obj(
            "private",
            note or "闭源或真值未公开，仅作记录。",
            note or "Closed/private benchmark or withheld ground truth; tracked for reference only.",
            lang,
        )
    if blocker == "hardware" or kind in ("new:browsing", "new:agent-workspace"):
        return "blocked", _blocker_obj(
            "hardware",
            note or "受宿主机硬件、磁盘或沙箱隔离策略阻塞。",
            note or "Blocked by host hardware, disk footprint, or sandbox policy constraints.",
            lang,
        )
    if blocker == "approval" or (access == "gated" and _tier_of(raw, "T2") == "T0"):
        return "blocked", _blocker_obj(
            "approval",
            note or "已提交访问申请，等待作者人工审批。",
            note or "Access requested; awaiting manual author approval.",
            lang,
        )
    return "researched", None

def _build_run_cmd(entry_ids: list[str], raw_entries: list[dict]) -> str | None:
    if not entry_ids:
        return None
    primary_id = entry_ids[0]
    needs_judge = any(bool(e.get("roles") and "judge" in e["roles"]) or e.get("task_kind") == "judge-qa" for e in raw_entries)
    needs_harness = any(
        e.get("task_kind") in DOCKER_TASK_KINDS
        or (((e.get("composition") or {}).get("interaction") or {}).get("type") == "agent")
        for e in raw_entries
    )
    cmd = f"dynbench bench run --select {primary_id} --config models.toml --models <model>"
    if needs_judge:
        cmd += " --judge <judge>"
    if needs_harness:
        cmd += " --harness bundle.json"
    return cmd

def _build_recipe_slots(
    bid: str,
    hooks: list[dict],
    lang: str,
) -> list[dict]:
    """Fixed 6-slot execution recipe for one benchmark; unused slots stay explicitly empty."""
    slot_labels = RECIPE_SLOT_LABELS.get(lang, RECIPE_SLOT_LABELS["zh"])
    hooks_by_id = {h["id"]: h for h in hooks}
    slots: list[dict] = []
    for idx, slot_id in enumerate(RECIPE_SLOT_ORDER, start=1):
        layer = hooks_by_id.get(slot_id)
        matched: list[dict] = []
        injectable = False
        if layer:
            for a in layer.get("adapters") or []:
                if bid not in (a.get("benchmarks") or []):
                    continue
                aid = a["id"]
                if slot_id == "model" and aid != "model-protocols":
                    continue
                if slot_id == "harness" and aid == "external-harness-inject":
                    injectable = True
                    continue
                matched.append(
                    {
                        "id": aid,
                        "name": a["name"],
                        "contract": a["contract"],
                        "summary": a.get("summary") or "",
                    }
                )
            if slot_id == "harness" and not matched and injectable:
                ext = next((a for a in layer.get("adapters") or [] if a["id"] == "external-harness-inject"), None)
                if ext:
                    matched.append(
                        {
                            "id": ext["id"],
                            "name": ext["name"],
                            "contract": ext["contract"],
                            "summary": ext.get("summary") or "",
                        }
                    )
        lbl = slot_labels.get(slot_id, slot_id)
        slot: dict[str, Any] = {
            "id": slot_id,
            "slot": slot_id,
            "step": f"{idx:02d}",
            "title": lbl,
            "label": lbl,
            "hook_point": (layer or {}).get("hook_point") or "",
            "doc_slug": (layer or {}).get("doc_slug") or "arch/interfaces/",
            "active": len(matched) > 0,
            "adapters": matched,
        }
        if slot_id == "harness" and injectable:
            slot["injectable"] = True
        slots.append(slot)
    return slots

def _wilson_ci95(passed: int, total: int) -> list[float]:
    if total <= 0:
        return [0.0, 0.0]
    z = 1.959963984540054
    p = passed / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total)) / denom
    return [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)]

def _load_ops_config(root: Path | None, lang: str) -> dict:
    """Config-driven tier, rung, and area metadata from configs/benchmarks/ops_config.json."""
    base = root if root is not None else REPO_ROOT
    cfg_path = base / "configs/benchmarks/ops_config.json"
    raw = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    k = "zh" if lang == "zh" else "en"
    dk = "desc_zh" if lang == "zh" else "desc_en"
    tiers = [
        {"id": t["id"], "prominent": bool(t.get("prominent")), "label": t.get(k, t["id"]), "desc": t.get(dk, "")}
        for t in (raw.get("tiers") or [])
    ]
    rungs = [
        {"id": r["id"], "tone": r.get("tone", "gray"), "label": r.get(k, r["id"]), "desc": r.get(dk, "")}
        for r in (raw.get("rungs") or [])
    ]
    areas = [
        {"id": a["id"], "label": a.get(k, a["id"])}
        for a in (raw.get("areas") or [])
    ]
    return {"tiers": tiers, "rungs": rungs, "areas": areas}

def _rung_counts(items: list[dict], *, tier: str | None = None) -> dict[str, int]:
    subset = [it for it in items if tier is None or it.get("tier") == tier]
    counts = {r: sum(1 for it in subset if it.get("rung") == r) for r in RUNG_ORDER}
    counts["total"] = len(subset)
    return counts

def _tier_of(item: dict, default: str = "T2") -> str:
    t = item.get("tier")
    if t in TIER_ORDER:
        return t
    p = item.get("priority")
    return {1: "T1", 2: "T2", 3: "T3"}.get(p, default)

def _clip(text: str | None, limit: int = 140) -> str:
    value = (text or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"

def _primary_license_class(entries: list[dict]) -> str:
    if not entries:
        return "unknown"
    classes = [e.get("license_class") or "unknown" for e in entries]
    for pref in ("permissive", "project", "non-commercial", "none-declared", "unknown"):
        if pref in classes:
            return pref
    return classes[0]

def _models_summary(entries: list[dict]) -> dict | None:
    """Compact summary of tested models across a benchmark's entries: {count, passed, tasks} or None."""
    models: set[str] = set()
    passed = 0
    tasks = 0
    for entry in entries:
        for m in entry.get("tested_models") or []:
            name = m.get("model")
            if name:
                models.add(str(name))
            passed += int(m.get("passed") or 0)
            tasks += int(m.get("tasks") or 0)
    if not models:
        return None
    return {"count": len(models), "passed": passed, "tasks": tasks}

def _slug(page: Any) -> str:
    if isinstance(page, dict):
        return str(page.get("slug") or "")
    return str(page or "")

STAGE_E_TITLES: dict[str, dict[str, str]] = {
    "E1": {
        "zh": "快速筛题 dynbench sota screen",
        "en": "Fast screening with dynbench sota screen",
    },
    "E2": {
        "zh": "新旧流水线打通：bench run 接入 evaluate_panel、审核与归档",
        "en": "Unified pipeline: bench run wired into evaluate_panel, review, and collection build",
    },
    "E3": {
        "zh": "冻结强模型面板，每题多次独立尝试",
        "en": "Freeze frontier model panel with multiple independent attempts per task",
    },
    "E4": {
        "zh": "人工审核后发布首个 SOTA-Fail 快照",
        "en": "Publish first SOTA-Fail snapshot after maintainer review",
    },
    "E5": {
        "zh": "Evolving 机制：失败基线后出现两次独立成功即记为事件，协议修订不计入",
        "en": "Evolving track: record an event after two independent passes past a failed baseline, excluding protocol edits",
    },
}

def _stage_e_title(item_id: str, raw: str, lang: str) -> str:
    row = STAGE_E_TITLES.get(item_id)
    if row:
        return row["zh"] if lang == "zh" else row["en"]
    cleaned = raw.replace("；", "，").replace(";", ",").replace("（", " · ").replace("）", "")
    return cleaned

def _entry_family_id(entry: dict, entry_to_family: dict[str, str] | None = None) -> str:
    bid = str(entry.get("benchmark_id") or "")
    if entry_to_family and bid in entry_to_family:
        return entry_to_family[bid]
    return bid[:-len("-upstream")] if bid.endswith("-upstream") else bid

def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)

def _days_between(start: Any, end: Any) -> float | None:
    a, b = _parse_iso(start), _parse_iso(end)
    if a is None or b is None:
        return None
    return max(0.0, (b - a).total_seconds() / 86400.0)

def _earliest(values: Iterable[Any]) -> str | None:
    """The earliest parseable ISO timestamp among ``values`` (returned verbatim), or None."""
    best: tuple[datetime, str] | None = None
    for value in values:
        moment = _parse_iso(value)
        if moment is not None and (best is None or moment < best[0]):
            best = (moment, value)
    return best[1] if best else None

def _latest(values: Iterable[Any]) -> str | None:
    best: tuple[datetime, str] | None = None
    for value in values:
        moment = _parse_iso(value)
        if moment is not None and (best is None or moment > best[0]):
            best = (moment, value)
    return best[1] if best else None

def _fmt_speedup(value: float | None) -> str | None:
    return None if value is None else f"{value:g}×"

def _parse_speedup(sub: Any) -> float | None:
    if not isinstance(sub, str) or not sub.endswith("×"):
        return None
    try:
        return float(sub[:-1])
    except ValueError:
        return None

def load_public_sota(root: Path | None = None) -> dict:
    """The maintainer-committed public SOTA snapshot under ``results/sota/`` (G4).

    Returns ``{"published": False, ...}`` when ``results/sota/summary.json`` does not exist. Task rows must use
    only the whitelisted pointer keys; ``candidate`` rows are dropped (and counted) so they can never reach a
    public feed; ``first_solver`` is passed through :func:`_public_model_label` (G6). Raises ``ValueError`` on a
    malformed snapshot so a broken file never reaches the site.
    """
    base = Path(root if root is not None else REPO_ROOT) / PUBLIC_SOTA_DIR
    out: dict[str, Any] = {
        "schema": PUBLIC_SOTA_SCHEMA,
        "published": False,
        "generated_at": None,
        "source": None,
        "benchmarks": {},
        "tasks": {},
        "excluded_candidates": 0,
        "pending_candidates": 0,
        "pending_benchmarks": 0,
    }
    summary_path = base / "summary.json"
    if not summary_path.is_file():
        return out
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if not isinstance(summary, dict) or summary.get("schema") != PUBLIC_SOTA_SCHEMA:
        found = summary.get("schema") if isinstance(summary, dict) else None
        raise ValueError(f"{summary_path.name}: unsupported schema {found!r} (expected {PUBLIC_SOTA_SCHEMA!r})")
    hits = ledgers.find_payload_keys(summary)
    if hits:
        raise ValueError(f"results/sota/summary.json carries forbidden raw-payload keys {hits}")
    benchmarks = summary.get("benchmarks") if isinstance(summary.get("benchmarks"), dict) else {}
    tasks: dict[str, list[dict]] = {}
    excluded = 0
    tdir = base / "tasks"
    for path in sorted(tdir.glob("*.jsonl")) if tdir.is_dir() else []:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            row = json.loads(line)
            where = f"results/sota/tasks/{path.name}:{lineno}"
            if not isinstance(row, dict):
                raise ValueError(f"{where}: each line must be a JSON object")
            extra = sorted(set(row) - PUBLIC_SOTA_TASK_KEYS)
            if extra:
                raise ValueError(f"{where}: keys {extra} are not in the public pointer whitelist")
            row_payload_hits = ledgers.find_payload_keys(row)
            if row_payload_hits:
                raise ValueError(f"{where}: carries forbidden raw-payload keys {row_payload_hits}")
            status = row.get("status")
            if status == "candidate":
                excluded += 1
                continue
            if status not in PUBLIC_SOTA_STATES:
                raise ValueError(f"{where}: status {status!r} is not one of {list(PUBLIC_SOTA_STATES)}")
            clean = dict(row)
            clean["benchmark_id"] = str(row.get("benchmark_id") or path.stem)
            clean["first_solver"] = _public_model_label(row.get("first_solver")) or None
            raw_mo = row.get("model_outcomes")
            if raw_mo is not None:
                if not isinstance(raw_mo, list):
                    raise ValueError(f"{where}: model_outcomes must be a list")
                sanitized_mo: list[dict[str, Any]] = []
                for idx_m, item in enumerate(raw_mo):
                    if not isinstance(item, dict):
                        raise ValueError(f"{where}: model_outcomes[{idx_m}] must be an object")
                    extra_m = sorted(set(item) - PUBLIC_SOTA_MODEL_OUTCOME_KEYS)
                    if extra_m:
                        raise ValueError(f"{where}: model_outcomes[{idx_m}] has non-whitelisted keys {extra_m}")
                    mlabel = _public_model_label(item.get("model"))
                    if not mlabel:
                        continue
                    sanitized_mo.append({
                        "model": mlabel,
                        "attempts": max(0, int(item.get("attempts") or 0)),
                        "passed": max(0, int(item.get("passed") or 0)),
                        "scored": max(0, int(item.get("scored") or 0)),
                        "truncated": max(0, int(item.get("truncated") or 0)),
                    })
                clean["model_outcomes"] = sanitized_mo
            raw_diag = row.get("diagnosis")
            if raw_diag is not None:
                if not isinstance(raw_diag, dict) or set(raw_diag) - {"zh", "en"}:
                    raise ValueError(f"{where}: diagnosis must be a dict with only zh/en keys")
                for lk, lv in raw_diag.items():
                    if not isinstance(lv, str) or len(lv) > 400:
                        raise ValueError(f"{where}: diagnosis.{lk} must be a string <= 400 chars")
            tasks.setdefault(clean["benchmark_id"], []).append(clean)
    for rows in tasks.values():
        rows.sort(key=lambda r: (str(r.get("activated_at") or ""), str(r.get("task_id") or "")))
    source = summary.get("source") if isinstance(summary.get("source"), dict) else {}
    clean_source = {k: source.get(k) for k in PUBLIC_SOTA_SOURCE_KEYS}
    if isinstance(clean_source.get("panel_models"), list):
        clean_source["panel_models"] = [
            _public_model_label(m) for m in clean_source["panel_models"] if _public_model_label(m)
        ]
    pending_from_benches = sum(
        int((bm.get("audit") or {}).get("pending_candidates") or 0)
        for bm in benchmarks.values()
        if isinstance(bm, dict)
    )
    pending_benches_from_benches = sum(
        1
        for bm in benchmarks.values()
        if isinstance(bm, dict) and int((bm.get("audit") or {}).get("pending_candidates") or 0) > 0
    )
    pending_candidates = int(summary.get("pending_candidates")) if isinstance(summary.get("pending_candidates"), int) else pending_from_benches
    pending_benchmarks = int(summary.get("pending_benchmarks")) if isinstance(summary.get("pending_benchmarks"), int) else pending_benches_from_benches
    out.update(
        published=True,
        generated_at=summary.get("generated_at"),
        source=clean_source,
        benchmarks=benchmarks,
        tasks=tasks,
        excluded_candidates=excluded,
        pending_candidates=pending_candidates,
        pending_benchmarks=pending_benchmarks,
    )
    return out

def _sota_entry(sota: dict | None, catalog_id: str) -> dict:
    """Public snapshot slice of one catalog entry: ``{screening, audit, archive, tasks}``."""
    sota = sota or {}
    summary = (sota.get("benchmarks") or {}).get(catalog_id) or {}
    return {
        "screening": summary.get("screening") or {},
        "audit": summary.get("audit") or {},
        "archive": summary.get("archive") or {},
        "tasks": list((sota.get("tasks") or {}).get(catalog_id) or []),
    }

def _family_entry_ids(item: dict, entry_cells: dict[str, dict]) -> list[str]:
    """Catalog ids that count toward a family's lifecycle: integrated families only (tracker items reuse ids)."""
    if item.get("stage") != "onboarded":
        return []
    return [i for i in item.get("entry_ids") or [] if i in entry_cells]

def _sota_task_row(row: dict, *, now: str) -> dict:
    """Public ``SotaTaskRow`` (pointer fields only) with survival days relative to the build time."""
    graduated = row.get("graduated_at") if row.get("status") == "graduated" else None
    days = _days_between(row.get("activated_at"), graduated or now)
    return {
        "task_id": str(row.get("task_id") or ""),
        "catalog_id": str(row.get("benchmark_id") or ""),
        "revision_short": str(row.get("revision_hash") or "")[:12],
        "status": row.get("status"),
        "activated_at": row.get("activated_at"),
        "graduated_at": graduated,
        "survival_days": round(days, 1) if days is not None else 0.0,
        "first_solver": _public_model_label(row.get("first_solver")) or None,
        "confirm_passes": row.get("confirm_passes") if isinstance(row.get("confirm_passes"), int) else None,
        "failure_category": row.get("failure_category") or None,
    }

def _commit_ref(sha: Any, repo_url: str) -> dict | None:
    sha = str(sha or "")
    if not _COMMIT_SHA_RE.match(sha):
        return None  # e.g. "upstream-unfixed"
    return {"sha": sha, "short": sha[:7], "url": f"{repo_url.rstrip('/')}/commit/{sha}" if repo_url else None}

def _errata_row(rec: dict, repo_url: str) -> dict:
    row: dict[str, Any] = {
        "id": str(rec["id"]),
        "catalog_ids": [str(i) for i in rec.get("benchmark_ids") or []],
        "kind": ledgers.errata_kind(rec.get("defect_category")),
        "category": str(rec.get("defect_category") or ""),
        "severity": str(rec.get("severity") or ""),
        "fixed_at": rec.get("fixed_at"),
        "fix_commit": _commit_ref(rec.get("fix_commit_sha"), repo_url),
        "root_cause": str(rec.get("root_cause") or ""),
        "resolution": str(rec.get("resolution") or ""),
        "verification_evidence": str(rec.get("verification_evidence") or ""),
    }
    if rec.get("task_refs"):
        row["task_refs"] = [{"task_id": r["task_id"], "disposition": r["disposition"]} for r in rec["task_refs"]]
    return row

def _accel_row(rec: dict, repo_url: str) -> dict:
    return {
        "id": str(rec["id"]),
        "title": str(rec.get("title") or ""),
        "category": str(rec.get("optimization_category") or ""),
        "catalog_ids": [str(i) for i in rec.get("benchmark_ids") or []],
        "verified_at": rec.get("verified_at"),
        "speedup_x": ledgers.speedup_x(rec),
        "measured_speedup": str(rec.get("measured_speedup") or ""),
        "baseline_summary": str(rec.get("baseline_summary") or ""),
        "optimization_summary": str(rec.get("optimization_summary") or ""),
        "equivalence_proof": str(rec.get("equivalence_proof") or ""),
        "zero_leak_verified": rec.get("zero_leak_verified") is True,
        "commits": [c for c in (_commit_ref(s, repo_url) for s in rec.get("commit_shas") or []) if c],
    }

def _repo_url(root: Path | None = None) -> str:
    try:
        inv = json.loads((Path(root if root is not None else REPO_ROOT) / "configs/inventory.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(inv.get("repo") or "")

def validate_route_ids(items: Iterable[dict]) -> list[str]:
    """Problems with detail-page route ids: pattern, reserved words and duplicates (empty when fine)."""
    problems: list[str] = []
    seen: set[str] = set()
    for item in items:
        rid = str(item.get("id") or "")
        if not ROUTE_ID_RE.match(rid):
            problems.append(f"{rid!r} does not match {ROUTE_ID_RE.pattern}")
        if rid in RESERVED_ROUTE_IDS:
            problems.append(f"{rid!r} is a reserved route name ({', '.join(sorted(RESERVED_ROUTE_IDS))})")
        if rid in seen:
            problems.append(f"{rid!r} is listed twice")
        seen.add(rid)
    return problems

def _normalize_upstream(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None
    if val.startswith("http://") or val.startswith("https://"):
        return val
    if val.startswith("hf://datasets/"):
        return "https://huggingface.co/datasets/" + val[len("hf://datasets/"):].split()[0]
    if val.startswith("hf://"):
        return "https://huggingface.co/" + val[len("hf://"):].split()[0]
    first = val.split()[0]
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", first):
        return f"https://github.com/{first}"
    return None
