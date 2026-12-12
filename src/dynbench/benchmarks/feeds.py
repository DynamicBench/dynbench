"""Split, scale-ready JSON feed builders shared by ``scripts/site/site_sync.py`` and ``dynbench console``.

Standard library only and loadable by file path (``site_sync.py`` runs before the package is installed).
Every feed carries an explicit ``schema`` tag so static files under ``site/public/data/`` and live endpoints
served by ``dynbench console`` stay identical in shape.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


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

try:  # package import
    from . import board
    from . import ledgers
except ImportError:  # loaded by file path from scripts/site/site_sync.py
    import importlib.util as _util
    from pathlib import Path as _Path

    def _load_sibling(name: str):
        _spec = _util.spec_from_file_location(f"dynbench_{name}", _Path(__file__).with_name(f"{name}.py"))
        _module = _util.module_from_spec(_spec)
        _spec.loader.exec_module(_module)
        return _module

    board = _load_sibling("board")
    ledgers = _load_sibling("ledgers")

REPO_ROOT = Path(__file__).resolve().parents[3]

MANIFEST_SCHEMA = "dynbench-site-manifest/v1"
OVERVIEW_SCHEMA = "dynbench-site-overview/v1"
INDEX_SCHEMA = "dynbench-benchmarks-index/v1"
DETAIL_SCHEMA = "dynbench-benchmark-detail/v1"
MATRIX_SCHEMA = "dynbench-matrix/v1"
LEADERBOARD_SCHEMA = "dynbench-leaderboard/v1"
PLAN_SCHEMA = "dynbench-plan/v1"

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

SHOWCASE_RECIPE_IDS = ("supergpqa", "kernelbench", "gaia2", "webarena-pro", "osworld")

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


def _summarize_collection_issues(issues: list[dict], lang: str) -> dict:
    """Compute per-issue status counts, user/org solved registries, and source selection distribution."""
    org_totals: dict[str, dict[str, Any]] = {}
    user_totals: dict[str, dict[str, Any]] = {}
    by_area: dict[str, int] = {}
    by_benchmark: dict[str, dict[str, Any]] = {}
    status_totals = {"unsolved": 0, "submitted": 0, "disputed": 0, "verified": 0}
    enriched_issues: list[dict] = []

    for issue in issues:
        tasks = issue.get("tasks") or []
        icounts = {"unsolved": 0, "submitted": 0, "disputed": 0, "verified": 0}
        i_org: dict[str, int] = {}
        i_user: dict[str, int] = {}
        i_bench: dict[str, int] = {}
        i_area: dict[str, int] = {}
        for t in tasks:
            st = str(t.get("status") or "unsolved")
            if st not in icounts:
                st = "unsolved"
            icounts[st] += 1
            status_totals[st] += 1
            area = str(t.get("area") or "knowledge")
            src = str(t.get("source_benchmark") or "unknown")
            by_area[area] = by_area.get(area, 0) + 1
            i_area[area] = i_area.get(area, 0) + 1
            i_bench[src] = i_bench.get(src, 0) + 1
            b_rec = by_benchmark.setdefault(src, {"benchmark": src, "area": area, "tasks": 0, "verified": 0})
            b_rec["tasks"] += 1
            if st == "verified":
                b_rec["verified"] += 1
                subs = t.get("submissions") or []
                winner = next((s for s in reversed(subs) if s.get("status") == "verified"), subs[-1] if subs else None)
                if winner:
                    org = str(winner.get("org") or "Community")
                    usr = str(winner.get("submitter") or "anonymous")
                    model = str(winner.get("model") or "")
                    i_org[org] = i_org.get(org, 0) + 1
                    i_user[usr] = i_user.get(usr, 0) + 1
                    o = org_totals.setdefault(org, {"org": org, "solved": 0, "issues": {}, "models": set()})
                    o["solved"] += 1
                    o["issues"][issue["issue_id"]] = o["issues"].get(issue["issue_id"], 0) + 1
                    if model:
                        o["models"].add(model)
                    u = user_totals.setdefault(usr, {"submitter": usr, "org": org, "solved": 0, "issues": {}})
                    u["solved"] += 1
                    u["issues"][issue["issue_id"]] = u["issues"].get(issue["issue_id"], 0) + 1
        enriched_issues.append(
            {
                "issue_id": issue["issue_id"],
                "label": issue.get("label_zh" if lang == "zh" else "label_en") or issue["issue_id"],
                "cadence": issue.get("cadence", "weekly"),
                "published_at": issue.get("published_at"),
                "protocol_version": issue.get("protocol_version", "frozen-panel/v1"),
                "total_tasks": len(tasks),
                "status_counts": icounts,
                "by_area": i_area,
                "by_benchmark": i_bench,
                "tasks": [
                    {
                        "task_id": t["task_id"],
                        "source_benchmark": t.get("source_benchmark"),
                        "area": t.get("area"),
                        "title": t.get("title_zh" if lang == "zh" else "title_en") or t["task_id"],
                        "status": t.get("status", "unsolved"),
                        "submissions": t.get("submissions") or [],
                        "verifications": t.get("verifications") or [],
                    }
                    for t in tasks
                ],
            }
        )

    by_org_list = sorted(
        [
            {"org": v["org"], "solved": v["solved"], "issues": v["issues"], "models": sorted(v["models"])}
            for v in org_totals.values()
        ],
        key=lambda x: (-x["solved"], x["org"]),
    )
    by_user_list = sorted(user_totals.values(), key=lambda x: (-x["solved"], x["submitter"]))
    bench_list = sorted(by_benchmark.values(), key=lambda x: (-x["tasks"], x["benchmark"]))
    area_list = sorted([{"area": k, "tasks": v} for k, v in by_area.items()], key=lambda x: (-x["tasks"], x["area"]))

    return {
        "issues": enriched_issues,
        "status_counts": status_totals,
        "registry": {"by_org": by_org_list, "by_submitter": by_user_list},
        "selection_stats": {"by_area": area_list, "by_benchmark": bench_list},
    }


def _demo_leaderboard_collections(lang: str, repo_url: str = "https://github.com/DynamicBench/dynbench") -> dict:
    """Explicit opt-in schematic demonstration dataset illustrating all 4 tile states and verification flow. Uses clearly schematic lab/model placeholders and never mixes into official results."""
    evidence_url = repo_url
    lab_a = "Example Lab A" if lang == "en" else "示例团队 A"
    lab_b = "Example Lab B" if lang == "en" else "示例团队 B"
    lab_c = "Example Lab C" if lang == "en" else "示例团队 C"
    lab_d = "Example Lab D" if lang == "en" else "示例团队 D"
    lab_comm = "Community Demo" if lang == "en" else "示例社区贡献者"
    sota_issues = [
        {
            "issue_id": "2026-W48",
            "cadence": "weekly",
            "label_zh": "第 2026-W48 期 · 结构演示",
            "label_en": "Issue 2026-W48 · Schema Demo",
            "published_at": "2026-11-30",
            "protocol_version": "frozen-panel/v1",
            "tasks": [
                {
                    "task_id": "SF-48-01", "source_benchmark": "webarena-pro", "area": "gui",
                    "title_zh": "跨航班与预算约束的多容器订票任务", "title_en": "Multi-container flight booking under budget constraints",
                    "status": "verified",
                    "submissions": [{"id": "sub-101", "submitter": "demo_user_1", "org": lab_a, "model": "demo-model-alpha", "submitted_at": "2026-11-30T09:12Z", "evidence_url": evidence_url, "summary": "Completed state assertion inside isolated sidecar container and passed replay" if lang == "en" else "在隔离内网 Sidecar 容器内完成终态断言并通过复测", "status": "verified"}],
                    "verifications": [{"id": "ver-101", "submission_id": "sub-101", "verifier": "dynbench-ci-auditor", "verdict": "verified", "verified_at": "2026-11-30T11:40Z", "note": "Offline replay and container state verification passed 3 of 3 runs" if lang == "en" else "离线重放与容器终态校验 3 次全过"}],
                },
                {
                    "task_id": "SF-48-02", "source_benchmark": "swe-bench-verified", "area": "swe",
                    "title_zh": "异步连接池死锁定位与补丁修复", "title_en": "Async connection pool deadlock diagnosis and patch",
                    "status": "verified",
                    "submissions": [{"id": "sub-102", "submitter": "demo_user_2", "org": lab_b, "model": "demo-model-beta", "submitted_at": "2026-11-30T10:05Z", "evidence_url": evidence_url, "summary": "Patch passed all regression unit tests without extra dependencies" if lang == "en" else "补丁通过全部回归单测且无额外依赖", "status": "verified"}],
                    "verifications": [{"id": "ver-102", "submission_id": "sub-102", "verifier": "dynbench-ci-auditor", "verdict": "verified", "verified_at": "2026-11-30T12:15Z", "note": "Networkless container unit tests passed 100%" if lang == "en" else "断网容器单测 100% 通过"}],
                },
                {
                    "task_id": "SF-48-03", "source_benchmark": "kernelbench", "area": "code",
                    "title_zh": "融合 FlashAttention 变长掩码核优化", "title_en": "Fused variable-length masked attention kernel optimization",
                    "status": "submitted",
                    "submissions": [{"id": "sub-103", "submitter": "demo_user_3", "org": lab_c, "model": "demo-model-gamma", "submitted_at": "2026-12-01T02:20Z", "evidence_url": evidence_url, "summary": "Submitted CUDA kernel candidate, awaiting independent replay verification" if lang == "en" else "已提交候选算子实现，等待独立节点复跑核验", "status": "submitted"}],
                    "verifications": [],
                },
                {
                    "task_id": "SF-48-04", "source_benchmark": "putnambench", "area": "math",
                    "title_zh": "泛函不等式构造与完备证明", "title_en": "Functional inequality construction and complete proof",
                    "status": "disputed",
                    "submissions": [{"id": "sub-104", "submitter": "demo_user_4", "org": lab_d, "model": "demo-model-delta", "submitted_at": "2026-11-30T16:45Z", "evidence_url": evidence_url, "summary": "Submitted complete natural language proof and formal draft" if lang == "en" else "提交完整自然语言证明与形式化草稿", "status": "disputed"}],
                    "verifications": [{"id": "ver-104", "submission_id": "sub-104", "verifier": "panel-review", "verdict": "disputed", "verified_at": "2026-12-01T01:10Z", "note": "Two reviewers disagreed on Lemma 2 boundary conditions, awaiting arbitration" if lang == "en" else "引理 2 边界条件存在两位评审意见分歧，等待仲裁"}],
                },
                {
                    "task_id": "SF-48-05", "source_benchmark": "mle-bench", "area": "knowledge",
                    "title_zh": "时序表格竞赛特征工程与模型集成", "title_en": "Time-series tabular competition feature engineering and ensemble",
                    "status": "unsolved",
                    "submissions": [{"id": "sub-105", "submitter": "demo_user_5", "org": lab_comm, "model": "demo-model-open", "submitted_at": "2026-11-30T08:00Z", "evidence_url": evidence_url, "summary": "Submitted initial baseline script" if lang == "en" else "提交初始基线脚本", "status": "rejected"}],
                    "verifications": [{"id": "ver-105", "submission_id": "sub-105", "verifier": "dynbench-ci-auditor", "verdict": "rejected", "verified_at": "2026-11-30T09:05Z", "note": "Verification failed: RMSLE missed medal threshold, task returned to unsolved gray" if lang == "en" else "核验未通过：RMSLE 未达奖牌阈值，题目退回灰色未解决状态"}],
                },
                {
                    "task_id": "SF-48-06", "source_benchmark": "pathmmu", "area": "multimodal",
                    "title_zh": "高倍病理切片细粒度组织学鉴别", "title_en": "High-magnification histopathology fine-grained diagnosis",
                    "status": "verified",
                    "submissions": [{"id": "sub-106", "submitter": "demo_user_6", "org": lab_a, "model": "demo-model-alpha", "submitted_at": "2026-11-30T14:22Z", "evidence_url": evidence_url, "summary": "Passed high-resolution pathology slide directly and matched histologic feature" if lang == "en" else "多模态直传高分辨率原图并准确匹配病理特征", "status": "verified"}],
                    "verifications": [{"id": "ver-106", "submission_id": "sub-106", "verifier": "dynbench-ci-auditor", "verdict": "verified", "verified_at": "2026-11-30T15:10Z", "note": "Deterministic option grading and multi-run replay passed" if lang == "en" else "确定性选项判分与多轮复测通过"}],
                },
                {
                    "task_id": "SF-48-07", "source_benchmark": "gaia2", "area": "swe",
                    "title_zh": "多工具协同日程冲突消解与邮件确认", "title_en": "Multi-tool calendar conflict resolution and email confirmation",
                    "status": "submitted",
                    "submissions": [{"id": "sub-107", "submitter": "demo_user_7", "org": lab_c, "model": "demo-model-gamma", "submitted_at": "2026-12-01T04:15Z", "evidence_url": evidence_url, "summary": "Completed all 4 tool state checks, awaiting verification" if lang == "en" else "完成全部 4 步工具终态检查，待核验", "status": "submitted"}],
                    "verifications": [],
                },
                {
                    "task_id": "SF-48-08", "source_benchmark": "browsecomp", "area": "factual",
                    "title_zh": "多跳冷门历史文献交叉核证", "title_en": "Multi-hop archival fact cross-verification",
                    "status": "unsolved", "submissions": [], "verifications": [],
                },
                {
                    "task_id": "SF-48-09", "source_benchmark": "ovo-bench", "area": "multimodal",
                    "title_zh": "长视频实时时间戳记忆检索", "title_en": "Long-video online timestamp memory retrieval",
                    "status": "unsolved", "submissions": [], "verifications": [],
                },
                {
                    "task_id": "SF-48-10", "source_benchmark": "osworld", "area": "gui",
                    "title_zh": "跨电子表格与文档的桌面多步操作", "title_en": "Cross-app desktop spreadsheet and document workflow",
                    "status": "disputed",
                    "submissions": [{"id": "sub-110", "submitter": "demo_user_2", "org": lab_b, "model": "demo-model-beta", "submitted_at": "2026-11-30T20:10Z", "evidence_url": evidence_url, "summary": "Completed desktop workflow with minor screenshot timing variance" if lang == "en" else "完成桌面操作但截图时序存在延迟差异", "status": "disputed"}],
                    "verifications": [{"id": "ver-110", "submission_id": "sub-110", "verifier": "panel-review", "verdict": "disputed", "verified_at": "2026-12-01T03:00Z", "note": "Need to check desktop container clock skew impact on assertions" if lang == "en" else "需复核桌面容器时钟偏移对断言的影响"}],
                },
                {
                    "task_id": "SF-48-11", "source_benchmark": "frontierscience", "area": "knowledge",
                    "title_zh": "统计物理极化能微商推导", "title_en": "Statistical mechanics polarization energy derivation",
                    "status": "verified",
                    "submissions": [{"id": "sub-111", "submitter": "demo_user_1", "org": lab_a, "model": "demo-model-alpha", "submitted_at": "2026-11-30T18:30Z", "evidence_url": evidence_url, "summary": "Rigorous derivation verified by dual independent judges" if lang == "en" else "推导严谨并通过独立双裁判核验", "status": "verified"}],
                    "verifications": [{"id": "ver-111", "submission_id": "sub-111", "verifier": "dynbench-ci-auditor", "verdict": "verified", "verified_at": "2026-11-30T19:15Z", "note": "Both independent judges agreed on pass" if lang == "en" else "双裁判一致通过"}],
                },
                {
                    "task_id": "SF-48-12", "source_benchmark": "terminal-bench-2-0", "area": "swe",
                    "title_zh": "分布式数据分片重组与校验", "title_en": "Distributed data resharding and integrity check",
                    "status": "unsolved", "submissions": [], "verifications": [],
                },
            ],
        },
        {
            "issue_id": "2026-W47",
            "cadence": "weekly",
            "label_zh": "第 2026-W47 期 · 结构演示",
            "label_en": "Issue 2026-W47 · Schema Demo",
            "published_at": "2026-11-23",
            "protocol_version": "frozen-panel/v1",
            "tasks": [
                {
                    "task_id": "SF-47-01", "source_benchmark": "aethercode", "area": "code",
                    "title_zh": "竞赛级图论动态规划边界构造", "title_en": "Competitive graph DP boundary construction",
                    "status": "verified",
                    "submissions": [{"id": "sub-091", "submitter": "demo_user_2", "org": lab_b, "model": "demo-model-beta", "submitted_at": "2026-11-24T08:00Z", "evidence_url": evidence_url, "summary": "All hidden test cases accepted" if lang == "en" else "全部隐藏测试点 AC", "status": "verified"}],
                    "verifications": [{"id": "ver-091", "submission_id": "sub-091", "verifier": "dynbench-ci-auditor", "verdict": "verified", "verified_at": "2026-11-24T09:10Z", "note": "Deterministic container tests passed" if lang == "en" else "确定性容器测试全过"}],
                },
                {
                    "task_id": "SF-47-02", "source_benchmark": "arc-agi-2", "area": "math",
                    "title_zh": "多步抽象网格对称变换归纳", "title_en": "Multi-step abstract grid symmetry induction",
                    "status": "verified",
                    "submissions": [{"id": "sub-092", "submitter": "demo_user_4", "org": lab_d, "model": "demo-model-delta", "submitted_at": "2026-11-25T11:20Z", "evidence_url": evidence_url, "summary": "Exact match on target 2D grid" if lang == "en" else "精确匹配目标二维网格", "status": "verified"}],
                    "verifications": [{"id": "ver-092", "submission_id": "sub-092", "verifier": "dynbench-ci-auditor", "verdict": "verified", "verified_at": "2026-11-25T12:00Z", "note": "Grid comparison passed exactly" if lang == "en" else "网格比对精确通过"}],
                },
                {
                    "task_id": "SF-47-03", "source_benchmark": "wildbench", "area": "instruction",
                    "title_zh": "严格多约束长清单零遗漏生成", "title_en": "Strict multi-constraint complete list generation",
                    "status": "unsolved", "submissions": [], "verifications": [],
                },
                {
                    "task_id": "SF-47-04", "source_benchmark": "rexrank", "area": "multimodal",
                    "title_zh": "胸片多病灶结构化报告生成", "title_en": "Chest X-ray structured multi-finding report",
                    "status": "unsolved", "submissions": [], "verifications": [],
                },
            ],
        },
    ]
    evolving_issues = [
        {
            "issue_id": "2026-11",
            "cadence": "monthly",
            "label_zh": "2026 年 11 月期 · 结构演示",
            "label_en": "Nov 2026 Issue · Schema Demo",
            "published_at": "2026-11-28",
            "protocol_version": "evolving/v1",
            "tasks": [
                {
                    "task_id": "EV-2611-01", "source_benchmark": "aime-2026", "area": "math",
                    "title_zh": "2026 年新发竞赛组合计数变体", "title_en": "2026 fresh competition combinatorics variant",
                    "status": "verified",
                    "submissions": [{"id": "sub-201", "submitter": "demo_user_1", "org": lab_a, "model": "demo-model-alpha", "submitted_at": "2026-11-29T07:00Z", "evidence_url": evidence_url, "summary": "Symbolic equivalence verification passed" if lang == "en" else "符号等价验证通过", "status": "verified"}],
                    "verifications": [{"id": "ver-201", "submission_id": "sub-201", "verifier": "dynbench-ci-auditor", "verdict": "verified", "verified_at": "2026-11-29T08:00Z", "note": "Deterministic numeric check passed" if lang == "en" else "确定性数值校验通过"}],
                },
                {
                    "task_id": "EV-2611-02", "source_benchmark": "swe-bench-live", "area": "swe",
                    "title_zh": "当月开源仓库真实回归缺陷修复", "title_en": "Fresh monthly open-source regression bug fix",
                    "status": "submitted",
                    "submissions": [{"id": "sub-202", "submitter": "demo_user_3", "org": lab_c, "model": "demo-model-gamma", "submitted_at": "2026-11-30T15:00Z", "evidence_url": evidence_url, "summary": "Submitted patch with local repro, awaiting container verification" if lang == "en" else "提交补丁并通过本地复现，等待容器核验", "status": "submitted"}],
                    "verifications": [],
                },
                {
                    "task_id": "EV-2611-03", "source_benchmark": "livecodebench", "area": "code",
                    "title_zh": "月度新增算法题实时沙箱评测", "title_en": "Monthly fresh algorithm problem sandbox evaluation",
                    "status": "unsolved", "submissions": [], "verifications": [],
                },
                {
                    "task_id": "EV-2611-04", "source_benchmark": "deepsearchqa", "area": "factual",
                    "title_zh": "时效性公开事实追踪问答", "title_en": "Time-sensitive public fact verification QA",
                    "status": "disputed",
                    "submissions": [{"id": "sub-204", "submitter": "demo_user_4", "org": lab_d, "model": "demo-model-delta", "submitted_at": "2026-11-29T19:00Z", "evidence_url": evidence_url, "summary": "Cited source date differs by 1 day from reference snapshot" if lang == "en" else "引用来源日期与参考快照差 1 天", "status": "disputed"}],
                    "verifications": [{"id": "ver-204", "submission_id": "sub-204", "verifier": "panel-review", "verdict": "disputed", "verified_at": "2026-11-30T06:00Z", "note": "Pending check of prompt temporal anchor definition" if lang == "en" else "待核对题面时间锚点定义"}],
                },
            ],
        }
    ]
    # Schematic scalable 10-entry model x harness ranking preview (strictly isolated under demo)
    scalable_ranking = [
        {"rank": 1, "model": "demo-model-alpha", "harness": "claude-code", "org": lab_a, "passed": 742, "tasks": 1000, "rate": 0.742, "ci95": _wilson_ci95(742, 1000), "benchmarks_count": 156, "total_benchmarks": 167},
        {"rank": 2, "model": "demo-model-beta", "harness": "codex", "org": lab_b, "passed": 718, "tasks": 1000, "rate": 0.718, "ci95": _wilson_ci95(718, 1000), "benchmarks_count": 154, "total_benchmarks": 167},
        {"rank": 3, "model": "demo-model-alpha", "harness": "native", "org": lab_a, "passed": 689, "tasks": 1000, "rate": 0.689, "ci95": _wilson_ci95(689, 1000), "benchmarks_count": 156, "total_benchmarks": 167},
        {"rank": 4, "model": "demo-model-gamma", "harness": "claude-code", "org": lab_c, "passed": 664, "tasks": 1000, "rate": 0.664, "ci95": _wilson_ci95(664, 1000), "benchmarks_count": 148, "total_benchmarks": 167},
        {"rank": 5, "model": "demo-model-delta", "harness": "codex", "org": lab_d, "passed": 635, "tasks": 1000, "rate": 0.635, "ci95": _wilson_ci95(635, 1000), "benchmarks_count": 142, "total_benchmarks": 167},
        {"rank": 6, "model": "demo-model-beta", "harness": "native", "org": lab_b, "passed": 612, "tasks": 1000, "rate": 0.612, "ci95": _wilson_ci95(612, 1000), "benchmarks_count": 150, "total_benchmarks": 167},
        {"rank": 7, "model": "demo-model-open", "harness": "mini-agent", "org": lab_comm, "passed": 584, "tasks": 1000, "rate": 0.584, "ci95": _wilson_ci95(584, 1000), "benchmarks_count": 138, "total_benchmarks": 167},
        {"rank": 8, "model": "demo-model-gamma", "harness": "byo", "org": lab_c, "passed": 556, "tasks": 1000, "rate": 0.556, "ci95": _wilson_ci95(556, 1000), "benchmarks_count": 134, "total_benchmarks": 167},
        {"rank": 9, "model": "demo-model-delta", "harness": "native", "org": lab_d, "passed": 521, "tasks": 1000, "rate": 0.521, "ci95": _wilson_ci95(521, 1000), "benchmarks_count": 129, "total_benchmarks": 167},
        {"rank": 10, "model": "demo-model-open", "harness": "native", "org": lab_comm, "passed": 488, "tasks": 1000, "rate": 0.488, "ci95": _wilson_ci95(488, 1000), "benchmarks_count": 124, "total_benchmarks": 167},
    ]
    return {
        "is_demo": True,
        "sota-fail": _summarize_collection_issues(sota_issues, lang),
        "evolving": _summarize_collection_issues(evolving_issues, lang),
        "scalable_ranking": scalable_ranking,
    }


def _build_cross_benchmark_radar(status: list[dict], inv_groups: list[dict], ops_cfg: dict) -> dict:
    """Aggregate real scored benchmark runs across models and capability areas for unified cross-benchmark visualization."""
    # Map entry_id -> authentic area & human name from inventory.json groups
    entry_area: dict[str, str] = {}
    entry_label: dict[str, str] = {}
    for g in inv_groups:
        gid = str(g.get("id") or "knowledge")
        for b in g.get("items") or []:
            if b.get("status") != "integrated":
                continue
            for eid in b.get("catalog") or []:
                entry_area[eid] = gid
                entry_label[eid] = str(b.get("name") or eid)

    area_label_map = {a["id"]: a["label"] for a in ops_cfg.get("areas") or []}
    per_model: dict[str, dict[str, dict[str, int]]] = {}
    per_model_bench: dict[str, dict[str, dict[str, int]]] = {}
    bench_models_seen: dict[str, set[str]] = {}
    bench_meta: dict[str, dict[str, str]] = {}
    model_benches: dict[str, set[str]] = {}
    used_areas: set[str] = set()

    for r in status:
        bid = r["benchmark_id"]
        area = entry_area.get(bid) or r.get("area") or "knowledge"
        label = entry_label.get(bid) or bid.removesuffix("-upstream")
        for m in r.get("tested_models") or []:
            mname = _public_model_label(m.get("model"))
            tasks = int(m.get("tasks") or 0)
            passed = int(m.get("passed") or 0)
            if not mname or tasks <= 0:
                continue
            used_areas.add(area)
            model_benches.setdefault(mname, set()).add(bid)
            slot = per_model.setdefault(mname, {}).setdefault(area, {"passed": 0, "tasks": 0})
            slot["passed"] += passed
            slot["tasks"] += tasks
            bslot = per_model_bench.setdefault(mname, {}).setdefault(bid, {"passed": 0, "tasks": 0})
            bslot["passed"] += passed
            bslot["tasks"] += tasks
            bench_models_seen.setdefault(bid, set()).add(mname)
            bench_meta[bid] = {"id": bid, "label": label, "area": area}

    # Order dimensions consistently by ops_config areas
    ordered_areas = [a["id"] for a in (ops_cfg.get("areas") or []) if a["id"] in used_areas]
    for a in sorted(used_areas):
        if a not in ordered_areas:
            ordered_areas.append(a)

    # Fine-grained per-benchmark radar spokes (up to 24 real tested benchmarks prioritized by multi-model overlap & area spread)
    scored_benches = sorted(
        bench_meta.values(),
        key=lambda b: (-len(bench_models_seen.get(b["id"], set())), b["area"], b["label"]),
    )
    selected_benches = scored_benches[:24]
    selected_benches.sort(key=lambda b: (ordered_areas.index(b["area"]) if b["area"] in ordered_areas else 99, b["label"]))

    dimensions = [{"id": a, "label": area_label_map.get(a, a)} for a in ordered_areas]
    models_out = []
    for mname, areas_map in per_model.items():
        tot_p = sum(v["passed"] for v in areas_map.values())
        tot_t = sum(v["tasks"] for v in areas_map.values())
        if tot_t <= 0:
            continue
        scores: dict[str, dict] = {}
        for a in ordered_areas:
            v = areas_map.get(a)
            if v and v["tasks"] > 0:
                scores[a] = {
                    "passed": v["passed"],
                    "tasks": v["tasks"],
                    "rate": round(v["passed"] / v["tasks"], 4),
                    "ci95": _wilson_ci95(v["passed"], v["tasks"]),
                }
        bench_scores: dict[str, dict] = {}
        bm = per_model_bench.get(mname) or {}
        for b in selected_benches:
            bv = bm.get(b["id"])
            if bv and bv["tasks"] > 0:
                bench_scores[b["id"]] = {
                    "passed": bv["passed"],
                    "tasks": bv["tasks"],
                    "rate": round(bv["passed"] / bv["tasks"], 4),
                }
        models_out.append(
            {
                "model": mname,
                "harness": "native",
                "benchmarks_count": len(model_benches.get(mname, set())),
                "areas_covered": len(scores),
                "passed": tot_p,
                "tasks": tot_t,
                "overall_rate": round(tot_p / tot_t, 4),
                "ci95": _wilson_ci95(tot_p, tot_t),
                "scores": scores,
                "benchmark_scores": bench_scores,
            }
        )
    models_out = [m for m in models_out if m["areas_covered"] >= 3]
    models_out.sort(key=lambda x: (-x["benchmarks_count"], -x["tasks"], x["model"]))
    return {"dimensions": dimensions, "benchmark_dimensions": selected_benches, "models": models_out}


def _build_ops_health(
    status: list[dict],
    items: list[dict],
    root: Path | None,
) -> dict:
    """Real operational telemetry for the maintenance-oriented Status page."""
    base = root if root is not None else REPO_ROOT
    cov_path = base / "results/coverage/summary.json"
    last_coverage_at = None
    if cov_path.is_file():
        try:
            cov_doc = json.loads(cov_path.read_text(encoding="utf-8"))
            last_coverage_at = cov_doc.get("generated_at") if isinstance(cov_doc, dict) else None
        except (OSError, ValueError):
            last_coverage_at = None

    cert_dates = sorted([str(r["certified_at"]) for r in status if r.get("certified_at")], reverse=True)
    last_certified_at = cert_dates[0] if cert_dates else None

    never_scored = [
        {
            "id": it["id"],
            "name": it["name"],
            "tier": it["tier"],
            "area": it["area"],
            "reason": (it.get("blocker_reason") or {}).get("detail", ""),
        }
        for it in items
        if it.get("stage") == "onboarded" and it.get("rung") == "blocked"
    ]
    stale_entries = [
        {
            "entry_id": r["benchmark_id"],
            "state": r["state"],
            "reasons": r.get("reasons") or [],
        }
        for r in status
        if r.get("state") in ("stale", "failed", "incomplete")
    ]
    untracked_entries = [r["benchmark_id"] for r in status if not r.get("tracked")]
    return {
        "last_coverage_at": last_coverage_at,
        "last_certified_at": last_certified_at,
        "never_scored_count": len(never_scored),
        "never_scored": never_scored,
        "stale_count": len(stale_entries),
        "stale_entries": stale_entries,
        "untracked_count": len(untracked_entries),
    }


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


def _canonical_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def content_sha256(payload: Any) -> str:
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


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


def build_board_summary(
    status: list[dict],
    lifecycle: dict,
    inv_groups: list[dict],
    funnel: list[dict],
    plan_stages: list[dict],
    lang: str = "zh",
) -> dict:
    """Headline numbers shared by the homepage, status and leaderboard pages."""
    plan_items = [item for stage in plan_stages for item in stage.get("items", [])]
    plan_count = lambda s: sum(1 for i in plan_items if i.get("status") == s)  # noqa: E731
    dispatch: dict[str, int] = {}
    for item in lifecycle.get("items") or []:
        key = str(item.get("dispatch") or "research").split(":")[0]
        dispatch[key] = dispatch.get(key, 0) + 1
    families = sum(
        1
        for group in inv_groups
        for item in group.get("items") or []
        if item.get("status") == "integrated"
    )
    dispatch["done"] = families
    stage_e = next((st for st in plan_stages if st.get("id") == "E"), None)
    release_steps = [
        {"id": i["id"], "title": _stage_e_title(i["id"], i["title"], lang), "status": i["status"]}
        for i in (stage_e.get("items") if stage_e else [])
    ]
    tier_counts = {t: 0 for t in TIER_ORDER}
    for group in inv_groups:
        for item in group.get("items") or []:
            if item.get("status") == "integrated":
                tier_counts[_tier_of(item, "T1")] += 1
    for item in lifecycle.get("items") or []:
        tier_counts[_tier_of(item, "T2")] += 1
    return {
        "funnel": funnel,
        "tracked": len(lifecycle.get("items") or []) + families,
        "families": families,
        "entries": len(status),
        "certified": sum(1 for r in status if r.get("state") == "certified"),
        "levels": [sum(1 for r in status if r.get("level") == lvl) for lvl in range(5)],
        "coverage": [sum(1 for r in status if r.get("coverage") == c) for c in ("none", "partial", "full")],
        "dispatch": dispatch,
        "tiers": tier_counts,
        "plan": {
            "done": plan_count("done"),
            "partial": plan_count("partial") + plan_count("usable"),
            "todo": plan_count("todo"),
            "total": len(plan_items),
        },
        "release": release_steps,
    }


def build_diagram_data(inv: dict, lang: str = "zh") -> dict:
    """Compact slice of inventory used by the homepage and goal flow diagrams."""
    caps = inv.get("capabilities") or {}
    labels = inv.get("labels") or {}
    envs = inv.get("environments") or {}
    return {
        "lang": lang,
        "diagrams": inv.get("diagrams") or {},
        "labels": {
            "kinds": labels.get("kinds") or {},
            "capabilities": labels.get("capabilities") or {},
            "environments": labels.get("environments") or {},
            "layers": labels.get("layers") or {},
        },
        "kinds": [
            {
                "id": kid,
                "environment": kind.get("environment"),
                "interactive": kind.get("interactive"),
                "harness": kind.get("harness"),
            }
            for kid, kind in (caps.get("kinds") or {}).items()
        ],
        "modelCapabilities": caps.get("model") or [],
        "actions": caps.get("actions") or [],
        "controls": inv.get("controls") or {},
        "harnessGroups": [
            {
                "id": group.get("id"),
                "title": group.get("title"),
                "items": [
                    {
                        "id": h.get("id"),
                        "status": h.get("status"),
                        "protocol": h.get("protocol"),
                        "model": h.get("model") or [],
                        "actions": h.get("actions") or [],
                    }
                    for h in group.get("items") or []
                ],
            }
            for group in inv.get("harnesses") or []
        ],
        "benchmarks": [
            {
                "id": b.get("id"),
                "name": b.get("name"),
                "status": b.get("status"),
                "harnesses": b.get("harnesses") or [],
                "needs": b.get("needs") or {"model": [], "actions": []},
                "gaps": b.get("gaps") or [],
            }
            for group in inv.get("benchmarks") or []
            for b in group.get("items") or []
        ],
        "backbones": [
            {
                "os": b.get("os"),
                "title": b.get("title"),
                "runtime": b.get("runtime"),
                "resources": b.get("resources") or {},
                "layers": b.get("layers") or [],
                "adapters": [{"id": a.get("id"), "tasks": a.get("tasks")} for a in b.get("adapters") or []],
            }
            for b in envs.get("backbones") or []
        ],
        "plannedEnvironments": [
            i.get("name")
            for g in envs.get("images") or []
            if g.get("planned")
            for i in g.get("items") or []
        ],
        "pipeline": {
            **(inv.get("pipeline") or {}),
            **(
                {
                    "internal_suites": [
                        {
                            **s,
                            "page": (
                                {**(s["page"]), "title": "Internal Calibration Suite · Control"}
                                if isinstance(s.get("page"), dict)
                                else s.get("page")
                            ),
                        }
                        for s in ((inv.get("pipeline") or {}).get("internal_suites") or [])
                    ]
                }
                if lang == "en" and (inv.get("pipeline") or {}).get("internal_suites")
                else {}
            ),
        },
    }


def _entry_family_id(entry: dict, entry_to_family: dict[str, str] | None = None) -> str:
    bid = str(entry.get("benchmark_id") or "")
    if entry_to_family and bid in entry_to_family:
        return entry_to_family[bid]
    return bid[:-len("-upstream")] if bid.endswith("-upstream") else bid


def build_hooks_catalog(
    entries: list[dict] | None,
    capabilities: dict | None = None,
    lang: str = "zh",
    *,
    inv_groups: list[dict] | None = None,
    root: Path | None = None,
) -> list[dict]:
    """Live catalog-driven summary of DynBench's generic extension hooks & injection interfaces.

    Every adapter count and benchmark list is derived directly from the loaded catalog entries,
    their pinned ``source.json`` / ``data_recipe`` metadata, and ``configs/capabilities.json``
    (zero hardcoded benchmark rosters).
    """
    entries = entries or []
    capabilities = capabilities or {}
    zh = lang != "en"
    base_root = root if root is not None else REPO_ROOT
    source_cache: dict[str, dict] = {}

    def _source_meta(e: dict) -> dict:
        src_rel = e.get("source")
        if not src_rel or not isinstance(src_rel, str):
            return {}
        if src_rel not in source_cache:
            path = base_root / src_rel
            try:
                source_cache[src_rel] = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            except (OSError, ValueError):
                source_cache[src_rel] = {}
        return source_cache[src_rel]

    def _entry_source_uris(e: dict) -> list[str]:
        """Collect all declared upstream data URIs from assets, source.json, data_recipe, and kind blocks."""
        uris: list[str] = []

        def _add(val: Any) -> None:
            if isinstance(val, str):
                s = val.strip()
                if s:
                    uris.append(s)

        for spec in _assets(e).values():
            if isinstance(spec, dict):
                _add(spec.get("source"))
                _add(spec.get("url"))

        dr = e.get("data_recipe")
        if isinstance(dr, dict):
            _add(dr.get("uri"))
            _add(dr.get("source"))
            _add(dr.get("url"))

        _add(e.get("upstream_repo"))
        for k in ("harbor", "livecve", "phibench"):
            blk = e.get(k)
            if isinstance(blk, dict):
                _add(blk.get("dataset"))
                _add(blk.get("repo"))
        up = e.get("_upstream")
        if isinstance(up, dict):
            _add(up.get("location"))
            _add(up.get("upstream"))

        src = _source_meta(e)
        for k in ("location", "dataset", "repo", "repository", "url", "eval_repo"):
            _add(src.get(k))
        src_assets = src.get("assets")
        if isinstance(src_assets, dict):
            for k in ("source", "url", "kaggle_url"):
                _add(src_assets.get(k))
            for v in src_assets.values():
                if isinstance(v, dict):
                    _add(v.get("source"))
                    _add(v.get("url"))
        elif isinstance(src_assets, list):
            for v in src_assets:
                if isinstance(v, dict):
                    _add(v.get("source"))
                    _add(v.get("url"))
        comps = src.get("competitions")
        if isinstance(comps, dict):
            for v in comps.values():
                if isinstance(v, dict):
                    _add(v.get("kaggle_url"))
                    _add(v.get("url"))
        return uris

    def _is_hf_uri(u: str) -> bool:
        ul = u.lower()
        return ul.startswith("hf://") or "huggingface.co/datasets/" in ul

    def _is_kaggle_uri(u: str) -> bool:
        ul = u.lower()
        return ul.startswith("kaggle://") or "kaggle.com/" in ul

    def _is_git_uri(u: str) -> bool:
        ul = u.lower()
        if ul.startswith("git+"):
            return True
        if ul.startswith("https://github.com/") and "/releases/download/" not in ul and "/raw/" not in ul and not ul.endswith((".zip", ".tar.gz", ".tgz", ".jsonl", ".json", ".csv")):
            return True
        return False

    def _is_https_file_uri(u: str) -> bool:
        ul = u.lower()
        return ul.startswith("https://") and not _is_hf_uri(u) and not _is_git_uri(u) and not _is_kaggle_uri(u)

    entry_to_family: dict[str, str] = {}
    for group in inv_groups or []:
        for item in group.get("items") or []:
            fid = item.get("id")
            if not fid:
                continue
            for cid in item.get("catalog") or []:
                entry_to_family[str(cid)] = str(fid)

    def _collect(pred) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()
        for e in entries:
            if pred(e):
                fid = _entry_family_id(e, entry_to_family)
                if fid not in seen:
                    seen.add(fid)
                    found.append(fid)
        return sorted(found)

    def _comp(e: dict) -> dict:
        return e.get("composition") or {}

    def _assets(e: dict) -> dict:
        return _comp(e).get("assets") or {}

    def _grader(e: dict) -> dict:
        return _comp(e).get("grader") or {}

    def _grader_types(e: dict) -> set[str]:
        g = _grader(e)
        if g.get("type") == "all":
            return {"all", *(str(p.get("type") or "") for p in g.get("of") or [])}
        t = g.get("type")
        return {str(t)} if t else set()

    def _has_asset(e: dict, fn) -> bool:
        for spec in _assets(e).values():
            if isinstance(spec, dict) and fn(spec):
                return True
        return False

    def _has_xor(obj: Any) -> bool:
        if isinstance(obj, dict):
            if "xor_decrypt" in obj:
                return True
            return any(_has_xor(v) for v in obj.values())
        if isinstance(obj, list):
            return any(_has_xor(v) for v in obj)
        return False

    def _item(
        aid: str,
        name_zh: str,
        name_en: str,
        contract: str,
        summary_zh: str,
        summary_en: str,
        benchmarks: list[str],
        *,
        extra_note: str | None = None,
    ) -> dict:
        out: dict[str, Any] = {
            "id": aid,
            "name": _clean_prose(name_zh if zh else name_en),
            "contract": contract,
            "summary": _clean_prose(summary_zh if zh else summary_en),
            "count": len(benchmarks),
            "benchmarks": benchmarks,
        }
        if extra_note:
            out["note"] = extra_note
        return out

    # 1. Data / Asset & Modality Ingestion Hooks
    data_adapters = [
        _item(
            "hf-pinned",
            "Hugging Face 固定提交按需源",
            "Commit-Pinned HF Assets",
            "hf://datasets/<repo>@<sha>/<path> + sha256",
            "仅在仓库存哈希与拉取配方，按需下载至 data/benchmarks/_assets/（支持 Parquet row_groups 稀疏读取）。",
            "Zero raw datasets in git; pulls commit- and SHA-256-pinned Parquet/CSV/JSON/media on demand.",
            _collect(
                lambda e: _has_asset(e, lambda s: _is_hf_uri(str(s.get("source", ""))))
                or any(_is_hf_uri(u) for u in _entry_source_uris(e))
            ),
        ),
        _item(
            "git-sparse",
            "Git 稀疏单文件拉取",
            "Blobless Git Sparse Fetch",
            "git+https://<repo>@<commit>#<path>",
            "通过 --filter=blob:none 只拉目标文件，自动拦截 Git LFS 指针并校验 SHA-256。",
            "Uses --filter=blob:none partial fetch with Git LFS pointer rejection and SHA-256 pins.",
            _collect(
                lambda e: _has_asset(e, lambda s: _is_git_uri(str(s.get("source", ""))))
                or any(_is_git_uri(u) for u in _entry_source_uris(e))
            ),
        ),
        _item(
            "https-pinned",
            "HTTPS 固定提交直链按需源",
            "Commit-Pinned HTTPS Assets",
            "https://.../<commit>/<file> + sha256",
            "面向 GitHub raw / Zenodo / 官方直链，按完整 commit 与 SHA-256 流式拉取并防 HTTPS 降级。",
            "Streams commit- and SHA-256-pinned HTTPS assets (GitHub raw, Zenodo, official files) with no-downgrade redirects.",
            _collect(
                lambda e: _has_asset(
                    e,
                    lambda s: str(s.get("source", "")).startswith("https://")
                    and not s.get("zip_member")
                    and not s.get("tar_member"),
                )
                or any(_is_https_file_uri(u) for u in _entry_source_uris(e))
            ),
        ),
        _item(
            "range-archive",
            "HTTP Range 超大归档单文件提取",
            "HTTP Range ZIP64 / USTAR Tar",
            "zip_member / tar_member (HTTP 206)",
            "纯标准库按字节段随机抽单文件，免整包下载 44–150 GB 归档（严禁 HTTPS 降级与负长度头）。",
            "Pure-stdlib HTTP 206 single-member extraction from 44–150 GB archives without full downloads.",
            _collect(lambda e: _has_asset(e, lambda s: bool(s.get("zip_member") or s.get("tar_member")))),
        ),
        _item(
            "kaggle-ondemand",
            "Kaggle 按需竞赛/数据集源",
            "Kaggle On-Demand Source",
            "kaggle://competitions/<slug>/<file>",
            "自动读取本地 ~/.kaggle/kaggle.json 或 .env 凭证，跨域名重定向自动剥离 Authorization。",
            "Authenticates via local env or ~/.kaggle/kaggle.json; strips Authorization on cross-host GCS redirects.",
            _collect(
                lambda e: _has_asset(e, lambda s: _is_kaggle_uri(str(s.get("source", ""))))
                or any(_is_kaggle_uri(u) for u in _entry_source_uris(e))
            ),
        ),
        _item(
            "xor-canary",
            "内存金丝雀解密（防污染）",
            "In-Memory Canary XOR Decrypt",
            "xor_decrypt + sha256",
            "加密题库在磁盘与缓存中保持密文，仅在运行时于内存解密并核验哈希。",
            "Keeps canary-encrypted benchmarks encrypted on disk and decrypts strictly in memory.",
            _collect(lambda e: _has_xor(_comp(e))),
        ),
        _item(
            "multimodal-io",
            "多模态输入管线（图 / 音频 / 视频抽帧）",
            "Image / Audio / Video Frame Inputs",
            "inputs.{images,audio,video} (ffmpeg)",
            "原生图像、桌面截图、音频字节流及 ffmpeg 视频抽帧，统一拼装到多模态模型消息格式。",
            "Passes native images, desktop screenshots, audio clips, and ffmpeg video extracts across model protocols.",
            _collect(
                lambda e: e.get("task_kind") in ("mcq-image", "desktop")
                or bool((_comp(e).get("inputs") or {}).get("images"))
                or bool((_comp(e).get("inputs") or {}).get("audio"))
                or bool((_comp(e).get("inputs") or {}).get("video"))
                or bool(set((e.get("requires") or {}).get("model") or []) & {"image", "audio", "video"})
            ),
        ),
    ]

    # 2. Harness & Interaction Loop Injection Hooks
    harness_adapters = [
        _item(
            "direct-api",
            "单轮 / 多轮对话循环",
            "Single & Multi-Turn API Loop",
            "interaction.type: single | chat | multi-turn",
            "覆盖标准单轮 QA、代码生成、结构化对话及多轮上下文交互，零容器交互开销。",
            "Direct model API interaction for single-turn, codegen, chat, and scripted multi-turn protocols.",
            _collect(
                lambda e: e.get("task_kind") in ("mcq", "math", "math-expr", "instruction-following", "judge-qa", "mcq-image", "code", "code-numpy", "livebench-reasoning")
                or (e.get("task_kind") == "composed" and (_comp(e).get("interaction") or {}).get("type", "single") in ("single", "chat", "multi-turn"))
            ),
        ),
        _item(
            "tools-loop",
            "Docker 工具调用循环（MCP / 沙箱工具）",
            "Docker Tool-Server Loop",
            "interaction.type: tools + env.py",
            "将隔离容器内的自定义工具暴露为标准 Function Calling，记录全轨迹并按终态判分。",
            "Exposes containerized tool environments over standard function calling with full trace logging.",
            _collect(lambda e: e.get("task_kind") == "composed" and (_comp(e).get("interaction") or {}).get("type") == "tools"),
        ),
        _item(
            "agent-container-loop",
            "容器内自主 Agent 循环（Shell / Sidecar）",
            "Container Shell & Sidecar Agent Loop",
            "interaction.type: agent / harbor / terminal / swe / webarena",
            "在隔离容器内运行终端 / SWE / Harbor / Repo-Patch / Sidecar 任务循环，支持容器内多步自主执行。",
            "Runs multi-step shell and browser episodes inside isolated task containers (agent, harbor, terminal, swe, webarena).",
            _collect(
                lambda e: e.get("task_kind") in DOCKER_TASK_KINDS
                or (e.get("task_kind") == "composed" and (_comp(e).get("interaction") or {}).get("type") == "agent")
            ),
        ),
        _item(
            "external-harness-inject",
            "外部 Harness 注入协议（harness/v1 & v2）",
            "External Harness Injection (v1 / v2)",
            "--harness bundle.json (mini-agent / codex / claude-code / byo)",
            "通过 CLI 参数向任务容器或工具循环注入任意第三方 Agent（默认网关临时 Key、健康检查后计时）。",
            "Injects arbitrary third-party agents (mini-agent, Codex, Claude Code, BYO) with scoped gateway credentials.",
            _collect(lambda e: e.get("task_kind") in DOCKER_TASK_KINDS or e.get("task_kind") == "composed"),
            extra_note="bundle: examples/harnesses/{mini-agent,codex,claude-code} · examples/byo-agent",
        ),
        _item(
            "desktop-loop",
            "桌面 GUI 截图-动作闭环",
            "Desktop GUI Screenshot-Action Loop",
            "task_kind: desktop (screenshot-action/v3)",
            "统一四平台截图观测与键鼠/触控动作闭环，驱动 Linux OSWorld / Windows WAA / macOS / Android 桌面评测。",
            "Unified screenshot-to-GUI-action loop across Linux OSWorld, Windows WAA, macOS, and AndroidWorld.",
            _collect(lambda e: e.get("task_kind") == "desktop"),
        ),
    ]

    # 3. Container Base & Runtime Isolation Hooks (static, read-only, shared across tasks)
    container_adapters = [
        _item(
            "script-grader",
            "断网脚本与科学计算底座（script-grader / Dockerfile.numpy）",
            "Offline Script & SciPy Base",
            "grader.image · --network none · --cap-drop=ALL",
            "只读根文件系统、断网与哈希锁定 Python/NumPy/SQL 依赖，承载代码、单测与 ML 评分的无状态执行。",
            "Read-only, network-isolated base images with pinned Python/NumPy/SQL dependencies for stateless code and ML grading.",
            _collect(
                lambda e: e.get("task_kind") in ("code", "code-numpy")
                or bool(_grader_types(e) & {"script", "program"})
            ),
        ),
        _item(
            "layered-runtime-base",
            "分层运行时底座与系统组件（LayeredImageSpec）",
            "Layered Runtime Base & System Components",
            "LayeredImageSpec · base@sha256 + apt/pip (ffmpeg · git · node)",
            "在按 digest 固定的官方底座上非侵入叠加必要系统组件（如 ffmpeg、git、语言工具链），跨题只读复用。",
            "Non-intrusively layers required system packages (such as ffmpeg, git, toolchains) onto digest-pinned base images, shared read-only across tasks.",
            _collect(
                lambda e: e.get("task_kind") in DOCKER_TASK_KINDS
                or bool((_comp(e).get("interaction") or {}).get("environment"))
                or bool((_comp(e).get("interaction") or {}).get("services"))
                or bool((_comp(e).get("interaction") or {}).get("image"))
            ),
        ),
        _item(
            "kernel-opt-container",
            "GPU 算子与硬件抽象底座（kernel-opt）",
            "Hardware-Abstracted Kernel-Opt GPU Base",
            "grader.type: kernel-opt · --gpus all · JSON IPC",
            "CUDA/Triton 算子隔离编译与测速底座；有 GPU 时实测加速比，无卡主机诚实标记 passed: null。",
            "Isolated CUDA/Triton runtime for kernel compilation and speedup timing; honestly reports passed: null without GPU.",
            _collect(lambda e: "kernel-opt" in _grader_types(e)),
        ),
        _item(
            "desktop-os-base",
            "四平台只读 OS 底座（Linux · Windows · macOS · Android）",
            "Four-Platform Read-Only Desktop OS Bases",
            "linux-base · win-base · mac-base · android-base (read-only)",
            "容器化/KVM 只读操作系统基础镜像（Linux OSWorld / Windows 11 / macOS / Android AVD·Redroid），跨题共享、绝不直接写入。",
            "Read-only containerized/KVM OS base images (Linux OSWorld, Windows 11, macOS, Android AVD/Redroid) shared across tasks.",
            _collect(lambda e: e.get("task_kind") == "desktop"),
        ),
    ]

    # 4. Task Environment & Per-Task State Injection Hooks (dynamic, writable, per-episode)
    env_adapters = [
        _item(
            "workspace-state-env",
            "单题代码库与工作区文件注入（SWE / Harbor / Repo-Patch）",
            "Per-Task Repo & Workspace Injection",
            "swe-patch · repo-patch · harbor · featurebench · livecve · phibench",
            "按题检出目标代码库 commit 或挂载单题文件与配置，执行期允许 Agent 读写修改，结束后即毁。",
            "Injects per-task repository commits, fixtures, and working directories inside the container base, discarded after each episode.",
            _collect(
                lambda e: e.get("task_kind") in WORKSPACE_TASK_KINDS
                or (
                    e.get("task_kind") == "composed"
                    and (_comp(e).get("interaction") or {}).get("type") == "agent"
                    and (
                        bool((_comp(e).get("interaction") or {}).get("files"))
                        or bool((_comp(e).get("interaction") or {}).get("workdir"))
                    )
                )
            ),
        ),
        _item(
            "docker-tool-env",
            "可编程工具状态机注入（env.py）",
            "Programmable Tool State Machine (env.py)",
            "interaction.environment: file:benchmarks/<id>/env.py",
            "在断网底座内按题实例化 Python 状态机，模拟 MCP、办公应用、OS 权限与博弈状态，终态直交评分器断言。",
            "Instantiates per-task Python state machines inside offline containers for MCP, office apps, OS safety, and games.",
            _collect(lambda e: bool((_comp(e).get("interaction") or {}).get("environment"))),
        ),
        _item(
            "sidecar-services",
            "隔离内网 Sidecar 业务服务注入",
            "Isolated Sidecar App Services",
            "webarena / interaction.services + --internal Docker network",
            "按题在隔离内网拉起 Web/DB 业务服务与初始状态（如 WebArena-Pro 20 套容器化应用），并通过服务端 API 校验任务终态。",
            "Spawns per-task stateful Web/DB sidecar services on an --internal Docker network and grades final server state.",
            _collect(
                lambda e: e.get("task_kind") == "webarena"
                or bool((_comp(e).get("interaction") or {}).get("services"))
            ),
        ),
        _item(
            "desktop-task-overlay",
            "桌面单题临时 Overlay 状态注入",
            "Per-Task Desktop Ephemeral Overlay",
            "ephemeral overlay · per-task files & app state",
            "在容器化/KVM 只读 OS 底座之上按题叠加可写 Overlay，注入该题文档、应用与桌面初始状态，每轮独立实验结束自动回收。",
            "Mounts a throw-away writable overlay atop the containerized/KVM OS base with per-task files and GUI state, torn down after each episode.",
            _collect(lambda e: e.get("task_kind") == "desktop"),
        ),
    ]

    # 5. Judge & Grader Injection Hooks
    judge_adapters = [
        _item(
            "rule-graders",
            "确定性规则与状态判分器",
            "Deterministic Rule & State Graders",
            "exact | bbeh | choice | number | expr | bbox | set-f1 | similarity | ranking | env-state | all",
            "零 API 成本、可完全复现；含 math-verify 符号等价、GUI 点/框定位、nDCG 排序及工具终态断言。",
            "Zero-cost reproducible grading including symbolic math equivalence, GUI bbox grounding, nDCG ranking, and env-state assertions.",
            _collect(
                lambda e: e.get("task_kind") in ("mcq", "math", "math-expr", "instruction-following", "mcq-image", "livebench-reasoning")
                or bool(_grader_types(e) & {"exact", "bbeh", "choice", "number", "expr", "bbox", "set-f1", "similarity", "ranking", "env-state", "grid", "abstain"})
            ),
        ),
        _item(
            "container-exec-graders",
            "容器代码 / 单测 / 终态验证评分器",
            "Container Code, Unittest & End-State Verifiers",
            "program | script | kernel-opt | webarena | desktop verifier",
            "内置可复用隔离单测、SQL、ML 指标、GPU 算子测速，以及 WebArena/桌面容器独立终态验证器。",
            "Reusable isolated graders for unittests, SQL, ML metrics, GPU kernels, plus WebArena and desktop end-state verifiers.",
            _collect(
                lambda e: e.get("task_kind") in ("code", "code-numpy", "desktop", *DOCKER_TASK_KINDS)
                or bool(_grader_types(e) & {"program", "script", "kernel-opt"})
            ),
        ),
        _item(
            "llm-judge-inject",
            "统一 LLM 裁判注入（角色绑定 + 批量 Rubric）",
            "Unified LLM Judge Injection (--role judge=...)",
            "roles.judge + judge | rubric-judge | pairwise-judge",
            "付费请求前强校验裁判绑定；支持批量 rubric-judge 降低裁判调用成本（最高 87×）。",
            "Role-bound judge validated before any paid request; supports single, pairwise, and batch rubric-judge.",
            _collect(
                lambda e: (e.get("task_kind") == "judge-qa" or bool(_grader_types(e) & {"judge", "rubric-judge", "pairwise-judge"}))
                and not bool(_grader(e).get("include_images"))
            ),
        ),
        _item(
            "mllm-vision-judge",
            "多模态 MLLM 视觉裁判（含 code2image/video 透传）",
            "Multimodal MLLM Vision Judge (include_images / eval_images)",
            "grader.include_images: true (+ eval_images passthrough)",
            "将原图、视频抽帧或代码渲染图像直接传入多模态裁判模型，支撑视觉问答、医学影像与代码转视觉评测。",
            "Passes input images, video frames, or code-rendered visuals directly to an MLLM judge.",
            _collect(lambda e: bool(_grader(e).get("include_images"))),
        ),
    ]

    # 6. Model Protocol, Gateway & Acceleration Hooks
    model_adapters = [
        _item(
            "model-protocols",
            "统一多协议模型适配层",
            "Multi-Protocol Model Adapters",
            "openai_compatible | openai_responses | anthropic_messages | mock",
            "一套评测配置无缝切换 OpenAI Chat/Responses、Anthropic Messages 与离线确定性 Mock，统一工具调用格式。",
            "Single task spec drives OpenAI Chat/Responses, Anthropic Messages, and deterministic offline mocks.",
            _collect(lambda e: True),
            extra_note="src/dynbench/adapters/models/api.py",
        ),
        _item(
            "gateway-no-fallback",
            "网关无静默回退约束（Magpie / ModelRouter）",
            "No-Fallback Gateway Enforcement",
            "gateway: direct | magpie | modelrouter",
            "按单 provider/model 严格锁定服务来源，校验响应头并拒绝静默回退，凭据仅留 .env 绝不落日志。",
            "Enforces single provider/model routing with response-header verification and secret redaction.",
            _collect(lambda e: True),
            extra_note="configs/models.toml (key_env only)",
        ),
        _item(
            "accel-pareto",
            "并发加速、响应缓存与帕累托低成本筛题",
            "Caching, Parallel RPM & AA Pareto Screening",
            "--cache SALT · --jobs N · dynbench sota pareto",
            "热缓存回放提速 739.5×、线程安全共享 RPM 并发、以及 5 阶段帕累托低成本 SOTA-Fail 级联筛选。",
            "739.5x warm cache replay, shared RPM-paced concurrency, and 5-stage AA Pareto SOTA-Fail cascade.",
            _collect(lambda e: True),
            extra_note="docs/arch/{verification_sop,sota_fail_sop}.md",
        ),
    ]

    def _layer(
        lid: str,
        step: str,
        title_zh: str,
        title_en: str,
        hook_point: str,
        summary_zh: str,
        summary_en: str,
        doc_slug: str,
        adapters: list[dict],
    ) -> dict:
        union: set[str] = set()
        for a in adapters:
            union.update(a["benchmarks"])
        return {
            "id": lid,
            "step": step,
            "title": _clean_prose(title_zh if zh else title_en),
            "hook_point": hook_point,
            "summary": _clean_prose(summary_zh if zh else summary_en),
            "doc_slug": doc_slug,
            "adapter_count": len(adapters),
            "covered_families": len(union),
            "adapters": adapters,
        }

    return [
        _layer(
            "data", "01", "数据与模态 Hook", "Data & Modality Hooks", "composition.assets / inputs",
            "仓库零大文件、零未固定版本 API；全部上游数据通过统一按需源拉取、解码并校验 SHA-256。",
            "Zero raw multi-MB datasets or unversioned URLs in git; all upstream assets stream on demand with SHA-256 verification.",
            "arch/onboarding-sop/", data_adapters,
        ),
        _layer(
            "model", "02", "模型协议与加速 Hook", "Model & Gateway Hooks", "models.toml · --cache · --jobs",
            "屏蔽厂商协议差异，强制单模型无回退路由，提供响应缓存与帕累托低成本筛题加速。",
            "Unifies vendor APIs with strict no-fallback routing, response caching, RPM-paced concurrency, and Pareto screening.",
            "arch/interfaces/", model_adapters,
        ),
        _layer(
            "harness", "03", "Harness 注入 Hook", "Harness Injection Hooks", "--harness · interaction.type",
            "把交互循环与题目完全解耦：同一题集可切换内置循环或注入 Codex / Claude Code / BYO Agent。",
            "Decouples evaluation loops from benchmarks: swap built-in loops or inject Codex, Claude Code, or BYO agents.",
            "arch/harnesses/", harness_adapters,
        ),
        _layer(
            "container", "04", "容器底座 Hook", "Container Base Hooks", "LayeredImageSpec · grader.image · OS base",
            "静态只读执行底座与必要系统组件（如 Python/NumPy/ffmpeg/CUDA/OS Base），统一断网、只读根与资源隔离。",
            "Static read-only runtime bases and system dependencies (Python, NumPy, ffmpeg, CUDA, OS bases) with strict isolation.",
            "platform/network/", container_adapters,
        ),
        _layer(
            "environment", "05", "任务环境 Hook", "Task Environment Hooks", "workspace · env.py · sidecar · overlay",
            "按题动态注入代码库、专属文件、工具状态机、Sidecar 业务服务与桌面临时 Overlay，运行结束即回收销毁。",
            "Dynamic per-task injection of repos, files, stateful env.py sandboxes, sidecar apps, and ephemeral desktop overlays.",
            "platform/desktop/", env_adapters,
        ),
        _layer(
            "judge", "06", "Judge 与评分器 Hook", "Judge & Grader Hooks", "--judge · --role · grader.type",
            "支持确定性规则、容器隔离执行、批量 LLM 裁判与多模态 MLLM 视觉裁判的任意插拔与组合。",
            "Pluggable deterministic rules, isolated container executors, batch LLM judges, and multimodal MLLM vision judges.",
            "arch/onboarding-sop/", judge_adapters,
        ),
    ]


def build_overview(
    data: dict,
    lang: str,
    *,
    generated_at: str,
    activity: list[dict] | None = None,
    repo_info: dict | None = None,
    entries: list[dict] | None = None,
) -> dict:
    """Compact homepage & overview payload (``overview.<lang>.json``)."""
    inv = data.get("inventory") or {}
    status = data.get("status") or []
    lifecycle = data.get("lifecycle") or {"stages": {}, "items": [], "counts": {}}
    console_snap = data.get("console") or {}
    plan_stages = (console_snap.get("plan") or {}).get("stages") or []
    funnel = console_snap.get("funnel") or board.funnel(lifecycle, status)
    plugins = data.get("plugins") or {}
    desktop = data.get("desktop_deepseek") or {}
    history = data.get("history") or {}
    official = history.get("official_sota_fail") or {}

    board_sum = build_board_summary(status, lifecycle, inv.get("benchmarks") or [], funnel, plan_stages, lang)
    ops_cfg = _load_ops_config(None, lang)
    tasks_total = sum(int(r.get("tasks") or 0) for r in status)
    certified_tasks_total = sum(int(r.get("tasks") or 0) for r in status if r.get("state") == "certified")
    inv_counts = dict(inv.get("counts") or {})
    inv_counts.setdefault("catalog_entries", len(status))
    inv_counts["certified"] = board_sum["certified"]
    inv_counts["tasks_total"] = tasks_total
    inv_counts["certified_tasks_total"] = certified_tasks_total
    inv_counts["tracked"] = board_sum["tracked"]

    if activity is None:
        activity = sorted(
            [
                {"at": r["certified_at"], "type": "certify", "title": r["benchmark_id"], "ref": r["state"]}
                for r in status
                if r.get("certified_at")
            ],
            key=lambda e: e["at"],
            reverse=True,
        )[:20]

    releases = [
        {
            "id": r["id"],
            "track": r["track"],
            "rule": _clean_prose(r["rule"]),
            "frozen": r.get("frozen") is True,
            "page": _slug(r.get("page")),
        }
        for r in (inv.get("pipeline") or {}).get("releases") or []
        if r.get("scope") != "internal" and r.get("id") != "control"
    ]
    internal_suites = [
        {
            "id": r["id"],
            "track": r["track"],
            "scope": "internal",
            "rule": _clean_prose(r["rule"]),
            "frozen": r.get("frozen") is True,
            "page": _slug(r.get("page")),
        }
        for r in (inv.get("pipeline") or {}).get("internal_suites") or []
    ]
    goals = [
        {
            "id": g["id"],
            "title": g["title"],
            "summary": g["summary"],
            "diagrams": g.get("diagrams") or [],
            "done": g.get("done") or [],
            "todo": g.get("todo") or [],
            "page": _slug(g.get("page")),
        }
        for g in inv.get("goals") or []
    ]
    compact_benchmarks = [
        {
            "id": group["id"],
            "title": group["title"],
            "items": [
                {
                    "id": b["id"],
                    "name": b["name"],
                    "status": b["status"],
                    "tier": _tier_of(b, "T1"),
                    "tasks": b.get("tasks") or 0,
                }
                for b in group.get("items") or []
            ],
        }
        for group in inv.get("benchmarks") or []
    ]
    plugin_totals = plugins.get("totals") or {}
    hooks_list = build_hooks_catalog(entries, inv.get("capabilities"), lang, inv_groups=inv.get("benchmarks") or [])
    index_for_summary = build_benchmarks_index(
        status,
        lifecycle,
        inv.get("benchmarks") or [],
        funnel,
        lang,
        generated_at=generated_at,
        entries=entries,
        capabilities=inv.get("capabilities"),
    )
    index_by_id = {it["id"]: it for it in index_for_summary["items"]}
    raw_by_id = {e["benchmark_id"]: e for e in (entries or []) if isinstance(e, dict) and e.get("benchmark_id")}
    showcase_recipes: list[dict] = []
    for sid in SHOWCASE_RECIPE_IDS:
        it = index_by_id.get(sid)
        if not it:
            continue
        raw_own = [raw_by_id[eid] for eid in (it.get("entry_ids") or []) if eid in raw_by_id]
        showcase_recipes.append(
            {
                "id": it["id"],
                "name": it["name"],
                "tier": it["tier"],
                "area": it["area"],
                "rung": it["rung"],
                "blocker_reason": it.get("blocker_reason"),
                "slots": _build_recipe_slots(it["id"], hooks_list, lang),
                "run_cmd": _build_run_cmd(it.get("entry_ids") or [], raw_own),
                "models_summary": it.get("models_summary"),
                "tasks": it.get("tasks"),
            }
        )
    # Real per-domain + per-tier dot-matrix counts across ALL 1,160 tracked benchmarks for multi-tier landscape
    area_order = [a["id"] for a in (ops_cfg.get("areas") or [])]
    area_label_map = {a["id"]: a["label"] for a in (ops_cfg.get("areas") or [])}
    tier_label_map = {t["id"]: t["label"] for t in (ops_cfg.get("tiers") or [])}
    dots_acc: dict[str, dict[str, Any]] = {}
    tier_acc: dict[str, dict[str, int]] = {
        tid: {"total": 0, "certified": 0, "aligned": 0, "runnable": 0, "blocked": 0, "researched": 0}
        for tid in TIER_ORDER
    }
    for it in index_for_summary["items"]:
        aid = str(it.get("area") or "knowledge").replace("_", "-")
        tid = it.get("tier") if it.get("tier") in TIER_ORDER else "T2"
        rung = it.get("rung") if it.get("rung") in RUNG_ORDER else "researched"
        tier_acc[tid]["total"] += 1
        tier_acc[tid][rung] += 1

        rec = dots_acc.setdefault(
            aid,
            {
                "t0_active": 0,
                "t0_blocked": 0,
                "other_active": 0,
                "other_tracked": 0,
                "certified": 0,
                "aligned": 0,
                "runnable": 0,
                "blocked": 0,
                "researched": 0,
                "total": 0,
                "by_tier": {
                    t: {"total": 0, "active": 0, "blocked": 0, "researched": 0}
                    for t in TIER_ORDER
                },
            },
        )
        rec["total"] += 1
        rec[rung] += 1
        is_t0 = tid == "T0"
        is_active = rung in ("certified", "aligned", "runnable")
        tb = rec["by_tier"][tid]
        tb["total"] += 1
        if is_active:
            tb["active"] += 1
        elif rung == "blocked":
            tb["blocked"] += 1
        else:
            tb["researched"] += 1

        if is_t0:
            if is_active:
                rec["t0_active"] += 1
            else:
                rec["t0_blocked"] += 1
        else:
            if is_active:
                rec["other_active"] += 1
            else:
                rec["other_tracked"] += 1
    ordered_dot_areas = [a for a in area_order if a in dots_acc] + [a for a in sorted(dots_acc) if a not in area_order]
    domain_dots = [
        {"id": aid, "label": area_label_map.get(aid, aid), **dots_acc[aid]}
        for aid in ordered_dot_areas
    ]
    domain_dots.sort(key=lambda x: (-(x["t0_active"] + x["t0_blocked"]), -x["total"]))
    tier_summary = [
        {"id": tid, "label": tier_label_map.get(tid, tid), **tier_acc[tid]}
        for tid in TIER_ORDER
    ]

    # Representative real benchmark recipe per adapter so clicking ANY adapter in the Signature Rail switches the full rail live!
    PREFERRED_REP = {
        "hf-pinned": "gaia2",
        "git-sparse": "webarena-pro",
        "https-pinned": "simpleqa",
        "range-archive": "bioml-bench",
        "kaggle-ondemand": "mle-bench",
        "xor-canary": "browsecomp",
        "multimodal-io": "chartqa",
        "model-protocols": "supergpqa",
        "gateway-no-fallback": "supergpqa",
        "accel-pareto": "omni-math",
        "direct-api": "supergpqa",
        "tools-loop": "gaia2",
        "agent-container-loop": "webarena-pro",
        "external-harness-inject": "gaia2",
        "desktop-loop": "osworld",
        "script-grader": "bigcodebench",
        "layered-runtime-base": "swe-bench-pro",
        "kernel-opt-container": "kernelbench",
        "desktop-os-base": "osworld",
        "workspace-state-env": "swe-bench-pro",
        "docker-tool-env": "gaia2",
        "sidecar-services": "webarena-pro",
        "desktop-task-overlay": "osworld",
        "rule-graders": "omni-math",
        "container-exec-graders": "bigcodebench",
        "llm-judge-inject": "wildbench",
        "mllm-vision-judge": "charxiv",
    }

    def _recipe_for(bid: str) -> dict | None:
        it = index_by_id.get(bid)
        if not it:
            return None
        raw_own = [raw_by_id[eid] for eid in (it.get("entry_ids") or []) if eid in raw_by_id]
        return {
            "id": it["id"],
            "name": it["name"],
            "tier": it["tier"],
            "area": it["area"],
            "rung": it["rung"],
            "blocker_reason": it.get("blocker_reason"),
            "slots": _build_recipe_slots(it["id"], hooks_list, lang),
            "run_cmd": _build_run_cmd(it.get("entry_ids") or [], raw_own),
            "models_summary": it.get("models_summary"),
            "tasks": it.get("tasks"),
        }

    adapter_recipes: dict[str, dict] = {}
    for layer in hooks_list:
        for ad in layer.get("adapters") or []:
            aid = ad["id"]
            benches = ad.get("benchmarks") or []
            benches_set = set(benches)
            cand = PREFERRED_REP.get(aid)
            if (
                not cand
                or cand not in benches_set
                or cand not in index_by_id
                or index_by_id[cand].get("stage") != "onboarded"
            ):
                cand = next(
                    (b for b in benches if b in index_by_id and index_by_id[b].get("stage") == "onboarded"),
                    None,
                )
            if cand:
                rec = _recipe_for(cand)
                if rec:
                    adapter_recipes[aid] = rec

    return {
        "schema": OVERVIEW_SCHEMA,
        "lang": lang,
        "generated_at": generated_at,
        "repo": inv.get("repo") or "",
        "repo_info": repo_info,
        "counts": inv_counts,
        "rung_labels": RUNG_LABELS.get(lang, RUNG_LABELS["zh"]),
        "blocker_labels": BLOCKER_LABELS.get(lang, BLOCKER_LABELS["zh"]),
        "area_labels": area_label_map,
        "tier_summary": tier_summary,
        "domain_dots": domain_dots,
        "adapter_recipes": adapter_recipes,
        "rungs": {
            "all": index_for_summary["counts"]["rungs"],
            "t0": index_for_summary["counts"]["t0_rungs"],
        },
        "showcase_recipes": showcase_recipes,
        "sections": {
            sk: {
                **sv,
                "summary": _clean_prose(sv.get("summary", "")) if isinstance(sv, dict) else sv,
            }
            if isinstance(sv, dict)
            else sv
            for sk, sv in (inv.get("sections") or {}).items()
        },
        "releases": releases,
        "internalSuites": internal_suites,
        "controls": {"ok": plugin_totals.get("controls_ok", 0), "total": plugin_totals.get("controls", 0)},
        "desktop": {"platforms": inv_counts.get("backbones") or len(desktop.get("platforms") or {})},
        "sotaFail": {
            "target": official.get("target_size", 0),
            "actual": official.get("actual_size", 0),
            "published": official.get("status") not in (None, "not_published"),
        },
        "evolvingEvents": history.get("evolution_events", 0),
        "candidates": history.get("common_failure_count", 0),
        "diagrams": build_diagram_data(inv, lang),
        "board": board_sum,
        "stages": lifecycle.get("stages") or {},
        "goals": goals,
        "status": (inv.get("labels") or {}).get("status") or {},
        "benchmarks": compact_benchmarks,
        "hooks": hooks_list,
        "activity": activity,
    }


# --- Lifecycle pipeline (docs/arch/site_data_contract.md §2) -------------------------------------------------
# Six independent, per-catalog-entry stages describing what happened to a benchmark *after* onboarding. They are
# deliberately separate from the Rung ladder (certified -> researched), which describes onboarding progress.

PIPELINE_SCHEMA = "dynbench-pipeline/v1"
DETAIL_SCHEMA_V2 = "dynbench-benchmark-detail/v2"
DETAIL_SCHEMA_V3 = "dynbench-benchmark-detail/v3"
DETAIL_PROTOCOL_SCHEMA = "dynbench-benchmark-protocol/v1"
DETAIL_ENGINEERING_SCHEMA = "dynbench-benchmark-engineering/v1"
SOTA_SHOWCASE_SCHEMA = "dynbench-sota-fail-showcase/v1"
TASK_INDEX_SCHEMA = "dynbench-benchmark-tasks/v1"
PUBLIC_SOTA_SCHEMA = "dynbench-public-sota/v1"
FEEDS_VERSION = "3"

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

# Maintainer-committed public snapshot of the SOTA-Fail state machine (never written by agents or CI).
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
SOTA_INLINE_LIMIT = 60
SOTA_TASK_SHARD_SIZE = 2000

# Detail pages are routed as /benchmarks/<family_id>/; these names collide with /api/benchmarks/index and friends.
ROUTE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
RESERVED_ROUTE_IDS = frozenset({"index", "_", "pipeline"})

_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")

# --- P4: QA / Prompt Protocol, Judging Rules & Anti-Leak Gates (G1, G3) ------------------------------------

PROTOCOL_MAX_BYTES = 4096
PROTOCOL_OVERLAP_N = 12

GRADER_DOCS: dict[str, dict[str, str]] = {
    "zh": {
        "judge": "LLM 裁判依据固定提示模板对模型输出与参考标准进行语义一致或通过判定。",
        "rubric-judge": "LLM 裁判按逐条细则清单逐项打分，汇总得分达到阈值即通过。",
        "choice": "将提取的选项字母或标签与参考选项做规范化匹配。",
        "exact": "对提取的最终答案与标准答案进行规范化精确字符串比对。",
        "number": "解析数值答案并在设定绝对或相对容差范围内与参考值比对。",
        "expr": "对数学表达式做符号化简与等价性判定。",
        "program": "在隔离沙箱中编译并执行候选代码，针对全部隐藏测试点断言通过。",
        "script": "运行基准自研评分脚本在无网容器内校验候选输出或产物。",
        "env-state": "在任务结束后直接断言隔离容器或沙箱环境的最终状态。",
        "kernel-opt": "编译候选核函数，先校验与参考实现的数值等价，再在目标硬件计时验证加速比。",
        "bbox": "将模型输出的边界框或坐标点与标注框计算 IoU 或中心命中判定。",
        "grid": "对二维网格数组与目标网格逐格执行精确矩阵比对。",
        "similarity": "计算候选文本与参考文本的规范化相似度指标并与阈值比较。",
        "set-f1": "将答案拆分为集合计算精确率、召回率与 F1，达到阈值即通过。",
        "ranking": "对模型输出的排序列表计算 nDCG@k 等相关性排序指标并与阈值比对。",
        "bbeh": "按官方 BBEH 评测脚本规范化答案格式并进行等价比对。",
        "all": "组合多项子评分器，要求全部子项同时满足才判定通过。",
        "mcq": "抽取模型最终选择的选项字母并与参考答案精确匹配。",
        "mcq-image": "多模态单选评测，抽取选项字母并与标准答案比对。",
        "math-expr": "解析并化简数学表达式，与参考解执行符号等价检查。",
        "code": "在隔离容器内对候选代码执行隐藏单元测试套件，全部通过才算成功。",
        "judge-qa": "使用指定裁判角色模型依据评分准则评估开放式回答。",
        "instruction-following": "使用确定性程序校验器逐条检查可验证格式与内容约束。",
        "repo-patch": "在固定提交的代码仓库容器内应用候选补丁并运行回归测试集。",
        "swe-patch": "在官方固定镜像内应用 Git 补丁，验证 FAIL_TO_PASS 与 PASS_TO_PASS 测试全过。",
        "terminal": "在隔离终端容器内执行任务结束后的校验脚本检查环境状态。",
        "harbor": "按 Harbor 任务规范在无网容器内运行独立测试脚本并解析退出码。",
        "desktop": "在隔离桌面环境或虚拟机内执行官方评估钩子断言应用与文件系统终态。",
        "featurebench": "在目标代码库容器内应用实现补丁并运行功能验收与回归测试。",
        "livecve": "在漏洞复现容器内应用修复补丁，验证漏洞不可再触发且功能测试通过。",
        "phibench": "在受控构建容器内编译项目并运行官方验证测试套。",
        "webarena": "在离线 Web 沙箱内通过 DOM、URL 与后端状态断言校验任务完成度。",
    },
    "en": {
        "judge": "An LLM judge evaluates the model output against the reference using a pinned prompt template.",
        "rubric-judge": "An LLM judge scores each rubric item independently and passes when the aggregate reaches the threshold.",
        "choice": "Normalizes the extracted option letter or label and compares it against the reference choice.",
        "exact": "Compares the normalized extracted final answer against the reference by exact string match.",
        "number": "Parses the numeric answer and checks agreement within configured absolute or relative tolerances.",
        "expr": "Checks symbolic equivalence of mathematical expressions against the reference.",
        "program": "Compiles and executes candidate code inside an isolated sandbox against all hidden test cases.",
        "script": "Runs a pinned benchmark grading script inside a networkless container to verify outputs or artifacts.",
        "env-state": "Inspects and asserts the final container or sandbox environment state after execution.",
        "kernel-opt": "Compiles the candidate kernel, checks numerical equivalence against the reference, and times speedup.",
        "bbox": "Scores predicted bounding boxes or coordinates against ground-truth regions via IoU or containment.",
        "grid": "Performs exact cell-by-cell comparison between predicted and target 2D grids.",
        "similarity": "Computes normalized text similarity against the reference and compares with the pass threshold.",
        "set-f1": "Computes set-level precision, recall, and F1 over extracted items against the pass threshold.",
        "ranking": "Scores ranked candidate item lists via relevance ranking metrics such as nDCG@k against a threshold.",
        "bbeh": "Normalizes and grades answers using rules aligned to the official BBEH evaluator.",
        "all": "Combines multiple sub-graders and requires every sub-grader to pass.",
        "mcq": "Extracts the selected multiple-choice option letter and checks exact match against the reference.",
        "mcq-image": "Multimodal multiple-choice grading comparing the extracted option letter against the reference.",
        "math-expr": "Parses and simplifies the mathematical expression for symbolic equivalence with the reference.",
        "code": "Runs hidden unit tests against the candidate code inside an isolated container.",
        "judge-qa": "Evaluates open-ended answers using the configured judge role model and rubric.",
        "instruction-following": "Deterministically verifies each programmatic formatting and constraint check.",
        "repo-patch": "Applies the candidate patch inside a pinned repository container and runs regression tests.",
        "swe-patch": "Applies the Git patch in a pinned task image and verifies FAIL_TO_PASS and PASS_TO_PASS tests.",
        "terminal": "Runs post-task verification scripts inside the isolated terminal container to check final state.",
        "harbor": "Runs independent Harbor verification tests inside a networkless container and checks exit status.",
        "desktop": "Executes official evaluator hooks inside the isolated desktop environment to assert final state.",
        "featurebench": "Applies the feature patch in the target repository container and runs acceptance and regression tests.",
        "livecve": "Applies the security patch in a reproduction container and verifies the exploit is blocked while tests pass.",
        "phibench": "Builds the target project inside a pinned container and runs the official verification suite.",
        "webarena": "Evaluates task completion inside an offline web sandbox via DOM, URL, and backend state assertions.",
    },
}

INTERACTION_DOCS: dict[str, dict[str, str]] = {
    "zh": {
        "single": "单轮直答协议，模型接收格式化输入后一次性返回完整回答。",
        "chat": "多轮对话协议，按预设轮次或环境反馈交替推进上下文对话。",
        "tools": "多轮工具调用协议，模型在限定步数内调用声明的工具并与隔离环境交互。",
        "agent": "自主 Agent 容器循环，模型或外部 Harness 在隔离工作区内多步执行命令与编辑文件。",
        "mcq": "单轮多选问答协议，输出单个选项字母。",
        "mcq-image": "单轮图文多选问答协议，随题面附带固定视觉输入。",
        "math-expr": "单轮数学推理协议，返回最终表达式。",
        "code": "单轮代码生成协议，输出待测源代码。",
        "judge-qa": "单轮开放问答协议，由裁判模型核验作答。",
        "instruction-following": "单轮指令遵循协议，输出满足全部显式约束的文本。",
        "repo-patch": "容器化代码仓库修复循环，产出统一 Diff 补丁。",
        "swe-patch": "容器化软件工程修复循环，支持原生或外部 Coding Agent Harness 注入。",
        "terminal": "隔离终端多步命令行操作循环，支持外部 Harness 注入。",
        "harbor": "Harbor 标准容器任务循环，在隔离工作区内多步完成任务。",
        "desktop": "隔离桌面多步 GUI 交互循环，接收屏幕观测并执行键鼠动作。",
        "featurebench": "代码库特性开发容器循环，在多步工具交互后提交补丁。",
        "livecve": "安全漏洞定位与修复容器循环，在隔离环境内验证补丁。",
        "phibench": "工程构建与代码修复容器循环。",
        "webarena": "离线浏览器多步网页交互循环。",
    },
    "en": {
        "single": "Single-turn direct generation: the model receives the formatted prompt and returns one complete reply.",
        "chat": "Multi-turn conversation protocol advancing dialogue over structured turns or feedback.",
        "tools": "Multi-turn tool-calling loop where the model invokes declared tools inside an isolated environment.",
        "agent": "Autonomous agent container loop where the model or injected harness executes commands and edits files.",
        "mcq": "Single-turn multiple-choice QA returning a single option letter.",
        "mcq-image": "Single-turn vision-language multiple-choice QA with pinned image inputs.",
        "math-expr": "Single-turn mathematical reasoning returning a final expression.",
        "code": "Single-turn code generation returning candidate source code.",
        "judge-qa": "Single-turn open-ended QA scored by a judge model.",
        "instruction-following": "Single-turn instruction following checked against explicit constraints.",
        "repo-patch": "Containerized repository repair loop producing a unified diff patch.",
        "swe-patch": "Containerized software engineering loop supporting native or external coding-agent harnesses.",
        "terminal": "Isolated multi-step terminal command loop supporting external harness injection.",
        "harbor": "Standard Harbor container task loop executed inside an isolated workspace.",
        "desktop": "Isolated desktop multi-step GUI loop observing screenshots and issuing keyboard/mouse actions.",
        "featurebench": "Repository feature implementation loop producing a verified patch.",
        "livecve": "Containerized vulnerability diagnosis and patch verification loop.",
        "phibench": "Containerized engineering build and fix loop.",
        "webarena": "Offline browser multi-step web interaction loop.",
    },
}

EXTRACT_DOCS: dict[str, dict[str, str]] = {
    "zh": {
        "whole": "保留模型完整输出作为判分输入。",
        "final-line": "抽取回答末尾带 FINAL 标记或最后一行作为最终答案。",
        "last-line": "取模型输出的最后一行非空文本作为最终答案。",
        "code": "从指定语言围栏代码块中提取候选源代码。",
        "boxed": "抽取 LaTeX \\boxed{...} 中的最终答案表达式。",
        "json-field": "解析 JSON 输出并读取指定字段值。",
        "regex": "按声明的正则表达式匹配提取答案片段。",
        "patch": "提取统一 Git Diff 补丁并在容器内应用。",
        "env-state": "无需文本抽取，直接检查沙箱或容器终态。",
    },
    "en": {
        "whole": "Passes the full model response directly to the grader.",
        "final-line": "Extracts the FINAL-prefixed or final line from the response.",
        "last-line": "Extracts the last non-empty line of the response.",
        "code": "Extracts candidate source code from the fenced code block.",
        "boxed": "Extracts the final expression inside LaTeX \\boxed{...}.",
        "json-field": "Parses JSON output and extracts the configured field.",
        "regex": "Extracts the answer span matching the configured regular expression.",
        "patch": "Extracts the unified Git diff patch to apply in the workspace.",
        "env-state": "No text extraction; grades the final sandbox or container state directly.",
    },
}

_PROTOCOL_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("local home path", re.compile(r"/home/|/Users/|~/dev")),
    ("IPv4 address", re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")),
    ("proxy port", re.compile(r'(?<!"):18080\b')),
    ("API key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|api[_-]?key\s*[=:]\s*['\"]?(?=[\w-]*\d)[\w-]{20,}", re.I)),
    ("HF token", re.compile(r"\bhf_[A-Za-z0-9]{16,}")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("AWS/Google key", re.compile(r"\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{30,}")),
    ("Bearer/JWT token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}|\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}")),
    ("account balance", re.compile(r"balance_cny|余额")),
    ("canary token", re.compile(r"DYNBENCH_CANARY_[A-Za-z0-9_-]+")),
)

_PLACEHOLDER_RE = re.compile(r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_.-]*)\}(?!\})")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")
_CANARY_RE = re.compile(r"DYNBENCH_CANARY_[A-Za-z0-9_-]+")
_HEX_RUN_RE = re.compile(r"[0-9a-fA-F]{8,}")
_DIGIT_RUN_RE = re.compile(r"\d+")

STANDARD_PLACEHOLDERS = frozenset({
    "question", "input", "prompt", "instruction", "description", "problem", "options", "choices",
    "context", "query", "text", "system_inst", "title", "domain", "category", "level", "code",
    "reference_code", "task", "target", "predicted_answer", "correct_answer", "answer", "response",
    "rubric", "rubric_count", "criteria", "criteria_section", "solution", "grading_rules",
    "grading_guidelines", "conversation", "trajectory", "transcript", "reference", "output",
})

_RH_MASK = (1 << 64) - 1
_RH_BASE = 0x9E3779B97F4A7C15


def _protocol_leak_scan(text: str) -> list[str]:
    return [name for name, pat in _PROTOCOL_LEAK_PATTERNS if pat.search(text)]


def _token_hashes(text: str) -> list[int]:
    tokens = _TOKEN_RE.findall(text.lower())
    out: list[int] = []
    for tok in tokens:
        h = int.from_bytes(hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest(), "little")
        out.append(h)
    return out


def _rolling_ngram_hashes(tok_hashes: list[int], n: int = PROTOCOL_OVERLAP_N) -> list[int]:
    """O(len(tok_hashes)) 64-bit Rabin–Karp rolling hash over n-token windows."""
    if n <= 0 or len(tok_hashes) < n:
        return []
    pow_n = pow(_RH_BASE, n, 1 << 64)
    h = 0
    for i in range(n):
        h = (h * _RH_BASE + tok_hashes[i]) & _RH_MASK
    out = [h]
    for i in range(n, len(tok_hashes)):
        h = (h * _RH_BASE + tok_hashes[i] - tok_hashes[i - n] * pow_n) & _RH_MASK
        out.append(h)
    return out


def build_token_ngram_index(strings: Iterable[str], n: int = PROTOCOL_OVERLAP_N) -> set[int]:
    """Build a set of rolling n-token window hashes across ``strings`` in O(total_tokens) time."""
    idx: set[int] = set()
    for s in strings:
        if not isinstance(s, str) or len(s) < n:
            continue
        th = _token_hashes(s)
        if len(th) >= n:
            idx.update(_rolling_ngram_hashes(th, n))
    return idx


def has_token_overlap(
    text: str,
    payload_strings: Iterable[str] | set[int],
    *,
    n: int = PROTOCOL_OVERLAP_N,
) -> bool:
    """True when ``text`` shares any n-token window with ``payload_strings`` (G3(c))."""
    if not text or not payload_strings:
        return False
    th = _token_hashes(text)
    if len(th) < n:
        return False
    windows = _rolling_ngram_hashes(th, n)
    index = payload_strings if isinstance(payload_strings, set) else build_token_ngram_index(payload_strings, n=n)
    if not index:
        return False
    return any(w in index for w in windows)


def _collect_string_values(obj: Any, out: list[str], *, depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(obj, str):
        if obj:
            out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_string_values(v, out, depth=depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _collect_string_values(item, out, depth=depth + 1)


def _iter_task_strings(tasks_path: Path | None) -> tuple[list[str], set[str]]:
    """Collect payload/reference string values and top-level payload keys from a local ``tasks.jsonl``."""
    if tasks_path is None or not Path(tasks_path).is_file():
        return [], set()
    strings: list[str] = []
    payload_keys: set[str] = set()
    try:
        with Path(tasks_path).open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                payload = row.get("payload")
                if isinstance(payload, dict):
                    payload_keys.update(str(k) for k in payload.keys())
                _collect_string_values(payload, strings)
                _collect_string_values(row.get("reference"), strings)
    except OSError:
        return [], set()
    return strings, payload_keys


def protocol_text_gate(
    text: str,
    payload_strings: Iterable[str] | set[int],
    *,
    allowed_placeholders: Iterable[str] | None = None,
    repo_path: str | None = None,
    local_available: bool = True,
    leak_scan: Any = None,
) -> dict[str, Any]:
    """G3 anti-leak gate for input and judge templates.

    Allows displaying ``text`` ONLY if:
      (a) UTF-8 byte length <= 4 KB;
      (b) passes leak scanning;
      (c) local ``tasks.jsonl`` is available and has ZERO 12-token rolling-hash overlap;
      (d) every ``{placeholder}`` is in ``allowed_placeholders`` or ``STANDARD_PLACEHOLDERS``.
    Otherwise returns ``shown=False`` with ``sha256`` and ``repo_path`` only.
    """
    raw = str(text or "")
    encoded = raw.encode("utf-8")
    digest_hex = hashlib.sha256(encoded).hexdigest()
    placeholders = sorted(set(_PLACEHOLDER_RE.findall(raw)))

    def reject(reason: str) -> dict[str, Any]:
        return {
            "sha256": digest_hex,
            "repo_path": repo_path,
            "shown": False,
            "text": None,
            "reason": reason,
            "placeholders": placeholders,
        }

    if len(encoded) > PROTOCOL_MAX_BYTES:
        return reject("too_long")
    scanner = leak_scan if callable(leak_scan) else _protocol_leak_scan
    if scanner(raw) or _protocol_leak_scan(raw):
        return reject("leak_scan")
    if not local_available:
        return reject("not_local")
    if has_token_overlap(raw, payload_strings, n=PROTOCOL_OVERLAP_N):
        return reject("payload_overlap")
    if allowed_placeholders is not None:
        allowed = set(allowed_placeholders) | STANDARD_PLACEHOLDERS
        if any(ph not in allowed and ph.split(".")[0] not in allowed for ph in placeholders):
            return reject("unknown_placeholder")
    return {
        "sha256": digest_hex,
        "repo_path": repo_path,
        "shown": True,
        "text": raw,
        "reason": "ok",
        "placeholders": placeholders,
    }


_LEN_BUCKET_ORDER = ("0", "1–64", "64–256", "256–1k", "1k–4k", "4k+")


def _len_bucket(s: str) -> str:
    n = len(s)
    if n == 0:
        return "0"
    if n <= 64:
        return "1–64"
    if n <= 256:
        return "64–256"
    if n <= 1024:
        return "256–1k"
    if n <= 4096:
        return "1k–4k"
    return "4k+"


def _pointer_kind(s: str) -> str | None:
    low = s.strip().lower()
    if low.startswith("hf://"):
        return "hf"
    if low.startswith("git+https://github.com") or "github.com/" in low[:40]:
        return "github"
    if low.startswith("http://") or low.startswith("https://"):
        return "http"
    if low.startswith("file:"):
        return "file"
    return None


def _json_type(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "bool"
    if isinstance(val, (int, float)):
        return "number"
    if isinstance(val, str):
        return "string"
    if isinstance(val, list):
        return "array"
    if isinstance(val, dict):
        return "object"
    return "string"


def _mask_task_id(tid: str) -> str:
    s = _CANARY_RE.sub("<id>", tid)
    s = _HEX_RUN_RE.sub("<hex>", s)
    s = _DIGIT_RUN_RE.sub("<n>", s)
    return s


def _infer_task_id_pattern(task_ids: list[str]) -> str:
    if not task_ids:
        return "<id>"
    masked = [_mask_task_id(t) for t in task_ids if t]
    if not masked:
        return "<id>"
    counts = Counter(masked)
    top, top_n = counts.most_common(1)[0]
    if top_n * 2 >= len(masked) and len(top) <= 64:
        return top
    # Compute common prefix across masked IDs
    prefix = masked[0]
    for m in masked[1:]:
        i = 0
        limit = min(len(prefix), len(m))
        while i < limit and prefix[i] == m[i]:
            i += 1
        prefix = prefix[:i]
        if not prefix:
            break
    # Trim trailing partial token cleanly at separator if possible
    for sep in (":", "/", "-", "_"):
        idx = prefix.rfind(sep)
        if idx >= 0 and idx + 1 >= len(prefix) // 2:
            prefix = prefix[: idx + 1]
            break
    pattern = (prefix + "<id>") if prefix else "<id>"
    return pattern[:64]


_KEEP_NUMBERED_SUFFIX_RE = re.compile(r"(?:^|_)(?:sha256|sha512|sha384|sha1|md5|base64|b64|utf8|v\d+)$", re.I)


def _normalize_skeleton_key(key: str) -> str:
    """Collapse numbered dynamic asset keys (e.g. doc0..doc23 -> doc<n>) and scrub canaries."""
    clean = _CANARY_RE.sub("<key>", str(key))
    if _KEEP_NUMBERED_SUFFIX_RE.search(clean):
        return clean[:48]
    if re.fullmatch(r"[A-Za-z_]+\d+", clean):
        return re.sub(r"\d+$", "<n>", clean)
    return clean[:48]


def schema_skeleton(tasks_path: Path | None, *, sample: int = 50) -> dict[str, Any] | None:
    """G1 pointer-only structural skeleton of a local ``tasks.jsonl``.

    Emits ONLY ``{path, type, len_bucket, pointer}`` and regex-masked ``task_id_pattern``.
    Never emits any payload or reference value; ``reference`` is always collapsed to ``redacted: True``.
    """
    if tasks_path is None or not Path(tasks_path).is_file():
        return None
    rows: list[dict[str, Any]] = []
    try:
        with Path(tasks_path).open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
                    if len(rows) >= sample:
                        break
    except OSError:
        return None
    if not rows:
        return None

    task_ids = [str(r.get("task_id") or "") for r in rows if r.get("task_id")]
    field_stats: dict[str, dict[str, Any]] = {}
    max_fields = 48

    def record(path: str, val: Any, *, depth: int = 0) -> None:
        jtype = _json_type(val)
        if path not in field_stats and len(field_stats) >= max_fields:
            return
        if jtype == "object" and isinstance(val, dict) and val and depth < 3:
            for k in sorted(val.keys()):
                nk = _normalize_skeleton_key(k)
                record(f"{path}.{nk}", val[k], depth=depth + 1)
            return
        entry = field_stats.setdefault(path, {"types": Counter(), "len_idx": -1, "pointer": None})
        entry["types"][jtype] += 1
        if jtype == "string" and isinstance(val, str):
            b = _len_bucket(val)
            bidx = _LEN_BUCKET_ORDER.index(b)
            if bidx > entry["len_idx"]:
                entry["len_idx"] = bidx
            ptr = _pointer_kind(val)
            if ptr and entry["pointer"] is None:
                entry["pointer"] = ptr

    ref_types: Counter[str] = Counter()
    for r in rows:
        payload = r.get("payload")
        if isinstance(payload, dict):
            record("payload", payload, depth=0)
        elif payload is not None:
            record("payload", payload, depth=3)
        if "reference" in r and r["reference"] is not None:
            ref_types[_json_type(r["reference"])] += 1

    fields_out: list[dict[str, Any]] = []
    for path in sorted(field_stats.keys()):
        st = field_stats[path]
        dom_type = st["types"].most_common(1)[0][0]
        fobj: dict[str, Any] = {"path": path, "type": dom_type}
        if dom_type == "string" and st["len_idx"] >= 0:
            fobj["len_bucket"] = _LEN_BUCKET_ORDER[st["len_idx"]]
        if st["pointer"]:
            fobj["pointer"] = st["pointer"]
        fields_out.append(fobj)

    if ref_types:
        fields_out.append({
            "path": "reference",
            "type": ref_types.most_common(1)[0][0],
            "redacted": True,
        })

    return {
        "task_id_pattern": _infer_task_id_pattern(task_ids),
        "rows_sampled": len(rows),
        "fields": fields_out,
    }


def _resolve_template_source(spec: Any, root: Path, default_repo_path: str | None = None) -> tuple[str | None, str | None]:
    """Return ``(template_text, repo_path)`` for an inline string or ``{"source": "file:..."}`` spec."""
    if isinstance(spec, str):
        return spec, default_repo_path
    if isinstance(spec, dict):
        src = spec.get("source")
        if isinstance(src, str) and src.startswith("file:"):
            rel = src[5:].lstrip("/")
            fp = (root / rel).resolve()
            try:
                if fp.is_relative_to(root.resolve()) and fp.is_file():
                    return fp.read_text(encoding="utf-8", errors="replace"), rel
            except OSError:
                return None, rel
            return None, rel
    return None, default_repo_path


def _field_source_kind(fspec: Any) -> str:
    if isinstance(fspec, str):
        if fspec.startswith("asset:"):
            return "asset"
        if fspec.startswith("payload"):
            return "payload"
        return "constant"
    if isinstance(fspec, dict):
        if "asset" in fspec:
            return "asset"
        if "constant" in fspec or "value" in fspec:
            return "constant"
        if any(str(v).startswith("payload") for v in fspec.values() if isinstance(v, str)):
            return "payload"
        return "derived"
    return "derived"


def _doc_pair(table: dict[str, dict[str, str]], key: str, fallback_key: str | None = None) -> dict[str, str]:
    zh_map, en_map = table["zh"], table["en"]
    if key in zh_map:
        return {"zh": zh_map[key], "en": en_map[key]}
    if fallback_key and fallback_key in zh_map:
        return {"zh": zh_map[fallback_key], "en": en_map[fallback_key]}
    return {"zh": f"{key} 协议", "en": f"{key} protocol"}


def _scalar_grader_params(grader: dict, *, leak_scan: Any = None) -> dict[str, Any]:
    """Extract only scalar parameters of a grader spec (no templates, scripts, or raw paths)."""
    skip = {"type", "template", "fields", "script", "image", "verdict", "subgraders", "graders"}
    scanner = leak_scan if callable(leak_scan) else _protocol_leak_scan
    out: dict[str, Any] = {}
    for k, v in grader.items():
        if k in skip or k in ledgers.FORBIDDEN_PAYLOAD_KEYS:
            continue
        if isinstance(v, bool):
            out[k] = v
        elif isinstance(v, (int, float)):
            out[k] = v
        elif isinstance(v, str):
            clipped = _clip(v, 120)
            if clipped and not scanner(clipped) and not _protocol_leak_scan(clipped):
                out[k] = clipped
    verdict = grader.get("verdict")
    if isinstance(verdict, dict):
        for vk in ("format", "field", "mode", "threshold"):
            vv = verdict.get(vk)
            if isinstance(vv, (str, int, float, bool)):
                val = _clip(vv, 80) if isinstance(vv, str) else vv
                if not isinstance(val, str) or (not scanner(val) and not _protocol_leak_scan(val)):
                    out[f"verdict.{vk}"] = val
        for vk in ("pass", "fail"):
            vv = verdict.get(vk)
            if isinstance(vv, list) and vv and all(isinstance(x, str) for x in vv):
                joined = ", ".join(vv[:6])
                if not scanner(joined) and not _protocol_leak_scan(joined):
                    out[f"verdict.{vk}"] = _clip(joined, 80)
    return out


def build_protocol(
    raw_entry: dict[str, Any],
    cert_record: dict[str, Any] | None,
    source_json: dict[str, Any] | None,
    tasks_path: Path | None,
    license_class: str,
    *,
    root: Path | None = None,
    leak_scan: Any = None,
    errata_recs: list[dict[str, Any]] | None = None,
    payload_index: set[int] | None = None,
    payload_keys: set[str] | None = None,
    local_available: bool | None = None,
) -> dict[str, Any]:
    """Build one ``ProtocolSpec`` (QA / Prompt Protocol & Judging Rules) with G1 & G3 anti-leak gates."""
    base = Path(root if root is not None else REPO_ROOT)
    cid = str(raw_entry.get("benchmark_id") or "")
    task_kind = str(raw_entry.get("task_kind") or "composed")
    comp = raw_entry.get("composition") if isinstance(raw_entry.get("composition"), dict) else {}
    inp = comp.get("inputs") if isinstance(comp.get("inputs"), dict) else {}
    inter = comp.get("interaction") if isinstance(comp.get("interaction"), dict) else {}
    ans = comp.get("answer") if isinstance(comp.get("answer"), dict) else {}
    grd = comp.get("grader") if isinstance(comp.get("grader"), dict) else {}
    entry_repo_path = f"configs/benchmarks/entries/{cid}.json" if cid else None

    # Local tasks availability & overlap index
    tpath = Path(tasks_path) if tasks_path is not None else None
    is_local = local_available if local_available is not None else bool(tpath is not None and tpath.is_file())
    if payload_index is None or payload_keys is None:
        strings, pkeys = _iter_task_strings(tpath) if is_local else ([], set())
        pindex = build_token_ngram_index(strings) if payload_index is None else payload_index
        pkeys_final = pkeys if payload_keys is None else payload_keys
    else:
        pindex = payload_index
        pkeys_final = payload_keys

    # Modalities
    mods: list[str] = []
    req_model = (raw_entry.get("requires") or {}).get("model") or []
    for m in ("text", "image", "video", "audio"):
        if m in req_model:
            mods.append(m)
    if inp.get("images") and "image" not in mods:
        mods.append("image")
    if inp.get("video") and "video" not in mods:
        mods.append("video")
    if inp.get("audio") and "audio" not in mods:
        mods.append("audio")
    if task_kind in ("mcq-image", "desktop") and "image" not in mods:
        mods.append("image")
    if not mods:
        mods = ["text"]

    # Interaction
    itype = str(inter.get("type") or (task_kind if task_kind != "composed" else "single"))
    interaction_block: dict[str, Any] = {
        "type": itype,
        "doc": _doc_pair(INTERACTION_DOCS, itype, task_kind),
    }
    max_turns = inter.get("max_turns") or inter.get("max_steps")
    if isinstance(max_turns, int) and max_turns > 0:
        interaction_block["max_turns"] = max_turns
    if isinstance(inter.get("tools"), list) and inter["tools"]:
        interaction_block["tools"] = [str(t) for t in inter["tools"][:20]]

    # Fields metadata (name + source only, never values)
    fields_raw = inp.get("fields") if isinstance(inp.get("fields"), dict) else {}
    fields_meta = [
        {"name": str(k), "source": _field_source_kind(v)}
        for k, v in sorted(fields_raw.items())
    ]

    # Input template (G3 gated)
    tpl_text, tpl_repo = _resolve_template_source(inp.get("template"), base, entry_repo_path)
    allowed_input_ph = set(fields_raw.keys()) | pkeys_final
    template_gated = (
        protocol_text_gate(
            tpl_text,
            pindex,
            allowed_placeholders=allowed_input_ph,
            repo_path=tpl_repo,
            local_available=is_local,
            leak_scan=leak_scan,
        )
        if tpl_text is not None
        else None
    )

    # Answer extraction
    if comp:
        extract_kind = str(ans.get("extract") or ("env-state" if grd.get("type") == "env-state" else "whole"))
        extract_pat = ans.get("fence") or ans.get("field") or ans.get("pattern")
    else:
        extract_kind = (
            "patch"
            if task_kind in ("repo-patch", "swe-patch", "featurebench", "livecve")
            else ("env-state" if task_kind in ("desktop", "terminal", "harbor", "webarena", "phibench") else "whole")
        )
        extract_pat = None
    answer_block: dict[str, Any] = {
        "extract": extract_kind,
        "pattern": str(extract_pat) if extract_pat else None,
        "doc": _doc_pair(EXTRACT_DOCS, extract_kind),
    }

    # Resource / sandbox budgets
    host_needs = list(raw_entry.get("host_needs") or [])
    budgets: dict[str, Any] = {}
    max_tok = raw_entry.get("max_output_tokens") or grd.get("max_tokens")
    if isinstance(max_tok, int) and max_tok > 0:
        budgets["max_output_tokens"] = max_tok
    timeout_s = inter.get("timeout") or grd.get("timeout") or grd.get("time_limit") or raw_entry.get("timeout_s")
    if isinstance(timeout_s, (int, float)) and timeout_s > 0:
        budgets["timeout_s"] = int(timeout_s)
    mem_mb = inter.get("memory_mb") or grd.get("memory_mb")
    if isinstance(mem_mb, (int, float)) and mem_mb > 0:
        budgets["memory"] = f"{int(mem_mb) // 1024} GB" if mem_mb >= 1024 and int(mem_mb) % 1024 == 0 else f"{int(mem_mb)} MB"
    tmpfs_mb = inter.get("tmpfs_mb")
    if isinstance(tmpfs_mb, (int, float)) and tmpfs_mb > 0:
        budgets["tmpfs_mb"] = int(tmpfs_mb)
    if "docker" in host_needs or task_kind in DOCKER_TASK_KINDS or inter.get("image") or grd.get("image"):
        budgets["network"] = "none"
    if "gpu" in host_needs or grd.get("type") == "kernel-opt":
        budgets["gpu"] = True
    if host_needs:
        budgets["host_needs"] = [str(h) for h in host_needs]

    # Grader & judge template (G3 gated)
    gtype = str(grd.get("type") or task_kind)
    jtpl_text, jtpl_repo = _resolve_template_source(grd.get("template"), base, entry_repo_path)
    grd_fields = grd.get("fields") if isinstance(grd.get("fields"), dict) else {}
    allowed_judge_ph = set(grd_fields.keys()) | set(fields_raw.keys()) | pkeys_final
    judge_gated = (
        protocol_text_gate(
            jtpl_text,
            pindex,
            allowed_placeholders=allowed_judge_ph,
            repo_path=jtpl_repo,
            local_available=is_local,
            leak_scan=leak_scan,
        )
        if jtpl_text is not None
        else None
    )
    roles = raw_entry.get("roles") if isinstance(raw_entry.get("roles"), dict) else {}
    jrole_raw = roles.get("judge") if isinstance(roles.get("judge"), dict) else None
    judge_role = (
        {
            "needs": [str(x) for x in (jrole_raw.get("needs") or [])],
            "protocol": str(jrole_raw.get("protocol")) if jrole_raw.get("protocol") else None,
            "note": _clip(jrole_raw.get("note") or "", 240) or None,
        }
        if jrole_raw
        else None
    )
    grader_block: dict[str, Any] = {
        "type": gtype,
        "doc": _doc_pair(GRADER_DOCS, gtype, task_kind),
        "params": _scalar_grader_params(grd, leak_scan=leak_scan),
        "judge_template": judge_gated,
        "judge_role": judge_role,
    }

    # Controls & certify record metadata
    controls_block: dict[str, Any] | None = None
    if isinstance(cert_record, dict):
        checks = {c.get("check"): c.get("detail") for c in (cert_record.get("checks") or []) if isinstance(c, dict)}
        ctrl = checks.get("controls") if isinstance(checks.get("controls"), dict) else {}
        smoke_raw = checks.get("smoke") if isinstance(checks.get("smoke"), dict) else None
        run_meta = cert_record.get("run") if isinstance(cert_record.get("run"), dict) else {}
        fp_raw = cert_record.get("fingerprint") if isinstance(cert_record.get("fingerprint"), dict) else {}
        smoke_obj = None
        if smoke_raw and isinstance(smoke_raw.get("rows"), int):
            unsc = smoke_raw.get("unscored")
            trunc = smoke_raw.get("truncated")
            smoke_obj = {
                "rows": int(smoke_raw.get("rows") or 0),
                "passed": int(smoke_raw.get("passed") or 0),
                "unscored": len(unsc) if isinstance(unsc, list) else int(unsc or 0),
                "truncated": len(trunc) if isinstance(trunc, list) else int(trunc or 0),
            }
        fp_obj = None
        if fp_raw:
            fp_obj = {
                "entry": str(fp_raw.get("entry") or "")[:12],
                "source": str(fp_raw.get("source") or "")[:12],
                "tasks": str(fp_raw.get("tasks") or "")[:12],
            }
        controls_block = {
            "total": int(ctrl.get("controls") or 0),
            "failed": [str(f) for f in (ctrl.get("failed") or [])],
            "smoke": smoke_obj,
            "certified_at": run_meta.get("certified_at"),
            "models": [_public_model_label(m) for m in (run_meta.get("models") or []) if _public_model_label(m)],
            "judge": _public_model_label(run_meta.get("judge")) or None,
            "fingerprint": fp_obj,
        }

    # Official alignment check
    aligned_path = base / "configs" / "benchmarks" / "aligned" / f"{cid}.json" if cid else None
    aligned_doc = None
    if aligned_path and aligned_path.is_file():
        try:
            aligned_doc = json.loads(aligned_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            aligned_doc = None
    align_errata = [
        str(e["id"])
        for e in (errata_recs or [])
        if cid in (e.get("benchmark_ids") or []) and "alignment" in str(e.get("defect_category") or "")
    ]
    alignment_block = {
        "aligned": bool(aligned_doc) or bool(source_json and source_json.get("official_alignment")),
        "citation": (
            (aligned_doc.get("citation") or aligned_doc.get("upstream_evaluator"))
            if isinstance(aligned_doc, dict)
            else ((source_json.get("official_alignment") if isinstance(source_json, dict) else None) or None)
        ),
        "deviations": align_errata,
    }

    skeleton = schema_skeleton(tpath) if is_local else None
    return {
        "catalog_id": cid,
        "task_kind": task_kind,
        "license_class": license_class,
        "interaction": interaction_block,
        "modalities": mods,
        "template": template_gated,
        "fields": fields_meta,
        "answer": answer_block,
        "budgets": budgets,
        "grader": grader_block,
        "controls": controls_block,
        "alignment": alignment_block,
        "skeleton": skeleton,
    }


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


def _stage_cell(reached: bool, at: Any = None, tasks: int = 0, *, sub: str | None = None,
                optional: bool = False) -> dict:
    """One ``StageCell``: ``{reached, at, tasks[, optional][, sub]}``; unreached cells carry no time or tasks."""
    cell: dict[str, Any] = {
        "reached": bool(reached),
        "at": at if reached and isinstance(at, str) and at else None,
        "tasks": max(0, int(tasks or 0)) if reached else 0,
    }
    if optional:
        cell["optional"] = True
    if reached and sub:
        cell["sub"] = sub
    return cell


def _empty_lifecycle() -> dict[str, dict]:
    return {s: _stage_cell(False, optional=s in LIFECYCLE_OPTIONAL) for s in LIFECYCLE_STAGES}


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


def entry_lifecycle(
    status_row: dict,
    accel_recs: Iterable[dict] | None = None,
    sota_entry: dict | None = None,
    cov_row: dict | None = None,
) -> dict[str, dict]:
    """The six lifecycle ``StageCell``s of one catalog entry; every stage is judged independently.

    1 onboarded  certified (fingerprint matches the files)            tasks = entry tasks, at = certified_at
    2 optimized  >= 1 per-entry acceleration record with zero_leak_verified and an equivalence proof;
                 global ``"*"`` records never count                   tasks = entry tasks, at = earliest verified_at
    3 evaluated  certified and tasks_tested > 0 (coverage, or public screening.scored); sub "screened" when panel-screened
    4 audited    public audit.audited_at                              tasks = audit.audited_tasks (fallback: audit.verified)
    5 archived   public archive.archived_at                           tasks = public non-candidate task rows
    6 sota_fail  >= 1 public active/graduated task                    tasks = active + graduated, at = earliest activation
    """
    row = status_row or {}
    snap = sota_entry or {}
    bid = row.get("benchmark_id")
    tasks = int(row.get("tasks") or 0)
    cells: dict[str, dict] = {}

    is_certified = row.get("state") == "certified"
    cells["onboarded"] = _stage_cell(is_certified, row.get("certified_at"), tasks)

    recs = [
        r for r in (accel_recs or [])
        if bid and bid in (r.get("benchmark_ids") or []) and ledgers.accel_counts_for_entry(r)
    ]
    best = max((x for x in (ledgers.speedup_x(r) for r in recs) if x is not None), default=None)
    cells["optimized"] = _stage_cell(
        bool(recs), _earliest(r.get("verified_at") for r in recs), tasks, sub=_fmt_speedup(best), optional=True
    )

    cov = cov_row if cov_row is not None else row
    screening = snap.get("screening") or {}
    scored = max(int(cov.get("tasks_tested") or 0), int(screening.get("scored") or 0))
    if tasks:
        scored = min(scored, tasks)
    screened = int(screening.get("panel_screened") or 0) > 0
    cells["evaluated"] = _stage_cell(is_certified and scored > 0, screening.get("screened_at"), scored,
                                     sub="screened" if screened else None)

    audit = snap.get("audit") or {}
    audited_tasks = (
        int(audit["audited_tasks"])
        if isinstance(audit.get("audited_tasks"), int) and audit["audited_tasks"] > 0
        else int(audit.get("verified") or 0)
    )
    cells["audited"] = _stage_cell(bool(audit.get("audited_at")), audit.get("audited_at"), audited_tasks)

    archive = snap.get("archive") or {}
    rows = [r for r in snap.get("tasks") or [] if r.get("status") in PUBLIC_SOTA_STATES]
    cells["archived"] = _stage_cell(bool(archive.get("archived_at")), archive.get("archived_at"), len(rows))

    live = [r for r in rows if r.get("status") in ("active", "graduated")]
    cells["sota_fail"] = _stage_cell(bool(live), _earliest(r.get("activated_at") for r in live), len(live))
    return cells


def family_lifecycle(entry_cells: list[dict[str, dict]]) -> dict[str, dict]:
    """Family stages: reached if any entry reached; tasks summed over reached entries; earliest ``at``."""
    out: dict[str, dict] = {}
    for stage in LIFECYCLE_STAGES:
        reached = [c[stage] for c in entry_cells if (c.get(stage) or {}).get("reached")]
        sub = None
        if stage == "optimized":
            sub = _fmt_speedup(max((x for x in (_parse_speedup(c.get("sub")) for c in reached) if x is not None),
                                   default=None))
        else:
            sub = next((c.get("sub") for c in reached if c.get("sub")), None)
        out[stage] = _stage_cell(
            bool(reached),
            _earliest(c.get("at") for c in reached),
            sum(int(c.get("tasks") or 0) for c in reached),
            sub=sub,
            optional=stage in LIFECYCLE_OPTIONAL,
        )
    return out


def lifecycle_mask(cells: dict[str, dict] | None) -> int:
    """Bit ``i`` set when ``LIFECYCLE_STAGES[i]`` is reached (the index ``lc`` field)."""
    cells = cells or {}
    return sum(1 << i for i, stage in enumerate(LIFECYCLE_STAGES) if (cells.get(stage) or {}).get("reached"))


def lifecycle_furthest(cells: dict[str, dict] | None) -> str | None:
    cells = cells or {}
    reached = [stage for stage in LIFECYCLE_STAGES if (cells.get(stage) or {}).get("reached")]
    return reached[-1] if reached else None


def _entry_lifecycles(
    status: list[dict],
    accel: list[dict] | None,
    sota: dict | None,
    coverage: dict | None = None,
) -> dict[str, dict[str, dict]]:
    cov_rows = (coverage or {}).get("benchmarks") if isinstance(coverage, dict) else None
    out: dict[str, dict[str, dict]] = {}
    for row in status:
        cid = row["benchmark_id"]
        cov_row = cov_rows.get(cid) if isinstance(cov_rows, dict) else None
        out[cid] = entry_lifecycle(row, accel or [], _sota_entry(sota, cid), cov_row if isinstance(cov_row, dict) else None)
    return out


def _family_entry_ids(item: dict, entry_cells: dict[str, dict]) -> list[str]:
    """Catalog ids that count toward a family's lifecycle: integrated families only (tracker items reuse ids)."""
    if item.get("stage") != "onboarded":
        return []
    return [i for i in item.get("entry_ids") or [] if i in entry_cells]


