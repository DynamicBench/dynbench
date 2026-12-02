from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import Path

from ..adapters.benchmarks.mmlu_pro import load_suite
from ..core.contracts import identifier
from ..core.io import digest, read_json, write_json
from ..core.store import AuditStore
from ..maintenance.state import Ledger
from ..publishing.report import public_summary


def run_data(state_dir: Path, run_id: str) -> tuple[dict, dict, dict, dict]:
    identifier(run_id)
    ledger = Ledger(state_dir / "state.sqlite")
    try:
        manifest = ledger.run(run_id)
        _, tasks = load_suite(state_dir / "runs" / run_id / "suite.json")
        return manifest, {t.problem_id: t for t in tasks}, ledger.latest(run_id), ledger.latest_scores(run_id)
    finally:
        ledger.close()


def review(state_dir: Path, entity_id: str, decision: str, reviewer: str, reason: str, *, kind: str = "task") -> dict:
    if decision not in {"approved", "rejected", "pending"} or kind not in {"task", "submission", "release"}:
        raise ValueError("Invalid review decision or entity kind")
    if not reviewer.strip() or not reason.strip() or not entity_id:
        raise ValueError("Review requires entity identity, reviewer and reason")
    store = AuditStore(state_dir)
    try:
        return store.append("review:" + kind, entity_id,
                            {"entity_id": entity_id, "decision": decision, "reviewer": reviewer, "reason": reason})
    finally:
        store.close()


def approved(store: AuditStore, revision: str) -> dict | None:
    record = store.latest("review:task", revision)
    return record if record and record["decision"] == "approved" else None


class TokenSimilarityIndex:
    """Normalized exact + Jaccard near-duplicate detector using deterministic MinHash LSH above 256 tasks."""

    _NUM_BANDS = 16
    _ROWS_PER_BAND = 8
    _NUM_HASHES = _NUM_BANDS * _ROWS_PER_BAND
    _PRIME = (1 << 61) - 1

    @classmethod
    def _minhash_signature(cls, token_set: set[str]) -> tuple[int, ...]:
        if not token_set:
            return (0,) * cls._NUM_HASHES
        # Deterministic 64-bit token hashes via sha256 prefix
        hashes = [int.from_bytes(digest(tok).encode("ascii")[:8], "big") % cls._PRIME for tok in token_set]
        sig = []
        # Deterministic universal hash coefficients (a_i * h + b_i) mod P
        for i in range(cls._NUM_HASHES):
            a = ((i * 2654435761 + 1013904223) % (cls._PRIME - 1)) + 1
            b = (i * 2246822519 + 3266489917) % cls._PRIME
            sig.append(min((a * h + b) % cls._PRIME for h in hashes))
        return tuple(sig)

    def analyze(self, tasks: list, threshold: float = .85) -> dict:
        if not .5 <= threshold <= 1:
            raise ValueError("threshold must be 0.5..1")
        exact, tokens, near = defaultdict(list), {}, []
        for task in tasks:
            normalized = re.sub(r"\s+", " ", task.question.casefold()).strip()
            key = digest([normalized, [re.sub(r"\s+", " ", x.casefold()).strip() for x in task.options]])
            exact[key].append(task.problem_id)
            tokens[task.problem_id] = set(re.findall(r"\w+", task.question.casefold()))

        if len(tasks) <= 256:
            candidate_pairs = ((i, j) for i in range(len(tasks)) for j in range(i + 1, len(tasks)))
            strategy = "normalized-exact-and-token-jaccard/v1"
        else:
            buckets: dict[tuple[int, tuple[int, ...]], list[int]] = defaultdict(list)
            for idx, task in enumerate(tasks):
                sig = self._minhash_signature(tokens[task.problem_id])
                for band in range(self._NUM_BANDS):
                    start = band * self._ROWS_PER_BAND
                    buckets[(band, sig[start:start + self._ROWS_PER_BAND])].append(idx)
            seen_pairs: set[tuple[int, int]] = set()
            for members in buckets.values():
                if len(members) < 2:
                    continue
                for pos_a in range(len(members)):
                    for pos_b in range(pos_a + 1, len(members)):
                        i, j = members[pos_a], members[pos_b]
                        seen_pairs.add((i, j) if i < j else (j, i))
            candidate_pairs = sorted(seen_pairs)
            strategy = "normalized-exact-and-minhash-lsh-jaccard/v2"

        for i, j in candidate_pairs:
            left, right = tasks[i], tasks[j]
            a, b = tokens[left.problem_id], tokens[right.problem_id]
            similarity = len(a & b) / len(a | b) if a | b else 0
            if similarity >= threshold:
                near.append({"left": left.problem_id, "right": right.problem_id,
                             "similarity": round(similarity, 4), "decision": "requires_review"})
        return {"strategy": strategy, "exact_groups": [v for v in exact.values() if len(v) > 1],
                "near_pairs": near, "automatic_merge": False}


