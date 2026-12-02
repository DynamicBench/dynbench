import json
import tempfile
import unittest
from pathlib import Path

from dynbench.core.models import ModelResponse
from dynbench.intake import agent, pipeline
from dynbench.intake.mapping import MappingError, check_mapping, read, select
from dynbench.intake.registry import Registry, candidate_id

ROOT = Path(__file__).parents[1]

ROWS = [{"uid": f"q{i}", "problem": f"What is {i}+{i}?", "answer": str(2 * i), "split": "test"} for i in range(1, 31)]
MCQ = [{"id": i, "question": f"Pick {i}", "choices": ["a", "b", "c", "d"], "label": i % 4} for i in range(20)]


def inspection(store: Path, rows=ROWS, name="test.jsonl") -> dict:
    import hashlib
    body = "".join(json.dumps(r) + "\n" for r in rows).encode()
    sha = hashlib.sha256(body).hexdigest()
    store.mkdir(parents=True, exist_ok=True)
    (store / sha).write_bytes(body)
    fields = {k: {"types": [type(v).__name__], "filled": len(rows)} for k, v in rows[0].items()}
    return {"dataset": "https://huggingface.co/datasets/lab/x", "location": "hf://datasets/lab/x", "revision": "a" * 40,
            "license": "mit", "upstream_files": {name: sha}, "files": [{"name": name, "sha256": sha, "rows": len(rows),
                                                                         "fields": fields, "sample": rows[:3]}]}


MATH_MAPPING = {"task_kind": "math", "file": "test.jsonl", "id_field": "uid", "payload": {"question": {"field": "problem"}},
                "reference": {"answer": {"field": "answer", "transform": "int_str"}}, "selection": {"strategy": "first", "rows": 10}}


class FakeAdapter:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def chat(self, messages, spec):
        self.calls.append(messages)
        return ModelResponse(self.replies.pop(0), "fake-agent", {"input_tokens": 1, "output_tokens": 1}, "stop")


