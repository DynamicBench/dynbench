"""Validate PR result files locally; never downloads artifacts or invokes a model."""
from pathlib import Path
from dynbench.core.contracts import identifier
from dynbench.core.io import read_json, write_json
from dynbench.selection.governance import load_collection
from dynbench.submissions.validation import LocalSubmissionVerifier

reports = []
for path in sorted(Path("submissions").rglob("*.json")):
    if path.stat().st_size > 20*1024*1024:
        raise SystemExit("Submission exceeds size limit")
    bundle = read_json(path)
    snapshot_id = identifier(bundle["snapshot_id"])
    snapshot = load_collection(Path("collections") / (snapshot_id + ".json"))
    reports.append(LocalSubmissionVerifier().validate(bundle, snapshot))
write_json(Path("dist/submission-checks.json"), {"reports": reports, "paid_model_calls": 0})
print(f"Validated {len(reports)} result files; zero paid model calls")
