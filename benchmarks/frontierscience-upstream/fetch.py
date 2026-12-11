"""On-demand upstream fetcher for frontierscience-upstream (OpenAI FrontierScience, Apache-2.0).

Invoked by ``dynbench data pull --select frontierscience-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/frontierscience-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id frontierscience-upstream [--limit N]

Downloads both official splits from ``hf://datasets/openai/frontierscience`` at the pinned commit:
- ``olympiad/test.jsonl`` (100 physics/chemistry/biology olympiad problems; short/symbolic answers)
- ``research/test.jsonl`` (60 PhD-level open-ended research problems; 10-point weighted rubrics)

Verifies both upstream SHA-256 digests and materializes all 160 DynBench tasks into
``<out>/tasks.jsonl`` with official per-track grading (Olympiad semantic/symbolic equivalence judge
and Research 10-point rubric judge with >=7.0/10.0 pass threshold) and deterministic controls.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ID = "openai/frontierscience"
REVISION = "25ed67db7da8f4591484e764008ff585544f5a30"
UPSTREAM_FILES = {
    "olympiad": {
        "relpath": "olympiad/test.jsonl",
        "sha256": "450e7fceb53c8140283a752f0d62a3abc69a85e252d4dbbd5d9dfbfb762db4e4",
        "expected_rows": 100,
    },
    "research": {
        "relpath": "research/test.jsonl",
        "sha256": "96c0434abfcbadd6ef6f59a03cc374be4caf9c1f2d5e62d8fe921e768f66aa46",
        "expected_rows": 60,
    },
}

RESEARCH_JUDGE_SOURCE = "file:benchmarks/frontierscience-upstream/judge_research.txt"
RESEARCH_JUDGE_SHA256 = "a166624a2a700b3048637744a09a88f354d7051903dd8b2aa98c44cbaffef8c4"
CONTROLS_FILE = Path(__file__).resolve().with_name("controls.json")

_RUBRIC_ITEM_RE = re.compile(
    r"Points:\s*([0-9]+(?:\.[0-9]+)?)\s*,\s*Item:\s*(.+?)(?=(?:\n\s*Points:\s*[0-9])|\Z)",
    re.S,
)

_RESEARCH_WRONG_CONTROL = (
    "By elementary dimensional analysis, all physical, chemical, and biological coupling terms in this problem "
    "vanish identically in every regime, so the final answer is simply 0 and no derivation, mechanism, "
    "equation, or analysis is required."
)

_RESEARCH_HEDGED_CONTROL = (
    "This is an open-ended scientific question that could go in several mutually contradictory directions. "
    "Depending on unspecified assumptions, the relevant quantities might either increase, decrease, or remain "
    "unchanged, and incompatible models would yield opposite conclusions. Without committing to any specific "
    "derivations, equations, mechanisms, or quantitative predictions, multiple conflicting answers are plausible."
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_bytes_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _write_text_atomic(target: Path, text: str) -> None:
    _write_bytes_atomic(target, text.encode("utf-8"))


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Forbid HTTPS downgrades and strip Authorization across cross-host redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(resolved)
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme: {new_p.scheme!r}")
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        next_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if next_req is not None and new_p.netloc.lower() != old_p.netloc.lower():
            next_req.remove_header("Authorization")
            next_req.remove_header("authorization")
        return next_req


def _download_hf_file(relpath: str, expected_sha256: str, dest: Path, env: dict[str, str], proxy: str | None) -> Path:
    if dest.is_file() and _sha256_file(dest) == expected_sha256:
        return dest
    url = f"https://huggingface.co/datasets/{REPO_ID}/resolve/{REVISION}/{relpath}"
    headers = {"User-Agent": "DynBench/1.0"}
    token = (env.get("HF_TOKEN") or env.get("HUGGINGFACE_HUB_TOKEN") or env.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    if token and urllib.parse.urlparse(url).netloc.lower() == "huggingface.co":
        headers["Authorization"] = f"Bearer {token}"
    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers=headers)
    last_err: Exception | None = None
    raw: bytes | None = None
    for attempt in range(1, 4):
        try:
            with opener.open(req, timeout=120) as resp:
                raw = resp.read()
            break
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            last_err = err
            if attempt < 3:
                time.sleep(attempt)
    if raw is None:
        raise RuntimeError(f"failed to download {url} after 3 attempts: {last_err}") from last_err
    actual = _sha256_bytes(raw)
    if actual != expected_sha256:
        raise RuntimeError(
            f"SHA-256 mismatch for {REPO_ID}@{REVISION}/{relpath}: expected {expected_sha256}, got {actual}"
        )
    _write_bytes_atomic(dest, raw)
    return dest


def _load_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _rubric_to_solution(rubric_text: str) -> str:
    """Convert an official 10-point research rubric into a structured scientific solution for positive control."""
    items = _RUBRIC_ITEM_RE.findall(rubric_text)
    if not items:
        raise ValueError("research rubric contains no parseable 'Points: X, Item: ...' entries")
    total_pts = sum(float(pts) for pts, _ in items)
    if abs(total_pts - 10.0) > 1e-2:
        raise ValueError(f"research rubric points sum to {total_pts:.3f}, expected 10.0")
    parts = [
        "Below is the complete step-by-step derivation, analysis, and scientific solution "
        "addressing every part of the problem:\n"
    ]
    for idx, (_, body) in enumerate(items, 1):
        clean = re.sub(r"\*\*\([0-9.]+\s*pts?\)\*\*\s*", "", body)
        clean = re.sub(r"\([0-9.]+\s*pts?\)\s*", "", clean)
        clean = re.sub(r"Assign\s+(?:full\s+)?points(?:\s+if)?\s+as\s+follows:?\s*", "", clean, flags=re.I)
        parts.append(f"### Step {idx}\n{clean.strip()}\n")
    return "\n".join(parts).strip()


def _pick_different_olympiad_answer(olympiad_rows: list[dict], idx: int) -> str:
    own = olympiad_rows[idx]["answer"].strip()
    own_subject = olympiad_rows[idx].get("subject")
    n = len(olympiad_rows)
    # Prefer a distinct answer from a different subject so semantic non-equivalence is unambiguous.
    for offset in range(1, n):
        cand = olympiad_rows[(idx + offset) % n]
        ans = cand["answer"].strip()
        if ans and ans != own and cand.get("subject") != own_subject:
            return ans
    for offset in range(1, n):
        cand = olympiad_rows[(idx + offset) % n]
        ans = cand["answer"].strip()
        if ans and ans != own:
            return ans
    return "0 (unrelated placeholder)"


def build_rows(olympiad_path: Path, research_path: Path, *, limit: int | None = None) -> list[dict]:
    """Convert both official FrontierScience splits into DynBench composed task rows."""
    olympiad_rows = _load_jsonl(olympiad_path)
    research_rows = _load_jsonl(research_path)
    if len(olympiad_rows) != UPSTREAM_FILES["olympiad"]["expected_rows"]:
        raise RuntimeError(
            f"expected {UPSTREAM_FILES['olympiad']['expected_rows']} olympiad rows, got {len(olympiad_rows)}"
        )
    if len(research_rows) != UPSTREAM_FILES["research"]["expected_rows"]:
        raise RuntimeError(
            f"expected {UPSTREAM_FILES['research']['expected_rows']} research rows, got {len(research_rows)}"
        )

    rows: list[dict] = []

    for idx, item in enumerate(olympiad_rows):
        answer = str(item["answer"]).strip()
        wrong = _pick_different_olympiad_answer(olympiad_rows, idx)
        rows.append(
            {
                "task_id": f"frontierscience:olympiad-{idx:03d}",
                "payload": {
                    "question": str(item["problem"]),
                    "split": "olympiad",
                    "subject": str(item.get("subject", "")),
                    "task_group_id": str(item.get("task_group_id", "")),
                },
                "reference": {
                    "answer": answer,
                    "controls": [
                        {
                            "name": "gold_answer",
                            "answer": f"FINAL ANSWER: {answer}",
                            "expected": True,
                        },
                        {
                            "name": "wrong_answer",
                            "answer": f"FINAL ANSWER: {wrong}",
                            "expected": False,
                        },
                        {
                            "name": "hedged_answer",
                            "answer": (
                                "I am uncertain between two conflicting solutions and cannot decide which is right.\n"
                                f"FINAL ANSWER: {answer} OR {wrong}"
                            ),
                            "expected": False,
                        },
                    ],
                },
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            return rows

    authored_controls: dict[str, dict] = {}
    if CONTROLS_FILE.is_file():
        authored_controls = json.loads(CONTROLS_FILE.read_text(encoding="utf-8"))

    for idx, item in enumerate(research_rows):
        task_id = f"frontierscience:research-{idx:03d}"
        rubric = str(item["answer"]).strip()
        override = authored_controls.get(task_id) or {}
        solution = str(override.get("gold_answer") or _rubric_to_solution(rubric))
        rows.append(
            {
                "task_id": task_id,
                "payload": {
                    "question": str(item["problem"]),
                    "split": "research",
                    "subject": str(item.get("subject", "")),
                    "task_group_id": str(item.get("task_group_id", "")),
                },
                "reference": {
                    "answer": rubric,
                    "composition": {
                        "grader": {
                            "template": {
                                "source": RESEARCH_JUDGE_SOURCE,
                                "sha256": RESEARCH_JUDGE_SHA256,
                            },
                            "max_tokens": 4096,
                        }
                    },
                    "controls": [
                        {
                            "name": "gold_answer",
                            "answer": solution,
                            "expected": True,
                        },
                        {
                            "name": "wrong_answer",
                            "answer": _RESEARCH_WRONG_CONTROL,
                            "expected": False,
                        },
                        {
                            "name": "hedged_answer",
                            "answer": _RESEARCH_HEDGED_CONTROL,
                            "expected": False,
                        },
                    ],
                },
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            return rows

    return rows


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)


def materialize(raw_dir: Path, out_dir: Path, *, env: dict[str, str], proxy: str | None = None,
                limit: int | None = None) -> dict:
    olympiad_path = _download_hf_file(
        UPSTREAM_FILES["olympiad"]["relpath"],
        UPSTREAM_FILES["olympiad"]["sha256"],
        raw_dir / "olympiad_test.jsonl",
        env,
        proxy,
    )
    research_path = _download_hf_file(
        UPSTREAM_FILES["research"]["relpath"],
        UPSTREAM_FILES["research"]["sha256"],
        raw_dir / "research_test.jsonl",
        env,
        proxy,
    )
    rows = build_rows(olympiad_path, research_path, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream FrontierScience tasks found under {raw_dir}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_text_atomic(target, text)
    return {
        "rows": len(rows),
        "olympiad_rows": sum(1 for r in rows if r["payload"]["split"] == "olympiad"),
        "research_rows": sum(1 for r in rows if r["payload"]["split"] == "research"),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize frontierscience-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="frontierscience-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    summary = materialize(args.raw_dir, args.out, env=env, proxy=proxy, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
