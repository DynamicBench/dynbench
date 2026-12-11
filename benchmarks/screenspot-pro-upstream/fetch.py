"""On-demand upstream fetcher for screenspot-pro-upstream (ScreenSpot-Pro, MIT).

Invoked by ``dynbench data pull --select screenspot-pro-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/screenspot-pro-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id screenspot-pro-upstream [--limit N]

Downloads all 26 official software annotation JSON files (~0.81 MB total) from
``hf://datasets/likaixin/ScreenSpot-Pro`` at the pinned commit, verifies every annotation file's
SHA-256 and row count against ``manifest.json``, and materializes all 1,581 DynBench tasks into
``<out>/tasks.jsonl``.

Screenshots (~3.38 GB total across 1,581 high-resolution PNGs) are NOT downloaded during fetch;
each task attaches its exact SHA-256-pinned HF LFS screenshot under ``payload._assets.screenshot``
so ``composed`` fetches and verifies each PNG lazily on demand only when that task executes.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ID = "likaixin/ScreenSpot-Pro"
REVISION = "210e78d3844251110bff86c95835ebd37a6930fa"
MANIFEST_PATH = Path(__file__).resolve().with_name("manifest.json")
EXPECTED_TOTAL_ROWS = 1581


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


def load_manifest(path: Path = MANIFEST_PATH) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("repo") != REPO_ID or data.get("revision") != REVISION:
        raise RuntimeError(f"manifest repo/revision mismatch: {data.get('repo')}@{data.get('revision')}")
    return data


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
    url = f"https://huggingface.co/datasets/{REPO_ID}/resolve/{REVISION}/{urllib.parse.quote(relpath)}"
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


def build_rows(annotations_dir: Path, manifest: dict, *, limit: int | None = None) -> list[dict]:
    """Convert all 26 verified ScreenSpot-Pro annotation JSON files into DynBench composed rows."""
    annotations_meta: dict[str, dict] = manifest["annotations"]
    images_meta: dict[str, str] = manifest["images"]
    rows: list[dict] = []
    seen_ids: set[str] = set()

    for relpath in sorted(annotations_meta):
        meta = annotations_meta[relpath]
        fpath = annotations_dir / Path(relpath).name
        if not fpath.is_file():
            raise RuntimeError(f"missing annotation file {fpath}")
        if _sha256_file(fpath) != meta["sha256"]:
            raise RuntimeError(f"SHA-256 mismatch for local annotation file {fpath}")
        items = json.loads(fpath.read_text(encoding="utf-8"))
        if not isinstance(items, list) or len(items) != int(meta["rows"]):
            raise RuntimeError(
                f"expected {meta['rows']} rows in {relpath}, got {len(items) if isinstance(items, list) else type(items).__name__}"
            )
        for idx, item in enumerate(items):
            raw_id = str(item.get("id") or f"{Path(relpath).stem}_{idx}").strip()
            task_id = f"screenspot-pro:{raw_id}"
            if task_id in seen_ids:
                raise RuntimeError(f"duplicate task_id {task_id!r} in {relpath}")
            seen_ids.add(task_id)

            img_filename = str(item["img_filename"]).strip()
            img_rel = f"images/{img_filename}"
            img_sha = images_meta.get(img_rel)
            if not img_sha:
                raise RuntimeError(f"missing pinned image SHA-256 in manifest for {img_rel!r}")

            bbox = item.get("bbox")
            if not isinstance(bbox, list) or len(bbox) != 4:
                raise RuntimeError(f"invalid bbox for {task_id}: {bbox!r}")
            img_size = item.get("img_size")
            if not isinstance(img_size, list) or len(img_size) != 2:
                raise RuntimeError(f"invalid img_size for {task_id}: {img_size!r}")
            instruction = str(item.get("instruction") or "").strip()
            if not instruction:
                raise RuntimeError(f"empty instruction for {task_id}")

            rows.append(
                {
                    "task_id": task_id,
                    "payload": {
                        "instruction": instruction,
                        "img_size": [int(img_size[0]), int(img_size[1])],
                        "application": str(item.get("application") or ""),
                        "platform": str(item.get("platform") or ""),
                        "group": str(item.get("group") or ""),
                        "ui_type": str(item.get("ui_type") or ""),
                        "_assets": {
                            "screenshot": {
                                "source": f"hf://datasets/{REPO_ID}@{REVISION}/{img_rel}",
                                "sha256": img_sha,
                            }
                        },
                    },
                    "reference": {
                        "answer": [int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3])],
                    },
                }
            )
            if limit is not None and limit > 0 and len(rows) >= limit:
                return rows

    if limit is None and len(rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} total tasks, got {len(rows)}")
    return rows


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows)


def materialize(raw_dir: Path, out_dir: Path, *, env: dict[str, str], proxy: str | None = None,
                limit: int | None = None, manifest_path: Path = MANIFEST_PATH) -> dict:
    manifest = load_manifest(manifest_path)
    ann_dir = raw_dir / "annotations"
    ann_dir.mkdir(parents=True, exist_ok=True)
    annotations_meta: dict[str, dict] = manifest["annotations"]

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {
            pool.submit(
                _download_hf_file,
                relpath,
                meta["sha256"],
                ann_dir / Path(relpath).name,
                env,
                proxy,
            ): relpath
            for relpath, meta in sorted(annotations_meta.items())
        }
        for future in as_completed(futures):
            future.result()

    rows = build_rows(ann_dir, manifest, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream ScreenSpot-Pro tasks materialized from {ann_dir}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_text_atomic(target, text)
    return {
        "rows": len(rows),
        "annotation_files": len(annotations_meta),
        "tasks_path": str(target),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize screenspot-pro-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="screenspot-pro-upstream")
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