def km_survival(rows: list[dict], *, now: str, max_points: int = 64) -> dict:
    """Kaplan–Meier survival of public SOTA-Fail tasks until a model solves them (graduation).

    A graduated task is an event at ``graduated_at - activated_at`` days; an active task is right-censored at
    ``now - activated_at`` (``now`` is the build time, so builds are reproducible); disputed, retired and
    candidate tasks are left out. ``S(t) = prod_{t_j <= t} (1 - d_j / n_j)`` with ``n_j`` the tasks still at
    risk at ``t_j`` (censored-at-``t_j`` tasks count as at risk). The median is the smallest event time with
    ``S <= 0.5``, or None when the curve never drops that far (show "not reached, > max_days").
    """
    obs: list[tuple[float, bool]] = []
    for row in rows or []:
        status = row.get("status")
        if status not in ("active", "graduated"):
            continue
        event = status == "graduated" and _parse_iso(row.get("graduated_at")) is not None
        days = _days_between(row.get("activated_at"), row.get("graduated_at") if event else now)
        if days is None:
            continue
        obs.append((round(days, 4), event))
    events = sum(1 for _, e in obs if e)
    result: dict[str, Any] = {
        "points": [],
        "median_days": None,
        "censored": len(obs) - events,
        "events": events,
        "max_days": round(max(d for d, _ in obs), 1) if obs else None,
    }
    if not obs:
        return result
    surv = 1.0
    points: list[list[float]] = [[0.0, 1.0]]
    median = None
    for t in sorted({d for d, e in obs if e}):
        at_risk = sum(1 for d, _ in obs if d >= t)
        died = sum(1 for d, e in obs if e and d == t)
        surv *= 1.0 - died / at_risk
        points.append([round(t, 1), round(surv, 4)])
        if median is None and surv <= 0.5 + 1e-12:
            median = round(t, 1)
    if result["max_days"] is not None and result["max_days"] > points[-1][0]:
        points.append([result["max_days"], round(surv, 4)])
    if len(points) > max_points >= 2:
        keep = sorted({round(i * (len(points) - 1) / (max_points - 1)) for i in range(max_points)})
        points = [points[i] for i in keep]
    result["points"] = points
    result["median_days"] = median
    return result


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


