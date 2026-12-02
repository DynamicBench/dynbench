"""Sync repository docs and allowlisted result summaries into the docs site.

Writes generated pages under site/src/content/docs/ and public data under
site/src/data/ (both gitignored), so the site never drifts from the Markdown
in the repository. Only fields named here are copied out of result summaries;
host details, network policy, local paths and balances never reach the site.

    python3 scripts/site/site_sync.py                  # regenerate pages and data
    python3 scripts/site/site_sync.py --leak-check site/dist

Standard library only, Python 3.9+, so it runs before the package is installed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# The dispatch rules and the onboarding board live in the package (standard library only) so `dynbench bench queue`,
# `dynbench console` and the status page agree. Loaded by path: this script runs before the package is installed.
def _package_module(name: str):
    import importlib.util
    spec = importlib.util.spec_from_file_location(f"dynbench_{name}", ROOT / "src" / "dynbench" / "benchmarks" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dispatch_of = _package_module("dispatch").dispatch_of
board = _package_module("board")
feeds = _package_module("feeds")
SITE = ROOT / "site"
DOCS_OUT = SITE / "src" / "content" / "docs"
DATA_OUT = SITE / "src" / "data"
PUBLIC_DATA_OUT = SITE / "public" / "data"
_raw_base = os.environ.get("SITE_BASE", "/DynBench").strip()
BASE = "/" if _raw_base in ("", "/") else "/" + _raw_base.strip("/") + "/"
# One place for the repository URL: the site config reads the same field.
REPO = json.loads((ROOT / "configs" / "inventory.json").read_text(encoding="utf-8"))["repo"]

# source file -> (site slug, title or None to use the H1, description)
DOCS = {
    "README.md": ("start/overview", "安装与命令速查", "安装、模型配置和全部 CLI 命令的入口。"),
    "QUICKSTART.md": ("start/quickstart", "快速开始", "从零安装、隔离密钥、按需拉取数据并跑通首个基准。"),
    "docs/arch/interfaces.md": ("arch/interfaces", "六层注入接口与扩展规范", "六层可插拔注入契约、全部子命令与 Python API 用法。"),
    "docs/arch/composable_tasks.md": ("arch/composable-tasks", "声明式组合题型与资产注入", "一套 composed 题型覆盖多模态、多轮与自定义判分的声明式规范。"),
    "docs/arch/adding_benchmarks.md": ("arch/adding-benchmarks", "接入 Benchmark 开发参考", "新增数据集或新增题型插件的开发步骤与契约。"),
    "docs/arch/console.md": ("arch/console", None, "dynbench console：本机实时查看接入状态与评测运行。"),
    "docs/arch/harnesses.md": ("arch/harnesses", "Harness 注入协议与评测方法", "容器与外部 Agent Bundle 热插拔、Stdio/MCP、六元组协议指纹、ATIF 轨迹与统计检验。"),
    "docs/arch/kernel_optimization.md": ("arch/kernel-opt", "算子优化评测与沙箱", "kernel-opt 题型的双阶段编译、正确性校验与性能加速比评测规范。"),
    "docs/arch/lite_environments.md": ("arch/lite-environments", "轻量环境档位与等价门禁", "正式环境与轻量替代档位（Manifest + Oracle + No-op 三重对齐门禁）。"),
    "docs/arch/site_data_contract.md": ("arch/site-data-contract", "站点数据契约与公私配置边界", "静态 JSON feed 动态加载机制、公开仓库与本地私密配置的严格边界。"),
    "data/benchmarks/README.md": ("arch/on-demand-data", "按需数据下载与缓存管理", "非侵入式按需拉取选定 benchmark 数据与隔离缓存管理。"),
    "docs/arch/intake.md": ("arch/intake", "自动接入流水线", "发现、检查上游、agent 声明式映射、转换、校验和暂存。"),
    "docs/arch/onboarding_sop.md": ("arch/onboarding-sop", "基准接入 SOP", "人或子代理接入、对齐、测试一个 benchmark 的固定步骤与验收（certify）。"),
    "docs/arch/verification_sop.md": ("arch/verification-sop", "三阶段验收 SOP", "接入后离线校验、确定性对照与真实小样本端到端验收流程。"),
    "docs/arch/sota_fail_sop.md": ("arch/sota-fail-sop", "SOTA-Fail 与帕累托构建 SOP", "帕累托前沿剪枝、阶梯难度漏斗、冻结面板复测与归档审核流程。"),
    "docs/arch/lifecycle_sop.md": ("arch/lifecycle-sop", "全链路自维护 SOP", "探索、跟踪、预检、分发、接入、认证、精简校准与统计实验的 10 阶段闭环。"),
    "AGENTS.md": ("contribute/agents-guide", "Agent 自动化操作手册", "面向 AI Agent 的非交互 JSON CLI、MCP 服务与安全操作边界。"),
    "docs/platform/desktop_platform.md": ("platform/desktop", None, "一套分层虚拟机平台承载 Windows、macOS、Linux 桌面任务。"),
    "docs/platform/cross_platform_benchmarks.md": ("platform/cross-platform", None, "模型 API 与操作系统环境是两回事：哪些结果能证明什么。"),
    "docs/platform/network.md": ("platform/network", "受限网络与隔离构建", "容器无网评测、allowlist 构建代理与数据拉取网络隔离规范。"),
    "docs/roadmap/implementation_status.md": ("roadmap/status", "已验证功能状态", "已完成、已实测和待推进事项。"),
    "docs/roadmap/benchmark_survey.md": ("roadmap/survey", "公开基准调研参考", "官方模型报告里的 benchmark 调研与选型参考。"),
    "CHANGELOG.md": ("roadmap/changelog", "更新日志", "每个版本的变化。"),
    "results/history/report.md": ("results/history", None, "MMLU-Pro 公开逐题输出的重新判分与历史共同失败候选。"),
}


def private_names() -> list[str]:
    """Machine and account names that must never reach the site.

    Read at run time from ``DYNBENCH_PRIVATE_NAMES`` (comma-separated, shell or ``.env``) so
    the repository itself never spells them out. Unset, only the generic checks run.
    """
    value = os.environ.get("DYNBENCH_PRIVATE_NAMES")
    env = ROOT / ".env"
    if value is None and env.exists():
        for line in env.read_text(encoding="utf-8-sig").splitlines():
            name, _, rest = line.strip().removeprefix("export ").partition("=")
            if name.strip() == "DYNBENCH_PRIVATE_NAMES":
                value = re.split(r"\s+#", rest.strip(), maxsplit=1)[0].strip("'\" ")
    return [name.strip() for name in (value or "").split(",") if name.strip()]


# The test machine is one Linux KVM host; the site names its role, not the host.
SANITIZE = [
    (re.compile(r" ?`?http://host\.docker\.internal:\d+`?"), "宿主机上的 allowlist 代理"),
    (re.compile(r" ?`?dynbench-egress`?（172\.30\.0\.0/24）"), "专用 bridge 网络"),
    (re.compile(r" ?allowlist 代理 172\.30\.0\.1:\d+"), "宿主机上的 allowlist 代理"),
    (re.compile(r"端口只发布到 127\.0\.0\.1。"), "端口只发布到本机回环地址。"),
    (re.compile(r"http://127\.0\.0\.1:"), "http://localhost:"),
    (re.compile(r"\b127\.0\.0\.1\b"), "localhost"),
    (re.compile(r"\b0\.0\.0\.0\b"), "localhost"),
    (re.compile(r"172\.\d+\.\d+\.\d+(?:/\d+)?"), "容器隔离网段"),
    (re.compile(r"（如 `1\.1\.1\.1` / `8\.8\.8\.8`）"), "（如公共外网 DNS）"),
]
PRIVATE = private_names()
if PRIVATE:
    # A private name in prose becomes the role, with the spacing Chinese text around it needs.
    _names = "|".join(map(re.escape, PRIVATE))
    SANITIZE += [(re.compile(rf" ?\b(?:{_names})\b ?(?=[一-鿿，。）])", re.I), "测试机"),
                 (re.compile(rf"(?<=[一-鿿（，]) ?\b(?:{_names})\b ?", re.I), "测试机"),
                 (re.compile(rf"\b(?:{_names})\b", re.I), "测试机"),
                 (re.compile(r"测试机(?=[A-Za-z`])"), "测试机 ")]

LEAKS = [
    ("local home path", re.compile(r"/home/|/Users/|~/dev")),
    ("IPv4 address", re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")),
    ("proxy port", re.compile(r":18080\b")),
    ("API key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|api[_-]?key\s*[=:]\s*['\"]?(?=[\w-]*\d)[\w-]{20,}", re.I)),
    ("HF token", re.compile(r"\bhf_[A-Za-z0-9]{16,}")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("AWS/Google key", re.compile(r"\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{30,}")),
    ("Bearer/JWT token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}|\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}")),
    ("account balance", re.compile(r"balance_cny|余额")),
]
if PRIVATE:
    LEAKS.append(("private name", re.compile(rf"\b(?:{_names})\b", re.I)))
JS_SECRET_LEAKS = [item for item in LEAKS if item[0] not in ("IPv4 address", "account balance")]

LINK = re.compile(r"(?<!!)\[((?:!\[[^\]]*\]\([^)]+\)|[^\]])+)\]\(([^)\s]+)\)")


def leaks(text: str) -> list[str]:
    return [name for name, pattern in LEAKS if pattern.search(text)]


def site_url(slug: str, anchor: str = "") -> str:
    return BASE + slug.strip("/") + "/" + anchor


def rel_site_url(from_slug: str, to_slug: str, anchor: str = "") -> str:
    """Locale-preserving, SITE_BASE-independent relative URL between two Starlight doc slugs."""
    depth = len([p for p in from_slug.strip("/").split("/") if p])
    prefix = "../" * depth
    return prefix + to_slug.strip("/") + "/" + anchor


def normalize_upstream_url(raw: str | None) -> str | None:
    """Convert hf:// URIs and bare org/repo identifiers into clickable HTTPS URLs."""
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


