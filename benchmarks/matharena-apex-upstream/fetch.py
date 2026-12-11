"""On-demand upstream fetcher for matharena-apex-upstream (MathArena APEX 2025 & Shortlist, 59 tasks, CC-BY-NC-SA-4.0).

Invoked by ``dynbench data pull --select matharena-apex-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/matharena-apex-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id matharena-apex-upstream [--limit N]

Downloads both pinned official Hugging Face parquet files directly from upstream:

1. ``MathArena/apex_2025`` @ ``ac8a641db12cc87be39e61ea89f2e04c80c5f2e7`` (12 tasks)
2. ``MathArena/apex-shortlist`` @ ``f3efdf224ef665f129ddaae37699f6098c65781b`` (47 tasks)

Verifies exact SHA-256 digests for both upstream files and materializes all 59 olympiad math
problems into gitignored ``data/benchmarks/matharena-apex-upstream/tasks.jsonl`` so that zero
CC-BY-NC-SA-4.0 question or answer text is ever committed to git.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DatasetSpec:
    subset: str
    id_prefix: str
    repo: str
    revision: str
    filename: str
    cache_name: str
    sha256: str
    expected_rows: int

    @property
    def url(self) -> str:
        return f"https://huggingface.co/datasets/{self.repo}/resolve/{self.revision}/{self.filename}"


DATASETS: tuple[DatasetSpec, ...] = (
    DatasetSpec(
        subset="apex_2025",
        id_prefix="2025",
        repo="MathArena/apex_2025",
        revision="ac8a641db12cc87be39e61ea89f2e04c80c5f2e7",
        filename="data/train-00000-of-00001.parquet",
        cache_name="apex_2025__train-00000-of-00001.parquet",
        sha256="b46a412cddecdb3a3b8de44f912ecbf182fdf9014b1ac0afc53d2cc663031157",
        expected_rows=12,
    ),
    DatasetSpec(
        subset="apex_shortlist",
        id_prefix="shortlist",
        repo="MathArena/apex-shortlist",
        revision="f3efdf224ef665f129ddaae37699f6098c65781b",
        filename="data/train-00000-of-00001.parquet",
        cache_name="apex-shortlist__train-00000-of-00001.parquet",
        sha256="12f2300323d4d0cbd51b4c7528ae45b626e1681b0103c3df94d5488324c44acc",
        expected_rows=47,
    ),
)

PRIMARY_REVISION = "f3efdf224ef665f129ddaae37699f6098c65781b"
EXPECTED_TOTAL_ROWS = sum(ds.expected_rows for ds in DATASETS)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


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


def _download_dataset(spec: DatasetSpec, raw_dir: Path, *, proxy: str | None = None) -> Path:
    raw_dir.mkdir(parents=True, exist_ok=True)
    cached = raw_dir / spec.cache_name
    if cached.is_file() and _sha256_file(cached) == spec.sha256:
        return cached

    # Reuse DynBench's content-addressed asset cache if already downloaded.
    candidates = [raw_dir.parent.parent / "_assets" / spec.sha256]
    data_env = os.environ.get("DYNBENCH_DATA_DIR")
    if data_env:
        candidates.append(Path(data_env) / "_assets" / spec.sha256)
    for asset_path in candidates:
        if asset_path.is_file() and _sha256_file(asset_path) == spec.sha256:
            return asset_path

    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    eff_proxy = (
        proxy
        or os.environ.get("DYNBENCH_DATA_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
    )
    if eff_proxy:
        handlers.append(urllib.request.ProxyHandler({"http": eff_proxy, "https": eff_proxy}))
    opener = urllib.request.build_opener(*handlers)

    headers = {"User-Agent": "dynbench-matharena-apex-fetch/1.0"}
    hf_token = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    if hf_token and urllib.parse.urlparse(spec.url).netloc.lower() == "huggingface.co":
        headers["Authorization"] = f"Bearer {hf_token}"

    last_err: Exception | None = None
    for attempt in range(3):
        fd, tmp_name = tempfile.mkstemp(prefix=f".{spec.subset}-", suffix=".tmp", dir=str(raw_dir))
        tmp = Path(tmp_name)
        try:
            req = urllib.request.Request(spec.url, headers=headers)
            digest = hashlib.sha256()
            with opener.open(req, timeout=120) as resp, os.fdopen(fd, "wb") as out:
                while chunk := resp.read(1 << 20):
                    digest.update(chunk)
                    out.write(chunk)
            got = digest.hexdigest()
            if got != spec.sha256:
                raise RuntimeError(
                    f"upstream {spec.repo}/{spec.filename} sha256 mismatch: "
                    f"expected {spec.sha256}, got {got}"
                )
            os.replace(tmp, cached)
            return cached
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    raise RuntimeError(f"failed to download {spec.url} after 3 attempts: {last_err}") from last_err


def _read_parquet_rows(path: Path) -> list[dict]:
    import pyarrow.parquet as pq

    return pq.read_table(path).to_pylist()


def build_rows_from_tables(
    tables: list[tuple[DatasetSpec, list[dict]]],
    *,
    benchmark_id: str = "matharena-apex-upstream",
    limit: int | None = None,
    strict_counts: bool = True,
) -> list[dict]:
    """Convert pinned MathArena APEX parquet tables into deterministic DynBench task rows."""
    records: list[dict] = []
    seen_task_ids: set[str] = set()
    seen_problems: set[str] = set()

    for spec, raw_rows in tables:
        if strict_counts and len(raw_rows) != spec.expected_rows:
            raise RuntimeError(
                f"{spec.repo}: expected {spec.expected_rows} rows, got {len(raw_rows)}"
            )

        ordered = sorted(raw_rows, key=lambda r: int(r["problem_idx"]))
        seen_indices: set[int] = set()
        for row in ordered:
            raw_idx = row.get("problem_idx")
            if isinstance(raw_idx, bool) or not isinstance(raw_idx, int) or raw_idx <= 0:
                raise RuntimeError(f"{spec.repo}: invalid problem_idx={raw_idx!r}")
            if raw_idx in seen_indices:
                raise RuntimeError(f"{spec.repo}: duplicate problem_idx={raw_idx!r}")
            seen_indices.add(raw_idx)

            problem = row.get("problem")
            answer = row.get("answer")
            source = row.get("source")
            if not isinstance(problem, str) or not problem.strip():
                raise RuntimeError(f"{spec.repo} #{raw_idx}: empty or non-string problem")
            if not isinstance(answer, str) or not answer.strip():
                raise RuntimeError(f"{spec.repo} #{raw_idx}: empty or non-string answer")
            if not isinstance(source, str) or not source.strip():
                raise RuntimeError(f"{spec.repo} #{raw_idx}: empty or non-string source")

            norm_problem = problem.strip()
            if norm_problem in seen_problems:
                raise RuntimeError(f"{spec.repo} #{raw_idx}: duplicate problem across subsets")
            seen_problems.add(norm_problem)

            task_id = f"matharena-apex:{spec.id_prefix}-{raw_idx}"
            if task_id in seen_task_ids:
                raise RuntimeError(f"duplicate task_id={task_id!r}")
            seen_task_ids.add(task_id)

            answer_clean = answer.strip()
            records.append(
                {
                    "task_id": task_id,
                    "benchmark_id": benchmark_id,
                    "source_revision": PRIMARY_REVISION,
                    "payload": {
                        "subset": spec.subset,
                        "problem_idx": raw_idx,
                        "question": problem,
                        "question_sha256": _sha256_text(problem),
                    },
                    "reference": {
                        "answer": answer_clean,
                        "answer_sha256": _sha256_text(answer_clean),
                        "source": source.strip(),
                        "dataset_repo": spec.repo,
                        "dataset_revision": spec.revision,
                    },
                }
            )
            if limit is not None and limit > 0 and len(records) >= limit:
                return records

    if strict_counts and limit is None and len(records) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(
            f"expected {EXPECTED_TOTAL_ROWS} total MathArena APEX tasks, got {len(records)}"
        )
    return records


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in rows)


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


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "matharena-apex-upstream",
    limit: int | None = None,
    proxy: str | None = None,
) -> dict:
    tables: list[tuple[DatasetSpec, list[dict]]] = []
    for spec in DATASETS:
        parquet_path = _download_dataset(spec, raw_dir, proxy=proxy)
        tables.append((spec, _read_parquet_rows(parquet_path)))

    rows = build_rows_from_tables(tables, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError("no upstream MathArena APEX tasks materialized")
    text = render_jsonl(rows)
    out_path = out_dir / "tasks.jsonl"
    _write_atomic(out_path, text)
    return {
        "benchmark_id": benchmark_id,
        "tasks": len(rows),
        "tasks_path": str(out_path),
        "tasks_sha256": _sha256_text(text),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True, help="output directory for tasks.jsonl")
    parser.add_argument("--raw-dir", type=Path, required=True, help="cache directory for raw parquet assets")
    parser.add_argument("--benchmark-id", default="matharena-apex-upstream")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args(argv)
    result = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        limit=args.limit,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
