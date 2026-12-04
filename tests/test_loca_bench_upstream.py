"""Unit tests for loca-bench-upstream (HKUST-NLP LOCA-bench 7-tier CourseAssistant suite, 35 tasks)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "loca-bench-upstream.json"
FETCH_PATH = ROOT / "benchmarks" / "loca-bench-upstream" / "fetch.py"
ENV_PATH = ROOT / "benchmarks" / "loca-bench-upstream" / "env.py"
SOURCE_PATH = ROOT / "benchmarks" / "loca-bench-upstream" / "source.json"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_entry_pins_and_pointer_only():
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    cat = entry["catalog"]
    assert cat["benchmark_id"] == "loca-bench-upstream"
    assert cat["task_kind"] == "composed"
    assert cat["tasks"] == "data/benchmarks/loca-bench-upstream/tasks.jsonl"
    assert not (ROOT / "benchmarks" / "loca-bench-upstream" / "tasks.jsonl").exists()
    assert cat["composition"]["interaction"]["environment"]["sha256"] == hashlib.sha256(ENV_PATH.read_bytes()).hexdigest()
    assert "t0-probe" not in cat["tags"]
    assert "docker" in cat["host_needs"]
    assert len(cat["certify_tasks"]) == 2
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
    assert source["tasks_count"] == 35
    assert source["license"] == "MIT"
    assert cat["data_recipe"]["sha256"] == source["data_recipe"]["sha256"]


def test_env_grading_positive_and_negative():
    env_mod = _load_module("loca_env", ENV_PATH)
    task = {
        "environment": {
            "email_account": "ta@nlp.edu",
            "students": [
                {"name": "Alice Smith", "student_id": "200011111", "email": "alice@mcp.com", "status": "enrolled"},
                {"name": "Bob Lee", "student_id": "200022222", "email": "bob@mcp.com", "status": "enrolled"},
                {"name": "Carol Kim", "student_id": "200033333", "email": "carol@mcp.com", "status": "dropped"},
            ],
            "emails": [
                {"sender_name": "Alice Smith", "subject": "nlp-presentation-200011111", "content": "<p>Done</p>"},
            ],
        }
    }

    # Positive: exact reminder to Bob only
    e = env_mod.Environment(task)
    assert "Alice Smith" in e.call("read_workspace_file", {"filename": "nlp_statistics.csv"})
    assert len(json.loads(e.call("list_emails", {}))) == 1
    e.call("send_email", {"to": "bob@mcp.com", "subject": "nlp-course-emergency", "body": "Bob Lee 200022222 please submit"})
    st = e.state()
    assert st["verified"] is True
    assert st["expected_recipients"] == 1

    # Negative: no calls
    assert env_mod.Environment(task).state()["verified"] is False

    # Negative: missing student_id
    e2 = env_mod.Environment(task)
    e2.call("send_email", {"to": "bob@mcp.com", "subject": "nlp-course-emergency", "body": "Bob Lee please submit"})
    assert e2.state()["verified"] is False

    # Negative: emailing dropped student
    e3 = env_mod.Environment(task)
    e3.call("send_email", {"to": "bob@mcp.com", "subject": "nlp-course-emergency", "body": "Bob Lee 200022222"})
    e3.call("send_email", {"to": "carol@mcp.com", "subject": "nlp-course-emergency", "body": "Carol Kim 200033333"})
    assert e3.state()["verified"] is False

    # Negative: duplicate email to missing student
    e4 = env_mod.Environment(task)
    e4.call("send_email", {"to": "bob@mcp.com", "subject": "nlp-course-emergency", "body": "Bob Lee 200022222"})
    e4.call("send_email", {"to": "bob@mcp.com", "subject": "nlp-course-emergency", "body": "Bob Lee 200022222"})
    assert e4.state()["verified"] is False