def repo_url(path: str) -> str:
    """GitHub URL of a file or directory on main."""
    return f"{REPO}/{'tree' if (ROOT / path).is_dir() else 'blob'}/main/{path}"


def rewrite_links(text: str, source: str, from_slug: str) -> str:
    slugs = {path: entry[0] for path, entry in DOCS.items()}

    def fix(match: re.Match) -> str:
        label, target = match.group(1), match.group(2)
        if re.match(r"[a-z]+:", target) or target.startswith("#"):
            return match.group(0)
        path, _, anchor = target.partition("#")
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(source), path))
        if resolved in slugs:
            url = rel_site_url(from_slug, slugs[resolved], "#" + anchor if anchor else "")
        else:
            url = repo_url(resolved) + ("#" + anchor if anchor else "")
        return f"[{label}]({url})"

    return LINK.sub(fix, text)


def sanitize(text: str) -> str:
    for pattern, replacement in SANITIZE:
        text = pattern.sub(replacement, text)
    return text


def frontmatter(**fields) -> str:
    lines = ["---"]
    for key, value in fields.items():
        lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    lines.append("---\n")
    return "\n".join(lines)


def write_page(slug: str, body: str, **fields) -> Path:
    found = leaks(body)
    if found:
        raise SystemExit(f"refusing to write {slug}: {', '.join(found)}")
    path = DOCS_OUT / (slug + ".md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(frontmatter(**fields) + body, encoding="utf-8")
    return path


def port_docs() -> list[Path]:
    written = []
    for source, (slug, title, description) in DOCS.items():
        text = (ROOT / source).read_text(encoding="utf-8")
        heading = re.match(r"#\s+(.+)\n+", text)
        if heading:
            title = title or heading.group(1).strip()
            text = text[heading.end():]
        note = f":::note[同步自仓库]\n本页由 [`{source}`]({REPO}/blob/main/{source}) 自动生成，修改请编辑源文件。\n:::\n\n"
        body = note + rewrite_links(sanitize(text), source, slug)
        written.append(write_page(slug, body, title=title, description=description,
                                  editUrl=f"{REPO}/edit/main/{source}"))
    return written


# --- Languages -------------------------------------------------------------------------------------------
# Chinese is the source. The configs below are translated string by string from configs/i18n/<lang>.json
# ({"strings": {"中文原文": "translation"}}) when the site data for another language is built; a string with
# no translation stays Chinese and is listed in the sync output, so a new benchmark never blocks on English.
LANGS = ("zh", "en")
TRANSLATED = ("configs/inventory.json", "configs/benchmarks/tracker.json")
CJK = re.compile(r"[\u4e00-\u9fff]")
LANG = "zh"
I18N_SEEN: dict[str, set] = {"used": set(), "missing": set()}


def translations(lang: str) -> dict:
    """The string table for ``lang``; a {token} or `code` span that differs from the source is an error."""
    table = load_raw(f"configs/i18n/{lang}.json")["strings"]
    tokens = lambda text: sorted(re.findall(r"\{\w+\}", text))  # noqa: E731
    problems = [f"{src!r}: {{tokens}} differ" for src, dst in table.items() if tokens(src) != tokens(dst)]
    problems += [f"{src!r}: `code` spans differ" for src, dst in table.items() if src.count("`") != dst.count("`")]
    if problems:
        raise SystemExit(f"configs/i18n/{lang}.json:\n  " + "\n  ".join(problems))
    return table


def translate(value, table: dict):
    """Every Chinese string under ``value`` replaced from ``table``; ``_comment`` fields are left alone."""
    return board.translate(value, table, I18N_SEEN)


def load_raw(path: str):
    return json.loads((ROOT / path).read_text(encoding="utf-8"))


def load(path: str):
    data = load_raw(path)
    if LANG != "zh" and path in TRANSLATED:
        data = translate(data, translations(LANG))
    return data


def catalog_entries() -> list[dict]:
    """Catalog entries: inline ones plus one file per benchmark (dynbench.benchmarks.board.catalog_entries)."""
    return board.catalog_entries(ROOT, load)


def count_lines(path: str) -> int:
    return board.count_lines(ROOT, path)


# --- Onboarding status: certify records against the files on this branch -----------------------------------
# The rules live in src/dynbench/benchmarks/board.py (standard library only), shared with `dynbench console`;
# tests/test_site_status.py checks they agree with dynbench.benchmarks.certify and gate.

RECORDS, REVIEWS, COVERAGE, TRACKER = board.RECORDS, board.REVIEWS, board.COVERAGE, board.TRACKER
LEVELS, COVERAGE_LABELS, STATE_ORDER, AREAS = board.LEVELS, board.COVERAGE_LABELS, board.STATE_ORDER, board.AREAS
file_sha256, record_state, area_of, license_bucket = board.file_sha256, board.record_state, board.area_of, board.license_bucket


def current_fingerprint(entry: dict) -> dict:
    return board.current_fingerprint(ROOT, load, entry)


def review_for(bid: str, current: dict) -> dict | None:
    return board.review_for(ROOT, bid, current)


def benchmark_status(entries: list[dict], catalog: list[dict]) -> list[dict]:
    return board.benchmark_status(ROOT, load, entries, catalog)


def leaderboard() -> dict:
    """Published track results. Empty until a SOTA-Fail / Evolving snapshot is released; the page says so.

    Per-benchmark pass rates from the coverage summary are shown separately as test progress, never as a ranking:
    one model, small slices, and no frozen panel.
    """
    history = load("results/history/summary.json")
    published = history["official_sota_fail"].get("status") not in (None, "not_published")
    return {"published": published, "entries": [], "panel": history["official_sota_fail"].get("panel", []),
            "target": history["official_sota_fail"]["target_size"]}


def lifecycle(status_rows: list[dict]) -> dict:
    """Every benchmark we follow, by stage: onboarded catalog entries plus configs/benchmarks/tracker.json."""
    return board.lifecycle(load, status_rows)


def catalog_rows(entries: list[dict], desktop: dict) -> list[dict]:
    return board.catalog_rows(ROOT, load, entries, desktop)


def short_image(image: str) -> str:
    name, _, digest = image.partition("@sha256:")
    return f"{name}@sha256:{digest[:12]}" if digest else image


def mdx_field(path: Path, key: str):
    """One scalar field from a hand-written page's frontmatter, or None."""
    head = path.read_text(encoding="utf-8").split("---", 2)[1]
    found = re.search(rf"^{key}:\s*(.+)$", head, re.M)
    return found.group(1).strip().strip("'\"") if found else None


def page_titles() -> dict:
    """Every slug the site will have -> its title, so inventory links can be checked."""
    titles = {slug: title or re.match(r"#\s+(.+)", (ROOT / source).read_text(encoding="utf-8")).group(1).strip()
              for source, (slug, title, _) in DOCS.items()}
    titles.update({slug: spec[0] for slug, spec in GENERATED.items()})
    # Hand-written pages; in another language its own page's title wins (pages without one fall back to Chinese).
    for path in DOCS_OUT.rglob("*.mdx"):
        slug = path.relative_to(DOCS_OUT).with_suffix("").as_posix()
        lang, _, rest = slug.partition("/")
        if lang in LANGS:
            if lang != LANG:
                continue
            slug = rest
        titles[slug[:-len("/index")] if slug.endswith("/index") else slug] = mdx_field(path, "title")
    return titles


# Resource fields of a desktop environment that the site may show.
RESOURCES = ("cpus", "ram_gb", "disk_gb")


def inventory(catalog: list[dict], entries: dict, desktop: dict) -> dict:
    """configs/inventory.json checked and filled in from the catalog, capabilities and desktop.json.

    Raises on anything that would make the site wrong: an unknown catalog id,
    status or capability, a catalog entry missing from the inventory, a harness
    list that differs from capabilities.json, or an integrated benchmark whose
    harness cannot give what it needs. A planned benchmark may have such a gap;
    it is shown, not hidden.
    """
    inv = load("configs/inventory.json")
    inv.pop("_comment", None)
    caps = load("configs/capabilities.json")
    rows = {r["benchmark_id"]: r for r in catalog}
    problems = []

    def listed_items(key: str) -> list:
        return [item for group in inv[key] for item in group["items"]]

    pipeline, backbones = inv["pipeline"], inv["environments"]["backbones"]
    counts = {"kinds": len(caps["kinds"]), "catalog_entries": len(entries), "backbones": len(backbones),
              "backbone_names": ("、" if LANG == "zh" else ", ").join(b["title"] for b in backbones),
              "benchmarks": len(listed_items("benchmarks")), "harnesses": len(listed_items("harnesses")),
              "integrated": sum(b["status"] == "integrated" for b in listed_items("benchmarks")),
              "planned": sum(b["status"] == "planned" for b in listed_items("benchmarks")),
              "goals": len(inv["goals"]), "releases": len(pipeline["releases"]),
              "daily_steps": len(pipeline["daily"]), "cascade_steps": len(pipeline["cascade"]),
              # Everything the todo page lists: goal todos, then benchmark, harness and harness-group ones.
              "todos": sum(len(x.get("todo", [])) for x in inv["goals"] + listed_items("benchmarks")
                           + listed_items("harnesses") + inv["harnesses"])}

    def fill(value, where: str, values: dict):
        """Replace {token}s in every string under value; an unknown token is a problem."""
        if isinstance(value, dict):
            return {k: fill(v, f"{where}.{k}", values) for k, v in value.items()}
        if isinstance(value, list):
            return [fill(v, f"{where}[{i}]", values) for i, v in enumerate(value)]
        if not isinstance(value, str):
            return value

        def token(match):
            if values.get(match.group(1)) is None:
                problems.append(f"{where}: unknown token {match.group(0)}")
                return match.group(0)
            return str(values[match.group(1)])
        return re.sub(r"\{(\w+)\}", token, value)

    # A release or internal suite rule may also use its own {target}; every other string only the counts.
    releases = [fill(r, f"pipeline.releases[{i}]", {**counts, "target": r.get("target")})
                for i, r in enumerate(pipeline.pop("releases"))]
    internal_suites = [fill(r, f"pipeline.internal_suites[{i}]", {**counts, "target": r.get("target")})
                       for i, r in enumerate(pipeline.pop("internal_suites", []))]
    inv = fill(inv, "inventory", counts)
    inv["pipeline"]["releases"] = releases
    inv["pipeline"]["internal_suites"] = internal_suites
    labels, titles = inv["labels"], page_titles()
    benchmarks, harness_ids = listed_items("benchmarks"), [h["id"] for h in listed_items("harnesses")]

    words = set(caps["model"]) | set(caps["actions"])
    problems += [f"labels.capabilities lacks {w}" for w in sorted(words - set(labels["capabilities"]))]
    problems += [f"labels.kinds lacks {k}" for k in sorted(set(caps["kinds"]) - set(labels["kinds"]))]

    def page(slug: str, where: str) -> dict:
        if slug not in titles:
            problems.append(f"{where}: no page {slug!r}")
        return {"slug": slug, "title": titles.get(slug, slug)}

    all_tracks = releases + internal_suites
    release_ids = [r["id"] for r in all_tracks]
    problems += [f"release {r} listed twice" for r in sorted(set(release_ids)) if release_ids.count(r) > 1]
    problems += [
        f"pipeline.releases must not contain internal suite {r['id']!r}"
        for r in releases
        if r.get("id") == "control" or r.get("scope") == "internal"
    ]
    for release in all_tracks:
        release["page"] = page(release["page"], f"release {release['id']}")

    def merge(*needs) -> dict:
        return {part: sorted(set().union(*(n.get(part, ()) for n in needs))) for part in ("model", "actions")}

    def shortfall(harness: str, wanted: dict) -> list:
        offer = caps["harnesses"].get(harness)
        if offer is None:
            return ["unknown harness"]
        return sorted(set(wanted["model"]) - set(offer["model"])) + sorted(set(wanted["actions"]) - set(offer["actions"]))

    def requires(value, where: str) -> dict:
        # Same shape check_entry enforces on catalog entries.
        value = value or {}
        if not isinstance(value, dict) or set(value) - {"model", "actions"} or \
                any(not isinstance(v, list) or not all(isinstance(w, str) for w in v) for v in value.values()):
            problems.append(f'{where}: requires must be {{"model": [...], "actions": [...]}}')
            return {}
        return value

    def source(path: str, where: str) -> str:
        if not (ROOT / path).exists():
            problems.append(f"{where}: no file or directory {path}")
        return repo_url(path)

    def status(item: dict, where: str) -> None:
        if item.get("status") not in labels["status"]:
            problems.append(f"{where}: status {item.get('status')!r} is not one of {sorted(labels['status'])}")

    listed = []
    for group in inv["benchmarks"]:
        for item in group["items"]:
            where = f"benchmark {item['id']}"
            status(item, where)
            ids = item.get("catalog", [])
            problems += [f"{where}: unknown catalog id {i}" for i in ids if i not in entries]
            ids = [i for i in ids if i in entries]
            listed += ids
            if (item["status"] == "integrated") != bool(ids):
                problems.append(f"{where}: integrated items need catalog ids, planned ones none")
            kinds = sorted({entries[i]["task_kind"] for i in ids} | ({item["kind"]} if item.get("kind") else set()))
            problems += [f"{where}: unknown kind {k}" for k in kinds if k not in caps["kinds"]]
            kinds = [k for k in kinds if k in caps["kinds"]]
            # An explicit harness replaces the one the kinds would use.
            # Mirror dynbench.benchmarks.capabilities.effective_harness for composed entries using audio/tools/agent.
            def _entry_harness(eid: str) -> str:
                ent = entries[eid]
                tk = ent["task_kind"]
                if tk == "composed":
                    comp = ent.get("composition") or {}
                    itype = (comp.get("interaction") or {}).get("type", "single")
                    has_audio = bool((comp.get("inputs") or {}).get("audio"))
                    if itype in ("tools", "agent") or has_audio:
                        return "composed-agent"
                return caps["kinds"][tk]["harness"]

            if item.get("harness"):
                harnesses = [item["harness"]]
            elif ids:
                harnesses = sorted({_entry_harness(i) for i in ids if entries[i]["task_kind"] in caps["kinds"]})
            else:
                harnesses = sorted({caps["kinds"][k]["harness"] for k in kinds})
            wanted = merge(*(caps["kinds"][k] for k in kinds),
                           *(requires(entries[i].get("requires"), f"catalog entry {i}") for i in ids),
                           requires(item.get("requires"), where))
            problems += [f"{where}: unknown capability {w}" for w in wanted["model"] + wanted["actions"] if w not in words]
            if not harnesses:
                problems.append(f"{where}: give a kind or a harness")
            gaps = [{"harness": h, "missing": shortfall(h, wanted)} for h in harnesses if shortfall(h, wanted)]
            if gaps and item["status"] == "integrated":
                problems.append(f"{where}: harness cannot provide {gaps}")
            item.update(kinds=kinds, harnesses=harnesses, needs=wanted, gaps=gaps,
                        entries=[{key: rows[i].get(key) for key in ("benchmark_id", "task_kind", "provenance", "tasks",
                                                                    "license", "revision", "environment")} for i in ids],
                        tasks=sum(rows[i]["tasks"] for i in ids))
    problems += [f"catalog entry {i} is not in inventory.json" for i in entries if i not in listed]
    problems += [f"catalog entry {i} listed twice" for i in sorted(set(listed)) if listed.count(i) > 1]

    if sorted(harness_ids) != sorted(caps["harnesses"]):
        problems.append(f"harnesses {sorted(harness_ids)} differ from capabilities.json {sorted(caps['harnesses'])}")
    for group in inv["harnesses"]:
        for item in group["items"]:
            status(item, f"harness {item['id']}")
            offer = caps["harnesses"].get(item["id"], {})
            item.update({key: offer.get(key) for key in ("protocol", "model", "actions", "kinds")},
                        benchmarks=[b["id"] for b in benchmarks if item["id"] in b["harnesses"]])
            for evidence in item.get("evidence", []):
                if "slug" in evidence:
                    evidence.update(url=site_url(page(evidence["slug"], f"harness {item['id']}")["slug"]))
                elif "path" in evidence:
                    evidence.update(url=source(evidence["path"], f"harness {item['id']}"))

    envs = inv["environments"]
    runtimes = {k: v for k, v in desktop["runtimes"].items() if isinstance(v, dict)}
    adapters = {k: v for k, v in desktop["adapters"].items() if isinstance(v, dict)}
    layers = desktop["layers"]
    backbone_os = {b["os"] for b in envs["backbones"]}
    problems += [f"desktop environment {name} ({env['os']}) has no backbone in inventory.json"
                 for name, env in desktop["environments"].items() if env["os"] not in backbone_os]
    for backbone in envs["backbones"]:
        # A backbone is one desktop environment; name it when an OS has several.
        found = [(name, env) for name, env in desktop["environments"].items() if env["os"] == backbone["os"]
                 and backbone.get("environment", name) == name]
        if len(found) != 1:
            problems.append(f"backbone {backbone['os']}: {len(found)} matching desktop environments, "
                            "set environment to pick one" if found else f"backbone {backbone['os']} has no desktop environment")
            continue
        name, env = found[0]
        unknown = sorted(set(env["resources"]) - set(RESOURCES))
        if unknown:
            problems.append(f"backbone {backbone['os']}: resources {unknown} are not shown; add them to RESOURCES if public")
        chain, layer = [], env["default_layer"]
        while layer:
            chain.insert(0, {"id": layer, "kind": layers[layer]["kind"]})
            layer = layers[layer].get("parent")
        runtime = runtimes[env["runtime"]]
        backbone.update(environment=name, runtime=env["runtime"], image=short_image(runtime["image"]), role=runtime["role"],
                        layers=chain, resources={k: env["resources"].get(k) for k in RESOURCES}, boot_timeout=env["boot_timeout"],
                        adapters=[{"id": aid, "kind": a["kind"], "required_layer": a["required_layer"], "tasks": len(a["tasks"]),
                                   "bridge_runtime": a.get("bridge_runtime"),
                                   "catalog": [i for i, e in entries.items() if e.get("adapter") == aid]}
                                  for aid, a in adapters.items() if a["os"] == backbone["os"]])
    for group in envs["images"]:
        if group.get("from") == "catalog":
            group["items"] = [{"name": tag, "image": short_image(pinned), "used_by": [i]}
                              for i, e in entries.items() for tag, pinned in (e.get("base_image_pins") or {}).items()]
        elif group.get("from") == "desktop":
            group["items"] = [{"name": rid, "image": short_image(r["image"]), "summary": r["role"]} for rid, r in runtimes.items()]
        for image in group["items"]:
            if image.get("path"):
                image["url"] = source(image["path"], f"image {image['name']}")


    shown = [d for goal in inv["goals"] for d in goal["diagrams"]]
    problems += [f"goal diagram {d} has no title in diagrams" for d in shown if d not in inv["diagrams"]]
    problems += [f"diagram {d} is not shown by any goal" for d in inv["diagrams"] if d not in shown]
    problems += [f"labels.environments lacks {e}" for e in sorted({k["environment"] for k in caps["kinds"].values()}
                                                                  - set(labels["environments"]))]
    for goal in inv["goals"]:
        where = f"goal {goal['id']}"
        goal["page"] = page(f"goals/{goal['id']}", where)
        goal["docs"] = [page(slug, where) for slug in goal["docs"]]
        # The goal page is a two-line .mdx; its frontmatter must say what the inventory says. A translated
        # goal page (docs/<lang>/goals/) is optional; when present it must match the translated inventory.
        mdx = DOCS_OUT / ("" if LANG == "zh" else LANG) / "goals" / f"{goal['id']}.mdx"
        if LANG != "zh" and not mdx.exists():
            continue
        if not mdx.exists():
            problems.append(f"{where}: write {mdx.relative_to(ROOT)} with <Goal id=\"{goal['id']}\" />")
            continue
        for key, want in (("title", goal["title"]), ("description", goal["summary"])):
            if mdx_field(mdx, key) != want:
                problems.append(f"{mdx.relative_to(ROOT)}: {key} should be {want!r}")
    unused = sorted(p.stem for p in (DOCS_OUT / "goals").glob("*.mdx") if p.stem not in {g["id"] for g in inv["goals"]})
    problems += [f"goals/{name}.mdx has no goal in inventory.json" for name in unused]
    if problems:
        raise SystemExit("configs/inventory.json:\n  " + "\n  ".join(problems))
    return {**inv, "counts": counts, "capabilities": caps}


def console_snapshot(status: list[dict], stages: dict) -> dict:
    """What the Console page shows without `dynbench console`: the lifecycle funnel and the roadmap parsed from
    docs/roadmap/product_plan.md and implementation_status.md. Dispatch workers and runs live in the state
    directory and are never published; the page shows the dispatch queue from the tracker instead."""
    plan = board.parse_plan(sanitize((ROOT / "docs/roadmap/product_plan.md").read_text(encoding="utf-8")))
    checklist = board.checklist((ROOT / "docs/roadmap/implementation_status.md").read_text(encoding="utf-8"))
    return {"funnel": board.funnel(stages, status), "plan": plan, "checklist": checklist}


def public_data() -> dict:
    plugins = load("results/acceptance/plugins-20261031/summary.json")
    stability = load("results/acceptance/stability-20261030/summary.json")
    rerun = load("results/acceptance/rerun-20261030/summary.json")
    desktop = load("results/acceptance/deepseek-desktop-20261030/summary.json")
    history = load("results/history/summary.json")

    def platforms(summary: dict) -> dict:
        keep = ("status", "model_episodes", "model_passed", "model_failed", "per_model",
                "grader_controls_ok", "all_torn_down", "reference_in_model_input")
        out = {}
        for name, data in summary["platforms"].items():
            row = {key: data.get(key) for key in keep}
            if isinstance(row.get("per_model"), dict):
                row["per_model"] = {_public_model_label(m): v for m, v in row["per_model"].items()}
            out[name] = row
        return out

    real_keep = ("benchmark_id", "calls", "passed", "failed", "scored", "provenance",
                 "graded_in_docker", "max_output_tokens", "requested_model")
    entries = catalog_entries()
    platform = load("configs/platforms/desktop.json")
    catalog = catalog_rows(entries, platform)
    inv = inventory(catalog, {e["benchmark_id"]: e for e in entries}, platform)
    # Which model-free controls each kind runs, as recorded in the acceptance run.
    kind_of = {row["benchmark_id"]: row["task_kind"] for row in catalog}
    stale = sorted(row["benchmark_id"] for row in plugins["controls"].values() if row["benchmark_id"] not in kind_of)
    if stale:
        raise SystemExit(f"acceptance controls name benchmarks no longer in the catalog: {stale}")
    controls: dict[str, set] = {}
    for row in plugins["controls"].values():
        controls.setdefault(kind_of[row["benchmark_id"]], set()).update(row["by_control"])
    inv["controls"] = {kind: sorted(names) for kind, names in sorted(controls.items())}
    status = benchmark_status(entries, catalog)
    stages = lifecycle(status)
    return {
        "catalog": catalog,
        "status": status,
        "lifecycle": stages,
        "console": console_snapshot(status, stages),
        "leaderboard": leaderboard(),
        "inventory": inv,
        "plugins": {
            "generated_at": plugins["generated_at"],
            "totals": plugins["totals"],
            "real_model": [{key: row.get(key) for key in real_keep} for row in plugins["real_model"].values()],
            "controls": [{"benchmark_id": row["benchmark_id"], "controls": row["controls"], "ok": row["ok"],
                          "by_control": row["by_control"], "judged": row.get("judge") is not None}
                         for row in plugins["controls"].values()],
        },
        "stability": {
            "totals": stability["totals"],
            "rounds": len(stability["rounds"]),
            "benchmarks": {name: {key: data.get(key) for key in ("pass_rate_per_round", "never_pass", "flaky", "always_pass")}
                           for name, data in stability["benchmarks"].items()},
        },
        "desktop_rerun": platforms(rerun),
        "desktop_deepseek": {"platforms": platforms(desktop),
                             "totals": {
                                 key: (
                                     {_public_model_label(m): v for m, v in desktop["totals"][key].items()}
                                     if key == "per_model" and isinstance(desktop["totals"].get(key), dict)
                                     else desktop["totals"][key]
                                 )
                                 for key in ("model_episodes", "model_passed", "model_failed", "per_model", "controls")
                             }},
        "history": {
            "reference_task_count": history["reference_task_count"],
            "available_result_packages": history["available_result_packages"],
            "paid_model_calls": history["paid_model_calls"],
            "artifacts": [{"model": a["declared_model"], "rows": a["rows"], **a["verdict_counts"],
                           "missing": a.get("missing_reference_tasks", 0)} for a in history["artifacts"]],
            "task_status_counts": history["task_status_counts"],
            "common_failure_count": history["common_failure_count"],
            "incomplete_failure_count": history["incomplete_failure_count"],
            "candidate_category_counts": history["candidate_category_counts"],
            "official_sota_fail": history["official_sota_fail"],
            "evolution_events": len(history["evolution_events"]),
            "limitations": history["limitations"],
        },
    }


def table(header: list[str], rows: list[list], align: str = "") -> str:
    align = align or "l" * len(header)
    marks = {"l": "---", "r": "---:"}
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join(marks[a] for a in align) + " |"]
    lines += ["| " + " | ".join("" if cell is None else str(cell) for cell in row) + " |" for row in rows]
    return "\n".join(lines) + "\n"


