"""On-demand upstream fetcher for intphys2-upstream (Meta FAIR IntPhys 2, CC-BY-NC-4.0).

Invoked by ``dynbench data pull --select intphys2-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/intphys2-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id intphys2-upstream [--limit N]

Fetches the pinned ``Main/metadata.csv`` (1,012 videos across 253 scenes x 4 videos) and the
pinned Hugging Face LFS SHA-256 index for ``Main/Videos/*.mp4`` from
``hf://datasets/facebook/IntPhys2@a077a2f94e25889016fc6e5983cf21e2ddc25fb2``, verifies exact
SHA-256 digests on both, and materializes all 1,012 tasks into gitignored ``<out>/tasks.jsonl``.
Individual MP4 videos are NOT downloaded upfront; each task declares a SHA-256-pinned per-task
``payload._assets.video`` pointer fetched lazily on demand by DynBench when that task runs.
"""
from __future__ import annotations

import argparse
import csv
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

REPO_ID = "facebook/IntPhys2"
REVISION = "a077a2f94e25889016fc6e5983cf21e2ddc25fb2"
METADATA_REL = "Main/metadata.csv"
METADATA_URL = f"https://huggingface.co/datasets/{REPO_ID}/resolve/{REVISION}/{METADATA_REL}"
METADATA_SHA256 = "0db123911e595e263e88dde19ac52bc2684d23d19d7c1f2dc49c67c916075422"

VIDEOS_TREE_URL = f"https://huggingface.co/api/datasets/{REPO_ID}/tree/{REVISION}/Main/Videos?limit=1000"
VIDEOS_OID_MAP_SHA256 = "db32e49f9b5a689d9284d6409c08372343337a34137964eb67810518d6aeccfb"

EXPECTED_ROWS = 1012
EXPECTED_SCENES = 253
_SAFE_HEX_RE = re.compile(r"^[0-9a-f]{64}\Z")
_LINK_NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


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


def _opener(proxy: str | None) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def _fetch_url_bytes(url: str, proxy: str | None) -> tuple[bytes, dict[str, str]]:
    opener = _opener(proxy)
    req = urllib.request.Request(url, headers={"User-Agent": "DynBench/1.0"})
    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            with opener.open(req, timeout=60) as resp:
                data = resp.read()
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return data, headers
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as err:
            last_err = err
            if attempt < 3:
                time.sleep(attempt)
    raise RuntimeError(f"failed to fetch {url} after 3 attempts: {last_err}") from last_err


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


def _ensure_metadata(raw_dir: Path, *, benchmark_id: str, env: dict[str, str], proxy: str | None) -> Path:
    cached = _find_cached(raw_dir, "main_metadata.csv", METADATA_SHA256, benchmark_id, env)
    if cached is not None:
        return cached
    raw, _ = _fetch_url_bytes(METADATA_URL, proxy)
    digest = _sha256_bytes(raw)
    if digest != METADATA_SHA256:
        raise RuntimeError(
            f"SHA-256 mismatch for {METADATA_REL}: expected {METADATA_SHA256}, got {digest}"
        )
    dest = raw_dir / "main_metadata.csv"
    _write_bytes_atomic(dest, raw)
    return dest


