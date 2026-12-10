from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from .. import api
from ..adapters.benchmarks.jsonl import JSONLBenchmarkAdapter
from ..adapters.benchmarks.mmlu_pro import load_suite
from ..adapters.models.api import APIModelAdapter
from ..core.config import doctor, load_config, load_role_models
from ..core.contracts import BenchmarkVersion, EnvironmentSpec, identifier
from ..core.io import digest, now, read_json, write_json
from ..core.models import TaskSpec
from ..core.resources import data_root
from ..core.store import AuditStore
from ..execution import DockerRunner, DockerTask, HarnessSpec
from ..maintenance.budget import load_prices
from ..publishing.package import package_source
from .maintain import add_audit_parser, run_audit


COMMANDS = {"interfaces", "schema", "maintain", "dataset", "judge", "budget", "schedule", "dedupe", "review", "collection", "evolve", "agent", "harness", "submission", "publish"}


def add_commands(commands):
    interfaces = commands.add_parser("interfaces", help="List feature status and extension contracts")
    interfaces.add_argument("--output", type=Path)
    sch = commands.add_parser("schema").add_subparsers(dest="action", required=True)
    sch.add_parser("list")
    exp = sch.add_parser("export")
    exp.add_argument("--output-dir", type=Path, default=Path("schemas"), help="schema directory (default: schemas)")
    val = sch.add_parser("validate")
    val.add_argument("--entity", required=True)
    val.add_argument("--input", type=Path, required=True)

    maint = commands.add_parser("maintain").add_subparsers(dest="action", required=True)
    daily = maint.add_parser("daily")
    daily.add_argument("--registry", type=Path, required=True)
    daily.add_argument("--force", action="store_true")
    daily.add_argument("--extract", action="store_true")
    worker = maint.add_parser("work")
    worker.add_argument("--max-jobs", type=int, default=10)
    worker.add_argument("--limit", type=int, default=100)
    worker.add_argument("--retry-errors", action="store_true")
    maint.add_parser("status")
    retry = maint.add_parser("requeue")
    retry.add_argument("--job-id", required=True)
    add_audit_parser(maint)

    dataset = commands.add_parser("dataset").add_subparsers(dest="action", required=True).add_parser("import")
    dataset.add_argument("--manifest", type=Path, required=True)
    dataset.add_argument("--limit", type=int, default=100)

    judge = commands.add_parser("judge").add_subparsers(dest="action", required=True).add_parser("rescore")
    judge.add_argument("--source-run-id", required=True)
    judge.add_argument("--run-id", required=True)
    judge.add_argument("--config", type=Path, required=True)
    judge_models = judge.add_mutually_exclusive_group(required=True)
    judge_models.add_argument("--judges", nargs="+")
    judge_models.add_argument("--role", help="Resolve bindings.judges.<role> from the model config")
    judge.add_argument("--rubric", type=Path, required=True)
    judge.add_argument("--max-calls", type=int, default=20)
    judge.add_argument("--max-output-tokens", type=int, default=512)
    judge.add_argument("--retry-unscored", action="store_true")

    budget = commands.add_parser("budget").add_subparsers(dest="action", required=True).add_parser("plan")
    budget.add_argument("--suite", type=Path, required=True)
    budget.add_argument("--config", type=Path, required=True)
    budget.add_argument("--models", nargs="+")
    budget.add_argument("--prices", type=Path, required=True)
    budget.add_argument("--attempts", type=int, default=1)
    budget.add_argument("--max-output-tokens", type=int, default=2048)
    schedule = commands.add_parser("schedule").add_subparsers(dest="action", required=True).add_parser("plan")
    schedule.add_argument("--suite", type=Path, required=True)
    schedule.add_argument("--config", type=Path, required=True)
    schedule.add_argument("--models", nargs="+")
    schedule.add_argument("--previous-runs", nargs="*", default=[])
    schedule.add_argument("--stages", type=Path, help="JSON list of model-ID stages")
    schedule.add_argument("--max-age-days", type=int, default=30)
    schedule.add_argument("--attempts", type=int, default=1)
    schedule.add_argument("--output", type=Path, required=True)

    dedupe = commands.add_parser("dedupe")
    dedupe.add_argument("--suites", nargs="+", type=Path, required=True)
    dedupe.add_argument("--threshold", type=float, default=.85)
    dedupe.add_argument("--output", type=Path, required=True)

    review = commands.add_parser("review")
    review.add_argument("--kind", choices=["task", "submission", "release"], default="task")
    review.add_argument("--entity-id", help="Task revision hash, submission ID or collection content hash")
    review.add_argument("--suite", type=Path)
    review.add_argument("--task-id")
    review.add_argument("--decision", choices=["approved", "rejected", "pending"], required=True)
    review.add_argument("--reviewer", required=True)
    review.add_argument("--reason", required=True)

    collection = commands.add_parser("collection").add_subparsers(dest="action", required=True)
    build = collection.add_parser("build")
    build.add_argument("--run-id", required=True)
    build.add_argument("--target-size", type=int, default=1000)
    build.add_argument("--max-family-share", type=float, default=.05)
    build.add_argument("--families", type=Path)
    build.add_argument("--max-age-days", type=int, default=90)
    control = collection.add_parser("control")
    control.add_argument("--runs", nargs="+", required=True)
    control.add_argument("--limit", type=int, default=100)
    drift = collection.add_parser("drift")
    drift.add_argument("--snapshot", type=Path, required=True)
    drift.add_argument("--run-id", required=True)
    monthly = collection.add_parser("monthly")
    monthly.add_argument("--before", required=True)
    monthly.add_argument("--after", required=True)
    monthly.add_argument("--month", required=True)

    evolution = commands.add_parser("evolve").add_subparsers(dest="action", required=True)
    confirm = evolution.add_parser("confirm")
    confirm.add_argument("--baseline", required=True)
    confirm.add_argument("--confirmations", nargs="+", required=True)
    listing = evolution.add_parser("list")
    listing.add_argument("--month")
    listing.add_argument("--family")
    listing.add_argument("--source")

    agent = commands.add_parser("agent").add_subparsers(dest="action", required=True).add_parser("run")
    agent.add_argument("--suite", type=Path, required=True)
    agent.add_argument("--task-id", required=True)
    agent.add_argument("--config", type=Path, required=True)
    agent.add_argument("--model", required=True)
    agent.add_argument("--run-id", required=True)
    agent.add_argument("--max-steps", type=int, default=1)
    agent.add_argument("--max-seconds", type=int, default=120)
    agent.add_argument("--max-output-tokens", type=int, default=1024)

    harness = commands.add_parser("harness", help="Validate or run a pinned container harness")
    harness_commands = harness.add_subparsers(dest="action", required=True)
    harness_validate = harness_commands.add_parser("validate")
    harness_validate.add_argument("--config", type=Path, required=True)
    harness_run = harness_commands.add_parser("run")
    harness_run.add_argument("--config", type=Path, required=True)
    harness_run.add_argument("--task", type=Path, required=True)
    harness_run.add_argument("--run-id")

    submission = commands.add_parser("submission").add_subparsers(dest="action", required=True).add_parser("validate")
    submission.add_argument("--bundle", type=Path, required=True)
    submission.add_argument("--snapshot", type=Path, required=True)

    publish = commands.add_parser("publish").add_subparsers(dest="action", required=True)
    site = publish.add_parser("site")
    site.add_argument("--runs", nargs="+", required=True)
    site.add_argument("--output-dir", type=Path, required=True)
    release = publish.add_parser("release")
    release.add_argument("--snapshot", type=Path, required=True)
    release.add_argument("--output-dir", type=Path, required=True)
    release.add_argument("--update-leaderboard", type=Path, help="optional results/leaderboard/releases.json to register this published issue")
    release.add_argument("--issue-id", help="optional issue identifier (e.g. 2026-W49) when registering on the leaderboard")
    release.add_argument("--hf-uri", help="optional pinned hf://datasets/... URI for the published snapshot")
    package = publish.add_parser("package")
    package.add_argument("--output", type=Path, default=Path("dist/DynBench-github-source.zip"))
    export_hf = publish.add_parser("export-hf", help="Stage 4-table pointer-only Hugging Face Data Plane bundle (never auto-uploads)")
    export_hf.add_argument("--output", type=Path, required=True, help="local output directory for staged HF Parquet/JSONL tables")
    export_hf.add_argument("--sota-state-dir", type=Path, help="optional sharded SOTA-Fail dynamic state directory")
    export_hf.add_argument("--include-candidates", action="store_true", help="include unreviewed status=='candidate' rows for local maintainer preview only (marks preview_only=true)")
    export_hf.add_argument("--hf-org", default="DynamicBench", help="Hugging Face organization name for README/manifest metadata")
    export_hf.add_argument("--hf-repo", default="dynbench", help="Hugging Face dataset repository name for README/manifest metadata")
    export_hf.add_argument("--root", type=Path, help="optional DynBench repository root (defaults to cwd or packaged data_root)")


