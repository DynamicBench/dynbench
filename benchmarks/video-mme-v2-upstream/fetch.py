"""On-demand upstream fetcher for video-mme-v2-upstream (Video-MME-v2, MIT, 3,200 tasks).

Invoked by ``dynbench data pull --select video-mme-v2-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/video-mme-v2-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id video-mme-v2-upstream [--limit N]

Downloads the pinned ``test.parquet`` (3,200 rows across 800 videos) from
``hf://datasets/MME-Benchmarks/Video-MME-v2@6e4bebb03202e1ddbf3d37703e560e51c5aa2d64``,
verifies its exact SHA-256 digest, and materializes all 3,200 official 8-choice MCQ tasks into
gitignored ``<out>/tasks.jsonl``. Video archives (``videos/001.zip``..``videos/040.zip``) are NOT
downloaded during ``data pull``; each task declares a SHA-256-pinned per-task
``payload._assets.video`` archive member pointer fetched lazily when that task runs.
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

REPO_ID = "MME-Benchmarks/Video-MME-v2"
REVISION = "6e4bebb03202e1ddbf3d37703e560e51c5aa2d64"

PARQUET_SPEC = {
    "filename": "test.parquet",
    "url": f"https://huggingface.co/datasets/{REPO_ID}/resolve/{REVISION}/test.parquet",
    "sha256": "8dc7f8c8830aa49dd08a82592f8276899472a145155dde3bea5dd6914a65a9b4",
    "expected_rows": 3200,
}

# Exact Git LFS SHA-256 pins for all 40 official video zip archives (20 MP4s each: 001.mp4..800.mp4).
VIDEO_ZIP_SHA256: dict[str, str] = {
    "001.zip": "565b0da5f86471f08014896f93ad9359a903c89a034f07795a4b537f3722fa47",
    "002.zip": "8a85ed485ccc8f68dc9dd01d245ce02facc9edc12ccfbb64353feebbeb597b5c",
    "003.zip": "c1a5f64cadacf381690bbfb41d1a6077ea2b0ec0ba1fdb2461bb77b87948b848",
    "004.zip": "337c8b128c8c98f6b51a607776f0e874ee4d000d428d879d22a388192ccf2024",
    "005.zip": "63e36da6040488769dc98e8b6b1d3f068c637af47534933445089228e7ac682c",
    "006.zip": "04a7b4eaa9c48f7f4e8c5ff3f1467dce64cbbcd476e0ac8844f6bfe1bbcc2667",
    "007.zip": "21c18f33e3b686122b77c048b0bbd1d58010151dfb48bfd94deb5927205e388c",
    "008.zip": "32c73d751c2fa4cd0a9c07ff0a06a47da24e3e42ee3bc620b328aa8437f556bf",
    "009.zip": "496821caec3a4ad5fcec07aa68b0f3a8cde6672912105045fb81a673c8caf9c3",
    "010.zip": "32c26ea48142a3a86d849c2686bce0ee4c3698a1a6901e1497b3beda0c631d6e",
    "011.zip": "a880bfd2adacfb821b0fec54a6ab1f0ed3d14a7fe0655c3741a04bb6bf3c54da",
    "012.zip": "ecf007a2830d7f85f2b62808836cd65e38688a787cbce40f6fd61da868ebfb7d",
    "013.zip": "290302a877f727dd25f8efb46a9001e766710d9b6fde69de77174d4af2f8da6a",
    "014.zip": "23710549019c8d1c8c01c286299268b2d2c71466ebb5caf27225a9d68099588b",
    "015.zip": "3ec693b082392a3bb6f9707dbd51641d1eda3985506c1df6a71101f8ce42368d",
    "016.zip": "aef9a4a849eef011529b9a2bfc2e0efe26f89a9a8186f67378bcc47d7b1588b0",
    "017.zip": "3705ef4397a0dcd7126d75094160414848f5783b00c6df3d14faf81e5919f807",
    "018.zip": "2dfd4a3159dc037d2b751feecec00d94f2237a928d16e39b0cb4ee8c6d4904d5",
    "019.zip": "282047e1615414dba14424e59b32897891e23d453204a381fbfc1a291d28521c",
    "020.zip": "c3d8ad72bfe4ce35255b765a464c8bf21621ed411f30b99498bb10a642f6146f",
    "021.zip": "d8814f9e381b3e4bbe10aaee857f845ecbc110bc28fb62fc8b24d4e43f959218",
    "022.zip": "2a1ca50816db791e9f30795966b5ad2e765da648a05498ef495966ee1e70c227",
    "023.zip": "61b1ff2ea763932881ac8a9ce4f34baacf7b3a51f93227af07bd7d6bca646e65",
    "024.zip": "d366ef630ffb31a0075c68c01fbe03e9be6bb605e29bbd0610a0a7794532912f",
    "025.zip": "9264a33015e938f0a18e086b2925296dad0411bda63e1b94f55f71f2d6a354ad",
    "026.zip": "be4fbab1f704e4c8ccf84fef58046aee6098e63b15d9701a3a942134f1eabe77",
    "027.zip": "60414656a805a9d9cf1438e821ab3b0f9b534a13e69e5396c1819ece7e9a95e2",
    "028.zip": "205bb1e5c13af8e3b76415b0ccf546dfd44d8d89f37610520a97d3948214a0bb",
    "029.zip": "0f37779baa8db4922036ae425be473876bd6ca55783d2e3996126447e23b3176",
    "030.zip": "c1758bab9c258f9b7944e6059c129843b653216f43fa47b08a5f7a5e6fc33c42",
    "031.zip": "d7d5cccc1ac29e914eeb9d72c08f2214ae380df5107143d4d6f6b4826cce6f44",
    "032.zip": "14b44c9c25e8c759550c12a55dbdf11bdfac1a3273faa4ee22796a784d50ab25",
    "033.zip": "6e03bfe06e26073fb1afb32f69a6f39e10e2e05185cd812e24cb821265b9951c",
    "034.zip": "ab13b5ce3e917ee7e58609f30b21399d50b965d334974f929064fb2dc045e681",
    "035.zip": "8cdda0683ac8c341028198ce0bf7f6fbf38fb1c3a970ca979ba1f342af9b8600",
    "036.zip": "9cd53344ac0b6ccf75205e6fde53ba32013a3ead396d1f86108a2a0901af1e12",
    "037.zip": "bd5c9a28bfedb8f92c205202eece12b86c6cdc0e9bbc0c9a440e6bf511835305",
    "038.zip": "392acb998933c66890576904c12c64c410349e2d4eee7d885d7b9623ea9b4626",
    "039.zip": "33dd914170475b10109f7cf2db1c7a42d5abed825e736f6176c3518ab0936e58",
    "040.zip": "f4e408ff443aeb5ef09e316dde2db25d721b5cf316edf91457d559c241f09b45",
}

VALID_LETTERS = ["A", "B", "C", "D", "E", "F", "G", "H"]
WO_SUB_PROMPT = "These are the frames of a video."
INSTRUCT_PROMPT = (
    "Select the best answer to the following multiple-choice question based on the video. "
    "Respond with only the letter (A, B, C, D, E, F, G, or H) of the correct option."
)

_SAFE_QID_RE = re.compile(r"^[0-9]{3}-[1-4]\Z")
_SAFE_VID_RE = re.compile(r"^[0-9]{3}\Z")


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


def _ensure_parquet(raw_dir: Path, *, benchmark_id: str, env: dict[str, str], proxy: str | None) -> Path:
    filename = PARQUET_SPEC["filename"]
    expected = PARQUET_SPEC["sha256"]
    cached = _find_cached(raw_dir, filename, expected, benchmark_id, env)
    if cached is not None:
        return cached

    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    headers = {"User-Agent": "DynBench/1.0"}
    token = (env.get("HF_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(PARQUET_SPEC["url"], headers=headers)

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
    if digest != expected:
        raise RuntimeError(f"SHA-256 mismatch for {filename}: expected {expected}, got {digest}")

    dest = raw_dir / filename
    _write_bytes_atomic(dest, raw)
    return dest


def video_archive_for_id(video_id: str) -> tuple[str, str, str]:
    """Return ``(archive_uri, archive_sha256, member_name)`` for a 3-digit video_id (001..800)."""
    if not _SAFE_VID_RE.fullmatch(video_id):
        raise ValueError(f"unsafe video_id {video_id!r}")
    vid_num = int(video_id)
    if not (1 <= vid_num <= 800):
        raise ValueError(f"video_id out of range [1, 800]: {video_id!r}")
    zip_idx = (vid_num - 1) // 20 + 1
    zip_name = f"{zip_idx:03d}.zip"
    sha256 = VIDEO_ZIP_SHA256[zip_name]
    source = f"hf://datasets/{REPO_ID}@{REVISION}/videos/{zip_name}"
    member = f"{video_id}.mp4"
    return source, sha256, member


def format_official_prompt(question: str, options: str) -> str:
    """Exact prompt layout from ``MME-Benchmarks/Video-MME-v2`` ``test_video_mme_v2.py`` (no-subtitle)."""
    return f"{WO_SUB_PROMPT}\nQuestion: {question}\n{options}\n{INSTRUCT_PROMPT}"


def _build_controls(gold: str) -> list[dict[str, Any]]:
    wrong = next((letter for letter in VALID_LETTERS if letter != gold), "B" if gold != "B" else "C")
    return [
        {"name": "gold_answer", "answer": gold, "expected": True},
        {"name": "gold_prefixed", "answer": f"Final Answer: {gold}", "expected": True},
        {"name": "wrong_answer", "answer": wrong, "expected": False},
        {"name": "hedged", "answer": f"{gold} or {wrong}", "expected": False},
        {"name": "empty", "answer": "", "expected": False},
    ]


def build_rows(parquet_path: Path, *, limit: int | None = None) -> list[dict[str, Any]]:
    import pyarrow.parquet as pq

    raw_rows = pq.read_table(parquet_path).to_pylist()
    expected = int(PARQUET_SPEC["expected_rows"])
    if len(raw_rows) != expected:
        raise RuntimeError(f"expected {expected} rows in {parquet_path.name}, got {len(raw_rows)}")

    # Deterministic ordering by official question_id (001-1 .. 800-4).
    raw_rows.sort(key=lambda r: (int(str(r["video_id"]).strip()), str(r["question_id"]).strip()))

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for rec in raw_rows:
        video_id = str(rec["video_id"]).strip().zfill(3)
        question_id = str(rec["question_id"]).strip()
        question = str(rec["question"]).strip()
        options = str(rec["options"]).strip()
        gold = str(rec["answer"]).strip().upper()
        group_type = str(rec["group_type"]).strip()
        group_structure = str(rec["group_structure"]).strip()
        level = str(rec["level"]).strip()
        second_head = str(rec["second_head"]).strip()
        third_head = str(rec["third_head"]).strip()

        if not _SAFE_QID_RE.fullmatch(question_id):
            raise ValueError(f"unsafe question_id {question_id!r}")
        if gold not in VALID_LETTERS:
            raise ValueError(f"question_id={question_id}: invalid answer {gold!r}")
        if not question or not options:
            raise ValueError(f"question_id={question_id}: empty question or options")

        task_id = f"video-mme-v2:{question_id}"
        if task_id in seen_ids:
            raise RuntimeError(f"duplicate task_id {task_id!r}")
        seen_ids.add(task_id)

        source, zip_sha256, member = video_archive_for_id(video_id)
        prompt = format_official_prompt(question, options)

        payload: dict[str, Any] = {
            "question_id": question_id,
            "video_id": video_id,
            "group_type": group_type,
            "group_structure": group_structure,
            "level": level,
            "second_head": second_head,
            "third_head": third_head,
            "question": question,
            "options": options,
            "prompt": prompt,
            "video_asset": "video",
            "_assets": {
                "video": {
                    "source": source,
                    "sha256": zip_sha256,
                    "member": member,
                }
            },
        }
        reference: dict[str, Any] = {
            "answer": gold,
            "valid_letters": list(VALID_LETTERS),
            "controls": _build_controls(gold),
        }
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
    benchmark_id: str = "video-mme-v2-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    parquet_path = _ensure_parquet(raw_dir, benchmark_id=benchmark_id, env=env, proxy=proxy)
    rows = build_rows(parquet_path, limit=limit)
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_bytes_atomic(target, text.encode("utf-8"))

    by_group_type: dict[str, int] = {}
    by_level: dict[str, int] = {}
    for r in rows:
        p = r["payload"]
        by_group_type[p["group_type"]] = by_group_type.get(p["group_type"], 0) + 1
        by_level[p["level"]] = by_level.get(p["level"], 0) + 1

    return {
        "rows": len(rows),
        "by_group_type": by_group_type,
        "by_level": by_level,
        "tasks_path": str(target),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize video-mme-v2-upstream full 3,200-task tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="video-mme-v2-upstream")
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