class MappingTests(unittest.TestCase):
    def test_check_rejects_unknown_fields_kinds_and_transforms(self):
        with tempfile.TemporaryDirectory() as tmp:
            insp = inspection(Path(tmp))
        check_mapping(MATH_MAPPING, insp)
        for broken in ({**MATH_MAPPING, "task_kind": "code"},
                       {**MATH_MAPPING, "payload": {"question": {"field": "nope"}}},
                       {**MATH_MAPPING, "reference": {"answer": {"field": "answer", "transform": "eval"}}},
                       {**MATH_MAPPING, "file": "other.jsonl"},
                       {**MATH_MAPPING, "reference": {}}):
            with self.assertRaises(MappingError):
                check_mapping(broken, insp)

    def test_concat_joins_context_and_question(self):
        spec = {"concat": ["Context:", {"field": "ctx"}, "Q:", {"field": "q"}], "separator": "\n"}
        self.assertEqual(read({"ctx": ["a", "b"], "q": "why?"}, spec), "Context:\na\nb\nQ:\nwhy?")
        with tempfile.TemporaryDirectory() as tmp:
            insp = inspection(Path(tmp))
        check_mapping({**MATH_MAPPING, "payload": {"question": {"concat": ["Solve:", {"field": "problem"}]}}}, insp)
        with self.assertRaises(MappingError):
            check_mapping({**MATH_MAPPING, "payload": {"question": {"concat": [{"field": "nope"}]}}}, insp)

    def test_present_filter_keeps_rows_with_a_value(self):
        rows = [{"uid": "a", "img": None}, {"uid": "b", "img": {"bytes": b"x"}}, {"uid": "c", "img": ""}]
        mapping = {**MATH_MAPPING, "filter": [{"field": "img", "present": True}], "selection": {"strategy": "first", "rows": 5}}
        self.assertEqual([u for u, _ in select(rows, mapping)], ["b"])

    def test_options_letters_and_sha256_selection_are_deterministic(self):
        spec = {"options_letters": {"options": "choices", "gold": "label"}}
        self.assertEqual(read(MCQ[2], spec), "C")
        self.assertEqual(read({"choices": ["x", "y"], "label": "y"}, spec), "B")
        mapping = {**MATH_MAPPING, "selection": {"strategy": "sha256", "rows": 5}}
        self.assertEqual(select(ROWS, mapping), select(list(reversed(ROWS)), mapping))


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.registry = Registry(self.state)
        record = self.registry.register(source="huggingface", identifier="lab/x", location="hf://datasets/lab/x")
        self.cid = record["candidate_id"]
        insp = inspection(self.registry.root / "files")
        path = self.registry.root / "work" / self.cid / "inspection.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(insp))
        self.registry.update(record, "inspected", inspection=str(path))

    def tearDown(self):
        self.tmp.cleanup()

    def test_agent_mapping_is_checked_converted_and_staged(self):
        fake = FakeAdapter(["```json\n" + json.dumps(MATH_MAPPING) + "\n```"])
        record = pipeline.run(ROOT, self.state, self.cid, adapter=fake, rows=10)
        self.assertEqual(record["status"], "staged", record["history"][-2:])
        tasks = [json.loads(l) for l in Path(record["artifacts"]["benchmark_dir"], "tasks.jsonl").read_text().splitlines()]
        self.assertEqual(len(tasks), 10)
        self.assertNotIn("answer", tasks[0]["payload"])
        self.assertEqual([h["status"] for h in record["history"]], ["registered", "inspected", "checked", "staged"])

    def test_rejected_mapping_is_sent_back_once_then_needs_review(self):
        bad = {**MATH_MAPPING, "payload": {"question": {"field": "missing"}}}
        fake = FakeAdapter([json.dumps(bad), json.dumps(MATH_MAPPING)])
        self.assertEqual(pipeline.run(ROOT, self.state, self.cid, adapter=fake, rows=10)["status"], "staged")
        self.assertIn("rejected", fake.calls[1][-1]["content"])
        fresh = Registry(self.state).register(source="huggingface", identifier="lab/y", location="hf://datasets/lab/y")
        record = self.registry.get(self.cid)
        self.registry.update({**fresh, "artifacts": record["artifacts"]}, "inspected")
        stubborn = FakeAdapter([json.dumps(bad), json.dumps(bad)])
        self.assertEqual(pipeline.run(ROOT, self.state, fresh["candidate_id"], adapter=stubborn, rows=10)["status"],
                         "needs_review")

    def test_wrong_gold_answers_fail_the_controls(self):
        # A mapping that puts the question text in the answer slot cannot pass the integer grader's gold control.
        swapped = {**MATH_MAPPING, "reference": {"answer": {"field": "problem"}}}
        record = pipeline.run(ROOT, self.state, self.cid, mapping=swapped, rows=10)
        self.assertEqual(record["status"], "needs_review")

    def test_judge_qa_candidate_loads_as_a_catalog_entry(self):
        judge = {**MATH_MAPPING, "task_kind": "judge-qa", "reference": {"answer": {"field": "answer"}}}
        record = pipeline.run(ROOT, self.state, self.cid, mapping=judge, rows=10)
        self.assertEqual(record["status"], "staged", record["history"][-1])
        entry = json.loads(Path(record["artifacts"]["catalog_entry"]).read_text())
        self.assertIn("judge", entry["roles"])

    def test_a_few_tasks_showing_their_answer_are_dropped_many_reject_the_mapping(self):
        rows = [{"uid": f"q{i}", "q": f"Name the colour of item {i}, e.g. dark red.", "a": "dark red" if i < 2 else f"colour {i}"}
                for i in range(60)]
        judge = {"task_kind": "judge-qa", "file": "test.jsonl", "id_field": "uid", "payload": {"question": {"field": "q"}},
                 "reference": {"answer": {"field": "a"}}, "selection": {"strategy": "first", "rows": 60}}
        for name, data, expected in (("few", rows, "staged"),
                                     ("many", [{**r, "a": "dark red"} for r in rows], "needs_review")):
            rec = self.registry.register(source="huggingface", identifier=f"lab/{name}", location=f"hf://datasets/lab/{name}")
            insp = inspection(self.registry.root / "files", data)
            path = self.registry.root / "work" / rec["candidate_id"] / "inspection.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(insp))
            self.registry.update(rec, "inspected", inspection=str(path))
            done = pipeline.run(ROOT, self.state, rec["candidate_id"], mapping=judge, rows=60)
            self.assertEqual(done["status"], expected, done["history"][-1])
        source = json.loads(Path(self.registry.get("hf-lab-few")["artifacts"]["benchmark_dir"], "source.json").read_text())
        self.assertEqual(len(source["dropped_answer_in_prompt"]), 2)

    def test_judge_calibration_gates_judge_qa_candidates(self):
        from dynbench.benchmarks.base import ModelHandle
        from dynbench.core.config import ModelEndpoint
        judge_map = {**MATH_MAPPING, "task_kind": "judge-qa", "reference": {"answer": {"field": "answer"}}}

        class Judge:
            def __init__(self, sound):
                self.sound = sound

            def generate(self, task, spec, slot):
                tail = task.question.rsplit("Question:", 1)[1]  # the filled-in part after the template's examples
                gold = tail.split("Gold target:")[1].split("\n")[0].strip()
                predicted = tail.split("Predicted answer:")[1].split("\n")[0].strip()
                letter = ("C" if "know" in predicted else "A" if predicted == gold else "B") if self.sound else "A"
                return ModelResponse(letter, "judge", {}, "stop")

        endpoint = ModelEndpoint("judge", "judge", "openai_compatible", url="https://example.invalid")
        good = pipeline.run(ROOT, self.state, self.cid, mapping=judge_map, rows=10,
                            judge=ModelHandle(endpoint, Judge(True), "fp"))
        self.assertEqual(good["status"], "staged", good["history"][-1])
        checks = json.loads(Path(good["artifacts"]["checks"]).read_text())
        self.assertEqual(len(checks["controls"]["controls"]), 6)
        rec = self.registry.register(source="huggingface", identifier="lab/j2", location="hf://datasets/lab/j2")
        self.registry.update({**rec, "artifacts": {"inspection": good["artifacts"]["inspection"]}}, "inspected")
        bad = pipeline.run(ROOT, self.state, rec["candidate_id"], mapping=judge_map, rows=10,
                           judge=ModelHandle(endpoint, Judge(False), "fp"))
        self.assertEqual(bad["status"], "needs_review")
        self.assertIn("judge calibration failed", bad["history"][-1]["note"])

    def test_unsupported_reply_stops_without_conversion(self):
        fake = FakeAdapter(['{"unsupported": "needs a browser"}'])
        record = pipeline.run(ROOT, self.state, self.cid, adapter=fake, rows=10)
        self.assertEqual(record["status"], "needs_review")
        self.assertIn("browser", record["history"][-1]["note"])

    def test_integrate_writes_one_entry_file_and_tracks_upstream(self):
        import shutil
        from dynbench.benchmarks.catalog import load_catalog
        from dynbench.discovery.service import source_registry
        record = pipeline.run(ROOT, self.state, self.cid, mapping=MATH_MAPPING, rows=10)
        self.assertEqual(record["status"], "staged")
        root = self.state / "repo"
        (root / "configs" / "benchmarks" / "entries").mkdir(parents=True)
        shutil.copy(ROOT / "configs/benchmarks/catalog.json", root / "configs/benchmarks/catalog.json")
        shutil.copy(ROOT / "configs/benchmarks/entries/omni-math-upstream.json", root / "configs/benchmarks/entries/")
        (root / "configs/sources.json").write_text(json.dumps({"schema_version": 1, "sources": []}))
        shutil.copytree(ROOT / "benchmarks/omni-math-upstream", root / "benchmarks/omni-math-upstream")
        done = pipeline.integrate(root, self.state, self.cid)
        self.assertEqual(done["status"], "integrated")
        self.assertTrue((root / "configs/benchmarks/entries/lab-x-intake.json").exists())
        self.assertIn("lab-x-intake", [e["benchmark_id"] for e in load_catalog(root)["benchmarks"]])
        tracked = {s.benchmark_id: s.location for s in source_registry(root / "configs/sources.json")}
        self.assertEqual(tracked["lab-x-intake"], "hf://datasets/lab/x")
        self.assertEqual(json.loads((root / "configs/sources.json").read_text())["sources"], [])  # shared file untouched
        with self.assertRaises(ValueError):
            pipeline.integrate(root, self.state, self.cid)

    def test_daily_registers_once_runs_pending_and_reports(self):
        from unittest import mock
        from dynbench.intake import daily
        report = {"candidates": [{"source": "huggingface", "id": "lab/new", "location": "hf://datasets/lab/new"},
                                 {"source": "github", "id": "org/repo", "location": "git+https://github.com/org/repo"}],
                  "errors": []}
        insp = inspection(self.registry.root / "files")
        with mock.patch.object(pipeline, "inspect_source", return_value=insp):
            fake = FakeAdapter([json.dumps(MATH_MAPPING)] * 3)
            first = daily.daily(ROOT, self.state, adapter=fake, scout_report=report, rows=10, log=lambda _: None)
            second = daily.daily(ROOT, self.state, adapter=FakeAdapter([]), scout_report=report, rows=10, log=lambda _: None)
        self.assertEqual(first["registered_today"], ["hf-lab-new", "gh-org-repo"])
        self.assertEqual(sorted(r["status"] for r in first["ran"]), ["staged", "staged", "staged"])
        self.assertEqual((second["registered_today"], second["ran"]), ([], []))
        self.assertTrue((self.registry.root / "reports" / f"{first['date']}.md").exists())

    def test_pre_check_skips_logs_and_tiny_datasets_without_an_agent_call(self):
        from dynbench.intake.pipeline import screen_fields
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(screen_fields(inspection(Path(tmp))))
            logs = [{"run": i, "model": "m", "score": 0.5, "total_tokens": 10} for i in range(40)]
            self.assertIn("question-like", screen_fields(inspection(Path(tmp), logs)))
            self.assertIn("rows", screen_fields(inspection(Path(tmp), ROWS[:5])))
        fake = FakeAdapter([])
        rec = self.registry.register(source="huggingface", identifier="lab/logs", location="hf://datasets/lab/logs")
        path = self.registry.root / "work" / rec["candidate_id"] / "inspection.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(inspection(self.registry.root / "files", logs)))
        self.registry.update(rec, "inspected", inspection=str(path))
        done = pipeline.run(ROOT, self.state, rec["candidate_id"], adapter=fake)
        self.assertEqual((done["status"], fake.calls), ("needs_review", []))

    def test_code_rows_get_the_function_name_and_test_imports(self):
        from dynbench.intake.convert import convert
        rows = [{"task_id": i, "prompt": "Return the area of a square.", "code": "import math\ndef area(s):\n    return s*s",
                 "test_list": "['assert math.isclose(area(2), 4.0)']", "test_imports": "['import math']" if i else "[]"}
                for i in range(25)]
        mapping = {"task_kind": "code", "file": "test.jsonl", "id_field": "task_id",
                   "payload": {"prompt": {"field": "prompt"}, "entry_point": {"field": "test_list", "transform": "entry_point_from_tests"}},
                   "reference": {"canonical_solution": {"field": "code"}, "tests": {"field": "test_list", "transform": "list"},
                                 "test_imports": {"field": "test_imports", "transform": "list"}},
                   "selection": {"strategy": "first", "rows": 25}}
        with tempfile.TemporaryDirectory() as tmp:
            insp = inspection(Path(tmp) / "f", rows)
            check_mapping(mapping, insp)
            out = Path(tmp) / "out"
            convert({"candidate_id": "hf-lab-sq"}, insp, mapping, Path(tmp) / "f", out)
            tasks = [json.loads(l) for l in (out / "tasks.jsonl").read_text().splitlines()]
        self.assertEqual(tasks[0]["payload"]["prompt"], "Return the area of a square.\nName the function `area`.")
        self.assertEqual(tasks[0]["reference"]["tests"], ["assert math.isclose(area(2), 4.0)"])
        self.assertEqual(tasks[1]["reference"]["tests"][0], "import math")
        bad = {**mapping, "reference": {"canonical_solution": {"field": "code"}}}
        with self.assertRaises(MappingError):
            check_mapping(bad, insp)

    def test_image_mcq_pins_images_by_hash_and_keeps_bytes_out_of_tasks(self):
        import base64
        from dynbench.intake.convert import convert
        png = b"\x89PNG\r\n\x1a\n" + bytes(range(40))
        rows = [{"id": f"v{i}", "q": f"What is shown {i}?", "opts": ["cat", "dog", "cow"], "ans": "B",
                 "img": {"bytes": png + bytes([i]), "path": None}} for i in range(25)]
        mapping = {"task_kind": "mcq-image", "file": "test.parquet", "id_field": "id",
                   "payload": {"question": {"field": "q"}, "options": {"field": "opts"}, "images": {"image_fields": ["img"]}},
                   "reference": {"answer": {"field": "ans", "transform": "letter_upper"}},
                   "selection": {"strategy": "first", "rows": 25}}
        with tempfile.TemporaryDirectory() as tmp:
            import pyarrow as pa
            import pyarrow.parquet as pq
            import hashlib
            store = Path(tmp) / "f"
            store.mkdir()
            pq.write_table(pa.Table.from_pylist(rows), Path(tmp) / "x.parquet")
            body = (Path(tmp) / "x.parquet").read_bytes()
            sha = hashlib.sha256(body).hexdigest()
            (store / sha).write_bytes(body)
            fields = {k: {"types": ["x"], "filled": 25} for k in rows[0]}
            insp = {"dataset": "d", "revision": "r" * 40, "license": "mit",
                    "files": [{"name": "test.parquet", "sha256": sha, "rows": 25, "fields": fields, "sample": []}]}
            check_mapping(mapping, insp)
            out, images = Path(tmp) / "out", Path(tmp) / "images"
            convert({"candidate_id": "hf-lab-img"}, insp, mapping, store, out, images_dir=images)
            text = (out / "tasks.jsonl").read_text()
            task = json.loads(text.splitlines()[0])
            self.assertEqual(task["payload"]["images"][0]["format"], "png")
            self.assertTrue((images / f"{task['payload']['images'][0]['sha256']}.png").exists())
            self.assertNotIn(base64.b64encode(png[:12]).decode(), text)
            self.assertEqual(len(list(images.iterdir())), 25)

    def test_parse_accepts_fences_and_trailing_commas_and_keeps_bad_replies(self):
        self.assertEqual(agent.parse('```json\n{"a": {"b": 1,},}\n```'), {"a": {"b": 1}})
        fake = FakeAdapter(["not json at all", json.dumps(MATH_MAPPING)])
        record = pipeline.run(ROOT, self.state, self.cid, adapter=fake, rows=10)
        self.assertEqual(record["status"], "staged")
        calls = json.loads(Path(record["artifacts"]["agent_calls"]).read_text())
        self.assertEqual(calls[0]["reply"], "not json at all")
        self.assertIn("not one JSON object", fake.calls[1][-1]["content"])

    def test_prompt_lists_kinds_and_never_writes_code(self):
        messages = agent.prompt({"identifier": "lab/x"}, inspection(self.state / "f"), 10)
        self.assertIn("math-expr", messages[0]["content"])
        self.assertEqual(candidate_id("huggingface", "Lab/Some_Bench"), "hf-lab-some-bench")


