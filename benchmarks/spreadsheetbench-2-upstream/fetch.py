"""On-demand upstream fetcher for spreadsheetbench-2-upstream (KAKA22/SpreadsheetBench-v2, MIT, 247 tasks).

Invoked by ``dynbench data pull --select spreadsheetbench-2-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/spreadsheetbench-2-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id spreadsheetbench-2-upstream [--limit N]

Downloads the official verified archive ``spreadsheetbench-2-verified.zip`` directly from
``hf://datasets/KAKA22/SpreadsheetBench-v2@11bbddcf0034ac421c0741d8ff1aab2395d27f03``, verifies its
exact SHA-256 digest, and deterministically materializes all 247 deterministic spreadsheet tasks
(81 Template + 99 Debugging + 67 Financial_Model) into gitignored ``<out>/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

HF_REPO = "KAKA22/SpreadsheetBench-v2"
HF_REVISION = "11bbddcf0034ac421c0741d8ff1aab2395d27f03"
ARCHIVE_NAME = "spreadsheetbench-2-verified.zip"
ARCHIVE_SHA256 = "2ef282ea7bbdf96ac400fbea6a3d57a95941b62639538c0a7b30bace8d4aad7a"
ARCHIVE_HF_URI = f"hf://datasets/{HF_REPO}@{HF_REVISION}/{ARCHIVE_NAME}"
ARCHIVE_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{ARCHIVE_NAME}"

CATEGORIES: tuple[str, ...] = ("Template", "Debugging", "Financial_Model")
EXPECTED_COUNTS: dict[str, int] = {
    "Template": 81,
    "Debugging": 99,
    "Financial_Model": 67,
}
EXPECTED_TOTAL_ROWS = 247

# Representative tasks across all 3 verified categories receive explicit positive + unchanged-input
# + corrupted-xlsx controls in addition to composed.py's automatic no_answer control.
EXPLICIT_CONTROL_TASK_IDS: set[str] = {
    "spreadsheetbench-2:template_02_01",
    "spreadsheetbench-2:debugging_09_03",
    "spreadsheetbench-2:financial_model_02_03",
}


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


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_hf_token(env: dict[str, str]) -> str | None:
    tok = (env.get("HF_TOKEN") or env.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    if tok:
        return tok
    tok_path = Path.home() / ".cache" / "huggingface" / "token"
    if tok_path.is_file():
        val = tok_path.read_text(encoding="utf-8").strip()
        if val:
            return val
    return None


def _find_cached_archive(raw_dir: Path, benchmark_id: str, env: dict[str, str]) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / ARCHIVE_NAME,
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / ARCHIVE_NAME,
        repo_root / "data" / "benchmarks" / "_assets" / ARCHIVE_SHA256,
        repo_root / ".local" / "state" / "assets" / ARCHIVE_SHA256,
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([base / benchmark_id / "raw" / ARCHIVE_NAME, base / "_assets" / ARCHIVE_SHA256])
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == ARCHIVE_SHA256:
            return cand
    return None


def _ensure_archive(raw_dir: Path, *, benchmark_id: str, env: dict[str, str], proxy: str | None) -> Path:
    cached = _find_cached_archive(raw_dir, benchmark_id, env)
    if cached is not None:
        return cached

    raw_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    headers = {"User-Agent": "DynBench/1.0"}
    tok = _read_hf_token(env)
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    dest = raw_dir / ARCHIVE_NAME
    fd, tmp_name = tempfile.mkstemp(prefix=f".{ARCHIVE_NAME}.", suffix=".tmp", dir=str(raw_dir))
    os.close(fd)
    tmp = Path(tmp_name)
    last_err: Exception | None = None
    try:
        for attempt in range(1, 4):
            try:
                req = urllib.request.Request(ARCHIVE_URL, headers=headers)
                h = hashlib.sha256()
                with opener.open(req, timeout=300) as resp, tmp.open("wb") as out:
                    while True:
                        chunk = resp.read(1 << 20)
                        if not chunk:
                            break
                        h.update(chunk)
                        out.write(chunk)
                got = h.hexdigest()
                if got != ARCHIVE_SHA256:
                    raise RuntimeError(f"SHA-256 mismatch for {ARCHIVE_NAME}: expected {ARCHIVE_SHA256}, got {got}")
                os.replace(tmp, dest)
                return dest
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as err:
                last_err = err
                if attempt < 3:
                    time.sleep(attempt * 2)
        raise RuntimeError(f"failed to fetch {ARCHIVE_NAME} after 3 attempts: {last_err}") from last_err
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def build_rows_from_archive(archive_path: Path, *, limit: int | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    with zipfile.ZipFile(archive_path, "r") as zf:
        for category in CATEGORIES:
            meta_member = f"spreadsheetbench-2-verified/{category}/dataset.json"
            items = json.loads(zf.read(meta_member).decode("utf-8"))
            if len(items) != EXPECTED_COUNTS[category]:
                raise RuntimeError(
                    f"expected {EXPECTED_COUNTS[category]} rows in {category}, got {len(items)}"
                )
            cat_slug = category.lower()
            for item in items:
                item_id = str(item["id"])
                sp_rel = str(item["spreadsheet_path"])
                gp_rel = str(item["golden_response_path"])
                input_member = f"spreadsheetbench-2-verified/{category}/{sp_rel}"
                golden_member = f"spreadsheetbench-2-verified/{category}/{gp_rel}"

                in_bytes = zf.read(input_member)
                gold_bytes = zf.read(golden_member)
                in_b64 = base64.b64encode(in_bytes).decode("ascii")
                gold_b64 = base64.b64encode(gold_bytes).decode("ascii")

                task_id = f"spreadsheetbench-2:{cat_slug}_{item_id}"
                if task_id in seen_ids:
                    raise RuntimeError(f"duplicate task_id {task_id!r}")
                seen_ids.add(task_id)

                instruction = str(item["instruction"]).strip()
                answer_pos = str(item.get("answer_position") or "")

                ref: dict[str, Any] = {
                    "id": item_id,
                    "category": category,
                    "spreadsheet_path": sp_rel,
                    "golden_response_path": gp_rel,
                    "answer_position": answer_pos,
                    "input_xlsx_b64": in_b64,
                    "answer": gold_b64,
                }
                if task_id in EXPLICIT_CONTROL_TASK_IDS:
                    ref["controls"] = [
                        {"name": "golden_workbook", "answer": gold_b64, "expected": True},
                        {"name": "unchanged_input_workbook", "answer": in_b64, "expected": False},
                        {"name": "corrupted_non_xlsx", "answer": "not-a-valid-xlsx-payload", "expected": False},
                    ]

                rows.append({
                    "task_id": task_id,
                    "payload": {
                        "task_code": f"{category}/{item_id}",
                        "category": category,
                        "spreadsheet_id": item_id,
                        "answer_position": answer_pos,
                        "instruction": instruction,
                        "_assets": {
                            "input_xlsx": {
                                "source": ARCHIVE_HF_URI,
                                "sha256": ARCHIVE_SHA256,
                                "member": input_member,
                            }
                        },
                    },
                    "reference": ref,
                })

    if len(rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} SpreadsheetBench-2 Verified tasks, got {len(rows)}")
    if limit is not None:
        rows = rows[:limit]
    return rows


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "spreadsheetbench-2-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    archive_path = _ensure_archive(raw_dir, benchmark_id=benchmark_id, env=env, proxy=proxy)
    rows = build_rows_from_archive(archive_path, limit=limit)

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "tasks.jsonl"
    fd, tmp_name = tempfile.mkstemp(prefix=".tasks.jsonl.", suffix=".tmp", dir=str(out_dir))
    tmp = Path(tmp_name)
    h = hashlib.sha256()
    by_category: dict[str, int] = {}
    try:
        with os.fdopen(fd, "wb") as fh:
            for r in rows:
                cat = r["payload"]["category"]
                by_category[cat] = by_category.get(cat, 0) + 1
                line = (json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
                h.update(line)
                fh.write(line)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    return {
        "rows": len(rows),
        "by_category": by_category,
        "tasks_path": str(target),
        "tasks_sha256": h.hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch and materialize spreadsheetbench-2-upstream (247 Verified tasks across Template, Debugging, Financial_Model)"
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="spreadsheetbench-2-upstream")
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
