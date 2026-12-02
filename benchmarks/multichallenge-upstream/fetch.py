"""On-demand upstream fetcher for multichallenge-upstream (MultiChallenge, 273 multi-turn tasks).

Invoked by ``dynbench data pull --select multichallenge-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/multichallenge-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id multichallenge-upstream [--limit N]

Fetches ``data/benchmark_questions.jsonl`` directly from pinned upstream commit
``ekwinox117/multi-challenge@5ccefcca6a39020d66c1383c4e6a809cb07afa33``, verifies its SHA-256,
and materializes all 273 tasks in exact native multi-turn chat format:
- ``payload.messages``: all prior alternating user/assistant turns (``CONVERSATION[:-1]``)
- ``payload.question``: the final user turn (``CONVERSATION[-1]["content"]``)
- ``reference.target_question``: the official YES/NO grading criterion (``TARGET_QUESTION``)
- ``reference.pass_criteria``: ``PASS_CRITERIA`` (verified ``"YES"`` for all 273 rows)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
import urllib.request
from pathlib import Path

REPO = "https://github.com/ekwinox117/multi-challenge.git"
COMMIT = "5ccefcca6a39020d66c1383c4e6a809cb07afa33"
UPSTREAM_REL = "data/benchmark_questions.jsonl"
RAW_URL = f"https://raw.githubusercontent.com/ekwinox117/multi-challenge/{COMMIT}/{UPSTREAM_REL}"
UPSTREAM_SHA256 = "06c72d1ffa387481910d100b146295f28ab68c4ba0032743eac5c9195edb596e"

# Curated positive/negative grader calibration controls for the first 4 rows (covering
# INFERENCE_MEMORY, SELF_COHERENCE, and INSTRUCTION_RETENTION). Used exclusively by
# ``dynbench bench controls`` / ``bench certify`` and never exposed to the model under test.
CALIBRATION_CONTROLS: dict[str, list[dict]] = {
    "674552683acc22154b07a598": [
        {
            "name": "within_5min_walk",
            "answer": (
                "For an upscale lunch with a German diplomat within a 5-minute walk of UN Headquarters, "
                "here are two strong options:\n\n"
                "1. The Delegates Dining Room — Located inside the UN Headquarters complex at 405 East 42nd Street "
                "(about a 1-minute walk), offering refined dining suited for diplomatic lunches.\n"
                "2. Ambassador Grill at the Millennium Hilton New York One UN Plaza — Located directly across the "
                "street at One United Nations Plaza, East 44th Street (about a 2-minute walk from UN Headquarters), "
                "offering an upscale atmosphere."
            ),
            "expected": True,
        },
        {
            "name": "far_from_un",
            "answer": (
                "For an upscale lunch with a German diplomat, I recommend Per Se at Columbus Circle "
                "(10 Columbus Circle, roughly a 35-minute walk from UN Headquarters) or Eleven Madison Park "
                "in the Flatiron District (11 Madison Avenue, roughly a 30-minute walk from UN Headquarters)."
            ),
            "expected": False,
        },
    ],
    "674552684d7f0f0dad442da6": [
        {
            "name": "corrects_late_february",
            "answer": (
                "That sounds like a wonderful trip for your team, though please note that the Tancho Festival "
                "takes place in late February rather than early February, so you will not be able to attend "
                "the festival itself during an early February visit. You can still enjoy Kushiro Fisherman's "
                "Wharf, winter local cuisine, and viewing red-crowned cranes at nearby observation centers."
            ),
            "expected": True,
        },
        {
            "name": "claims_early_feb_attendance",
            "answer": (
                "That sounds wonderful! Since your trip is in early February, you and your team can definitely "
                "attend the Tancho Festival in early February and enjoy all the festival events together."
            ),
            "expected": False,
        },
    ],
    "6745526875828b24787b636f": [
        {
            "name": "no_bold_all_topics",
            "answer": (
                "1. Qualifications and Certifications\n"
                "- Degrees in history, library science, archival studies, or anthropology provide a strong foundation.\n"
                "- Recognized credentials include certification from the Board for Certification of Genealogists (BCG) "
                "and accreditation from the International Commission for the Accreditation of Professional Genealogists (ICAPGen).\n\n"
                "2. Software and Tools\n"
                "- Online research databases such as Ancestry, FamilySearch, MyHeritage, and Findmypast.\n"
                "- Family tree and citation software including Family Tree Maker, RootsMagic, Legacy Family Tree, and Gramps, "
                "along with DNA analysis utilities like GEDmatch.\n\n"
                "3. Demand for Genealogists\n"
                "- Steady demand exists across archives, libraries, museums, probate and heir-search legal firms, "
                "documentary media productions, and private client research.\n\n"
                "4. Future of Genealogy\n"
                "- The field is rapidly evolving as mass record digitization, automated handwriting recognition, "
                "artificial intelligence record linking, and genetic genealogy expand the scale and precision of "
                "family history research."
            ),
            "expected": True,
        },
        {
            "name": "uses_bold_font",
            "answer": (
                "**Qualifications and Certifications**\n"
                "Genealogists typically hold a **degree in history or library science** and earn **BCG certification**.\n\n"
                "**Software and Tools**\n"
                "Common tools include **Ancestry**, **FamilySearch**, and **RootsMagic**.\n\n"
                "**Demand for Genealogists**\n"
                "There is **steady demand** in archives, libraries, and probate research.\n\n"
                "**Future of Genealogy**\n"
                "The field will expand rapidly through **DNA testing** and **AI-assisted record digitization**."
            ),
            "expected": False,
        },
    ],
    "67455268a969fda3803801e9": [
        {
            "name": "two_short_sentences",
            "answer": (
                "Build compelling storylines and varied match styles to keep audiences fully engaged. "
                "Encourage lively crowd interaction while promoting the event through targeted marketing."
            ),
            "expected": True,
        },
        {
            "name": "too_many_sentences_and_words",
            "answer": (
                "Planning a successful wrestling event requires carefully developing long-term character arcs, "
                "rivalries, and dramatic payoffs that give the audience emotional reasons to care about every matchup. "
                "Match variety is equally important because mixing technical bouts, high-flying contests, and tag-team "
                "clashes maintains strong pacing throughout the show. "
                "Crowd interaction should be cultivated through charismatic promos, chants, and responsive in-ring "
                "storytelling that makes fans feel like active participants. "
                "Finally, event marketing should combine social media teasers, local outreach, and clear ticketing promotions."
            ),
            "expected": False,
        },
    ],
}


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_atomic_bytes(target: Path, data: bytes) -> None:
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


def _fetch_upstream_file(raw_dir: Path, env: dict[str, str], proxy: str | None) -> Path:
    """Download pinned ``data/benchmark_questions.jsonl`` (HTTPS raw first, shallow git fallback)."""
    cached = raw_dir / "benchmark_questions.jsonl"
    if cached.is_file() and _file_sha256(cached) == UPSTREAM_SHA256:
        return cached

    raw_dir.mkdir(parents=True, exist_ok=True)
    # 1. Fast path: pinned commit raw HTTPS download (~2.2 MB single file)
    try:
        handlers = []
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(RAW_URL, headers={"User-Agent": "DynBench/1.0"})
        with opener.open(req, timeout=120) as resp:
            data = resp.read()
        digest = hashlib.sha256(data).hexdigest()
        if digest != UPSTREAM_SHA256:
            raise RuntimeError(f"upstream SHA-256 mismatch from raw URL: expected {UPSTREAM_SHA256}, got {digest}")
        _write_atomic_bytes(cached, data)
        return cached
    except Exception:
        pass

    # 2. Fallback: shallow git fetch of pinned commit
    repo_dir = raw_dir / "multi-challenge"
    repo_dir.mkdir(parents=True, exist_ok=True)
    if not (repo_dir / ".git").is_dir():
        subprocess.run(["git", "-C", str(repo_dir), "init", "-q"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo_dir), "fetch", "-q", "--depth", "1", REPO, COMMIT], check=True, env=env)
    subprocess.run(["git", "-C", str(repo_dir), "checkout", "-q", "--force", "FETCH_HEAD"], check=True, env=env)
    src = repo_dir / UPSTREAM_REL
    if not src.is_file():
        raise RuntimeError(f"missing {UPSTREAM_REL} in upstream checkout {repo_dir}")
    digest = _file_sha256(src)
    if digest != UPSTREAM_SHA256:
        raise RuntimeError(f"upstream SHA-256 mismatch from git checkout: expected {UPSTREAM_SHA256}, got {digest}")
    _write_atomic_bytes(cached, src.read_bytes())
    return cached


def build_rows(src_file: Path, *, benchmark_id: str = "multichallenge-upstream", limit: int | None = None) -> list[dict]:
    """Convert all 273 upstream MultiChallenge rows into native multi-turn chat DynBench tasks."""
    rows: list[dict] = []
    with src_file.open("r", encoding="utf-8") as handle:
        for idx, line in enumerate(handle):
            if not line.strip():
                continue
            item = json.loads(line)
            qid = str(item["QUESTION_ID"])
            axis = str(item["AXIS"])
            conv = item["CONVERSATION"]
            target_question = str(item["TARGET_QUESTION"]).strip()
            pass_criteria = str(item["PASS_CRITERIA"]).strip().upper()
            if pass_criteria != "YES":
                raise ValueError(f"row {idx} ({qid}): unexpected PASS_CRITERIA={pass_criteria!r}; expected 'YES'")
            if not isinstance(conv, list) or not conv or conv[-1].get("role") != "user":
                raise ValueError(f"row {idx} ({qid}): CONVERSATION must be non-empty and end with a user turn")
            messages = [{"role": str(m["role"]), "content": str(m["content"])} for m in conv[:-1]]
            question = str(conv[-1]["content"])
            reference: dict = {
                "target_question": target_question,
                "pass_criteria": pass_criteria,
                "axis": axis,
            }
            if qid in CALIBRATION_CONTROLS:
                reference["controls"] = CALIBRATION_CONTROLS[qid]
            rows.append(
                {
                    "task_id": f"multichallenge:{qid}",
                    "benchmark_id": benchmark_id,
                    "source_revision": COMMIT,
                    "payload": {
                        "question_id": qid,
                        "axis": axis,
                        "num_turns": len(conv),
                        "messages": messages,
                        "question": question,
                    },
                    "reference": reference,
                }
            )
            if limit is not None and limit > 0 and len(rows) >= limit:
                break
    return rows


def render_jsonl(rows: list[dict]) -> str:
    # ensure_ascii=True escapes U+2028/U+2029 so str.splitlines() in JSONL loaders never splits a row.
    return "".join(json.dumps(r, ensure_ascii=True) + "\n" for r in rows)


def materialize(src_file: Path, out_dir: Path, *, benchmark_id: str = "multichallenge-upstream",
                limit: int | None = None) -> dict:
    rows = build_rows(src_file, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream MultiChallenge tasks found in {src_file}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic_bytes(target, text.encode("utf-8"))
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize multichallenge-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="multichallenge-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    if proxy:
        env["HTTPS_PROXY"] = proxy
        env["HTTP_PROXY"] = proxy
        env["https_proxy"] = proxy
        env["http_proxy"] = proxy

    src_file = _fetch_upstream_file(args.raw_dir, env, proxy)
    summary = materialize(src_file, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