def _build_cli(entry_ids: list[str], raw_entries: list[dict]) -> dict | None:
    """Copyable local-reproduction commands (spec §5.5); keys are language independent."""
    if not entry_ids:
        return None
    sel = " ".join(entry_ids)
    needs_judge = any(
        bool(e.get("roles") and "judge" in e["roles"]) or e.get("task_kind") == "judge-qa" for e in raw_entries
    )
    run = (f"dynbench bench run --select {sel} --config .local/models.toml --models <config_id> "
           f"--limit 2 --journal .local/run.jsonl")
    if needs_judge:
        run += " --role judge=<config_id>"
    harness_capable = any(
        e.get("task_kind") in WORKSPACE_TASK_KINDS
        or (
            e.get("task_kind") == "composed"
            and ((e.get("composition") or {}).get("interaction") or {}).get("type") in ("agent", "tools")
        )
        for e in raw_entries
    )
    harness = (
        f"dynbench bench run --select {sel} --config .local/models.toml --models <config_id> "
        f"--harness <bundle.json> --limit 2 --journal .local/run.jsonl"
    ) if harness_capable else None
    return {
        "pull": f"dynbench data pull --select {sel}",
        "run": run,
        "certify": "\n".join(f"dynbench bench certify {i}" for i in entry_ids),
        "harness": harness,
    }


