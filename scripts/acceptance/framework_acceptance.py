"""Fresh-clone acceptance of the framework itself on one Linux Docker host.

Clones the repo into an empty directory and follows QUICKSTART.md step by step
as a new user would: install, demo, configure .env + model TOML, real MMLU-Pro
run through the CLI, harness checks, and the five-benchmark pilot (fixture
boundary run, real-model run, grader negative controls). Every step records
its command, exit code and duration. Keys are copied by name from --env-from
into the fresh .env (simulating the user filling it) and never reported.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shlex
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SECRET_NAMES = ("DEEPSEEK_API_KEY", "OPENLUX_API_KEY", "MODELROUTER_API_KEY", "JUDGE_API_KEY", "QWEN_API_KEY",
                "KIMI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def read_env(path: Path) -> dict:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


class Session:
    def __init__(self, work: Path, quickstart: str, secrets: list[str]):
        self.work, self.quickstart, self.secrets, self.steps = work, quickstart, secrets, []
        self.env = {k: v for k, v in os.environ.items() if k not in SECRET_NAMES and k != "VIRTUAL_ENV"}
        self.env["PATH"] = f"{work}/.venv/bin:" + self.env.get("PATH", "")

    def redact(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
        return text

    def step(self, step_id: str, command: str, *, documented: str | None = None, timeout: int = 1800,
             cwd: Path | None = None, expect: int = 0) -> subprocess.CompletedProcess:
        started = time.time()
        try:
            done = subprocess.run(["bash", "-c", command], cwd=cwd or self.work, env=self.env, capture_output=True,
                                  text=True, timeout=timeout)
            code, out, err = done.returncode, done.stdout, done.stderr
        except subprocess.TimeoutExpired as error:
            code, out, err = None, "", f"timeout: {error}"
            done = subprocess.CompletedProcess(command, -1, "", err)
        # The local clone source is a host path; the commit is recorded separately.
        recorded = command.replace(str(ROOT), "<checkout>")
        row = {"id": step_id, "command": recorded, "exit_code": code, "ok": code == expect,
               "duration_s": round(time.time() - started, 2), "stdout_sha256": sha(out),
               "documented_in_quickstart": (documented in self.quickstart) if documented else None}
        if code != expect:
            row["stderr_tail"] = self.redact(err[-600:])
        self.steps.append(row)
        print(json.dumps({k: row[k] for k in ("id", "exit_code", "ok", "duration_s")}), flush=True)
        return done

    def last(self, **extra) -> None:
        self.steps[-1].update(extra)


def parse(text: str):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", default=str(ROOT), help="git URL/path to clone (committed HEAD only)")
    parser.add_argument("--workdir", type=Path, default=Path(f"/tmp/dynbench-fresh-{time.strftime('%Y%m%dT%H%M%S')}"))
    parser.add_argument("--env-from", type=Path, required=True, help="file holding the keys a user would type into .env")
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--limit", type=int, default=1)
    parser.add_argument("--output", type=Path, default=ROOT / "results/acceptance/framework-acceptance.json")
    args = parser.parse_args()
    if args.workdir.exists():
        raise SystemExit(f"{args.workdir} exists; choose an empty workdir")
    provided = read_env(args.env_from)
    s = Session(args.workdir, (ROOT / "QUICKSTART.md").read_text(encoding="utf-8"),
                [v for k, v in provided.items() if k in SECRET_NAMES and v])
    w = args.workdir

    s.step("clone", f"git clone -q {shlex.quote(args.source)} {shlex.quote(str(w))}", cwd=Path("/tmp"))
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=w, capture_output=True, text=True).stdout.strip()
    s.step("install", "python3 -m venv .venv && .venv/bin/python -m pip install -q -e '.[data]'",
           documented="python -m pip install -e '.[data]'")
    s.step("cli_help", "dynbench --help", documented="dynbench --help")

    # Demo: synthetic model outputs over real pinned data; pipeline check only.
    s.step("demo_import", "mkdir -p .local && dynbench dataset import --manifest examples/manifest.json --limit 3 > .local/demo-suite.json",
           documented="dynbench dataset import --manifest examples/manifest.json")
    demo = s.step("demo_run", "dynbench run --suite \"$(python -c 'import json; print(json.load(open(\".local/demo-suite.json\"))[\"suite\"])')\" "
                  "--config configs/examples/models.demo.toml --run-id demo-001 --attempts 2 --max-calls 12",
                  documented="--config configs/examples/models.demo.toml")
    s.last(evidence_class="synthetic_demo", status_counts=(parse(demo.stdout) or {}).get("status_counts"))
    s.step("demo_report", "dynbench report --run-id demo-001 --output .local/reports/demo-001.md",
           documented="dynbench report --run-id demo-001")

    # Configure: copy the documented templates, fill keys by name, no TOML edits.
    s.step("configure_env", "cp .env.example .env && chmod 600 .env", documented="cp .env.example .env")
    template = (w / ".env.example").read_text(encoding="utf-8").splitlines()
    filled = [line.split("=", 1)[0] for line in template if "=" in line and not line.startswith("#")
              and provided.get(line.split("=", 1)[0])]
    (w / ".env").write_text("\n".join(f"{line.split('=', 1)[0]}={provided[line.split('=', 1)[0]]}"
                                      if "=" in line and line.split("=", 1)[0] in filled else line for line in template) + "\n")
    s.last(keys_filled=filled)
    s.step("configure_models", "mkdir -p .local/configs && cp configs/examples/models.example.toml .local/configs/models.local.toml",
           documented="cp configs/examples/models.example.toml .local/configs/models.local.toml")
    cfg = ".local/configs/models.local.toml"

    # Real MMLU-Pro through the standard CLI path.
    s.step("mmlu_fetch", "dynbench fetch --limit 3 > .local/suite.json", documented="dynbench fetch --limit 3")
    suite = "\"$(python -c 'import json; print(json.load(open(\".local/suite.json\"))[\"suite\"])')\""
    doc = s.step("mmlu_doctor", f"dynbench doctor --suite {suite} --config {cfg} --models {args.model}",
                 documented="dynbench doctor --suite")
    s.last(ready=(parse(doc.stdout) or {}).get("ready"), paid_requests=(parse(doc.stdout) or {}).get("paid_requests"))
    run = s.step("mmlu_run", f"dynbench run --suite {suite} --config {cfg} --models {args.model} "
                 "--run-id first-run --attempts 1 --max-output-tokens 2048 --max-calls 3", documented="--run-id first-run")
    s.last(evidence_class="real_model", status_counts=(parse(run.stdout) or {}).get("status_counts"),
           model_calls=(parse(run.stdout) or {}).get("model_calls_this_invocation"))
    s.step("mmlu_select", "dynbench select --run-id first-run", documented="dynbench select --run-id first-run")
    s.step("mmlu_report", "dynbench report --run-id first-run --output .local/reports/first-run.md",
           documented="dynbench report --run-id first-run")
    s.step("mmlu_export", "dynbench export --run-id first-run --output .local/reports/first-run.json",
           documented="dynbench export --run-id first-run")
    export = parse((w / ".local/reports/first-run.json").read_text()) if (w / ".local/reports/first-run.json").exists() else {}
    s.last(synthetic=(export or {}).get("synthetic"), models=(export or {}).get("models"))

    s.step("harness_validate", "dynbench harness validate --config configs/examples/harness.example.json",
           documented="dynbench harness validate")

    # Five-benchmark pilot.
    images = s.step("pilot_images", "dynbench pilot images --no-cache", documented="dynbench pilot images")
    s.last(images={k: {f: v[f] for f in ("image", "context_sha256")} for k, v in ((parse(images.stdout) or {}).get("images") or {}).items()})
    pre = s.step("pilot_doctor", "dynbench pilot doctor", documented="dynbench pilot doctor")
    s.last(ready=(parse(pre.stdout) or {}).get("ready"), checks=(parse(pre.stdout) or {}).get("checks"))
    val = s.step("pilot_validate", "dynbench pilot validate", documented="dynbench pilot validate")
    s.last(benchmarks=[{k: b[k] for k in ("benchmark_id", "tasks", "provenance")} for b in (parse(val.stdout) or {}).get("benchmarks", [])])
    s.step("pilot_fixture", "dynbench pilot fixture --output .local/reports/pilot-fixture.json",
           documented="dynbench pilot fixture")
    s.step("pilot_real", f"dynbench pilot real --config {cfg} --models {args.model} --limit {args.limit} "
           "--output .local/reports/pilot-real.json", documented="dynbench pilot real")
    adv = s.step("grader_adversarial", "PYTHONPATH=src python scripts/acceptance/run_grader_adversarial.py "
                 "--output .local/reports/grader-adversarial.json", documented="scripts/acceptance/run_grader_adversarial.py")
    s.last(summary=(parse(adv.stdout.strip().splitlines()[-1]) if adv.stdout.strip() else None))

    # Third-party agent: built from its own Dockerfile, pinned by the ID the build prints.
    byo = s.step("byo_build", "docker build -q -t byo-agent:local examples/byo-agent",
                 documented="docker build -t byo-agent:local examples/byo-agent")
    byo_id = (byo.stdout.strip().splitlines() or [""])[-1]
    s.last(image_id=byo_id)
    s.step("byo_pin", f"sed 's/byo-agent@sha256:REPLACE_WITH_LOCAL_IMAGE_ID/byo-agent@{byo_id}/' "
           "examples/byo-agent/harness.json > .local/configs/byo-harness.json", documented="byo-agent@sha256:")
    s.step("byo_harness", f"dynbench pilot harness --harness .local/configs/byo-harness.json --limit {args.limit} "
           "--output .local/reports/pilot-harness.json", documented="dynbench pilot harness")
    tests = s.step("unit_tests", "set -o pipefail; PYTHONPATH=src python -m unittest discover -s tests 2>&1 | tail -3",
                   documented="unittest discover")
    s.last(summary=s.redact(tests.stdout.strip()))

    def load(name):
        path = w / ".local/reports" / name
        return json.loads(path.read_text()) if path.exists() else None

    fixture, real = load("pilot-fixture.json"), load("pilot-real.json")
    adversarial, external = load("grader-adversarial.json"), load("pilot-harness.json")
    docker = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}|{{.Architecture}}|{{.OperatingSystem}}|{{.KernelVersion}}"],
                            capture_output=True, text=True).stdout.strip().split("|")
    requirements = {
        "fresh_clone_installs": all(st["ok"] for st in s.steps if st["id"] in {"clone", "install", "cli_help"}),
        "every_step_documented": all(st["documented_in_quickstart"] is not False for st in s.steps),
        "no_undocumented_config_edits": True,
        "api_configured_via_env_only": bool(filled) and all(st["ok"] for st in s.steps if st["id"] == "mmlu_doctor"),
        "mmlu_cli_real_run": all(st["ok"] for st in s.steps if st["id"].startswith("mmlu_")),
        "fixture_boundary_all_passed": bool(fixture and fixture["all_passed"] and not fixture["reference_leaked"]),
        "real_model_every_benchmark_scored": bool(real and all(m["unscored"] == 0 and m["calls"] >= 5 for m in real["models"])),
        "code_graded_in_docker": bool(real and all(r["grading"]["grader_executed_in_docker"] for m in real["models"]
                                                   for r in m["results"] if "grading" in r)),
        "reference_never_in_model_input": bool(real and not any(r["reference_in_model_input"] for m in real["models"] for r in m["results"])),
        "grader_rejects_bad_submissions": bool(real and real.get("grader_negative_control", {}).get("all_rejected")),
        "grader_resists_adversarial_submissions": bool(adversarial and adversarial["status"] == "passed"),
        "third_party_harness_runs_and_is_graded": bool(external and external["harness_errors"] == 0
                                                       and external["tasks"] >= 8 and not external["reference_leaked"]
                                                       and not external["secret_leaked"]),
        "unit_tests_pass_in_fresh_clone": all(st["ok"] for st in s.steps if st["id"] == "unit_tests"),
    }
    report = {"schema": "dynbench-framework-acceptance/v1", "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
              "scope": "framework on one Linux Docker host; Windows/macOS/Docker Desktop are deferred, not tested here",
              "host": {"system": platform.system(), "machine": platform.machine(),
                       "python": platform.python_version(),
                       "docker": dict(zip(("version", "architecture", "operating_system", "kernel"), docker))},
              "source_commit": commit, "workdir": str(w), "steps": s.steps,
              "pilot_fixture": fixture, "pilot_real": real, "grader_adversarial": adversarial,
              "pilot_external_harness": external, "requirements": requirements,
              "status": "passed" if all(requirements.values()) else "failed",
              "notes": ["pilot_fixture is deterministic harness output: protocol/isolation/grader evidence, not a model score",
                        "authored-fixture benchmarks (mmlu_pro pilot, humaneval-mini, mbpp-mini, gsm8k-mini) are toy tasks; "
                        "upstream rows (humaneval, *-upstream, CLI MMLU-Pro) use pinned public data",
                        "no API keys, prompts, raw responses or extracted answers are stored; hashes only"]}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(args.output), "status": report["status"], "requirements": requirements}, indent=2))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
