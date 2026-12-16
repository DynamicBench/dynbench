"""``dynbench bench {search,queue,kinds,validate,plan,prepare,controls,run,certify}``."""
from __future__ import annotations

import json
import time
from pathlib import Path

from ..core.resources import data_root
from ..benchmarks.base import ModelHandle, RunContext
from ..benchmarks.catalog import DEFAULT_CATALOG, load_catalog, select
from ..benchmarks import capabilities, runner

ACTIONS = ("kinds", "validate", "plan", "prepare", "controls", "run", "certify")


def add_parser(commands) -> None:
    bench = commands.add_parser("bench", help="Catalog-driven benchmarks (any task kind): validate, plan, prepare, controls, run")
    actions = bench.add_subparsers(dest="bench_command", required=True)
    from ..setup.cli import add_search
    add_search(actions)
    queue = actions.add_parser("queue", help="Tracked benchmarks a worker can pick up now (add-benchmark briefs), "
                                             "shared kinds to build first, and what still needs research")
    queue.add_argument("--only", choices=["ready", "kinds", "research", "unavailable"], help="print one part")
    queue.add_argument("--tier", choices=["T0", "T1", "T2", "T3", "S0"], help="filter ready briefs to this priority tier")
    queue.add_argument("--priority", type=int, choices=[1, 2, 3], help="ready briefs up to this priority")
    queue.add_argument("--base", default="main", help="base branch written into each brief")
    for name in ACTIONS:
        child = actions.add_parser(name)
        if name == "kinds":
            continue
        child.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
        if name != "certify":
            child.add_argument("--entry", type=Path, action="append", default=[],
                               help="standalone third-party dynbench-benchmark/v1 JSON entry file (repeatable; no catalog edit needed)")
            child.add_argument("--select", action="append", help="benchmark_id, tag or 'all' (repeatable); default: tag 'default'")
        child.add_argument("--limit", type=int, help="tasks per benchmark (default: entry default_limit or 2)")
        if name == "certify":
            child.add_argument("benchmark_id")
            child.add_argument("--models", nargs="+", help="model config ids for the smoke run (omit to skip it)")
            child.add_argument("--controls-limit", type=int,
                               help="check controls on this many tasks (default: every task; terminal / SWE oracles are slow)")
        if name in {"controls", "run", "certify"}:
            child.add_argument("--config", type=Path, help="model TOML (needed for --judge and run)")
            child.add_argument("--judge", help="config_id of the judge model for judge-graded kinds")
            child.add_argument("--role", action="append", default=[], metavar="NAME=CONFIG_ID",
                               help="fill a model role a benchmark declares (judge, reward_model); repeatable")
            child.add_argument("--max-output-tokens", type=int, default=4096)
            child.add_argument("--reasoning-effort",
                               choices=["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"],
                               help="override reasoning effort sent to reasoning-capable models")
            child.add_argument("--max-steps", type=int, help="agent turns for interactive kinds")
            child.add_argument("--output", type=Path)
        if name in {"run", "controls"}:
            child.add_argument("--env-profile", choices=["auto", "lite", "official"], default="auto",
                               help="execution environment profile: auto (use aligned lite profiles when verified), lite, or official")
        if name == "run":
            child.add_argument("--models", nargs="+", required=True)
            child.add_argument("--journal", type=Path, help="append finished rows here (JSONL)")
            child.add_argument("--task-filter", type=Path,
                               help="JSON task filter from `dynbench sota cascade` (or {benchmark_id: [task_id,...]}); runs only listed tasks")
            child.add_argument("--resume", action="store_true", help="skip rows already in --journal")
            child.add_argument("--swe-images", choices=["auto", "official", "native"], default="auto",
                               help="SWE-bench images: aligned native rebuilds when available (auto), official only, or native only")
            child.add_argument("--keep-answers", action="store_true",
                               help="keep each row's extracted final answer in the local journal (for reviewing candidates)")
            child.add_argument("--attempts", type=int, default=1,
                               help="independent attempts per task and model (SOTA-Fail screening needs several)")
            child.add_argument("--stop-on-pass", action="store_true",
                               help="fail-fast per task: skip remaining attempts as soon as one attempt passes (ideal for 3x cascade screening)")
            child.add_argument("--jobs", type=int, default=1,
                               help="tasks run in parallel per model (shares the model's requests_per_minute; desktop VMs stay serial)")
            child.add_argument("--grade-jobs", type=int, default=None, metavar="N",
                               help="cap concurrent hardware grading/execution (Docker/GPU/KVM) independently of --jobs LLM concurrency")
            child.add_argument("--prefetch-images", action="store_true",
                               help="prefetch upcoming locality-group container images in the background (or set DYNBENCH_PREFETCH_IMAGES=1)")
            child.add_argument("--cache", metavar="SALT", nargs="?", const="attempt-1",
                               help="reuse cached replies for identical requests (re-grading, resuming); SALT labels "
                                    "the attempt so different attempts never share replies")
            child.add_argument("--harness", type=Path,
                               help="harness JSON: container-injected (dynbench-injected-harness/v1 for terminal/swe-patch/harbor) "
                                    "or external stdio (dynbench-harness/v2 for composed/tool/agent tasks)")
            child.add_argument("--trace-dir", type=Path,
                               help="persist ATIF-compatible dynbench-trace/v1 trajectory envelopes under this directory")
            child.add_argument("--gateway", type=Path, help="magpie gateway config; issues a temporary key per run")
            child.add_argument("--gateway-network", default="dynbench-gateway",
                               help="internal Docker network shared with the gateway container")
            child.add_argument("--container-pool", type=int, default=0, metavar="N",
                               help="keep up to N warm read-only grader containers per base image (0 disables pooling)")