def catalog_page(data: dict) -> str:
    rows = []
    for row in data["catalog"]:
        up_url = normalize_upstream_url(row.get("upstream"))
        upstream = f"[上游]({up_url})" if up_url else (f"`{row['upstream']}`" if row.get("upstream") else "")
        revision = (row.get("revision") or "")[:12]
        size = row["tasks"] if row["task_kind"] != "desktop" else f"{row['tasks']}（{row['environment']}）"
        rows.append([f"`{row['benchmark_id']}`", f"`{row['task_kind']}`", row["provenance"], size,
                     row.get("license") or "—", f"`{revision}`" if revision else "", row.get("selection") or "", upstream])
    kinds = [[f"`{kind}`", label["grading"], sum(1 for r in data["catalog"] if r["task_kind"] == kind)]
             for kind, label in data["inventory"]["labels"]["kinds"].items()]
    return (
        "每个可运行的 benchmark 是一个文件 `configs/benchmarks/entries/<id>.json`（`dynbench-benchmark/v1`："
        "catalog 条目加上游跟踪），指定一个题型插件，统一经 `dynbench bench validate / plan / prepare / controls / run` 运行；"
        "`dynbench bench certify <id>` 判定一个 benchmark 是否算接入完成。本页由这些文件和各 `source.json` 生成。\n\n"
        "## 题型插件\n\n" + table(["题型", "判分方式", "条目数"], kinds, "llr") +
        "\n## 条目\n\n" + table(["ID", "题型", "来源", "题数", "许可", "固定版本", "抽样", "链接"], rows, "lllrllll") +
        "\n`upstream` 为固定版本的上游切片；`authored-fixture` 是手写小题，只证明流程；"
        "`ported` 是移植到新平台的任务。目前都是小切片，不是完整 benchmark。"
        f"新增条目见[接入 benchmark]({rel_site_url('arch/catalog', 'arch/adding-benchmarks')})、"
        f"[自动接入流水线]({rel_site_url('arch/catalog', 'arch/intake')})和[接入 SOP]({rel_site_url('arch/catalog', 'arch/onboarding-sop')})。\n"
    )


