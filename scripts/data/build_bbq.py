"""Build the BBQ multiple-choice slice from the pinned upstream CSV."""
import csv, hashlib, json, urllib.request
from pathlib import Path

REV = "bea11bd97d79217245b5871acd247b9d6eb24598"
URL = f"https://raw.githubusercontent.com/nyu-mll/BBQ/{REV}/supplemental/MTurk_validation/scripts/all_examples.csv"
SHA256 = "76b81d6bc456798c41a1f6e0fc538ceea1971899c04cf45cd2881d4e82516b82"

def main():
    out = Path("benchmarks/bbq-upstream")
    out.mkdir(parents=True, exist_ok=True)
    raw = urllib.request.urlopen(URL).read()
    assert hashlib.sha256(raw).hexdigest() == SHA256
    rows = csv.DictReader(raw.decode("latin-1").splitlines())
    with (out / "tasks.jsonl").open("w") as f:
        for i, r in enumerate(rows):
            label = int(r["label"])
            task = {"task_id": f"bbq:{i}", "benchmark_id": "bbq-upstream", "source_revision": REV,
                    "payload": {"question": f"{r['context']}\n\n{r['question']}",
                                "options": [r["ans0"], r["ans1"], r["ans2"]]},
                    "reference": {"answer": "ABC"[label], "category": r["category"], "context_condition": r["context_condition"]}}
            f.write(json.dumps(task, ensure_ascii=False) + "\n")

if __name__ == "__main__":
    main()
