"""Summarise a directory tree of dynbench-desktop-episode records into one machine-readable report."""
import json, sys, collections
from pathlib import Path

root = Path(sys.argv[1]); out = Path(sys.argv[2])
platforms = {}
for pdir in sorted(p for p in root.iterdir() if p.is_dir()):
    recs = [json.loads(f.read_text()) for f in sorted(pdir.glob("*.json"))]
    if not recs:
        continue
    tasks = collections.OrderedDict()
    envs = set(); runtimes = set(); layers = set(); guests = set(); dockers = set(); clients = set()
    for r in recs:
        e = r["environment"]
        runtimes.add(e["runtime_image"]); guests.add(e.get("guest_probe", "").replace("\t", " ").replace("\n", " ").strip())
        dockers.add(json.dumps(e["docker"], sort_keys=True))
        layers.add(tuple((l["name"], l["sha256"]) for l in e["layers"]))
        envs.add(e["network"]["policy"])
        if r["adapter"].get("client_image"): clients.add(r["adapter"]["client_image"])
        t = tasks.setdefault(r["task_id"], {"task_id": r["task_id"], "task_source": r["task_source"],
                                            "task_sha256": r["task_sha256"], "benchmark": r["benchmark"], "runs": {}})
        key = r["mode"] if r["mode"] != "agent" else r["model"]["model_config_id"] if isinstance(r.get("model"), dict) else r["run_id"].split("-", 5)[-1]
        t["runs"][key] = {"passed": r["passed"], "steps": r["agent_steps"], "final_action": r["final_action"],
                          "requested_model": (r.get("model") or {}).get("requested_model"), "returned_models": r.get("returned_models"), "token_usage": r.get("token_usage"),
                          "reference_in_model_input": r["reference_in_model_input"],
                          "verifier": r["verifier"]["implementation"], "verifier_error": r["verifier"]["error"],
                          "teardown_ok": all(r["teardown"].values()), "record": f"{pdir.name}/{r['run_id']}.json"}
    agent = [v for t in tasks.values() for k, v in t["runs"].items() if k not in ("negative_control", "oracle_control")]
    per_model = collections.defaultdict(lambda: [0, 0])
    for t in tasks.values():
        for k, v in t["runs"].items():
            if k not in ("negative_control", "oracle_control"):
                per_model[k][0 if v["passed"] else 1] += 1
    platforms[pdir.name] = {
        "status": "verified_real_execution",
        "runtime_images": sorted(runtimes), "evaluator_client_images": sorted(clients),
        "layer_chains": [dict(c) for c in sorted(layers)], "guest_os": sorted(guests),
        "docker": [json.loads(d) for d in sorted(dockers)], "network_policy": sorted(envs),
        "grader_controls_ok": all(t["runs"]["negative_control"]["passed"] is False and t["runs"]["oracle_control"]["passed"] is True
                                  for t in tasks.values()),
        "model_episodes": len(agent), "model_passed": sum(v["passed"] is True for v in agent),
        "model_failed": sum(v["passed"] is not True for v in agent),
        "per_model": {k: {"passed": a, "failed": b} for k, a, b in ((k, *v) for k, v in sorted(per_model.items()))},
        "reference_in_model_input": any(v["reference_in_model_input"] for t in tasks.values() for v in t["runs"].values()),
        "all_torn_down": all(v["teardown_ok"] for t in tasks.values() for v in t["runs"].values()),
        "tasks": list(tasks.values())}
report = {"schema": "dynbench-desktop-rerun-summary/v1", "evidence_class": "native_platform_real_model",
          "host": "test host (single KVM host, Docker context default; one VM at a time)",
          "note": "Small n per task; acceptance of the platform, not a leaderboard. Records hold hashes only.",
          "platforms": platforms}
out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
for k, p in platforms.items():
    print(k, p["grader_controls_ok"], p["model_passed"], p["model_failed"], p["per_model"], p["all_torn_down"], p["reference_in_model_input"])
    print("  ", p["runtime_images"], p["evaluator_client_images"], p["guest_os"])
    print("  ", p["layer_chains"])
