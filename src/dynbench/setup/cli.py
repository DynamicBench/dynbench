"""``dynbench models scan``, ``dynbench bench search`` and ``dynbench setup``."""
from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
import time
from pathlib import Path

from ..core.resources import data_root
from . import catalog_view, scan


def add_parsers(commands) -> None:
    models = commands.add_parser("models", help="Find which models an endpoint can serve")
    actions = models.add_subparsers(dest="models_command", required=True)
    child = actions.add_parser("scan", help="List /models and probe each model with one small request per capability")
    child.add_argument("--url", required=True, help="OpenAI-compatible base URL, e.g. https://host/v1")
    child.add_argument("--key-env", required=True, help="name of the environment variable holding the key")
    child.add_argument("--models", nargs="+", help="probe only these (default: every listed model)")
    child.add_argument("--probes", nargs="+", default=list(scan.PROBES), choices=scan.ALL_PROBES)
    child.add_argument("--write-config", type=Path, help="write callable models as a model TOML")

    setup = commands.add_parser("setup", help="Choose benchmarks and models, check what is missing, write a run config")
    setup.add_argument("--url", help="OpenAI-compatible base URL")
    setup.add_argument("--key-env", help="environment variable holding the key")
    setup.add_argument("--select", action="append", help="benchmark ids, tags or 'all'; repeatable or comma-separated")
    setup.add_argument("--models", nargs="+", help="model ids to use (non-interactive)")
    setup.add_argument("--judge", help="model id for the judge role")
    setup.add_argument("--probes", nargs="+", default=list(scan.PROBES), choices=scan.ALL_PROBES)
    setup.add_argument("--harness", type=Path, help="injected harness JSON for terminal / swe-patch benchmarks")
    setup.add_argument("--run", action="store_true", help="start the run when the selection is runnable")
    setup.add_argument("--limit", type=int, default=2, help="tasks per benchmark for --run")
    setup.add_argument("--non-interactive", action="store_true", help="no TUI; for scripts and agents")
    setup.add_argument("--output", type=Path, default=Path(".local/dynbench-setup.json"))


