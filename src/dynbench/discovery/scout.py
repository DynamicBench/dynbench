"""Propose benchmarks we do not track yet (D2). Output is a review list; nothing is added automatically.

Sources (credential-free public APIs; optional GitHub token via env ``GITHUB_TOKEN`` / ``GH_TOKEN``):

* ``huggingface``: Hugging Face datasets search (``sort=lastModified``, ``likes``, or ``downloads``);
* ``github``: GitHub repository search (``pushed:>DATE``, sorted by stars);
* ``arxiv``: arXiv benchmark papers indexed by Hugging Face Papers API (with upvotes & linked GitHub repos);
* ``registries``: upstream benchmark catalogs (``harbor-framework/harbor-datasets``,
  ``UKGovernmentBEIS/inspect_evals``, ``EvolvingLMMs-Lab/lmms-eval``, ``open-compass/opencompass``).

Deduplication checks BOTH ``configs/sources.json`` (onboarded catalog entries) AND
``configs/benchmarks/tracker.json`` (tracked / onboarding / paper / rejected items) so already-known
benchmarks are never repeatedly re-proposed.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

# url -> parsed JSON
Fetch = Callable[[str], object]
HF_API = "https://huggingface.co/api/datasets"
HF_PAPERS_API = "https://huggingface.co/api/papers/search"
GH_API = "https://api.github.com/search/repositories"
GH_CONTENTS_API = "https://api.github.com/repos"

DEFAULT_QUERIES = ("llm benchmark", "agent benchmark", "reasoning benchmark", "llm evaluation")
ALL_SITES = ("huggingface", "github", "arxiv", "registries")

EVAL_REGISTRIES = (
    ("harbor-datasets", "harbor-framework/harbor-datasets", "datasets", "harbor"),
    ("inspect-evals", "UKGovernmentBEIS/inspect_evals", "src/inspect_evals", None),
    ("lmms-eval", "EvolvingLMMs-Lab/lmms-eval", "lmms_eval/tasks", "composed"),
    ("opencompass", "open-compass/opencompass", "opencompass/configs/datasets", None),
)

# words in tags / names -> catalog task kind (first match wins; a hint for the reviewer only)
KIND_HINTS = (
    (("harbor", "devops-gym", "sregym", "bountybench", "cybergym"), "harbor"),
    (("swe", "repository-level", "patch"), "swe-patch"),
    (("terminal", "shell", "cli-agent"), "terminal"),
    (("osworld", "desktop", "gui-agent", "computer-use"), "desktop"),
    (("multimodal", "image", "vision", "visual"), "mcq-image"),
    (("code", "programming", "humaneval", "mbpp", "sql", "kernel"), "code"),
    (("math", "aime", "olympiad", "gsm"), "math-expr"),
    (("instruction-following", "ifeval"), "instruction-following"),
    (("multiple-choice", "mcq", "multiple_choice"), "mcq"),
    (("question-answering", "factuality", "qa"), "judge-qa"),
    (("audio", "speech", "video", "long-context", "rubric", "safety", "red-team", "agent", "mcp", "tool-use", "office"), "composed"),
)


def _fetch(url: str) -> object:
    headers = {"Accept": "application/json", "User-Agent": "dynbench-scout"}
    if "api.github.com" in url:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read(8 * 1024 * 1024))


def _words(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", text.lower()).strip() + " "


def guess_kind(words: list[str]) -> str | None:
    """Whole-word match (``swe`` must not fire on "answering"); CamelCase names are split first."""
    text = _words(" ".join(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", w) for w in words))
    for keys, kind in KIND_HINTS:
        if any(_words(k) in text for k in keys):
            return kind
    return None


BENCH_NAME = re.compile(r"bench|eval|arena|leaderboard|exam|gym|world", re.I)
BENCH_TOPICS = {"benchmark", "benchmarks", "evaluation", "llm-evaluation", "llm-benchmark", "llm-eval", "evals",
                "agent-benchmark", "ai-evaluation"}
NOT_TASKS = re.compile(r"(^|[/_-])(results?|requests|submissions|details|logs?|traces|trajectories)([/_-]|$)", re.I)
MODEL_WORDS = re.compile(r"\b(llms?|language models?|models?|agents?|ai|vlm|mllm|multimodal)\b", re.I)
MIN_RELEVANCE = 2


def relevance(row: dict) -> int:
    """How much a candidate looks like a benchmark of model capability (not a library or a results dump)."""
    name, desc = row["id"].split("/")[-1], row.get("description") or ""
    tags = {t.lower() for t in row.get("tags") or []}
    score = 2 * bool(BENCH_NAME.search(name)) + 2 * bool(tags & BENCH_TOPICS)
    score += bool(re.search(r"benchmark|evaluation", desc, re.I) and MODEL_WORDS.search(desc))
    score += any(t.startswith("task_categories:") for t in tags)
    if row["source"] == "registry":
        score = max(score, 3)
    elif row["source"] == "arxiv" and (row.get("popularity") or {}).get("upvotes", 0) >= 15:
        score += 1
    score -= 3 * bool(NOT_TASKS.search(row["id"]))
    if row["source"] == "github" and not (MODEL_WORDS.search(desc) or tags & {"llm", "llms", "ai-agents", "agents"}):
        score -= 2  # benchmarking libraries for software, not model benchmarks
    return score


def _extract_slug(loc: str) -> str | None:
    if not loc:
        return None
    for pattern in (
        r"hf://datasets/([^@\s#]+)",
        r"https?://huggingface\.co/datasets/([^/?#\s]+/[^/?#\s]+)",
        r"git\+https?://github\.com/([^/\s]+/[^/.\s#]+)",
        r"https?://github\.com/([^/\s]+/[^/.\s#]+)",
    ):
        match = re.match(pattern, loc.strip())
        if match:
            return match.group(1).removesuffix(".git").lower()
    return None


def tracked_locations(sources_path: Path, tracker_path: Path | None = None) -> set[str]:
    """Known upstream repo/dataset slugs from both ``configs/sources.json`` and ``configs/benchmarks/tracker.json``."""
    from .service import source_rows
    out: set[str] = set()
    sources = Path(sources_path)
    for source, _ in source_rows(sources):
        slug = _extract_slug(source.get("location", ""))
        if slug:
            out.add(slug)
    tpath = tracker_path if tracker_path is not None else (sources.parent / "benchmarks" / "tracker.json")
    if tpath and tpath.is_file():
        data = json.loads(tpath.read_text(encoding="utf-8"))
        for item in data.get("items", []):
            for field in ("location", "upstream"):
                slug = _extract_slug(item.get(field) or "")
                if slug:
                    out.add(slug)
    return out


def tracked_ids(tracker_path: Path | None) -> set[str]:
    if not tracker_path or not tracker_path.is_file():
        return set()
    data = json.loads(tracker_path.read_text(encoding="utf-8"))
    out = set()
    for item in data.get("items", []):
        if item.get("id"):
            out.add(name_key(item["id"]))
        if item.get("name"):
            out.add(name_key(item["name"]))
    return out


def name_key(identifier: str) -> str:
    """Repository/dataset name without owner, case and punctuation: TIGER-AI-Lab/MMLU-Pro -> mmlupro."""
    return re.sub(r"[^a-z0-9]", "", identifier.rsplit("/", 1)[-1].lower())


def hf_candidates(query: str, limit: int, fetch: Fetch, *, sort: str = "lastModified",
                  include_gated: bool = False, since_year: int | None = None) -> list[dict]:
    url = f"{HF_API}?{urllib.parse.urlencode({'search': query, 'sort': sort, 'direction': -1, 'limit': limit, 'full': 'false'})}"
    rows = []
    for item in fetch(url) or []:
        if not isinstance(item, dict) or not item.get("id") or item.get("private"):
            continue
        if item.get("gated") and not include_gated:
            continue
        created = str(item.get("createdAt") or "")
        if since_year is not None and created[:4].isdigit() and int(created[:4]) < since_year:
            continue
        tags = [t for t in item.get("tags") or [] if isinstance(t, str)]
        license_ = next((t.split(":", 1)[1] for t in tags if t.startswith("license:")), None)
        rows.append({"source": "huggingface", "id": item["id"], "url": f"https://huggingface.co/datasets/{item['id']}",
                     "location": f"hf://datasets/{item['id']}", "license": license_,
                     "access": "gated" if item.get("gated") else "public",
                     "popularity": {"downloads": item.get("downloads"), "likes": item.get("likes")},
                     "created_at": created[:10] or None,
                     "last_modified": item.get("lastModified"),
                     "kind_guess": guess_kind([item["id"], *tags]), "tags": tags[:20]})
    return rows


def gh_candidates(query: str, limit: int, fetch: Fetch, since_days: int, *, since_year: int | None = None) -> list[dict]:
    since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - since_days * 86400))
    created_filter = f" created:>={since_year}-01-01" if since_year is not None else ""
    q = f"{query} in:name,description,topics pushed:>{since}{created_filter}"
    url = f"{GH_API}?{urllib.parse.urlencode({'q': q, 'sort': 'stars', 'order': 'desc', 'per_page': min(limit, 100)})}"
    data = fetch(url) or {}
    rows = []
    for item in data.get("items", []) if isinstance(data, dict) else []:
        if item.get("private") or item.get("archived") or item.get("fork"):
            continue
        topics = item.get("topics") or []
        rows.append({"source": "github", "id": item["full_name"], "url": item.get("html_url"),
                     "location": f"git+https://github.com/{item['full_name']}",
                     "license": (item.get("license") or {}).get("spdx_id"), "access": "public",
                     "popularity": {"stars": item.get("stargazers_count")},
                     "created_at": (item.get("created_at") or "")[:10] or None,
                     "last_modified": item.get("pushed_at"),
                     "kind_guess": guess_kind([item["full_name"], item.get("description") or "", *topics]),
                     "tags": topics[:20], "description": (item.get("description") or "")[:300]})
    return rows


def arxiv_candidates(query: str, limit: int, fetch: Fetch, *, since_year: int = 2024) -> list[dict]:
    """Discover benchmark papers from arXiv via Hugging Face Papers search API."""
    url = f"{HF_PAPERS_API}?{urllib.parse.urlencode({'q': query})}"
    rows = []
    for entry in (fetch(url) or [])[:limit]:
        paper = entry.get("paper") if isinstance(entry, dict) and isinstance(entry.get("paper"), dict) else entry
        if not isinstance(paper, dict) or not paper.get("id"):
            continue
        pub = (paper.get("publishedAt") or "")[:10]
        if pub and pub[:4].isdigit() and int(pub[:4]) < since_year:
            continue
        title = (paper.get("title") or "").strip()
        gh = paper.get("githubRepo") or ""
        slug = _extract_slug(gh)
        cand_id = slug or f"arxiv:{paper['id']}"
        loc = f"git+https://github.com/{slug}" if slug else f"https://arxiv.org/abs/{paper['id']}"
        rows.append({
            "source": "arxiv", "id": cand_id, "arxiv_id": paper["id"],
            "url": gh or f"https://arxiv.org/abs/{paper['id']}", "location": loc,
            "license": None, "access": "public" if slug else "unknown",
            "popularity": {"upvotes": paper.get("upvotes") or 0, "stars": paper.get("githubStars") or 0},
            "last_modified": pub, "kind_guess": guess_kind([cand_id, title]),
            "tags": ["arxiv"], "description": title[:300],
        })
    return rows


def registry_candidates(fetch: Fetch, *, registries=EVAL_REGISTRIES) -> list[dict]:
    """Diff major open-source eval registries (Harbor, inspect_evals, lmms-eval, OpenCompass)."""
    rows = []
    for reg_name, repo, subdir, default_kind in registries:
        url = f"{GH_CONTENTS_API}/{repo}/contents/{subdir}"
        for item in fetch(url) or []:
            if not isinstance(item, dict) or item.get("type") != "dir":
                continue
            name = item.get("name") or ""
            if not name or name.startswith("_") or name.startswith(".") or name in ("utils", "common", "tests"):
                continue
            rows.append({
                "source": "registry", "registry": reg_name, "id": f"{reg_name}/{name}",
                "url": item.get("html_url") or f"https://github.com/{repo}/tree/main/{subdir}/{name}",
                "location": f"git+https://github.com/{repo}", "license": None, "access": "public",
                "popularity": {}, "last_modified": None,
                "kind_guess": default_kind or guess_kind([name]), "tags": [reg_name],
                "description": f"Listed in {reg_name} ({repo}/{subdir}/{name})",
            })
    return rows


def tracker_proposals(report: dict, *, max_items: int = 20) -> list[dict]:
    """Format top scout candidates as draft ``configs/benchmarks/tracker.json`` entries for maintainer review."""
    proposals = []
    for cand in (report.get("candidates") or [])[:max_items]:
        raw_name = cand["id"].split("/")[-1]
        bid = re.sub(r"[^a-z0-9]+", "-", raw_name.lower()).strip("-") or "candidate"
        proposals.append({
            "id": bid,
            "name": raw_name,
            "stage": "found",
            "area": "knowledge",
            "access": cand.get("access") or "public",
            "kind": cand.get("kind_guess") or "composed",
            "priority": 3,
            "upstream": cand.get("url"),
            "location": cand.get("location"),
            **({"license": cand["license"]} if cand.get("license") else {}),
            "note": f"由 dynbench discover ({cand.get('source')}) 自动发现，待核验题量、许可与判分器后定稿。",
        })
    return proposals


def scout(*, sources_path: Path, tracker_path: Path | None = None, queries=DEFAULT_QUERIES,
          sites=("huggingface", "github"), limit: int = 30, since_days: int = 90,
          hf_sort: str = "lastModified", include_gated: bool = False, since_year: int = 2024,
          fetch: Fetch = _fetch, min_relevance: int = MIN_RELEVANCE) -> dict:
    tpath = tracker_path if tracker_path is not None else (Path(sources_path).parent / "benchmarks" / "tracker.json")
    known = tracked_locations(sources_path, tpath)
    known_names = {name_key(location) for location in known} | tracked_ids(tpath)
    seen, candidates, errors = set(), [], []
    for site in sites:
        if site == "registries":
            try:
                rows = registry_candidates(fetch)
            except Exception as error:
                errors.append({"site": site, "query": "*", "error": type(error).__name__, "detail": str(error)[:200]})
                continue
            for row in rows:
                key = (row["source"], row["id"].lower())
                if key in seen:
                    continue
                seen.add(key)
                row["already_tracked"] = name_key(row["id"]) in known_names
                row["relevance"] = relevance(row)
                candidates.append(row)
            continue
        for query in queries:
            try:
                if site == "huggingface":
                    sorts = ("likes", "lastModified") if hf_sort == "both" else (hf_sort,)
                    rows = []
                    for s in sorts:
                        rows += hf_candidates(query, limit, fetch, sort=s, include_gated=include_gated,
                                              since_year=since_year if since_year > 2024 else None)
                elif site == "github":
                    rows = gh_candidates(query, limit, fetch, since_days,
                                         since_year=since_year if since_year > 2024 else None)
                elif site == "arxiv":
                    rows = arxiv_candidates(query, limit, fetch, since_year=since_year)
                else:
                    raise ValueError(f"unknown discovery site {site!r}")
            except Exception as error:  # one failing source must show up, not abort the scan
                errors.append({"site": site, "query": query, "error": type(error).__name__, "detail": str(error)[:200]})
                continue
            for row in rows:
                key = (row["source"], row["id"].lower())
                if key in seen:
                    continue
                seen.add(key)
                row["already_tracked"] = row["id"].lower() in known
                row["relevance"] = relevance(row)
                candidates.append(row)
    # Same source under another owner or site (a mirror, the code repo of a tracked dataset): not a new benchmark.
    for row in candidates:
        if not row["already_tracked"] and name_key(row["id"]) in known_names:
            row["likely_mirror_of_tracked"] = True
    popularity = lambda c: max(v or 0 for v in c["popularity"].values()) if c["popularity"] else 0  # noqa: E731
    fresh = [c for c in candidates if not c["already_tracked"] and not c.get("likely_mirror_of_tracked")
             and c["relevance"] >= min_relevance]
    fresh.sort(key=lambda c: (-c["relevance"], -popularity(c)))
    # Several candidates with one name (dataset + code repo, re-uploads): keep the best ranked, list the rest on it.
    grouped, by_name = [], {}
    for row in fresh:
        first = by_name.setdefault(name_key(row["id"]), row)
        if first is row:
            grouped.append(row)
        else:
            first.setdefault("same_name", []).append({"source": row["source"], "id": row["id"], "url": row["url"]})
    fresh = grouped
    dropped = sum(1 for c in candidates if not c["already_tracked"] and c["relevance"] < min_relevance)
    return {"schema": "dynbench-scout/v1", "queries": list(queries), "sites": list(sites),
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "tracked": len(known),
            "candidates": fresh, "already_tracked": [c["id"] for c in candidates if c["already_tracked"]],
            "likely_mirrors": [c["id"] for c in candidates if c.get("likely_mirror_of_tracked")],
            "below_relevance": dropped, "min_relevance": min_relevance,
            "errors": errors, "note": "review list only: kind_guess is a hint; nothing was added to the catalog"}