STATE_LABELS = {"certified": "已认证", "stale": "记录过期", "incomplete": "记录不完整", "failed": "认证失败",
                "none": "无记录"}
LICENSE_LABELS = {"permissive": "可发布", "non-commercial": "非商用", "none-declared": "只存 id 和哈希",
                  "project": "项目自有", "unknown": "未知"}


def _public_model_label(name: str | None) -> str:
    return feeds._public_model_label(name)


def status_page(data: dict) -> str:
    rows = data["status"]
    counts = {state: sum(1 for r in rows if r["state"] == state) for state in STATE_ORDER}
    summary = "，".join(f"{STATE_LABELS[s]} {counts[s]}" for s in reversed(STATE_ORDER) if counts[s])
    table_rows = []
    for r in rows:
        smoke = r.get("smoke") or {}
        clean_models = [_public_model_label(m) for m in (r["models"] or [])]
        clean_judge = _public_model_label(r.get("judge"))
        run = "、".join(clean_models) + (f"（judge {clean_judge}）" if clean_judge else "") if clean_models else "—"
        table_rows.append([
            f"`{r['benchmark_id']}`", f"`{r['task_kind']}`", r["tasks"] if r["tasks"] is not None else "—",
            f"**{STATE_LABELS[r['state']]}**" + (f"：{'；'.join(r['reasons'])}" if r["reasons"] and r["state"] != "none" else ""),
            (r["certified_at"] or "")[:10] or "—", run,
            f"{smoke.get('rows', 0) - len(smoke.get('unscored') or [])}/{smoke['rows']}" if smoke.get("rows") else "—",
            LICENSE_LABELS[r["license_class"]], "是" if r["tracked"] else "**否**"])
    return (
        f"共 {len(rows)} 个 benchmark：{summary}。本页在每次站点构建时由仓库里的条目文件和 certify 记录生成，"
        "合并进 `main` 后 Docs site 工作流重建站点，状态随之更新。\n\n"
        "状态的判断和 PR 的合并门槛（`scripts/ci/certify_changed.py`）用同一套规则：\n\n"
        "| 状态 | 含义 |\n| --- | --- |\n"
        "| 已认证 | `configs/benchmarks/certified/<id>.json` 存在，smoke 和 controls 通过，指纹与当前文件一致 |\n"
        "| 记录过期 | 认证之后条目、题目或 source 文件又改过，需要重新 `bench certify` |\n"
        "| 记录不完整 | 记录里 smoke 没跑，或 controls 没过（judge 类需要 `--judge`） |\n"
        "| 认证失败 | 记录的 status 是 fail |\n"
        "| 无记录 | 合并门槛出现之前接入的 benchmark；下一个改动它的 PR 必须补上记录 |\n\n"
        "## 每个 benchmark\n\n" +
        table(["ID", "题型", "题数", "状态", "认证日期", "smoke 模型", "smoke 已评分", "许可", "上游跟踪"],
              table_rows, "llrllllll") +
        "\nsmoke 只验证协议能跑通（2 题左右），不是分数。“许可”说明发布时能附带什么：只存 id 和哈希的条目，"
        "题目原文在运行时从固定版本的上游文件读取。\n\n"
        f"接入新 benchmark 见[接入 SOP]({rel_site_url('arch/status', 'arch/onboarding-sop')})；"
        f"条目的题型、来源和固定版本见[已接入的 benchmark]({rel_site_url('arch/status', 'arch/catalog')})。\n"
    )