def _screening_block(own_status: list[dict], entry_ids: list[str], sota: dict | None) -> dict:
    """Screening funnel of a family: coverage summary (anonymised, G6) or the public SOTA snapshot when present."""
    per: dict[str, dict[str, int]] = {}
    for row in own_status:
        for m in row.get("tested_models") or []:
            label = _public_model_label(m.get("model")) if isinstance(m, dict) else ""
            if not label:
                continue
            agg = per.setdefault(label, {"tasks": 0, "passed": 0})
            agg["tasks"] += int(m.get("tasks") or 0)
            agg["passed"] += int(m.get("passed") or 0)
    per_model = [{"model": k, "tasks": v["tasks"], "passed": v["passed"]} for k, v in sorted(per.items())]
    rated = [m for m in per_model if m["tasks"] > 0]
    rates = [m["passed"] / m["tasks"] for m in rated]
    best = max(rated, key=lambda m: (m["passed"] / m["tasks"], m["tasks"]), default=None)
    sota_rows = [r for cid in entry_ids for r in ((sota or {}).get("tasks") or {}).get(cid) or []]
    tasks_total = sum(int(r.get("tasks") or 0) for r in own_status)
    scored_init = sum(int(r.get("tasks_tested") or 0) for r in own_status)
    if tasks_total > 0:
        scored_init = min(scored_init, tasks_total)
    block: dict[str, Any] = {
        "tasks_total": tasks_total,
        "scored": scored_init,
        "panel_screened": None,
        "common_fail": None,
        "verified": None,
        "suspect": None,
        "excluded": None,
        "sota_open": sum(1 for r in sota_rows if r.get("status") == "active"),
        "sota_graduated": sum(1 for r in sota_rows if r.get("status") == "graduated"),
        "outcomes": {
            "passed": sum(m["passed"] for m in per_model),
            "failed": sum(max(0, m["tasks"] - m["passed"]) for m in per_model),
            "unscored": None,  # the coverage summary keeps scored rows only
            "unit": "task×model",
        },
        "coverage": {
            "models": len(per_model),
            "median_rate": round(statistics.median(rates), 4) if rates else None,
            "best_rate": round(best["passed"] / best["tasks"], 4) if best else None,
            "best_ci95": _wilson_ci95(best["passed"], best["tasks"]) if best else None,
            "per_model": per_model,
        },
        "source": "coverage",
    }
    snaps = [((sota or {}).get("benchmarks") or {}).get(cid) or {} for cid in entry_ids]
    screens = [s.get("screening") for s in snaps if isinstance(s.get("screening"), dict)]
    audits = [s.get("audit") for s in snaps if isinstance(s.get("audit"), dict)]
    if (sota or {}).get("published") and (screens or audits):

        def total(rows: list[dict], key: str) -> int | None:
            vals = [r.get(key) for r in rows if isinstance(r.get(key), int)]
            return sum(vals) if vals else None

        if screens:
            scored_val = max(block["scored"], total(screens, "scored") or 0)
            ps_val = total(screens, "panel_screened")
            if tasks_total > 0:
                scored_val = min(scored_val, tasks_total)
                if ps_val is not None:
                    ps_val = min(ps_val, tasks_total)
            block["scored"] = scored_val
            block["panel_screened"] = ps_val
            block["common_fail"] = total(screens, "common_fail")
            passed_tot = total(screens, "passed")
            failed_tot = total(screens, "failed")
            unscored_tot = total(screens, "unscored")
            if passed_tot is not None or failed_tot is not None:
                block["outcomes"] = {
                    "passed": passed_tot or 0,
                    "failed": failed_tot or 0,
                    "unscored": unscored_tot,
                    "unit": "task×model×attempt",
                }
            elif unscored_tot is not None:
                block["outcomes"]["unscored"] = unscored_tot
            block["source"] = "public-sota"
        if audits:
            block["verified"] = total(audits, "verified")
            block["suspect"] = total(audits, "suspect")
            block["excluded"] = total(audits, "excluded")
            pending_tot = total(audits, "pending_candidates")
            if pending_tot is not None:
                block["pending_candidates"] = pending_tot
            audited_tot = total(audits, "audited_tasks")
            if audited_tot is not None:
                block["audited_tasks"] = audited_tot
            strict_tot = total(audits, "strict_dual_gate_fails")
            if strict_tot is not None:
                block["strict_dual_gate_fails"] = strict_tot
            if not screens:
                block["source"] = "public-sota"
    return block