def add_sota(commands) -> None:
    sota = commands.add_parser("sota", help="SOTA-Fail screening over bench run journals")
    actions = sota.add_subparsers(dest="sota_command", required=True)
    frozen = actions.add_parser("panel", help="Freeze a model panel (config fingerprints, output budget, attempts) from journals")
    frozen.add_argument("--journal", type=Path, action="append", required=True)
    frozen.add_argument("--panel", nargs="+", required=True, help="model config ids")
    frozen.add_argument("--min-attempts", type=int, required=True, help="scored attempts each model needs per task")
    frozen.add_argument("--note", default="")
    frozen.add_argument("--output", type=Path, required=True)
    child = actions.add_parser("screen", help="Tasks no panel model solved, plus a scorecard per benchmark")
    child.add_argument("--journal", type=Path, action="append", required=True, help="bench run --journal file (repeatable)")
    child.add_argument("--panel", nargs="+", help="model config ids (default: every model in the journals)")
    child.add_argument("--min-attempts", type=int, default=1, help="scored attempts each panel model needs per task")
    child.add_argument("--controls", type=Path, help="bench controls report; failed graders exclude their tasks")
    child.add_argument("--frozen-panel", type=Path, help="sota panel manifest: sets panel and attempts, keeps only its protocol")
    child.add_argument("--output", type=Path)
    for name, text in (("candidates", "Screened candidates with the revision id to approve via `dynbench review`"),
                       ("collect", "Freeze a SOTA-Fail candidate collection from reviewed, screened tasks")):
        sub = actions.add_parser(name, help=text)
        sub.add_argument("--journal", type=Path, action="append", required=True)
        sub.add_argument("--panel", nargs="+")
        sub.add_argument("--min-attempts", type=int, default=1)
        sub.add_argument("--controls", type=Path)
        sub.add_argument("--frozen-panel", type=Path)
        sub.add_argument("--verify", type=Path, help="sota verify JSON report; flagged candidates are automatically excluded")
        if name == "collect":
            sub.add_argument("--target-size", type=int, default=1000)
            sub.add_argument("--max-family-share", type=float, default=.05)
    sync = actions.add_parser("sync-state", help="Update sharded >1,000-task SOTA-Fail / Evolving state from bench run journals & optionally export HF Parquet tables")
    sync.add_argument("--journal", type=Path, action="append", required=True)
    sync.add_argument("--sota-state-dir", type=Path, help="sharded dynamic state directory (default: <state_dir>/sota-state)")
    sync.add_argument("--panel", nargs="+")
    sync.add_argument("--min-attempts", type=int, default=1)
    sync.add_argument("--controls", type=Path)
    sync.add_argument("--frozen-panel", type=Path)
    sync.add_argument("--verify", type=Path, help="optional sota verify JSON report")
    sync.add_argument("--confirm-passes", type=int, default=2, help="independent passing attempts needed to graduate an active task to Evolving")
    sync.add_argument("--export-hf-dir", type=Path, help="optional staging directory to write Hugging Face Parquet + JSONL tables")
    sync.add_argument("--hf-org", default="DynamicBench")
    sync.add_argument("--hf-repo", default="sota-fail")
    st = actions.add_parser("stats", help="Binary + continuous metrics, pass@k / pass^k, Pareto frontier, judge bias and temporal split")
    st.add_argument("--journal", type=Path, action="append", required=True)
    st.add_argument("--cutoff", help="YYYY-MM-DD model knowledge cutoff for pre/post-cutoff contamination split")
    st.add_argument("--output", type=Path)
    cmp = actions.add_parser("compare", help="Paired statistical A-vs-B model comparison (exact McNemar + paired bootstrap 95%% CI)")
    cmp.add_argument("--journal", type=Path, action="append", required=True)
    cmp.add_argument("--model-a", required=True, help="first model config_id")
    cmp.add_argument("--model-b", required=True, help="second model config_id")
    cmp.add_argument("--bootstrap-samples", type=int, default=2000)
    cmp.add_argument("--seed", type=int, default=42)
    cmp.add_argument("--output", type=Path)
    cas = actions.add_parser("cascade", help="Small-model-first filter: drop easy tasks solved by cheap models before frontier runs")
    cas.add_argument("--journal", type=Path, action="append", required=True, help="cheap/small-model bench run journal(s)")
    cas.add_argument("--models", nargs="+", help="cheap model config ids to filter with (default: all in journal)")
    cas.add_argument("--min-solved", type=int, default=1, help="minimum cheap models that must solve a task to drop it")
    cas.add_argument("--drop-unscored", action="store_true", help="do not carry unscored/truncated tasks into the frontier filter")
    cas.add_argument("--quarantine-max-error-rate", type=float, default=None,
                     help="enable per-benchmark quarantine when transient error rate exceeds this threshold (e.g. 0.5)")
    cas.add_argument("--quarantine-min-tasks", type=int, default=3,
                     help="minimum benchmark rows required before error-rate quarantine triggers (default 3)")
    cas.add_argument("--quarantine-max-consecutive-errors", type=int, default=5,
                     help="consecutive transient errors in one benchmark that trigger quarantine (default 5)")
    cas.add_argument("--quarantine-report", type=Path,
                     help="optional path to write standalone dynbench-benchmark-quarantine/v1 JSON report")
    cas.add_argument("--output", type=Path, help="write cascade filter JSON (feed directly into `bench run --task-filter`)")
    ver = actions.add_parser("verify", help="Verify screened SOTA-Fail candidates for extraction/protocol/validity issues before review")
    ver.add_argument("--journal", type=Path, action="append", required=True)
    ver.add_argument("--panel", nargs="+")
    ver.add_argument("--min-attempts", type=int, default=1)
    ver.add_argument("--controls", type=Path)
    ver.add_argument("--frozen-panel", type=Path)
    ver.add_argument("--config", type=Path, help="model TOML (optional; needed only with --judge)")
    ver.add_argument("--judge", help="optional independent judge config_id to audit extracted answers")
    ver.add_argument("--max-judge-audits", type=int, default=20)
    ver.add_argument("--output", type=Path)
    par = actions.add_parser("pareto", help="AA-style Capability-vs-Cost Pareto frontier & cost-optimal 5-stage SOTA-Fail workflow")
    par.add_argument("--journal", type=Path, action="append", required=True, help="pilot or screening bench run journal(s)")
    par.add_argument("--prices", type=Path, help="optional per-model USD/1M token price sheet (TOML or JSON)")
    par.add_argument("--target-tasks", type=int, help="project cost savings onto this many total benchmark tasks")
    par.add_argument("--panel-attempts", type=int, default=3, help="confirmation attempts per flagship panel model (default 3)")
    par.add_argument("--judge", default="judge-model", help="judge model config_id to emit in the Stage 4 audit command")
    par.add_argument("--archive-out", type=Path, help="optional path to write a reproducible dynbench-sota-archive/v1 review bundle")
    par.add_argument("--output", type=Path)
    aln = actions.add_parser("align-sample", help="Sample DynBench FAIL tasks (and optional PASS sanity slice) or compare against an upstream official journal")
    aln.add_argument("--journal", type=Path, action="append", required=True, help="DynBench bench run journal(s) (e.g. muse-spark / gpt-6.1-terra)")
    aln.add_argument("--upstream-journal", type=Path, action="append", help="optional upstream official evaluator journal(s) to compute false-negative disagreement rate")
    aln.add_argument("--models", nargs="+", help="restrict to these model config_ids")
    aln.add_argument("--fail-limit", type=int, default=25, help="max FAIL tasks sampled per benchmark (default 25)")
    aln.add_argument("--pass-limit", type=int, default=5, help="max PASS sanity tasks sampled per benchmark (default 5)")
    aln.add_argument("--seed", type=int, default=42)
    aln.add_argument("--output", type=Path)
    pub = actions.add_parser(
        "publish-site",
        help="Maintainer-gated: write pointer-only results/sota/ snapshot for the static site (zero model calls; never commits)",
    )
    pub.add_argument("--sota-state-dir", type=Path, help="sharded dynamic state directory (default: <state_dir>/sota-state)")
    pub.add_argument("--frozen-panel", type=Path, help="optional frozen panel manifest JSON")
    pub.add_argument("--screen", type=Path, help="optional sota screen JSON report")
    pub.add_argument("--verify", type=Path, help="optional sota verify JSON report")
    pub.add_argument(
        "--audit-summary", "--confirmed-all", dest="audit_summary", type=Path,
        help="optional 0%%-FN consolidated audit summary JSON (confirmed-all.json)",
    )
    pub.add_argument("--hf-bundle-manifest", type=Path, help="optional staged HF bundle manifest.json")
    pub.add_argument("--showcase-dir", type=Path, help="optional curated pointer-only showcase directory (default: results/sota/showcase)")
    pub.add_argument("--output", type=Path, default=Path("results/sota"), help="output directory (default: results/sota)")
    pub.add_argument("--root", type=Path, help="optional DynBench repository root (defaults to data_root)")
    exp_ho = actions.add_parser(
        "export-handoff",
        help="Export pointer-only Stage-1 residual_filter.json + protocol lock handoff_manifest.json for a split-cascade collaborator",
    )
    exp_ho.add_argument("--journal", type=Path, action="append", required=True, help="Stage-1 bench run journal JSONL (repeatable)")
    exp_ho.add_argument("--out-dir", "--output", dest="out_dir", type=Path, required=True, help="output directory for handoff_manifest.json and residual_filter.json")
    exp_ho.add_argument("--benchmark", "--benchmark-id", "--select", dest="benchmark_id", action="append", default=None,
                        help="optional benchmark_id filter (repeatable or comma-separated)")
    exp_ho.add_argument("--allow-unscored", action="store_true",
                        help="allow exporting even when Stage-1 contains unscored (passed=null) tasks; otherwise fail fast")
    exp_ho.add_argument("--root", type=Path, default=None, help="optional DynBench repository root for git_commit and entry_sha256")
    mrg_ho = actions.add_parser(
        "merge-handoff",
        help="Verify zero-drift protocol parity and merge local Stage-1 + remote Stage-2 journals into merged.jsonl and merge_report.json",
    )
    mrg_ho.add_argument("--local-journal", type=Path, action="append", required=True, help="local Stage-1 journal JSONL (repeatable)")
    mrg_ho.add_argument("--remote-journal", type=Path, action="append", default=[], help="remote Stage-2 collaborator journal JSONL (repeatable)")
    mrg_ho.add_argument("--manifest", type=Path, required=True, help="path to handoff_manifest.json exported from Stage 1")
    mrg_ho.add_argument("--out-dir", "--output", dest="out_dir", type=Path, required=True, help="output directory for merged.jsonl and merge_report.json")
    mrg_ho.add_argument("--panel", nargs="+", default=None, help="optional panel model config_ids required for SOTA-Fail candidate admission")
    mrg_ho.add_argument("--min-attempts", type=int, default=1, help="minimum scored failing attempts per panel model (default 1)")
    mrg_ho.add_argument("--no-strict-fingerprint", action="store_true",
                        help="record protocol/fingerprint drift in merge_report.json instead of raising an error")


def _emit_json(report: dict, output: Path | None = None) -> int:
    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding="utf-8")
    print(text, end="")
    return 0