def acceptance_page(data: dict) -> str:
    plugins = data["plugins"]
    totals = plugins["totals"]
    real = sorted(plugins["real_model"], key=lambda r: r["benchmark_id"])
    stability = data["stability"]
    deepseek = data["desktop_deepseek"]
    out = [
        ":::caution[样本很小]\n这些是框架验收记录：每个 benchmark 只跑几题，用来证明接入、隔离和判分是对的，不是榜单分数。\n:::\n",
        "## 插件化统一入口（2026-10-31）\n",
        f"所有 benchmark 经同一入口运行。无模型对照 {totals['controls_ok']}/{totals['controls']} 符合预期；"
        f"`deepseek-flash` 共 {totals['real_model_calls']} 次调用，{totals['real_model_passed']} 通过、"
        f"{totals['real_model_failed']} 失败、{totals['real_model_unscored']} 未判分，参考答案未进入模型输入。\n",
        table(["benchmark", "来源", "通过", "调用", "Docker 内判分", "输出上限"],
              [[f"`{r['benchmark_id']}`", r["provenance"], r["passed"], r["calls"], r["graded_in_docker"], r["max_output_tokens"]]
               for r in real], "llrrrr"),
        "\n对照是不调用被测模型的判分器检查：空提交、错误实现、无操作必须被判失败，参考解必须通过；裁判类用两种裁判各做一遍。\n",
        table(["benchmark", "对照项", "符合"],
              [[f"`{c['benchmark_id']}`", "、".join(c["by_control"]), f"{c['ok']}/{c['controls']}"] for c in plugins["controls"]], "llr"),
        f"\n## 稳定性复测（{stability['rounds']} 轮）\n",
        f"`deepseek-flash`、输出上限 4096、每个 benchmark 最多 10 题，共 {stability['totals']['calls']} 次调用："
        f"{stability['totals']['passed']} 通过、{stability['totals']['failed']} 失败，其中 {stability['totals']['truncated']} 次是思考用满输出上限被截断。\n",
        table(["benchmark", "每轮通过率", "始终失败的题"],
              [[f"`{name}`", " / ".join(f"{rate:.1f}" for rate in b["pass_rate_per_round"]),
                "、".join(f"`{t}`" for t in b["never_pass"]) or "无"] for name, b in sorted(stability["benchmarks"].items())], "lll"),
    ]
    titles = {b["os"]: b["title"] for b in data["inventory"]["environments"]["backbones"]}
    # Backbone order first; a recorded platform that is no longer a backbone keeps its raw name.
    recorded = {*data["desktop_rerun"], *deepseek["platforms"]}
    names = [os for os in titles if os in recorded] + sorted(recorded - set(titles))
    titles.update({n: n for n in names if n not in titles})
    out += [
        f"\n## 桌面 {len(names)} 个平台\n",
        f"每个平台 3 个任务、每题 1 次，{'、'.join(titles[n] for n in names)} 轮流开机，每次新 overlay，结束后容器全部删除。\n",
    ]
    rows = []
    for label, platforms in (("视觉模型复测", data["desktop_rerun"]), ("DeepSeek 官方 API", deepseek["platforms"])):
        for name in (n for n in names if n in platforms):
            p = platforms[name]
            per_model = "；".join(f"`{_public_model_label(m)}` {v['passed']}/{v['passed'] + v['failed']}" for m, v in p["per_model"].items())
            rows.append([label, name, f"{p['model_passed']}/{p['model_episodes']}", per_model,
                         "正常" if p["grader_controls_ok"] else "异常", "是" if p["all_torn_down"] else "否"])
    out.append(table(["批次", "平台", "通过", "分模型", "对照", "已回收"], rows, "llrlll"))
    controls = deepseek["totals"]["controls"]
    out.append(f"\nDeepSeek 批次的负对照 {controls['negative_failed']} 个全部失败、正对照 {controls['oracle_passed']} 个全部通过。"
               f"详见[统一桌面平台]({rel_site_url('results/acceptance', 'platform/desktop')})和[开发进度]({rel_site_url('results/acceptance', 'roadmap/status')})。\n")
    return "\n".join(out)


