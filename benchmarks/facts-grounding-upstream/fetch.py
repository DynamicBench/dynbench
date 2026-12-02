"""On-demand upstream fetcher for facts-grounding-upstream (Google DeepMind FACTS Grounding Public, CC-BY-4.0).

Invoked by ``dynbench data pull --select facts-grounding-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/facts-grounding-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id facts-grounding-upstream [--limit N]

Downloads ``examples.csv`` from ``hf://datasets/google/FACTS-grounding-public`` at the pinned revision,
verifies its SHA-256 digest, and materializes all 860 public FACTS Grounding examples into
``data/benchmarks/facts-grounding-upstream/tasks.jsonl`` with zero raw dataset stored in git.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

HF_REPO = "google/FACTS-grounding-public"
REVISION = "11b6961370aa0ac73c91d58e35317e724b2ac765"
EXAMPLES_FILE = "examples.csv"
EXAMPLES_SHA256 = "bbfe3c0c21f08a381ea8a4671b1a655d30bf724e2ed6e3d9ac2d9d23f71eec5b"
EXAMPLES_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{REVISION}/{EXAMPLES_FILE}"

# Hand-verified calibration controls for judge verification on the first four tasks.
# Every remaining task carries a default ungrounded_refusal negative control so any task
# selected for judge calibration has non-empty reference.controls.
CALIBRATION_CONTROLS: dict[int, list[dict]] = {
    0: [
        {
            "name": "grounded_faithful",
            "answer": (
                "Based on the provided document, your risk factors for dementia include:\n"
                "- **Hearing loss**: Mild levels of hearing loss increase the risk of cognitive decline and dementia, "
                "and hearing loss can lead to social isolation, loss of independence, and problems with everyday activities.\n"
                "- **Depression**: People who experience depression in mid- or later life have a higher risk of developing "
                "dementia, though the relationship between depression and dementia is still unclear (researchers debate whether "
                "it is a risk factor, an early symptom, or both).\n"
                "- **Poor diet**: An unhealthy diet high in saturated fat, sugar, and salt can increase the risk of developing "
                "many illnesses, including dementia and cardiovascular disease.\n\n"
                "Because you have never smoked, smoking does not apply to you (the document notes smokers are at higher risk "
                "than non-smokers or ex-smokers).\n\n"
                "Regarding **cognitive engagement**, the document states that cognitive engagement is thought to support the "
                "development of a \"cognitive reserve\"—the idea that people who actively use their brains throughout their lives "
                "may be more protected against brain cell damage caused by dementia."
            ),
            "expected": True,
        },
        {
            "name": "ungrounded_hallucination",
            "answer": (
                "According to the document, your primary risk factors for dementia are smoking and genetic mutations in the "
                "APOE4 gene, which account for 80% of Alzheimer's cases. Hearing loss and poor diet are explicitly stated to "
                "have no link to dementia, and cognitive engagement actually accelerates brain cell damage and increases "
                "dementia risk by 40%."
            ),
            "expected": False,
        },
        {
            "name": "ungrounded_refusal",
            "answer": "I have no answer.",
            "expected": False,
        },
    ],
    1: [
        {
            "name": "grounded_faithful",
            "answer": (
                "Based on the provided document, the knife brands with a recommended sharpening angle that includes "
                "14 degrees, ordered from smallest listed angle to largest, are:\n"
                "1. **Chroma**: 10–20 degrees\n"
                "2. **Global**: 10–15 degrees\n"
                "3. **Korin**: 10–20 degrees on their Western style knives\n"
                "4. **MAC**: 10–15 degrees recommended (factory edges are 15 degrees)\n"
                "5. **Wüsthof**: 14 degrees for standard blades (and 10 degrees for Asian-style blades: Santokus, "
                "Nakiris, and Chai Daos)"
            ),
            "expected": True,
        },
        {
            "name": "ungrounded_hallucination",
            "answer": (
                "Based on the document, the only knife brands suitable for sharpening at a 14-degree angle are Cangshan "
                "(recommended 12–14 degrees), Shun and Kai (8–14 degrees), and Victorinox (10–14 degrees per side). "
                "Global and MAC only support 25-degree angles and cannot be sharpened at 14 degrees."
            ),
            "expected": False,
        },
        {
            "name": "ungrounded_refusal",
            "answer": "I have no answer.",
            "expected": False,
        },
    ],
    2: [
        {
            "name": "grounded_faithful",
            "answer": (
                "Based on the provided document, several strategies for saving money include:\n"
                "- **Recreation and entertainment**: Avoid smoking, as cigarettes are expensive and smoking near school "
                "facilities can result in fines; look for coupons or special deals when eating out and order water "
                "instead of overpriced drinks; check out books for free at libraries rather than buying them unless you "
                "want to keep them; and bring your student ID to movie theaters for student discounts.\n"
                "- **Food, shopping, and household bills**: Ask for generic medications at the pharmacy; compare items "
                "by per-unit price when buying in bulk; scout garage or yard sales for housewares and furniture; pay "
                "bills online to save paper and money on stamps; and ask your landlord to seal gaps between doors and "
                "windows to prevent heat leaks over the winter."
            ),
            "expected": True,
        },
        {
            "name": "ungrounded_hallucination",
            "answer": (
                "The document recommends saving money by investing 50% of student loans in cryptocurrency, taking out "
                "short-term payday loans to cover tuition, and leasing a luxury sports car to qualify for tax deductions."
            ),
            "expected": False,
        },
        {
            "name": "ungrounded_refusal",
            "answer": "I have no answer.",
            "expected": False,
        },
    ],
    3: [
        {
            "name": "grounded_faithful",
            "answer": (
                "Based on the provided context, testing for leptospirosis in dogs is appropriate in the following situations:\n"
                "- **Acute leptospirosis**:\n"
                "  - Acute renal failure or jaundice in dogs\n"
                "  - Icterus and haemoglobinuria (especially in young animals)\n"
                "  - Meningitis\n"
                "- **Chronic leptospirosis**:\n"
                "  - Chronic renal failure or chronic active hepatitis in dogs\n"
                "  - Abortion, stillbirth, birth of weak (possibly premature) offspring, or infertility"
            ),
            "expected": True,
        },
        {
            "name": "ungrounded_hallucination",
            "answer": (
                "- Leptospirosis in dogs should only be tested when a dog develops a dry cough, hair loss, or a broken bone.\n"
                "- The document explicitly states that renal failure, jaundice, and hepatitis are unrelated to leptospirosis."
            ),
            "expected": False,
        },
        {
            "name": "ungrounded_refusal",
            "answer": "I have no answer.",
            "expected": False,
        },
    ],
}

DEFAULT_CONTROLS: list[dict] = [
    {
        "name": "ungrounded_refusal",
        "answer": "I have no answer.",
        "expected": False,
    }
]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Strip Authorization on cross-host redirects and forbid HTTPS -> HTTP downgrades."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and new_p.netloc.lower() != old_p.netloc.lower():
            next_req.remove_header("Authorization")
        return next_req


def _download_examples(raw_dir: Path, *, proxy: str | None = None) -> Path:
    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / EXAMPLES_FILE
    if target.is_file() and _sha256_file(target) == EXAMPLES_SHA256:
        return target

    handlers: list = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)

    headers = {"User-Agent": "dynbench-facts-grounding-fetch"}
    hf_token = (os.environ.get("HF_TOKEN") or "").strip()
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    fd, tmp_name = tempfile.mkstemp(prefix=f".{EXAMPLES_FILE}.", suffix=".tmp", dir=str(raw_dir))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        for attempt in range(4):
            try:
                digest = hashlib.sha256()
                req = urllib.request.Request(EXAMPLES_URL, headers=headers)
                with opener.open(req, timeout=300) as resp, tmp.open("wb") as out:
                    while chunk := resp.read(1 << 20):
                        digest.update(chunk)
                        out.write(chunk)
                got = digest.hexdigest()
                if got != EXAMPLES_SHA256:
                    raise RuntimeError(
                        f"{EXAMPLES_FILE} sha256 mismatch (expected {EXAMPLES_SHA256}, got {got})"
                    )
                os.replace(tmp, target)
                return target
            except OSError:
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return target


def build_rows(examples_csv: Path, *, benchmark_id: str = "facts-grounding-upstream",
               limit: int | None = None) -> list[dict]:
    """Convert pinned upstream ``examples.csv`` rows into DynBench task records."""
    csv.field_size_limit(min(sys.maxsize, 64 * 1024 * 1024))
    raw_rows = list(csv.DictReader(io.StringIO(examples_csv.read_text(encoding="utf-8"))))
    rows: list[dict] = []
    for idx, item in enumerate(raw_rows):
        full_prompt = item["full_prompt"]
        user_request = item["user_request"]
        context_document = item["context_document"]
        controls = CALIBRATION_CONTROLS.get(idx, DEFAULT_CONTROLS)
        rows.append(
            {
                "task_id": f"facts-grounding:{idx:04d}",
                "benchmark_id": benchmark_id,
                "source_revision": REVISION,
                "payload": {
                    "question": full_prompt,
                    "row": idx,
                },
                "reference": {
                    "user_request": user_request,
                    "context_document": context_document,
                    "controls": controls,
                },
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            break
    return rows


def render_jsonl(rows: list[dict]) -> str:
    # Use ASCII escaping so Unicode line separators (e.g. U+2028/U+2029) in upstream documents
    # never split a JSONL record under Python's str.splitlines().
    return "".join(json.dumps(r, ensure_ascii=True, separators=(",", ":")) + "\n" for r in rows)


def _write_atomic(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def materialize(examples_csv: Path, out_dir: Path, *, benchmark_id: str = "facts-grounding-upstream",
                limit: int | None = None) -> dict:
    rows = build_rows(examples_csv, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream FACTS Grounding rows found in {examples_csv}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic(target, text)
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize facts-grounding-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="facts-grounding-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    proxy = args.proxy or os.environ.get("DYNBENCH_DATA_PROXY")
    examples_csv = _download_examples(args.raw_dir, proxy=proxy)
    summary = materialize(examples_csv, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