def run_sota(args) -> int:
    if args.sota_command == "publish-site":
        from ..selection.publish_site import publish_site_snapshot
        state_root = getattr(args, "sota_state_dir", None) or (args.state_dir / "sota-state")
        root_dir = getattr(args, "root", None) or data_root()
        report = publish_site_snapshot(
            state_root,
            output_dir=args.output,
            frozen_panel=getattr(args, "frozen_panel", None),
            screen_path=getattr(args, "screen", None),
            verify_path=getattr(args, "verify", None),
            audit_summary_path=getattr(args, "audit_summary", None),
            hf_bundle_manifest=getattr(args, "hf_bundle_manifest", None),
            showcase_dir=getattr(args, "showcase_dir", None),
            root=root_dir,
        )
        return _emit_json(report)
    if args.sota_command == "export-handoff":
        from ..selection.handoff import export_handoff
        report = export_handoff(
            args.journal,
            args.out_dir,
            benchmark_id=args.benchmark_id,
            allow_unscored=bool(args.allow_unscored),
            repo_root=args.root,
        )
        return _emit_json(report)
    if args.sota_command == "merge-handoff":
        from ..selection.handoff import merge_handoff
        report = merge_handoff(
            args.local_journal,
            args.remote_journal,
            args.manifest,
            args.out_dir,
            panel_models=args.panel,
            min_attempts=args.min_attempts,
            strict_fingerprint=not bool(args.no_strict_fingerprint),
        )
        return _emit_json(report)
    from ..selection.screen import controls_status, load_rows, screen
    rows = load_rows(args.journal)
    if args.sota_command == "stats":
        from ..selection.stats import summarize_experiment
        return _emit_json(summarize_experiment(rows, cutoff=getattr(args, "cutoff", None)), args.output)
    if args.sota_command == "compare":
        from ..selection.stats import compare_models
        return _emit_json(compare_models(rows, args.model_a, args.model_b,
                                         bootstrap_samples=args.bootstrap_samples, seed=args.seed), args.output)
    if args.sota_command == "pareto":
        from ..selection.pareto import build_archive_manifest, load_prices, plan_pareto_sota_fail
        prices = load_prices(args.prices) if getattr(args, "prices", None) else None
        report = plan_pareto_sota_fail(
            rows,
            prices=prices,
            target_tasks=getattr(args, "target_tasks", None),
            panel_attempts=getattr(args, "panel_attempts", 3),
            judge_model=getattr(args, "judge", "judge-model"),
        )
        if getattr(args, "archive_out", None):
            screened_all = screen(rows, min_attempts=1)
            archive = build_archive_manifest(args.journal, report, screened=screened_all)
            args.archive_out.parent.mkdir(parents=True, exist_ok=True)
            args.archive_out.write_text(json.dumps(archive, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            report["archive_manifest"] = str(args.archive_out)
        return _emit_json(report, args.output)
    if args.sota_command == "cascade":
        from ..selection.cascade import cascade_filter
        from ..selection.quarantine import CascadeHardHaltError, QuarantinePolicy
        q_policy = None
        if getattr(args, "quarantine_max_error_rate", None) is not None or getattr(args, "quarantine_report", None) is not None:
            q_policy = QuarantinePolicy(
                max_error_rate=0.5 if args.quarantine_max_error_rate is None else args.quarantine_max_error_rate,
                min_tasks=args.quarantine_min_tasks,
                max_consecutive_errors=args.quarantine_max_consecutive_errors,
            )
        try:
            plan = cascade_filter(
                rows,
                models=args.models,
                min_solved=args.min_solved,
                keep_unscored=not args.drop_unscored,
                quarantine_policy=q_policy,
            )
        except CascadeHardHaltError as halt_err:
            if getattr(args, "quarantine_report", None) is not None:
                args.quarantine_report.parent.mkdir(parents=True, exist_ok=True)
                args.quarantine_report.write_text(
                    json.dumps(halt_err.halt_report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
                )
            _emit_json(halt_err.halt_report, args.output)
            return halt_err.exit_code
        if getattr(args, "quarantine_report", None) is not None and "quarantine" in plan:
            args.quarantine_report.parent.mkdir(parents=True, exist_ok=True)
            args.quarantine_report.write_text(
                json.dumps(plan["quarantine"], indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
            )
        return _emit_json(plan, args.output)
    if args.sota_command == "align-sample":
        from ..selection.cascade import compare_fail_alignment, fail_alignment_sample
        if getattr(args, "upstream_journal", None):
            report = compare_fail_alignment(rows, load_rows(args.upstream_journal), models=args.models)
        else:
            report = fail_alignment_sample(
                rows,
                models=args.models,
                fail_per_benchmark=args.fail_limit,
                pass_per_benchmark=args.pass_limit,
                seed=args.seed,
            )
        return _emit_json(report, args.output)
    from ..selection import frozen_panel as frozen
    if args.sota_command == "panel":
        manifest = frozen.freeze_panel(rows, args.panel, min_attempts=args.min_attempts, note=args.note)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        if args.output.exists():
            raise ValueError(f"{args.output} exists; a frozen panel is never overwritten")
        args.output.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(json.dumps({"output": str(args.output), **manifest}, indent=2, ensure_ascii=False))
        return 0
    controls = controls_status(json.loads(args.controls.read_text(encoding="utf-8"))) if args.controls else None
    panel_info = None
    raw_rows = rows
    frozen_manifest = None
    if args.frozen_panel:
        frozen_manifest = frozen.load_panel(args.frozen_panel)
        if args.panel or args.min_attempts != 1:
            raise ValueError("--frozen-panel sets the panel and attempts; drop --panel / --min-attempts")
        rows, dropped = frozen.rows_for_panel(rows, frozen_manifest)
        args.panel = [m["model_config_id"] for m in frozen_manifest["members"]]
        args.min_attempts = frozen_manifest["min_attempts"]
        panel_info = {"panel_hash": frozen_manifest["panel_hash"], "dropped_rows": dropped}
    if args.sota_command == "verify":
        from ..selection.cascade import verify_candidates
        screened = screen(rows, panel=args.panel, min_attempts=args.min_attempts, controls=controls)
        judge_handle = _judge_handle(args) if getattr(args, "judge", None) else None
        report = verify_candidates(rows, screened, judge=judge_handle, max_judge_audits=args.max_judge_audits)
        if panel_info:
            report["frozen_panel"] = panel_info
        return _emit_json(report, args.output)
    if args.sota_command == "sync-state":
        from ..selection.dynamic_state import SotaDynamicState
        verify_report = json.loads(args.verify.read_text(encoding="utf-8")) if getattr(args, "verify", None) else None
        state_root = getattr(args, "sota_state_dir", None) or (args.state_dir / "sota-state")
        mgr = SotaDynamicState(state_root)
        ingest_kwargs = {
            "panel": args.panel,
            "min_attempts": args.min_attempts,
            "controls": controls,
            "verify_report": verify_report,
            "confirm_passes": args.confirm_passes,
        }
        if (
            frozen_manifest is not None
            and "graduation_rows" in inspect.signature(mgr.ingest_bench_journals).parameters
        ):
            ingest_kwargs["graduation_rows"] = frozen.graduation_rows_for_panel(raw_rows, rows, frozen_manifest)
        result = mgr.ingest_bench_journals(rows, **ingest_kwargs)
        if getattr(args, "export_hf_dir", None):
            repo_root = Path.cwd() if (Path.cwd() / "configs").is_dir() else data_root()
            result["hf_export"] = mgr.export_hf_dataset(
                args.export_hf_dir, hf_org=args.hf_org, hf_repo=args.hf_repo, root=repo_root
            )
        return _emit_json(result)
    if args.sota_command in ("candidates", "collect"):
        from ..selection import bench_collection
        verify_report = json.loads(args.verify.read_text(encoding="utf-8")) if getattr(args, "verify", None) else None
        if args.sota_command == "candidates":
            report = screen(rows, panel=args.panel, min_attempts=args.min_attempts, controls=controls)
            result = bench_collection.candidates_for_review(rows, report, verify_report=verify_report)
        else:
            from ..selection.screen import benchmark_facts
            facts = benchmark_facts(data_root() / "configs" / "sources.json")
            families = {bid: f["family"] for bid, f in facts.items() if f.get("family")}
            result = bench_collection.build(args.state_dir, rows, root=data_root(), panel=args.panel,
                                            min_attempts=args.min_attempts, controls=controls,
                                            families=families,
                                            target_size=args.target_size, max_family_share=args.max_family_share,
                                            frozen_panel=panel_info, verify_report=verify_report)
        return _emit_json(result)
    from ..selection.screen import benchmark_facts
    report = screen(rows, panel=args.panel, min_attempts=args.min_attempts, controls=controls,
                    facts=benchmark_facts(data_root() / "configs" / "sources.json"))
    if panel_info:
        report["frozen_panel"] = panel_info
    return _emit_json(report, args.output)


def add_env(commands) -> None:
    env = commands.add_parser("env", help="Get the selected benchmarks ready on this host (images and data)")
    actions = env.add_subparsers(dest="env_command", required=True)
    child = actions.add_parser("pull", help="Build or check shared grader images, then prepare data and task images")
    child.add_argument("--select", action="append", required=True, help="benchmark ids or tags (repeatable)")
    child.add_argument("--limit", type=int, help="tasks per benchmark to prepare (default: entry default_limit)")
    child.add_argument("--force-host", action="store_true", help="prepare benchmarks this host cannot run, too")
    prof = actions.add_parser("profiles", help="List official vs streamlined (lite) execution environments, alignment status, and cost savings")
    prof.add_argument("--target", choices=["windows-desktop", "linux-desktop", "macos-desktop", "swe-patch", "harbor"],
                      help="filter to one environment target")
    align = actions.add_parser("align", help="Record verified Equivalence Alignment Gate results (manifest + oracle + no-op parity) for a lite profile")
    align.add_argument("profile_id", help="lite profile id (e.g. win-lite, linux-container, macos-tart, swe-native-aligned, harbor-pinned-prebuilt)")
    align.add_argument("--manifest-ok", action="store_true", help="environment manifest check passed")
    align.add_argument("--oracle-parity", action="store_true", help="oracle controls passed identically on lite and official")
    align.add_argument("--noop-parity", action="store_true", help="no-op controls failed identically on lite and official")
    align.add_argument("--tasks-checked", type=int, required=True, help="number of tasks checked in parity run")
    align.add_argument("--boot-s", type=float, help="measured boot latency in seconds")
    align.add_argument("--ram-gb", type=float, help="measured peak RAM in GB")
    align.add_argument("--disk-gb", type=float, help="measured image/disk footprint in GB")
    align.add_argument("--note", default="", help="audit note or parity report path")
    comp = actions.add_parser("compose", help="Inspect, render, plan, or locally build 4-layer composable environments")
    comp.add_argument("--list", action="store_true", help="list all declarative base recipes and shared capability packs")
    comp.add_argument("--base", help="base recipe id from environments/base/ (e.g. python-3.12-slim, ubuntu-24.04, cuda-12.4, desktop-linux, android-emulator)")
    comp.add_argument("--pack", action="append", default=[], help="shared capability pack id from environments/packs/ (repeatable)")
    comp.add_argument("--extra-apt", action="append", default=[], help="extra apt package for benchmark overlay (repeatable)")
    comp.add_argument("--extra-pip", action="append", default=[], help="extra pip package for benchmark overlay (repeatable)")
    comp.add_argument("--target-os", default="linux", choices=["linux", "linux-desktop", "windows-desktop", "macos-desktop", "android-emulator"],
                      help="target execution OS")
    comp.add_argument("--desktop-backend", default=None,
                      help="optional desktop/mobile backend override (e.g. docker-linux, docker-kvm-linux, docker-kvm-android, docker-redroid, docker-kvm-macos, remote-macos-runner)")
    comp.add_argument("--gpus", action="store_true", help="enable GPU passthrough for CUDA/GPU workloads")
    comp.add_argument("--gpu-backend", default=None,
                      help="optional GPU backend override (e.g. docker-nvidia, remote-gpu-runner, ssh://<host>, cpu-kernel-precheck)")
    comp.add_argument("--prebuilt-base-registry", default=None,
                      help="optional registry prefix (e.g. ghcr.io/dynamicbench) to reuse prebuilt Layer A base images")
    comp.add_argument("--render", action="store_true", help="print deterministic Dockerfile, spec_hash, and image_tag")
    comp.add_argument("--plan", action="store_true", help="print unified multi-OS host execution plan JSON")
    comp.add_argument("--build", action="store_true", help="build the composed image locally via BuildKit")


def run_env(args) -> int:
    cmd = getattr(args, "env_command", "pull")
    if cmd == "compose":
        from ..platforms.composable_env import (
            ComposableEnvSpec, LocalImageBuilder, OverlaySpec,
            list_bases, list_packs, resolve_host_execution_plan,
        )
        root = data_root()
        if args.list:
            payload = {
                "schema": "dynbench-env-catalog/v1",
                "bases": [b.to_dict() for b in list_bases(root)],
                "packs": [p.to_dict() for p in list_packs(root)],
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0
        _default_base = {
            "linux-desktop": "vm-linux" if (getattr(args, "desktop_backend", None) or "").strip().lower() == "docker-kvm-linux" else "desktop-linux",
            "windows-desktop": "vm-windows",
            "macos-desktop": "vm-macos",
            "android-emulator": "android-emulator",
        }
        base_id = args.base or _default_base.get(args.target_os, "python-3.12-slim")
        overlay = None
        if args.extra_apt or args.extra_pip:
            overlay = OverlaySpec(
                name="cli-extra",
                apt_packages=tuple(args.extra_apt),
                pip_packages=tuple(args.extra_pip),
            )
        spec = ComposableEnvSpec(
            base=base_id,
            packs=tuple(args.pack or ()),
            benchmark_overlay=overlay,
            target_os=args.target_os,
            gpus=bool(args.gpus),
        )
        builder = LocalImageBuilder(root, prebuilt_base_registry=getattr(args, "prebuilt_base_registry", None))
        digest_hex = spec.spec_hash(root)
        result = {
            "schema": "dynbench-env-compose/v1",
            "base": spec.base,
            "packs": list(spec.packs),
            "target_os": spec.target_os,
            "gpus": spec.gpus,
            "spec_hash": digest_hex,
            "image_tag": builder.image_tag(spec),
            "prebuilt_base_tag": spec.prebuilt_base_tag(root),
        }
        want_render = bool(args.render) or (not args.plan and not args.build)
        if want_render:
            result["dockerfile"] = spec.render_dockerfile(root)
        if args.plan:
            result["plan"] = resolve_host_execution_plan(
                spec,
                desktop_backend=getattr(args, "desktop_backend", None),
                gpu_backend=getattr(args, "gpu_backend", None),
            )
        if args.build:
            result["image"] = builder.ensure_built(spec)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    if cmd == "profiles":
        from ..environments import profiles
        print(json.dumps(profiles.report(args.state_dir, target=getattr(args, "target", None)), indent=2, ensure_ascii=False))
        return 0
    if cmd == "align":
        from ..environments import profiles
        rec = profiles.record_alignment(
            args.state_dir, args.profile_id,
            manifest_ok=bool(args.manifest_ok), oracle_parity=bool(args.oracle_parity),
            noop_parity=bool(args.noop_parity), tasks_checked=args.tasks_checked,
            measured_boot_s=args.boot_s, measured_ram_gb=args.ram_gb, measured_disk_gb=args.disk_gb,
            notes=args.note,
        )
        print(json.dumps({"recorded": rec, "profiles": profiles.report(args.state_dir)}, indent=2, ensure_ascii=False))
        return 0 if rec["aligned"] else 1
    from ..benchmarks import images, runner
    from ..benchmarks.base import RunContext, get_kind
    from ..benchmarks.catalog import load_catalog, select
    root = data_root()
    entries = select(load_catalog(root), args.select or ["all"])
    host = catalog_view.host_facts()
    rows = {r["benchmark_id"]: r for r in catalog_view.search(root)}
    needs = catalog_view.requirements([rows[e["benchmark_id"]] for e in entries], None, host)
    blocked = {b["benchmark_id"]: b["problems"] for b in needs["benchmarks"] if b["problems"]}
    ready = [e for e in entries if args.force_host or e["benchmark_id"] not in blocked]
    report = {"host": host, "skipped": blocked if not args.force_host else {}, "images": None, "prepared": {"benchmarks": []}}
    def _needed_shared(entry: dict) -> str | None:
        img = getattr(get_kind(entry["task_kind"]), "image", None)
        if img:
            return img
        if entry.get("task_kind") == "composed":
            grader = (entry.get("composition") or {}).get("grader") or {}
            g_parts = grader.get("of") if grader.get("type") == "all" else [grader]
            for part in g_parts or []:
                if isinstance(part, dict) and part.get("type") in {"script", "program", "kernel-opt"}:
                    img_spec = part.get("image") or {}
                    if "build" not in img_spec and "image" not in img_spec and "base_image" not in img_spec:
                        return "dynbench/script-grader:lock"
        return None

    shared = sorted({_needed_shared(e) for e in ready} - {None})
    if shared:
        missing = []
        for image in shared:
            try:
                images.resolve_image(image, root, args.state_dir)
            except ValueError:
                missing.append(image)
        report["images"] = {"needed": shared, "built": bool(missing), "built_images": []}
        if missing:
            print(f"building needed shared images on demand: {missing}", file=sys.stderr)
            for image in missing:
                short_name = image.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0]
                if short_name in images.IMAGE_CONTEXTS:
                    built_ref = images.ensure_shared_image(short_name, root, args.state_dir)
                    report["images"]["built_images"].append(built_ref)
            report["images"]["lock"] = str(images.lock_path(args.state_dir))
    if ready:
        from ..core import data as ondemand_data
        data_pulls, data_failed = [], []
        for ent in ready:
            if ondemand_data.get_recipe(root, ent):
                try:
                    data_pulls.append(ondemand_data.pull_benchmark(root, args.state_dir, ent))
                except Exception as err:
                    data_failed.append({"benchmark_id": ent["benchmark_id"], "error": f"{type(err).__name__}: {err}"[:300]})
        if data_pulls:
            report["data_pulled"] = data_pulls
        if data_failed:
            report["data_failed"] = data_failed
        failed_ids = {f["benchmark_id"] for f in data_failed}
        runnable = [e for e in ready if e["benchmark_id"] not in failed_ids]
        ctx = RunContext(root, args.state_dir)
        report["prepared"] = runner.prepare(ctx, runnable, args.limit) if runnable else {"benchmarks": []}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    failed = [b for b in (report["prepared"] or {}).get("benchmarks", []) if b.get("failed")]
    return 1 if (failed or report.get("data_failed")) else 0


def add_data(commands) -> None:
    data = commands.add_parser("data", help="On-demand benchmark dataset cache (data/benchmarks/): status, pull, clean")
    actions = data.add_subparsers(dest="data_command", required=True)
    for name, help_text in (
        ("status", "Show on-demand dataset status and local cache footprint"),
        ("pull", "Download and hash-verify on-demand datasets and pinned assets into data/benchmarks/"),
        ("clean", "Remove downloaded caches from data/benchmarks/ (never modifies git-tracked files)"),
    ):
        child = actions.add_parser(name, help=help_text)
        child.add_argument("--select", action="append", default=None, help="benchmark_id, tag or 'all'")
        if name == "pull":
            child.add_argument("--force", action="store_true", help="re-run fetch recipe even if tasks.jsonl exists")
            child.add_argument("--limit", type=int, help="optional row limit passed to fetch recipe")
        if name == "clean":
            child.add_argument("--include-assets", action="store_true", help="also purge shared data/benchmarks/_assets/")


def run_data(args) -> int:
    from ..benchmarks.catalog import load_catalog, select
    from ..core import data as ondemand_data
    root = data_root()
    entries = select(load_catalog(root), args.select or ["all"])
    if args.data_command == "status":
        print(json.dumps(ondemand_data.status(root, args.state_dir, entries), indent=2, ensure_ascii=False))
        return 0
    if args.data_command == "pull":
        pulled, failed = [], []
        for ent in entries:
            try:
                pulled.append(ondemand_data.pull_benchmark(root, args.state_dir, ent, force=args.force, limit=args.limit))
            except Exception as err:
                failed.append({"benchmark_id": ent["benchmark_id"], "error": f"{type(err).__name__}: {err}"[:400]})
        print(json.dumps({"schema": "dynbench-data-pull/v1", "pulled": pulled, "failed": failed}, indent=2, ensure_ascii=False))
        return 1 if failed else 0
    if args.data_command == "clean":
        print(json.dumps(ondemand_data.clean(root, args.state_dir, entries, include_assets=args.include_assets), indent=2, ensure_ascii=False))
        return 0
    return 1


def add_serve(commands) -> None:
    child = commands.add_parser("serve", help="Expose search/scan/setup/run/screen as an MCP server (stdio) or a local HTTP API")
    child.add_argument("--http", type=int, metavar="PORT", help="serve HTTP on 127.0.0.1:PORT instead of MCP over stdio")


def run_serve(args) -> int:
    from ..service.server import serve_http, serve_mcp
    from ..service.tools import Tools
    tools = Tools(args.state_dir)
    if args.http:
        print(f"dynbench HTTP API on http://127.0.0.1:{args.http}/tools", file=sys.stderr)
        serve_http(tools, args.http)
    else:
        serve_mcp(tools)
    return 0


def add_console(commands) -> None:
    child = commands.add_parser("console", help="Read-only local web console: progress, onboarding, dispatch workers and runs, live")
    child.add_argument("--port", type=int, default=4330)
    child.add_argument("--host", default="127.0.0.1", help="bind address (default loopback only; the API is unauthenticated)")
    child.add_argument("--no-build", action="store_true", help="serve site/dist as it is; do not run npm run build when stale")
    child.add_argument("--task", default=None, help="focus a specific task canonical key (opens /dynbench/sota-fail/?task=<key>)")
    # Also accepted after the subcommand (the global --state-dir stays the default).
    child.add_argument("--state-dir", type=Path, default=argparse.SUPPRESS, help="state directory to read (default .local)")


def run_console(args) -> int:
    from urllib.parse import quote
    from ..service.console import Console, build_site, serve, site_is_stale
    root = data_root().resolve()
    site = root / "site"
    if site.is_dir() and not args.no_build and site_is_stale(site):
        if not build_site(site, log=lambda m: print(m, file=sys.stderr)):
            print("console: site build failed or skipped; serving what is in site/dist", file=sys.stderr)
    console = Console(root, args.state_dir)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"console: warning: binding {args.host} exposes the unauthenticated read-only API to the network", file=sys.stderr)
    task_key = getattr(args, "task", None)

    def ready(server):
        base = f"http://{args.host}:{server.server_address[1]}"
        info = {
            "console": f"{base}/dynbench/console/",
            "api": f"{base}/api/overview",
            "sota_fail_api": f"{base}/api/sota-fail/index",
            "state_dir": str(console.state),
            "site_built": (site / "dist").is_dir(),
        }
        if task_key:
            info["task"] = task_key
            info["url"] = f"{base}/dynbench/sota-fail/?task={quote(task_key, safe='')}"
        print(json.dumps(info), flush=True)
    serve(console, args.host, args.port, ready=ready, initial_task=task_key)
    return 0


def add_image(commands) -> None:
    image = commands.add_parser("image", help="Native task images aligned to the official ones")
    actions = image.add_subparsers(dest="image_command", required=True)
    child = actions.add_parser("internalize", help="Rebuild official SWE-bench images natively for this host and check alignment")
    child.add_argument("--select", action="append", required=True, help="swe-patch benchmark id(s) to internalize")
    child.add_argument("--limit", type=int, default=2)
    child.add_argument("--base-image", default="ubuntu:22.04", help="base image (resolved to its digest and recorded)")
    child.add_argument("--output", type=Path)


def run_image(args) -> int:
    from ..benchmarks.base import RunContext, get_kind, sha
    from ..benchmarks.catalog import load_catalog, select
    from ..environments import swe_native
    import pyarrow.parquet as pq
    root = data_root()
    ctx = RunContext(root, args.state_dir)
    results = []
    if not args.select:
        raise ValueError("--select is required for `dynbench image internalize`")
    for entry in select(load_catalog(root), args.select):
        if entry["task_kind"] != "swe-patch":
            raise ValueError(f"{entry['benchmark_id']}: only swe-patch benchmarks can be internalized so far")
        kind = get_kind("swe-patch")
        docker = kind._docker(ctx)
        arch = swe_native.host_arch(docker)
        if docker("image", "inspect", args.base_image, check=False).returncode != 0:
            docker("pull", "-q", args.base_image, timeout=1800)
        # Each instance needs its official image (~3 GB) and a native rebuild (~2.5 GB) on the Docker disk.
        swe_native.require_space(docker, args.base_image, 6 * args.limit)
        if not swe_native.container_dns_ok(docker, args.base_image) and not os.environ.get("DYNBENCH_BUILD_PROXY"):
            raise RuntimeError(swe_native.DNS_HELP)
        repo_digests = json.loads(docker("image", "inspect", "--format", "{{json .RepoDigests}}", args.base_image).stdout)
        base = repo_digests[0] if repo_digests else args.base_image
        records = kind.load(root, entry, args.limit)
        kind._materialize(ctx, entry, records)  # problem statements and patches for the parity check
        wanted = {r.task.payload["instance_id"]: r for r in records}
        table = pq.read_table(kind._parquet(ctx, entry)).to_pylist()
        for row in (r for r in table if r["instance_id"] in wanted):
            record = wanted[row["instance_id"]]
            official = kind.official_image(ctx, entry, record)
            print(f"{record.task.task_id}: reading official image", file=sys.stderr)
            off_manifest = swe_native.manifest(docker, official["image_id"], kind.image_platform)
            print(f"{record.task.task_id}: building native {arch} layers", file=sys.stderr)
            built = swe_native.build(docker, row, off_manifest, arch, base)
            nat_manifest = swe_native.manifest(docker, built["image_id"])
            static = swe_native.compare(off_manifest, nat_manifest)
            native_info = {"image": built["tags"]["instance"], "image_id": built["image_id"], "platform": built["platform"],
                           "source": "native-candidate"}
            print(f"{record.task.task_id}: parity (gold and empty patch on both images)", file=sys.stderr)
            behaviour = kind.parity(ctx, entry, record, native_info)
            report = {"task_id": record.task.task_id, "official_image": record.task.payload["image"],
                      "official_image_id": official["image_id"], **built, "manifest_check": static,
                      "parity": behaviour, "official_python": off_manifest["python"], "native_python": nat_manifest["python"],
                      "aligned": static["aligned"] and behaviour["aligned"],
                      "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
            report["report_sha256"] = sha(json.dumps(report, sort_keys=True))
            swe_native.save_entry(args.state_dir, record.task.task_id, report)
            results.append(report)
    text = json.dumps({"host_arch": results[0]["arch"] if results else None, "results": [
        {"task_id": r["task_id"], "aligned": r["aligned"], "manifest_checks": r["manifest_check"]["checks"],
         "pip_diff": r["manifest_check"]["pip_diff"], "parity": {k: v["agree"] for k, v in r["parity"]["controls"].items()},
         "build_seconds": r["build_seconds"]} for r in results]}, indent=2, ensure_ascii=False)
    if args.output:
        args.output.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(text)
    return 0 if all(r["aligned"] for r in results) else 1


def add_discover(commands) -> None:
    child = commands.add_parser("discover", help="Propose benchmarks we do not track yet (HF, GitHub, arXiv, eval registries); review list only")
    child.add_argument("--query", action="append", help="search words (repeatable; default: benchmark, eval, leaderboard)")
    child.add_argument("--site", action="append", choices=["huggingface", "github", "arxiv", "registries", "all"])
    child.add_argument("--hf-sort", choices=["lastModified", "likes", "downloads", "both"], default="lastModified",
                       help="Hugging Face sort order (use 'likes' or 'both' to avoid noisy recent forks)")
    child.add_argument("--include-gated", action="store_true", help="include gated Hugging Face datasets instead of skipping them")
    child.add_argument("--since-year", type=int, default=2024, help="arXiv papers published on or after this year")
    child.add_argument("--limit", type=int, default=30, help="results per site and query")
    child.add_argument("--since-days", type=int, default=90, help="GitHub: pushed within this many days")
    child.add_argument("--min-relevance", type=int, default=2, help="drop candidates that look less like benchmarks")
    child.add_argument("--stage-tracker", action="store_true", help="include draft tracker.json entries for the top fresh candidates")
    child.add_argument("--output", type=Path)


def run_discover(args) -> int:
    from ..discovery.scout import ALL_SITES, DEFAULT_QUERIES, scout, tracker_proposals
    raw_sites = args.site or ["huggingface", "github"]
    sites = ALL_SITES if "all" in raw_sites else tuple(raw_sites)
    root = data_root()
    report = scout(sources_path=root / "configs" / "sources.json",
                   tracker_path=root / "configs" / "benchmarks" / "tracker.json",
                   queries=tuple(args.query or DEFAULT_QUERIES),
                   sites=sites, limit=args.limit, since_days=args.since_days,
                   hf_sort=getattr(args, "hf_sort", "lastModified"),
                   include_gated=getattr(args, "include_gated", False),
                   since_year=getattr(args, "since_year", 2024),
                   min_relevance=args.min_relevance)
    if getattr(args, "stage_tracker", False):
        report["tracker_proposals"] = tracker_proposals(report)
    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    print(text, end="")
    return 0 if not report["errors"] else 1


def add_search(bench_actions) -> None:
    child = bench_actions.add_parser("search", help="Search the catalog and show what each benchmark needs")
    child.add_argument("query", nargs="*", help="words matched against id, kind, tags, grader")


def run_search(args) -> int:
    rows = catalog_view.search(data_root(), " ".join(args.query))
    print(json.dumps(rows, indent=2, ensure_ascii=False))
    return 0


def _key(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"environment variable {name} is empty; put the key in .env or the shell")
    return value


def run_models(args) -> int:
    report = scan.scan(args.url, _key(args.key_env), models=args.models, probes=args.probes)
    if args.write_config:
        args.write_config.parent.mkdir(parents=True, exist_ok=True)
        args.write_config.write_text(scan.to_toml(report, args.key_env), encoding="utf-8")
        report["config"] = str(args.write_config)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def _pick(title, items, details, preselected=None) -> list[int]:
    from .tui import multi_select
    picked = multi_select(title, items, details, preselected)
    if picked is None:
        raise SystemExit("setup cancelled")
    return picked


def run_setup(args) -> int:
    interactive = not args.non_interactive and sys.stdin.isatty() and sys.stdout.isatty()
    rows = catalog_view.search(data_root())
    if args.select:
        from ..benchmarks.catalog import select_rows
        rows = select_rows(rows, args.select)
    elif interactive:
        details = [f"{r['task_kind']:<22} needs {','.join(r['model_needs'])}"
                   + (" +judge" if "judge" in r["roles"] else "") + (f"  host:{','.join(r['host_needs'])}" if r["host_needs"] else "")
                   for r in rows]
        rows = [rows[i] for i in _pick("DynBench setup — choose benchmarks", [r["benchmark_id"] for r in rows], details)]
    else:
        raise ValueError("--select is required with --non-interactive")
    if not rows:
        raise ValueError("no benchmarks selected")

    url = args.url or (input("Model API base URL (OpenAI-compatible): ").strip() if interactive else None)
    key_env = args.key_env or (input("Environment variable holding the key: ").strip() if interactive else None)
    models: list[dict] = []
    scanned_by_id: dict[str, dict] = {}
    did_scan = False
    if url and key_env:
        print("scanning models (one small request per model and capability)...", file=sys.stderr)
        scan_models = list(args.models) if args.models else None
        if scan_models is not None and args.judge and args.judge not in scan_models:
            scan_models.append(args.judge)
        report = scan.scan(url, _key(key_env), models=scan_models, probes=args.probes)
        did_scan = True
        scanned_by_id = {m["model"]: m for m in report["models"]}
        subject_set = set(args.models) if args.models else None
        models = [m for m in report["models"] if m["callable"] and (subject_set is None or m["model"] in subject_set)]
        if interactive and not args.models and models:
            details = [f"{','.join(m['capabilities'])}" for m in models]
            models = [models[i] for i in _pick("Callable models — choose the ones to evaluate",
                                               [m["model"] for m in models], details)]
    host = catalog_view.host_facts()
    needs = catalog_view.requirements(rows, models, host)
    judge = args.judge
    if needs["needs_judge"] and not judge and interactive and models:
        judge = input(f"Judge model for {', '.join(b['benchmark_id'] for b in needs['benchmarks'] if 'judge' in b['roles'])} "
                      f"[{models[0]['model']}]: ").strip() or models[0]["model"]
    judge_entry = scanned_by_id.get(judge) if judge else None
    if needs["needs_judge"] and not judge:
        for row in needs["benchmarks"]:
            if "judge" in row["roles"]:
                row["problems"].append("needs a judge model (--judge)")
                row["runnable_here"] = False
    elif needs["needs_judge"] and judge and did_scan and (not judge_entry or not judge_entry.get("callable")):
        for row in needs["benchmarks"]:
            if "judge" in row["roles"]:
                row["problems"].append(f"judge model {judge!r} is not callable")
                row["runnable_here"] = False
    harness = str(args.harness) if args.harness else None
    agentic = [r for r in rows if r["task_kind"] in ("terminal", "swe-patch")]
    if agentic and not harness and interactive:
        options = harness_choices()
        labels = ["built-in agent loop (bash block per turn)"] + [o["harness_id"] for o in options]
        details = ["no injection"] + [o["path"] for o in options]
        picked = _pick("Harness for " + ", ".join(r["benchmark_id"] for r in agentic), labels, details, {0})
        harness = options[picked[0] - 1]["path"] if picked and picked[0] > 0 else None
    result = {"schema": "dynbench-setup/v1", "benchmarks": [r["benchmark_id"] for r in rows],
              "endpoint": {"url": url, "key_env": key_env} if url else None,
              "models": [m["model"] for m in models], "judge": judge, "harness": harness, "host": host,
              "requirements": needs}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if url and models:
        toml_models = list(models)
        if judge and judge_entry and judge_entry.get("callable") and all(m["model"] != judge for m in toml_models):
            toml_models.append(judge_entry)
        config = args.output.with_suffix(".models.toml")
        config.write_text(scan.to_toml({"url": url, "models": toml_models}, key_env), encoding="utf-8")
        result["model_config"] = str(config)
    command = run_command(result, args.limit)
    result["run_command"] = command
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    blocked = [b for b in needs["benchmarks"] if not b["runnable_here"]]
    if blocked:
        print(f"\n{len(blocked)} selected benchmark(s) cannot run here yet; see requirements.benchmarks[].problems",
              file=sys.stderr)
    wants_run = args.run or (interactive and command and not blocked and
                             input(f"Run now ({args.limit} task(s) per benchmark, paid requests)? [y/N] ").strip().lower() == "y")
    if wants_run:
        if blocked or not command:
            raise ValueError("selection is not runnable here; fix the problems listed above first")
        import subprocess
        state_dir = getattr(args, "state_dir", None)
        state_args = ["--state-dir", str(state_dir)] if isinstance(state_dir, (str, os.PathLike)) else []
        return subprocess.call([sys.executable, "-m", "dynbench.cli.main", *state_args, *command[1:]])
    return 0


def harness_choices() -> list[dict]:
    """Injected harness configs: the bundled examples and any local copies under .local/configs."""
    found = []
    for base in (data_root() / "examples" / "harnesses", Path(".local") / "configs"):
        for path in sorted(base.rglob("*.json")) if base.exists() else []:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("schema") == "dynbench-injected-harness/v1" and \
                    "REPLACE_WITH" not in str(data.get("image")):
                found.append({"harness_id": data.get("harness_id"), "path": str(path)})
    return found


def run_command(result: dict, limit: int) -> list[str] | None:
    """The ``dynbench bench run`` argv this setup leads to (None when no model config was written)."""
    if not result.get("model_config") or not result["models"]:
        return None
    used: set[str] = set()
    id_by_model: dict[str, str] = {}
    for m in result["models"]:
        if m not in id_by_model:
            id_by_model[m] = scan.sanitize_config_id(m, used)
    if result.get("judge") and result["judge"] not in id_by_model:
        id_by_model[result["judge"]] = scan.sanitize_config_id(result["judge"], used)
    command = ["dynbench", "bench", "run", "--config", result["model_config"], "--models",
               *[id_by_model[m] for m in result["models"]], "--limit", str(limit)]
    for b in result["benchmarks"]:
        command += ["--select", b]
    if result.get("judge"):
        command += ["--role", f"judge={id_by_model[result['judge']]}"]
    if result.get("harness"):
        command += ["--harness", result["harness"]]
    return command


def add_intake(commands) -> None:
    intake = commands.add_parser("intake", help="Benchmark intake: register, inspect, map (agent), convert, check, stage")
    actions = intake.add_subparsers(dest="intake_command", required=True)
    reg = actions.add_parser("register", help="Register one candidate by location")
    reg.add_argument("location", help="hf://datasets/<owner>/<name>, git+https://github.com/<owner>/<repo> or https://.../file.jsonl")
    reg.add_argument("--note", default="")
    disc = actions.add_parser("from-discover", help="Register the top candidates of a `dynbench discover --output` report")
    disc.add_argument("report", type=Path)
    disc.add_argument("--top", type=int, default=10)
    disc.add_argument("--site", default="huggingface", choices=["huggingface", "github"], help="only candidates from this site")
    run = actions.add_parser("run", help="Advance candidates: inspect, agent-drafted mapping, convert, validate, controls")
    run.add_argument("candidate", nargs="*", help="candidate ids (default: every registered or inspected candidate)")
    run.add_argument("--config", type=Path, help="model TOML holding the agent model")
    run.add_argument("--agent", help="config_id of the agent model (e.g. a fast, low-cost model in your TOML)")
    run.add_argument("--mapping", type=Path, help="use this mapping JSON instead of asking the agent")
    run.add_argument("--rows", type=int, default=100, help="tasks to convert per benchmark")
    run.add_argument("--retries", type=int, default=1, help="extra agent attempts after a rejected mapping")
    run.add_argument("--until", choices=["inspected", "staged"], default="staged")
    run.add_argument("--judge", help="config_id of a judge model: judge-qa candidates are calibrated before staging")
    day = actions.add_parser("daily", help="discover -> register new candidates -> run them -> report (repeatable)")
    day.add_argument("--config", type=Path, required=True, help="model TOML holding the agent model")
    day.add_argument("--agent", required=True, help="config_id of the agent model")
    day.add_argument("--top", type=int, default=10, help="new candidates to register per pass")
    day.add_argument("--max-candidates", type=int, default=10, help="candidates to run per pass (caps agent calls)")
    day.add_argument("--rows", type=int, default=100)
    day.add_argument("--discover-report", type=Path, help="use this discover report instead of searching now")
    day.add_argument("--judge", help="config_id of a judge model for judge-qa calibration")
    actions.add_parser("status", help="Candidates by status, with their last event")
    show = actions.add_parser("show", help="One candidate's record and history")
    show.add_argument("candidate")
    integ = actions.add_parser("integrate", help="Maintainer: copy a staged benchmark into benchmarks/ and the catalog")
    integ.add_argument("candidate")
    rej = actions.add_parser("reject", help="Mark a candidate rejected, with a reason")
    rej.add_argument("candidate")
    rej.add_argument("--reason", required=True)


def _agent_adapter(args, config_id: str | None = None):
    if not getattr(args, "config", None):
        raise ValueError("--agent needs --config")
    from ..adapters.models.api import APIModelAdapter
    from ..core.config import load_config
    from ..maintenance.budget import SharedRateLimiter
    endpoint = load_config(args.config, [config_id or args.agent])[0]
    return APIModelAdapter(endpoint, limiter=SharedRateLimiter(args.state_dir))


def _judge_handle(args):
    if not getattr(args, "judge", None):
        return None
    if not getattr(args, "config", None):
        raise ValueError("--judge needs --config")
    from ..benchmarks.base import ModelHandle
    from ..core.config import load_config
    return ModelHandle.from_endpoint(load_config(args.config, [args.judge])[0])


def run_intake(args) -> int:
    from ..intake import pipeline
    from ..intake.registry import Registry
    root, registry = data_root(), Registry(args.state_dir)
    if args.intake_command == "register":
        loc = args.location
        if loc.startswith("hf://datasets/"):
            source, identifier, url = "huggingface", loc.removeprefix("hf://datasets/"), \
                f"https://huggingface.co/datasets/{loc.removeprefix('hf://datasets/')}"
        elif loc.startswith("git+https://"):
            url = loc.removeprefix("git+").removesuffix(".git")
            source, identifier = ("github" if "github.com/" in url else "git"), "/".join(url.split("/")[-2:])
        elif loc.startswith("https://"):
            source, identifier, url = "https", loc.split("://", 1)[1], loc
        else:
            raise ValueError("location must be hf://datasets/..., git+https://... or https://...")
        result = registry.register(source=source, identifier=identifier, location=loc, url=url, note=args.note)
    elif args.intake_command == "from-discover":
        report = json.loads(args.report.read_text(encoding="utf-8"))
        picked = [c for c in report["candidates"] if c["source"] == args.site][:args.top]
        result = [registry.register(source=c["source"], identifier=c["id"], location=c["location"], url=c.get("url"),
                                    license=c.get("license"), kind_guess=c.get("kind_guess"),
                                    note=f"from discover, relevance {c.get('relevance')}")["candidate_id"] for c in picked]
    elif args.intake_command == "daily":
        from ..intake.daily import daily
        report = json.loads(args.discover_report.read_text(encoding="utf-8")) if args.discover_report else None
        result = daily(root, args.state_dir, adapter=_agent_adapter(args), scout_report=report, top=args.top,
                       max_candidates=args.max_candidates, rows=args.rows, judge=_judge_handle(args),
                       log=lambda line: print(line, file=sys.stderr))
    elif args.intake_command == "run":
        adapter = _agent_adapter(args) if args.agent else None
        judge_handle = _judge_handle(args)
        mapping = json.loads(args.mapping.read_text(encoding="utf-8")) if args.mapping else None
        ids = args.candidate or [r["candidate_id"] for r in registry.all() if r["status"] in ("registered", "inspected")]
        result = []
        for cid in ids:
            try:
                record = pipeline.run(root, args.state_dir, cid, adapter=adapter, rows=args.rows, retries=args.retries,
                                      mapping=mapping, until=args.until, judge=judge_handle)
            except Exception as error:  # one candidate's crash must not stop the others
                record = registry.update(registry.get(cid), "needs_review",
                                         note=f"pipeline error: {type(error).__name__}: {error}"[:500])
            result.append({"candidate_id": cid, "status": record["status"], "note": record["history"][-1]["note"]})
            print(json.dumps(result[-1], ensure_ascii=False), file=sys.stderr)
    elif args.intake_command == "status":
        result = {**registry.summary(), "candidates": [
            {"candidate_id": r["candidate_id"], "status": r["status"], "last": r["history"][-1]["note"][:160]}
            for r in registry.all()]}
    elif args.intake_command == "show":
        result = registry.get(args.candidate)
    elif args.intake_command == "integrate":
        result = pipeline.integrate(root, args.state_dir, args.candidate)
    else:
        result = registry.update(registry.get(args.candidate), "rejected", note=args.reason)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0