def _context(args) -> RunContext:
    from ..core.config import load_config
    judge = None
    if getattr(args, "judge", None):
        if not args.config:
            raise ValueError("--judge needs --config")
        judge = ModelHandle.from_endpoint(load_config(args.config, [args.judge])[0])
    roles = {}
    for item in getattr(args, "role", None) or []:
        name, _, config_id = item.partition("=")
        if name not in capabilities.ROLES - {"subject"} or not config_id:
            raise ValueError(f"--role expects NAME=CONFIG_ID with NAME in {sorted(capabilities.ROLES - {'subject'})}")
        if not args.config:
            raise ValueError("--role needs --config")
        handle = ModelHandle.from_endpoint(load_config(args.config, [config_id])[0])
        if name == "judge":
            if judge is not None and judge.endpoint.config_id != config_id:
                raise ValueError("--judge and --role judge=... disagree")
            judge = handle
        else:
            roles[name] = handle
    options = {"max_steps": getattr(args, "max_steps", None), "jobs": getattr(args, "jobs", 1),
               "grade_jobs": getattr(args, "grade_jobs", None),
               "attempts": getattr(args, "attempts", 1),
               "stop_on_pass": getattr(args, "stop_on_pass", False),
               "keep_answers": getattr(args, "keep_answers", False),
               "swe_images": getattr(args, "swe_images", "auto"),
               "env_profile": getattr(args, "env_profile", "auto"),
               "reasoning_effort": getattr(args, "reasoning_effort", None)}
    if getattr(args, "prefetch_images", False):
        options["prefetch_images"] = True
    if getattr(args, "cache", None):
        options["cache"] = {"salt": args.cache}
    if getattr(args, "trace_dir", None):
        options["trace_dir"] = Path(args.trace_dir)
    if getattr(args, "harness", None):
        from ..execution.harness_v2 import load_harness_spec
        options["harness"] = load_harness_spec(args.harness)
    return RunContext(data_root(), args.state_dir, max_output_tokens=getattr(args, "max_output_tokens", 4096), judge=judge,
                      options=options, roles=roles)


def _write(args, report: dict, action: str) -> Path:
    text = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
        return args.output
    # Two runs finishing in the same second must not overwrite each other's report.
    stem = args.state_dir / "reports" / f"bench-{action}-{time.strftime('%Y%m%dT%H%M%S')}"
    stem.parent.mkdir(parents=True, exist_ok=True)
    for n in range(1000):
        output = stem.with_name(stem.name + (f"-{n}" if n else "") + ".json")
        try:
            with output.open("x", encoding="utf-8") as stream:
                stream.write(text)
            return output
        except FileExistsError:
            continue
    raise FileExistsError(f"no free report name for {stem}")


def _execute_run(args, ctx, catalog, entries, endpoints, harness) -> dict:
    if harness is not None and getattr(harness, "credential", None) == "gateway-key":
        if not args.gateway:
            raise ValueError("this harness uses a temporary gateway key: pass --gateway (or set credential host-key)")
        from ..execution.gateway import GatewayConfig
        gateway = GatewayConfig.load(args.gateway)
        if not gateway.container_base_url:
            raise ValueError("gateway config needs container_base_url for injected harnesses")
        with gateway.run_key([e.model_name for e in endpoints]) as key:
            ctx.options["harness_gateway"] = {"network": args.gateway_network, "base_url": gateway.container_base_url,
                                              "key": key.secret, "key_record": key.public()}
            try:
                return runner.run(ctx, catalog, entries, endpoints, limit=args.limit, journal=args.journal,
                                  resume_from=args.journal if args.resume else None)
            finally:
                ctx.options.pop("harness_gateway", None)
    return runner.run(ctx, catalog, entries, endpoints, limit=args.limit, journal=args.journal,
                      resume_from=args.journal if args.resume else None)