def _identity_block(
    tier: str,
    license_: str | None,
    license_class: str,
    raw_own: list[dict],
    cat_rows: list[dict],
    *,
    fallback_upstream: str | None = None,
    fallback_location: str | None = None,
    payload_index: set[int] | None = None,
) -> dict:
    first_raw = raw_own[0] if raw_own else {}
    tracked = first_raw.get("_upstream") or {}
    cat = cat_rows[0] if cat_rows else {}
    revision = cat.get("revision") if isinstance(cat.get("revision"), str) else None
    location = tracked.get("location") or fallback_location or (cat.get("upstream") if isinstance(cat.get("upstream"), str) else None)
    url = (_normalize_upstream(cat.get("upstream")) or _normalize_upstream(tracked.get("location"))
           or _normalize_upstream(fallback_upstream) or _normalize_upstream(fallback_location))
    upstream = {
        "url": url,
        "location": location,
        "revision": revision,
        "revision_short": revision[:12] if revision else None,
        "observer": tracked.get("observer"),
        "adapter": tracked.get("adapter"),
    }
    selection = None
    if cat_rows:
        tasks = [c.get("tasks") for c in cat_rows]
        ups = [c.get("upstream_rows") for c in cat_rows]
        n_tasks = sum(tasks) if all(isinstance(t, int) for t in tasks) else None
        n_up = sum(ups) if all(isinstance(u, int) and not isinstance(u, bool) for u in ups) else None
        rule = next((c.get("selection") for c in cat_rows if isinstance(c.get("selection"), str) and c["selection"]), None)
        clipped_rule = _clip(rule, 600) if rule else None
        rule_redacted = False
        if clipped_rule and payload_index and has_token_overlap(clipped_rule, payload_index):
            clipped_rule = None
            rule_redacted = True
        selection = {
            "upstream_tasks": n_up,
            "tasks": n_tasks,
            "dropped": (n_up - n_tasks) if n_up is not None and n_tasks is not None and n_up >= n_tasks else None,
            "rule": clipped_rule,
        }
        if rule_redacted:
            selection["rule_redacted"] = True
    return {
        "tier": tier,
        "license": license_,
        "license_class": license_class,
        "pointer_only": license_class not in ("permissive", "project"),
        "upstream": upstream if any(v for v in upstream.values()) else None,
        "selection": selection,
    }


def _ledger_block(
    entry_ids: list[str],
    accel: list[dict],
    errata: list[dict],
    repo_url: str,
    *,
    payload_index: set[int] | None = None,
) -> dict:
    ids = set(entry_ids)
    errata_rows: list[dict] = []
    for r in errata:
        if not (ids & set(r.get("benchmark_ids") or [])):
            continue
        row = _errata_row(r, repo_url)
        if payload_index and row["root_cause"] and has_token_overlap(row["root_cause"], payload_index):
            row["root_cause"] = ""
            row["root_cause_redacted"] = True
        errata_rows.append(row)
    return {
        "errata": errata_rows,
        "acceleration": [_accel_row(r, repo_url) for r in accel if ids & set(r.get("benchmark_ids") or [])],
        "global_acceleration": [
            {"id": r["id"], "title": r.get("title"), "measured_speedup": r.get("measured_speedup"),
             "verified_at": r.get("verified_at")}
            for r in accel if ledgers.GLOBAL_TARGET in (r.get("benchmark_ids") or [])
        ],
    }


def _evolution_block(family_id: str, entry_ids: list[str], sota: dict | None, *, now: str) -> dict:
    rows = [r for cid in entry_ids for r in ((sota or {}).get("tasks") or {}).get(cid) or []]
    inline = [_sota_task_row(r, now=now) for r in rows] if 0 < len(rows) <= SOTA_INLINE_LIMIT else None
    return {
        "published": bool((sota or {}).get("published")),
        "km": km_survival(rows, now=now) if rows else None,
        "tasks_inline": inline,
        "tasks_file": f"{family_id}.tasks.json" if rows else None,
    }


def build_benchmark_task_index(
    family_id: str,
    catalog_ids: list[str],
    sota: dict | None,
    *,
    generated_at: str,
    shard_size: int = SOTA_TASK_SHARD_SIZE,
) -> list[dict] | None:
    """Sharded pointer-only SOTA task index for one family (``<id>.tasks.json``, ``<id>.tasks.<n>.json``).

    Returns ``None`` when the public SOTA snapshot has no non-candidate tasks for this family.
    """
    if shard_size < 1:
        raise ValueError("shard_size must be >= 1")
    sota = sota or {}
    if not sota.get("published"):
        return None
    raw_rows = [
        r
        for cid in catalog_ids
        for r in (sota.get("tasks") or {}).get(cid) or []
        if r.get("status") in PUBLIC_SOTA_STATES
    ]
    if not raw_rows:
        return None
    rows = [_sota_task_row(r, now=generated_at) for r in raw_rows]
    rows.sort(key=lambda r: (str(r.get("activated_at") or ""), str(r.get("task_id") or "")))
    total = len(rows)
    count = (total + shard_size - 1) // shard_size
    shards: list[dict] = []
    for idx in range(count):
        chunk = rows[idx * shard_size : (idx + 1) * shard_size]
        shards.append({
            "schema": TASK_INDEX_SCHEMA,
            "id": family_id,
            "generated_at": generated_at,
            "total": total,
            "shard": {"index": idx, "count": count},
            "rows": chunk,
        })
    return shards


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


