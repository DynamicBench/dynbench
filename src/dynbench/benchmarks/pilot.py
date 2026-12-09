"""Single entry point for the five-benchmark pilot on one Linux Docker host.

``dynbench pilot`` wraps the steps a new user needs after configuring
``.env`` and a model TOML:

* ``doctor``   - preflight Docker, egress network, images and catalog (no API calls)
* ``images``   - build the pilot harness/grader images and pin them in a lock file
* ``validate`` - offline catalog, task-hash and answer-isolation checks
* ``fixture``  - deterministic fixture harness in Docker (boundary evidence only)
* ``real``     - real API model on every benchmark, code graded in Docker

Reports keep hashes only: no prompts, raw responses, extracted answers or keys.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from dataclasses import asdict, replace
from pathlib import Path

from ..adapters.benchmarks.container import ContainerTaskRecord
from .base import RunContext, get_kind, run_id, sha, stamp as _stamp
from .images import (DEFAULT_GRADER, IMAGE_CONTEXTS, build_images, context_digest,
                                grader_spec, image_present as _image_present_impl, lock_path)
from .kinds.code import grade_code
from .kinds.rule import extract_final
from ..core.io import file_digest, read_json
from ..execution.docker import DockerRunner, HarnessSpec

__all__ = [
    "CATALOG", "DEFAULT_GRADER", "IMAGE_CONTEXTS", "PILOT_KINDS", "PROMPTS",
    "build_images", "doctor", "extract_final", "grade_code", "grader_spec",
    "harness_spec", "load_catalog", "load_records", "resolve_image",
    "run_external_harness", "run_fixture", "run_real", "validate",
]

CATALOG = Path("configs/examples/benchmarks.pilot.json")
PILOT_KINDS = ("mcq", "math", "math-expr", "code")
# Kept for callers that read the pilot prompts; the kinds own the real values.
PROMPTS = {name: (get_kind(name).prompt_template, get_kind(name).grader_id) for name in PILOT_KINDS}


def load_catalog(root: Path) -> dict:
    """The three-benchmark pilot catalog (v1). New benchmarks go in configs/benchmarks/catalog.json."""
    catalog = read_json(root / CATALOG)
    entries = catalog.get("benchmarks", [])
    if len(entries) != 3 or len({e.get("benchmark_id") for e in entries}) != 3:
        raise ValueError("pilot catalog must contain three distinct benchmarks")
    for entry in entries + catalog.get("upstream_slices", []):
        if entry.get("task_kind") not in PILOT_KINDS or entry.get("provenance") not in {"upstream", "authored-fixture"}:
            raise ValueError(f"pilot entry {entry.get('benchmark_id')} needs task_kind and provenance")
    return catalog


def load_records(root: Path, entry: dict, limit: int) -> tuple[ContainerTaskRecord, ...]:
    return get_kind(entry.get("task_kind", "code")).load(root, entry, limit)


def harness_spec(path: Path) -> HarnessSpec:
    return HarnessSpec.from_mapping(read_json(path))


def _image_present(image: str, docker: str = "docker") -> bool:
    return _image_present_impl(image, docker)


def resolve_image(image: str, root: Path, state_dir: Path) -> tuple[str, str]:
    """Return (image, source). A fresh local build lock wins over the example pin."""
    name = image.split("@", 1)[0].rsplit("/", 1)[-1]
    path = lock_path(state_dir)
    if name in IMAGE_CONTEXTS and path.exists():
        entry = read_json(path).get(name)
        if entry and entry.get("context_sha256") == context_digest(root / IMAGE_CONTEXTS[name]):
            if _image_present(entry["image"]):
                return entry["image"], "local-build-lock"
    if _image_present(image):
        return image, "config-pinned"
    raise ValueError(f"image {image} is not on this Docker host; run `dynbench pilot images` first")


# ---------------------------------------------------------------- doctor / validate

def _proxy_reachable(proxy: str) -> bool:
    from urllib.parse import urlsplit
    parsed = urlsplit(proxy)
    host = "172.17.0.1" if parsed.hostname == "host.docker.internal" else parsed.hostname
    try:
        with socket.create_connection((host, parsed.port or 80), timeout=3):
            return True
    except OSError:
        return False


def doctor(root: Path, state_dir: Path) -> dict:
    checks = {}
    daemon = DockerRunner().check()
    checks["docker_daemon"] = {"ok": bool(daemon.get("ready")), **{k: daemon.get(k) for k in ("version", "architecture", "operating_system")},
                               "fix": None if daemon.get("ready") else "install Docker Engine and add your user to the docker group, then re-login"}
    catalog = load_catalog(root)
    networks = set()
    if daemon.get("ready"):
        out = subprocess.run(["docker", "network", "ls", "--format", "{{.Name}}"], capture_output=True, text=True, timeout=30).stdout
        networks = set(out.split())
    needs_egress = []
    for entry in catalog["benchmarks"]:
        spec = harness_spec(root / entry["harness"])
        if spec.network == "model-api-only":
            needs_egress.append((entry["benchmark_id"], spec))
    for benchmark_id, spec in needs_egress:
        ok_net = spec.network_name in networks
        ok_proxy = _proxy_reachable(spec.network_proxy)
        checks[f"egress:{benchmark_id}"] = {"ok": ok_net and ok_proxy, "network": spec.network_name, "network_present": ok_net,
                                           "proxy_reachable": ok_proxy,
                                           "fix": None if ok_net and ok_proxy else "sudo bash scripts/host/setup_allowlist_proxy.sh (one-time, root)"}
    images = {}
    for name, default in (("pilot-harness", harness_spec(root / catalog["benchmarks"][0]["harness"]).image),
                          ("python-code-grader", DEFAULT_GRADER)):
        try:
            images[name] = dict(zip(("image", "source"), resolve_image(default, root, state_dir)))
            images[name]["ok"] = True
        except ValueError:
            images[name] = {"ok": False, "fix": "dynbench pilot images"}
    checks["images"] = {"ok": all(i["ok"] for i in images.values()), **images}
    return {"ready": all(c["ok"] for c in checks.values()), "paid_requests": 0, "checks": checks}


def validate(root: Path) -> dict:
    catalog = load_catalog(root)
    rows = []
    for entry in catalog["benchmarks"] + catalog.get("upstream_slices", []):
        records = load_records(root, entry, entry.get("pilot_limit", 2))
        if any("reference" in r.task.payload for r in records) or any(r.reference is None for r in records):
            raise ValueError(f"reference isolation broken for {entry['benchmark_id']}")
        row = {"benchmark_id": entry["benchmark_id"], "tasks": len(records), "task_kind": entry["task_kind"],
               "provenance": entry["provenance"], "task_sha256": file_digest(root / entry["tasks"])}
        if entry.get("harness"):
            spec = harness_spec(root / entry["harness"])
            row.update(harness_id=spec.harness_id, protocol_hash=spec.protocol_hash)
        rows.append(row)
    return {"catalog_id": catalog["catalog_id"], "paid_requests": 0, "benchmarks": rows}


# ---------------------------------------------------------------- fixture

def run_fixture(root: Path, state_dir: Path) -> dict:
    """Deterministic harness answers; proves protocol/isolation/grader only."""
    catalog = load_catalog(root)
    runner = DockerRunner()
    grader_image, grader_source = resolve_image(DEFAULT_GRADER, root, state_dir)
    stamp, out = _stamp(), []
    for entry in catalog["benchmarks"]:
        spec = harness_spec(root / entry["harness"])
        image, source = resolve_image(spec.image, root, state_dir)
        spec = replace(spec, image=image)
        rows = []
        for record in load_records(root, entry, entry["pilot_limit"]):
            rid = run_id("pilot-fixture", stamp, entry["benchmark_id"], record.task.task_id)
            evidence = runner.run(spec, record.model_task(), run_id=rid, state_dir=state_dir)
            row = {"task_id": record.task.task_id, "status": evidence.status, "exit_code": evidence.exit_code,
                   "image": evidence.image, "image_digest": evidence.image_digest, "image_source": source,
                   "network": spec.network, "result_mode": spec.result_mode,
                   "reference_exposed_to_harness": any(e.get("reference_present") is True for e in evidence.trace)}
            result = evidence.result or {}
            if entry["task_kind"] == "code":
                row["grader"] = grade_code(runner, grader_image, record, result.get("code") or "", rid + "-g", state_dir)
                row["grader"]["grader_image_source"] = grader_source
                row["passed"] = row["grader"]["passed"]
            else:
                text = result.get("answer") or result.get("text") or ""
                row["passed"] = evidence.status == "completed" and str(text).strip() == str(record.reference["answer"])
            rows.append(row)
        out.append({"benchmark_id": entry["benchmark_id"], "provenance": entry["provenance"],
                    "harness_id": spec.harness_id, "protocol_hash": spec.protocol_hash, "tasks": rows})
    leaked = any(r["reference_exposed_to_harness"] for b in out for r in b["tasks"])
    return {"schema": "dynbench-pilot-fixture/v1", "evidence_class": "fixture_harness",
            "note": "fixed answers baked into the harness image; not a model score",
            "catalog_id": catalog["catalog_id"], "benchmarks": out, "reference_leaked": leaked,
            "all_passed": not leaked and all(r["passed"] for b in out for r in b["tasks"])}


def negative_controls(root: Path, state_dir: Path) -> dict:
    """Wrong and empty submissions must be rejected by the real Docker grader."""
    catalog = load_catalog(root)
    ctx = RunContext(root, state_dir)
    kind = get_kind("code")
    rows = []
    for entry in catalog["benchmarks"] + catalog.get("upstream_slices", []):
        if entry["task_kind"] != "code":
            continue
        for row in kind.controls(ctx, entry, load_records(root, entry, 1)):
            rows.append({"benchmark_id": entry["benchmark_id"], **{k: v for k, v in row.items() if k not in {"ok", "expected_pass", "observed_pass"}}})
    return {"evidence_class": "grader_negative_control", "results": rows,
            "all_rejected": bool(rows) and all(r["passed"] is False and r["grader_executed_in_docker"] for r in rows)}


def run_external_harness(root: Path, state_dir: Path, harness_path: Path, *, limit: int = 1,
                         include_upstream: bool = True, gateway_path: Path | None = None) -> dict:
    """Run a third-party harness image on every pilot benchmark and grade it.

    The harness only gets the answer-blind task. Answers are checked by exact
    match; code goes through the same Docker grader as API models. Raw
    harness output is not stored, only hashes and verdicts. With a magpie
    gateway config the harness gets a temporary key held to the configured
    models instead of any host credential; the key is revoked afterwards.
    """
    spec = harness_spec(harness_path)
    if gateway_path is None:
        return _external_harness(root, state_dir, spec, limit, include_upstream, {}, None)
    from ..execution.gateway import GatewayConfig, harness_env, revoked
    config = GatewayConfig.load(gateway_path)
    if spec.env_passthrough:
        raise ValueError("a gateway run must not pass host credentials into the harness")
    if not config.container_base_url or not config.models:
        raise ValueError("gateway config needs container_base_url and models for a harness run")
    with config.run_key() as key:
        report = _external_harness(root, state_dir, spec, limit, include_upstream,
                                   harness_env(config.container_base_url, key, config.protocol), key)
    report["gateway"] = {"gateway": "magpie", "key": key.public(), "key_revoked_after_run": revoked(config, key)}
    return report


def _external_harness(root, state_dir, spec, limit, include_upstream, env, key) -> dict:
    catalog = load_catalog(root)
    entries = catalog["benchmarks"] + (catalog.get("upstream_slices", []) if include_upstream else [])
    runner = DockerRunner()
    grader_image, grader_source = resolve_image(DEFAULT_GRADER, root, state_dir)
    stamp, rows = _stamp(), []
    for entry in entries:
        kind = entry["task_kind"]
        for record in load_records(root, entry, limit):
            rid = run_id("ext", stamp, spec.harness_id, entry["benchmark_id"], record.task.task_id)
            task = record.model_task()
            evidence = runner.run(spec, task, run_id=rid, state_dir=state_dir, env=env)
            result = evidence.result or {}
            secrets = [os.environ[n] for n in spec.env_passthrough if os.environ.get(n)] + ([key.secret] if key else [])
            row = {"benchmark_id": entry["benchmark_id"], "provenance": entry["provenance"], "task_kind": kind,
                   "task_id": record.task.task_id, "status": evidence.status, "exit_code": evidence.exit_code,
                   "seconds": round(evidence.duration_seconds, 2), "image_digest": evidence.image_digest,
                   "reference_in_harness_input": "reference" in task.payload,
                   "trace": [{k: v for k, v in e.items() if k in {"event", "kind", "returned_model", "finish_reason",
                                                                  "usage", "reference_present", "seconds"}}
                             for e in evidence.trace][:5],
                   "secret_in_evidence": any(x in json.dumps(asdict(evidence)) for x in secrets),
                   "result_sha256": sha(json.dumps(result, sort_keys=True))}
            if kind == "code":
                code = result.get("code") if isinstance(result.get("code"), str) else ""
                row["submission_sha256"] = sha(code)
                row["grading"] = {**grade_code(runner, grader_image, record, code, rid + "-g", state_dir),
                                  "grader_image_source": grader_source}
                row["passed"] = evidence.status == "completed" and row["grading"]["passed"]
            else:
                answer = str(result.get("answer", "")).strip().upper().replace(",", "")
                row["passed"] = evidence.status == "completed" and answer == str(record.reference["answer"]).replace(",", "")
            rows.append(row)
    return {"schema": "dynbench-pilot-external-harness/v1", "evidence_class": "external_harness",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "catalog_id": catalog["catalog_id"],
            "harness": {"harness_id": spec.harness_id, "image": spec.image, "protocol_hash": spec.protocol_hash,
                        "network": spec.network, "network_allowlist": list(spec.network_allowlist),
                        "env_passthrough": list(spec.env_passthrough), "read_only_root": spec.read_only_root,
                        "memory_mb": spec.memory_mb, "pids_limit": spec.pids_limit},
            "grader_image": grader_image, "limit_per_benchmark": limit,
            "tasks": len(rows), "passed": sum(r["passed"] is True for r in rows),
            "failed": sum(r["passed"] is not True for r in rows),
            "harness_errors": sum(r["status"] != "completed" for r in rows),
            "reference_leaked": any(r["reference_in_harness_input"] or any(t.get("reference_present") for t in r["trace"])
                                    for r in rows),
            "secret_leaked": any(r["secret_in_evidence"] for r in rows), "results": rows}


# ---------------------------------------------------------------- real model

def _leaks(record: ContainerTaskRecord, prompt: str) -> bool:
    return get_kind("code").leaks(record, prompt)


def run_real(root: Path, state_dir: Path, models, *, limit: int = 1, max_output_tokens: int = 2048,
             include_upstream: bool = True) -> dict:
    """Pilot catalog through the task-kind plugins (same rows as ``dynbench bench run``)."""
    from .base import ModelHandle
    from ..core.config import doctor as model_doctor

    ready = model_doctor(list(models))
    if not ready["ready"]:
        raise ValueError("model config not ready: " + json.dumps(ready["models"], sort_keys=True))
    catalog = load_catalog(root)
    entries = catalog["benchmarks"] + (catalog.get("upstream_slices", []) if include_upstream else [])
    ctx = RunContext(root, state_dir, max_output_tokens=max_output_tokens)
    reports = []
    for endpoint in models:
        model = ModelHandle.from_endpoint(endpoint)
        rows = []
        for entry in entries:
            kind = get_kind(entry["task_kind"])
            for record in load_records(root, entry, limit):
                rows.append(kind.run_task(ctx, entry, record, model))
        scored = [r for r in rows if r.get("passed") is not None]
        reports.append({"model": endpoint.identity(), "model_config_fingerprint": model.fingerprint,
                        "returned_models": sorted({r["returned_model"] for r in rows if r.get("returned_model")}),
                        "calls": len(rows), "scored": len(scored),
                        "passed": sum(r["passed"] is True for r in scored),
                        "failed": sum(r["passed"] is False for r in scored),
                        "unscored": len(rows) - len(scored),
                        "truncated": sum(r.get("output_truncated") is True for r in rows),
                        "usage_totals": {k: sum((r.get("usage") or {}).get(k) or 0 for r in rows)
                                         for k in ("input_tokens", "output_tokens", "reasoning_tokens", "cached_input_tokens")},
                        "results": rows})
    return {"schema": "dynbench-pilot-real/v1", "evidence_class": "real_model", "catalog_id": catalog["catalog_id"],
            "limit_per_benchmark": limit, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "note": "prompts, raw responses, extracted answers and credentials are not stored; hashes only",
            "models": reports}
