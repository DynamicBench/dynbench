"""On-demand upstream fetcher for vsi-bench-upstream (NYU VisionX VSI-Bench, Apache-2.0, 5,130 tasks).

Invoked by ``dynbench data pull --select vsi-bench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/vsi-bench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id vsi-bench-upstream [--limit N]

Downloads the pinned ``test_debiased.parquet`` (2,362 rows, ``pruned=False``) and
``test_pruned.parquet`` (2,768 rows, ``pruned=True``) from
``hf://datasets/nyu-visionx/VSI-Bench@3a6a1cf9ac54c403509b15260897cc6ddc41b408``, verifies their
exact SHA-256 digests, and materializes all 5,130 official tasks (2,490 MCA + 2,640 NA across
512 videos from ``scannet``, ``arkitscenes``, and ``scannetpp``) into gitignored ``<out>/tasks.jsonl``.
Video archives are NOT downloaded during ``data pull``; each task declares a SHA-256-pinned
per-task ``payload._assets.video`` archive member pointer fetched lazily when that task runs.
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
from typing import Any

REPO_ID = "nyu-visionx/VSI-Bench"
REVISION = "3a6a1cf9ac54c403509b15260897cc6ddc41b408"

PARQUETS = {
    "test_debiased.parquet": {
        "url": f"https://huggingface.co/datasets/{REPO_ID}/resolve/{REVISION}/test_debiased.parquet",
        "sha256": "dd4fcb087f724652f9f178af4ff6ebf2be1eb11bf7ffba51ce2b8396329ee9e1",
        "expected_rows": 2362,
    },
    "test_pruned.parquet": {
        "url": f"https://huggingface.co/datasets/{REPO_ID}/resolve/{REVISION}/test_pruned.parquet",
        "sha256": "b029b219535db754c49b967a1739eb878078796eae3bc8b1252ea9d55cd7f5cc",
        "expected_rows": 2768,
    },
}

VIDEO_ARCHIVES = {
    "scannetpp": {
        "source": f"hf://datasets/{REPO_ID}@{REVISION}/scannetpp.zip",
        "sha256": "164b2314107e070c7d8a652897404904adf36a8868c2293be04382727d9a19be",
    },
    "arkitscenes": {
        "source": f"hf://datasets/{REPO_ID}@{REVISION}/arkitscenes.zip",
        "sha256": "005232fa20ccfa287255ca96c4d0c0c0863c24bdc1a40a89165b75f509bf4907",
    },
    "scannet": {
        "source": f"hf://datasets/{REPO_ID}@{REVISION}/scannet.zip",
        "sha256": "787b0c061bde5c1f5e076012c1239340fdb1330787c644977c7cad5cdbe1d548",
    },
}

MCA_QUESTION_TYPES = frozenset({
    "object_rel_direction_easy",
    "object_rel_direction_medium",
    "object_rel_direction_hard",
    "object_rel_distance",
    "route_planning",
    "obj_appearance_order",
})
NA_QUESTION_TYPES = frozenset({
    "object_abs_distance",
    "object_counting",
    "object_size_estimation",
    "room_size_estimation",
})

PRE_PROMPT = "These are frames of a video."
MCA_POST_PROMPT = "Answer with the option's letter from the given choices directly."
NA_POST_PROMPT = "Do not response anything other than a single number!"

EXPECTED_TOTAL_ROWS = 5130
_SAFE_SCENE_RE = re.compile(r"^[A-Za-z0-9_.-]+\Z")


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Strip Authorization on cross-host redirects and block HTTPS downgrades."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme {new_p.scheme!r}")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and (new_p.netloc or "").lower() != (old_p.netloc or "").lower():
            next_req.remove_header("Authorization")
            next_req.remove_header("authorization")
        return next_req


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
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


def _find_cached(raw_dir: Path, filename: str, expected_sha256: str, benchmark_id: str, env: dict[str, str]) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / filename,
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / filename,
        repo_root / "data" / "benchmarks" / "_assets" / expected_sha256,
        repo_root / ".local" / "state" / "assets" / expected_sha256,
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([
            base / benchmark_id / "raw" / filename,
            base / "_assets" / expected_sha256,
        ])
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == expected_sha256:
            return cand
    return None


def _ensure_parquet(raw_dir: Path, filename: str, *, benchmark_id: str, env: dict[str, str], proxy: str | None) -> Path:
    spec = PARQUETS[filename]
    cached = _find_cached(raw_dir, filename, spec["sha256"], benchmark_id, env)
    if cached is not None:
        return cached

    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(spec["url"], headers={"User-Agent": "DynBench/1.0"})

    raw: bytes | None = None
    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            with opener.open(req, timeout=60) as resp:
                raw = resp.read()
            break
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as err:
            last_err = err
            if attempt < 3:
                time.sleep(attempt)
    if raw is None:
        raise RuntimeError(f"failed to fetch {filename} after 3 attempts: {last_err}") from last_err

    digest = _sha256_bytes(raw)
    if digest != spec["sha256"]:
        raise RuntimeError(f"SHA-256 mismatch for {filename}: expected {spec['sha256']}, got {digest}")

    dest = raw_dir / filename
    _write_bytes_atomic(dest, raw)
    return dest


def _format_official_prompt(question: str, question_type: str, options: list[str] | None) -> str:
    """Exact prompt layout from ``vision-x-nyu/thinking-in-space`` ``vsibench_doc_to_text``."""
    if question_type in MCA_QUESTION_TYPES:
        opts = "Options:\n" + "\n".join(str(o).strip() for o in (options or []))
        return "\n".join([PRE_PROMPT, question, opts, MCA_POST_PROMPT])
    if question_type in NA_QUESTION_TYPES:
        return f"{PRE_PROMPT}\n{question}\n{NA_POST_PROMPT}"
    raise ValueError(f"unknown VSI-Bench question_type: {question_type!r}")


def _build_controls(answer_type: str, gold: str, valid_letters: list[str] | None) -> list[dict[str, Any]]:
    if answer_type == "mcq":
        letters = valid_letters or ["A", "B", "C", "D"]
        wrong = next((l for l in letters if l != gold), "B" if gold != "B" else "C")
        return [
            {"name": "gold_answer", "answer": gold, "expected": True},
            {"name": "wrong_answer", "answer": wrong, "expected": False},
            {"name": "hedged", "answer": f"{gold} or {wrong}", "expected": False},
        ]
    target = float(gold)
    # 20% error -> passes 6/10 thresholds (MRA = 0.6 >= 0.5)
    near_pass = f"{target * 1.20:.4f}".rstrip("0").rstrip(".")
    # 3x + 10 -> > 200% relative error (MRA = 0.0 < 0.5)
    far_wrong = f"{target * 3.0 + 10.0:.4f}".rstrip("0").rstrip(".")
    return [
        {"name": "gold_answer", "answer": gold, "expected": True},
        {"name": "within_mra_pass", "answer": near_pass, "expected": True},
        {"name": "wrong_answer", "answer": far_wrong, "expected": False},
        {"name": "hedged", "answer": f"{gold} or {far_wrong}", "expected": False},
    ]


def build_rows(parquet_paths: list[Path], *, limit: int | None = None) -> list[dict[str, Any]]:
    import pyarrow.parquet as pq

    raw_rows: list[dict[str, Any]] = []
    for path in parquet_paths:
        raw_rows.extend(pq.read_table(path).to_pylist())

    if len(raw_rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} rows across VSI-Bench parquets, got {len(raw_rows)}")

    # Deterministic ordering by official integer question id
    raw_rows.sort(key=lambda r: int(r["id"]))

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for rec in raw_rows:
        qid = int(rec["id"])
        dataset = str(rec["dataset"]).strip()
        scene_name = str(rec["scene_name"]).strip()
        qtype = str(rec["question_type"]).strip()
        question = str(rec["question"]).strip()
        gold = str(rec["ground_truth"]).strip()
        pruned = bool(rec["pruned"])
        options_raw = rec.get("options")
        options = [str(o).strip() for o in options_raw] if options_raw else None

        if dataset not in VIDEO_ARCHIVES:
            raise ValueError(f"id={qid}: unknown VSI-Bench dataset {dataset!r}")
        if not _SAFE_SCENE_RE.fullmatch(scene_name):
            raise ValueError(f"id={qid}: unsafe scene_name {scene_name!r}")

        task_id = f"vsi-bench:{qid}"
        if task_id in seen_ids:
            raise RuntimeError(f"duplicate task_id {task_id!r}")
        seen_ids.add(task_id)

        if qtype in MCA_QUESTION_TYPES:
            if not options:
                raise ValueError(f"id={qid}: MCA row missing options")
            answer_type = "mcq"
            gold_norm = gold.upper()
            valid_letters = [o.split(".", 1)[0].strip().upper() for o in options if "." in o] or ["A", "B", "C", "D"]
            if gold_norm not in valid_letters:
                raise ValueError(f"id={qid}: MCQ gold {gold_norm!r} not in {valid_letters}")
        elif qtype in NA_QUESTION_TYPES:
            answer_type = "na"
            float(gold)  # verify parseable float
            gold_norm = gold
            valid_letters = None
        else:
            raise ValueError(f"id={qid}: unknown question_type {qtype!r}")

        prompt = _format_official_prompt(question, qtype, options)
        archive = VIDEO_ARCHIVES[dataset]
        member = f"{dataset}/{scene_name}.mp4"

        payload: dict[str, Any] = {
            "id": qid,
            "dataset": dataset,
            "scene_name": scene_name,
            "question_type": qtype,
            "answer_type": answer_type,
            "pruned": pruned,
            "question": question,
            "prompt": prompt,
            "video_asset": "video",
            "_assets": {
                "video": {
                    "source": archive["source"],
                    "sha256": archive["sha256"],
                    "member": member,
                }
            },
        }
        if options is not None:
            payload["options"] = options

        reference: dict[str, Any] = {
            "answer": gold_norm,
            "answer_type": answer_type,
            "controls": _build_controls(answer_type, gold_norm, valid_letters),
        }
        if valid_letters is not None:
            reference["valid_letters"] = valid_letters

        rows.append({
            "task_id": task_id,
            "payload": payload,
            "reference": reference,
        })

    if limit is not None:
        rows = rows[:limit]
    return rows


def render_jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in rows)


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "vsi-bench-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    paths = [
        _ensure_parquet(raw_dir, name, benchmark_id=benchmark_id, env=env, proxy=proxy)
        for name in ("test_debiased.parquet", "test_pruned.parquet")
    ]
    rows = build_rows(paths, limit=limit)
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_bytes_atomic(target, text.encode("utf-8"))

    by_answer_type: dict[str, int] = {}
    by_dataset: dict[str, int] = {}
    debiased = 0
    for r in rows:
        p = r["payload"]
        by_answer_type[p["answer_type"]] = by_answer_type.get(p["answer_type"], 0) + 1
        by_dataset[p["dataset"]] = by_dataset.get(p["dataset"], 0) + 1
        if not p["pruned"]:
            debiased += 1

    return {
        "rows": len(rows),
        "debiased_rows": debiased,
        "by_answer_type": by_answer_type,
        "by_dataset": by_dataset,
        "tasks_path": str(target),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize vsi-bench-upstream full 5,130-task tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="vsi-bench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    summary = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        env=env,
        proxy=proxy,
        limit=args.limit,
    )
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