def _compute_family_taxonomy(
    *,
    stage: str,
    rung: str,
    blocker_reason: dict | None,
    tasks: int | None,
    tested: int,
    entry_ids: list[str],
    own_status: list[dict],
    raw_own: list[dict],
    errata: list[dict],
    sota: dict | None,
) -> dict[str, Any]:
    """Compute the 4-bucket problem/solution taxonomy for a single benchmark family."""
    is_onboarded = stage == "onboarded"
    own_ids = entry_ids if is_onboarded else []
    sota_map = (sota or {}).get("benchmarks") or {}
    sota_tasks_map = (sota or {}).get("tasks") or {}
    sota_rows = [r for cid in own_ids for r in (sota_tasks_map.get(cid) or [])]
    audits = [
        (sota_map.get(cid) or {}).get("audit")
        for cid in own_ids
        if isinstance((sota_map.get(cid) or {}).get("audit"), dict)
    ]

    # 1. unsolved_capability (genuine 0%-FN SOTA-Fail: active + pending_review)
    active = sum(1 for r in sota_rows if r.get("status") == "active")
    pending_review = sum(int(a.get("pending_candidates") or 0) for a in audits)
    cap_tasks = active + pending_review

    # Separate audit exclusions cleanly by root cause:
    # - truncation + environment exclusions belong strictly to unsolved_blocked (deduped against unscored_retry)
    # - extraction + grader + upstream_defect exclusions belong strictly to unsolved_task_defect
    unscored_retry_total = 0
    trunc_excl_total = 0
    env_excl_total = 0
    audit_infra_blocked_total = 0
    audited_defect_excluded = 0
    for a in audits:
        a_excl = int(a.get("excluded") or 0)
        a_unsc = int(a.get("unscored_retry") or 0)
        a_cls = a.get("excluded_by_class") if isinstance(a.get("excluded_by_class"), dict) else None
        unscored_retry_total += a_unsc
        if a_cls:
            a_trunc = int(a_cls.get("truncation") or 0)
            a_env = int(a_cls.get("environment") or 0)
            a_infra_excl = a_trunc + a_env
            a_defect_excl = (
                int(a_cls.get("extraction") or 0)
                + int(a_cls.get("grader") or 0)
                + int(a_cls.get("upstream_defect") or 0)
            )
            trunc_excl_total += a_trunc
            env_excl_total += a_env
            audit_infra_blocked_total += max(a_unsc, a_infra_excl)
            audited_defect_excluded += a_defect_excl
        else:
            audit_infra_blocked_total += a_unsc
            audited_defect_excluded += a_excl

    # 2. unsolved_task_defect (verified upstream dataset/GT defects & grader errata only)
    disputed = sum(1 for r in sota_rows if r.get("status") == "disputed")
    id_set = set(own_ids)
    own_errata = [r for r in errata if id_set & set(r.get("benchmark_ids") or [])] if is_onboarded else []
    own_defect_errata = [r for r in own_errata if ledgers.errata_kind(r.get("defect_category")) != "environment"]
    errata_defect_task_ids = {
        str(ref.get("task_id") or "")
        for r in own_defect_errata
        for ref in (r.get("task_refs") or [])
        if ref.get("task_id")
    }
    errata_defect_refs = len(errata_defect_task_ids)
    defect_tasks = max(disputed, audited_defect_excluded, errata_defect_refs)

    # 3. unsolved_blocked (un-onboardable / gated / missing modality / truncation + env / unscored infra)
    reasons: list[str] = []
    is_blocked = False
    blocked_tasks = 0
    unscored_or_infra = 0
    if rung == "blocked":
        is_blocked = True
        cat = (blocker_reason or {}).get("category") if isinstance(blocker_reason, dict) else None
        reasons.append(str(cat or "blocked"))
        blocked_tasks = int(tasks or 0)
    elif is_onboarded:
        needs_audio = any("audio" in ((e.get("requires") or {}).get("model") or []) for e in raw_own)
        if tested == 0 and needs_audio:
            is_blocked = True
            reasons.append("missing_audio_api")
            blocked_tasks = int(tasks or 0)
        env_errata_task_ids = {
            str(ref.get("task_id") or "")
            for r in own_errata
            if ledgers.errata_kind(r.get("defect_category")) == "environment"
            for ref in (r.get("task_refs") or [])
            if ref.get("task_id")
        }
        env_errata_refs = len(env_errata_task_ids)
        # Deduplicate env_errata_refs against unscored_retry_total / audit_infra_blocked_total
        infra_tasks = max(audit_infra_blocked_total, env_errata_refs)
        if unscored_retry_total > 0 or trunc_excl_total > 0:
            reasons.append("unscored_infra_retry")
        if env_excl_total > 0 or env_errata_refs > 0:
            reasons.append("environment_blocked")
        if infra_tasks > 0:
            unscored_or_infra = infra_tasks
            blocked_tasks = max(blocked_tasks, infra_tasks) if is_blocked else infra_tasks

    # 4. solved (cleanly solved in real model coverage/screening + graduated SOTA-Fail)
    grad_rows = [r for r in sota_rows if r.get("status") == "graduated"]
    graduated = len(grad_rows)
    first_solvers = sorted({
        _public_model_label(r.get("first_solver"))
        for r in grad_rows
        if _public_model_label(r.get("first_solver"))
    })
    grad_days = [
        d for d in (_days_between(r.get("activated_at"), r.get("graduated_at")) for r in grad_rows)
        if d is not None
    ]
    median_res = round(statistics.median(grad_days), 1) if grad_days else None
    solved_tasks = 0
    if is_onboarded:
        per_entry_solved = 0
        for st in own_status:
            cid = str(st.get("benchmark_id") or "")
            ent_tasks = int(st.get("tasks") or 0)
            cov_best = max((int(m.get("passed") or 0) for m in (st.get("tested_models") or [])), default=0)
            a_doc = (sota_map.get(cid) or {}).get("audit") or {}
            a_total = int(a_doc.get("audited_tasks") or 0)
            a_fails = int(a_doc.get("strict_dual_gate_fails") or 0)
            a_unsc = int(a_doc.get("unscored_retry") or 0)
            a_excl = int(a_doc.get("excluded") or 0)
            a_cls = a_doc.get("excluded_by_class") if isinstance(a_doc.get("excluded_by_class"), dict) else {}
            a_infra = int(a_cls.get("truncation") or 0) + int(a_cls.get("environment") or 0)
            a_overlap = min(a_unsc, a_infra, a_excl)
            a_disjoint_unsc = max(0, a_unsc - a_overlap)
            audit_solved = max(0, a_total - a_fails - a_disjoint_unsc) if a_total > 0 else 0
            ent_solved = max(cov_best, audit_solved)
            if ent_tasks > 0:
                ent_solved = min(ent_solved, ent_tasks)
            per_entry_solved += ent_solved
        solved_tasks = max(graduated, per_entry_solved)

    # Enforce per-family conservation: solved + blocked + capability + defect <= dataset_tasks
    dataset_tasks = int(tasks or 0)
    if dataset_tasks > 0:
        cap_tasks = min(cap_tasks, dataset_tasks)
        blocked_tasks = min(blocked_tasks, max(0, dataset_tasks - cap_tasks))
        defect_tasks = min(defect_tasks, max(0, dataset_tasks - cap_tasks - blocked_tasks))
        solved_tasks = min(solved_tasks, max(0, dataset_tasks - cap_tasks - blocked_tasks - defect_tasks))

    return {
        "solved": {
            "tasks": solved_tasks,
            "graduated": graduated,
            "first_solvers": first_solvers,
            "median_resolution_days": median_res,
        },
        "unsolved_blocked": {
            "tasks": blocked_tasks,
            "is_blocked": is_blocked,
            "reasons": sorted(set(reasons)),
            "unscored_or_infra_tasks": unscored_or_infra,
        },
        "unsolved_capability": {
            "tasks": cap_tasks,
            "active": active,
            "pending_review": pending_review,
        },
        "unsolved_task_defect": {
            "tasks": defect_tasks,
            "disputed": disputed,
            "audited_excluded": audited_defect_excluded,
            "errata_count": len(own_defect_errata),
        },
        "dataset_tasks": dataset_tasks,
    }


def _outcome_bucket_mask(ftax: dict[str, Any]) -> int:
    """4-bit outcome bucket bitmask matching ``pipeline.outcome_taxonomy`` membership 1:1.

    bit 0 (1): solved
    bit 1 (2): unsolved_blocked
    bit 2 (4): unsolved_capability
    bit 3 (8): unsolved_task_defect
    """
    mask = 0
    if ftax["solved"]["tasks"] > 0:
        mask |= 1
    b_info = ftax["unsolved_blocked"]
    if b_info["is_blocked"] or b_info["tasks"] > 0:
        mask |= 2
    if ftax["unsolved_capability"]["tasks"] > 0:
        mask |= 4
    d_info = ftax["unsolved_task_defect"]
    if d_info["tasks"] > 0 or d_info["errata_count"] > 0:
        mask |= 8
    return mask


def _synthetic_traces_for(extract_kind: str, grader_type: str, task_kind: str) -> dict[str, dict[str, Any]]:
    """Build 3 DynBench-authored synthetic control traces (pass / fail / hedge); never reads tasks.jsonl."""
    g = grader_type or task_kind
    e = extract_kind or "whole"
    if g in ("choice", "mcq", "mcq-image"):
        return {
            "pass_example": {
                "label": "pass",
                "model_reply": "Reasoning: Option B satisfies the condition.\nFINAL: B",
                "extracted": "B",
                "verdict": {"passed": True, "reason": "exact_choice_match"},
                "synthetic": True,
            },
            "fail_example": {
                "label": "fail",
                "model_reply": "FINAL: D",
                "extracted": "D",
                "verdict": {"passed": False, "reason": "wrong_option"},
                "synthetic": True,
            },
            "hedge_example": {
                "label": "hedge",
                "model_reply": "It could be A or B, maybe C.",
                "extracted": None,
                "verdict": {"passed": False, "reason": "ambiguous_hedged_choice"},
                "synthetic": True,
            },
        }
    if g in ("expr", "math-expr", "number") or e == "boxed":
        return {
            "pass_example": {
                "label": "pass",
                "model_reply": "Simplifying the expression gives \\boxed{42}.",
                "extracted": "42",
                "verdict": {"passed": True, "reason": "symbolic_or_numeric_equivalent"},
                "synthetic": True,
            },
            "fail_example": {
                "label": "fail",
                "model_reply": "Therefore the value is \\boxed{41}.",
                "extracted": "41",
                "verdict": {"passed": False, "reason": "value_mismatch"},
                "synthetic": True,
            },
            "hedge_example": {
                "label": "hedge",
                "model_reply": "Either \\boxed{41} or \\boxed{42} depending on rounding.",
                "extracted": None,
                "verdict": {"passed": False, "reason": "hedged_multiple_answers"},
                "synthetic": True,
            },
        }
    if g in ("kernel-opt",):
        return {
            "pass_example": {
                "label": "pass",
                "model_reply": "```python\nclass ModelNew(nn.Module):\n    def forward(self, x): return fused_op(x)\n```",
                "extracted": "class ModelNew(nn.Module): ...",
                "verdict": {"passed": True, "reason": "allclose_and_speedup_verified"},
                "synthetic": True,
            },
            "fail_example": {
                "label": "fail",
                "model_reply": "```python\nclass ModelNew(nn.Module):\n    def forward(self, x): return x * 0\n```",
                "extracted": "class ModelNew(nn.Module): ...",
                "verdict": {"passed": False, "reason": "numerical_mismatch"},
                "synthetic": True,
            },
            "hedge_example": {
                "label": "hedge",
                "model_reply": "Here is an outline of a CUDA kernel (not runnable pseudocode).",
                "extracted": None,
                "verdict": {"passed": False, "reason": "no_compilable_code_block"},
                "synthetic": True,
            },
        }
    if g in ("program", "script", "code") or e == "code":
        return {
            "pass_example": {
                "label": "pass",
                "model_reply": "```python\ndef solve(xs):\n    return sum(xs)\n```",
                "extracted": "def solve(xs):\n    return sum(xs)",
                "verdict": {"passed": True, "reason": "all_hidden_tests_passed"},
                "synthetic": True,
            },
            "fail_example": {
                "label": "fail",
                "model_reply": "```python\ndef solve(xs):\n    return 0\n```",
                "extracted": "def solve(xs):\n    return 0",
                "verdict": {"passed": False, "reason": "assertion_error_in_sandbox"},
                "synthetic": True,
            },
            "hedge_example": {
                "label": "hedge",
                "model_reply": "Try `return sum(xs)` or `return len(xs)` depending on the input.",
                "extracted": None,
                "verdict": {"passed": False, "reason": "missing_or_hedged_solution"},
                "synthetic": True,
            },
        }
    if g in ("swe-patch", "repo-patch", "featurebench", "livecve") or e == "patch":
        return {
            "pass_example": {
                "label": "pass",
                "model_reply": "```diff\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-return None\n+return result\n```",
                "extracted": "unified git diff (1 file)",
                "verdict": {"passed": True, "reason": "fail_to_pass_and_pass_to_pass_green"},
                "synthetic": True,
            },
            "fail_example": {
                "label": "fail",
                "model_reply": "```diff\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-return None\n+pass\n```",
                "extracted": "unified git diff (1 file)",
                "verdict": {"passed": False, "reason": "regression_test_failed"},
                "synthetic": True,
            },
            "hedge_example": {
                "label": "hedge",
                "model_reply": "I recommend checking app.py around line 1; no patch applied.",
                "extracted": None,
                "verdict": {"passed": False, "reason": "empty_patch_no_op"},
                "synthetic": True,
            },
        }
    if g in ("env-state", "desktop", "terminal", "harbor", "webarena", "phibench") or e == "env-state":
        return {
            "pass_example": {
                "label": "pass",
                "model_reply": "[tool/container actions executed -> target artifact & state verified]",
                "extracted": "final_env_state",
                "verdict": {"passed": True, "reason": "end_state_assertion_passed"},
                "synthetic": True,
            },
            "fail_example": {
                "label": "fail",
                "model_reply": "[tool/container actions modified wrong path]",
                "extracted": "final_env_state",
                "verdict": {"passed": False, "reason": "end_state_assertion_failed"},
                "synthetic": True,
            },
            "hedge_example": {
                "label": "hedge",
                "model_reply": "[no-op episode: described steps without mutating environment]",
                "extracted": "unchanged_env_state",
                "verdict": {"passed": False, "reason": "noop_negative_control_rejected"},
                "synthetic": True,
            },
        }
    if g in ("bbox", "grid"):
        sample_ok = "[120, 240]" if g == "bbox" else "[[1, 0], [0, 1]]"
        sample_bad = "[0, 0]" if g == "bbox" else "[[0, 0], [0, 0]]"
        return {
            "pass_example": {
                "label": "pass",
                "model_reply": f"FINAL: {sample_ok}",
                "extracted": sample_ok,
                "verdict": {"passed": True, "reason": "geometry_or_grid_match"},
                "synthetic": True,
            },
            "fail_example": {
                "label": "fail",
                "model_reply": f"FINAL: {sample_bad}",
                "extracted": sample_bad,
                "verdict": {"passed": False, "reason": "outside_target_region"},
                "synthetic": True,
            },
            "hedge_example": {
                "label": "hedge",
                "model_reply": "The target appears somewhere near the center of the view.",
                "extracted": None,
                "verdict": {"passed": False, "reason": "unparseable_structured_output"},
                "synthetic": True,
            },
        }
    if g in ("judge", "rubric-judge", "judge-qa", "instruction-following"):
        return {
            "pass_example": {
                "label": "pass",
                "model_reply": "Complete, directly grounded answer satisfying every rubric criterion.",
                "extracted": "full_response",
                "verdict": {"passed": True, "reason": "rubric_or_constraints_satisfied"},
                "synthetic": True,
            },
            "fail_example": {
                "label": "fail",
                "model_reply": "Incomplete answer missing required constraint and key claim.",
                "extracted": "full_response",
                "verdict": {"passed": False, "reason": "missed_required_criteria"},
                "synthetic": True,
            },
            "hedge_example": {
                "label": "hedge",
                "model_reply": "Both interpretations might be valid; I cannot commit to one format.",
                "extracted": "full_response",
                "verdict": {"passed": False, "reason": "hedged_non_committal_reply"},
                "synthetic": True,
            },
        }
    return {
        "pass_example": {
            "label": "pass",
            "model_reply": "FINAL: 42",
            "extracted": "42",
            "verdict": {"passed": True, "reason": "normalized_exact_match"},
            "synthetic": True,
        },
        "fail_example": {
            "label": "fail",
            "model_reply": "FINAL: 0",
            "extracted": "0",
            "verdict": {"passed": False, "reason": "answer_mismatch"},
            "synthetic": True,
        },
        "hedge_example": {
            "label": "hedge",
            "model_reply": "FINAL: 42 or 0 (not sure)",
            "extracted": "42 or 0 (not sure)",
            "verdict": {"passed": False, "reason": "hedged_answer_rejected"},
            "synthetic": True,
        },
    }


def _safe_diagnosis(
    text: str | None,
    fallback: str,
    *,
    payload_index: set[int] | None = None,
    leak_scan: Any = None,
) -> str:
    """Clip and G3/leak-check a concise pointer-only diagnosis string."""
    clipped = _clip(str(text or "").strip(), 200)
    if not clipped:
        return fallback
    scanner = leak_scan if callable(leak_scan) else _protocol_leak_scan
    if scanner(clipped) or _protocol_leak_scan(clipped):
        return fallback
    if payload_index and has_token_overlap(clipped, payload_index):
        return fallback
    return clipped


def _build_qa_showcase(
    *,
    integrated: bool,
    protocols: list[dict[str, Any]],
    own_ids: list[str],
    errata: list[dict],
    sota: dict | None,
    now: str,
    payload_index: set[int] | None = None,
    leak_scan: Any = None,
) -> dict[str, Any] | None:
    """Build leak-free static QA showcase (G1–G8 safe) for an integrated benchmark detail page."""
    if not integrated:
        return None

    walkthrough: dict[str, Any] | None = None
    if protocols:
        proto = protocols[0]
        tpl = proto.get("template") if isinstance(proto.get("template"), dict) else None
        if tpl and tpl.get("shown") is True and isinstance(tpl.get("text"), str) and tpl["text"].strip():
            input_shape = _clip(tpl["text"].strip(), 420)
            shape_source = "gated_template"
        else:
            mods = ", ".join(proto.get("modalities") or ["text"])
            fnames = [f.get("name") for f in (proto.get("fields") or []) if isinstance(f, dict) and f.get("name")]
            fields_desc = ", ".join(f"{{{n}}}" for n in fnames[:6]) or "{task_payload}"
            itype = (proto.get("interaction") or {}).get("type") or proto.get("task_kind") or "single"
            input_shape = f"[{itype} · {mods}] structured input fields: {fields_desc}"
            shape_source = "protocol_schema"

        ans = proto.get("answer") if isinstance(proto.get("answer"), dict) else {}
        grd = proto.get("grader") if isinstance(proto.get("grader"), dict) else {}
        extract_kind = str(ans.get("extract") or "whole")
        grader_type = str(grd.get("type") or proto.get("task_kind") or "exact")
        task_kind = str(proto.get("task_kind") or "")
        walkthrough = {
            "catalog_id": proto.get("catalog_id"),
            "input_shape": input_shape,
            "shape_source": shape_source,
            "modalities": list(proto.get("modalities") or ["text"]),
            "expected_format": {
                "extract": extract_kind,
                "pattern": ans.get("pattern"),
                "doc": ans.get("doc"),
            },
            "grading_rule": {
                "type": grader_type,
                "doc": grd.get("doc"),
                "params": grd.get("params") or {},
            },
            "synthetic_traces": _synthetic_traces_for(extract_kind, grader_type, task_kind),
        }

    # Pointer-only notable_tasks across the 4 buckets (NEVER includes status == "candidate", G4)
    id_set = set(own_ids)
    own_errata = [r for r in errata if id_set & set(r.get("benchmark_ids") or [])]
    errata_summary_by_cid: dict[str, tuple[str, str]] = {}
    for rec in own_errata:
        diag = _safe_diagnosis(
            rec.get("resolution") or rec.get("root_cause"),
            "Verified errata recorded during 0%-FN audit.",
            payload_index=payload_index,
            leak_scan=leak_scan,
        )
        for cid in rec.get("benchmark_ids") or []:
            if cid in id_set and cid not in errata_summary_by_cid:
                errata_summary_by_cid[cid] = (str(rec.get("id") or ""), diag)

    notable: list[dict[str, Any]] = []
    seen_ids: set[tuple[str, str]] = set()
    sota_tasks_map = (sota or {}).get("tasks") or {}
    for cid in own_ids:
        for row in sota_tasks_map.get(cid) or []:
            st = str(row.get("status") or "")
            if st not in ("graduated", "active", "disputed"):
                continue
            tid = str(row.get("task_id") or "")
            key = (cid, tid)
            if not tid or key in seen_ids:
                continue
            seen_ids.add(key)
            if st == "graduated":
                bucket = "solved"
                days = _days_between(row.get("activated_at"), row.get("graduated_at"))
                res_days = round(days, 1) if days is not None else None
                solver = _public_model_label(row.get("first_solver")) or None
                diag = "Graduated from SOTA-Fail after independent confirmed passes."
                err_id = None
            elif st == "active":
                bucket = "capability"
                days = _days_between(row.get("activated_at"), now)
                res_days = round(days, 1) if days is not None else None
                solver = None
                diag = "Verified 0%-FN SOTA-Fail task currently unsolved by frozen frontier panel."
                err_id = None
            else:
                bucket = "defect"
                res_days = None
                solver = None
                err_id, diag = errata_summary_by_cid.get(
                    cid,
                    (None, "Disputed during 0%-FN audit (upstream defect or grader false negative)."),
                )
            item: dict[str, Any] = {
                "task_id": tid,
                "catalog_id": cid,
                "bucket": bucket,
                "status": st,
                "diagnosis": diag,
                "resolution_days": res_days,
                "first_solver": solver,
            }
            if err_id:
                item["errata_id"] = err_id
            notable.append(item)
            if len(notable) >= 12:
                break
        if len(notable) >= 12:
            break

    if len(notable) < 12:
        for rec in own_errata:
            kind = ledgers.errata_kind(rec.get("defect_category"))
            bucket = "blocked" if kind == "environment" else "defect"
            diag = _safe_diagnosis(
                rec.get("resolution") or rec.get("root_cause"),
                "Recorded in DynBench pointer-only errata ledger.",
                payload_index=payload_index,
                leak_scan=leak_scan,
            )
            cids = [c for c in (rec.get("benchmark_ids") or []) if c in id_set]
            primary_cid = cids[0] if cids else (own_ids[0] if own_ids else "")
            for ref in rec.get("task_refs") or []:
                tid = str(ref.get("task_id") or "")
                key = (primary_cid, tid)
                if not tid or key in seen_ids:
                    continue
                seen_ids.add(key)
                disp = str(ref.get("disposition") or "excluded")
                notable.append({
                    "task_id": tid,
                    "catalog_id": primary_cid,
                    "bucket": bucket,
                    "status": disp,
                    "disposition": disp,
                    "diagnosis": diag,
                    "resolution_days": None,
                    "first_solver": None,
                    "errata_id": str(rec.get("id") or ""),
                })
                if len(notable) >= 12:
                    break
            if len(notable) >= 12:
                break

    return {
        "walkthrough": walkthrough,
        "notable_tasks": notable,
    }


