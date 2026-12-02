from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from ..adapters.benchmarks.mmlu_pro import MMLUProAdapter, load_suite
from ..core.config import doctor, load_config
from ..core.env import load_env
from ..core.resources import data_root, default_state_dir
from ..core.io import write_json
from ..core.models import TaskSpec
from ..maintenance.runner import rescore, run_suite
from ..publishing.report import export_summary, markdown_report, public_summary
from ..submissions.archives import fetch_archives, load_catalog
from ..submissions.history import export_history, import_history, inspect_evidence
from .commands import COMMANDS, add_commands, execute


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="dynbench", description="DynBench small-scale evidence pipeline")
    root.add_argument("--state-dir", type=Path, default=default_state_dir())
    root.add_argument("--env-file", type=Path, help="Literal credentials file; defaults to .env when present; shell variables take precedence")
    commands = root.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", help="Import a hash-verified pinned MMLU-Pro sample")
    fetch.add_argument("--registry", type=Path, default=Path("registry/benchmarks/mmlu_pro.json"))
    fetch.add_argument("--parquet", type=Path)
    fetch.add_argument("--limit", type=int, default=42)
    fetch.add_argument("--seed", type=int, default=42)
    check = commands.add_parser("doctor", help="Check selected configs without any API requests")
    check.add_argument("--config", type=Path, required=True)
    check.add_argument("--models", nargs="+")
    check.add_argument("--suite", type=Path)
    check.add_argument("--require-capabilities", nargs="+", default=["text"])
    run = commands.add_parser("run", help="Run or resume a declared model panel")
    run.add_argument("--suite", type=Path, required=True)
    run.add_argument("--config", type=Path, required=True)
    run.add_argument("--models", nargs="+")
    run.add_argument("--run-id", required=True)
    run.add_argument("--attempts", type=int, default=2)
    run.add_argument("--max-output-tokens", type=int, default=2048)
    run.add_argument("--temperature", type=float)
    run.add_argument("--reasoning-effort", choices=["none", "minimal", "low", "medium", "high", "xhigh", "max"])
    run.add_argument("--max-calls", type=int, default=100, help="Generation invocations in THIS invocation; each may use up to 3 HTTP requests")
    run.add_argument("--retry-errors", action="store_true")
    run.add_argument("--budget-usd", help="Conservative accounting cap, retained across resume")
    run.add_argument("--prices", type=Path, help="Explicit per-model price TOML; required with --budget-usd")
    for command in ("report", "select", "export", "rescore"):
        child = commands.add_parser(command)
        child.add_argument("--run-id", required=True)
        if command in {"report", "export"}:
            child.add_argument("--output", type=Path, required=True)
    demo = commands.add_parser("demo", help="Complete a synthetic run over real pinned data; never capability evidence")
    demo.add_argument("--registry", type=Path, default=Path("registry/benchmarks/mmlu_pro.json"))
    demo.add_argument("--parquet", type=Path)
    demo.add_argument("--limit", type=int, default=42)
    demo.add_argument("--seed", type=int, default=42)
    demo.add_argument("--config", type=Path, default=Path("configs/examples/models.demo.toml"))
    demo.add_argument("--run-id", default="mmlu-pro-demo")
    demo.add_argument("--output-dir", type=Path, default=Path("results/demo"))
    history = commands.add_parser("history", help="Import and audit published per-question model outputs")
    history_commands = history.add_subparsers(dest="history_command", required=True)
    for name in ("fetch", "import"):
        child = history_commands.add_parser(name)
        child.add_argument("--catalog", type=Path, default=Path("registry/evidence/mmlu_pro_results.json"))
        child.add_argument("--archive-dir", type=Path, default=Path(".local/cache/upstream_results"))
        child.add_argument("--artifacts", nargs="+")
        if name == "import":
            child.add_argument("--suite", type=Path, required=True)
            child.add_argument("--output-dir", type=Path, default=Path("results/history"))
            child.add_argument("--retest-limit", type=int, default=100)
    history_export = history_commands.add_parser("export")
    history_export.add_argument("--import-id", required=True)
    history_export.add_argument("--output-dir", type=Path, default=Path("results/history"))
    history_export.add_argument("--retest-limit", type=int, default=100)
    history_inspect = history_commands.add_parser("inspect", help="Write one original record and its scores to private review files")
    history_inspect.add_argument("--evidence-id", required=True)
    pilot = commands.add_parser("pilot", help="Five-benchmark pilot: doctor, images, validate, fixture, real")
    pilot_commands = pilot.add_subparsers(dest="pilot_command", required=True)
    pilot_commands.add_parser("doctor", help="Preflight Docker, egress proxy, images and catalog; no API calls")
    pilot_images = pilot_commands.add_parser("images", help="Build pilot harness/grader images and write .local/images.lock.json")
    pilot_images.add_argument("--no-cache", action="store_true")
    pilot_commands.add_parser("validate", help="Offline catalog, task hash and answer-isolation checks")
    pilot_fixture = pilot_commands.add_parser("fixture", help="Deterministic fixture harness in Docker; not a model score")
    pilot_fixture.add_argument("--output", type=Path)
    pilot_harness = pilot_commands.add_parser("harness", help="Run a third-party harness image on every pilot benchmark and grade it")
    pilot_harness.add_argument("--harness", type=Path, required=True, help="harness/v1 JSON config with a pinned image")
    pilot_harness.add_argument("--limit", type=int, default=1, help="Tasks per benchmark")
    pilot_harness.add_argument("--pilot-only", action="store_true", help="Skip the extra upstream slices")
    pilot_harness.add_argument("--gateway", type=Path, help="magpie gateway JSON: give the harness a temporary key, revoked afterwards")
    pilot_harness.add_argument("--output", type=Path)
    pilot_real = pilot_commands.add_parser("real", help="Real API model on every pilot benchmark; code graded in Docker")
    pilot_real.add_argument("--config", type=Path, required=True)
    pilot_real.add_argument("--models", nargs="+", required=True)
    pilot_real.add_argument("--limit", type=int, default=1, help="Tasks per benchmark")
    pilot_real.add_argument("--max-output-tokens", type=int, default=2048)
    pilot_real.add_argument("--pilot-only", action="store_true", help="Skip the extra upstream slices")
    pilot_real.add_argument("--no-negative-control", action="store_true")
    pilot_real.add_argument("--output", type=Path)
    from .bench import add_parser as add_bench
    add_bench(commands)
    from ..setup.cli import add_data, add_discover, add_env, add_image, add_intake, add_parsers as add_setup, add_serve, add_sota
    from ..setup.cli import add_console
    add_setup(commands)
    add_intake(commands)
    add_sota(commands)
    add_discover(commands)
    add_env(commands)
    add_data(commands)
    add_serve(commands)
    add_console(commands)
    add_image(commands)
    add_commands(commands)
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        env_file = args.env_file if args.env_file is not None else Path(".env")
        if args.env_file is not None or env_file.exists():
            load_env(env_file)
        if args.command == "image":
            from ..setup.cli import run_image
            return run_image(args)
        if args.command == "console":
            from ..setup.cli import run_console
            return run_console(args)
        if args.command == "serve":
            from ..setup.cli import run_serve
            return run_serve(args)
        if args.command == "env":
            from ..setup.cli import run_env
            return run_env(args)
        if args.command == "data":
            from ..setup.cli import run_data
            return run_data(args)
        if args.command == "intake":
            from ..setup.cli import run_intake
            return run_intake(args)
        if args.command == "discover":
            from ..setup.cli import run_discover
            return run_discover(args)
        if args.command == "sota":
            from ..setup.cli import run_sota
            return run_sota(args)
        if args.command in ("models", "setup"):
            from ..setup import cli as setup_cli
            return setup_cli.run_models(args) if args.command == "models" else setup_cli.run_setup(args)
        if args.command == "bench":
            from .bench import execute as bench_execute
            return bench_execute(args)
        if args.command in COMMANDS:
            result = execute(args)
        elif args.command == "pilot":
            from ..benchmarks import pilot
            root = data_root()
            if args.pilot_command == "doctor":
                result = pilot.doctor(root, args.state_dir)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0 if result["ready"] else 2
            if args.pilot_command == "images":
                result = pilot.build_images(root, args.state_dir, no_cache=args.no_cache)
            elif args.pilot_command == "validate":
                result = pilot.validate(root)
            else:
                stamp = time.strftime("%Y%m%dT%H%M%S")
                if args.pilot_command == "fixture":
                    report = pilot.run_fixture(root, args.state_dir)
                    ok = report["all_passed"]
                elif args.pilot_command == "harness":
                    if not 1 <= args.limit <= 50:
                        raise ValueError("--limit must be between 1 and 50")
                    report = pilot.run_external_harness(root, args.state_dir, args.harness, limit=args.limit,
                                                        include_upstream=not args.pilot_only, gateway_path=args.gateway)
                    ok = (not report["reference_leaked"] and not report["secret_leaked"] and report["harness_errors"] == 0
                          and report.get("gateway", {}).get("key_revoked_after_run", True))
                else:
                    if not 1 <= args.limit <= 50:
                        raise ValueError("--limit must be between 1 and 50")
                    report = pilot.run_real(root, args.state_dir, load_config(args.config, args.models), limit=args.limit,
                                            max_output_tokens=args.max_output_tokens, include_upstream=not args.pilot_only)
                    if not args.no_negative_control:
                        report["grader_negative_control"] = pilot.negative_controls(root, args.state_dir)
                    ok = all(m["unscored"] == 0 for m in report["models"])
                output = args.output or args.state_dir / "reports" / f"pilot-{args.pilot_command}-{stamp}.json"
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
                if args.pilot_command == "fixture":
                    summary = {"all_passed": report["all_passed"], "reference_leaked": report["reference_leaked"]}
                elif args.pilot_command == "harness":
                    summary = {k: report[k] for k in ("tasks", "passed", "failed", "harness_errors",
                                                      "reference_leaked", "secret_leaked")}
                    if "gateway" in report:
                        summary["key_revoked_after_run"] = report["gateway"]["key_revoked_after_run"]
                else:
                    summary = {"models": [{k: m[k] for k in ("returned_models", "calls", "scored", "passed", "failed", "unscored")}
                                          | {"config_id": m["model"]["config_id"]} for m in report["models"]],
                               "negative_control_all_rejected": report.get("grader_negative_control", {}).get("all_rejected")}
                print(json.dumps({"output": str(output), "evidence_class": report["evidence_class"], **summary},
                                 ensure_ascii=False, indent=2))
                return 0 if ok else 1
        elif args.command == "history":
            if args.history_command == "fetch":
                catalog = load_catalog(args.catalog, args.artifacts)
                result = {"archives": fetch_archives(catalog, args.archive_dir), "paid_model_calls": 0}
            elif args.history_command == "import":
                if not 1 <= args.retest_limit <= 12032:
                    raise ValueError("retest-limit must be between 1 and 12032")
                import_id, reused = import_history(args.state_dir, args.catalog, args.suite, args.archive_dir, args.artifacts)
                result = export_history(args.state_dir, import_id, args.output_dir, retest_limit=args.retest_limit)
                result["reused_existing_import"] = reused
            elif args.history_command == "export":
                result = export_history(args.state_dir, args.import_id, args.output_dir, retest_limit=args.retest_limit)
            else:
                result = inspect_evidence(args.state_dir, args.evidence_id)
        elif args.command == "fetch":
            path = MMLUProAdapter(args.registry).import_suite(args.state_dir, args.limit, args.seed, args.parquet)
            suite, tasks = load_suite(path)
            result = {"suite": str(path), "snapshot_id": suite["snapshot_id"], "sample": suite["selection"]}
        elif args.command == "doctor":
            result = doctor(load_config(args.config, args.models), tuple(args.require_capabilities))
            if args.suite:
                suite, tasks = load_suite(args.suite)
                result.update(snapshot_id=suite["snapshot_id"], task_count=len(tasks))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["ready"] else 2
        elif args.command == "run":
            from ..maintenance.budget import load_prices
            if (args.budget_usd is None) != (args.prices is None):
                raise ValueError("Use --budget-usd and --prices together")
            models = load_config(args.config, args.models)
            spec = TaskSpec(max_output_tokens=args.max_output_tokens, temperature=args.temperature,
                            reasoning_effort=args.reasoning_effort)
            result = run_suite(args.state_dir, args.suite, models, spec, args.attempts, args.run_id,
                               max_calls=args.max_calls, retry_errors=args.retry_errors, budget_usd=args.budget_usd,
                               prices=load_prices(args.prices) if args.prices else None)
            result["status_counts"] = public_summary(args.state_dir, args.run_id)["status_counts"]
        elif args.command == "rescore":
            result = rescore(args.state_dir, args.run_id)
        elif args.command == "select":
            summary = public_summary(args.state_dir, args.run_id)
            result = {key: summary[key] for key in ("run_id", "synthetic", "status_counts", "failure_candidates", "demo_all_failed", "official_sota_fail")}
        elif args.command == "export":
            summary = export_summary(args.state_dir, args.run_id, args.output)
            result = {"output": str(args.output), "export_hash": summary["export_hash"], "synthetic": summary["synthetic"]}
        elif args.command == "report":
            summary = public_summary(args.state_dir, args.run_id)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(markdown_report(summary), encoding="utf-8")
            result = {"report": str(args.output)}
        else:
            models = load_config(args.config)
            if not all(model.is_mock for model in models):
                raise ValueError("demo only accepts mock model configs")
            suite_path = MMLUProAdapter(args.registry).import_suite(args.state_dir, args.limit, args.seed, args.parquet)
            result = run_suite(args.state_dir, suite_path, models, TaskSpec(), 2, args.run_id, max_calls=100000)
            summary = export_summary(args.state_dir, args.run_id, args.output_dir / "summary.json")
            (args.output_dir / "report.md").write_text(markdown_report(summary), encoding="utf-8")
            result.update(suite=str(suite_path), report=str(args.output_dir / "report.md"),
                          summary=str(args.output_dir / "summary.json"), status_counts=summary["status_counts"])
        print(json.dumps(result, ensure_ascii=False, indent=2))
        # A collection pipeline with failing or stale observers must not look healthy to a scheduler.
        if isinstance(result, dict) and isinstance(result.get("health"), dict) and not result["health"].get("ok", True):
            return 3
        return 0
    except (ValueError, OSError, TypeError, KeyError) as error:
        # Config/manifest parse errors are local; model/provider exceptions are classified in the adapter.
        print(f"dynbench: {error}", file=sys.stderr)
        return 2



if __name__ == "__main__":
    sys.exit(main())
