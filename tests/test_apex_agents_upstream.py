"""Unit tests for apex-agents-upstream (offline workspace sandbox, fetch.py, deliverable grading)."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

from dynbench.adapters.benchmarks.container import ContainerTaskRecord
from dynbench.benchmarks.base import RunContext, sha
from dynbench.benchmarks.kinds.composed import Composed
from dynbench.core.models import ModelResponse
from dynbench.execution.docker import DockerTask

ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = ROOT / "benchmarks" / "apex-agents-upstream"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "apex-agents-upstream.json"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _minimal_docx(text: str) -> bytes:
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            f"<w:document {w}><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>",
        )
    return buf.getvalue()


class ApexAgentsEnvTests(unittest.TestCase):
    def setUp(self):
        script_grader_dir = str(ROOT / "benchmarks" / "script-grader")
        if script_grader_dir not in sys.path:
            sys.path.insert(0, script_grader_dir)
        self.env_mod = _load_module("apex_env_test", BENCH_DIR / "env.py")
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.world_zip = base / "world.zip"
        self.task_files = base / "task_files"
        self.output_dir = base / "output"
        self.task_files.mkdir()
        (self.task_files / "Attachment.txt").write_text("Form 2553 filed Feb 19, 2019 in Wisconsin.", encoding="utf-8")

        mbox_data = (
            "From alice@example.com Mon Jan 01 00:00:00 2025\n"
            "From: Alice <alice@example.com>\n"
            "To: Bob <bob@example.com>\n"
            "Subject: Tariff Update\n"
            "Date: Mon, 01 Jan 2025 10:00:00 +0000\n\n"
            "Tariffs increased by 30 percent effective July 20.\n"
        )
        ics_data = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "SUMMARY:Board Tariff Review\r\n"
            "DTSTART:20250721T150000Z\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        chat_data = json.dumps({"messages": [{"creator": {"name": "Alice"}, "text": "Check Section 14"}]})
        with zipfile.ZipFile(self.world_zip, "w") as zf:
            zf.writestr("filesystem/Legal/MSA.docx", _minimal_docx("Section 14 Force Majeure threshold is 25 percent."))
            zf.writestr("filesystem/Notes/readme.txt", "Summit Filing Solutions corporate summary.")
            zf.writestr(".apps_data/mail/Mail/all.mbox", mbox_data)
            zf.writestr(".apps_data/chat/Google Chat/Groups/DM team/messages.json", chat_data)
            zf.writestr(".apps_data/calendar/Calendar/main.ics", ics_data)

    def tearDown(self):
        self.tmp.cleanup()

    def test_workspace_apps_and_deliverables(self):
        env = self.env_mod.Environment(
            {
                "environment": {
                    "world_zip_path": str(self.world_zip),
                    "task_files_dir": str(self.task_files),
                    "output_dir": str(self.output_dir),
                }
            }
        )
        top = json.loads(env.call("list_files", {}))
        self.assertIn("task_files/Attachment.txt", top["entries"])
        self.assertIn("filesystem/Legal/", top["entries"])

        docx_txt = env.call("read_file", {"path": "filesystem/Legal/MSA.docx"})
        self.assertIn("Force Majeure threshold is 25 percent", docx_txt)

        att_txt = env.call("read_file", {"path": "task_files/Attachment.txt"})
        self.assertIn("Wisconsin", att_txt)

        search = json.loads(env.call("search_files", {"query": "25 percent"}))
        self.assertTrue(any(h["path"] == "filesystem/Legal/MSA.docx" for h in search["hits"]))

        emails = json.loads(env.call("list_emails", {"query": "tariff"}))
        self.assertEqual(emails["returned"], 1)
        em = json.loads(env.call("read_email", {"email_id": 0}))
        self.assertIn("30 percent", em["body"])

        chats = json.loads(env.call("list_chats", {}))
        self.assertEqual(chats["channels"], ["DM team"])
        ch = json.loads(env.call("read_chat", {"channel": "DM team"}))
        self.assertIn("Section 14", json.dumps(ch))

        cal = json.loads(env.call("list_calendar_events", {}))
        self.assertEqual(cal["count"], 1)
        self.assertEqual(cal["events"][0]["SUMMARY"], "Board Tariff Review")

        py_out = env.call("run_python", {"code": "print(25 + 5)"})
        self.assertEqual(py_out.strip(), "30")

        env.call("write_file", {"path": "memo.md", "content": "# Analysis\nForce majeure applies."})
        state = env.state()
        self.assertEqual(state["deliverable_count"], 1)
        self.assertIn("Force majeure applies.", state["deliverables"]["memo.md"])

        with self.assertRaises(ValueError):
            env.call("write_file", {"path": "../../escape.txt", "content": "bad"})

    def test_run_python_subprocess_isolation_and_symlink_rejection(self):
        env = self.env_mod.Environment(
            {
                "environment": {
                    "world_zip_path": str(self.world_zip),
                    "task_files_dir": str(self.task_files),
                    "output_dir": str(self.output_dir),
                }
            }
        )
        # sys.exit(0) must only terminate the isolated child subprocess, never the tool server.
        out_exit = env.call("run_python", {"code": "import sys; print('before-exit'); sys.exit(0)"})
        self.assertIn("before-exit", out_exit)

        # Direct fd 1 writes must stay captured inside the child pipe, never corrupting parent stdout.
        out_fd1 = env.call("run_python", {"code": "import os; os.write(1, b'raw-fd1-bytes\\n')"})
        self.assertIn("raw-fd1-bytes", out_fd1)

        # Symlinked deliverables (whether created by run_python or directly) must be ignored by state() and blocked by read_file().
        outside_secret = Path(self.tmp.name) / "secret.txt"
        outside_secret.write_text("TOP_SECRET_DATA", encoding="utf-8")
        env.call(
            "run_python",
            {
                "code": (
                    "import os, pathlib\n"
                    f"os.symlink({str(outside_secret)!r}, os.path.join(OUTPUT_DIR, 'leak.txt'))\n"
                    "pathlib.Path(OUTPUT_DIR, 'legit.txt').write_text('LEGIT_RESULT', encoding='utf-8')\n"
                )
            },
        )
        state = env.state()
        self.assertEqual(list(state["deliverables"].keys()), ["legit.txt"])
        self.assertNotIn("leak.txt", state["deliverables"])
        with self.assertRaises(ValueError):
            env.call("read_file", {"path": "output/leak.txt"})


class ApexAgentsFetchAndContractTests(unittest.TestCase):
    def test_fetch_row_and_entry_pins(self):
        fetch_mod = _load_module("apex_fetch_test", BENCH_DIR / "fetch.py")
        manifest = json.loads((BENCH_DIR / "asset_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["worlds"]), 33)
        self.assertEqual(len(manifest["task_files"]), 141)
        self.assertEqual(len(manifest["gold_files"]), 58)

        sample_world_id = next(iter(manifest["worlds"]))
        sample_tf_tid = next(iter(manifest["task_files"]))
        row = fetch_mod.build_task_row(
            {
                "task_id": sample_tf_tid,
                "task_name": "Sample_01",
                "world_id": sample_world_id,
                "domain": "Law",
                "prompt": "Analyze the attached agreement.",
                "expected_output": "message_in_console",
                "gold_response": "Yes, the clause applies.",
                "gold_response_type": "text",
                "rubric": [{"verifier_id": "v1", "criteria": "States Yes"}],
            },
            {"world_name": "Law World", "world_description": "Legal advisory world.", "domain": "Law"},
            manifest,
        )
        self.assertEqual(row["task_id"], f"apex-agents:{sample_tf_tid}")
        self.assertIn("world_zip", row["payload"]["_assets"])
        self.assertTrue(len(row["payload"]["task_file_mounts"]) >= 1)
        self.assertEqual([c["expected"] for c in row["reference"]["call_controls"]], [True, False])

        entry_doc = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
        entry = entry_doc["catalog"]
        self.assertNotIn("t0-probe", entry["tags"])
        self.assertEqual(entry["tasks"], "data/benchmarks/apex-agents-upstream/tasks.jsonl")
        self.assertFalse((BENCH_DIR / "tasks.jsonl").exists())

        env_sha = hashlib.sha256((BENCH_DIR / "env.py").read_bytes()).hexdigest()
        self.assertEqual(entry["composition"]["interaction"]["environment"]["sha256"], env_sha)
        source = json.loads((BENCH_DIR / "source.json").read_text(encoding="utf-8"))
        self.assertEqual(source["tasks_count"], 480)
        self.assertEqual(source["tasks_sha256"], entry["data_recipe"]["sha256"])

    def test_composed_grade_deliverables_excludes_raw_tool_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tpl = root / "rubric.txt"
            tpl.write_text("Criteria:\n{rubric}\nAnswer:\n{predicted_answer}", encoding="utf-8")
            tpl_sha = sha(tpl.read_bytes())
            env_py = root / "env.py"
            env_py.write_text("class Environment:\n    tools = []\n", encoding="utf-8")
            env_sha = sha(env_py.read_bytes())

            seen_prompts: list[str] = []

            class FakeJudge:
                def generate(self, task_input, spec, idx):
                    seen_prompts.append(task_input.question)
                    ok = "Amendment Section 2.3" in task_input.question and "RAW_DOC_NOISE" not in task_input.question
                    return ModelResponse(json.dumps([ok]), "fake-judge", {}, "stop")

            ctx = RunContext(root, root / "state")
            ctx.judge = SimpleNamespace(
                adapter=FakeJudge(),
                describe=lambda: {"model": "fake-judge"},
                endpoint=SimpleNamespace(config_id="fake-judge", model_name="fake-judge"),
            )
            kind = Composed()
            entry = {
                "benchmark_id": "test-apex-deliv",
                "task_kind": "composed",
                "tasks": "tasks.jsonl",
                "roles": {"judge": {"needs": ["text"]}},
                "composition": {
                    "inputs": {"template": "{question}"},
                    "interaction": {
                        "type": "tools",
                        "environment": {"source": "file:env.py", "sha256": env_sha},
                        "grade_deliverables": True,
                    },
                    "answer": {"extract": "whole"},
                    "grader": {
                        "type": "rubric-judge",
                        "mode": "batch",
                        "text_key": "criteria",
                        "template": {"source": "file:rubric.txt", "sha256": tpl_sha},
                        "threshold": 1.0,
                    },
                },
            }
            kind.check_entry(root, entry)
            rec = ContainerTaskRecord(
                DockerTask("t1", {"question": "Draft amendment"}, source_revision="r"),
                {"rubrics": [{"criteria": "Amends Section 2.3"}]},
            )
            res = {
                "final_text": "See output/amendment.docx.",
                "transcript": "[TOOL_RESULT read_file]\nRAW_DOC_NOISE\n[ASSISTANT]\nSee output/amendment.docx.",
                "state": {"deliverables": {"amendment.docx": "Amendment Section 2.3 requires pro rata distributions."}},
                "trace": [],
            }
            out = kind._grade_episode(ctx, entry, rec, entry["composition"], res)
            self.assertTrue(out["passed"])
            self.assertIn("[DELIVERED_FILES]", seen_prompts[-1])
            self.assertNotIn("RAW_DOC_NOISE", seen_prompts[-1])

            # Empty final_text + empty deliverables fails deterministically without calling judge
            empty_out = kind._grade_episode(
                ctx, entry, rec, entry["composition"], {"final_text": "", "state": {"deliverables": {}}, "trace": []}
            )
            self.assertFalse(empty_out["passed"])
            self.assertEqual(empty_out["extraction_status"], "no_final_answer")


if __name__ == "__main__":
    unittest.main()