def _ensure_video_oids(raw_dir: Path, *, benchmark_id: str, env: dict[str, str], proxy: str | None) -> dict[str, str]:
    cached = _find_cached(raw_dir, "main_videos_oids.json", VIDEOS_OID_MAP_SHA256, benchmark_id, env)
    if cached is not None:
        return json.loads(cached.read_text(encoding="utf-8"))

    oid_map: dict[str, str] = {}
    url: str | None = VIDEOS_TREE_URL
    seen_urls: set[str] = set()
    while url:
        if url in seen_urls:
            raise RuntimeError(f"pagination loop detected at {url}")
        seen_urls.add(url)
        raw, headers = _fetch_url_bytes(url, proxy)
        items = json.loads(raw.decode("utf-8"))
        if not isinstance(items, list):
            raise RuntimeError(f"unexpected HF tree API response type: {type(items).__name__}")
        for item in items:
            path = str(item.get("path") or "")
            oid = str((item.get("lfs") or {}).get("oid") or "")
            if path.startswith("Main/Videos/") and path.endswith(".mp4") and _SAFE_HEX_RE.fullmatch(oid):
                name = path.rsplit("/", 1)[-1][:-4]
                oid_map[name] = oid
        match = _LINK_NEXT_RE.search(headers.get("link", ""))
        url = match.group(1) if match else None

    canonical = json.dumps(oid_map, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = _sha256_bytes(canonical)
    if digest != VIDEOS_OID_MAP_SHA256:
        raise RuntimeError(
            f"SHA-256 mismatch for Main/Videos LFS OID index: expected {VIDEOS_OID_MAP_SHA256}, got {digest}"
        )
    dest = raw_dir / "main_videos_oids.json"
    _write_bytes_atomic(dest, canonical)
    return oid_map


def _label_from_type(raw_type: str) -> tuple[str, int]:
    """Match official ComputeScoreIntPhys2.ipynb ``label_target`` mapping."""
    if "Impossible" in raw_type:
        return "no", 0
    if "Possible" in raw_type:
        return "yes", 1
    raise ValueError(f"unrecognized IntPhys2 type value: {raw_type!r}")


def build_rows(metadata_path: Path, oid_map: dict[str, str], *, limit: int | None = None) -> list[dict[str, Any]]:
    with metadata_path.open("r", encoding="utf-8", newline="") as handle:
        raw_rows = list(csv.DictReader(handle))

    if len(raw_rows) != EXPECTED_ROWS:
        raise RuntimeError(f"expected {EXPECTED_ROWS} rows in {metadata_path.name}, got {len(raw_rows)}")

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    scenes: set[int] = set()

    for idx, rec in enumerate(raw_rows):
        name = str(rec["name"]).strip()
        if not _SAFE_HEX_RE.fullmatch(name):
            raise ValueError(f"row {idx}: invalid video name {name!r}")
        oid = oid_map.get(name)
        if not oid or not _SAFE_HEX_RE.fullmatch(oid):
            raise RuntimeError(f"row {idx}: missing LFS SHA-256 OID for Main/Videos/{name}.mp4")

        raw_type = str(rec["type"]).strip()
        answer, label = _label_from_type(raw_type)
        scene_index = int(rec["SceneIndex"])
        scenes.add(scene_index)

        # Leak-free task_id: never embed Possible/Impossible into task_id or payload.
        task_id = f"intphys2:{name[:16]}"
        if task_id in seen_ids:
            raise RuntimeError(f"duplicate task_id {task_id!r}")
        seen_ids.add(task_id)

        video_source = f"hf://datasets/{REPO_ID}@{REVISION}/Main/Videos/{name}.mp4"
        rows.append({
            "task_id": task_id,
            "payload": {
                "scene_index": scene_index,
                "video_name": name,
                "condition": str(rec["condition"]).strip(),
                "env": str(rec["env"]).strip(),
                "game_name": str(rec["game_name"]).strip(),
                "occluder": str(rec["occluder"]).strip(),
                "difficulty": str(rec["Difficulty"]).strip(),
                "camera": str(rec["Camera"]).strip(),
                "split": "Main",
                "video_asset": "video",
                "_assets": {
                    "video": {
                        "source": video_source,
                        "sha256": oid,
                    }
                },
            },
            "reference": {
                "answer": answer,
                "label": label,
                "type": raw_type,
                "scene_index": scene_index,
            },
        })

    if len(scenes) != EXPECTED_SCENES:
        raise RuntimeError(f"expected {EXPECTED_SCENES} scenes in Main split, got {len(scenes)}")

    if limit is not None:
        rows = rows[:limit]
    return rows


def render_jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in rows)


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "intphys2-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    metadata_path = _ensure_metadata(raw_dir, benchmark_id=benchmark_id, env=env, proxy=proxy)
    oid_map = _ensure_video_oids(raw_dir, benchmark_id=benchmark_id, env=env, proxy=proxy)
    rows = build_rows(metadata_path, oid_map, limit=limit)
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_bytes_atomic(target, text.encode("utf-8"))

    by_condition: dict[str, int] = {}
    by_label: dict[str, int] = {"yes": 0, "no": 0}
    for r in rows:
        cond = r["payload"]["condition"]
        by_condition[cond] = by_condition.get(cond, 0) + 1
        ans = r["reference"]["answer"]
        by_label[ans] = by_label.get(ans, 0) + 1

    return {
        "rows": len(rows),
        "by_condition": by_condition,
        "by_label": by_label,
        "tasks_path": str(target),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize intphys2-upstream Main split tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="intphys2-upstream")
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