def words(values: list, labels: dict) -> str:
    return "、".join(labels.get(v, v) for v in values) or "—"


def details(summary: str, body: str, open_: bool = False) -> str:
    # Starlight styles <details> natively; the blank lines let Markdown inside render.
    return f"<details{' open' if open_ else ''}>\n<summary>{summary}</summary>\n\n{body.strip()}\n\n</details>\n\n"


def todo_list(items: list) -> str:
    return "".join(f"- [ ] {t}\n" for t in items)


def inventory_benchmarks_page(data: dict) -> str:
    inv = data["inventory"]
    labels, counts = inv["labels"], inv["counts"]
    caps = labels["capabilities"]
    out = [f"清单里共 {counts['benchmarks']} 个 benchmark：{counts['integrated']} 个已接入，{counts['planned']} 个计划中，"
           f"按任务类型分组。一个 benchmark 可以对应多个 catalog 条目（不同切片或来源）。"
           f"本页由 `configs/inventory.json` 生成，并和 catalog、能力词表逐项核对。\n\n"
           f"「需要」一栏是题型自带的需求加上条目里 `requires` 声明的额外需求；harness 给不了的会标出来，"
           f"模型不具备的在 `bench run` 付费调用前就被拒绝。\n\n"]
    for group in inv["benchmarks"]:
        out.append(f"## {group['title']}\n\n{group['summary']}\n\n")
        for item in group["items"]:
            status = labels["status"][item["status"]]
            up_url = normalize_upstream_url(item.get("upstream"))
            facts = [["状态", status],
                     ["题型", words(item["kinds"], {k: f"`{k}`" for k in item["kinds"]})],
                     ["Harness", words(item["harnesses"], {h: f"`{h}`" for h in item["harnesses"]})],
                     ["需要模型输入", words(item["needs"]["model"], caps)],
                     ["需要动作", words(item["needs"]["actions"], caps)],
                     ["上游", f"[{item['upstream']}]({up_url})" if up_url else (item.get("upstream") or "—")]]
            for gap in item["gaps"]:
                facts.append(["缺口", f"`{gap['harness']}` 还不能提供 {words(gap['missing'], caps)}"])
            body = table(["", ""], facts)
            if item.get("note"):
                body += f"\n{item['note']}\n"
            if item["entries"]:
                body += "\n" + table(["catalog 条目", "来源", "题数", "许可", "固定版本"],
                                      [[f"`{e['benchmark_id']}`", labels["provenance"].get(e["provenance"], e["provenance"]),
                                        e["tasks"] if not e.get("environment") else f"{e['tasks']}（{e['environment']}）",
                                        e.get("license") or "—", f"`{e['revision'][:12]}`" if e.get("revision") else ""]
                                       for e in item["entries"]], "llrll")
            if item.get("todo"):
                body += "\n待办：\n\n" + todo_list(item["todo"])
            size = f"，{item['tasks']} 题" if item["entries"] else ""
            out.append(details(f"<strong>{item['name']}</strong>（{status}{size}）", body))
    out.append(f"每个条目的来源文件和抽样方式见[已接入的 benchmark]({rel_site_url('inventory/benchmarks', 'arch/catalog')})，"
               f"接入步骤见[接入 benchmark]({rel_site_url('inventory/benchmarks', 'arch/adding-benchmarks')})。\n")
    return "".join(out)


def inventory_harnesses_page(data: dict) -> str:
    inv = data["inventory"]
    labels, caps = inv["labels"], inv["labels"]["capabilities"]
    out = [f"{inv['counts']['harnesses']} 个 harness，按使用场景分组。harness 是驱动一次尝试的循环："
           "它决定能把哪些输入交给模型、让模型做哪些动作。协议和能力取自 `configs/capabilities.json`，"
           "和 Python 里的注册表一致（CI 会核对）。\n\n"]
    for group in inv["harnesses"]:
        out.append(f"## {group['title']}\n\n{group['summary']}\n\n")
        for item in group["items"]:
            status = labels["status"][item["status"]]
            facts = [["状态", status], ["协议", f"`{item['protocol']}`"],
                     ["可交给模型", words(item["model"], caps)], ["可执行动作", words(item["actions"], caps)],
                     ["默认题型", words(item["kinds"], {k: f"`{k}`" for k in item["kinds"]})],
                     ["清单中使用它的 benchmark", words(item["benchmarks"], {})],
                     ["证据", "、".join(f"[{e['label']}]({e['url']})" for e in item.get("evidence", [])) or "—"]]
            body = f"{item['summary']}\n\n" + table(["", ""], facts)
            if item.get("todo"):
                body += "\n待办：\n\n" + todo_list(item["todo"])
            out.append(details(f"<strong>{item['name']}</strong> <code>{item['id']}</code>（{status}）", body))
        if group.get("todo"):
            out.append("本组待办：\n\n" + todo_list(group["todo"]) + "\n")
    out.append(f"容器协议见[Harness 与容器协议]({rel_site_url('inventory/harnesses', 'arch/harnesses')})。\n")
    return "".join(out)


def inventory_environments_page(data: dict) -> str:
    envs = data["inventory"]["environments"]
    kinds = data["inventory"]["labels"]["layers"]
    out = ["评测环境按系统而不是按 benchmark 维护：先有 backbone，再在上面挂 benchmark 的 adapter。"
           "镜像全部按 digest 固定，下面只显示 digest 前 12 位。\n\n## 桌面 backbone\n\n"]
    for b in envs["backbones"]:
        chain = " → ".join(f"`{layer['id']}`（{kinds.get(layer['kind'], layer['kind'])}）" for layer in b["layers"]) + " → 每次运行的临时 overlay"
        r = b["resources"]
        facts = [["运行时", f"`{b['runtime']}`：{b['role']}"], ["镜像", f"`{b['image']}`"], ["层", chain],
                 ["资源", f"{r['cpus']} CPU、{r['ram_gb']} GB 内存、{r['disk_gb']} GB 磁盘"],
                 ["开机超时", f"{b['boot_timeout']} 秒"]]
        body = f"{b['note']}\n\n" + table(["", ""], facts)
        if b["adapters"]:
            body += "\n" + table(["adapter", "类型", "需要的层", "任务数", "catalog 条目"],
                                  [[f"`{a['id']}`", a["kind"], f"`{a['required_layer']}`", a["tasks"],
                                    "、".join(f"`{c}`" for c in a["catalog"])] for a in b["adapters"]], "lllrl")
        out.append(details(f"<strong>{b['title']}</strong>（{b['environment']}）", body))
    out.append(f"### 扩展新的系统\n\n{envs['extend']}\n\n## 镜像\n\n")
    for group in envs["images"]:
        rows = []
        for image in group["items"]:
            name = f"[{image['name']}]({image['url']})" if image.get("url") else image["name"]
            note = image.get("summary") or ("用于 " + "、".join(f"`{u}`" for u in image["used_by"]) if image.get("used_by") else "")
            rows.append([name, f"`{image['image']}`" if image.get("image") else "", note])
        out.append(details(f"<strong>{group['title']}</strong>（{len(rows)}）",
                           f"{group['summary']}\n\n" + table(["名称", "固定镜像", "说明"], rows)))
    out.append(f"分层与回收的细节见[统一桌面平台]({rel_site_url('inventory/environments', 'platform/desktop')})。\n")
    return "".join(out)


