"""On-demand upstream fetcher for culturalbench-upstream (CulturalBench-Easy, 1,227 cultural MCQ tasks).

Invoked by ``dynbench data pull --select culturalbench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/culturalbench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id culturalbench-upstream [--limit N]

Downloads the pinned official ``CulturalBench-Easy.csv`` from ``hf://datasets/kellycyy/CulturalBench``
at commit ``996d62a55f6a49c13596f0a31b772812a1aacd67`` (CC-BY-4.0), verifies its SHA-256 digest,
and materializes all 1,227 multiple-choice questions covering 45 countries/regions into gitignored
``data/benchmarks/culturalbench-upstream/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

HF_REPO = "kellycyy/CulturalBench"
HF_REVISION = "996d62a55f6a49c13596f0a31b772812a1aacd67"
ASSET_RELPATH = "CulturalBench-Easy.csv"
ASSET_FILENAME = "CulturalBench-Easy.csv"
CSV_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{ASSET_RELPATH}"
CSV_SHA256 = "dd0ad3aada4de6f90891ac59ed6a9352a47fdb24c51ea8a96e8b7400ba2cb423"

EXPECTED_TOTAL_ROWS = 1227
VALID_ANSWERS = frozenset({"A", "B", "C", "D"})


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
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


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Forbid HTTPS -> non-HTTPS redirects and strip Authorization when crossing hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme {new_p.scheme!r}")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and new_p.netloc.lower() != old_p.netloc.lower():
            next_req.remove_header("Authorization")
        return next_req


def _find_cached_csv(raw_dir: Path) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / ASSET_FILENAME,
        repo_root / "data" / "benchmarks" / "_assets" / CSV_SHA256,
        repo_root / "data" / "benchmarks" / "culturalbench-upstream" / "raw" / ASSET_FILENAME,
    ]
    data_dir_env = os.environ.get("DYNBENCH_DATA_DIR")
    if data_dir_env:
        candidates.append(Path(data_dir_env).expanduser() / "_assets" / CSV_SHA256)
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == CSV_SHA256:
            return cand
    return None


def _download_csv(raw_dir: Path, *, proxy: str | None = None, hf_token: str | None = None) -> Path:
    cached = _find_cached_csv(raw_dir)
    if cached is not None:
        return cached

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}),
        _NoDowngradeRedirect(),
    )
    headers = {"User-Agent": "DynBench/1.0"}
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / ASSET_FILENAME
    fd, tmp_name = tempfile.mkstemp(prefix=f".{ASSET_FILENAME}.", suffix=".tmp", dir=str(raw_dir))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        digest = hashlib.sha256()
        req = urllib.request.Request(CSV_URL, headers=headers)
        with opener.open(req, timeout=300) as resp, tmp.open("wb") as handle:
            while chunk := resp.read(1 << 20):
                digest.update(chunk)
                handle.write(chunk)
        actual = digest.hexdigest()
        if actual != CSV_SHA256:
            raise RuntimeError(
                f"upstream {ASSET_FILENAME} sha256 mismatch: expected {CSV_SHA256}, got {actual}"
            )
        os.replace(tmp, target)
        return target
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def build_rows(
    csv_path: Path,
    *,
    benchmark_id: str = "culturalbench-upstream",
    limit: int | None = None,
) -> list[dict]:
    """Read pinned CulturalBench-Easy.csv and build all 1,227 DynBench composed MCQ tasks."""
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        raw_rows = list(csv.DictReader(fh))

    total = len(raw_rows)
    if limit is None and total != EXPECTED_TOTAL_ROWS:
        raise ValueError(f"expected {EXPECTED_TOTAL_ROWS} CulturalBench-Easy rows, got {total}")

    rows: list[dict] = []
    seen_qids: set[int] = set()
    for idx, rec in enumerate(raw_rows):
        data_idx = int(str(rec["data_idx"]).strip())
        question_idx = int(str(rec["question_idx"]).strip())
        if question_idx in seen_qids:
            raise ValueError(f"row {idx}: duplicate question_idx {question_idx}")
        seen_qids.add(question_idx)

        question = str(rec["prompt_question"]).strip()
        if not question:
            raise ValueError(f"row {idx} (question_idx={question_idx}): empty prompt_question")

        opt_a = str(rec["prompt_option_a"]).strip()
        opt_b = str(rec["prompt_option_b"]).strip()
        opt_c = str(rec["prompt_option_c"]).strip()
        opt_d = str(rec["prompt_option_d"]).strip()
        if not (opt_a and opt_b and opt_c and opt_d):
            raise ValueError(f"row {idx} (question_idx={question_idx}): empty option text")

        country = str(rec["country"]).strip()
        if not country:
            raise ValueError(f"row {idx} (question_idx={question_idx}): empty country")

        answer = str(rec["answer"]).strip().upper()
        if answer not in VALID_ANSWERS:
            raise ValueError(
                f"row {idx} (question_idx={question_idx}): unexpected answer {answer!r}; "
                f"expected one of {sorted(VALID_ANSWERS)}"
            )

        rows.append(
            {
                "task_id": f"culturalbench:{question_idx}",
                "benchmark_id": benchmark_id,
                "source_revision": HF_REVISION,
                "payload": {
                    "row": idx,
                    "data_idx": data_idx,
                    "question_idx": question_idx,
                    "country": country,
                    "question": question,
                    "option_a": opt_a,
                    "option_b": opt_b,
                    "option_c": opt_c,
                    "option_d": opt_d,
                    "question_sha256": _sha256_text(question),
                },
                "reference": {
                    "answer": answer,
                },
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            break

    return rows


def render_jsonl(rows: list[dict]) -> str:
    # ensure_ascii=True escapes U+2028/U+2029 so str.splitlines() in JSONL loaders never splits a row.
    return "".join(json.dumps(r, ensure_ascii=True) + "\n" for r in rows)


def materialize(
    csv_path: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "culturalbench-upstream",
    limit: int | None = None,
) -> dict:
    rows = build_rows(csv_path, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream CulturalBench tasks found in {csv_path}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic_bytes(target, text.encode("utf-8"))
    countries = sorted({r["payload"]["country"] for r in rows})
    return {
        "rows": len(rows),
        "countries": len(countries),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize culturalbench-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="culturalbench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    hf_token = (env.get("HF_TOKEN") or "").strip() or None

    csv_path = _download_csv(args.raw_dir, proxy=proxy, hf_token=hf_token)
    summary = materialize(csv_path, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
