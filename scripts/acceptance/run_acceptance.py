"""Benchmark + cross-platform container acceptance with explicit evidence classes.

Evidence classes are never merged:

* ``fixture_harness``: deterministic pilot harness; proves protocol, isolation,
  limits and grader boundary only. Not a model score.
* ``real_model``: real API call through ``.env`` credentials, graded locally
  (rule) or in the pinned Docker grader. No raw answers or keys are stored.
* ``platform_matrix``: same pinned image, task and verifier on each Docker
  context. Missing contexts are ``unavailable``; no result is substituted.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform as host_platform
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dataclasses import replace

from dynbench.benchmarks import pilot
from dynbench.adapters.benchmarks.container import ContainerBenchmarkAdapter
from dynbench.adapters.models.api import APIModelAdapter, ModelError
from dynbench.core.config import doctor, load_config
from dynbench.core.env import load_env
from dynbench.core.io import file_digest
from dynbench.core.models import TaskInput, TaskSpec
from dynbench.execution import DockerContextBackend, DockerTask, HarnessSpec
from dynbench.execution.code_eval import extract_code
from dynbench.platforms.paths import expand_path

GRADER_DIGEST = pilot.DEFAULT_GRADER.rsplit("@", 1)[1]
HARNESS_DIGEST = "sha256:021c90cf09aeaf7548714248176d5c7b170d1afd8e5b6f39265e862e45948432"
# Images live only in the test host's daemon; pinned by content digest.
REGISTRY = "dynbench"
GRADER_IMAGE = f"{REGISTRY}/python-code-grader@{GRADER_DIGEST}"
HARNESS_IMAGE = f"{REGISTRY}/pilot-harness@{HARNESS_DIGEST}"

REAL_BENCHMARKS = [
    # (benchmark_id, tasks path, revision source, kind, provenance)
    ("mmlu_pro-upstream", "benchmarks/mmlu-pro-upstream/tasks.jsonl", "benchmarks/mmlu-pro-upstream/source.json", "mcq", "upstream"),
    ("gsm8k-upstream", "benchmarks/gsm8k-upstream/tasks.jsonl", "benchmarks/gsm8k-upstream/source.json", "math", "upstream"),
    ("mbpp-upstream", "benchmarks/mbpp-upstream/tasks.jsonl", "benchmarks/mbpp-upstream/source.json", "code", "upstream"),
    ("humaneval", "registry/benchmarks/data/humaneval.jsonl", "registry/benchmarks/humaneval.json", "code", "upstream"),
    ("mmlu_pro", "benchmarks/mmlu-pro-mini/tasks.jsonl", "pilot-v1", "mcq", "authored-fixture"),
    ("gsm8k-mini", "benchmarks/gsm8k-mini/tasks.jsonl", "fixture-v1", "math", "authored-fixture"),
    ("mbpp-mini", "benchmarks/mbpp-mini/tasks.jsonl", "fixture-v1", "code", "authored-fixture"),
    ("humaneval-mini", "benchmarks/humaneval-mini/tasks.jsonl", "fixture-v1", "code", "authored-fixture"),
]

PLATFORM_TARGETS = [
    {"platform": "linux-container", "docker_context": "default", "host": "test host (Linux Docker Engine)"},
    {"platform": "macos-host", "docker_context": "desktop-linux", "host": "macOS Docker Desktop"},
    {"platform": "windows-host", "docker_context": "desktop-windows", "host": "Windows Docker Desktop"},
]

# Native GUI runs use the unified desktop platform (src/dynbench/platforms): one
# base layer per OS, a throw-away overlay per episode, the same QMP action/observation
# interface and the same episode record. Each environment is run in turn (never two
# VMs at once) by scripts/desktop/run_desktop_task.py; this report ingests them.
DESKTOP_PLAN = [
    # platform id, env, adapter, source label, results dir
    ("windows-native", "windows", "waa", "Windows Agent Arena tasks + official WAA evaluator on tiny11 base layer",
     "results/acceptance/native-windows-unified"),
    ("linux-native", "linux", "osworld", "OSWorld tasks + official OSWorld evaluator on OSWorld Ubuntu base layer",
     "results/acceptance/native-linux-unified"),
    ("macos-native", "macos", "macos-ported",
     "x86 macOS on Docker-OSX/KVM; DynBench-ported tasks (not an official MacArena run)",
     "results/acceptance/native-macos-unified"),
]
DESKTOP_MODELS = [m.strip() for m in os.environ.get("DYNBENCH_DESKTOP_MODELS", "claude-sonnet,gpt-mini").split(",") if m.strip()]


def rerun_desktop(models: list[str], max_steps: int) -> None:
    """Re-execute every desktop task (negative + oracle controls + models), one VM at a time."""
    for _, env, adapter, _, out in DESKTOP_PLAN:
        cmd = [sys.executable, str(ROOT / "scripts/desktop/run_desktop_task.py"), "--env", env, "--adapter", adapter,
               "--task", "all", "--negative-control", "--oracle-control", "--max-steps", str(max_steps),
               "--out", str(ROOT / out)]
        for model in models:
            cmd += ["--model", model]
        subprocess.run(cmd, check=False)


def _latest(records: list[dict]) -> dict[tuple, dict]:
    latest: dict[tuple, dict] = {}
    for rec in sorted(records, key=lambda r: r.get("generated_at", "")):
        key = (rec.get("task_source"), rec.get("mode"), (rec.get("model") or {}).get("model_config_id"))
        latest[key] = rec
    return latest


def native_sources() -> list[dict]:
    rows = []
    for platform_id, env, adapter, source, rel in DESKTOP_PLAN:
        directory = ROOT / rel
        # Only the current round sits directly in the directory; superseded rounds live in sub-directories.
        files = sorted(directory.glob("*.json")) if directory.is_dir() else []
        records = []
        for path in files:
            rec = json.loads(path.read_text())
            rec["_file"], rec["_sha256"] = f"{rel}/{path.name}", file_digest(path)
            records.append(rec)
        if not records:
            rows.append({"platform": platform_id, "environment": env, "adapter": adapter, "source": source,
                         "status": "unavailable", "reason": f"no run evidence in {rel}"})
            continue
        latest = _latest(records)
        tasks = {}
        for (task, mode, model), rec in latest.items():
            entry = tasks.setdefault(task, {"task_source": task, "task_id": rec.get("task_id"),
                                            "benchmark": rec.get("benchmark"), "runs": []})
            envd = rec.get("environment") or {}
            entry["runs"].append({
                "mode": mode, "model_config_id": model,
                "returned_models": rec.get("returned_models"), "passed": bool(rec.get("passed")),
                "score": (rec.get("verifier") or {}).get("score"),
                "verifier": (rec.get("verifier") or {}).get("implementation"),
                "verifier_error": (rec.get("verifier") or {}).get("error"),
                "harness_error": rec.get("harness_error"), "agent_steps": rec.get("agent_steps"),
                "final_action": rec.get("final_action"), "token_usage": rec.get("token_usage"),
                "agent_loop_version": (rec.get("agent_loop") or {}).get("version"), "schema": rec.get("schema"),
                "runtime_image": envd.get("runtime_image"), "guest_probe": envd.get("guest_probe"),
                "layers": [(l["name"], l["sha256"]) for l in envd.get("layers", [])],
                "docker": envd.get("docker"), "network": (envd.get("network") or {}).get("name"),
                "teardown": rec.get("teardown"), "reference_in_model_input": rec.get("reference_in_model_input"),
                "record": rec["_file"], "record_sha256": rec["_sha256"]})
        task_rows = []
        for task in tasks.values():
            by_mode = {}
            for run in task["runs"]:
                by_mode.setdefault(run["mode"], []).append(run)
            neg = by_mode.get("negative_control", [])
            ora = by_mode.get("oracle_control", [])
            agents = by_mode.get("agent", [])
            controls_ok = bool(neg) and not any(r["passed"] for r in neg) and bool(ora) and all(r["passed"] for r in ora)
            harness_ok = not any(r["harness_error"] for r in task["runs"])
            task["grader_controls_ok"] = controls_ok
            task["status"] = ("executed" if controls_ok and harness_ok and agents else
                              "harness_error" if not harness_ok else "controls_incomplete")
            task["real_model_passed"] = sum(r["passed"] for r in agents)
            task["real_model_failed"] = sum(not r["passed"] for r in agents)
            task_rows.append(task)
        agents = [r for t in task_rows for r in t["runs"] if r["mode"] == "agent"]
        status = "executed" if task_rows and all(t["status"] == "executed" for t in task_rows) else "partial"
        rows.append({"platform": platform_id, "environment": env, "adapter": adapter, "source": source,
                     "evidence_dir": rel, "status": status, "tasks": task_rows,
                     "real_model_runs": len(agents), "real_model_passed": sum(r["passed"] for r in agents),
                     "real_model_failed": sum(not r["passed"] for r in agents),
                     "models": sorted({r["model_config_id"] for r in agents if r["model_config_id"]}),
                     "agent_loop_versions": sorted({r["agent_loop_version"] for r in agents
                                                    if r["agent_loop_version"] is not None}),
                     "layer_chains": sorted({" -> ".join(n for n, _ in r["layers"]) for t in task_rows
                                             for r in t["runs"] if r["layers"]}),
                     "runtime_images": sorted({r["runtime_image"] for t in task_rows for r in t["runs"]
                                               if r["runtime_image"]})})
    return rows


def platform_layers() -> dict:
    """Unified-platform disk layers: pinned manifests plus real adapter-layer build/boot evidence."""
    config = json.loads((ROOT / "configs/platforms/desktop.json").read_text(encoding="utf-8"))
    layers = {}
    for name, spec in config["layers"].items():
        manifest_path = Path(expand_path(spec["directory"])) / "layer.json"
        manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else None
        layers[name] = {"os": spec["os"], "kind": spec["kind"], "parent": spec.get("parent"),
                        "finalised": bool(manifest and manifest.get("sha256")),
                        "sha256": manifest.get("sha256") if manifest else None,
                        "provenance": manifest.get("provenance") if manifest else None}
    builds = []
    for path in sorted((ROOT / "results/acceptance").glob("native-*-unified/layers/*.json")):
        rec = json.loads(path.read_text())
        builds.append({"record": str(path.relative_to(ROOT)), "record_sha256": file_digest(path),
                       "schema": rec.get("schema"), "layer": rec.get("layer"), "status": rec.get("status"),
                       "steps": [(s["step"], s["ok"]) for s in rec.get("steps", [])],
                       "clean_desktop": rec.get("clean_desktop"),
                       "boot_to_ready_s": (rec.get("environment") or {}).get("boot_to_ready_s")})
    default = {env: spec["default_layer"] for env, spec in config["environments"].items()}
    return {"layers": layers, "environment_default_layer": default, "layer_evidence": builds}


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def revision_of(spec: str) -> str:
    path = ROOT / spec
    return json.loads(path.read_text())["revision"] if path.suffix == ".json" else spec


def grader_spec(context: str) -> HarnessSpec:
    return replace(pilot.grader_spec(GRADER_IMAGE), transfer="copy", docker_context=context)


def fixture_spec(context: str) -> HarnessSpec:
    return HarnessSpec("humaneval-code/v1", HARNESS_IMAGE, ("agent", "--task", "/input/task.json"),
                       network="none", result_mode="file", max_seconds=90, cpus=1.0, memory_mb=1024,
                       pids_limit=64, read_only_root=True, transfer="copy", docker_context=context)


def known_contexts() -> set[str]:
    try:
        out = subprocess.run(["docker", "context", "ls", "--format", "{{.Name}}"], check=True,
                             capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {line.strip() for line in out.splitlines() if line.strip()}


def grade(backend: DockerContextBackend, record, code: str, run_id: str) -> dict:
    task = DockerTask(record.task.task_id, {"prompt": record.task.payload.get("prompt", ""),
                                            "reference": record.reference, "submission": {"code": code}},
                      record.task.benchmark_id, record.task.source_revision)
    evidence = backend.run(grader_spec(backend.context), task, run_id=run_id, state_dir=ROOT / ".local")
    passed = evidence.status == "completed" and (evidence.result or {}).get("passed") is True
    return {"grader_status": evidence.status, "grader_executed_in_docker": evidence.exit_code is not None,
            "grader_image": evidence.image, "grader_image_digest": evidence.image_digest,
            "grader_image_id": evidence.image_id, "docker_context": evidence.docker_context,
            "grader_exit_code": evidence.exit_code, "grader_duration_s": round(evidence.duration_seconds, 3),
            "failed_tests": (evidence.result or {}).get("failed_tests"),
            "tests_run": (evidence.result or {}).get("tests_run"), "passed": passed}


def platform_matrix(contexts: set[str], humaneval) -> list[dict]:
    rows = []
    for target in PLATFORM_TARGETS:
        row = {**target, "task_id": humaneval.task.task_id, "benchmark_id": "humaneval",
               "evidence_class": "fixture_harness", "harness_image": HARNESS_IMAGE, "grader_image": GRADER_IMAGE,
               "network_policy": "none", "transfer": "copy"}
        if target.get("excluded"):
            rows.append({**row, "status": "unavailable", "reason": target["excluded"]})
            continue
        if target["docker_context"] not in contexts:
            rows.append({**row, "status": "unavailable", "reason": "docker context not configured on runner host"})
            continue
        backend = DockerContextBackend(target["platform"], target["docker_context"])
        daemon = backend.check()
        row["daemon"] = {k: daemon.get(k) for k in ("version", "architecture", "os_type", "operating_system", "kernel_version")}
        if not daemon.get("ready"):
            rows.append({**row, "status": "unavailable", "reason": "docker daemon unreachable"})
            continue
        tag = f"accept-{target['docker_context']}-{int(time.time())}"
        harness = backend.run(fixture_spec(backend.context), humaneval.model_task(), run_id=tag + "-h",
                              state_dir=ROOT / ".local")
        code = (harness.result or {}).get("code")
        row["harness"] = {"status": harness.status, "image_digest": harness.image_digest,
                          "image_id": harness.image_id, "exit_code": harness.exit_code,
                          "output_sha256": sha(code or ""),
                          "reference_present_in_harness_input": any(e.get("reference_present") for e in harness.trace)}
        if harness.status != "completed" or not code:
            code = ""
        row["grader"] = grade(backend, humaneval, code, tag + "-g")
        row["status"] = "passed" if row["grader"]["passed"] else "failed"
        rows.append(row)
    return rows


def real_model(model_id: str, config: Path, grading_contexts: list[str]) -> dict:
    model = load_config(config, [model_id])[0]
    ready = doctor([model])
    if not ready["ready"]:
        return {"status": "unavailable", "doctor": ready}
    adapter = APIModelAdapter(model)
    loader = ContainerBenchmarkAdapter()
    backends = [DockerContextBackend("linux-container", c) for c in grading_contexts]
    fingerprint = sha(json.dumps(model.local_fingerprint(), sort_keys=True))
    rows = []
    for benchmark_id, tasks, rev, kind, provenance in REAL_BENCHMARKS:
        record = loader.load(ROOT / tasks, benchmark_id=benchmark_id, revision=revision_of(rev), limit=1)[0]
        payload = record.task.payload
        if kind == "mcq":
            question = payload["question"] + "\n" + "\n".join(f"{chr(65+i)}. {v}" for i, v in enumerate(payload["options"]))
            spec = TaskSpec(prompt_template="Answer the multiple-choice question. End with exactly one line: FINAL: <letter>.\n{question}",
                            max_output_tokens=2048, grader="rule/final-letter/v1")
        elif kind == "math":
            question = payload["question"]
            spec = TaskSpec(prompt_template="Solve this problem. End with exactly one line: FINAL: <integer>.\n{question}",
                            max_output_tokens=2048, grader="rule/final-integer/v1")
        else:
            question = payload["prompt"]
            spec = TaskSpec(prompt_template="{question}\n\nReturn exactly one Python code block containing the complete function and no explanation.",
                            max_output_tokens=2048, grader="docker/python-code-grader/v1")
        task = TaskInput(record.task.task_id, question, (), kind)
        prompt = spec.render(task)
        reference_text = json.dumps(record.reference, sort_keys=True)
        leak = "reference" in payload or any(t in prompt for t in (record.reference or {}).get("tests", []) if len(t) > 12) \
            or ((record.reference or {}).get("test") or "\0") in prompt
        row = {"benchmark_id": benchmark_id, "provenance": provenance, "task_id": record.task.task_id,
               "source_revision": record.task.source_revision, "tasks_file_sha256": file_digest(ROOT / tasks),
               "requested_model": model.model_name, "model_config_id": model.config_id,
               "model_config_fingerprint": fingerprint, "prompt_sha256": sha(prompt),
               "task_protocol_hash": spec.protocol_hash, "max_output_tokens": spec.max_output_tokens,
               "reference_sha256": sha(reference_text), "reference_in_model_input": bool(leak)}
        if leak:
            raise SystemExit(f"reference leaked into model input for {benchmark_id}")
        started = time.time()
        try:
            response = adapter.generate(task, spec, 0)
        except ModelError as error:
            rows.append({**row, "status": error.status, "passed": None, "latency_s": round(time.time() - started, 2)})
            continue
        row.update({"status": "model_response", "returned_model": response.returned_model,
                    "finish_reason": response.finish_reason, "usage": response.usage,
                    "http_requests": response.http_requests, "response_sha256": sha(response.text),
                    "latency_s": round(time.time() - started, 2)})
        if kind in {"mcq", "math"}:
            pattern = r"FINAL\s*:\s*\**\s*([A-J])\b" if kind == "mcq" else r"FINAL\s*:\s*\**\s*\$?(-?[\d,]+)"
            found = re.findall(pattern, response.text, re.I)
            answer = found[-1].upper().replace(",", "") if found else None
            row.update({"grader": spec.grader, "answer_extracted_sha256": sha(answer) if answer else None,
                        "extraction_status": "ok" if answer else "no_final_answer",
                        "passed": answer == str(record.reference["answer"])})
        else:
            try:
                code = extract_code(response.text)
                row["extraction_status"] = "ok"
            except ValueError as error:
                code, row["extraction_status"] = "", "code_extraction_failed: " + str(error)[:80]
            row["submission_sha256"] = sha(code)
            grades = [grade(b, record, code, f"real-{model.config_id}-{b.context}-{benchmark_id}-{int(time.time())}".replace("_", "-"))
                      for b in backends]
            row["grades"] = grades
            row["grader_agreement"] = len({g["passed"] for g in grades}) == 1
            row["passed"] = grades[0]["passed"] if row["grader_agreement"] else None
        rows.append(row)
    scored = [r for r in rows if r.get("passed") is not None]
    return {"status": "executed", "evidence_class": "real_model", "model": model.identity(),
            "returned_models": sorted({r.get("returned_model") for r in rows if r.get("returned_model")}),
            "calls": len(rows), "scored": len(scored), "passed": sum(r["passed"] is True for r in scored),
            "failed": sum(r["passed"] is False for r in scored),
            "unscored": len(rows) - len(scored), "results": rows}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=ROOT / ".local/configs/models.providers.local.toml")
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--output", type=Path, default=ROOT / "results/acceptance/acceptance-report.json")
    parser.add_argument("--rerun-desktop", action="store_true",
                        help="re-execute every desktop task on the unified platform before reporting (slow)")
    parser.add_argument("--desktop-model", action="append", default=None)
    parser.add_argument("--desktop-max-steps", type=int, default=15)
    args = parser.parse_args()
    if (ROOT / ".env").exists():
        load_env(ROOT / ".env")
    if args.rerun_desktop:
        rerun_desktop(args.desktop_model or DESKTOP_MODELS, args.desktop_max_steps)
    contexts = known_contexts()
    humaneval = ContainerBenchmarkAdapter().load(ROOT / "registry/benchmarks/data/humaneval.jsonl", benchmark_id="humaneval",
                                                 revision=revision_of("registry/benchmarks/humaneval.json"), limit=1)[0]
    matrix = platform_matrix(contexts, humaneval)
    natives = native_sources()
    desktop = platform_layers()
    live = [row["docker_context"] for row in matrix if row["status"] in {"passed", "failed"}]
    model_report = real_model(args.model, args.config, live)
    requirements = {
        "fixture_harness_linux": any(r["platform"] == "linux-container" and r["status"] == "passed" for r in matrix),
        "real_model_every_benchmark": model_report.get("calls") == len(REAL_BENCHMARKS),
        "docker_grader_executed": all(g["grader_executed_in_docker"] for r in model_report.get("results", [])
                                      for g in r.get("grades", [])),
        "macos_docker_desktop": any(r["platform"] == "macos-host" and r["status"] in {"passed", "failed"} for r in matrix),
        "windows_docker_desktop": any(r["platform"] == "windows-host" and r["status"] in {"passed", "failed"} for r in matrix),
        **{f"{n['platform'].replace('-', '_')}_gui": n["status"] == "executed" for n in natives},
        # Every platform must run the same agent loop, so per-OS results are comparable.
        "same_agent_loop_all_desktops": len({v for n in natives for v in n.get("agent_loop_versions", [])}) == 1
        and all(n.get("agent_loop_versions") for n in natives),
        "adapter_layer_built_and_booted": all(
            any(b["layer"] == layer and b["schema"] == "dynbench-layer-build/v1" and b["status"] == "finalised"
                for b in desktop["layer_evidence"])
            for layer, spec in desktop["layers"].items() if spec["kind"] == "adapter") and
        all(any(b["schema"] == "dynbench-boot-check/v1" and b["status"] == "desktop-ready" and b["layer"] == layer
                for b in desktop["layer_evidence"])
            for layer in ("mac-desktop", "win-desktop")),
    }
    report = {"schema": "dynbench-acceptance/v1", "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
              "runner_host": {"system": host_platform.system(),
                              "machine": host_platform.machine()},
              "known_docker_contexts": sorted(contexts), "platform_matrix": matrix,
              "real_model_evaluation": model_report, "native_platform_sources": natives,
              "desktop_platform": desktop,
              "requirements": requirements,
              "goal_status": "complete" if all(requirements.values()) else "blocked",
              "notes": ["platform_matrix rows are fixture_harness evidence, not model scores",
                        "Docker Desktop running Linux images would only prove container compatibility, not native GUI behaviour",
                        "native_platform_sources: negative_control and oracle_control runs only prove the verifier "
                        "can fail and pass; only mode=agent runs are model results",
                        "macOS rows are x86 macOS on Docker-OSX/KVM with DynBench-ported tasks, not MacArena",
                        "no API keys, prompts, raw responses or extracted answers are stored; only hashes"]}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(args.output), "matrix": {r["platform"]: r["status"] for r in matrix},
                      "native": {n["platform"]: {"status": n["status"], "model_passed": n.get("real_model_passed"),
                                                  "model_failed": n.get("real_model_failed")} for n in natives},
                      "model": {k: model_report.get(k) for k in ("calls", "scored", "passed", "failed", "unscored", "returned_models")},
                      "requirements": requirements, "goal_status": report["goal_status"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
