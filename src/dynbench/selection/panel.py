from __future__ import annotations

from collections import Counter


def evaluate_panel(manifest: dict, tasks: list, attempts: dict, scores: dict) -> dict:
    expected_slots = manifest["attempts_per_model"]
    model_ids = [model["config_id"] for model in manifest["models"]]
    task_records = []
    demo_candidates, real_candidates = [], []
    aggregates = {model_id: Counter() for model_id in model_ids}
    for task in tasks:
        per_model = {}
        all_valid, any_passed = True, False
        for model_id in model_ids:
            counts = Counter()
            evidence = []
            returned_models = set()
            for slot in range(expected_slots):
                attempt = attempts.get((model_id, task.problem_id, slot))
                if not attempt:
                    counts["not_run"] += 1
                    continue
                if attempt["task_revision"] != task.revision_hash or attempt["protocol_hash"] != manifest["protocol_hash"]:
                    raise ValueError("Attempt task revision or protocol mismatch")
                evidence.append(attempt["attempt_id"])
                score = scores.get(attempt["attempt_id"])
                if attempt["status"] != "completed":
                    counts[attempt["status"]] += 1
                elif score and score["status"] == "scored" and isinstance(score["passed"], bool):
                    if score["evaluator_id"] != manifest["protocol"]["grader"]:
                        raise ValueError("Score evaluator does not match run protocol")
                    counts["valid"] += 1
                    counts["passed" if score["passed"] else "failed"] += 1
                    returned_models.add(attempt["response"]["returned_model"])
                    if attempt["response"].get("routed_model"):
                        returned_models.add(attempt["response"]["routed_model"])
                    if attempt["response"].get("served_model"):
                        returned_models.add(attempt["response"]["served_model"])
                else:
                    counts["unscored"] += 1
                response = attempt.get("response") or {}
                usage = response.get("usage") or {}
                for field in ("input_tokens", "output_tokens"):
                    value = usage.get(field)
                    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                        counts[field] += value
                    else:
                        counts["unknown_" + field] += 1
            all_valid = all_valid and counts["valid"] == expected_slots
            any_passed = any_passed or counts["passed"] > 0
            aggregates[model_id].update(counts)
            per_model[model_id] = {"expected_attempts": expected_slots, "valid_attempts": counts["valid"],
                                   "successes": counts["passed"], "failures": counts["failed"],
                                   "unscored": counts["unscored"], "not_run": counts["not_run"],
                                   "errors": sum(value for key, value in counts.items() if key.endswith("error") or key == "rate_limited"),
                                   "attempt_refs": evidence, "returned_models": sorted(returned_models)}
        if any_passed:
            status = "observed_success"
        elif not all_valid:
            status = "insufficient_evidence"
        elif manifest["synthetic"]:
            status = "demo_all_failed"
            demo_candidates.append(task.problem_id)
        else:
            status = "failure_candidate_requires_review"
            real_candidates.append(task.problem_id)
        task_records.append({"problem_id": task.problem_id, "revision_hash": task.revision_hash,
                             "category": task.category, "review_status": task.review_status,
                             "status": status, "models": per_model})
    model_summaries = {}
    expected = len(tasks) * expected_slots
    for model_id, counts in aggregates.items():
        model_summaries[model_id] = {
            "expected_attempts": expected, "valid_attempts": counts["valid"], "successes": counts["passed"],
            "failures": counts["failed"], "unscored": counts["unscored"], "not_run": counts["not_run"],
            "errors": sum(value for key, value in counts.items() if key.endswith("error") or key == "rate_limited"),
            "scored_coverage": counts["valid"] / expected,
            "success_fraction_of_all_planned_attempts": counts["passed"] / expected,
            "conditional_accuracy": counts["passed"] / counts["valid"] if counts["valid"] else None,
            "input_tokens": counts["input_tokens"], "output_tokens": counts["output_tokens"],
            "usage_complete": not (counts["unknown_input_tokens"] or counts["unknown_output_tokens"] or counts["not_run"]),
            "cost_usd": 0 if manifest["synthetic"] else None,
        }
    return {"models": model_summaries, "tasks": task_records,
            "failure_candidates": real_candidates, "demo_all_failed": demo_candidates,
            "status_counts": dict(Counter(task["status"] for task in task_records)),
            "official_sota_fail": {"target_size": 1000, "actual_size": 0,
                                   "status": "not_published", "reason": "pilot panel and task review are not official admission"}}

