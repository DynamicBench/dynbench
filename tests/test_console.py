"""`dynbench console`: API aggregation over a fixture repository and state directory, redaction, and the HTTP server."""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from dynbench.benchmarks import board, feeds
from dynbench.service.console import Console, describe_event, make_handler, redact, tail_lines

PLAN = """# 产品与推进计划

## 三、阶段计划与验收条件

状态：✅ 已完成并验证 · 🟡 部分完成 · ⬜ 未开始

### 阶段 A：本地跑通
- ✅ 第一项完成。
- 🟡 **A6 环境内化**：部分完成。
  验收：两题对齐。

### 阶段 B：可交付的包
| 项 | 状态 | 验收 |
|---|---|---|
| B1 打包 | ✅ | wheel 可装 |
| B2 发布 | ⬜ | 维护者确认 |
| B3 容器复用 | 不做（已测量） | 省得太少 |
| B4 skill | 🟢（已修订） | 试点后修订 |

## 四、执行顺序

1. 不算计划项。
"""

STATUS_DOC = """# 开发进度

## 已完成

### 数据
- [x] 一
- [x] 二

## TODO

### 调度
- [ ] 三
"""


def write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def make_repo(root: Path) -> None:
    write(root / "configs/benchmarks/catalog.json", {"entries_dir": "entries", "benchmarks": []})
    write(root / "benchmarks/toy/tasks.jsonl", '{"id": 1}\n{"id": 2}\n{"id": 3}\n')
    entry = {"benchmark_id": "toy-upstream", "task_kind": "math", "provenance": "upstream", "tasks": "benchmarks/toy/tasks.jsonl"}
    write(root / "configs/benchmarks/entries/toy-upstream.json", {"catalog": entry, "upstream": {"license": "MIT"}})
    write(root / "configs/capabilities.json", {"kinds": {"math": {"environment": "none", "harness": "text"}}})
    write(root / "configs/platforms/desktop.json", {"adapters": {}})
    write(root / "configs/benchmarks/tracker.json", {
        "stages": {"found": "已发现", "paper": "仅论文", "released": "已发布数据", "onboarding": "接入中",
                   "onboarded": "已接入", "rejected": "不接入"},
        "access": {"public": "公开"}, "new_kinds": {"browsing": {"label": "浏览", "detail": "网页工具"}},
        "items": [{"id": "fresh", "name": "Fresh", "stage": "released", "area": "math", "access": "public", "kind": "math"},
                  {"id": "web", "name": "Web", "stage": "released", "area": "agent", "access": "public", "kind": "new:browsing"},
                  {"id": "idea", "name": "Idea", "stage": "found", "area": "math"}]})
    write(root / "configs/inventory.json", {"benchmarks": [{"id": "math", "title": "数学", "summary": "数学题",
                                                             "items": [{"id": "toy", "name": "Toy", "status": "integrated",
                                                                        "catalog": ["toy-upstream"]}]}]})
    write(root / "configs/i18n/en.json", {"strings": {"已发现": "Found", "数学": "Math"}})
    write(root / "docs/roadmap/product_plan.md", PLAN)
    write(root / "docs/roadmap/implementation_status.md", STATUS_DOC)
    write(root / "results/coverage/summary.json", {"benchmarks": {"toy-upstream": {"tasks_tested": 3, "models": [
        {"model": "m1", "tasks": 3, "passed": 2}]}}})
    loader = board.json_loader(root)
    fingerprint = board.current_fingerprint(root, loader, entry)
    checks = [{"check": c, "status": "pass"} for c in ("entry", "catalog", "files", "validate", "controls", "smoke")]
    write(root / "configs/benchmarks/certified/toy-upstream.json", {
        "schema": "dynbench-certify/v1", "benchmark_id": "toy-upstream", "status": "pass", "checks": checks,
        "fingerprint": fingerprint, "run": {"certified_at": "2026-11-20T10:00:00Z", "models": ["m1"]}})


def make_state(state: Path, now: float) -> None:
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
    wave = state / "dispatch" / "wave-9"
    write(wave / "wave.json", {"schema": "dynbench-dispatch-wave/v1", "wave": "wave-9", "created_at": iso(now - 900),
                               "agent": "codex", "model": "vps/x/y", "concurrency": 2, "base": "dev@abc",
                               "workers": ["fresh", "late"], "kind_workers": ["browsing"]})
    write(wave / "fresh" / "status.json", {
        "schema": "dynbench-dispatch-worker/v1", "wave": "wave-9", "id": "fresh", "kind": "benchmark", "benchmark": "fresh",
        "final_id": "fresh-upstream", "state": "running", "started_at": iso(now - 600), "updated_at": iso(now - 5),
        "finished_at": None, "turns": None, "tool_calls": None, "commits": [{"sha": "0123456789abcdef", "subject": "add"}],
        "certify": {"result": None}, "summary": "", "log": "codex.jsonl", "report": None, "continues": 2,
        "errors": ["context window full, token sk-abcdefghijklmnopqrstuv"], "pid": 2 ** 22 + 12345})
    write(wave / "fresh" / "worker-notes.md", "# Notes\n- mapped 3 rows; HF_TOKEN=hf_abcdefghijklmnop\n")
    write(state / "dispatch" / "briefs" / "x.json", {"not": "a round"})
    events = [{"type": "thread.started", "thread_id": "t1"}, {"type": "turn.started"},
              {"type": "item.completed", "item": {"type": "command_execution", "command": "ls", "exit_code": 0,
                                                  "aggregated_output": "HF_TOKEN=hf_abcdefghijklmnop"}},
              {"type": "item.completed", "item": {"type": "agent_message", "text": "using key sk-abcdefghijklmnopqrstuv now"}},
              {"type": "turn.completed", "usage": {"input_tokens": 10}}]
    write(wave / "fresh" / "codex.jsonl", "\n".join(json.dumps(e) for e in events) + "\nnot json\n")
    write(wave / "browsing" / "status.json", {"state": "failed", "kind": "shared-kind", "started_at": iso(now - 800),
                                              "finished_at": iso(now - 700), "exit_code": 1,
                                              "certify": {"result": "fail"}, "summary": "gave up", "turns": 3,
                                              "tool_calls": 7, "blocked_on": "needs a browser",
                                              "harvested": {"at": iso(now - 60), "action": "blocked: needs a browser", "log": ["noted"]}})
    write(wave / "harvest.json", {"at": iso(now - 60), "applied": True, "rows": [
        {"id": "browsing", "state": "failed", "action": "blocked: needs a browser", "log": [],
         "help_needed": ["install a headless browser, key sk-abcdefghijklmnopqrstuv"]}]})
    write(wave / "harvest.md", "# Harvest\n")
    write(wave / "browsing" / "report.md", "# Report\nBearer abcdefghijklmnopqrstuvwxyz used\n")
    round_ = state / "dispatch" / "round-1"
    write(round_ / "summary.md", "# 第一轮\n\n| a | b |\n|---|---|\n| [toy](toy.md) | ok |\n")
    write(round_ / "toy.md", "# Toy\nfine\n")
    run = state / "service-runs" / "20261110T000000-abc"
    write(run / "request.json", {"benchmarks": ["toy-upstream"], "models": ["m1"], "limit": 2})
    rows = [{"benchmark_id": "toy-upstream", "model_config_id": "m1", "passed": True, "cache_hit": True},
            {"benchmark_id": "toy-upstream", "model_config_id": "m1", "passed": None}]
    write(run / "journal.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")
    write(run / "report.json", {"schema": "x"})
    write(state / "journals" / "adhoc.jsonl", json.dumps({"benchmark_id": "toy-upstream", "model_config_id": "m2",
                                                          "passed": False}) + "\n")


class ConsoleApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root, self.state = base / "repo", base / "state"
        self.now = time.time()
        make_repo(self.root)
        make_state(self.state, self.now)
        self.console = Console(self.root, self.state, cache_seconds=0, names=["secrethost"], clock=lambda: self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def test_benchmarks_match_the_board_and_dispatch_rules(self):
        data = self.console.benchmarks()
        self.assertIsNone(data.get("error"))
        [row] = data["status"]
        self.assertEqual((row["benchmark_id"], row["state"], row["level"], row["coverage"]), ("toy-upstream", "certified", 2, "full"))
        dispatch = {i["id"]: i["dispatch"] for i in data["lifecycle"]["items"]}
        self.assertEqual(dispatch, {"fresh": "ready", "web": "needs:browsing", "idea": "research"})
        funnel = {f["stage"]: f["count"] for f in data["funnel"]}
        self.assertEqual(funnel, {"found": 1, "paper": 0, "released": 2, "onboarding": 0, "onboarded": 1, "certified": 1})
        self.assertEqual(data["workers"]["fresh"][0]["state"], "running")
        cells = {(c["benchmark"], c["model"]): c for c in data["matrix"]["cells"]}
        self.assertEqual((cells[("toy-upstream", "m1")]["passed"], cells[("toy-upstream", "m1")]["unscored"]), (1, 1))
        self.assertEqual(cells[("toy-upstream", "m2")]["failed"], 1)

    def test_english_translates_repository_text(self):
        data = self.console.benchmarks("en")
        self.assertEqual(data["lifecycle"]["stages"]["found"], "Found")
        self.assertEqual(data["groups"][0]["title"], "Math")
        self.assertEqual(self.console.benchmarks("zh")["groups"][0]["title"], "数学")

    def test_invalid_tracker_is_reported_not_raised(self):
        tracker = json.loads((self.root / "configs/benchmarks/tracker.json").read_text())
        tracker["items"].append({"id": "x", "name": "X", "stage": "nowhere", "area": "math"})
        write(self.root / "configs/benchmarks/tracker.json", tracker)
        data = self.console.benchmarks()
        self.assertIn("nowhere", data["error"])
        self.assertEqual(self.console.overview()["error"], data["error"])

    def test_dispatch_waves_workers_and_legacy_rounds(self):
        data = self.console.dispatch()
        [wave] = data["waves"]
        self.assertEqual(wave["wave"], "wave-9")
        workers = {w["id"]: w for w in wave["workers"]}
        self.assertEqual(set(workers), {"fresh", "late", "browsing"})
        fresh = workers["fresh"]
        self.assertEqual(fresh["state"], "running")
        self.assertEqual((fresh["turns"], fresh["tool_calls"]), (1, 1))  # counted from codex.jsonl
        self.assertIn("sk-***", fresh["summary"])  # last agent message, redacted
        self.assertNotIn("abcdefghijklmnopqrstuv", fresh["summary"])
        self.assertAlmostEqual(fresh["elapsed_s"], 600, delta=2)
        self.assertEqual(workers["late"]["state"], "queued")  # listed in wave.json, no folder yet
        self.assertEqual(workers["browsing"]["kind"], "shared-kind")
        self.assertEqual(workers["browsing"]["elapsed_s"], 100)
        self.assertTrue(workers["browsing"]["has_report"])
        self.assertEqual(data["counts"]["running"], 1)
        self.assertEqual(fresh["continues"], 2)
        self.assertEqual(fresh["errors"], ["context window full, token sk-***"])
        self.assertFalse(fresh["alive"])  # pid not running
        self.assertTrue(fresh["has_notes"])
        self.assertEqual(workers["browsing"]["harvested"]["action"], "blocked: needs a browser")
        self.assertIsNone(fresh["harvested"])
        harvest = wave["harvest"]
        self.assertTrue(harvest["applied"])
        self.assertEqual(harvest["rows"][0]["help_needed"], ["install a headless browser, key sk-***"])
        self.assertIn("Harvest", self.console.report("wave-9", "harvest")["markdown"])
        totals = wave["totals"]
        # fresh: 3 sessions; browsing started without continues: 1; late has not started.
        self.assertEqual((totals["workers"], totals["started"], totals["sessions"], totals["continues"]), (3, 2, 4, 2))
        self.assertEqual((totals["turns"], totals["tool_calls"], totals["commits"]), (4, 8, 1))
        [round_] = data["rounds"]
        self.assertEqual((round_["id"], round_["title"], round_["files"]), ("round-1", "第一轮", ["toy"]))

    def test_worker_staleness(self):
        self.now += 3600
        fresh = next(w for w in self.console.dispatch()["waves"][0]["workers"] if w["id"] == "fresh")
        self.assertTrue(fresh["stale"])

    def test_log_tail_is_summarised_and_redacted(self):
        log = self.console.worker_log("wave-9", "fresh", tail=4)
        self.assertEqual(len(log["events"]), 4)
        text = json.dumps(log)
        self.assertNotIn("hf_abcdefghijklmnop", text)
        self.assertNotIn("sk-abcdefghijklmnopqrstuv", text)
        kinds = [e["kind"] or e["type"] for e in log["events"]]
        self.assertEqual(kinds, ["command_execution", "agent_message", "turn.completed", "raw"])
        with self.assertRaises(LookupError):
            self.console.worker_log("..", "fresh")
        with self.assertRaises(LookupError):
            self.console.worker_log("wave-9", "nobody")

    def test_notes(self):
        notes = self.console.notes("wave-9", "fresh")
        self.assertIn("mapped 3 rows", notes["markdown"])
        self.assertNotIn("hf_abcdefghijklmnop", notes["markdown"])
        self.assertEqual(self.console.route("/api/dispatch/wave-9/fresh/notes", {})[0], 200)
        self.assertEqual(self.console.route("/api/dispatch/wave-9/browsing/notes", {})[0], 404)

    def test_reports(self):
        report = self.console.report("wave-9", "browsing")
        self.assertIn("Bearer ***", report["markdown"])
        self.assertEqual(self.console.report("round-1", "toy")["markdown"], "# Toy\nfine\n")
        with self.assertRaises(LookupError):
            self.console.report("round-1", "../../etc")

    def test_runs(self):
        runs = {r["id"]: r for r in self.console.runs()["runs"]}
        service = runs["20261110T000000-abc"]
        self.assertEqual((service["state"], service["planned"], service["rows"]), ("finished", 2, 2))
        self.assertEqual((service["passed"], service["failed"], service["unscored"], service["cache_hits"]), (1, 0, 1, 1))
        adhoc = runs["adhoc"]
        self.assertEqual(adhoc["source"], "journal")
        self.assertTrue(adhoc["running"])  # just written
        self.now += 3600
        self.console._cache.clear()
        adhoc = next(r for r in self.console.runs()["runs"] if r["id"] == "adhoc")
        self.assertEqual((adhoc["state"], adhoc["running"]), ("stopped", False))

    def test_plan_and_checklist(self):
        plan = self.console.plan()
        a, b = plan["stages"]
        self.assertEqual([(i["id"], i["status"]) for i in a["items"]], [("A1", "done"), ("A6", "partial")])
        self.assertEqual(a["items"][1]["acceptance"], "两题对齐。")
        self.assertEqual([(i["id"], i["status"]) for i in b["items"]],
                         [("B1", "done"), ("B2", "todo"), ("B3", "skipped"), ("B4", "usable")])
        self.assertEqual(b["items"][3]["note"], "已修订")
        self.assertEqual(b["counts"]["done"], 1)
        self.assertEqual((plan["checklist"]["done"], plan["checklist"]["todo"]), (2, 1))

    def test_overview_counts_and_activity(self):
        data = self.console.overview()
        counts = data["counts"]
        self.assertEqual((counts["catalog_entries"], counts["certified"], counts["queue"]["ready"]), (1, 1, 1))
        self.assertEqual(counts["workers"]["running"], 1)
        self.assertEqual(counts["plan_total"], 6)
        types = {e["type"] for e in data["activity"]}
        self.assertTrue({"certify", "worker", "run"} <= types)
        self.assertEqual([e["at"] for e in data["activity"]], sorted((e["at"] for e in data["activity"]), reverse=True))

    def test_missing_state_dir_is_empty_not_an_error(self):
        console = Console(self.root, Path(self.tmp.name) / "nothing", cache_seconds=0, names=[])
        self.assertEqual(console.dispatch()["waves"], [])
        self.assertEqual(console.runs()["runs"], [])
        self.assertFalse(console.overview()["state_dir"])

    def test_route(self):
        self.assertEqual(self.console.route("/api/overview", {})[0], 200)
        self.assertEqual(self.console.route("/api/manifest", {})[0], 200)
        self.assertEqual(self.console.route("/api/benchmarks/index", {"lang": ["en"]})[0], 200)
        self.assertEqual(self.console.route("/api/benchmarks/toy", {})[0], 200)
        self.assertEqual(self.console.route("/api/benchmarks/nobody", {})[0], 404)
        self.assertEqual(self.console.route("/api/benchmarks/..", {})[0], 404)
        self.assertEqual(self.console.route("/api/matrix", {})[0], 200)
        self.assertEqual(self.console.route("/api/leaderboard", {"lang": ["zh"]})[0], 200)
        self.assertEqual(self.console.route("/api/site/overview", {"lang": ["zh"]})[0], 200)
        self.assertEqual(self.console.route("/api/dispatch/wave-9/fresh/log", {"tail": ["2"]})[1]["events"][-1]["type"], "raw")
        self.assertEqual(self.console.route("/api/nope", {})[0], 404)
        self.assertEqual(self.console.route("/api/dispatch/wave-9/x/log", {})[0], 404)

    def test_split_live_feeds_match_contract(self):
        manifest = self.console.manifest()
        self.assertEqual(manifest["schema"], "dynbench-site-manifest/v1")
        self.assertEqual(manifest["mode"], "live")
        self.assertEqual(manifest["counts"]["catalog_entries"], 1)
        self.assertEqual(manifest["counts"]["certified"], 1)
        self.assertEqual(manifest["counts"]["benchmarks"], 4)  # toy + fresh + web + idea
        self.assertLess(len(json.dumps(manifest).encode("utf-8")), 2048)

        idx = self.console.benchmarks_index("en")
        self.assertEqual(idx["schema"], "dynbench-benchmarks-index/v1")
        self.assertEqual(idx["stages"]["found"], "Found")
        # The 6-layer hooks catalog lives in the overview feed only; the index carries lifecycle masks instead.
        self.assertNotIn("hooks", idx)
        self.assertEqual(list(idx["lifecycle_labels"]), list(feeds.LIFECYCLE_STAGES))
        self.assertFalse(any("\u4e00" <= ch <= "\u9fff" for ch in json.dumps(idx["lifecycle_labels"], ensure_ascii=False)))
        ov_en = self.console.site_overview("en")
        self.assertEqual([h["id"] for h in ov_en["hooks"]], ["data", "model", "harness", "container", "environment", "judge"])
        self.assertTrue(all(h["adapter_count"] >= 3 for h in ov_en["hooks"]))
        self.assertFalse(any("\u4e00" <= ch <= "\u9fff" for ch in json.dumps(ov_en["hooks"], ensure_ascii=False)))
        by_id = {it["id"]: it for it in idx["items"]}
        self.assertEqual(set(by_id), {"toy", "fresh", "web", "idea"})
        self.assertEqual(by_id["toy"]["lc"] & 1, 1)  # certified -> onboarded stage bit
        self.assertEqual(by_id["idea"]["lc"], 0)
        self.assertEqual(by_id["toy"]["certified_count"], 1)
        self.assertEqual(by_id["toy"]["rung"], "certified")
        self.assertEqual(by_id["web"]["rung"], "blocked")
        self.assertEqual(by_id["web"]["blocker_reason"]["category"], "hardware")
        self.assertEqual(by_id["fresh"]["rung"], "researched")
        self.assertEqual(by_id["idea"]["rung"], "researched")
        self.assertEqual(idx["counts"]["rungs"]["total"], 4)
        self.assertFalse(any("\u4e00" <= ch <= "\u9fff" for ch in json.dumps(idx["rung_labels"], ensure_ascii=False)))
        self.assertFalse(any("\u4e00" <= ch <= "\u9fff" for ch in json.dumps(by_id["web"]["blocker_reason"], ensure_ascii=False)))
        self.assertEqual(by_id["toy"]["entry_count"], 1)
        self.assertEqual(by_id["toy"]["models_summary"], {"count": 1, "passed": 2, "tasks": 3})
        self.assertEqual(by_id["fresh"]["workers"][0]["state"], "running")

        detail = self.console.benchmark_detail("toy")
        self.assertEqual(detail["schema"], "dynbench-benchmark-detail/v3")
        self.assertEqual(detail["entry_ids"], ["toy-upstream"])
        self.assertTrue(detail["has_protocol"])
        self.assertTrue(detail["has_engineering"])
        self.assertIn("dynbench bench run --select toy-upstream", detail["cli_run"])
        self.assertEqual(detail["rung"], "certified")
        self.assertNotIn("recipe", detail)
        self.assertNotIn("qa_showcase", detail)
        proto_code, proto = self.console.route("/api/benchmarks/toy/protocol", {})
        self.assertEqual(proto_code, 200)
        self.assertEqual(proto["schema"], "dynbench-benchmark-protocol/v1")
        self.assertIn("dynbench bench certify toy-upstream", proto["cli"]["certify"])
        eng_code, eng = self.console.route("/api/benchmarks/toy/engineering", {})
        self.assertEqual(eng_code, 200)
        self.assertEqual(eng["schema"], "dynbench-benchmark-engineering/v1")
        self.assertEqual(eng["lifecycle"]["stages"]["onboarded"]["reached"], True)
        self.assertEqual(len(eng["entries"]), 1)
        self.assertEqual(eng["entries"][0]["id"], "toy-upstream")
        self.assertEqual(eng["entries"][0]["tested_models"][0]["passed"], 2)
        sf_code, sf = self.console.route("/api/sota-fail/index", {})
        self.assertEqual(sf_code, 200)
        self.assertEqual(sf["schema"], "dynbench-sota-fail-showcase/v1")
        pipeline_code, pipeline = self.console.route("/api/pipeline", {})
        self.assertEqual(pipeline_code, 200)
        self.assertEqual(pipeline["schema"], "dynbench-pipeline/v1")
        self.assertFalse(pipeline["sota_published"])
        self.assertEqual(pipeline["stages"][0]["benchmarks"], 1)
        self.assertEqual(manifest["files"]["pipeline"]["path"], "/api/pipeline")
        self.assertEqual(manifest["files"]["sota-fail"]["path"], "/api/sota-fail/index")
        self.assertEqual(manifest["counts"]["lifecycle"]["benchmarks"][0], 1)

        mat = self.console.matrix_feed()
        self.assertEqual(mat["schema"], "dynbench-matrix/v1")
        self.assertEqual(mat["coverage"]["models"], ["m1"])
        self.assertEqual(sorted(mat["runs"]["models"]), ["m1", "m2"])

        lb = self.console.leaderboard("zh")
        self.assertEqual(lb["schema"], "dynbench-leaderboard/v1")
        self.assertFalse(lb["published"])
        self.assertIsInstance(lb["panel"], list)
        # Ensure official_sota_fail without a panel key still yields a list (not None).
        write(self.root / "results/history/summary.json", {"official_sota_fail": {"status": "not_published", "target_size": 1000}, "common_failure_count": 42})
        self.console._cache.clear()
        lb2 = self.console.leaderboard("en")
        self.assertEqual(lb2["panel"], [])
        self.assertEqual(lb2["target"], 1000)
        self.assertEqual(lb2["candidates"], 42)

        site_ov = self.console.site_overview("zh")
        self.assertEqual(site_ov["schema"], "dynbench-site-overview/v1")
        self.assertEqual(site_ov["board"]["certified"], 1)

    def test_live_tasks_browser_task_detail_and_media_security(self):
        from http.server import ThreadingHTTPServer

        # Materialize rich tasks under data/benchmarks/toy-upstream/tasks.jsonl + local image
        data_dir = self.root / "data/benchmarks/toy-upstream"
        img_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        (data_dir / "images").mkdir(parents=True, exist_ok=True)
        (data_dir / "images/fig1.png").write_bytes(img_bytes)
        secret_file = self.root / "secret.png"
        secret_file.write_bytes(b"SECRET_OUTSIDE_DATA")
        # Symlink inside data_dir escaping to secret_file
        escape_link = data_dir / "images/escape.png"
        try:
            escape_link.symlink_to(secret_file)
            has_symlink = True
        except OSError:
            has_symlink = False

        long_q = "Solve this multi-step algebra problem: " + ("x + y = 10; " * 30)
        tasks_rows = [
            {"task_id": "toy/1", "subtask": "algebra",
             "payload": {"question": long_q, "image": "images/fig1.png"},
             "reference": {"answer": "42", "rubric": ["exact numeric value"]}},
            {"task_id": "toy:2", "subtask": "geometry",
             "payload": {"question": "Find the area of triangle ABC."},
             "reference": {"answer": "12", "unit_tests": "assert area() == 12"}},
            {"task_id": "toy:3", "subtask": "logic",
             "payload": {"question": "Ambiguous upstream item."}, "reference": "A"},
            {"task_id": "toy:4", "subtask": "infra",
             "payload": {"question": "Timeout task."}, "reference": "B"},
            {"task_id": "toy:5", "subtask": "fresh",
             "payload": {"question": "Untested item."}, "reference": "C"},
        ]
        write(data_dir / "tasks.jsonl", "\n".join(json.dumps(r) for r in tasks_rows) + "\n")

        # Local journals with answers, judge response, latency, and a secret token to ensure redaction
        journal_rows = [
            {"benchmark_id": "toy-upstream", "task_id": "toy/1", "model_config_id": "vps-edge-gpt-6.2-sol",
             "attempt": 1, "passed": True, "status": "passed", "latency_s": 1.25,
             "answer_raw": "FINAL: 42 (token sk-abcdefghijklmnopqrstuv)", "answer_extracted": "42",
             "judge_text": "Accurate match.", "grader_status": "ok"},
            {"benchmark_id": "toy-upstream", "task_id": "toy:2", "model_config_id": "gpt-6.2-astra",
             "attempt": 1, "passed": False, "status": "failed", "latency_s": 2.5,
             "answer_raw": "FINAL: 10", "answer_extracted": "10", "reason": "mismatch"},
            {"benchmark_id": "toy-upstream", "task_id": "toy:4", "model_config_id": "gpt-6.2-astra",
             "attempt": 1, "passed": None, "status": "timeout", "latency_s": 30.0, "error": "timeout"},
        ]
        write(self.state / "journals/live-qa.jsonl", "\n".join(json.dumps(r) for r in journal_rows) + "\n")

        # Local sota-state with candidate (toy:2 -> capability) and disputed (toy:3 -> defect)
        sota_rows = [
            {"canonical_key": "toy-upstream/toy:2", "benchmark_id": "toy-upstream", "task_id": "toy:2",
             "revision_hash": "a" * 64, "status": "candidate", "entered_at": "2026-12-10T00:00:00Z"},
            {"canonical_key": "toy-upstream/toy:3", "benchmark_id": "toy-upstream", "task_id": "toy:3",
             "revision_hash": "b" * 64, "status": "disputed", "entered_at": "2026-12-10T00:00:00Z",
             "review_ref": "ev-dispute-1"},
        ]
        write(self.state / "sota-state/tasks/toy-upstream.jsonl", "\n".join(json.dumps(r) for r in sota_rows) + "\n")
        self.console._cache.clear()

        # 1. Paginated tasks-browser endpoint (all buckets)
        code, browser = self.console.route("/api/benchmarks/toy/tasks-browser", {"bucket": ["all"], "page": ["1"], "page_size": ["2"]})
        self.assertEqual(code, 200)
        self.assertEqual(browser["schema"], "dynbench-console-tasks-browser/v1")
        self.assertTrue(browser["materialized"])
        self.assertEqual(browser["total"], 5)
        self.assertEqual(browser["total_pages"], 3)
        self.assertEqual(len(browser["rows"]), 2)
        self.assertEqual(browser["bucket_counts"], {
            "all": 5, "solved": 1, "blocked": 1, "capability": 1, "defect": 1, "untested": 1
        })
        row0 = browser["rows"][0]
        self.assertEqual(row0["task_id"], "toy/1")
        self.assertEqual(row0["bucket"], "solved")
        self.assertEqual(row0["subtask"], "algebra")
        self.assertLessEqual(len(row0["question_preview"]), 240)
        self.assertTrue(row0["has_reference"])
        self.assertTrue(row0["has_media"])
        self.assertIn("image", row0["modalities"])
        self.assertEqual(row0["model_verdicts"][0]["model"], "gpt-6.2-sol")
        self.assertTrue(row0["model_verdicts"][0]["passed"])

        # Filter by bucket & search query
        code_f, filt = self.console.route("/api/benchmarks/toy/tasks-browser", {"bucket": ["capability"], "q": ["triangle"]})
        self.assertEqual(code_f, 200)
        self.assertEqual([r["task_id"] for r in filt["rows"]], ["toy:2"])

        # 2. Full task detail endpoint (including slash in task_id!)
        code_d, detail = self.console.route("/api/benchmarks/toy/task/toy/1", {})
        self.assertEqual(code_d, 200)
        self.assertEqual(detail["schema"], "dynbench-console-task-detail/v1")
        self.assertEqual(detail["task_id"], "toy/1")
        self.assertEqual(detail["question"], long_q)
        self.assertEqual(detail["rubric"], ["exact numeric value"])
        self.assertEqual(detail["media"][0]["path"], "images/fig1.png")
        self.assertTrue(detail["media"][0]["exists"])
        self.assertEqual(len(detail["model_responses"]), 1)
        resp0 = detail["model_responses"][0]
        self.assertEqual(resp0["model"], "gpt-6.2-sol")
        self.assertEqual(resp0["answer_extracted"], "42")
        self.assertEqual(resp0["judge_response"], "Accurate match.")
        self.assertIn("sk-***", resp0["answer_raw"])
        self.assertNotIn("abcdefghijklmnopqrstuv", resp0["answer_raw"])

        code_d2, detail2 = self.console.route("/api/benchmarks/toy/task/toy:2", {})
        self.assertEqual(code_d2, 200)
        self.assertEqual(detail2["unit_tests"], "assert area() == 12")
        self.assertEqual(detail2["sota_state"]["status"], "candidate")

        self.assertEqual(self.console.route("/api/benchmarks/toy/task/nonexistent", {})[0], 404)

        # 3. Live HTTP media endpoint + strict path-traversal rejection
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.console, self.root / "dist"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urllib.request.urlopen(url + detail["media"][0]["url"]) as reply:
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.headers["Content-Type"], "image/png")
                self.assertEqual(reply.headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(reply.read(), img_bytes)

            # Oversized media (> MAX_MEDIA_BYTES) is rejected with 413 instead of OOMing the server
            from dynbench.service import console as console_mod
            orig_cap = console_mod.MAX_MEDIA_BYTES
            try:
                console_mod.MAX_MEDIA_BYTES = 4
                with self.assertRaises(urllib.error.HTTPError) as caught_big:
                    urllib.request.urlopen(url + detail["media"][0]["url"])
                self.assertEqual(caught_big.exception.code, 413)
            finally:
                console_mod.MAX_MEDIA_BYTES = orig_cap

            bad_media_urls = [
                "/api/benchmarks/toy/media?path=../../../secret.png",
                "/api/benchmarks/toy/media?path=%2e%2e/%2e%2e/%2e%2e/secret.png",
                "/api/benchmarks/toy/media?path=/etc/passwd",
                "/api/benchmarks/toy/media?path=tasks.jsonl",
            ]
            if has_symlink:
                bad_media_urls.append("/api/benchmarks/toy/media?path=images/escape.png")
            for bad_url in bad_media_urls:
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(url + bad_url)
                self.assertEqual(caught.exception.code, 403, bad_url)
        finally:
            server.shutdown()
            server.server_close()


class RedactionTests(unittest.TestCase):
    def test_secrets_are_masked(self):
        cases = {
            "key sk-proj-abcdefghij1234567890": "abcdefghij1234567890",
            "Authorization: Bearer abc.def-ghi_jkl123456": "abc.def-ghi_jkl123456",
            "token hf_AbCdEfGhIjKlMnOp": "AbCdEfGhIjKlMnOp",
            "OPENAI_API_KEY=whatever-secret-value": "whatever-secret-value",
            '"api_key": "zzzzzzzzzzzz"': "zzzzzzzzzzzz",
            "ghp_0123456789abcdefghijABCD": "0123456789abcdefghijABCD",
            "AIzaSyA1234567890abcdefghijklmnopqrstu": "SyA1234567890abcdefghijklmnopqrstu",
        }
        for text, secret in cases.items():
            self.assertNotIn(secret, redact(text), text)

    def test_private_names_and_plain_text(self):
        self.assertEqual(redact("ran on SecretHost today", ["secrethost"]), "ran on [private] today")
        plain = "passed 3/4 tasks; see docs/arch/console.md, sk-short"
        self.assertEqual(redact(plain, []), plain)
        self.assertEqual(redact("", ["x"]), "")

    def test_env_names(self):
        os.environ["DYNBENCH_PRIVATE_NAMES"] = "boxa, boxb"
        try:
            console = Console(Path("."), Path("."))
            self.assertEqual(console.names, ["boxa", "boxb"])
        finally:
            del os.environ["DYNBENCH_PRIVATE_NAMES"]


class HelperTests(unittest.TestCase):
    def test_plan_parser_and_optional_files(self):
        plan = board.parse_plan(PLAN)
        self.assertEqual(sorted(s["id"] for s in plan["stages"]), ["A", "B"])
        items = [i for s in plan["stages"] for i in s["items"]]
        self.assertEqual(len(items), 6)
        self.assertFalse([i["id"] for i in items if i["status"] == "unknown"])
        self.assertEqual(len({(s["id"], i["id"]) for s in plan["stages"] for i in s["items"]}), len(items))
        # When roadmap docs are absent in a public checkout, Console.plan() falls back cleanly.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            make_repo(root)
            (root / "docs/roadmap/product_plan.md").unlink()
            (root / "docs/roadmap/implementation_status.md").unlink()
            console = Console(root, Path(tmp) / "state", cache_seconds=0, names=[])
            fallback = console.plan()
            self.assertEqual(fallback["stages"], [])
            self.assertEqual(fallback["checklist"], {"sections": [], "done": 0, "todo": 0})

    def test_tail_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.log"
            path.write_text("".join(f"line {i}\n" for i in range(5000)))
            self.assertEqual(tail_lines(path, 3), ["line 4997", "line 4998", "line 4999"])
            self.assertEqual(tail_lines(path, 3, block=7), ["line 4997", "line 4998", "line 4999"])
            self.assertEqual(tail_lines(Path(tmp) / "missing", 3), [])

    def test_describe_unknown_events(self):
        self.assertEqual(describe_event({"type": "mystery"})["type"], "mystery")
        self.assertEqual(describe_event({"type": "error", "message": "boom"})["text"], "boom")
        change = describe_event({"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "a.py", "kind": "update"}]}})
        self.assertEqual(change["text"], "update a.py")


class ServerTests(unittest.TestCase):
    def test_serves_api_and_static_files_read_only(self):
        from http.server import ThreadingHTTPServer
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            make_repo(base / "repo")
            dist = base / "dist"
            write(dist / "console" / "index.html", "<p>console</p>")
            write(base / "secret.txt", "nope")
            console = Console(base / "repo", base / "state", cache_seconds=0, names=[])
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(console, dist))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                with urllib.request.urlopen(url + "/api/plan") as reply:
                    self.assertIn("application/json", reply.headers["Content-Type"])
                    self.assertEqual(len(json.load(reply)["stages"]), 2)
                with urllib.request.urlopen(url + "/") as reply:  # redirected to the console page
                    self.assertEqual(reply.read(), b"<p>console</p>")
                    self.assertTrue(reply.url.endswith("/dynbench/console/"))
                with urllib.request.urlopen(url + "/DynBench/console/") as reply:  # legacy uppercase base redirects
                    self.assertEqual(reply.read(), b"<p>console</p>")
                    self.assertTrue(reply.url.endswith("/dynbench/console/"))
                for path, code in (("/dynbench/../secret.txt", 404), ("/dynbench/%2e%2e/secret.txt", 403),
                                   ("/api/nope", 404)):
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        urllib.request.urlopen(url + path)
                    self.assertIn(caught.exception.code, (code, 404, 403), path)
                request = urllib.request.Request(url + "/api/overview", method="POST", data=b"{}")
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(request)
                self.assertEqual(caught.exception.code, 405)
            finally:
                server.shutdown()
                server.server_close()

    def test_api_etag_and_304_revalidation(self):
        from http.server import ThreadingHTTPServer
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            make_repo(base / "repo")
            dist = base / "dist"
            console = Console(base / "repo", base / "state", cache_seconds=0, names=[])
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(console, dist))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                with urllib.request.urlopen(url + "/api/manifest") as reply:
                    self.assertEqual(reply.status, 200)
                    etag = reply.headers["ETag"]
                    self.assertTrue(etag)
                    body = json.load(reply)
                    self.assertEqual(body["schema"], "dynbench-site-manifest/v1")
                    self.assertEqual(body["mode"], "live")

                # Conditional GET with matching ETag returns 304 Not Modified with empty body.
                req = urllib.request.Request(url + "/api/manifest", headers={"If-None-Match": etag})
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(req)
                self.assertEqual(caught.exception.code, 304)
                self.assertEqual(caught.exception.headers["ETag"], etag)

                # Mutating the repo changes the ETag and returns 200 OK with fresh counts.
                tracker_path = base / "repo" / "configs/benchmarks/tracker.json"
                tracker = json.loads(tracker_path.read_text(encoding="utf-8"))
                tracker["items"].append({"id": "brandnew", "name": "BrandNew", "stage": "found", "area": "math"})
                write(tracker_path, tracker)
                req2 = urllib.request.Request(url + "/api/manifest", headers={"If-None-Match": etag})
                with urllib.request.urlopen(req2) as reply2:
                    self.assertEqual(reply2.status, 200)
                    self.assertNotEqual(reply2.headers["ETag"], etag)
                    body2 = json.load(reply2)
                    self.assertEqual(body2["counts"]["benchmarks"], 5)
            finally:
                server.shutdown()
                server.server_close()


class SiteSplitFeedsTests(unittest.TestCase):
    def test_site_sync_writes_split_feeds_and_data_only(self):
        import importlib.util
        import subprocess
        import sys

        root = Path(__file__).parents[1]
        spec = importlib.util.spec_from_file_location("site_sync_feeds_test", root / "scripts/site/site_sync.py")
        site = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(site)

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "data"
            site.LANG = "zh"
            zh = site.public_data()
            site.LANG = "en"
            en = site.public_data()
            site.LANG = "zh"
            result = site.write_public_feeds({"zh": zh, "en": en}, out_dir=out_dir)

            manifest_path = out_dir / "manifest.json"
            self.assertTrue(manifest_path.is_file())
            self.assertLess(manifest_path.stat().st_size, 2048)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema"], "dynbench-site-manifest/v1")
            self.assertEqual(manifest["mode"], "static")
            self.assertEqual(manifest["languages"], ["zh", "en"])
            for key in ("overview.zh", "overview.en", "benchmarks-index.zh", "benchmarks-index.en",
                        "leaderboard.zh", "leaderboard.en", "matrix", "plan", "pipeline", "sota-fail"):
                self.assertIn(key, manifest["files"])
                meta = manifest["files"][key]
                self.assertTrue((out_dir / meta["path"]).is_file())
                self.assertEqual((out_dir / meta["path"]).stat().st_size, meta["bytes"])

            idx = json.loads((out_dir / "benchmarks-index.zh.json").read_text(encoding="utf-8"))
            self.assertEqual(idx["schema"], "dynbench-benchmarks-index/v1")
            self.assertEqual(len(idx["items"]), result["detail_count"])
            avg_bytes = (out_dir / "benchmarks-index.zh.json").stat().st_size / max(1, len(idx["items"]))
            self.assertLess(avg_bytes, 1024)
            # Every benchmark in the index has a matching lazy detail file.
            for item in idx["items"][:10]:
                dpath = out_dir / "benchmarks" / f"{item['id']}.json"
                self.assertTrue(dpath.is_file(), item["id"])
                detail = json.loads(dpath.read_text(encoding="utf-8"))
                self.assertEqual(detail["schema"], "dynbench-benchmark-detail/v3")
                self.assertEqual(detail["id"], item["id"])

            # Control is an internal experimental calibration suite, NEVER a public track or leaderboard release.
            for lang in ("zh", "en"):
                ov = json.loads((out_dir / f"overview.{lang}.json").read_text(encoding="utf-8"))
                lb = json.loads((out_dir / f"leaderboard.{lang}.json").read_text(encoding="utf-8"))
                self.assertEqual([r["id"] for r in ov["releases"]], ["sota-fail", "evolving"])
                self.assertEqual([r["id"] for r in lb["releases"]], ["sota-fail", "evolving"])
                self.assertTrue(any(s["id"] == "control" and s.get("scope") == "internal" for s in ov.get("internalSuites") or []))
                for step in lb.get("stage_e") or []:
                    self.assertNotIn("与 Control", step["title"])

            # Leak check passes on the generated split feeds.
            self.assertEqual(site.leak_check(out_dir), 0)

        # Console API strips stale control releases and interpolates {target} when static feeds are absent.
        real_console = Console(root, root / ".local")
        lb_live = real_console.leaderboard("zh")
        ov_live = real_console.site_overview("zh")
        self.assertEqual([r["id"] for r in lb_live["releases"]], ["sota-fail", "evolving"])
        self.assertEqual([r["id"] for r in ov_live["releases"]], ["sota-fail", "evolving"])
        for r in lb_live["releases"]:
            self.assertNotIn("{target}", r.get("rule", ""))

        # CLI --data-only flag succeeds and exits 0.
        proc = subprocess.run([sys.executable, str(root / "scripts/site/site_sync.py"), "--data-only"],
                              capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--data-only", proc.stdout)


class ConsoleRound1FixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root, self.state = base / "repo", base / "state"
        self.now = time.time()
        make_repo(self.root)
        # Add a second entry to "toy" to test multi-entry family disambiguation
        write(self.root / "benchmarks/toy-b/tasks.jsonl", '{"id": 1}\n')
        entry_b = {"benchmark_id": "toy-b", "task_kind": "math", "provenance": "upstream", "tasks": "benchmarks/toy-b/tasks.jsonl"}
        write(self.root / "configs/benchmarks/entries/toy-b.json", {"catalog": entry_b, "upstream": {"license": "MIT"}})
        inv = json.loads((self.root / "configs/inventory.json").read_text(encoding="utf-8"))
        inv["benchmarks"][0]["items"][0]["catalog"] = ["toy-upstream", "toy-b"]
        write(self.root / "configs/inventory.json", inv)
        self.console = Console(self.root, self.state, cache_seconds=60.0, names=[], clock=lambda: self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def test_attempt_zero_indexing_trace_fallback_and_bucket_accuracy(self):
        data_a = self.root / "data/benchmarks/toy-upstream"
        data_b = self.root / "data/benchmarks/toy-b"
        write(data_a / "tasks.jsonl", "\n".join([
            json.dumps({"task_id": "shared-1", "payload": {"question": "From entry A", "image": "./.cache/dot.png"}}),
            json.dumps({"task_id": "single-fail", "payload": {"question": "Single model fail", "image": "../escape.png"}}),
            json.dumps({"task_id": "errata-mix", "payload": {"question": "Mixed errata"}}),
        ]) + "\n")
        write(data_b / "tasks.jsonl", json.dumps({
            "task_id": "shared-1", "payload": {"question": "From entry B", "image": "images/b.png"}
        }) + "\n")

        # Media under dotfile path (.cache/dot.png), benchmarks/<cid>/ fallback, and <state>/cache/assets/ fallback
        dot_bytes = b"\x89PNG\r\n\x1a\nDOT"
        b_bytes = b"\x89PNG\r\n\x1a\nFROMB"
        asset_bytes = b"\x89PNG\r\n\x1a\nASSET"
        (data_a / ".cache").mkdir(parents=True, exist_ok=True)
        (data_a / ".cache/dot.png").write_bytes(dot_bytes)
        (self.root / "benchmarks/toy-b/images").mkdir(parents=True, exist_ok=True)
        (self.root / "benchmarks/toy-b/images/b.png").write_bytes(b_bytes)
        (self.state / "cache/assets").mkdir(parents=True, exist_ok=True)
        (self.state / "cache/assets/shared.png").write_bytes(asset_bytes)

        # Trace envelope inside state_dir + one outside state_dir/root (must be refused)
        trace_in = self.state / "traces/t0.json"
        write(trace_in, {"final_text": "Trace answer with DYNBENCH_CANARY_xyz123", "judge_response": "Judge via trace"})
        outside_trace = Path(self.tmp.name) / "outside_trace.json"
        write(outside_trace, {"final_text": "MUST_NOT_READ_OUTSIDE"})

        # Journals with 0-indexed attempts (0, 1, 2), trace fallback, and single-model failure without sota_status
        jrows = [
            {"benchmark_id": "toy-upstream", "task_id": "shared-1", "model_config_id": "m1",
             "attempt": 0, "passed": False, "trace_file": str(trace_in)},
            {"benchmark_id": "toy-upstream", "task_id": "shared-1", "model_config_id": "m1",
             "attempt": 1, "passed": True, "answer_raw": "Inline ans 1"},
            {"benchmark_id": "toy-upstream", "task_id": "shared-1", "model_config_id": "m1",
             "attempt": 2, "passed": True, "answer_raw": "Inline ans 2"},
            {"benchmark_id": "toy-upstream", "task_id": "single-fail", "model_config_id": "m1",
             "attempt": 0, "passed": False, "trace_file": str(outside_trace)},
        ]
        write(self.state / "journals/r1.jsonl", "\n".join(json.dumps(r) for r in jrows) + "\n")

        # Errata: first record is environment (regraded), second is upstream_dataset_defect (excluded)
        write(self.root / "configs/benchmarks/errata.json", {
            "schema": "dynbench-errata/v1", "pointer_only": True, "records": [
                {"id": "err-env", "benchmark_ids": ["toy-upstream"], "defect_category": "environment_infra",
                 "severity": "medium", "fix_commit_sha": "upstream-unfixed", "fixed_at": "2026-12-01T00:00:00Z",
                 "root_cause": "env", "resolution": "env fix", "verification_evidence": "test",
                 "task_refs": [{"task_id": "errata-mix", "disposition": "regraded"}], "pointer_only": True},
                {"id": "err-def", "benchmark_ids": ["toy-upstream"], "defect_category": "upstream_dataset_defect",
                 "severity": "high", "fix_commit_sha": "upstream-unfixed", "fixed_at": "2026-12-02T00:00:00Z",
                 "root_cause": "bad gt", "resolution": "excluded", "verification_evidence": "audit",
                 "task_refs": [{"task_id": "errata-mix", "disposition": "excluded"}], "pointer_only": True},
            ]
        })
        self.console._cache.clear()

        # 1. Browser pagination clamping + bucket accuracy (single-fail is "failed", NOT "capability")
        code, br = self.console.route("/api/benchmarks/toy/tasks-browser", {"page": ["999"], "page_size": ["2"]})
        self.assertEqual(code, 200)
        self.assertEqual(br["total_pages"], 2)
        self.assertEqual(br["page"], 2)  # clamped from 999 -> 2
        self.assertEqual(br["bucket_counts"]["capability"], 0)
        self.assertEqual(br["bucket_counts"]["failed"], 1)
        code_f, br_f = self.console.route("/api/benchmarks/toy/tasks-browser", {"bucket": ["failed"]})
        self.assertEqual(code_f, 200)
        self.assertEqual([r["task_id"] for r in br_f["rows"]], ["single-fail"])
        self.assertFalse(br_f["rows"][0]["is_sota_candidate"])

        # 2. Multi-entry disambiguation via catalog_id + 0-index attempts (0,1,2 -> 1,2,3) + trace fallback
        code_a, det_a = self.console.route("/api/benchmarks/toy/task/shared-1", {"catalog_id": ["toy-upstream"]})
        code_b, det_b = self.console.route("/api/benchmarks/toy/task/shared-1", {"catalog_id": ["toy-b"]})
        self.assertEqual((code_a, code_b), (200, 200))
        self.assertEqual(det_a["question"], "From entry A")
        self.assertEqual(det_b["question"], "From entry B")
        self.assertEqual([r["attempt"] for r in det_a["model_responses"]], [1, 2, 3])
        self.assertIn("DYNBENCH_CANARY_***", det_a["model_responses"][0]["answer_raw"])
        self.assertNotIn("xyz123", det_a["model_responses"][0]["answer_raw"])
        self.assertEqual(det_a["model_responses"][0]["judge_response"], "Judge via trace")

        # 3. Dotfile preserved, ../escape.png rejected, catalog_id emitted in media URL, outside trace refused
        self.assertEqual(det_a["media"][0]["path"], ".cache/dot.png")
        self.assertTrue(det_a["media"][0]["exists"])
        self.assertIn("catalog_id=toy-upstream", det_a["media"][0]["url"])
        self.assertEqual(det_b["media"][0]["path"], "images/b.png")
        self.assertTrue(det_b["media"][0]["exists"])
        self.assertIn("catalog_id=toy-b", det_b["media"][0]["url"])

        code_sf, det_sf = self.console.route("/api/benchmarks/toy/task/single-fail", {"catalog_id": ["toy-upstream"]})
        self.assertEqual(code_sf, 200)
        self.assertEqual(det_sf["media"], [])  # ../escape.png rejected before normalization
        self.assertIsNone(det_sf["model_responses"][0]["answer_raw"])  # outside trace refused

        # 4. Media serving from dotfile, benchmarks/<cid>/, and <state>/cache/assets/
        self.assertEqual(self.console.benchmark_media("toy", ".cache/dot.png", catalog_id="toy-upstream")[0], dot_bytes)
        self.assertEqual(self.console.benchmark_media("toy", "images/b.png", catalog_id="toy-b")[0], b_bytes)
        self.assertEqual(self.console.benchmark_media("toy", "shared.png")[0], asset_bytes)

        # 5. Errata schema emits both category and defect_category, and picks first non-env disposition
        code_em, det_em = self.console.route("/api/benchmarks/toy/task/errata-mix", {})
        self.assertEqual(code_em, 200)
        self.assertEqual(det_em["bucket"], "defect")
        self.assertEqual(det_em["status"], "excluded")  # from err-def, NOT err-env ("regraded")
        self.assertEqual(det_em["errata"][1]["category"], "upstream_dataset_defect")
        self.assertEqual(det_em["errata"][1]["defect_category"], "upstream_dataset_defect")

        # 6. _build_browser_records is cached
        self.assertIn("browser_records:toy", self.console._cache)

        # 7. Redaction includes DYNBENCH_CANARY_, gateway prefixes, /mnt/Data/, and .env DYNBENCH_PRIVATE_NAMES
        red = redact("hit vps-edge-m1 openlux-x /mnt/Data/f DYNBENCH_CANARY_abc", [])
        self.assertNotIn("vps-edge-", red)
        self.assertNotIn("openlux-", red)
        self.assertNotIn("/mnt/Data/", red)
        self.assertNotIn("DYNBENCH_CANARY_abc", red)
        write(self.root / ".env", "DYNBENCH_PRIVATE_NAMES=envhost77\n")
        orig_env = os.environ.pop("DYNBENCH_PRIVATE_NAMES", None)
        try:
            c2 = Console(self.root, self.state, cache_seconds=0)
            self.assertEqual(c2.names, ["envhost77"])
        finally:
            if orig_env is not None:
                os.environ["DYNBENCH_PRIVATE_NAMES"] = orig_env


if __name__ == "__main__":
    unittest.main()
