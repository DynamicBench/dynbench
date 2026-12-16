"""Two-tier judge model policy (`equivalence_checker` vs `rubric_scorer`) and cross-gateway matching.

DynBench distinguishes two fundamentally different uses of LLM judges:

1. ``equivalence_checker`` (check-model fallback):
   Verifies whether a candidate response is factually, symbolically, or structurally
   equivalent to an explicit ground-truth reference where exact string/regex matching
   is brittle. Any sufficiently capable **non-self-judging** check model (e.g.
   ``qwen-plus``, ``deepseek-v4.1-flash``, ``gemini-4-hydrogen``) is permitted, and
   cross-gateway runs of the same canonical model (or audited check-model substitutions)
   may be merged cleanly once core task/grader protocol locks match.

2. ``rubric_scorer`` (value model / rubric judge):
   Scores multi-criterion clinical/research rubrics, open-ended quality, or behavioral
   monitors where judge calibration directly defines the benchmark score. Official
   upstream judge model(s) are recorded in ``configs/benchmarks/judge_policy.json``
   and must be aligned for final evaluation; substituting a different judge model
   across handoff stages remains a strict ``ProtocolDriftError``.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

JUDGE_POLICY_SCHEMA = "dynbench-judge-policy/v1"
DEFAULT_JUDGE_POLICY_REL = Path("configs/benchmarks/judge_policy.json")
JUDGE_TIERS = frozenset({"equivalence_checker", "rubric_scorer"})

_FAMILY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai", re.compile(r"(?:^|[-_/])(?:gpt|o1|o3|o4|chatgpt|codex)(?:[-_.\d]|$)", re.I)),
    ("claude", re.compile(r"(?:^|[-_/])(?:claude|anthropic|opus|sonnet|haiku)(?:[-_.\d]|$)", re.I)),
    ("gemini", re.compile(r"(?:^|[-_/])(?:gemini|gemma|google)(?:[-_.\d]|$)", re.I)),
    ("qwen", re.compile(r"(?:^|[-_/])(?:qwen|qwq|dashscope)(?:[-_.\d]|$)", re.I)),
    ("deepseek", re.compile(r"(?:^|[-_/])(?:deepseek)(?:[-_.\d]|$)", re.I)),
    ("kimi", re.compile(r"(?:^|[-_/])(?:kimi|moonshot)(?:[-_.\d]|$)", re.I)),
    ("grok", re.compile(r"(?:^|[-_/])(?:grok|xai)(?:[-_.\d]|$)", re.I)),
    ("llama", re.compile(r"(?:^|[-_/])(?:llama|meta)(?:[-_.\d]|$)", re.I)),
    ("muse", re.compile(r"(?:^|[-_/])(?:muse)(?:[-_.\d]|$)", re.I)),
    ("glm", re.compile(r"(?:^|[-_/])(?:glm|zhipu|chatglm)(?:[-_.\d]|$)", re.I)),
    ("mistral", re.compile(r"(?:^|[-_/])(?:mistral|mixtral)(?:[-_.\d]|$)", re.I)),
    ("minimax", re.compile(r"(?:^|[-_/])(?:minimax|abab)(?:[-_.\d]|$)", re.I)),
    ("doubao", re.compile(r"(?:^|[-_/])(?:doubao|seed)(?:[-_.\d]|$)", re.I)),
    ("yi", re.compile(r"(?:^|[-_/])(?:yi)(?:[-_.\d]|$)", re.I)),
)


def canonical_model_name(name: str | None) -> str:
    """Strip gateway/provider prefixes (e.g. ``agy-cli/gemini-4-hydrogen`` -> ``gemini-4-hydrogen``)."""
    raw = str(name or "").strip().lower()
    if not raw:
        return ""
    if "/" in raw:
        raw = raw.rsplit("/", 1)[-1].strip()
    if ":" in raw and not raw.startswith("http"):
        left, right = raw.split(":", 1)
        if left in {
            "openai", "anthropic", "google", "dashscope", "modelrouter", "agy-cli",
            "magpie", "deepseek", "openrouter", "bedrock", "vertex", "together",
            "fireworks", "azure",
        }:
            raw = right.strip()
    return raw


def model_family(name: str | None) -> str | None:
    """Return canonical model family label for self-judging checks, or ``None`` if unknown."""
    canon = canonical_model_name(name)
    if not canon:
        return None
    for fam, pat in _FAMILY_PATTERNS:
        if pat.search(canon):
            return fam
    return None


def is_self_judging(candidate_model: str | None, judge_model: str | None) -> bool:
    """True when candidate and judge share the same canonical model name or known model family."""
    cc = canonical_model_name(candidate_model)
    jc = canonical_model_name(judge_model)
    if cc and jc and cc == jc:
        return True
    cf = model_family(candidate_model)
    jf = model_family(judge_model)
    return bool(cf and jf and cf == jf)


def load_judge_policy(root: Path | None = None, path: Path | None = None) -> dict[str, Any]:
    """Load ``configs/benchmarks/judge_policy.json`` (returns empty fallback if absent)."""
    target = path
    if target is None and root is not None:
        target = Path(root) / DEFAULT_JUDGE_POLICY_REL
    if target is None or not target.is_file():
        return {"schema": JUDGE_POLICY_SCHEMA, "defaults": {}, "benchmarks": {}}
    doc = json.loads(target.read_text(encoding="utf-8"))
    if doc.get("schema") != JUDGE_POLICY_SCHEMA:
        raise ValueError(f"{target}: expected schema {JUDGE_POLICY_SCHEMA}")
    return doc


def benchmark_judge_policy(benchmark_id: str, policy: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Return the per-benchmark judge policy record, or ``None`` if not declared."""
    if not policy:
        return None
    benches = policy.get("benchmarks") or {}
    rec = benches.get(benchmark_id)
    return dict(rec) if isinstance(rec, dict) else None