def todo_page(data: dict) -> str:
    inv = data["inventory"]
    goals = inv["goals"]
    # Item-level todos sit with the benchmark or harness they belong to.
    status = inv["labels"]["status"]
    items = [(f"{b['name']}（{status[b['status']]}的 benchmark）", b["todo"])
             for group in inv["benchmarks"] for b in group["items"] if b.get("todo")]
    for group in inv["harnesses"]:
        items += [(f"{h['name']}（harness `{h['id']}`，{status[h['status']]}）", h["todo"]) for h in group["items"] if h.get("todo")]
        if group.get("todo"):
            items.append((f"{group['title']}（harness 分组）", group["todo"]))
    total, in_goals = inv["counts"]["todos"], sum(len(g["todo"]) for g in goals)
    if total != in_goals + sum(len(t) for _, t in items):
        raise SystemExit(f"todo page lists {in_goals + sum(len(t) for _, t in items)} todos, counts.todos is {total}")
    out = [f"现在还有 {total} 项待办：{len(goals)} 个目标下 {in_goals} 项，"
           f"具体 benchmark 和 harness 上 {total - in_goals} 项。目标按顺序排列，后面的建立在前面之上。"
           f"本页由 `configs/inventory.json` 生成，和首页、各目标页是同一份清单；"
           f"逐条的完成记录和证据见[已验证功能状态]({rel_site_url('roadmap', 'roadmap/status')})，完整架构见[文档总览]({rel_site_url('roadmap', 'start/vision')})。\n\n",
           table(["目标", "已完成", "待办"],
                 [[f"{i}. [{g['title']}]({rel_site_url('roadmap', g['page']['slug'])})", len(g["done"]), len(g["todo"])]
                  for i, g in enumerate(goals, 1)], "lrr"), "\n"]
    for i, goal in enumerate(goals, 1):
        out.append(f"## {i}. {goal['title']}\n\n{goal['summary']}\n\n{todo_list(goal['todo'])}\n")
        out.append(details(f"已完成 {len(goal['done'])} 项", "".join(f"- [x] {t}\n" for t in goal["done"])))
        out.append(f"流程图和相关文档见[目标：{goal['title']}]({rel_site_url('roadmap', goal['page']['slug'])})。\n\n")
    out.append(f"## 具体 benchmark 与 harness\n\n计划接入的 benchmark 和还没跑通的 harness 各自要补的事，"
               f"详情见[Benchmark 清单]({rel_site_url('roadmap', 'inventory/benchmarks')})和[Harness 清单]({rel_site_url('roadmap', 'inventory/harnesses')})。\n\n")
    for name, todo in items:
        out.append(f"### {name}\n\n{todo_list(todo)}\n")
    return "".join(out)


# slug -> (title, description, page builder); page_titles() also reads this.
GENERATED = {
    "roadmap": ("待办清单", "按项目目标列出还要做的事，以及具体 benchmark 和 harness 的待办。", todo_page),
    "arch/catalog": ("已接入的 benchmark", "catalog.json 中的全部条目、题型插件、来源与固定版本。", catalog_page),
    "arch/status": ("认证记录明细", "每个已接入 benchmark 的 certify 记录：状态、日期、smoke 结果、许可和上游跟踪。总览见站点的接入状态页。", status_page),
    "results/acceptance": ("实测记录", "插件入口、稳定性和桌面平台的真实运行结果。", acceptance_page),
    "inventory/benchmarks": ("Benchmark 清单", "按任务类型列出已接入和计划接入的 benchmark，以及它们对模型和 harness 的能力需求。",
                             inventory_benchmarks_page),
    "inventory/harnesses": ("Harness 清单", "按使用场景列出 harness：协议、能交给模型的输入和可执行的动作。", inventory_harnesses_page),
    "inventory/environments": ("环境与镜像", "桌面 backbone，以及判分、harness、任务和虚拟机镜像。",
                               inventory_environments_page),
}


def generated_pages(data: dict) -> list[Path]:
    return [write_page(slug, build(data), title=title, description=description, editUrl=False)
            for slug, (title, description, build) in GENERATED.items()]


def shell_text(text: str) -> str:
    """Shell commands with continuations joined and whitespace collapsed, for substring checks."""
    return re.sub(r"\s+", " ", text.replace("\\\n", " "))


def drift_checks(data: dict) -> None:
    """Hand-written site code that repeats a repository fact must still match it."""
    webui = SITE / "src" / "webui"
    problems = []

    # Release targets: the history summary the answer sheets draw, and the
    # hand-written track pages, must say the same size as the inventory.
    history = data["history"]["official_sota_fail"]["target_size"]
    for release in data["inventory"]["pipeline"]["releases"]:
        target = release.get("target")
        if release["id"] == "sota-fail" and target != history:
            problems.append(f"release sota-fail: target {target} but results/history/summary.json target_size is {history}")
        if target is None:
            continue
        # Every "N 道" on the track's own page, and in its row of the overview table, is the target.
        own = DOCS_OUT / f"{release['page']['slug']}.mdx"
        overview = DOCS_OUT / "tracks" / "index.mdx"
        row = "\n".join(l for l in overview.read_text(encoding="utf-8").splitlines() if l.startswith(f"| [{release['track']}]"))
        for path, text in ((own, own.read_text(encoding="utf-8")), (overview, row)):
            sizes = [int(n) for n in re.findall(r"(\d+) ?道", text)]
            if not sizes or any(n != target for n in sizes):
                problems.append(f"{path.relative_to(ROOT)}: release {release['id']} sizes {sizes}, target is {target} 道")
    for suite in data["inventory"]["pipeline"].get("internal_suites") or []:
        target = suite.get("target")
        if target is None:
            continue
        own = DOCS_OUT / f"{suite['page']['slug']}.mdx"
        sizes = [int(n) for n in re.findall(r"(\d+) ?道", own.read_text(encoding="utf-8"))]
        if not sizes or any(n != target for n in sizes):
            problems.append(f"{own.relative_to(ROOT)}: internal suite {suite['id']} sizes {sizes}, target is {target} 道")

    # Homepage commands: every `dynbench <group> <cmd>` shown in QuickstartSection must appear in published docs.
    qs_path = webui / "QuickstartSection.tsx"
    if qs_path.is_file():
        qs_text = qs_path.read_text(encoding="utf-8")
        sources = [ROOT / "QUICKSTART.md", ROOT / "AGENTS.md", ROOT / "docs" / "arch" / "interfaces.md"]
        docs = " ".join(p.read_text(encoding="utf-8") for p in sources if p.is_file())
        for subcmd in sorted(set(re.findall(r"dynbench [a-z-]+ [a-z-]+", qs_text))):
            if subcmd not in docs:
                problems.append(f"QuickstartSection.tsx: command {subcmd!r} not documented in QUICKSTART/AGENTS/interfaces")

    # Portrait list and credits page.
    characters = re.findall(r"name: '([^']+)', page: (\d+)", (SITE / "src" / "characters.ts").read_text(encoding="utf-8"))
    credits = (DOCS_OUT / "project" / "credits.mdx").read_text(encoding="utf-8")
    rows = re.findall(r"^\| (\S[^|]*?) \| 第 (\d+) 页 \|", credits, re.M)
    if sorted(characters) != sorted(rows):
        problems.append(f"credits.mdx table {sorted(rows)} differs from characters.ts {sorted(characters)}")
    trademarks = next((line for line in credits.splitlines() if "商标归" in line), "")
    problems += [f"credits.mdx: trademark line lacks {name}" for name, _ in characters if name not in trademarks]

    # Diagram ids in the inventory and the drawings in flows.ts.
    flows = re.search(r"export const flows\b.*?=\s*\{([\s\S]*?)\};", (webui / "diagrams" / "flows.ts").read_text(encoding="utf-8"))
    entries = [e.split(":")[0].strip().strip("'") for e in flows.group(1).split(",")] if flows else []
    drawn = {e for e in entries if e}
    listed = set(data["inventory"]["diagrams"])
    if not flows:
        problems.append("flows.ts: no `export const flows = { ... };` to compare with inventory diagrams")
    elif drawn != listed:
        problems.append(f"flows.ts draws {sorted(drawn)}, inventory.json lists diagrams {sorted(listed)}")

    if problems:
        raise SystemExit("site drift:\n  " + "\n  ".join(problems))