def build_pipeline(
    status: list[dict],
    index_items: list[dict],
    accel: list[dict],
    errata: list[dict],
    sota: dict | None,
    coverage: dict | None = None,
    *,
    generated_at: str,
    entries: list[dict] | None = None,
) -> dict:
    """Language-independent lifecycle summary (``pipeline.json``, <= 20 KB); labels come from the site's ui.ts."""
    entry_cells = _entry_lifecycles(status, accel, sota, coverage)
    status_by_id = {r["benchmark_id"]: r for r in status}
    raw_by_id = {e["benchmark_id"]: e for e in (entries or []) if isinstance(e, dict) and e.get("benchmark_id")}
    fam_cells: dict[str, dict[str, dict]] = {}
    fam_meta: dict[str, dict] = {}
    family_of: dict[str, str] = {}
    for item in index_items:
        ids = _family_entry_ids(item, entry_cells)
        if not ids:
            continue
        fam_cells[item["id"]] = family_lifecycle([entry_cells[i] for i in ids])
        fam_meta[item["id"]] = item
        for cid in ids:
            family_of.setdefault(cid, item["id"])

    sota = sota or {}
    sota_benches = sota.get("benchmarks") or {}
    all_rows = [r for rows in (sota.get("tasks") or {}).values() for r in rows]
    by_status = Counter(str(r.get("status")) for r in all_rows)
    global_accel = [r for r in accel if ledgers.GLOBAL_TARGET in (r.get("benchmark_ids") or [])]

    pending_candidates = int(sota.get("pending_candidates") or 0)
    pending_benchmarks = int(sota.get("pending_benchmarks") or 0)
    if pending_candidates == 0 and sota_benches:
        pending_candidates = sum(
            int((bm.get("audit") or {}).get("pending_candidates") or 0)
            for bm in sota_benches.values()
            if isinstance(bm, dict)
        )
        pending_benchmarks = sum(
            1
            for bm in sota_benches.values()
            if isinstance(bm, dict) and int((bm.get("audit") or {}).get("pending_candidates") or 0) > 0
        )

    audited_strict_fails = sum(
        int((bm.get("audit") or {}).get("strict_dual_gate_fails") or 0)
        for bm in sota_benches.values()
        if isinstance(bm, dict)
    )
    audited_verified = sum(
        int((bm.get("audit") or {}).get("verified") or 0)
        for bm in sota_benches.values()
        if isinstance(bm, dict)
    )
    audited_excluded = sum(
        int((bm.get("audit") or {}).get("excluded") or 0)
        for bm in sota_benches.values()
        if isinstance(bm, dict)
    )

    stages: list[dict] = []
    for stage in LIFECYCLE_STAGES:
        reached = [cid for cid, cells in entry_cells.items() if cells[stage]["reached"]]
        row: dict[str, Any] = {
            "id": stage,
            "benchmarks": sum(1 for cells in fam_cells.values() if cells[stage]["reached"]),
            "entries": len(reached),
            "tasks": sum(entry_cells[cid][stage]["tasks"] for cid in reached),
        }
        if stage in LIFECYCLE_OPTIONAL:
            row["optional"] = True
        sub: dict[str, int] = {}
        if stage == "onboarded":
            sub = {"onboarded_total": len(status), "families_total": len(fam_cells)}
        elif stage == "optimized":
            sub = {"global_accel": len(global_accel)}
        elif stage == "evaluated":
            sub = {"screened": sum(1 for cid in reached if entry_cells[cid][stage].get("sub") == "screened")}
            cov_benches = (coverage or {}).get("benchmarks") if isinstance(coverage, dict) else None
            uncertified_eval = 0
            for st_row in status:
                if st_row.get("state") == "certified":
                    continue
                cid = st_row["benchmark_id"]
                cov_r = cov_benches.get(cid) if isinstance(cov_benches, dict) else None
                cov_src = cov_r if isinstance(cov_r, dict) else st_row
                scr = ((sota_benches.get(cid) or {}).get("screening") or {}) if isinstance(sota_benches.get(cid), dict) else {}
                if max(int(cov_src.get("tasks_tested") or 0), int(scr.get("scored") or 0)) > 0:
                    uncertified_eval += 1
            if uncertified_eval > 0:
                sub["uncertified_evaluated"] = uncertified_eval
        elif stage == "audited" and (audited_strict_fails or audited_excluded or audited_verified):
            sub = {
                "strict_dual_gate_fails": audited_strict_fails,
                "verified_0fn": audited_verified,
                "excluded": audited_excluded,
                "disputed": by_status.get("disputed", 0),
            }
        elif stage == "archived" and reached:
            sub = {
                "disputed": by_status.get("disputed", 0),
                "errata_records": len(errata),
                "accel_records": len(accel),
            }
        elif stage == "sota_fail":
            sub = {"open": by_status.get("active", 0), "graduated": by_status.get("graduated", 0)}
            if pending_candidates > 0:
                sub["pending_candidates"] = pending_candidates
                sub["pending_benchmarks"] = pending_benchmarks
        if sub:
            row["sub"] = sub
        stages.append(row)

    def tally(key_of) -> dict[str, list[int]]:
        out: dict[str, list[int]] = {}
        for fid, cells in fam_cells.items():
            key = key_of(fam_meta[fid])
            counts = out.setdefault(key, [0] * len(LIFECYCLE_STAGES))
            for i, stage in enumerate(LIFECYCLE_STAGES):
                counts[i] += 1 if cells[stage]["reached"] else 0
        return out

    by_tier = {t: [0] * len(LIFECYCLE_STAGES) for t in TIER_ORDER}
    by_tier.update(tally(lambda it: it.get("tier") or "T2"))
    by_area = dict(sorted(tally(lambda it: it.get("area") or "knowledge").items()))

    def days_of(r: dict) -> float:
        end = r.get("graduated_at") if r.get("status") == "graduated" else generated_at
        return round(_days_between(r.get("activated_at"), end) or 0.0, 1)

    open_rows = [r for r in all_rows if r.get("status") == "active"]
    longest = max(open_rows, key=days_of, default=None)
    graduated = [r for r in all_rows if r.get("status") == "graduated" and _parse_iso(r.get("graduated_at"))]
    graduated.sort(key=lambda r: (_parse_iso(r["graduated_at"]), str(r.get("task_id"))), reverse=True)
    solvers = Counter(
        label for r in graduated if (label := _public_model_label(r.get("first_solver")))
    )
    km = km_survival(all_rows, now=generated_at)

    # Aggregate 4-bucket problem/solution taxonomy across all tracked + onboarded benchmark families
    tax_solved_b, tax_solved_t, tax_grad_t = 0, 0, 0
    tax_blocked_b, tax_blocked_t = 0, 0
    tax_blocked_onboarded_t, tax_blocked_tracked_t = 0, 0
    tax_blocked_tracked, tax_blocked_onboarded, tax_unscored_infra = 0, 0, 0
    tax_cap_b, tax_cap_t, tax_cap_active, tax_cap_pending = 0, 0, 0, 0
    tax_defect_b, tax_defect_t, tax_defect_disputed, tax_defect_excluded = 0, 0, 0, 0
    for item in index_items:
        ids = _family_entry_ids(item, entry_cells)
        own_st = [status_by_id[cid] for cid in ids if cid in status_by_id]
        raw_own = [raw_by_id[cid] for cid in ids if cid in raw_by_id]
        ftax = _compute_family_taxonomy(
            stage=str(item.get("stage") or ""),
            rung=str(item.get("rung") or ""),
            blocker_reason=item.get("blocker_reason") if isinstance(item.get("blocker_reason"), dict) else None,
            tasks=item.get("tasks") if isinstance(item.get("tasks"), int) else None,
            tested=int(item.get("tested") or 0),
            entry_ids=ids,
            own_status=own_st,
            raw_own=raw_own,
            errata=errata,
            sota=sota,
        )
        ob_mask = _outcome_bucket_mask(ftax)
        if ob_mask & 1:
            tax_solved_b += 1
            tax_solved_t += ftax["solved"]["tasks"]
        tax_grad_t += ftax["solved"]["graduated"]

        b_info = ftax["unsolved_blocked"]
        if ob_mask & 2:
            tax_blocked_b += 1
            tax_blocked_t += b_info["tasks"]
            if item.get("stage") == "onboarded":
                tax_blocked_onboarded_t += b_info["tasks"]
            else:
                tax_blocked_tracked_t += b_info["tasks"]
            if b_info["is_blocked"]:
                if item.get("stage") == "onboarded":
                    tax_blocked_onboarded += 1
                else:
                    tax_blocked_tracked += 1
            tax_unscored_infra += b_info["unscored_or_infra_tasks"]

        c_info = ftax["unsolved_capability"]
        if ob_mask & 4:
            tax_cap_b += 1
            tax_cap_t += c_info["tasks"]
            tax_cap_active += c_info["active"]
            tax_cap_pending += c_info["pending_review"]

        d_info = ftax["unsolved_task_defect"]
        if ob_mask & 8:
            tax_defect_b += 1
            tax_defect_t += d_info["tasks"]
            tax_defect_disputed += d_info["disputed"]
            tax_defect_excluded += d_info["audited_excluded"]

    errata_kinds = Counter(ledgers.errata_kind(r.get("defect_category")) for r in errata)
    speedups = [x for x in (ledgers.speedup_x(r) for r in accel) if x is not None]
    hf_bundle = (sota.get("source") or {}).get("hf_bundle") if isinstance(sota.get("source"), dict) else None
    return {
        "schema": PIPELINE_SCHEMA,
        "generated_at": generated_at,
        "sota_published": bool(sota.get("published")),
        "hf_bundle": hf_bundle,
        "stages": stages,
        "outcome_taxonomy": {
            "solved": {
                "benchmarks": tax_solved_b,
                "tasks": tax_solved_t,
                "graduated": tax_grad_t,
                "median_resolution_days": km.get("median_days"),
            },
            "unsolved_blocked": {
                "benchmarks": tax_blocked_b,
                "tasks": tax_blocked_t,
                "onboarded_blocked_tasks": tax_blocked_onboarded_t,
                "tracked_blocked_tasks": tax_blocked_tracked_t,
                "blocked_benchmarks_tracked": tax_blocked_tracked,
                "blocked_benchmarks_onboarded": tax_blocked_onboarded,
                "unscored_or_infra_tasks": tax_unscored_infra,
            },
            "unsolved_capability": {
                "benchmarks": tax_cap_b,
                "tasks": tax_cap_t,
                "active": tax_cap_active,
                "pending_review": tax_cap_pending,
            },
            "unsolved_task_defect": {
                "benchmarks": tax_defect_b,
                "tasks": tax_defect_t,
                "disputed": tax_defect_disputed,
                "audited_excluded": tax_defect_excluded,
                "errata_records": len(errata),
            },
        },
        "by_tier": by_tier,
        "by_area": by_area,
        "evolution": {
            "open": by_status.get("active", 0),
            "graduated": by_status.get("graduated", 0),
            "disputed": by_status.get("disputed", 0),
            "retired": by_status.get("retired", 0),
            "pending_candidates": pending_candidates,
            "pending_benchmarks": pending_benchmarks,
            "km": km,
            "longest_open": {
                "family": family_of.get(str(longest.get("benchmark_id")), str(longest.get("benchmark_id"))),
                "task_id": str(longest.get("task_id") or ""),
                "days": days_of(longest),
            } if longest else None,
            "recent_graduations": [
                {
                    "family": family_of.get(str(r.get("benchmark_id")), str(r.get("benchmark_id"))),
                    "task_id": str(r.get("task_id") or ""),
                    "at": r.get("graduated_at"),
                    "days": days_of(r),
                    "solver": _public_model_label(r.get("first_solver")),
                }
                for r in graduated[:5]
            ],
            "first_solvers": [
                {"model": m, "count": n} for m, n in sorted(solvers.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
            ],
        },
        "ledger": {
            "errata": {
                "total": len(errata),
                "dynbench_fix": errata_kinds.get("dynbench_fix", 0),
                "upstream_defect": errata_kinds.get("upstream_defect", 0),
                "environment": errata_kinds.get("environment", 0),
                "latest_at": _latest(r.get("fixed_at") for r in errata),
            },
            "acceleration": {
                "total": len(accel),
                "global": len(global_accel),
                "max_speedup_x": max(speedups) if speedups else None,
                "latest_at": _latest(r.get("verified_at") for r in accel),
            },
        },
    }


def pipeline_lifecycle_counts(pipeline: dict) -> dict:
    """``manifest.counts.lifecycle``: per-stage family and task counts in ``LIFECYCLE_STAGES`` order."""
    stages = {s["id"]: s for s in pipeline.get("stages") or []}
    return {
        "benchmarks": [int((stages.get(s) or {}).get("benchmarks") or 0) for s in LIFECYCLE_STAGES],
        "tasks": [int((stages.get(s) or {}).get("tasks") or 0) for s in LIFECYCLE_STAGES],
    }


def build_benchmarks_index(
    status: list[dict],
    lifecycle: dict,
    inv_groups: list[dict],
    funnel: list[dict],
    lang: str,
    *,
    generated_at: str,
    workers: dict[str, list[dict]] | None = None,
    entries: list[dict] | None = None,
    capabilities: dict | None = None,
    accel: list[dict] | None = None,
    errata: list[dict] | None = None,
    sota: dict | None = None,
) -> dict:
    """Lightweight index of ALL benchmarks (onboarded + tracked) for fast scale-up to 1,000+ items.

    Each item carries ``lc`` (lifecycle bitmask, bit i = ``LIFECYCLE_STAGES[i]`` reached), ``ob`` (4-bit
    outcome bucket mask matching ``pipeline.outcome_taxonomy`` 1:1), and, when non-zero, ``sf: [open, graduated]``
    public SOTA-Fail counts. ``capabilities`` is accepted for call compatibility; the 6-layer hooks catalog lives
    in the overview feed only.
    """
    by_id = {r["benchmark_id"]: r for r in status}
    raw_by_id = {e["benchmark_id"]: e for e in (entries or []) if isinstance(e, dict) and e.get("benchmark_id")}
    workers = workers or {}
    errata_list = list(errata or [])
    entry_cells = _entry_lifecycles(status, accel, sota)
    sota_tasks = (sota or {}).get("tasks") or {}

    def lifecycle_fields(item: dict) -> dict:
        ids = _family_entry_ids(item, entry_cells)
        out: dict[str, Any] = {"lc": lifecycle_mask(family_lifecycle([entry_cells[i] for i in ids])) if ids else 0}
        own_st = [by_id[i] for i in ids if i in by_id]
        raw_own = [raw_by_id[i] for i in ids if i in raw_by_id]
        ftax = _compute_family_taxonomy(
            stage=str(item.get("stage") or ""),
            rung=str(item.get("rung") or ""),
            blocker_reason=item.get("blocker_reason") if isinstance(item.get("blocker_reason"), dict) else None,
            tasks=item.get("tasks") if isinstance(item.get("tasks"), int) else None,
            tested=int(item.get("tested") or 0),
            entry_ids=ids,
            own_status=own_st,
            raw_own=raw_own,
            errata=errata_list,
            sota=sota,
        )
        out["ob"] = _outcome_bucket_mask(ftax)
        rows = [r for i in ids for r in sota_tasks.get(i) or []]
        sf = [sum(1 for r in rows if r.get("status") == "active"), sum(1 for r in rows if r.get("status") == "graduated")]
        if any(sf):
            out["sf"] = sf
        return out

    def pick(ids: list[str] | None) -> list[dict]:
        return [by_id[i] for i in (ids or []) if i in by_id]

    def pick_raw(ids: list[str] | None) -> list[dict]:
        return [raw_by_id[i] for i in (ids or []) if i in raw_by_id]

    def worker_refs(*ids: str | None) -> list[dict]:
        seen: set[tuple[str, str]] = set()
        out: list[dict] = []
        for ident in ids:
            if not ident:
                continue
            for w in workers.get(ident) or []:
                key = (str(w.get("wave")), str(w.get("id")))
                if key not in seen:
                    seen.add(key)
                    out.append(w)
        return out

    def _best_rate_for(own_status: list[dict]) -> dict | None:
        per: dict[str, dict[str, int]] = {}
        for row in own_status:
            for m in row.get("tested_models") or []:
                label = _public_model_label(m.get("model")) if isinstance(m, dict) else ""
                if not label:
                    continue
                agg = per.setdefault(label, {"tasks": 0, "passed": 0})
                agg["tasks"] += int(m.get("tasks") or 0)
                agg["passed"] += int(m.get("passed") or 0)
        rated = [{"model": k, "tasks": v["tasks"], "passed": v["passed"]} for k, v in per.items() if v["tasks"] > 0]
        if not rated:
            return None
        best = max(rated, key=lambda m: (m["passed"] / m["tasks"], m["tasks"], m["model"]))
        return {
            "model": best["model"],
            "rate": round(best["passed"] / best["tasks"], 4),
            "passed": best["passed"],
            "n": best["tasks"],
        }

    items: list[dict] = []
    for group in inv_groups:
        for b in group.get("items") or []:
            if b.get("status") != "integrated":
                continue
            own = pick(b.get("catalog"))
            raw_own = pick_raw(b.get("catalog"))
            tasks = sum(int(e.get("tasks") or 0) for e in own)
            tested = sum(min(int(e.get("tasks_tested") or 0), int(e.get("tasks") or e.get("tasks_tested") or 0)) for e in own)
            cov = "full" if own and all(e.get("coverage") == "full" for e in own) else ("partial" if tested > 0 else "none")
            rung, blocker_reason = _derive_onboarded_rung(b["id"], own, raw_own, lang)
            item: dict[str, Any] = {
                "id": b["id"],
                "name": b["name"],
                "rung": rung,
                "stage": "onboarded",
                "dispatch": "done",
                "area": group.get("id") or (own[0]["area"] if own else "knowledge") or "knowledge",
                "year": b.get("year"),
                "tasks": tasks or b.get("tasks") or None,
                "level": max((int(e.get("level") or 0) for e in own), default=0),
                "coverage": cov,
                "tested": tested,
                "access": None,
                "kind": own[0]["task_kind"] if own else None,
                "priority": None,
                "tier": _tier_of(b, "T1"),
                "license_class": _primary_license_class(own),
                "certified_count": sum(1 for e in own if e.get("state") == "certified"),
                "entry_count": len(own),
                "entry_ids": [e["benchmark_id"] for e in own],
                "models_summary": _models_summary(own),
                "best_rate": _best_rate_for(own),
            }
            if blocker_reason:
                item["blocker_reason"] = blocker_reason
            item.update(lifecycle_fields(item))
            refs = worker_refs(b["id"], *(b.get("catalog") or []))
            if refs:
                item["workers"] = refs
            items.append(item)

    for raw in lifecycle.get("items") or []:
        own = pick(raw.get("catalog"))
        lic = raw.get("license")
        rung, blocker_reason = _derive_tracked_rung(raw, lang)
        item = {
            "id": raw["id"],
            "name": raw["name"],
            "rung": rung,
            "stage": raw["stage"],
            "dispatch": raw.get("dispatch") or "research",
            "area": raw["area"],
            "year": raw.get("year"),
            "tasks": raw.get("tasks"),
            "level": -1,
            "coverage": "none",
            "tested": 0,
            "access": raw.get("access"),
            "kind": raw.get("kind"),
            "priority": raw.get("priority"),
            "tier": _tier_of(raw, "T2"),
            "license_class": board.license_bucket(lic) if lic else (_primary_license_class(own) if own else "unknown"),
            "certified_count": sum(1 for e in own if e.get("state") == "certified"),
            "entry_count": len(own),
            "entry_ids": [e["benchmark_id"] for e in own],
            "models_summary": _models_summary(own),
            "best_rate": None,
        }
        if blocker_reason:
            item["blocker_reason"] = blocker_reason
        item.update(lifecycle_fields(item))
        refs = worker_refs(raw["id"], *(raw.get("catalog") or []))
        if refs:
            item["workers"] = refs
        items.append(item)

    stage_counts = {s: sum(1 for it in items if it["stage"] == s) for s in STAGE_ORDER}
    tier_counts = {t: sum(1 for it in items if it.get("tier") == t) for t in TIER_ORDER}
    rung_counts = _rung_counts(items)
    t0_rung_counts = _rung_counts(items, tier="T0")
    dispatch_counts: dict[str, int] = {}
    for it in items:
        key = str(it["dispatch"]).split(":")[0]
        dispatch_counts[key] = dispatch_counts.get(key, 0) + 1

    ops_cfg = _load_ops_config(None, lang)
    ops_health = _build_ops_health(status, items, None)

    return {
        "schema": INDEX_SCHEMA,
        "lang": lang,
        "generated_at": generated_at,
        "ops_config": ops_cfg,
        "ops_health": ops_health,
        "rung_labels": RUNG_LABELS.get(lang, RUNG_LABELS["zh"]),
        "blocker_labels": BLOCKER_LABELS.get(lang, BLOCKER_LABELS["zh"]),
        "lifecycle_labels": LIFECYCLE_LABELS.get(lang, LIFECYCLE_LABELS["zh"]),
        "stages": lifecycle.get("stages") or {},
        "tiers": lifecycle.get("tiers") or {},
        "access": lifecycle.get("access") or {},
        "new_kinds": lifecycle.get("new_kinds") or {},
        "funnel": funnel,
        "counts": {
            "total": len(items),
            "onboarded": stage_counts.get("onboarded", 0),
            "catalog_entries": len(status),
            "certified": sum(1 for r in status if r.get("state") == "certified"),
            "tasks_total": sum(int(r.get("tasks") or 0) for r in status),
            "rungs": rung_counts,
            "t0_rungs": t0_rung_counts,
            "stages": stage_counts,
            "tiers": tier_counts,
            "levels": [sum(1 for r in status if r.get("level") == lvl) for lvl in range(5)],
            "coverage": [sum(1 for r in status if r.get("coverage") == c) for c in ("none", "partial", "full")],
            "dispatch": dispatch_counts,
            "audited": sum(1 for it in items if int(it.get("lc") or 0) & (1 << 3)),
            "sota_active": sum(int((it.get("sf") or [0, 0])[0]) for it in items if it.get("sf")),
        },
        "items": items,
    }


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


def _entry_detail(r: dict, cat: dict | None) -> dict:
    cat = cat or {}
    clean_tested = [
        {**m, "model": _public_model_label(m.get("model"))}
        if isinstance(m, dict) and m.get("model")
        else m
        for m in (r.get("tested_models") or [])
    ]
    clean_models = [_public_model_label(m) for m in (r.get("models") or []) if _public_model_label(m)]
    clean_judge = _public_model_label(r.get("judge")) or None
    return {
        "id": r["benchmark_id"],
        "kind": r["task_kind"],
        "provenance": r.get("provenance"),
        "area": r.get("area"),
        "tasks": r.get("tasks"),
        "state": r["state"],
        "reasons": r.get("reasons") or [],
        "level": r["level"],
        "coverage": r["coverage"],
        "tested": r.get("tasks_tested") or 0,
        "tested_models": clean_tested,
        "certified_at": r.get("certified_at"),
        "models": clean_models,
        "judge": clean_judge,
        "license": r.get("license"),
        "license_class": r.get("license_class") or "unknown",
        "tracked": bool(r.get("tracked")),
        "smoke": r.get("smoke"),
        "upstream": _normalize_upstream(cat.get("upstream")),
        "revision": cat.get("revision"),
        "selection": cat.get("selection"),
    }


_SHOWCASE_STATUS_ORDER = {"active": 0, "graduated": 1, "disputed": 2, "retired": 3}


def _showcase_task_row(
    row: dict,
    *,
    family_id: str,
    area: str,
    license_spdx: str | None,
    license_class: str,
    upstream_url: str | None,
    bench_snap: dict | None,
) -> dict[str, Any]:
    """Build one strictly whitelisted ``ShowcaseTask`` (L0 pointer + forensics, D2=A)."""
    cid = str(row.get("benchmark_id") or "")
    tid = str(row.get("task_id") or "")
    key = str(row.get("canonical_key") or f"{cid}/{tid}")
    status = str(row.get("status") or "")
    if status not in PUBLIC_SOTA_STATES:
        raise ValueError(f"ShowcaseTask {key}: status {status!r} is not public")
    review_state = "disputed" if status == "disputed" else "signed_off"
    failure_mode = str(row.get("failure_mode") or row.get("failure_category") or (
        "upstream_defect" if status == "disputed" else "capability"
    ))
    raw_diag = row.get("diagnosis")
    diagnosis: dict[str, str] | None = None
    if isinstance(raw_diag, dict) and isinstance(raw_diag.get("zh"), str) and isinstance(raw_diag.get("en"), str):
        diagnosis = {"zh": raw_diag["zh"], "en": raw_diag["en"]}

    models_out: list[dict[str, Any]] = []
    for item in row.get("model_outcomes") or []:
        if not isinstance(item, dict):
            continue
        mlabel = _public_model_label(item.get("model"))
        if not mlabel:
            continue
        models_out.append({
            "model": mlabel,
            "attempts": max(0, int(item.get("attempts") or 0)),
            "passed": max(0, int(item.get("passed") or 0)),
            "scored": max(0, int(item.get("scored") or 0)),
            "truncated": max(0, int(item.get("truncated") or 0)),
        })

    snap = bench_snap or {}
    scr = snap.get("screening") if isinstance(snap.get("screening"), dict) else {}
    aud = snap.get("audit") if isinstance(snap.get("audit"), dict) else {}
    graduated_at = row.get("graduated_at") if status == "graduated" else None
    first_solver = _public_model_label(row.get("first_solver")) or None
    out: dict[str, Any] = {
        "key": key,
        "family_id": family_id,
        "catalog_id": cid,
        "task_id": tid,
        "revision_short": str(row.get("revision_hash") or "")[:12],
        "status": status,
        "review_state": review_state,
        "area": area or str(row.get("area") or "knowledge"),
        "failure_mode": failure_mode,
        "diagnosis": diagnosis,
        "models": models_out,
        "audit": {
            "screened_at": scr.get("screened_at"),
            "audited_at": aud.get("audited_at"),
            "activated_at": row.get("activated_at"),
            "graduated_at": graduated_at,
            "first_solver": first_solver,
            "review_ref": row.get("review_ref"),
            "errata_id": row.get("errata_id"),
        },
        "license": {
            "spdx": license_spdx,
            "class": license_class or "unknown",
            "preview": False,
        },
        "upstream": {
            "url": upstream_url,
            "row_url": row.get("upstream_row_url"),
        },
        "excerpt": None,
        "console": f"dynbench data pull --select {cid} && dynbench console --task {key}",
    }
    extra = sorted(set(out) - PUBLIC_SHOWCASE_KEYS)
    if extra:
        raise ValueError(f"ShowcaseTask {key}: non-whitelisted keys {extra}")
    ledgers.check_payload_keys(out, table="sota-fail/index.json")
    return out


def build_sota_showcase(
    sota: dict | None,
    status: list[dict],
    catalog: list[dict],
    inv_groups_zh: list[dict],
    inv_groups_en: list[dict] | None = None,
    *,
    entries: list[dict] | None = None,
    errata: list[dict] | None = None,
    generated_at: str,
) -> dict[str, Any]:
    """Dedicated SOTA-Fail showcase index (``site/public/data/sota-fail/index.json``, schema v1)."""
    del errata  # errata_id is already linked per task row in results/sota/tasks/*.jsonl
    sota = sota or {}
    status_by_id = {r["benchmark_id"]: r for r in status}
    cat_by_id = {c["benchmark_id"]: c for c in catalog}
    raw_by_id = {e["benchmark_id"]: e for e in (entries or []) if isinstance(e, dict) and e.get("benchmark_id")}
    en_inv_by_id = {
        b["id"]: b
        for g in (inv_groups_en or inv_groups_zh)
        for b in g.get("items") or []
        if b.get("status") == "integrated"
    }
    cid_meta: dict[str, dict[str, Any]] = {}
    for g_zh in inv_groups_zh:
        area_id = str(g_zh.get("id") or "knowledge")
        for b_zh in g_zh.get("items") or []:
            if b_zh.get("status") != "integrated":
                continue
            fid = str(b_zh["id"])
            b_en = en_inv_by_id.get(fid, b_zh)
            for cid in b_zh.get("catalog") or []:
                cid_meta[str(cid)] = {
                    "family_id": fid,
                    "name_zh": str(b_zh.get("name") or fid),
                    "name_en": str(b_en.get("name") or b_zh.get("name") or fid),
                    "area": area_id,
                    "fallback_upstream": b_zh.get("upstream"),
                }

    sota_benches = sota.get("benchmarks") or {}
    showcase_rows: list[dict[str, Any]] = []
    for cid, rows in sorted((sota.get("tasks") or {}).items()):
        meta = cid_meta.get(cid) or {"family_id": cid, "name_zh": cid, "name_en": cid, "area": "knowledge"}
        st_row = status_by_id.get(cid) or {}
        cat_row = cat_by_id.get(cid) or {}
        raw_row = raw_by_id.get(cid) or {}
        tracked = raw_row.get("_upstream") or {}
        up_url = (
            _normalize_upstream(cat_row.get("upstream"))
            or _normalize_upstream(tracked.get("location"))
            or _normalize_upstream(meta.get("fallback_upstream"))
        )
        lic_spdx = st_row.get("license") or cat_row.get("license")
        lic_class = str(st_row.get("license_class") or (board.license_bucket(lic_spdx) if lic_spdx else "unknown"))
        bench_snap = sota_benches.get(cid) if isinstance(sota_benches.get(cid), dict) else None
        for row in rows:
            if row.get("status") not in PUBLIC_SOTA_STATES:
                continue
            showcase_rows.append(
                _showcase_task_row(
                    row,
                    family_id=meta["family_id"],
                    area=meta["area"],
                    license_spdx=lic_spdx,
                    license_class=lic_class,
                    upstream_url=up_url,
                    bench_snap=bench_snap,
                )
            )

    # Counts
    counts = {
        "active": sum(1 for r in showcase_rows if r["status"] == "active"),
        "candidate_verified": 0,
        "graduated": sum(1 for r in showcase_rows if r["status"] == "graduated"),
        "disputed": sum(1 for r in showcase_rows if r["status"] == "disputed"),
    }

    # Facets
    bench_agg: dict[str, dict[str, Any]] = {}
    area_agg: dict[str, dict[str, Any]] = {}
    mode_counts: Counter[str] = Counter()
    for r in showcase_rows:
        fid = r["family_id"]
        cid = r["catalog_id"]
        meta = cid_meta.get(cid) or {"name_zh": fid, "name_en": fid}
        ba = bench_agg.setdefault(fid, {
            "id": fid,
            "catalog_id": cid,
            "name": meta["name_en"],
            "name_i18n": {"zh": meta["name_zh"], "en": meta["name_en"]},
            "area": r["area"],
            "n": 0,
            "active": 0,
            "graduated": 0,
            "disputed": 0,
        })
        ba["n"] += 1
        if r["status"] in ("active", "graduated", "disputed"):
            ba[r["status"]] += 1

        aa = area_agg.setdefault(r["area"], {"id": r["area"], "n": 0, "active": 0, "disputed": 0})
        aa["n"] += 1
        if r["status"] == "active":
            aa["active"] += 1
        elif r["status"] == "disputed":
            aa["disputed"] += 1

        mode_counts[r["failure_mode"]] += 1

    active_by_fid = {fid: info["active"] for fid, info in bench_agg.items()}
    showcase_rows.sort(
        key=lambda r: (
            _SHOWCASE_STATUS_ORDER.get(r["status"], 9),
            -active_by_fid.get(r["family_id"], 0),
            r["family_id"],
            r["task_id"],
        )
    )

    facets_benchmarks = sorted(bench_agg.values(), key=lambda x: (-x["active"], -x["n"], x["id"]))
    facets_areas = sorted(area_agg.values(), key=lambda x: (-x["active"], -x["n"], x["id"]))
    facets_modes = [{"id": m, "n": n} for m, n in sorted(mode_counts.items(), key=lambda kv: (-kv[1], kv[0]))]

    # Spotlight: top 3 benchmarks with the most active SOTA-Fails + example task & diagnosis
    spotlight: list[dict[str, Any]] = []
    for binfo in [b for b in facets_benchmarks if b["active"] > 0][:3]:
        ex = next(
            (r for r in showcase_rows if r["family_id"] == binfo["id"] and r["status"] == "active"),
            None,
        )
        spotlight.append({
            "id": binfo["id"],
            "catalog_id": binfo["catalog_id"],
            "name": binfo["name"],
            "name_i18n": binfo["name_i18n"],
            "area": binfo["area"],
            "active": binfo["active"],
            "graduated": binfo["graduated"],
            "disputed": binfo["disputed"],
            "example_task_id": ex["task_id"] if ex else None,
            "example_key": ex["key"] if ex else None,
            "example_diagnosis": ex["diagnosis"] if ex else None,
        })

    src = sota.get("source") if isinstance(sota.get("source"), dict) else {}
    panel_models = [
        _public_model_label(m) for m in (src.get("panel_models") or []) if _public_model_label(m)
    ]
    if not panel_models:
        inferred = sorted({m["model"] for r in showcase_rows for m in r.get("models") or []})
        panel_models = inferred[:2]

    doc: dict[str, Any] = {
        "schema": SOTA_SHOWCASE_SCHEMA,
        "generated_at": generated_at,
        "panel": {
            "models": panel_models,
            "fingerprint": src.get("panel_fingerprint"),
            "min_attempts": src.get("min_attempts") or 1,
        },
        "counts": counts,
        "facets": {
            "benchmarks": facets_benchmarks,
            "areas": facets_areas,
            "failure_modes": facets_modes,
        },
        "spotlight": spotlight,
        "tasks": showcase_rows,
    }
    ledgers.check_payload_keys(doc, table="sota-fail/index.json")
    return doc


def _status_pill_for(
    *,
    stage: str,
    rung: str,
    audited: bool,
    active: int,
    disputed: int,
) -> dict[str, str]:
    """One concise hero status pill replacing the 6-stage lifecycle rail on detail pages."""
    if stage != "onboarded":
        tone = "amber" if rung == "blocked" else "slate"
        return {
            "zh": RUNG_LABELS["zh"].get(rung, rung),
            "en": RUNG_LABELS["en"].get(rung, rung),
            "tone": tone,
        }
    if audited:
        if active > 0:
            zh = f"已审计 · {active} 题 SOTA-Fail" + (f" · {disputed} 争议" if disputed else "")
            en = f"Audited · {active} SOTA-Fail" + (f" · {disputed} disputed" if disputed else "")
            return {"zh": zh, "en": en, "tone": "rose"}
        if disputed > 0:
            return {
                "zh": f"已审计 · 无 SOTA-Fail · {disputed} 争议",
                "en": f"Audited · 0 SOTA-Fail · {disputed} disputed",
                "tone": "amber",
            }
        return {"zh": "已审计 · 无 SOTA-Fail", "en": "Audited · 0 SOTA-Fail", "tone": "emerald"}
    if rung == "certified":
        return {"zh": "已认证", "en": "Certified", "tone": "emerald"}
    if rung == "blocked":
        return {"zh": "受阻", "en": "Blocked", "tone": "amber"}
    return {
        "zh": RUNG_LABELS["zh"].get(rung, rung),
        "en": RUNG_LABELS["en"].get(rung, rung),
        "tone": "slate",
    }


def _empty_reason_for(
    *,
    stage: str,
    tested: int,
    active: int,
    disputed: int,
    audits: list[dict[str, Any]],
) -> dict[str, str] | None:
    """Honest one-line explanation shown when a benchmark has 0 active SOTA-Fail tasks."""
    if active > 0:
        return None
    if stage != "onboarded":
        return {
            "zh": "本基准尚未完成接入与模型评测，暂无 SOTA-Fail 题。",
            "en": "This benchmark is tracked and not yet onboarded or evaluated, so it has no SOTA-Fail tasks.",
        }
    if audits:
        strict_fails = sum(int(a.get("strict_dual_gate_fails") or 0) for a in audits)
        excluded = sum(int(a.get("excluded") or 0) for a in audits)
        cls_totals = Counter()
        for a in audits:
            ex_cls = a.get("excluded_by_class")
            if isinstance(ex_cls, dict):
                for ck, cv in ex_cls.items():
                    cls_totals[ck] += int(cv or 0)
        if strict_fails == 0 and disputed == 0:
            return {
                "zh": "本基准已完成双门 0%-FN 审计，未发现双前沿模型共同失败题，暂无 SOTA-Fail 题。",
                "en": "0%-FN dual-gate audit complete with zero unanimous frontier failures, so no SOTA-Fail tasks remain.",
            }
        trunc = cls_totals.get("truncation", 0)
        if trunc > 0 and trunc == excluded and disputed == 0:
            return {
                "zh": f"本基准暂无 SOTA-Fail 题 · {trunc} 道双门共同失败均因输出截断被排除，未计入有效能力题。",
                "en": f"No SOTA-Fail tasks · all {trunc} dual-gate failures were excluded for output truncation.",
            }
        zh_parts: list[str] = []
        en_parts: list[str] = []
        class_labels = [
            ("truncation", "输出截断", "output truncation"),
            ("upstream_defect", "上游题目缺陷", "upstream task defects"),
            ("grader", "评分器或裁判假阴性", "grader or judge false negatives"),
            ("extraction", "答案抽取偏差", "answer-extraction mismatches"),
            ("environment", "环境或超时异常", "environment or timeout errors"),
        ]
        for key, zh_lbl, en_lbl in class_labels:
            cnt = cls_totals.get(key, 0)
            if cnt > 0:
                zh_parts.append(f"{cnt} 道{zh_lbl}")
                en_parts.append(f"{cnt} {en_lbl}")
        if disputed > 0 and not cls_totals.get("upstream_defect"):
            zh_parts.append(f"{disputed} 道争议坏题")
            en_parts.append(f"{disputed} disputed defects")
        if zh_parts:
            return {
                "zh": f"本基准暂无有效 SOTA-Fail 题 · {strict_fails} 道双门共同失败经 0%-FN 核查均被排除：{'、'.join(zh_parts)}。",
                "en": f"No active SOTA-Fail tasks · all {strict_fails} dual-gate failures were excluded in 0%-FN audit: {', '.join(en_parts)}.",
            }
        return {
            "zh": f"本基准暂无有效 SOTA-Fail 题 · {strict_fails} 道双门共同失败经 0%-FN 核查均未确认属于真实能力短板。",
            "en": f"No active SOTA-Fail tasks · none of the {strict_fails} dual-gate failures were confirmed as capability failures in 0%-FN audit.",
        }
    if tested > 0:
        return {
            "zh": "本基准已完成覆盖率评测，尚未进入冻结双门 0%-FN 筛题审计。",
            "en": "Coverage evaluation is recorded, pending frozen dual-gate 0%-FN screening and audit.",
        }
    return {
        "zh": "本基准已接入并等待冻结双门面板评测，暂无 SOTA-Fail 题。",
        "en": "Onboarded and awaiting frozen dual-gate panel evaluation, so no SOTA-Fail tasks yet.",
    }


def build_benchmark_detail_bundles(
    status: list[dict],
    catalog: list[dict],
    lifecycle_zh: dict,
    lifecycle_en: dict,
    inv_groups_zh: list[dict],
    inv_groups_en: list[dict],
    *,
    workers: dict[str, list[dict]] | None = None,
    entries: list[dict] | None = None,
    capabilities: dict | None = None,
    accel: list[dict] | None = None,
    errata: list[dict] | None = None,
    sota: dict | None = None,
    generated_at: str | None = None,
    repo_head: str | None = None,
    repo_url: str | None = None,
    root: Path | None = None,
    leak_scan: Any = None,
) -> tuple[dict[str, dict], dict[str, dict], dict[str, dict]]:
    """Build v3 slim core benchmark details + lazy ``.protocol.json`` and ``.engineering.json`` siblings.

    Returns ``(cores, protocols, engineerings)`` keyed by benchmark family id.
    """
    del capabilities  # 6-layer hooks catalog lives in overview feed only (v3 drops per-benchmark recipe)
    base = Path(root if root is not None else REPO_ROOT)
    status_by_id = {r["benchmark_id"]: r for r in status}
    cat_by_id = {c["benchmark_id"]: c for c in catalog}
    raw_by_id = {e["benchmark_id"]: e for e in (entries or []) if isinstance(e, dict) and e.get("benchmark_id")}
    workers = workers or {}
    accel = list(accel or [])
    errata = list(errata or [])
    now = generated_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    repo = repo_url if repo_url is not None else _repo_url(base)
    entry_cells = _entry_lifecycles(status, accel, sota)
    provenance = {"generated_at": now, "repo_head": repo_head, "feeds_version": FEEDS_VERSION}
    global_accel_count = sum(1 for r in accel if ledgers.GLOBAL_TARGET in (r.get("benchmark_ids") or []))
    sota_benches = (sota or {}).get("benchmarks") or {}
    sota_tasks_map = (sota or {}).get("tasks") or {}

    def _load_json_quiet(path: Path | None) -> dict | None:
        if path is None or not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def pick_entries(ids: list[str] | None) -> list[dict]:
        return [_entry_detail(status_by_id[i], cat_by_id.get(i)) for i in (ids or []) if i in status_by_id]

    def pick_status(ids: list[str] | None) -> list[dict]:
        return [status_by_id[i] for i in (ids or []) if i in status_by_id]

    def pick_raw(ids: list[str] | None) -> list[dict]:
        return [raw_by_id[i] for i in (ids or []) if i in raw_by_id]

    def worker_refs(*ids: str | None) -> list[dict]:
        seen: set[tuple[str, str]] = set()
        out: list[dict] = []
        for ident in ids:
            if not ident:
                continue
            for w in workers.get(ident) or []:
                key = (str(w.get("wave")), str(w.get("id")))
                if key not in seen:
                    seen.add(key)
                    out.append(w)
        return out

    def _best_kpi(screening_block: dict) -> dict | None:
        per_model = (screening_block.get("coverage") or {}).get("per_model") or []
        rated = [m for m in per_model if int(m.get("tasks") or 0) > 0]
        if not rated:
            return None
        best = max(rated, key=lambda m: (m["passed"] / m["tasks"], m["tasks"], m["model"]))
        return {
            "model": best["model"],
            "rate": round(best["passed"] / best["tasks"], 4),
            "passed": int(best["passed"]),
            "n": int(best["tasks"]),
            "ci95": _wilson_ci95(int(best["passed"]), int(best["tasks"])),
        }

    en_inv_by_id = {
        b["id"]: (b, g)
        for g in inv_groups_en
        for b in g.get("items") or []
        if b.get("status") == "integrated"
    }
    en_trk_by_id = {i["id"]: i for i in lifecycle_en.get("items") or []}

    cores: dict[str, dict] = {}
    protocol_docs: dict[str, dict] = {}
    engineering_docs: dict[str, dict] = {}

    def _build_family(
        *,
        bid: str,
        name_zh: str,
        name_en: str,
        integrated: bool,
        tier: str,
        area: str,
        year: Any,
        stage: str,
        rung: str,
        blocker_zh: dict | None,
        blocker_en: dict | None,
        note_zh: str,
        note_en: str,
        ids: list[str],
        own: list[dict],
        own_status: list[dict],
        raw_own: list[dict],
        tasks: int | None,
        tested: int,
        license_: str | None,
        license_class: str,
        fallback_upstream: str | None = None,
        fallback_location: str | None = None,
        catalog_for_workers: list[str] | None = None,
    ) -> None:
        counted = [i for i in ids if i in entry_cells] if integrated else []
        own_ids = ids if integrated else []
        stages = family_lifecycle([entry_cells[i] for i in counted]) if counted else _empty_lifecycle()
        family_payload_index: set[int] = set()
        protocols: list[dict[str, Any]] = []
        if integrated:
            for raw_ent in raw_own:
                cid = str(raw_ent.get("benchmark_id") or "")
                tpath = board._resolve_tasks_file(base, raw_ent)
                is_local = bool(tpath is not None and tpath.is_file())
                strings, pkeys = _iter_task_strings(tpath) if is_local else ([], set())
                pidx = build_token_ngram_index(strings) if strings else set()
                family_payload_index.update(pidx)
                cert_rec = _load_json_quiet(base / board.RECORDS / f"{cid}.json") if cid else None
                src_json = _load_json_quiet(base / raw_ent["source"]) if raw_ent.get("source") else None
                st_row = status_by_id.get(cid) or {}
                ent_lc = str(st_row.get("license_class") or license_class)
                protocols.append(
                    build_protocol(
                        raw_ent,
                        cert_rec,
                        src_json,
                        tpath,
                        ent_lc,
                        root=base,
                        leak_scan=leak_scan,
                        errata_recs=errata,
                        payload_index=pidx,
                        payload_keys=pkeys,
                        local_available=is_local,
                    )
                )
            if family_payload_index:
                for ent_row in own:
                    sel = ent_row.get("selection")
                    if isinstance(sel, str) and sel and has_token_overlap(sel, family_payload_index):
                        ent_row["selection"] = None

        taxonomy = _compute_family_taxonomy(
            stage=stage,
            rung=rung,
            blocker_reason=blocker_zh,
            tasks=tasks if isinstance(tasks, int) else None,
            tested=tested,
            entry_ids=own_ids,
            own_status=own_status if integrated else [],
            raw_own=raw_own if integrated else [],
            errata=errata,
            sota=sota,
        )
        ident_full = _identity_block(
            tier,
            license_,
            license_class,
            raw_own if integrated else [],
            [cat_by_id[i] for i in own_ids if i in cat_by_id],
            fallback_upstream=fallback_upstream,
            fallback_location=fallback_location,
            payload_index=family_payload_index or None,
        )
        full_cli = _build_cli(own_ids, raw_own) if integrated else None
        screening = _screening_block(own_status if integrated else [], own_ids, sota)
        ledger = _ledger_block(own_ids, accel, errata, repo, payload_index=family_payload_index or None)

        # Build ShowcaseTask rows for this family (ordered active -> graduated -> disputed -> retired)
        family_sota_rows: list[dict[str, Any]] = []
        for cid in own_ids:
            st_row = status_by_id.get(cid) or {}
            cat_row = cat_by_id.get(cid) or {}
            raw_row = raw_by_id.get(cid) or {}
            tracked = raw_row.get("_upstream") or {}
            up_url = (
                _normalize_upstream(cat_row.get("upstream"))
                or _normalize_upstream(tracked.get("location"))
                or _normalize_upstream(fallback_upstream)
            )
            lic_spdx = st_row.get("license") or cat_row.get("license") or license_
            lic_cls = str(st_row.get("license_class") or license_class or "unknown")
            bench_snap = sota_benches.get(cid) if isinstance(sota_benches.get(cid), dict) else None
            for r in sota_tasks_map.get(cid) or []:
                if r.get("status") not in PUBLIC_SOTA_STATES:
                    continue
                family_sota_rows.append(
                    _showcase_task_row(
                        r,
                        family_id=bid,
                        area=area,
                        license_spdx=lic_spdx,
                        license_class=lic_cls,
                        upstream_url=up_url,
                        bench_snap=bench_snap,
                    )
                )
        family_sota_rows.sort(
            key=lambda r: (_SHOWCASE_STATUS_ORDER.get(r["status"], 9), r["task_id"])
        )
        active_n = sum(1 for r in family_sota_rows if r["status"] == "active")
        grad_n = sum(1 for r in family_sota_rows if r["status"] == "graduated")
        disp_n = sum(1 for r in family_sota_rows if r["status"] == "disputed")
        retired_n = sum(1 for r in family_sota_rows if r["status"] == "retired")
        audits = [
            (sota_benches.get(cid) or {}).get("audit")
            for cid in own_ids
            if isinstance((sota_benches.get(cid) or {}).get("audit"), dict)
        ]
        cand_n = sum(int(a.get("pending_candidates") or 0) for a in audits)
        audited = bool((stages.get("audited") or {}).get("reached")) or bool(audits)

        up_full = ident_full.get("upstream") if isinstance(ident_full.get("upstream"), dict) else None
        lean_upstream = (
            {"url": up_full.get("url"), "revision_short": up_full.get("revision_short")}
            if up_full and (up_full.get("url") or up_full.get("revision_short"))
            else None
        )
        lean_blocker = (
            {
                "zh": str(blocker_zh.get("detail") or blocker_zh.get("label") or ""),
                "en": str((blocker_en or blocker_zh).get("detail") or (blocker_en or blocker_zh).get("label") or ""),
            }
            if isinstance(blocker_zh, dict)
            else None
        )
        has_protocol = bool(integrated and (protocols or full_cli))
        has_engineering = bool(integrated)

        cores[bid] = {
            "schema": DETAIL_SCHEMA_V3,
            "id": bid,
            "name": name_zh,
            "name_i18n": {"zh": name_zh, "en": name_en},
            "tier": tier,
            "area": area,
            "year": year,
            "stage": stage,
            "rung": rung,
            "entry_ids": own_ids,
            "status_pill": _status_pill_for(
                stage=stage, rung=rung, audited=audited, active=active_n, disputed=disp_n
            ),
            "identity": {
                "note": {"zh": note_zh, "en": note_en},
                "upstream": lean_upstream,
                "license": {
                    "spdx": ident_full.get("license"),
                    "class": ident_full.get("license_class"),
                    "pointer_only": bool(ident_full.get("pointer_only")),
                },
                "blocker": lean_blocker,
            },
            "kpis": {
                "tasks": tasks,
                "tested": tested,
                "best": _best_kpi(screening) if integrated else None,
                "sota": {
                    "active": active_n,
                    "candidate": cand_n,
                    "disputed": disp_n,
                    "graduated": grad_n,
                },
                "errata": len(ledger["errata"]),
            },
            "featured_tasks": family_sota_rows[:6],
            "featured_total": {"active": active_n, "graduated": grad_n, "disputed": disp_n},
            "empty_reason": _empty_reason_for(
                stage=stage, tested=tested, active=active_n, disputed=disp_n, audits=audits
            ),
            "cli_run": (full_cli or {}).get("run") if integrated else None,
            "console_cmd": f"dynbench data pull --select {' '.join(own_ids)} && dynbench console" if integrated and own_ids else None,
            "has_protocol": has_protocol,
            "has_engineering": has_engineering,
            "provenance": provenance,
            "outcome_taxonomy": taxonomy,
        }

        if has_protocol:
            protocol_docs[bid] = {
                "schema": DETAIL_PROTOCOL_SCHEMA,
                "id": bid,
                "entry_ids": own_ids,
                "protocol": protocols,
                "cli": full_cli,
                "selection": ident_full.get("selection"),
                "provenance": provenance,
            }
        if has_engineering:
            raw_sota_rows = [r for cid in counted for r in sota_tasks_map.get(cid) or []]
            engineering_docs[bid] = {
                "schema": DETAIL_ENGINEERING_SCHEMA,
                "id": bid,
                "entry_ids": own_ids,
                "errata": ledger["errata"],
                "acceleration": ledger["acceleration"],
                "global_accel_count": global_accel_count,
                "lifecycle": {
                    "stages": stages,
                    "furthest": lifecycle_furthest(stages),
                    "mask": lifecycle_mask(stages),
                },
                "entries": own,
                "workers": worker_refs(bid, *(catalog_for_workers or [])),
                "screening": screening,
                "evolution": {
                    "published": bool((sota or {}).get("published")),
                    "km": km_survival(raw_sota_rows, now=now) if raw_sota_rows else None,
                    "tasks_file": f"{bid}.tasks.json" if raw_sota_rows else None,
                    "summary": {
                        "open": active_n,
                        "graduated": grad_n,
                        "disputed": disp_n,
                        "retired": retired_n,
                    },
                },
                "provenance": provenance,
            }

    for g_zh in inv_groups_zh:
        for b_zh in g_zh.get("items") or []:
            if b_zh.get("status") != "integrated":
                continue
            bid = b_zh["id"]
            b_en, g_en = en_inv_by_id.get(bid, (b_zh, g_zh))
            own = pick_entries(b_zh.get("catalog"))
            own_status = pick_status(b_zh.get("catalog"))
            raw_own = pick_raw(b_zh.get("catalog"))
            tasks = sum(int(e.get("tasks") or 0) for e in own) or b_zh.get("tasks") or None
            tested = sum(min(int(e.get("tested") or 0), int(e.get("tasks") or e.get("tested") or 0)) for e in own)
            rung, blocker_zh = _derive_onboarded_rung(bid, own_status, raw_own, "zh")
            _, blocker_en = _derive_onboarded_rung(bid, own_status, raw_own, "en")
            _build_family(
                bid=bid,
                name_zh=b_zh["name"],
                name_en=b_en["name"],
                integrated=True,
                tier=_tier_of(b_zh, "T1"),
                area=g_zh.get("id") or (own[0]["area"] if own else "knowledge") or "knowledge",
                year=b_zh.get("year"),
                stage="onboarded",
                rung=rung,
                blocker_zh=blocker_zh,
                blocker_en=blocker_en,
                note_zh=_clean_prose(b_zh.get("note") or g_zh.get("summary") or ""),
                note_en=_clean_prose(b_en.get("note") or g_en.get("summary") or ""),
                ids=[e["id"] for e in own],
                own=own,
                own_status=own_status,
                raw_own=raw_own,
                tasks=tasks,
                tested=tested,
                license_=own[0]["license"] if own else None,
                license_class=_primary_license_class(own),
                fallback_upstream=b_zh.get("upstream"),
                catalog_for_workers=b_zh.get("catalog"),
            )

    for i_zh in lifecycle_zh.get("items") or []:
        bid = i_zh["id"]
        i_en = en_trk_by_id.get(bid, i_zh)
        own = pick_entries(i_zh.get("catalog"))
        rung, blocker_zh = _derive_tracked_rung(i_zh, "zh")
        _, blocker_en = _derive_tracked_rung(i_en, "en")
        lic = i_zh.get("license")
        _build_family(
            bid=bid,
            name_zh=i_zh["name"],
            name_en=i_en["name"],
            integrated=False,
            tier=_tier_of(i_zh, "T2"),
            area=i_zh["area"],
            year=i_zh.get("year"),
            stage=i_zh["stage"],
            rung=rung,
            blocker_zh=blocker_zh,
            blocker_en=blocker_en,
            note_zh=_clean_prose(i_zh.get("note") or ""),
            note_en=_clean_prose(i_en.get("note") or ""),
            ids=[e["id"] for e in own],
            own=own,
            own_status=pick_status(i_zh.get("catalog")),
            raw_own=pick_raw(i_zh.get("catalog")),
            tasks=i_zh.get("tasks"),
            tested=0,
            license_=lic,
            license_class=board.license_bucket(lic) if lic else (_primary_license_class(own) if own else "unknown"),
            fallback_upstream=i_zh.get("upstream"),
            fallback_location=i_zh.get("location"),
            catalog_for_workers=i_zh.get("catalog"),
        )

    return cores, protocol_docs, engineering_docs


def build_benchmark_details(
    status: list[dict],
    catalog: list[dict],
    lifecycle_zh: dict,
    lifecycle_en: dict,
    inv_groups_zh: list[dict],
    inv_groups_en: list[dict],
    *,
    workers: dict[str, list[dict]] | None = None,
    entries: list[dict] | None = None,
    capabilities: dict | None = None,
    accel: list[dict] | None = None,
    errata: list[dict] | None = None,
    sota: dict | None = None,
    generated_at: str | None = None,
    repo_head: str | None = None,
    repo_url: str | None = None,
    root: Path | None = None,
    leak_scan: Any = None,
) -> dict[str, dict]:
    """Per-benchmark slim core detail payloads (``benchmarks/<id>.json``, schema ``dynbench-benchmark-detail/v3``)."""
    cores, _, _ = build_benchmark_detail_bundles(
        status,
        catalog,
        lifecycle_zh,
        lifecycle_en,
        inv_groups_zh,
        inv_groups_en,
        workers=workers,
        entries=entries,
        capabilities=capabilities,
        accel=accel,
        errata=errata,
        sota=sota,
        generated_at=generated_at,
        repo_head=repo_head,
        repo_url=repo_url,
        root=root,
        leak_scan=leak_scan,
    )
    return cores


def build_matrix(status: list[dict], run_matrix: dict | None = None, *, generated_at: str) -> dict:
    """Sparse benchmark × model pass matrix (coverage summary + optional live run journals)."""
    cov_cells = sorted(
        [
            {
                "benchmark": r["benchmark_id"],
                "model": _public_model_label(m.get("model")),
                "passed": int(m.get("passed") or 0),
                "failed": max(0, int(m.get("tasks") or 0) - int(m.get("passed") or 0)),
                "unscored": 0,
            }
            for r in status
            for m in r.get("tested_models") or []
            if m.get("model")
        ],
        key=lambda c: (c["benchmark"], c["model"]),
    )
    runs = run_matrix or {"models": [], "benchmarks": [], "cells": []}
    return {
        "schema": MATRIX_SCHEMA,
        "generated_at": generated_at,
        "coverage": {
            "models": sorted({c["model"] for c in cov_cells}),
            "benchmarks": sorted({c["benchmark"] for c in cov_cells}),
            "cells": cov_cells,
        },
        "runs": {
            "models": runs.get("models") or [],
            "benchmarks": runs.get("benchmarks") or [],
            "cells": runs.get("cells") or [],
        },
    }


def build_leaderboard(data: dict, lang: str, *, generated_at: str) -> dict:
    """Published track snapshots, periodic issue grids, registry stats & cross-benchmark radar (``leaderboard.<lang>.json``)."""
    lb = data.get("leaderboard") or {"published": False, "entries": [], "panel": [], "target": 0}
    inv = data.get("inventory") or {}
    status = data.get("status") or []
    history = data.get("history") or {}
    plan_stages = ((data.get("console") or {}).get("plan") or {}).get("stages") or []
    stage_e = next((st for st in plan_stages if st.get("id") == "E"), None)
    ops_cfg = _load_ops_config(None, lang)

    rel_path = REPO_ROOT / "results/leaderboard/releases.json"
    rel_raw = json.loads(rel_path.read_text(encoding="utf-8")) if rel_path.is_file() else {}
    raw_cols = rel_raw.get("collections") or {}
    official_sf = _summarize_collection_issues((raw_cols.get("sota-fail") or {}).get("issues") or [], lang)
    official_ev = _summarize_collection_issues((raw_cols.get("evolving") or {}).get("issues") or [], lang)
    has_official = bool(official_sf["issues"] or official_ev["issues"] or lb.get("published"))

    k = "zh" if lang == "zh" else "en"
    status_flow = [
        {"id": s["id"], "color": s["color"], "label": s.get(k, s["id"])}
        for s in (
            rel_raw.get("status_flow")
            or [
                {"id": "unsolved", "color": "gray", "zh": "未解决", "en": "Unsolved"},
                {"id": "submitted", "color": "red", "zh": "待核验", "en": "Submitted"},
                {"id": "disputed", "color": "amber", "zh": "存在争议", "en": "Disputed"},
                {"id": "verified", "color": "green", "zh": "核验通过", "en": "Verified"},
            ]
        )
    ]

    return {
        "schema": LEADERBOARD_SCHEMA,
        "lang": lang,
        "generated_at": generated_at,
        "published": has_official,
        "entries": lb.get("entries") or [],
        "panel": lb.get("panel") or [],
        "target": lb.get("target") or (history.get("official_sota_fail") or {}).get("target_size", 0),
        "candidates": history.get("common_failure_count", 0),
        "status_flow": status_flow,
        "area_labels": {a["id"]: a["label"] for a in ops_cfg.get("areas") or []},
        "collections": {
            "sota-fail": {"id": "sota-fail", "cadence": (raw_cols.get("sota-fail") or {}).get("cadence", "weekly"), **official_sf},
            "evolving": {"id": "evolving", "cadence": (raw_cols.get("evolving") or {}).get("cadence", "monthly"), **official_ev},
        },
        "cross_benchmark": _build_cross_benchmark_radar(status, inv.get("benchmarks") or [], ops_cfg),
        "demo": _demo_leaderboard_collections(lang, repo_url=str(inv.get("repo") or data.get("repo") or "https://github.com/DynamicBench/dynbench")),
        "releases": [
            {
                "id": r["id"],
                "track": r["track"],
                "rule": _clean_prose(r["rule"]),
                "page": _slug(r.get("page")),
            }
            for r in (inv.get("pipeline") or {}).get("releases") or []
            if r.get("scope") != "internal" and r.get("id") != "control"
        ],
        "stage_e": [
            {"id": i["id"], "title": _stage_e_title(i["id"], i["title"], lang), "status": i["status"]}
            for i in (stage_e.get("items") if stage_e else [])
        ],
    }


def build_plan(plan_stages: list[dict], checklist: dict, *, generated_at: str) -> dict:
    """Parsed A–G stages and implementation checklist (``plan.json``)."""
    return {
        "schema": PLAN_SCHEMA,
        "generated_at": generated_at,
        "stages": plan_stages,
        "checklist": checklist,
    }


def build_manifest(
    *,
    generated_at: str,
    mode: str,
    repo_info: dict,
    counts: dict,
    files: dict[str, dict],
    benchmarks_version: str,
    tasks_index: list[str] | None = None,
) -> dict:
    """Compact site data manifest (< 2 KB) for cache-busting and discovery."""
    out: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "generated_at": generated_at,
        "mode": mode,
        "repo": repo_info,
        "languages": ["zh", "en"],
        "counts": counts,
        "files": files,
        "benchmarks_dir": "benchmarks",
        "benchmarks_version": benchmarks_version,
        "tasks_index": sorted(set(tasks_index or [])),
    }
    return out