def validate_judge_policy_coverage(root: Path, policy_path: Path | None = None) -> dict[str, Any]:
    """Verify every active catalog benchmark declaring a ``judge`` role has a valid policy entry."""
    from ..benchmarks.board import catalog_entries
    from ..benchmarks.catalog import read_entry_file

    def _load(rel: str | Path) -> dict[str, Any]:
        p = Path(rel)
        full = p if p.is_absolute() else root / p
        return json.loads(full.read_text(encoding="utf-8"))

    policy = load_judge_policy(root=root, path=policy_path)
    benches = policy.get("benchmarks") or {}

    active = catalog_entries(root, _load)
    active_ids = {e["benchmark_id"] for e in active}
    judge_ids: set[str] = set()
    for e in active:
        bid = e["benchmark_id"]
        entry_path = root / "configs/benchmarks/entries" / f"{bid}.json"
        if entry_path.is_file():
            cat = read_entry_file(entry_path)["catalog"]
            if "judge" in (cat.get("roles") or {}):
                judge_ids.add(bid)

    missing = sorted(judge_ids - set(benches))
    extra = sorted(set(benches) - judge_ids)
    invalid: list[str] = []
    tier_counts = {"equivalence_checker": 0, "rubric_scorer": 0}
    for bid, rec in sorted(benches.items()):
        tier = rec.get("judge_tier")
        if tier not in JUDGE_TIERS:
            invalid.append(f"{bid}: invalid judge_tier={tier!r}")
            continue
        tier_counts[tier] += 1
        if tier == "rubric_scorer" and not rec.get("official_judge_models"):
            invalid.append(f"{bid}: rubric_scorer must declare non-empty official_judge_models")
        if not isinstance(rec.get("rationale"), str) or len(rec["rationale"].strip()) < 15:
            invalid.append(f"{bid}: missing rationale")

    return {
        "ok": not (missing or extra or invalid),
        "active_benchmarks": len(active_ids),
        "judge_benchmarks": len(judge_ids),
        "tier_counts": tier_counts,
        "missing": missing,
        "extra": extra,
        "invalid": invalid,
    }
