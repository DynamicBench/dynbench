"""Homepage overview, board summary, diagrams, 6-layer hooks catalog, plan, and manifest builders."""
from __future__ import annotations

from pathlib import Path
from typing import Any

try:
    from . import _feeds_common as _c
except ImportError:
    import sys as _sys

    _c = _sys.modules["dynbench_benchmarks__feeds_common"]

_idx = _c.load_sibling("_feeds_index")
board = _c.board

BLOCKER_LABELS = _c.BLOCKER_LABELS
DOCKER_TASK_KINDS = _c.DOCKER_TASK_KINDS
MANIFEST_SCHEMA = _c.MANIFEST_SCHEMA
OVERVIEW_SCHEMA = _c.OVERVIEW_SCHEMA
PLAN_SCHEMA = _c.PLAN_SCHEMA
REPO_ROOT = _c.REPO_ROOT
RUNG_LABELS = _c.RUNG_LABELS
RUNG_ORDER = _c.RUNG_ORDER
SHOWCASE_RECIPE_IDS = _c.SHOWCASE_RECIPE_IDS
STAGE_E_TITLES = _c.STAGE_E_TITLES
TIER_ORDER = _c.TIER_ORDER
WORKSPACE_TASK_KINDS = _c.WORKSPACE_TASK_KINDS
_stage_e_title = _c._stage_e_title
_build_recipe_slots = _c._build_recipe_slots
_build_run_cmd = _c._build_run_cmd
_clean_prose = _c._clean_prose
_clip = _c._clip
_entry_family_id = _c._entry_family_id
_load_ops_config = _c._load_ops_config
_rung_counts = _c._rung_counts
_slug = _c._slug
_tier_of = _c._tier_of
build_benchmarks_index = _idx.build_benchmarks_index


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
            source_cache[src_rel] = _c._load_json_dict(base_root / src_rel) or {}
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

    entry_to_family = _c._build_entry_to_family(inv_groups)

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
            "HTTP Range 归档与列投影惰性提取",
            "HTTP Range Archive & Lazy Parquet Projection",
            "zip_member / tar_member / Parquet columns (HTTP 206)",
            "纯标准库按字节段/列投影惰性抽单条媒体与归档成员，免整包解压超大归档（严禁 HTTPS 降级与负长度头）。",
            "Pure-stdlib HTTP 206 single-member and column-projected Parquet lazy extraction without unpacking giant archives.",
            _collect(
                lambda e: _has_asset(
                    e,
                    lambda s: bool(
                        s.get("zip_member")
                        or s.get("tar_member")
                        or s.get("columns")
                        or s.get("row_groups")
                    ),
                )
            ),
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
            _collect(
                lambda e: bool(_grader(e).get("include_images"))
                or (
                    bool(_grader_types(e) & {"judge", "rubric-judge", "pairwise-judge"})
                    and bool(((e.get("composition") or {}).get("inputs") or {}).get("images"))
                )
            ),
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
        "https-pinned": "aime-2026",
        "range-archive": "mmsi-bench",
        "kaggle-ondemand": "mle-bench",
        "xor-canary": "browsecomp",
        "multimodal-io": "mmsi-bench",
        "model-protocols": "beyond-aime",
        "gateway-no-fallback": "beyond-aime",
        "accel-pareto": "beyond-aime",
        "direct-api": "beyond-aime",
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
        "rule-graders": "beyond-aime",
        "container-exec-graders": "bigcodebench",
        "llm-judge-inject": "hle",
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
