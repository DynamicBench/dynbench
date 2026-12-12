"""Leaderboard, cross-benchmark radar, and schematic demo collection builders."""
from __future__ import annotations

import json
from typing import Any

try:
    from . import _feeds_common as _c
except ImportError:
    import sys as _sys

    _c = _sys.modules["dynbench_benchmarks__feeds_common"]

LEADERBOARD_SCHEMA = _c.LEADERBOARD_SCHEMA
REPO_ROOT = _c.REPO_ROOT
_clean_prose = _c._clean_prose
_load_ops_config = _c._load_ops_config
_public_model_label = _c._public_model_label
_repo_url = _c._repo_url
_slug = _c._slug
_stage_e_title = _c._stage_e_title
_wilson_ci95 = _c._wilson_ci95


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
    en = lang == "en"
    labs = {
        "a": "Example Lab A" if en else "示例团队 A",
        "b": "Example Lab B" if en else "示例团队 B",
        "c": "Example Lab C" if en else "示例团队 C",
        "d": "Example Lab D" if en else "示例团队 D",
        "comm": "Community Demo" if en else "示例社区贡献者",
    }

    def _task(
        tid: str,
        bench: str,
        area: str,
        title_zh: str,
        title_en: str,
        status: str,
        sub: tuple[str, str, str, str, str, str, str, str] | None = None,
        ver: tuple[str, str, str, str, str, str] | None = None,
    ) -> dict[str, Any]:
        subs: list[dict[str, Any]] = []
        vers: list[dict[str, Any]] = []
        if sub:
            sid, user, lab_k, model, ts, sum_en, sum_zh, sub_st = sub
            subs.append({
                "id": sid, "submitter": user, "org": labs[lab_k], "model": model,
                "submitted_at": ts, "evidence_url": repo_url,
                "summary": sum_en if en else sum_zh, "status": sub_st,
            })
            if ver:
                vid, verifier, verdict, vts, note_en, note_zh = ver
                vers.append({
                    "id": vid, "submission_id": sid, "verifier": verifier,
                    "verdict": verdict, "verified_at": vts, "note": note_en if en else note_zh,
                })
        return {
            "task_id": tid, "source_benchmark": bench, "area": area,
            "title_zh": title_zh, "title_en": title_en,
            "status": status, "submissions": subs, "verifications": vers,
        }

    sota_issues = [
        {
            "issue_id": "2026-W48", "cadence": "weekly",
            "label_zh": "第 2026-W48 期 · 结构演示", "label_en": "Issue 2026-W48 · Schema Demo",
            "published_at": "2026-11-30", "protocol_version": "frozen-panel/v1",
            "tasks": [
                _task("SF-48-01", "webarena-pro", "gui", "跨航班与预算约束的多容器订票任务", "Multi-container flight booking under budget constraints", "verified",
                      ("sub-101", "demo_user_1", "a", "demo-model-alpha", "2026-11-30T09:12Z", "Completed state assertion inside isolated sidecar container and passed replay", "在隔离内网 Sidecar 容器内完成终态断言并通过复测", "verified"),
                      ("ver-101", "dynbench-ci-auditor", "verified", "2026-11-30T11:40Z", "Offline replay and container state verification passed 3 of 3 runs", "离线重放与容器终态校验 3 次全过")),
                _task("SF-48-02", "swe-bench-verified", "swe", "异步连接池死锁定位与补丁修复", "Async connection pool deadlock diagnosis and patch", "verified",
                      ("sub-102", "demo_user_2", "b", "demo-model-beta", "2026-11-30T10:05Z", "Patch passed all regression unit tests without extra dependencies", "补丁通过全部回归单测且无额外依赖", "verified"),
                      ("ver-102", "dynbench-ci-auditor", "verified", "2026-11-30T12:15Z", "Networkless container unit tests passed 100%", "断网容器单测 100% 通过")),
                _task("SF-48-03", "kernelbench", "code", "融合 FlashAttention 变长掩码核优化", "Fused variable-length masked attention kernel optimization", "submitted",
                      ("sub-103", "demo_user_3", "c", "demo-model-gamma", "2026-12-01T02:20Z", "Submitted CUDA kernel candidate, awaiting independent replay verification", "已提交候选算子实现，等待独立节点复跑核验", "submitted")),
                _task("SF-48-04", "putnambench", "math", "泛函不等式构造与完备证明", "Functional inequality construction and complete proof", "disputed",
                      ("sub-104", "demo_user_4", "d", "demo-model-delta", "2026-11-30T16:45Z", "Submitted complete natural language proof and formal draft", "提交完整自然语言证明与形式化草稿", "disputed"),
                      ("ver-104", "panel-review", "disputed", "2026-12-01T01:10Z", "Two reviewers disagreed on Lemma 2 boundary conditions, awaiting arbitration", "引理 2 边界条件存在两位评审意见分歧，等待仲裁")),
                _task("SF-48-05", "mle-bench", "knowledge", "时序表格竞赛特征工程与模型集成", "Time-series tabular competition feature engineering and ensemble", "unsolved",
                      ("sub-105", "demo_user_5", "comm", "demo-model-open", "2026-11-30T08:00Z", "Submitted initial baseline script", "提交初始基线脚本", "rejected"),
                      ("ver-105", "dynbench-ci-auditor", "rejected", "2026-11-30T09:05Z", "Verification failed: RMSLE missed medal threshold, task returned to unsolved gray", "核验未通过：RMSLE 未达奖牌阈值，题目退回灰色未解决状态")),
                _task("SF-48-06", "pathmmu", "multimodal", "高倍病理切片细粒度组织学鉴别", "High-magnification histopathology fine-grained diagnosis", "verified",
                      ("sub-106", "demo_user_6", "a", "demo-model-alpha", "2026-11-30T14:22Z", "Passed high-resolution pathology slide directly and matched histologic feature", "多模态直传高分辨率原图并准确匹配病理特征", "verified"),
                      ("ver-106", "dynbench-ci-auditor", "verified", "2026-11-30T15:10Z", "Deterministic option grading and multi-run replay passed", "确定性选项判分与多轮复测通过")),
                _task("SF-48-07", "gaia2", "swe", "多工具协同日程冲突消解与邮件确认", "Multi-tool calendar conflict resolution and email confirmation", "submitted",
                      ("sub-107", "demo_user_7", "c", "demo-model-gamma", "2026-12-01T04:15Z", "Completed all 4 tool state checks, awaiting verification", "完成全部 4 步工具终态检查，待核验", "submitted")),
                _task("SF-48-08", "browsecomp", "factual", "多跳冷门历史文献交叉核证", "Multi-hop archival fact cross-verification", "unsolved"),
                _task("SF-48-09", "ovo-bench", "multimodal", "长视频实时时间戳记忆检索", "Long-video online timestamp memory retrieval", "unsolved"),
                _task("SF-48-10", "osworld", "gui", "跨电子表格与文档的桌面多步操作", "Cross-app desktop spreadsheet and document workflow", "disputed",
                      ("sub-110", "demo_user_2", "b", "demo-model-beta", "2026-11-30T20:10Z", "Completed desktop workflow with minor screenshot timing variance", "完成桌面操作但截图时序存在延迟差异", "disputed"),
                      ("ver-110", "panel-review", "disputed", "2026-12-01T03:00Z", "Need to check desktop container clock skew impact on assertions", "需复核桌面容器时钟偏移对断言的影响")),
                _task("SF-48-11", "frontierscience", "knowledge", "统计物理极化能微商推导", "Statistical mechanics polarization energy derivation", "verified",
                      ("sub-111", "demo_user_1", "a", "demo-model-alpha", "2026-11-30T18:30Z", "Rigorous derivation verified by dual independent judges", "推导严谨并通过独立双裁判核验", "verified"),
                      ("ver-111", "dynbench-ci-auditor", "verified", "2026-11-30T19:15Z", "Both independent judges agreed on pass", "双裁判一致通过")),
                _task("SF-48-12", "terminal-bench-2-0", "swe", "分布式数据分片重组与校验", "Distributed data resharding and integrity check", "unsolved"),
            ],
        },
        {
            "issue_id": "2026-W47", "cadence": "weekly",
            "label_zh": "第 2026-W47 期 · 结构演示", "label_en": "Issue 2026-W47 · Schema Demo",
            "published_at": "2026-11-23", "protocol_version": "frozen-panel/v1",
            "tasks": [
                _task("SF-47-01", "aethercode", "code", "竞赛级图论动态规划边界构造", "Competitive graph DP boundary construction", "verified",
                      ("sub-091", "demo_user_2", "b", "demo-model-beta", "2026-11-24T08:00Z", "All hidden test cases accepted", "全部隐藏测试点 AC", "verified"),
                      ("ver-091", "dynbench-ci-auditor", "verified", "2026-11-24T09:10Z", "Deterministic container tests passed", "确定性容器测试全过")),
                _task("SF-47-02", "arc-agi-2", "math", "多步抽象网格对称变换归纳", "Multi-step abstract grid symmetry induction", "verified",
                      ("sub-092", "demo_user_4", "d", "demo-model-delta", "2026-11-25T11:20Z", "Exact match on target 2D grid", "精确匹配目标二维网格", "verified"),
                      ("ver-092", "dynbench-ci-auditor", "verified", "2026-11-25T12:00Z", "Grid comparison passed exactly", "网格比对精确通过")),
                _task("SF-47-03", "wildbench", "instruction", "严格多约束长清单零遗漏生成", "Strict multi-constraint complete list generation", "unsolved"),
                _task("SF-47-04", "rexrank", "multimodal", "胸片多病灶结构化报告生成", "Chest X-ray structured multi-finding report", "unsolved"),
            ],
        },
    ]
    evolving_issues = [
        {
            "issue_id": "2026-11", "cadence": "monthly",
            "label_zh": "2026 年 11 月期 · 结构演示", "label_en": "Nov 2026 Issue · Schema Demo",
            "published_at": "2026-11-28", "protocol_version": "evolving/v1",
            "tasks": [
                _task("EV-2611-01", "aime-2026", "math", "2026 年新发竞赛组合计数变体", "2026 fresh competition combinatorics variant", "verified",
                      ("sub-201", "demo_user_1", "a", "demo-model-alpha", "2026-11-29T07:00Z", "Symbolic equivalence verification passed", "符号等价验证通过", "verified"),
                      ("ver-201", "dynbench-ci-auditor", "verified", "2026-11-29T08:00Z", "Deterministic numeric check passed", "确定性数值校验通过")),
                _task("EV-2611-02", "swe-bench-live", "swe", "当月开源仓库真实回归缺陷修复", "Fresh monthly open-source regression bug fix", "submitted",
                      ("sub-202", "demo_user_3", "c", "demo-model-gamma", "2026-11-30T15:00Z", "Submitted patch with local repro, awaiting container verification", "提交补丁并通过本地复现，等待容器核验", "submitted")),
                _task("EV-2611-03", "livecodebench", "code", "月度新增算法题实时沙箱评测", "Monthly fresh algorithm problem sandbox evaluation", "unsolved"),
                _task("EV-2611-04", "deepsearchqa", "factual", "时效性公开事实追踪问答", "Time-sensitive public fact verification QA", "disputed",
                      ("sub-204", "demo_user_4", "d", "demo-model-delta", "2026-11-29T19:00Z", "Cited source date differs by 1 day from reference snapshot", "引用来源日期与参考快照差 1 天", "disputed"),
                      ("ver-204", "panel-review", "disputed", "2026-11-30T06:00Z", "Pending check of prompt temporal anchor definition", "待核对题面时间锚点定义")),
            ],
        }
    ]
    ranking_specs = [
        ("demo-model-alpha", "claude-code", "a", 742, 156),
        ("demo-model-beta", "codex", "b", 718, 154),
        ("demo-model-alpha", "native", "a", 689, 156),
        ("demo-model-gamma", "claude-code", "c", 664, 148),
        ("demo-model-delta", "codex", "d", 635, 142),
        ("demo-model-beta", "native", "b", 612, 150),
        ("demo-model-open", "mini-agent", "comm", 584, 138),
        ("demo-model-gamma", "byo", "c", 556, 134),
        ("demo-model-delta", "native", "d", 521, 129),
        ("demo-model-open", "native", "comm", 488, 124),
    ]
    scalable_ranking = [
        {
            "rank": rank, "model": m, "harness": h, "org": labs[lk],
            "passed": p, "tasks": 1000, "rate": p / 1000, "ci95": _wilson_ci95(p, 1000),
            "benchmarks_count": bc, "total_benchmarks": 167,
        }
        for rank, (m, h, lk, p, bc) in enumerate(ranking_specs, 1)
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
