#!/usr/bin/env python3
"""Audit and prepare a clean GitHub <-> HuggingFace split export for a fresh DynBench org repo.

Usage:
  # 1. Inspect how catalog entries split between GitHub recipes, upstream on-demand fetches & HuggingFace slices:
  python scripts/data/export_clean_repo.py --summary

  # 2. Export a clean staging folder for HuggingFace permissive slices (zero non-commercial/undeclared leaks):
  python scripts/data/export_clean_repo.py --hf-org DynamicBench --hf-out /tmp/dynbench-hf-slices
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from dynbench.benchmarks.board import license_bucket  # noqa: E402
from dynbench.core.data import classify_license_policy  # noqa: E402


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def analyze(root: Path) -> dict:
    entries_dir = root / "configs" / "benchmarks" / "entries"
    summary: dict[str, list[dict]] = {
        "permissive_hf": [],
        "copyleft_hf": [],
        "pointer_only": [],
        "fixture_or_tiny": [],
        "upstream_on_demand": [],
        "desktop_no_tasks": [],
    }
    total_tasks_bytes = 0
    for ep in sorted(entries_dir.glob("*.json")):
        body = json.loads(ep.read_text(encoding="utf-8"))
        cat = body["catalog"]
        bid = cat["benchmark_id"]
        src_rel = cat.get("source")
        src = json.loads((root / src_rel).read_text(encoding="utf-8")) if src_rel and (root / src_rel).is_file() else {}
        assets = src.get("assets") if isinstance(src.get("assets"), dict) else {}
        lic = src.get("license") or assets.get("license") or (body.get("upstream") or {}).get("license")
        policy = classify_license_policy(lic)
        tasks_rel = cat.get("tasks")
        tasks_file = (root / tasks_rel) if tasks_rel and (root / tasks_rel).is_file() else None
        size = tasks_file.stat().st_size if tasks_file else 0
        total_tasks_bytes += size
        row = {
            "benchmark_id": bid,
            "provenance": cat.get("provenance"),
            "task_kind": cat.get("task_kind"),
            "license": lic,
            "license_bucket": license_bucket(lic),
            "policy": policy,
            "tasks": tasks_rel,
            "tasks_bytes": size,
            "tasks_sha256": _sha256(tasks_file) if tasks_file else None,
        }
        if not tasks_file:
            if isinstance(cat.get("data_recipe"), dict) or isinstance(src.get("data_recipe"), dict):
                summary["upstream_on_demand"].append(row)
            else:
                summary["desktop_no_tasks"].append(row)
        elif cat.get("provenance") == "authored-fixture":
            summary["fixture_or_tiny"].append(row)
        elif policy == "pointer_only":
            summary["pointer_only"].append(row)
        elif policy == "copyleft":
            summary["copyleft_hf"].append(row)
        elif size < 4096:
            summary["fixture_or_tiny"].append(row)
        else:
            summary["permissive_hf"].append(row)
    return {
        "entries": sum(len(v) for v in summary.values()),
        "total_committed_tasks_mb": round(total_tasks_bytes / (1024 * 1024), 2),
        "counts": {k: len(v) for k, v in summary.items()},
        "bytes_by_bucket": {k: sum(x["tasks_bytes"] for x in v) for k, v in summary.items()},
        "buckets": summary,
    }


def export_hf_slices(root: Path, report: dict, hf_out: Path, hf_org: str, hf_repo: str, revision: str = "main") -> dict:
    slices_dir = hf_out / "slices"
    slices_dir.mkdir(parents=True, exist_ok=True)
    manifest_rows = []
    # Only redistribute permissive slices under this dataset; copyleft/pointer-only stay separate or upstream-hydrated.
    for item in report["buckets"]["permissive_hf"]:
        src_path = root / item["tasks"]
        dst_path = slices_dir / item["benchmark_id"] / "tasks.jsonl"
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, dst_path)
        manifest_rows.append({
            "benchmark_id": item["benchmark_id"],
            "license": item["license"],
            "file": f"slices/{item['benchmark_id']}/tasks.jsonl",
            "bytes": item["tasks_bytes"],
            "sha256": item["tasks_sha256"],
            "hf_uri": f"hf://datasets/{hf_org}/{hf_repo}@{revision}/slices/{item['benchmark_id']}/tasks.jsonl",
        })
    (hf_out / "manifest.json").write_text(
        json.dumps({"schema": "dynbench-hf-slices/v1", "org": hf_org, "repo": hf_repo, "slices": manifest_rows}, indent=2) + "\n",
        encoding="utf-8",
    )
    readme = (
        f"---\nlicense: other\ntags:\n  - evaluation\n  - benchmark\n  - dynbench\n---\n\n"
        f"# {hf_org}/{hf_repo}\n\n"
        f"Normalized permissive-licensed benchmark slices for **DynBench** (`{len(manifest_rows)}` slices). "
        f"Each slice retains its original upstream permissive license as recorded in `manifest.json`.\n\n"
        f"Copyleft (`GPL`/`CC-BY-SA`), non-commercial, and license-undeclared upstream benchmarks are intentionally "
        f"excluded from this dataset and remain hydrated on demand from their official upstream repositories.\n"
    )
    (hf_out / "README.md").write_text(readme, encoding="utf-8")
    return {"hf_out": str(hf_out), "exported_permissive_slices": len(manifest_rows),
            "skipped_copyleft": len(report["buckets"]["copyleft_hf"]),
            "skipped_pointer_only": len(report["buckets"]["pointer_only"])}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--summary", action="store_true", help="print GitHub vs HF split statistics")
    ap.add_argument("--hf-org", default="DynamicBench")
    ap.add_argument("--hf-repo", default="curated-benchmarks")
    ap.add_argument("--hf-out", type=Path, help="export permissive slices staging directory for HuggingFace upload")
    args = ap.parse_args()
    report = analyze(ROOT)
    if args.hf_out:
        out = export_hf_slices(ROOT, report, args.hf_out, args.hf_org, args.hf_repo)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    print(json.dumps({k: v for k, v in report.items() if k != "buckets"}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
