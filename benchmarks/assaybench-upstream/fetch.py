"""On-demand upstream fetcher for assaybench-upstream (Genentech AssayBench, MIT).

Invoked by ``dynbench data pull --select assaybench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/assaybench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id assaybench-upstream [--limit N]

Downloads the two pinned Hugging Face Parquet files from ``hf://datasets/Genentech/assaybench``
at commit ``fa2ed4195d2eea1e5ed570d1a67c21e47650962d`` (``biogrid/train-00000-of-00001.parquet``
and ``LaTest/train-00000-of-00001.parquet``), verifies both SHA-256 digests, renders the official
``biogrid_ranking_prompt`` from ``Genentech/AssayBench@552008a7f3c52c560c60dbdadd2dc0d2f8e928dc``,
and materializes all 1,919 gradable CRISPR screen gene-ranking tasks (334 temporal test + 18 novel
LaTest + 218 temporal validation + 1,349 temporal train; 1 degenerate zero-hit screen
``LaTest/car_t_cd69_pos`` dropped) into gitignored ``data/benchmarks/assaybench-upstream/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

HF_REPO = "Genentech/assaybench"
HF_REVISION = "fa2ed4195d2eea1e5ed570d1a67c21e47650962d"

EVAL_REPO = "https://github.com/Genentech/AssayBench"
EVAL_REPO_COMMIT = "552008a7f3c52c560c60dbdadd2dc0d2f8e928dc"

FILES = (
    {
        "config": "biogrid",
        "relpath": "biogrid/train-00000-of-00001.parquet",
        "filename": "biogrid_train-00000-of-00001.parquet",
        "sha256": "fce157f3a436625df9ba51e2cf95fa15357465341aa6feee9d40a14b5bd3cb7a",
        "max_bytes": 1_200_000_000,
    },
    {
        "config": "LaTest",
        "relpath": "LaTest/train-00000-of-00001.parquet",
        "filename": "LaTest_train-00000-of-00001.parquet",
        "sha256": "f33f970b83bb5caf91736e03949c30d96d46111367010026a24d7b3e62c13860",
        "max_bytes": 20_000_000,
    },
)

# Official biogrid_ranking_prompt from Genentech/AssayBench@552008a7f3c52c560c60dbdadd2dc0d2f8e928dc
# (src/assaybench/data/prompts/objective_prompts.yaml)
BIOGRID_RANKING_PROMPT = """## Goal

You are tasked with ranking genes from a genetic perturbation screen. Based on the experimental context and hit criteria provided below, provide a list of 100 genes that are hits in this screen, ranked from strongest to weakest according to the criteria defined below.

## Experimental Context

This screen was performed in {cell_line} cells, a {cell_type}. Researchers used a {library_type} library ({library_methodology}) to systematically perturb gene function. The experiment followed a {experimental_setup} design and was conducted over {duration}{condition_clause}.

## Screen Objective

The primary objective of this screen was to identify a set of hit genes, each of which {phenotype}.

## Hit Definition

A gene is classified as a "hit" if its {library_methodology} significantly {phenotype}. The statistical criterion for significance is: {significance_criteria}.

## Ranking Criteria

Genes with {ranking_rationale} are ranked most highly.

## Additional Context
Screen notes: {notes}

## Required Output Format

Provide your response as an ordered list of exactly 100 HGNC gene symbols, using the ranking criteria above.
That is, top genes should have {ranking_rationale}.

