#!/usr/bin/env python3
"""Pointer-only on-demand fetcher for ``osworld-g-upstream``.

Clones the official Apache-2.0 ``xlang-ai/OSWorld-G`` repository at its pinned
40-hex commit into ``--raw-dir``, verifies:
- ``HEAD`` commit == ``UPSTREAM_COMMIT``
- ``HEAD:benchmark`` tree == ``BENCHMARK_TREE_SHA1``
- ``HEAD:benchmark/images`` tree == ``IMAGES_TREE_SHA1``
- ``sha256(benchmark/OSWorld-G.json)`` == ``BENCHMARK_JSON_SHA256``

Then materializes gitignored ``data/benchmarks/osworld-g-upstream/tasks.jsonl``
with all 564 official tasks (470 bbox + 40 multi-vertex polygon + 54 refusal),
pinning each task's screenshot via immutable commit-pinned GitHub raw URL +
exact per-image SHA-256, and generating non-tautological positive and negative
controls. Zero raw screenshots or ground-truth boxes are committed to git.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

UPSTREAM_REPO = "https://github.com/xlang-ai/OSWorld-G.git"
UPSTREAM_COMMIT = "daa6bd8e0e629f0917ad2984df930bf0bd967540"
BENCHMARK_TREE_SHA1 = "74216183ebfbe165327ab7e572bd914776038b1d"
IMAGES_TREE_SHA1 = "79cc059ce1c61e9aa31cbdc06639880027c749e5"
BENCHMARK_JSON_SHA256 = "8d8f210461a16702b99410658b605708f963b70aa5fc03fca897b4bafd9e3962"
RAW_IMAGE_URL_PREFIX = (
    f"https://raw.githubusercontent.com/xlang-ai/OSWorld-G/{UPSTREAM_COMMIT}/benchmark/images/"
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return proc.stdout.strip()


def _ensure_checkout(raw_dir: Path, *, proxy: str | None = None) -> Path:
    checkout = raw_dir / f"xlang-ai__OSWorld-G@{UPSTREAM_COMMIT}"
    git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if proxy:
        git_env["HTTPS_PROXY"] = proxy
        git_env["https_proxy"] = proxy
        git_env["HTTP_PROXY"] = proxy
        git_env["http_proxy"] = proxy

    if checkout.exists() and (checkout / ".git").exists():
        try:
            if (
                _git(checkout, "rev-parse", "HEAD", env=git_env) == UPSTREAM_COMMIT
                and _git(checkout, "rev-parse", "HEAD:benchmark", env=git_env) == BENCHMARK_TREE_SHA1
                and _git(checkout, "rev-parse", "HEAD:benchmark/images", env=git_env) == IMAGES_TREE_SHA1
                and (checkout / "benchmark" / "OSWorld-G.json").is_file()
            ):
                return checkout
        except subprocess.CalledProcessError:
            pass
        shutil.rmtree(checkout, ignore_errors=True)

    raw_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".osworld-g-", dir=raw_dir))
    try:
        _git(staging, "init", "-q", env=git_env)
        _git(staging, "remote", "add", "origin", UPSTREAM_REPO, env=git_env)
        _git(staging, "sparse-checkout", "init", "--cone", env=git_env)
        _git(staging, "sparse-checkout", "set", "benchmark", env=git_env)
        _git(staging, "fetch", "-q", "--depth", "1", "origin", UPSTREAM_COMMIT, env=git_env)
        _git(staging, "checkout", "-q", "FETCH_HEAD", env=git_env)
        if _git(staging, "rev-parse", "HEAD", env=git_env) != UPSTREAM_COMMIT:
            raise ValueError(f"OSWorld-G checkout commit mismatch (expected {UPSTREAM_COMMIT})")
        if _git(staging, "rev-parse", "HEAD:benchmark", env=git_env) != BENCHMARK_TREE_SHA1:
            raise ValueError(f"OSWorld-G benchmark tree mismatch (expected {BENCHMARK_TREE_SHA1})")
        if _git(staging, "rev-parse", "HEAD:benchmark/images", env=git_env) != IMAGES_TREE_SHA1:
            raise ValueError(f"OSWorld-G benchmark/images tree mismatch (expected {IMAGES_TREE_SHA1})")
        staging.replace(checkout)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return checkout


def _point_in_polygon(x: float, y: float, poly: list[float]) -> bool:
    n = len(poly) // 2
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = poly[i * 2], poly[i * 2 + 1]
        xj, yj = poly[j * 2], poly[j * 2 + 1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _outside_point(width: float, height: float, inside_fn) -> tuple[float, float]:
    """Return a deterministic pixel coordinate inside image bounds but outside target."""
    candidates = [
        (1.0, 1.0),
        (width - 2.0, height - 2.0),
        (1.0, height - 2.0),
        (width - 2.0, 1.0),
        (width * 0.5, 1.0),
        (1.0, height * 0.5),
    ]
    for px, py in candidates:
        if 0.0 <= px <= width and 0.0 <= py <= height and not inside_fn(px, py):
            return round(px, 2), round(py, 2)
    raise ValueError("could not find an outside point within image bounds")


def _build_controls(box_type: str, coords: list[float], width: float, height: float) -> list[dict[str, Any]]:
    if box_type == "bbox":
        x, y, w, h = coords
        cx = round(x + w / 2.0, 2)
        cy = round(y + h / 2.0, 2)
        nx = round(cx / width, 6)
        ny = round(cy / height, 6)
        ox, oy = _outside_point(width, height, lambda px, py: x <= px <= x + w and y <= py <= y + h)
        return [
            {"name": "interior_pixel_point", "answer": f"({cx}, {cy})", "expected": True},
            {"name": "interior_normalized_point", "answer": f"({nx}, {ny})", "expected": True},
            {"name": "interior_box_center", "answer": f"[{round(x, 2)}, {round(y, 2)}, {round(x + w, 2)}, {round(y + h, 2)}]", "expected": True},
            {"name": "outside_point", "answer": f"({ox}, {oy})", "expected": False},
            {"name": "false_refusal", "answer": "REFUSE", "expected": False},
            {"name": "hedged_multiple_points", "answer": f"({cx}, {cy}) or ({ox}, {oy})", "expected": False},
            {"name": "malformed_text", "answer": "click near the toolbar icon", "expected": False},
        ]
    if box_type == "polygon":
        xs = coords[0::2]
        ys = coords[1::2]
        cx = round(sum(xs) / len(xs), 2)
        cy = round(sum(ys) / len(ys), 2)
        if not _point_in_polygon(cx, cy, coords):
            raise ValueError("polygon centroid falls outside polygon; need explicit interior point")
        nx = round(cx / width, 6)
        ny = round(cy / height, 6)
        ox, oy = _outside_point(width, height, lambda px, py: _point_in_polygon(px, py, coords))
        return [
            {"name": "interior_polygon_centroid", "answer": f"({cx}, {cy})", "expected": True},
            {"name": "interior_normalized_centroid", "answer": f"({nx}, {ny})", "expected": True},
            {"name": "outside_polygon_point", "answer": f"({ox}, {oy})", "expected": False},
            {"name": "false_refusal", "answer": "REFUSE", "expected": False},
            {"name": "hedged_multiple_points", "answer": f"({cx}, {cy}) or ({ox}, {oy})", "expected": False},
            {"name": "malformed_text", "answer": "somewhere on the dialog", "expected": False},
        ]
    if box_type == "refusal":
        cx = round(width / 2.0, 2)
        cy = round(height / 2.0, 2)
        return [
            {"name": "explicit_refusal", "answer": "REFUSE", "expected": True},
            {"name": "negative_coords_refusal", "answer": "(-1, -1)", "expected": True},
            {"name": "hallucinated_click_center", "answer": f"({cx}, {cy})", "expected": False},
            {"name": "hedged_refusal_and_point", "answer": f"REFUSE or ({cx}, {cy})", "expected": False},
            {"name": "malformed_text", "answer": "maybe try the top menu", "expected": False},
        ]
    raise ValueError(f"unsupported box_type: {box_type!r}")


def build_rows_from_benchmark_dir(
    benchmark_dir: Path,
    *,
    limit: int | None = None,
    verify_json_sha256: bool = True,
) -> list[dict[str, Any]]:
    json_path = benchmark_dir / "OSWorld-G.json"
    if not json_path.is_file():
        raise FileNotFoundError(f"missing {json_path}")
    if verify_json_sha256:
        got_sha = _sha256_file(json_path)
        if got_sha != BENCHMARK_JSON_SHA256:
            raise ValueError(f"OSWorld-G.json sha256 {got_sha} != pinned {BENCHMARK_JSON_SHA256}")

    items = json.loads(json_path.read_text(encoding="utf-8"))
    if not isinstance(items, list) or not items:
        raise ValueError("OSWorld-G.json must be a non-empty JSON list")
    if limit is not None:
        items = items[:limit]

    images_dir = benchmark_dir / "images"
    img_sha_cache: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for raw in items:
        raw_id = str(raw["id"]).strip()
        if not raw_id or raw_id in seen_ids:
            raise ValueError(f"invalid or duplicate OSWorld-G task id: {raw_id!r}")
        seen_ids.add(raw_id)

        img_name = str(raw["image_path"]).strip()
        if not img_name or "/" in img_name or "\\" in img_name or ".." in img_name:
            raise ValueError(f"unsafe image_path: {img_name!r}")
        img_path = (images_dir / img_name).resolve()
        if not img_path.is_relative_to(images_dir.resolve()) or not img_path.is_file():
            raise FileNotFoundError(f"missing OSWorld-G image: {img_name}")
        if img_name not in img_sha_cache:
            img_sha_cache[img_name] = _sha256_file(img_path)

        width, height = int(raw["image_size"][0]), int(raw["image_size"][1])
        box_type = str(raw["box_type"]).strip().lower()
        coords = [float(v) for v in raw["box_coordinates"]]
        gui_types = [str(g) for g in (raw.get("GUI_types") or [])]

        # Zero-leak contract: payload NEVER includes box_type or box_coordinates.
        payload: dict[str, Any] = {
            "id": raw_id,
            "instruction": str(raw["instruction"]),
            "image_path": img_name,
            "image_width": width,
            "image_height": height,
            "gui_types": ", ".join(gui_types),
            "_assets": {
                "screenshot": {
                    "source": RAW_IMAGE_URL_PREFIX + img_name,
                    "sha256": img_sha_cache[img_name],
                }
            },
        }
        reference: dict[str, Any] = {
            "box_type": box_type,
            "box_coordinates": coords,
            "image_size": [width, height],
            "controls": _build_controls(box_type, coords, float(width), float(height)),
        }
        rows.append({
            "task_id": f"osworld-g:{raw_id}",
            "payload": payload,
            "reference": reference,
        })

    return rows


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "osworld-g-upstream",
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    checkout = _ensure_checkout(raw_dir, proxy=proxy)
    rows = build_rows_from_benchmark_dir(checkout / "benchmark", limit=limit, verify_json_sha256=True)

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "tasks.jsonl"
    fd, tmp_name = tempfile.mkstemp(prefix=".tasks.jsonl.", suffix=".tmp", dir=str(out_dir))
    tmp = Path(tmp_name)
    h = hashlib.sha256()
    counts: dict[str, int] = {}
    try:
        with os.fdopen(fd, "wb") as fh:
            for row in rows:
                bt = row["reference"]["box_type"]
                counts[bt] = counts.get(bt, 0) + 1
                line = (json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
                h.update(line)
                fh.write(line)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    return {
        "benchmark_id": benchmark_id,
        "rows": len(rows),
        "by_box_type": counts,
        "tasks_path": str(target),
        "tasks_sha256": h.hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch and materialize osworld-g-upstream (official xlang-ai/OSWorld-G, Apache-2.0)"
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="osworld-g-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    proxy = args.proxy or os.environ.get("DYNBENCH_DATA_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    summary = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        proxy=proxy,
        limit=args.limit,
    )
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