def execute(args) -> int:
    if args.bench_command == "queue":
        from ..benchmarks import dispatch
        report = dispatch.build(dispatch.load(data_root()), args.base)
        if args.tier:
            report["ready"] = [b for b in report["ready"] if b.get("tier") == args.tier]
        if args.priority:
            report["ready"] = [b for b in report["ready"] if (b["priority"] or 4) <= args.priority]
        if isinstance(report.get("counts"), dict):
            report["counts"]["ready"] = len(report["ready"])
        print(json.dumps(report[args.only] if args.only else report, indent=2, ensure_ascii=False))
        return 0
    if args.bench_command == "search":
        from ..setup.cli import run_search
        return run_search(args)
    if args.bench_command == "kinds":
        print(json.dumps(capabilities.export(), indent=2))
        return 0
    if args.limit is not None and not 1 <= args.limit <= 100_000:
        raise ValueError("--limit must be between 1 and 100000")
    root = data_root()
    if args.bench_command == "certify":
        if getattr(args, "entry", None):
            raise ValueError("--entry is not supported with `bench certify`; certify validates an entry under configs/benchmarks/entries/")
        from ..benchmarks.certify import certify
        from ..core.config import load_config
        ctx = _context(args)
        if args.models and not args.config:
            raise ValueError("--models needs --config")
        endpoints = load_config(args.config, args.models) if args.models else None
        report = certify(root, ctx, args.benchmark_id, catalog_path=args.catalog, endpoints=endpoints,
                         limit=args.limit or 2, controls_limit=args.controls_limit)
        if args.output:
            _write(args, report, "certify")
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
        return 0 if report["status"] != "fail" else 1
    catalog = load_catalog(root, args.catalog)
    extra_entries = []
    if getattr(args, "entry", None):
        from ..benchmarks.catalog import read_entry_file, validate_entry
        seen_ids = {e["benchmark_id"] for e in catalog["benchmarks"]}
        for ep in args.entry:
            body = read_entry_file(ep.resolve())
            ent = dict(body["catalog"])
            # Resolve relative tasks/source paths against the entry's directory if outside root
            for key in ("tasks", "source"):
                val = ent.get(key)
                if isinstance(val, str) and not (root / val).exists() and (ep.resolve().parent / val).exists():
                    ent[key] = str((ep.resolve().parent / val).resolve())
            validate_entry(root, ent)
            if ent["benchmark_id"] in seen_ids:
                raise ValueError(f"--entry benchmark_id {ent['benchmark_id']!r} collides with an existing catalog or --entry id")
            seen_ids.add(ent["benchmark_id"])
            extra_entries.append(ent)
        catalog = {**catalog, "benchmarks": list(catalog["benchmarks"]) + extra_entries}
    if extra_entries and not args.select:
        entries = extra_entries
    else:
        entries = select(catalog, args.select)
    if getattr(args, "task_filter", None):
        raw_filter = json.loads(args.task_filter.read_text(encoding="utf-8"))
        only_map = raw_filter.get("only_tasks") if isinstance(raw_filter, dict) and "only_tasks" in raw_filter else raw_filter
        if not isinstance(only_map, dict):
            raise ValueError("--task-filter expects a JSON object mapping benchmark_id -> [task_id, ...]")
        filtered = []
        for ent in entries:
            keep_ids = only_map.get(ent["benchmark_id"])
            if keep_ids is None:
                continue
            if not isinstance(keep_ids, list) or not all(isinstance(t, str) and t for t in keep_ids):
                raise ValueError(f"--task-filter[{ent['benchmark_id']!r}] must be a list of non-empty task_id strings")
            if keep_ids:
                filtered.append({**ent, "only_tasks": list(keep_ids)})
        entries = filtered
        if not entries:
            raise ValueError("--task-filter kept 0 tasks across the selected benchmarks")
    if args.bench_command == "validate":
        print(json.dumps(runner.validate(root, catalog, entries, args.limit, state_dir=args.state_dir), indent=2, ensure_ascii=False))
        return 0
    if args.bench_command == "plan":
        print(json.dumps(runner.plan(root, catalog, entries, args.limit, state_dir=args.state_dir), indent=2, ensure_ascii=False))
        return 0
    ctx = _context(args)
    if args.bench_command == "prepare":
        print(json.dumps(runner.prepare(ctx, entries, args.limit), indent=2, ensure_ascii=False))
        return 0
    if args.bench_command == "controls":
        report = {**runner.controls(ctx, entries, args.limit), "catalog_id": catalog["catalog_id"],
                  "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                  "judge": ctx.judge.describe() if ctx.judge else None}
        output = _write(args, report, "controls")
        print(json.dumps({"output": str(output), "all_ok": report["all_ok"],
                          "benchmarks": {b["benchmark_id"]: {"ok": b["ok"], "controls": len(b["controls"]),
                                                             "failed": [c["control"] + ":" + c["task_id"] for c in b["controls"] if not c["ok"]]}
                                         for b in report["benchmarks"]}}, indent=2, ensure_ascii=False))
        return 0 if report["all_ok"] else 1
    from ..core.config import doctor as model_doctor, load_config
    if not args.config:
        raise ValueError("bench run needs --config")
    endpoints = load_config(args.config, args.models)
    role_endpoints = [h.endpoint for h in ([ctx.judge] + list(ctx.roles.values())) if h is not None]
    ready = model_doctor(list(endpoints) + role_endpoints)
    if not ready["ready"]:
        raise ValueError("model config not ready: " + json.dumps(ready["models"], sort_keys=True))
    gaps = capabilities.model_gaps(entries, endpoints)
    if gaps:
        raise ValueError("models lack inputs these benchmarks need (declare capabilities in the model TOML "
                         "or drop the benchmark): " + json.dumps(gaps, sort_keys=True))
    if args.resume and not args.journal:
        raise ValueError("--resume needs --journal")
    harness = ctx.options.get("harness")
    if harness is not None:
        from ..execution.harness_v2 import ExternalHarnessSpec
        if isinstance(harness, ExternalHarnessSpec):
            supported_v2 = {"composed"}
            if not any(e["task_kind"] in supported_v2 for e in entries):
                raise ValueError(f"--harness (v2) applies to {sorted(supported_v2)} benchmarks; none is selected")
        else:
            injectable = {"terminal", "swe-patch", "harbor"}
            # The v1 harness drives terminal / swe-patch / harbor benchmarks; others run as usual.
            if not any(e["task_kind"] in injectable for e in entries):
                raise ValueError(f"--harness applies to {sorted(injectable)} benchmarks; none is selected")
    from ..execution.managed import managed_endpoints
    role_handles = {"judge": ctx.judge, **ctx.roles} if ctx.judge else dict(ctx.roles)
    everything = list(endpoints) + [h.endpoint for h in role_handles.values() if h is not None]
    # Endpoints served from local containers (judges, reward models) are started here and removed afterwards.
    pool = None
    pool_size = int(getattr(args, "container_pool", 0) or 0)
    if pool_size < 0:
        raise ValueError("--container-pool must be >= 0")
    if pool_size > 0:
        from ..execution.pool import ContainerPool
        pool = ContainerPool(max_per_image=pool_size)
        ctx.options["container_pool"] = pool
    try:
        with managed_endpoints(everything) as live:
            endpoints = [live[e.config_id] for e in endpoints]
            for name, handle in role_handles.items():
                if handle is not None and live[handle.endpoint.config_id] is not handle.endpoint:
                    fresh = ModelHandle.from_endpoint(live[handle.endpoint.config_id])
                    if name == "judge":
                        ctx.judge = fresh
                    else:
                        ctx.roles[name] = fresh
            report = _execute_run(args, ctx, catalog, entries, endpoints, harness)
    finally:
        if pool is not None:
            pool.close()
            ctx.options.pop("container_pool", None)
    output = _write(args, report, "run")
    print(json.dumps({"output": str(output), "models": [
        {"config_id": m["model_config_id"], "returned_models": m["returned_models"],
         **{k: m[k] for k in ("calls", "scored", "passed", "failed", "unscored", "truncated")},
         "pass_rate_ci95": m.get("pass_rate_ci95"),
         "per_benchmark": {b: f"{v['passed']}/{v['calls']}" for b, v in m["per_benchmark"].items()}}
        for m in report["models"]]}, indent=2, ensure_ascii=False))
    return 0 if all(m["unscored"] == 0 for m in report["models"]) else 1