Format:
GENE1, GENE2, GENE3, ..., GENE100"""

READ_COLUMNS = [
    "dataset_name",
    "relevance_genes",
    "relevance_scores",
    "cell_line",
    "cell_type",
    "library_type",
    "library_methodology",
    "experimental_setup",
    "duration",
    "condition_clause",
    "phenotype",
    "significance_criteria",
    "ranking_rationale",
    "notes",
    "screen_type",
    "screen_category",
    "cleaned_phenotype",
    "yearfold0",
]

SPLIT_ORDER = ("test", "novel", "validation", "train")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _write_atomic_text(target: Path, text: str) -> None:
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


def _find_cached_file(raw_dir: Path, filename: str, expected_sha: str) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / filename,
        repo_root / "data" / "benchmarks" / "assaybench-upstream" / "raw" / filename,
        repo_root / "data" / "benchmarks" / "_assets" / expected_sha,
    ]
    data_dir_env = os.environ.get("DYNBENCH_DATA_DIR")
    if data_dir_env:
        base = Path(data_dir_env).expanduser()
        candidates.append(base / "assaybench-upstream" / "raw" / filename)
        candidates.append(base / "_assets" / expected_sha)
    for cand in candidates:
        if cand.is_file() and not cand.is_symlink() and _sha256_file(cand) == expected_sha:
            return cand
    return None


def _ensure_parquet(
    spec: dict,
    raw_dir: Path,
    *,
    proxy: str | None = None,
    hf_token: str | None = None,
) -> Path:
    filename = spec["filename"]
    expected_sha = spec["sha256"]
    cached = _find_cached_file(raw_dir, filename, expected_sha)
    if cached is not None:
        return cached

    url = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{spec['relpath']}"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}),
        _NoDowngradeRedirect(),
    )
    headers = {"User-Agent": "DynBench/1.0"}
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / filename
    fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(raw_dir))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        digest = hashlib.sha256()
        total = 0
        max_bytes = int(spec["max_bytes"])
        req = urllib.request.Request(url, headers=headers)
        with opener.open(req, timeout=600) as resp, tmp.open("wb") as handle:
            while chunk := resp.read(1 << 20):
                total += len(chunk)
                if total > max_bytes:
                    raise RuntimeError(f"{filename} exceeded max_bytes ({max_bytes})")
                digest.update(chunk)
                handle.write(chunk)
        actual = digest.hexdigest()
        if actual != expected_sha:
            raise RuntimeError(
                f"upstream {spec['relpath']} sha256 mismatch: expected {expected_sha}, got {actual}"
            )
        os.replace(tmp, target)
        return target
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _row_to_task(row: dict, *, config: str, benchmark_id: str) -> dict | None:
    genes = row["relevance_genes"]
    scores = row["relevance_scores"]
    if len(genes) != len(scores) or not genes:
        return None

    pos_pairs = [
        (str(g).strip(), round(float(s), 6))
        for g, s in zip(genes, scores)
        if s is not None and float(s) > 0.0 and str(g).strip()
    ]
    if not pos_pairs:
        # Degenerate zero-hit screen (e.g. LaTest/car_t_cd69_pos) has IDCG == 0 and cannot be graded.
        return None

    pos_pairs.sort(key=lambda kv: (-kv[1], kv[0]))
    answer_map = {gene: score for gene, score in pos_pairs}
    neg_count = sum(1 for s in scores if s is not None and float(s) < 0.0)
    mean_rel = round(sum(float(s) for s in scores if s is not None) / len(scores), 6)

    dname = str(row["dataset_name"]).strip()
    split = "novel" if config == "LaTest" else str(row.get("yearfold0") or "train").strip()
    prefix = "latest" if config == "LaTest" else "biogrid"

    prompt = BIOGRID_RANKING_PROMPT.format(
        cell_line=row["cell_line"],
        cell_type=row["cell_type"],
        library_type=row["library_type"],
        library_methodology=row["library_methodology"],
        experimental_setup=row["experimental_setup"],
        duration=row["duration"],
        condition_clause=row["condition_clause"],
        phenotype=row["phenotype"],
        significance_criteria=row["significance_criteria"],
        ranking_rationale=row["ranking_rationale"],
        notes=row["notes"],
    )

    return {
        "task_id": f"assaybench:{prefix}:{dname}",
        "benchmark_id": benchmark_id,
        "source_revision": HF_REVISION,
        "payload": {
            "question": prompt,
            "dataset_name": dname,
            "config": config,
            "split": split,
            "cell_line": str(row["cell_line"]),
            "cell_type": str(row["cell_type"]),
            "screen_type": str(row["screen_type"]),
            "library_type": str(row["library_type"]),
            "library_methodology": str(row["library_methodology"]),
            "screen_category": str(row["screen_category"]),
            "cleaned_phenotype": str(row["cleaned_phenotype"]),
            "num_genes": len(genes),
        },
        "reference": {
            "answer": answer_map,
            "num_positive_hits": len(answer_map),
            "num_negative_hits": neg_count,
            "mean_relevance_score": mean_rel,
        },
    }


def build_rows(
    parquet_paths: dict[str, Path],
    *,
    benchmark_id: str = "assaybench-upstream",
    limit: int | None = None,
) -> tuple[list[dict], list[str]]:
    import pyarrow.parquet as pq

    buckets: dict[str, list[dict]] = {s: [] for s in SPLIT_ORDER}
    dropped: list[str] = []

    for spec in FILES:
        config = spec["config"]
        path = parquet_paths[config]
        pf = pq.ParquetFile(path)
        schema_names = set(pf.schema_arrow.names)
        cols = [c for c in READ_COLUMNS if c in schema_names]
        for rg in range(pf.num_row_groups):
            tbl = pf.read_row_group(rg, columns=cols)
            for i in range(tbl.num_rows):
                row = {c: tbl[c][i].as_py() for c in cols}
                task = _row_to_task(row, config=config, benchmark_id=benchmark_id)
                if task is None:
                    dropped.append(f"{config}/{row['dataset_name']}")
                    continue
                split = task["payload"]["split"]
                buckets.setdefault(split, []).append(task)

    ordered: list[dict] = []
    for split in SPLIT_ORDER:
        ordered.extend(buckets.get(split, []))
    for split, items in buckets.items():
        if split not in SPLIT_ORDER:
            ordered.extend(items)

    if limit is not None and limit > 0:
        ordered = ordered[:limit]
    return ordered, dropped


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "assaybench-upstream",
    limit: int | None = None,
    proxy: str | None = None,
    hf_token: str | None = None,
) -> dict:
    parquet_paths = {
        spec["config"]: _ensure_parquet(spec, raw_dir, proxy=proxy, hf_token=hf_token)
        for spec in FILES
    }
    rows, dropped = build_rows(parquet_paths, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError("no gradable AssayBench tasks materialized")
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic_text(target, text)
    return {
        "rows": len(rows),
        "dropped": len(dropped),
        "dropped_ids": dropped,
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize assaybench-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="assaybench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    proxy = args.proxy or os.environ.get("DYNBENCH_DATA_PROXY") or os.environ.get("HTTPS_PROXY")
    hf_token = os.environ.get("HF_TOKEN")
    summary = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        limit=args.limit,
        proxy=proxy,
        hf_token=hf_token,
    )
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