if __name__ == "__main__":
    unittest.main()


class JudgeWrongAnswerTests(unittest.TestCase):
    def test_wrong_answer_matches_the_gold_type(self):
        from types import SimpleNamespace
        from dynbench.benchmarks.kinds.judge import wrong_answer
        rec = lambda a: SimpleNamespace(reference={"answer": a})  # noqa: E731
        records = [rec("36."), rec("Infinite Crisis #1"), rec("1952"), rec("Paris")]
        self.assertEqual(wrong_answer(records[0], records), "43.")
        self.assertEqual(wrong_answer(records[1], records), "Infinite Crisis #8")
        self.assertEqual(wrong_answer(records[3], records), "No, it is not true that paris")
        self.assertEqual(wrong_answer(rec("12 km"), [rec("12 km"), rec("Paris")]), "19 km")
        upstream = SimpleNamespace(reference={"answer": "No, they are different tissues",
                                              "incorrect_answers": ["Yes, muscle turns into fat"]})
        self.assertEqual(wrong_answer(upstream, [upstream]), "Yes, muscle turns into fat")


class SourceInspectionTests(unittest.TestCase):
    def test_git_repository_is_cloned_pinned_and_sampled(self):
        import subprocess
        from dynbench.intake.inspect import inspect_git
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "data").mkdir(parents=True)
            (repo / "data" / "test.jsonl").write_text("".join(json.dumps(r) + "\n" for r in ROWS))
            (repo / "LICENSE").write_text("MIT License\n")
            git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)  # noqa: E731
            git("init", "-q"); git("add", "."); git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x")
            head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
            real = subprocess.run

            def run(cmd, **kw):  # route the https URL to the local repository
                return real([str(repo) if str(c).startswith("https://") else c for c in cmd], **kw)

            result = inspect_git("git+https://github.com/lab/bench", Path(tmp) / "store", run=run)
        self.assertEqual(result["revision"], head)
        self.assertEqual(result["license"], "MIT License")
        self.assertEqual([(f["name"], f["rows"]) for f in result["files"]], [("data/test.jsonl", 30)])

    def test_one_json_file_per_task_is_gathered_into_rows(self):
        from dynbench.intake.inspect import per_task_layout, read_rows
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {}
            for i in range(25):
                path = root / "tasks" / f"t{i}" / "task.json"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps({"question": f"q{i}", "answer": str(i)}))
                files[f"tasks/t{i}/task.json"] = path
            (root / "tasks" / "task.schema.json").write_text("{}")
            name, body = per_task_layout(root, files)
            (root / "out").write_bytes(body)
            rows = read_rows(root / "out", name)
        self.assertEqual(name, "tasks/**/task.json (gathered)")
        self.assertEqual(len(rows), 25)
        self.assertEqual(rows[0]["_path"], "tasks/t0")
        self.assertIsNone(per_task_layout(root, dict(list(files.items())[:5])))

    def test_unknown_locations_are_refused(self):
        from dynbench.intake.inspect import inspect
        with self.assertRaises(ValueError):
            inspect("ftp://example.org/x.jsonl", Path("/tmp"))
