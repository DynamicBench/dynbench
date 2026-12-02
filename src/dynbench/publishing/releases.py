from __future__ import annotations

import html
from pathlib import Path

from ..core.io import digest, write_json
from ..core.store import AuditStore
from ..selection.governance import approved, load_collection
from .report import public_summary


def release(state_dir: Path, snapshot_path: Path, destination: Path) -> dict:
    snapshot = load_collection(snapshot_path)
    store = AuditStore(state_dir)
    try:
        if snapshot["track"] not in {"sota-fail", "control"} or not snapshot["members"]:
            raise ValueError("Release requires a nonempty reviewed failure or control collection")
        decision = store.latest("review:release", snapshot["content_hash"])
        if not decision or decision["decision"] != "approved":
            raise ValueError("Release requires an explicit maintainer review of the collection content hash")
        for member in snapshot["members"]:
            current = approved(store, member["revision_hash"])
            if not current or current["record_id"] != member["review_ref"]:
                raise ValueError("Task review changed after snapshot creation")
        is_bench = snapshot.get("source") == "bench-journals"
        if snapshot["track"] == "sota-fail" and not is_bench:
            live = public_summary(state_dir, snapshot["source_run_id"])
            from datetime import datetime, timezone
            age = (datetime.now(timezone.utc)-datetime.fromisoformat(live["created_at"])).total_seconds()/86400
            if age < 0 or age > snapshot["policy"]["max_age_days"]:
                raise ValueError("Failure evidence expired after snapshot creation")
            if set(member["problem_id"] for member in snapshot["members"]) - set(live["failure_candidates"]):
                raise ValueError("Snapshot failure evidence changed; rebuild and review")
        # Reconstruct public fields; arbitrary extras in a local manifest are never published.
        member_fields = {"problem_id", "benchmark_id", "task_id", "revision_hash", "category", "family", "review_ref", "attempt_refs"}
        members = []
        for row in snapshot["members"]:
            member = {key: value for key, value in row.items() if key in member_fields}
            if "problem_id" not in member and "benchmark_id" in row and "task_id" in row:
                member["problem_id"] = f"{row['benchmark_id']}/{row['task_id']}"
            if snapshot["track"] == "control":
                member["expected"] = {model: {key: value for key, value in metrics.items() if key in
                    {"successes", "failures", "valid_attempts", "expected_attempts", "returned_models"}} for model, metrics in row["expected"].items()}
            members.append(member)
        identity_fields = {"config_id", "requested_model", "family", "declared_revision", "identity_status"}
        panel_out = [
            {k: v for k, v in model.items() if k in identity_fields} if isinstance(model, dict) else {"config_id": str(model)}
            for model in snapshot.get("panel") or ()
        ]
        fp_meta = snapshot.get("frozen_panel")
        fp_hash = snapshot.get("frozen_panel_sha256") or (fp_meta.get("panel_hash") if isinstance(fp_meta, dict) else None)
        if is_bench:
            proto_hash = snapshot.get("protocol_hash") or fp_hash or digest({
                "panel": snapshot.get("panel") or [],
                "min_attempts": snapshot.get("min_attempts", 1),
                "rows_sha256": snapshot.get("rows_sha256"),
            })
            public = {
                "track": snapshot["track"],
                "source": "bench-journals",
                "protocol_hash": proto_hash,
                "target_size": snapshot["target_size"],
                "actual_size": snapshot["actual_size"],
                "attempts_per_model": snapshot.get("attempts_per_model") or snapshot.get("min_attempts", 1),
                **({"frozen_panel_sha256": fp_hash} if fp_hash else {}),
            }
        else:
            public = {key: snapshot[key] for key in ("track", "protocol_hash", "target_size", "actual_size", "attempts_per_model")}
        public.update(schema_version=1, members=members, parent_snapshot_id=snapshot["snapshot_id"],
                      parent_content_hash=snapshot["content_hash"], panel=panel_out,
                      review_ref=decision["record_id"], verification_level="maintainer_reviewed_local",
                      official_leaderboard_eligible=False)
        value = digest(public)
        public = {"snapshot_id": snapshot["track"] + "-" + value[:16], "content_hash": value, **public}
        # No public artifact claims cryptographic/independent model verification.
        output = destination / (public["snapshot_id"] + ".json")
        write_json(output, public, immutable=True)
        return {"release": str(output), "snapshot_id": public["snapshot_id"], "actual_size": snapshot["actual_size"]}
    finally:
        store.close()


class StaticPublisher:
    def build(self, summaries: list[dict], destination: Path) -> Path:
        destination.mkdir(parents=True, exist_ok=True)
        groups = {}
        for summary in summaries:
            group = (summary["snapshot_id"], summary["protocol_hash"], summary["synthetic"])
            groups.setdefault(group, []).append(summary)
        output = ["<!doctype html><html lang='zh-CN'><meta charset='utf-8'>",
                  "<title>DynBench 评测结果</title><main><h1>DynBench 评测结果</h1>",
                  "<p>按固定快照、协议与是否模拟分组。覆盖率不足的结果保留全部计划尝试分母。</p>"]
        data = []
        for (snapshot, protocol, synthetic), rows in sorted(groups.items()):
            output += [f"<h2>{html.escape(snapshot)}</h2>", f"<p>协议：{html.escape(protocol)}；模拟：{synthetic}</p>",
                       "<table><thead><tr><th>运行</th><th>模型</th><th>计划尝试</th><th>有效</th><th>成功</th><th>覆盖率</th></tr></thead><tbody>"]
            for summary in rows:
                for model, metrics in summary["models"].items():
                    row = {"run_id": summary["run_id"], "model": model, "snapshot_id": snapshot,
                           "protocol_hash": protocol, "synthetic": synthetic,
                           **{key: metrics[key] for key in ("expected_attempts", "valid_attempts", "successes", "scored_coverage")}}
                    data.append(row)
                    output.append("<tr>" + "".join("<td>" + html.escape(str(row[key])) + "</td>" for key in
                        ("run_id", "model", "expected_attempts", "valid_attempts", "successes", "scored_coverage")) + "</tr>")
            output.append("</tbody></table>")
        output.append("</main></html>")
        destination.joinpath("index.html").write_text("\n".join(output), encoding="utf-8")
        write_json(destination / "results.json", {"schema_version": 1, "results": data})
        return destination / "index.html"


def build_site(state_dir: Path, run_ids: list[str], destination: Path) -> dict:
    summaries = [public_summary(state_dir, key) for key in run_ids]
    path = StaticPublisher().build(summaries, destination)
    return {"index": str(path), "run_count": len(run_ids), "uploaded": False}