def execute(args) -> dict:
    state = args.state_dir
    if args.command == "interfaces":
        result = api.capabilities()
        if args.output:
            write_json(args.output, result)
        return result
    if args.command == "schema":
        from ..core.schema import ENTITIES, schema, validate_entity
        if args.action == "list":
            return {"entities": sorted(ENTITIES)}
        if args.action == "validate":
            return validate_entity(args.entity, read_json(args.input))
        for name in ENTITIES:
            write_json(args.output_dir / (name + ".json"), schema(name))
        return {"output_dir": str(args.output_dir), "schemas": len(ENTITIES)}
    if args.command == "maintain":
        if args.action == "daily":
            result = api.daily(state, api.source_registry(args.registry), force=args.force)
            if args.extract:
                result["extraction"] = api.work(state)
                queue, store = api.WorkQueue(state), AuditStore(state)
                try:
                    result["queue"] = queue.status()
                    for source in result["sources"]:
                        current = store.latest("source", source["source_id"])
                        if current:
                            source["needs_update"] = current.get("needs_update", True)
                finally:
                    queue.close()
                    store.close()
            return result
        if args.action == "work":
            return api.work(state, max_jobs=args.max_jobs, retry=args.retry_errors, limit=args.limit)
        if args.action == "audit":
            return run_audit(args)
        queue = api.WorkQueue(state)
        try:
            if args.action == "requeue":
                queue.retry(args.job_id)
                return {"job_id": args.job_id, "status": "queued"}
            store = AuditStore(state)
            try:
                return {"sources": store.records("source"), "queue": queue.status()}
            finally:
                store.close()
        finally:
            queue.close()
    if args.command == "dataset":
        version = BenchmarkVersion(**read_json(args.manifest))
        if "local_path" in version.assets:
            assets = {**version.assets, "local_path": str((args.manifest.parent / version.assets["local_path"]).resolve())}
            version = BenchmarkVersion(**{**asdict(version), "assets": assets})
        path = JSONLBenchmarkAdapter().import_suite(state, version, args.limit)
        return {"suite": str(path), "paid_model_calls": 0}
    if args.command == "judge":
        judges = load_role_models(args.config, args.role) if args.role else load_config(args.config, args.judges)
        return api.rescore_with_judges(state, args.source_run_id, args.run_id, judges, args.rubric.read_text(),
                                      max_calls=args.max_calls, max_output_tokens=args.max_output_tokens, retry_unscored=args.retry_unscored)
    if args.command == "budget":
        if not 1 <= args.attempts <= 20 or not 1 <= args.max_output_tokens <= 100000:
            raise ValueError("Invalid attempt/token budget")
        _, tasks = load_suite(args.suite)
        return api.plan_calls(tasks, load_config(args.config, args.models), TaskSpec(max_output_tokens=args.max_output_tokens), load_prices(args.prices), args.attempts)
    if args.command == "dedupe":
        tasks = {}
        for path in args.suites:
            _, rows = load_suite(path)
            for task in rows:
                if task.problem_id in tasks and task.revision_hash != tasks[task.problem_id].revision_hash:
                    raise ValueError("Analyze different revisions in separate duplicate reviews")
                tasks[task.problem_id] = task
        result = api.TokenSimilarityIndex().analyze(list(tasks.values()), args.threshold)
        write_json(args.output, result)
        return {"output": str(args.output), "exact_groups": len(result["exact_groups"]), "near_pairs": len(result["near_pairs"])}
    if args.command == "schedule":
        _, tasks = load_suite(args.suite)
        result = api.IncrementalScheduler().plan(state, tasks, load_config(args.config, args.models), TaskSpec(), args.previous_runs,
                attempts=args.attempts, max_age_days=args.max_age_days, stages=read_json(args.stages) if args.stages else None)
        write_json(args.output, result)
        return {"output": str(args.output), "planned_jobs": len(result["jobs"]), "paid_model_calls": 0}
    if args.command == "review":
        entity = args.entity_id
        if args.suite:
            if args.kind != "task" or not args.task_id or entity:
                raise ValueError("Task review requires --suite and --task-id, or a revision --entity-id")
            _, tasks = load_suite(args.suite)
            matches = [t for t in tasks if t.problem_id == args.task_id]
            if not matches:
                raise ValueError("Task not found in suite")
            entity = matches[0].revision_hash
        if not entity:
            raise ValueError("Review requires entity identity")
        return api.review(state, entity, args.decision, args.reviewer, args.reason, kind=args.kind)
    if args.command == "collection":
        if args.action == "build":
            return api.build_fail_collection(state, args.run_id, target_size=args.target_size, max_family_share=args.max_family_share,
                                             families=read_json(args.families) if args.families else None, max_age_days=args.max_age_days)
        if args.action == "control":
            return api.build_control(state, args.runs, limit=args.limit)
        if args.action == "drift":
            return api.check_control(state, args.snapshot, args.run_id)
        import re
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", args.month):
            raise ValueError("Use YYYY-MM")
        comparison = api.compare_runs(state, args.before, args.after)
        if not comparison["comparable"]:
            return comparison
        from ..selection.governance import run_data
        _, bt, _, _ = run_data(state, args.before)
        _, at, _, _ = run_data(state, args.after)
        members = [{"problem_id": key, "revision_hash": bt[key].revision_hash} for key in sorted(bt.keys() & at.keys()) if bt[key].revision_hash == at[key].revision_hash]
        return api.freeze(state, "monthly", {"month": args.month, "protocol_hash": comparison["protocol_hash"],
            "members": members, "actual_size": len(members), "target_size": len(members), "comparison": comparison})
    if args.command == "evolve":
        return api.confirm_evolution(state, args.baseline, args.confirmations) if args.action == "confirm" else api.evolution_view(state, month=args.month, family=args.family, source=args.source)
    if args.command == "agent":
        return run_agent(args)
    if args.command == "harness":
        spec = HarnessSpec.from_mapping(read_json(args.config))
        if args.action == "validate":
            return {"harness_id": spec.harness_id, "protocol_hash": spec.protocol_hash, "ready": True}
        task_data = read_json(args.task)
        task = DockerTask(task_id=task_data["task_id"], payload=task_data["payload"],
                          benchmark_id=task_data.get("benchmark_id", "custom"),
                          source_revision=task_data.get("source_revision", "unknown"))
        return asdict(DockerRunner().run(spec, task, run_id=args.run_id, state_dir=state))
    if args.command == "submission":
        return api.validate_submission(state, args.bundle, args.snapshot)
    if args.command == "publish":
        if args.action == "site":
            return api.build_site(state, args.runs, args.output_dir)
        if args.action == "release":
            res = api.release(state, args.snapshot, args.output_dir)
            if getattr(args, "update_leaderboard", None):
                res["leaderboard_update"] = api.upsert_leaderboard_release(
                    Path(res["release"]),
                    args.update_leaderboard,
                    issue_id=getattr(args, "issue_id", None),
                    hf_dataset_uri=getattr(args, "hf_uri", None),
                )
            return res
        if args.action == "export-hf":
            if args.root is not None:
                repo_root = args.root
            elif (Path.cwd() / "configs" / "benchmarks" / "catalog.json").is_file():
                repo_root = Path.cwd()
            else:
                repo_root = data_root()
            return api.export_hf_bundle(
                repo_root,
                args.output,
                sota_state_dir=args.sota_state_dir,
                include_candidates=args.include_candidates,
                hf_org=args.hf_org,
                hf_repo=args.hf_repo,
            )
        return package_source(Path.cwd(), args.output)
    raise ValueError("Unknown operational command")


