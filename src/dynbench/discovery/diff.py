from __future__ import annotations

from ..core.contracts import BenchmarkVersion


def version_diff(before: BenchmarkVersion | None, after: BenchmarkVersion) -> dict:
    if before is None:
        return {"categories": ["new_source"], "actions": ["extract_validate"]}
    changed = {key for key in before.components.keys() | after.components.keys() if before.components.get(key) != after.components.get(key)}
    before_assets = {k: v for k, v in before.assets.items() if k != "local_path"}
    after_assets = {k: v for k, v in after.assets.items() if k != "local_path"}
    categories, actions = [], []
    for names, category, action in (
        ({"data", "assets"}, "task_data_changed", "extract_validate_and_schedule_changed_tasks"),
        ({"answers", "reference"}, "reference_changed", "review_and_rescore"),
        ({"grader", "rubric"}, "grader_changed", "new_protocol_and_rescore"),
        ({"environment", "tools", "budget"}, "environment_changed", "new_protocol_and_rerun"),
        ({"license"}, "license_changed", "review_distribution")):
        if changed & names:
            categories.append(category)
            actions.append(action)
    if before_assets != after_assets and "task_data_changed" not in categories:
        categories.append("asset_manifest_changed")
        actions.append("extract_validate")
    if before.assets.get("license") != after.assets.get("license") and "license_changed" not in categories:
        categories.append("license_changed")
        actions.append("review_distribution")
    known = {"data", "assets", "answers", "reference", "grader", "rubric", "environment", "tools", "budget", "license", "metadata", "readme", "documentation"}
    if changed - known or before.source_status != after.source_status:
        categories.append("review_required")
        actions.append("review_unknown_component_change")
    if not categories:
        categories.append("metadata_only")
        actions.append("update_observation_without_model_calls")
    if before.revision == after.revision and before.version_id != after.version_id and categories != ["metadata_only"]:
        categories.append("upstream_rewrite")
    return {"categories": categories, "actions": actions}
