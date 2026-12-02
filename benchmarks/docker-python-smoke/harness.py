"""Tiny container contract fixture used to exercise the Docker runner."""
import json
from pathlib import Path

task = json.loads(Path("/input/task.json").read_text())
payload = task.get("payload", {})
result = {"task_id": task["task_id"], "echo": payload, "status": "ok"}
Path("/output/result.json").write_text(json.dumps(result, sort_keys=True))
Path("/output/trace.jsonl").write_text(json.dumps({"event": "fixture_complete"}) + "\n")
