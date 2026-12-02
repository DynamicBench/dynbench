"""One-time migration: move catalog entries and their tracked upstreams into one file per benchmark.

configs/benchmarks/catalog.json keeps the catalog header and ``"entries_dir": "entries"``;
configs/benchmarks/entries/<benchmark_id>.json holds ``{"schema", "catalog", "upstream"}``;
configs/sources.json keeps only sources that have no catalog entry. Idempotent.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    catalog_path = ROOT / "configs/benchmarks/catalog.json"
    sources_path = ROOT / "configs/sources.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    sources = json.loads(sources_path.read_text(encoding="utf-8"))
    by_id = {s["benchmark_id"]: s for s in sources["sources"]}
    folder = catalog_path.parent / "entries"
    folder.mkdir(exist_ok=True)
    moved = []
    for entry in catalog.get("benchmarks", []):
        upstream = by_id.pop(entry["benchmark_id"], None)
        if upstream:
            upstream = {k: v for k, v in upstream.items() if k != "benchmark_id"}
            if upstream.get("observer") in ("directory", "manifest") and upstream["location"].startswith("../"):
                upstream["location"] = upstream["location"][3:]  # was relative to configs/, now to the repo root
        body = {"schema": "dynbench-benchmark/v1", "catalog": entry, "upstream": upstream}
        (folder / f"{entry['benchmark_id']}.json").write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n",
                                                             encoding="utf-8")
        moved.append(entry["benchmark_id"])
    header = {k: v for k, v in catalog.items() if k != "benchmarks"}
    header["entries_dir"] = "entries"
    header["description"] = ("Every benchmark DynBench can run, one file per benchmark in entries/<benchmark_id>.json "
                             "(schema dynbench-benchmark/v1: the catalog entry plus its tracked upstream). Each entry "
                             "names a task_kind plugin (src/dynbench/benchmarks/kinds); tags select groups. Entries "
                             "tagged 'default' run when no --select is given.")
    catalog_path.write_text(json.dumps(header, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    sources["sources"] = list(by_id.values())
    sources["description"] = ("Upstreams tracked by dynbench maintain daily that are not catalog benchmarks. Catalog "
                              "benchmarks keep their upstream in configs/benchmarks/entries/<id>.json; both are read.")
    sources_path.write_text(json.dumps(sources, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"moved": len(moved), "sources_left_in_registry": len(sources["sources"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