def leak_check(directory: Path) -> int:
    problems = []
    for path in sorted(directory.rglob("*")):
        if "pagefind" in path.parts or not path.is_file():
            continue
        if path.suffix in {".js", ".mjs"}:
            # Bundled JS contains version strings that resemble IPv4, so check secret/path patterns only.
            js_text = path.read_text(encoding="utf-8", errors="replace")
            problems += [f"{path.relative_to(directory)}: {name}" for name, pat in JS_SECRET_LEAKS if pat.search(js_text)]
            continue
        if path.suffix not in {".html", ".json", ".xml", ".txt", ".md", ".svg"}:
            continue
        raw = path.read_text(encoding="utf-8", errors="replace")
        # Scan inline <script> blocks for secrets/paths even though IPv4 checks exclude them.
        for block in re.findall(r"<script[^>]*>([\s\S]*?)</script>", raw):
            problems += [f"{path.relative_to(directory)} (<script>): {name}" for name, pat in JS_SECRET_LEAKS if pat.search(block)]
        text = re.sub(r"<script[\s\S]*?</script>", "", raw)
        # SVG path data such as "5.92.42.36.81" also looks like an IP.
        text = re.sub(r'\s(?:d|points|viewBox|transform)="[^"]*"', "", text)
        problems += [f"{path.relative_to(directory)}: {name}" for name in leaks(text)]
    for problem in problems:
        print(problem, file=sys.stderr)
    print(f"leak check: {len(problems)} problem(s) in {directory}")
    return 1 if problems else 0


def report_translations(lang: str, *, write_file: bool = True) -> None:
    """Say which source strings still show in Chinese and which table entries nothing uses any more."""
    table = translations(lang)
    missing = sorted(I18N_SEEN["missing"])
    unused = sorted(set(table) - I18N_SEEN["used"])
    if write_file:
        DATA_OUT.mkdir(parents=True, exist_ok=True)
        (DATA_OUT / f"i18n-missing.{lang}.json").write_text(
            json.dumps({"missing": missing, "unused": unused}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"site sync: {lang}: {len(I18N_SEEN['used'])} strings translated, {len(missing)} shown in Chinese, "
          f"{len(unused)} unused in configs/i18n/{lang}.json")
    for value in missing[:10]:
        print(f"  untranslated: {value}")
    for value in unused[:10]:
        print(f"  unused: {value}")
    I18N_SEEN["used"].clear()
    I18N_SEEN["missing"].clear()


def _git_output(*args: str) -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else None


def _write_json_checked(path: Path, payload: dict, label: str) -> dict:
    """Serialize compact JSON, run leak checks, write to disk, and return {path, sha256, bytes}."""
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    found = leaks(text)
    if found:
        raise SystemExit(f"refusing to write {label}: " + ", ".join(found))
    encoded = (text + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encoded)
    return {
        "path": path.name,
        "sha256": hashlib.sha256(encoded).hexdigest()[:16],
        "bytes": len(encoded),
    }


def write_public_feeds(by_lang: dict[str, dict], out_dir: Path = PUBLIC_DATA_OUT, *, generated_at: str | None = None) -> dict:
    """Write split, scale-ready JSON feeds under ``site/public/data/`` (copied verbatim into ``site/dist/data/``)."""
    generated_at = generated_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    zh, en = by_lang["zh"], by_lang["en"]
    out_dir.mkdir(parents=True, exist_ok=True)
    repo_info = {
        "url": REPO,
        "branch": _git_output("rev-parse", "--abbrev-ref", "HEAD"),
        "head": _git_output("rev-parse", "--short=10", "HEAD"),
    }

    files: dict[str, dict] = {}
    raw_entries = catalog_entries()
    for lang in LANGS:
        d = by_lang[lang]
        overview = feeds.build_overview(
            d, lang, generated_at=generated_at, repo_info=repo_info, entries=raw_entries
        )
        files[f"overview.{lang}"] = _write_json_checked(out_dir / f"overview.{lang}.json", overview, f"overview.{lang}.json")
        index = feeds.build_benchmarks_index(
            d["status"],
            d["lifecycle"],
            d["inventory"]["benchmarks"],
            d["console"]["funnel"],
            lang,
            generated_at=generated_at,
            entries=raw_entries,
            capabilities=d["inventory"].get("capabilities"),
        )
        files[f"benchmarks-index.{lang}"] = _write_json_checked(
            out_dir / f"benchmarks-index.{lang}.json", index, f"benchmarks-index.{lang}.json"
        )
        lb = feeds.build_leaderboard(d, lang, generated_at=generated_at)
        files[f"leaderboard.{lang}"] = _write_json_checked(
            out_dir / f"leaderboard.{lang}.json", lb, f"leaderboard.{lang}.json"
        )

    matrix = feeds.build_matrix(zh["status"], generated_at=generated_at)
    files["matrix"] = _write_json_checked(out_dir / "matrix.json", matrix, "matrix.json")

    plan = feeds.build_plan(zh["console"]["plan"]["stages"], zh["console"]["checklist"], generated_at=generated_at)
    files["plan"] = _write_json_checked(out_dir / "plan.json", plan, "plan.json")

    details = feeds.build_benchmark_details(
        zh["status"],
        zh["catalog"],
        zh["lifecycle"],
        en["lifecycle"],
        zh["inventory"]["benchmarks"],
        en["inventory"]["benchmarks"],
        entries=raw_entries,
        capabilities=zh["inventory"].get("capabilities"),
    )
    bdir = out_dir / "benchmarks"
    bdir.mkdir(parents=True, exist_ok=True)
    detail_hasher = hashlib.sha256()
    written_names: set[str] = set()
    for bid in sorted(details):
        fname = f"{bid}.json"
        written_names.add(fname)
        meta = _write_json_checked(bdir / fname, details[bid], f"benchmarks/{fname}")
        detail_hasher.update(f"{bid}:{meta['sha256']}\n".encode("utf-8"))
    for stale_file in bdir.glob("*.json"):
        if stale_file.name not in written_names:
            stale_file.unlink()
    benchmarks_version = detail_hasher.hexdigest()[:16]

    zh_index_counts = feeds.build_benchmarks_index(
        zh["status"], zh["lifecycle"], zh["inventory"]["benchmarks"], zh["console"]["funnel"], "zh", generated_at=generated_at
    )["counts"]
    manifest = feeds.build_manifest(
        generated_at=generated_at,
        mode="static",
        repo_info=repo_info,
        counts={
            "benchmarks": zh_index_counts["total"],
            "onboarded": zh_index_counts["onboarded"],
            "catalog_entries": zh_index_counts["catalog_entries"],
            "certified": zh_index_counts["certified"],
            "tasks_total": zh_index_counts["tasks_total"],
            "stages": {f["stage"]: f["count"] for f in zh["console"]["funnel"]},
        },
        files=files,
        benchmarks_version=benchmarks_version,
    )
    _write_json_checked(out_dir / "manifest.json", manifest, "manifest.json")
    return {"manifest": manifest, "detail_count": len(details), "files": files}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--leak-check", type=Path, metavar="DIR", help="scan a built site instead of syncing")
    parser.add_argument("--data-only", action="store_true", help="only regenerate split public feeds under site/public/data/")
    args = parser.parse_args()
    if args.leak_check:
        return leak_check(args.leak_check)
    global LANG
    by_lang: dict[str, dict] = {}
    for lang in LANGS:
        LANG = lang
        by_lang[lang] = public_data()
        if lang != "zh":
            report_translations(lang, write_file=not args.data_only)
    LANG = "zh"
    data = by_lang["zh"]
    if not args.data_only:
        drift_checks(data)
    written_feeds = write_public_feeds(by_lang)
    if args.data_only:
        print(
            f"site sync (--data-only): {len(written_feeds['files'])} feeds + "
            f"{written_feeds['detail_count']} benchmark details -> {PUBLIC_DATA_OUT.relative_to(ROOT)}/"
        )
        return 0
    DATA_OUT.mkdir(parents=True, exist_ok=True)
    for lang in LANGS:
        built = by_lang[lang]
        text = json.dumps(built, ensure_ascii=False)
        if leaks(text):
            raise SystemExit(f"refusing to write public data ({lang}): " + ", ".join(leaks(text)))
        name = "public.json" if lang == "zh" else f"public.{lang}.json"
        (DATA_OUT / name).write_text(json.dumps(built, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    pages = port_docs() + generated_pages(data)
    print(
        f"site sync: {len(pages)} pages, {len(written_feeds['files'])} feeds + "
        f"{written_feeds['detail_count']} details -> {PUBLIC_DATA_OUT.relative_to(ROOT)}/"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