def run_agent(args) -> dict:
    from ..adapters.agents import DirectAgent
    from ..core.contracts import AgentInput
    from ..graders.rule import MultipleChoiceGrader
    from ..maintenance.runner import run_lock
    identifier(args.run_id)
    if not 1 <= args.max_output_tokens <= 100000:
        raise ValueError("Invalid output token limit")
    _, tasks = load_suite(args.suite)
    matches = [t for t in tasks if t.problem_id == args.task_id]
    if not matches:
        raise ValueError("Agent task not in suite")
    task = matches[0]
    model = load_config(args.config, [args.model])[0]
    if not doctor([model])["ready"]:
        raise ValueError("Missing model credentials")
    environment = EnvironmentSpec(max_steps=args.max_steps, max_seconds=args.max_seconds)
    spec = TaskSpec(runner="direct-agent/v1", max_output_tokens=args.max_output_tokens,
                    environment="remote-session/" + digest(asdict(environment)))
    agent = DirectAgent(APIModelAdapter(model, limiter=api.SharedRateLimiter(args.state_dir)))
    protocol = agent.protocol(spec, environment)
    protocol_hash = digest(protocol)
    fingerprint = digest([task.revision_hash, protocol, model.local_fingerprint()])
    directory = args.state_dir / "agent-runs" / args.run_id
    with run_lock(args.state_dir, args.run_id):
        manifest_path, result_path = directory / "manifest.json", directory / "result.private.json"
        if manifest_path.exists():
            if read_json(manifest_path)["fingerprint"] != fingerprint:
                raise ValueError("Agent run ID has different configuration")
            if not result_path.exists():
                raise ValueError("Agent run interrupted; inspect local state before using a new run ID")
            return {"run_id": args.run_id, "result": str(result_path), "model_calls": 0, "reused": True}
        if not agent.environment.check(environment)["ready"]:
            raise ValueError("Environment dependency unavailable")
        write_json(manifest_path, {"run_id": args.run_id, "fingerprint": fingerprint, "created_at": now(),
            "task_revision": task.revision_hash, "protocol_hash": protocol_hash, "protocol": protocol,
            "model": model.identity(), "synthetic": model.is_mock}, immutable=True)
        result = agent.run(AgentInput(task.model_input()), spec, environment)
        score = MultipleChoiceGrader().score(task, result.response) if result.response else None
        write_json(result_path, {"result": asdict(result), "score": asdict(score) if score else None}, immutable=True)
        return {"run_id": args.run_id, "status": result.status, "result": str(result_path), "model_calls": agent.calls,
                "protocol_hash": protocol_hash, "official_leaderboard_eligible": False}
