"""Build the GraphWalks pinned, answerable slice."""
from __future__ import annotations
import hashlib, json, urllib.request
from pathlib import Path
import pyarrow.parquet as pq

REV = "be6cc6ecf9b4d495b07d1ff53d2a16598e90fed7"
SHA = "54036036c91d8e04bb2a5fcd9e36f8e2a852cacece5dfc2b1ee40e3a6182b516"
URL = f"https://huggingface.co/datasets/openai/graphwalks/resolve/{REV}/graphwalks_128k_and_shorter.parquet"
OUT = Path(__file__).resolve().parents[2] / "benchmarks" / "graphwalks-upstream"

def main() -> None:
    cache = OUT / ".upstream.parquet"
    cache.parent.mkdir(parents=True, exist_ok=True)
    if not cache.exists(): urllib.request.urlretrieve(URL, cache)
    data = cache.read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA: raise ValueError("upstream sha256 mismatch")
    table = pq.read_table(cache)
    rows = []
    for i, row in enumerate(table.to_pylist()):
        if not row.get("answer_nodes"): continue
        rows.append({"task_id": f"graphwalks-upstream:{i}", "benchmark_id": "graphwalks-upstream",
                     "source_revision": REV, "payload": {"question": row["prompt"]},
                     "reference": {"answer": row["answer_nodes"]}})
    text = "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in rows)
    (OUT / "tasks.jsonl").write_text(text)
    source = {"benchmark_id":"graphwalks-upstream", "dataset":"hf://datasets/openai/graphwalks",
              "revision":REV, "file":"graphwalks_128k_and_shorter.parquet", "file_sha256":SHA,
              "license":"MIT", "selection":{"rule":"rows from 128k_and_shorter with non-empty answer_nodes",
              "upstream_rows":table.num_rows,"dropped":table.num_rows-len(rows),"rows":len(rows)},
              "built_by":"scripts/data/build_graphwalks.py", "tasks_sha256":hashlib.sha256(text.encode()).hexdigest(),
              "task_count":len(rows)}
    (OUT / "source.json").write_text(json.dumps(source, indent=2)+"\n")
    cache.unlink()
    print(json.dumps(source["selection"]))
if __name__ == "__main__": main()