def freeze(state_dir: Path, track: str, body: dict) -> dict:
    if track not in {"sota-fail", "control", "evolving", "monthly"}:
        raise ValueError("Invalid collection track")
    content = {"schema_version": 1, "track": track, "official_leaderboard_eligible": False, **body}
    value = digest(content)
    snapshot = {"snapshot_id": track + "-" + value[:16], "content_hash": value, **content}
    path = state_dir / "collections" / (snapshot["snapshot_id"] + ".json")
    write_json(path, snapshot, immutable=True)
    return {"snapshot": str(path), **snapshot}


def load_collection(path: Path) -> dict:
    data = read_json(path)
    body = {k: v for k, v in data.items() if k not in {"snapshot_id", "content_hash", "snapshot"}}
    if data.get("schema_version") != 1 or digest(body) != data.get("content_hash"):
        raise ValueError("Collection manifest was modified")
    identifier(data["snapshot_id"])
    return data


def build_fail_collection(state_dir: Path, run_id: str, *, target_size: int = 1000, max_family_share: float = .05,
                          families: dict[str, str] | None = None, max_age_days: int = 90) -> dict:
    from datetime import datetime, timezone
    if not 1 <= target_size <= 100000 or not 0 < max_family_share <= 1 or max_age_days < 1:
        raise ValueError("Invalid collection policy")
    manifest, tasks, _, _ = run_data(state_dir, run_id)
    summary = public_summary(state_dir, run_id)
    if manifest["synthetic"]:
        raise ValueError("Synthetic evidence cannot enter a real failure collection")
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(manifest["created_at"])).total_seconds() / 86400
    if age < 0 or age > max_age_days:
        raise ValueError("Failure evidence outside the freshness window")
    candidates = [tasks[key] for key in summary["failure_candidates"]]
    # Similarity is a review signal. Conservative selection removes both endpoints
    # of a near-duplicate pair instead of treating a heuristic as a merge decision.
    analysis = TokenSimilarityIndex().analyze(candidates)
    near = {row[key] for row in analysis["near_pairs"] for key in ("left", "right")}
    quota = max(1, int(target_size * max_family_share))
    store = AuditStore(state_dir)
    try:
        chosen, excluded, counts = [], Counter(), Counter()
        categories = defaultdict(list)
        for task in candidates:
            categories[task.category].append(task)
        ordered = []
        for rows in categories.values():
            rows.sort(key=lambda t: digest(t.problem_id))
        for offset in range(max(map(len, categories.values()), default=0)):
            ordered.extend(categories[category][offset] for category in sorted(categories) if offset < len(categories[category]))
        task_rows = {row["problem_id"]: row for row in summary["tasks"]}
        for task in ordered:
            decision = approved(store, task.revision_hash)
            family = (families or {}).get(task.benchmark_id, task.benchmark_id)
            if not decision:
                excluded["review_required"] += 1
            elif task.problem_id in near:
                excluded["near_duplicate_review_required"] += 1
            elif counts[family] >= quota:
                excluded["family_quota"] += 1
            elif len(chosen) < target_size:
                counts[family] += 1
                chosen.append({"problem_id": task.problem_id, "revision_hash": task.revision_hash,
                               "family": family, "category": task.category, "review_ref": decision["record_id"],
                               "attempt_refs": sorted(ref for row in task_rows[task.problem_id]["models"].values() for ref in row["attempt_refs"])})
        return freeze(state_dir, "sota-fail", {"source_run_id": run_id, "source_created_at": manifest["created_at"],
            "protocol_hash": manifest["protocol_hash"], "panel": manifest["models"], "attempts_per_model": manifest["attempts_per_model"], "target_size": target_size,
            "actual_size": len(chosen), "gap": max(0, target_size-len(chosen)), "members": chosen,
            "policy": {"id": "reviewed-complete-panel-diverse-fresh/v1", "max_family_share": max_family_share,
                       "max_per_family": quota, "max_age_days": max_age_days},
            "excluded_counts": dict(excluded), "family_counts": dict(counts), "release_status": "candidate"})
    finally:
        store.close()


