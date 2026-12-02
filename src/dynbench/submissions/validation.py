from __future__ import annotations

import re
from pathlib import Path

from ..core.io import digest, read_json
from ..core.store import AuditStore
from ..selection.governance import load_collection


def keys(data: dict, allowed: set, required: set) -> None:
    if not isinstance(data, dict) or set(data) - allowed or required - set(data):
        raise ValueError("Unexpected or missing submission fields")


def sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("Invalid evidence hash")


class LocalSubmissionVerifier:
    def validate(self, bundle: dict, snapshot: dict) -> dict:
        required_fields = {"schema_version", "snapshot_id", "protocol_hash", "model", "attempts_per_task", "results"}
        optional_fields = {"artifact_uri", "artifact_sha256", "verification_tier"}
        keys(bundle, required_fields | optional_fields, required_fields)
        if "artifact_uri" in bundle or "artifact_sha256" in bundle:
            uri = bundle.get("artifact_uri")
            if not isinstance(uri, str) or not (uri.startswith("hf://datasets/") or uri.startswith("https://")):
                raise ValueError("artifact_uri must be an hf://datasets/ or https:// reference")
            sha(bundle.get("artifact_sha256"))
        tier = bundle.get("verification_tier", "community_reported")
        if tier not in {"community_reported", "official_verified"}:
            raise ValueError(f"Unsupported verification_tier: {tier!r}")
        fp_meta = snapshot.get("frozen_panel")
        fp_hash = snapshot.get("frozen_panel_sha256") or (fp_meta.get("panel_hash") if isinstance(fp_meta, dict) else None)
        expected_proto = snapshot.get("protocol_hash") or fp_hash or snapshot.get("content_hash")
        if bundle["schema_version"] != 1 or bundle["snapshot_id"] != snapshot["snapshot_id"] or bundle["protocol_hash"] != expected_proto:
            raise ValueError("Submission snapshot/protocol mismatch")
        keys(bundle["model"], {"requested_model", "declared_revision", "family"}, {"requested_model", "declared_revision", "family"})
        if any(not isinstance(v, str) or not 1 <= len(v) <= 200 or "\n" in v or "://" in v for v in bundle["model"].values()):
            raise ValueError("Invalid submission model identity")
        attempts = bundle["attempts_per_task"]
        if type(attempts) is not int or not 1 <= attempts <= 20:
            raise ValueError("Invalid attempt budget")
        expected_attempts_per_model = snapshot.get("attempts_per_model") or snapshot.get("min_attempts")
        if expected_attempts_per_model is not None and attempts != expected_attempts_per_model:
            raise ValueError("Submission attempt budget differs from snapshot")
        members = {
            (row.get("problem_id") or f"{row['benchmark_id']}/{row['task_id']}"): row["revision_hash"]
            for row in snapshot["members"]
        }
        seen, successes, failures, unscored, errors = set(), 0, 0, 0, 0
        if not isinstance(bundle["results"], list):
            raise ValueError("Results must be a list")
        row_fields = {"problem_id", "revision_hash", "slot", "status", "passed", "evidence_sha256"}
        for row in bundle["results"]:
            keys(row, row_fields, row_fields)
            if row["problem_id"] not in members or row["revision_hash"] != members[row["problem_id"]]:
                raise ValueError("Unknown or changed task revision")
            if type(row["slot"]) is not int or not 0 <= row["slot"] < attempts:
                raise ValueError("Invalid attempt slot")
            key = (row["problem_id"], row["slot"])
            if key in seen:
                raise ValueError("Duplicate attempt slot")
            seen.add(key)
            sha(row["evidence_sha256"])
            if row["status"] == "scored":
                if type(row["passed"]) is not bool:
                    raise ValueError("Scored attempts require boolean passed")
                successes += row["passed"]
                failures += not row["passed"]
            elif row["status"] == "unscored" and row["passed"] is None:
                unscored += 1
            elif row["status"] in {"api_error", "auth_error", "transport_error", "environment_error", "rate_limited", "response_error", "fallback_error", "gateway_refused", "budget_exhausted", "upstream_policy_refusal"} and row["passed"] is None:
                errors += 1
            else:
                raise ValueError("Invalid submission result status")
        expected = len(members)*attempts
        return {"submission_id": "submission-" + digest(bundle)[:24], "snapshot_id": snapshot["snapshot_id"],
                "protocol_hash": expected_proto, "model": bundle["model"], "attempts_per_task": attempts,
                "verification_level": "self_reported", "verification_tier": "community_reported",
                "official_leaderboard_eligible": False,
                "expected_attempts": expected, "valid_attempts": successes+failures, "successes": successes,
                "failures": failures, "unscored": unscored, "errors": errors, "not_run": expected-len(seen),
                "coverage": (successes+failures)/expected if expected else 0,
                **({"artifact_uri": bundle["artifact_uri"], "artifact_sha256": bundle["artifact_sha256"]}
                   if "artifact_uri" in bundle else {}),
                "bundle_sha256": digest(bundle), "paid_model_calls": 0}


def validate_submission(state_dir: Path, bundle_path: Path, snapshot_path: Path) -> dict:
    if bundle_path.stat().st_size > 20 * 1024 * 1024:
        raise ValueError("Submission exceeds size limit")
    report = LocalSubmissionVerifier().validate(read_json(bundle_path), load_collection(snapshot_path))
    store = AuditStore(state_dir)
    try:
        store.append("submission", report["submission_id"], report)
        return report
    finally:
        store.close()