def compare_runs(state_dir: Path, before_id: str, after_id: str) -> dict:
    before, bt, _, _ = run_data(state_dir, before_id)
    after, at, _, _ = run_data(state_dir, after_id)
    if before["protocol_hash"] != after["protocol_hash"]:
        return {"comparable": False, "reason": "protocol_changed", "before": before_id, "after": after_id}
    if before["attempts_per_model"] != after["attempts_per_model"]:
        return {"comparable": False, "reason": "attempt_budget_changed", "before": before_id, "after": after_id}
    shared = {key for key in bt.keys() & at.keys() if bt[key].revision_hash == at[key].revision_hash}
    bs, ats = public_summary(state_dir, before_id), public_summary(state_dir, after_id)
    result = {"comparable": bool(shared), "reason": "fixed_task_revisions_and_protocol" if shared else "no_common_revisions",
              "before": before_id, "after": after_id, "protocol_hash": before["protocol_hash"],
              "shared_task_count": len(shared), "different_or_missing_tasks": len(bt.keys() | at.keys()) - len(shared)}
    for label, data in (("before_models", bs), ("after_models", ats)):
        result[label] = {model: {"successes": sum(t["models"][model]["successes"] for t in data["tasks"] if t["problem_id"] in shared),
                                 "valid_attempts": sum(t["models"][model]["valid_attempts"] for t in data["tasks"] if t["problem_id"] in shared),
                                 "expected_attempts": len(shared)*data["models"][model]["expected_attempts"]//len(data["tasks"])}
                         for model in data["models"]}
    return result


def build_control(state_dir: Path, run_ids: list[str], *, limit: int = 100) -> dict:
    if len(set(run_ids)) < 2 or len(set(run_ids)) != len(run_ids) or limit < 1:
        raise ValueError("Control needs at least two distinct runs and a positive limit")
    loaded = [run_data(state_dir, key) for key in run_ids]
    manifests = [row[0] for row in loaded]
    if any(m["synthetic"] for m in manifests) or len({m["protocol_hash"] for m in manifests}) != 1:
        raise ValueError("Control requires real evidence under one protocol")
    if len({digest(m["models"]) for m in manifests}) != 1 or len({m["attempts_per_model"] for m in manifests}) != 1:
        raise ValueError("Control calibration panel/attempts must match")
    shared = set.intersection(*(set(row[1]) for row in loaded))
    summaries = [public_summary(state_dir, key) for key in run_ids]
    indexed = [{t["problem_id"]: t for t in s["tasks"]} for s in summaries]
    store = AuditStore(state_dir)
    try:
        members = []
        for key in sorted(shared, key=digest):
            task = loaded[0][1][key]
            decision = approved(store, task.revision_hash)
            if not decision or any(row[1][key].revision_hash != task.revision_hash for row in loaded):
                continue
            origin_sets = [{a.get("origin_attempt_id", a["attempt_id"]) for a in row[2].values() if a["task_id"] == key} for row in loaded]
            if any(origin_sets[i] & origin_sets[j] for i in range(len(origin_sets)) for j in range(i+1, len(origin_sets))):
                continue
            expected = {model: {name: indexed[0][key]["models"][model][name] for name in ("successes", "failures", "valid_attempts", "expected_attempts", "returned_models")}
                        for model in indexed[0][key]["models"]}
            if any(v["valid_attempts"] != v["expected_attempts"] for v in expected.values()):
                continue
            if any(any({name: indexed[i][key]["models"][model][name] for name in expected[model]} != expected[model] for model in expected) for i in range(1, len(indexed))):
                continue
            members.append({"problem_id": key, "revision_hash": task.revision_hash, "category": task.category,
                            "expected": expected, "review_ref": decision["record_id"]})
            if len(members) == limit:
                break
        return freeze(state_dir, "control", {"protocol_hash": manifests[0]["protocol_hash"], "panel": manifests[0]["models"],
            "attempts_per_model": manifests[0]["attempts_per_model"], "calibration_runs": run_ids, "target_size": limit, "actual_size": len(members), "gap": max(0, limit-len(members)), "members": members})
    finally:
        store.close()


def check_control(state_dir: Path, snapshot_path: Path, run_id: str) -> dict:
    snapshot = load_collection(snapshot_path)
    summary = public_summary(state_dir, run_id)
    if snapshot["track"] != "control" or snapshot["protocol_hash"] != summary["protocol_hash"]:
        return {"comparable": False, "reason": "track_or_protocol_mismatch"}
    if snapshot["panel"] != summary["model_identities"]:
        return {"comparable": False, "reason": "calibration_panel_changed"}
    indexed = {t["problem_id"]: t for t in summary["tasks"]}
    results = []
    for member in snapshot["members"]:
        current = indexed.get(member["problem_id"])
        status = "stable"
        if not current or current["revision_hash"] != member["revision_hash"]:
            status = "missing_or_changed"
        else:
            for model, expected in member["expected"].items():
                observed = current["models"][model]
                if observed["valid_attempts"] != observed["expected_attempts"]:
                    status = "insufficient_evidence"
                    break
                if any(observed[name] != value for name, value in expected.items()):
                    status = "drift_observed"
        results.append({"problem_id": member["problem_id"], "status": status})
    return {"comparable": bool(results), "snapshot_id": snapshot["snapshot_id"], "run_id": run_id, "tasks": results,
            "status_counts": dict(Counter(row["status"] for row in results))}


def confirm_evolution(state_dir: Path, baseline_id: str, confirmation_ids: list[str]) -> dict:
    if len(set(confirmation_ids)) < 2 or baseline_id in confirmation_ids:
        raise ValueError("Evolution requires a baseline and two distinct confirmation runs")
    baseline, base_tasks, base_attempts, _ = run_data(state_dir, baseline_id)
    loaded = [(key, *run_data(state_dir, key)) for key in sorted(set(confirmation_ids))]
    if baseline["synthetic"] or any(row[1]["synthetic"] for row in loaded):
        raise ValueError("Synthetic runs cannot establish capability evolution")
    if any(row[1]["protocol_hash"] != baseline["protocol_hash"] for row in loaded):
        raise ValueError("Protocol changes cannot be classified as capability breakthroughs")
    if any(row[1]["attempts_per_model"] != baseline["attempts_per_model"] for row in loaded):
        raise ValueError("Attempt budgets must match the baseline protocol")
    if any(row[1]["created_at"] <= baseline["created_at"] for row in loaded):
        raise ValueError("Confirmations must follow the baseline observation")
    failed = set(public_summary(state_dir, baseline_id)["failure_candidates"])
    store = AuditStore(state_dir)
    events = []
    try:
        for task_id in sorted(failed):
            task = base_tasks[task_id]
            decision = approved(store, task.revision_hash)
            if not decision:
                continue
            groups = defaultdict(dict)
            baseline_origins = {a.get("origin_attempt_id", a["attempt_id"]) for a in base_attempts.values() if a["task_id"] == task_id}
            last_failure_at = max(a["started_at"] for a in base_attempts.values() if a["task_id"] == task_id)
            for run_id, manifest, tasks, attempts, scores in loaded:
                if task_id not in tasks or tasks[task_id].revision_hash != task.revision_hash:
                    continue
                identities = {m["config_id"]: m for m in manifest["models"]}
                for attempt in attempts.values():
                    score = scores.get(attempt["attempt_id"])
                    if attempt["task_id"] != task_id or attempt["status"] != "completed" or not score or score.get("status") != "scored" or score.get("passed") is not True:
                        continue
                    if score["evaluator_id"] != baseline["protocol"]["grader"] or attempt["protocol_hash"] != baseline["protocol_hash"] or attempt["task_revision"] != task.revision_hash:
                        continue
                    origin = attempt.get("origin_attempt_id", attempt["attempt_id"])
                    if origin in baseline_origins or attempt["started_at"] <= last_failure_at:
                        continue
                    identity = {k: v for k, v in identities[attempt["model_id"]].items() if k != "config_id"}
                    identity.update(returned_model=attempt["response"]["returned_model"], routed_model=attempt["response"].get("routed_model"))
                    groups[digest(identity)][run_id] = {"run_id": run_id, "attempt_id": attempt["attempt_id"],
                        "origin_attempt_id": origin, "observed_at": attempt["started_at"], "model": identity}
            for model_key, observations in groups.items():
                ordered = sorted(observations.values(), key=lambda row: (row["observed_at"], row["run_id"]))
                independent, origins = [], set()
                for row in ordered:
                    if row["origin_attempt_id"] not in origins:
                        origins.add(row["origin_attempt_id"])
                        independent.append(row)
                if len(independent) < 2:
                    continue
                evidence = independent[:2]
                event_id = "event-" + digest([task.revision_hash, baseline["protocol_hash"], model_key])[:24]
                body = {"event_id": event_id, "problem_id": task_id, "revision_hash": task.revision_hash,
                    "protocol_hash": baseline["protocol_hash"], "baseline_run": baseline_id,
                    "baseline_attempt_refs": sorted(a["attempt_id"] for a in base_attempts.values() if a["task_id"] == task_id),
                    "model": evidence[0]["model"], "confirmations": evidence, "first_observed_success_at": evidence[0]["observed_at"],
                    "confirmed_at": evidence[1]["observed_at"], "capability_acquired_at": None,
                    "verification_level": "local_independently_retested", "review_ref": decision["record_id"]}
                events.append(store.append("evolution", event_id, body))
        return {"confirmed_events": len(events), "events": events}
    finally:
        store.close()


def evolution_view(state_dir: Path, *, month: str | None = None, family: str | None = None, source: str | None = None) -> dict:
    if month is not None and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise ValueError("Use YYYY-MM")
    store = AuditStore(state_dir)
    try:
        rows = [row for row in store.records("evolution")
                if (month is None or row["confirmed_at"].startswith(month))
                and (family is None or row["model"]["family"] == family)
                and (source is None or row["problem_id"].startswith(source + ":"))]
        return {"event_count": len(rows), "unique_tasks": len({row["revision_hash"] for row in rows}), "events": rows}
    finally:
        store.close()
