from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path

from ..adapters.benchmarks.mmlu_pro import load_suite
from ..core.io import canonical, digest, now, write_json
from ..graders.imported_choice import EVALUATOR_ID, align_row, score_imported
from .archives import load_catalog, read_result_rows, verify_archive

IMPORTER_VERSION = "mmlu_pro_published_outputs/v1"


class EvidenceLedger:
    """Published observations cannot masquerade as locally executed model runs."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS historical_imports (
                import_id TEXT PRIMARY KEY, manifest TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS historical_attempts (
                evidence_id TEXT PRIMARY KEY,
                import_id TEXT NOT NULL REFERENCES historical_imports(import_id),
                artifact_id TEXT NOT NULL, problem_id TEXT,
                alignment_status TEXT NOT NULL, record TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS historical_scores (
                score_id TEXT PRIMARY KEY,
                evidence_id TEXT NOT NULL REFERENCES historical_attempts(evidence_id),
                evaluator_id TEXT NOT NULL, status TEXT NOT NULL, passed INTEGER,
                record TEXT NOT NULL,
                CHECK (passed IS NULL OR passed IN (0, 1))
            );
            CREATE INDEX IF NOT EXISTS historical_import_idx ON historical_attempts(import_id);
            CREATE INDEX IF NOT EXISTS historical_score_idx ON historical_scores(evidence_id);
        """)

    def close(self):
        self.db.close()

    def manifest(self, import_id: str) -> dict | None:
        row = self.db.execute("SELECT manifest FROM historical_imports WHERE import_id = ?", (import_id,)).fetchone()
        return json.loads(row[0]) if row else None


def _upstream_id(row: dict) -> str | None:
    value = row.get("question_id")
    if type(value) is int and value >= 0:
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return str(int(value))
    return None


def import_history(state_dir: Path, catalog_path: Path, suite_path: Path, archive_dir: Path,
                   selected: list[str] | None = None) -> tuple[str, bool]:
    catalog = load_catalog(catalog_path, selected)
    suite, tasks = load_suite(suite_path)
    if suite["source"]["benchmark_id"] != catalog["benchmark_id"]:
        raise ValueError("Evidence catalog and reference suite benchmark differ")
    archives = [(artifact, archive_dir / f"{artifact['artifact_id']}.zip") for artifact in catalog["artifacts"]]
    # Validate every file before mutating state, including on repeat imports.
    for artifact, path in archives:
        verify_archive(path, artifact)
    identity = {"catalog": catalog, "reference_suite_hash": suite["content_hash"],
                "importer_version": IMPORTER_VERSION, "evaluator_id": EVALUATOR_ID}
    import_id = "history-" + digest(identity)[:20]
    ledger = EvidenceLedger(state_dir / "state.sqlite")
    try:
        existing = ledger.manifest(import_id)
        if existing is not None:
            # Recover the private files if a prior process stopped after the database commit.
            local = state_dir / "imports" / import_id
            write_json(local / "suite.json", suite, immutable=True)
            write_json(local / "manifest.json", existing, immutable=True)
            return import_id, True
        by_id = {task.upstream_id: task for task in tasks}
        manifest = {"schema_version": 1, "import_id": import_id, "imported_at": now(),
                    "identity_hash": digest(identity), "catalog": catalog,
                    "reference_snapshot_id": suite["snapshot_id"], "reference_suite_hash": suite["content_hash"],
                    "reference_task_count": len(tasks), "importer_version": IMPORTER_VERSION,
                    "evaluator_id": EVALUATOR_ID, "synthetic": False,
                    "evidence_kind": "published_model_outputs_rescored_locally",
                    "generation_protocols_comparable": False,
                    "independently_verified": False, "artifacts": []}
        with ledger.db:
            ledger.db.execute("INSERT INTO historical_imports VALUES (?, ?)", (import_id, canonical(manifest)))
            for artifact, path in archives:
                rows, archive_audit = read_result_rows(path)
                frequencies = Counter(_upstream_id(row) for _, _, row in rows)
                alignments, reasons, verdicts, modes = Counter(), Counter(), Counter(), Counter()
                seen_ids = set()
                for member, index, row in rows:
                    upstream_id = _upstream_id(row)
                    task = by_id.get(upstream_id)
                    alignment = align_row(row, task)
                    if upstream_id is None:
                        alignment = {"status": "invalid_question_id"}
                    duplicate = upstream_id is not None and frequencies[upstream_id] > 1
                    score = score_imported(row, task, alignment, duplicate=duplicate)
                    source_record_hash = digest(row)
                    evidence_id = "published-" + digest({"import_id": import_id, "artifact_id": artifact["artifact_id"],
                                                        "member": member, "index": index, "record_hash": source_record_hash})
                    record = {"evidence_id": evidence_id, "artifact_id": artifact["artifact_id"],
                              "upstream_id": upstream_id, "problem_id": task.problem_id if task else None,
                              "task_revision_hash": task.revision_hash if task else None,
                              "archive_member": member, "source_row_index": index,
                              "source_record_hash": source_record_hash, "alignment": alignment,
                              "duplicate_question_id": duplicate, "source_row": row,
                              "inference_executed_at": artifact.get("inference_executed_at"),
                              "generation_protocol_hash": artifact.get("generation_protocol_hash")}
                    score_record = {**asdict(score), "evidence_id": evidence_id,
                                    "scored_at": manifest["imported_at"], "source": "local_rescore_of_published_output"}
                    score_id = digest(score_record)
                    ledger.db.execute("INSERT INTO historical_attempts VALUES (?, ?, ?, ?, ?, ?)",
                                      (evidence_id, import_id, artifact["artifact_id"], record["problem_id"],
                                       alignment["status"], canonical(record)))
                    ledger.db.execute("INSERT INTO historical_scores VALUES (?, ?, ?, ?, ?, ?)",
                                      (score_id, evidence_id, EVALUATOR_ID, score.status,
                                       None if score.passed is None else int(score.passed), canonical(score_record)))
                    if task:
                        seen_ids.add(task.problem_id)
                    alignments[alignment["status"]] += 1
                    if alignment["status"] == "aligned":
                        modes[alignment["mode"]] += 1
                    verdicts["passed" if score.passed is True else "failed" if score.passed is False else "unscored"] += 1
                    reasons[score.evidence["reason"]] += 1
                manifest["artifacts"].append({"artifact_id": artifact["artifact_id"],
                                               "declared_model": artifact["declared_model"],
                                               "rows": len(rows), "unique_question_ids": len(frequencies) - int(None in frequencies),
                                               "missing_reference_tasks": len(tasks) - len(seen_ids),
                                               "alignment_counts": dict(alignments), "alignment_modes": dict(modes),
                                               "verdict_counts": dict(verdicts), "reason_counts": dict(reasons),
                                               "archive_audit": archive_audit})
            ledger.db.execute("UPDATE historical_imports SET manifest = ? WHERE import_id = ?", (canonical(manifest), import_id))
        local = state_dir / "imports" / import_id
        write_json(local / "suite.json", suite, immutable=True)
        write_json(local / "manifest.json", manifest, immutable=True)
        return import_id, False
    finally:
        ledger.close()


def _selected_observations(ledger: EvidenceLedger, import_id: str, evaluator_id: str) -> dict:
    grouped = defaultdict(dict)
    query = """
        SELECT a.problem_id, a.artifact_id, a.evidence_id, a.alignment_status, s.status, s.passed, s.record
        FROM historical_attempts a JOIN historical_scores s ON a.evidence_id = s.evidence_id
        WHERE a.import_id = ? AND s.evaluator_id = ? ORDER BY s.rowid
    """
    for problem_id, artifact_id, evidence_id, alignment, status, passed, score_json in ledger.db.execute(query, (import_id, evaluator_id)):
        if problem_id is None:
            continue
        current = grouped[problem_id].get(artifact_id)
        if current and current["evidence_id"] != evidence_id:
            # Multiple rows cannot become independent attempts without run/slot metadata.
            grouped[problem_id][artifact_id] = {"evidence_id": None, "status": "unscored",
                                               "alignment": "duplicate_question_records", "passed": None}
        else:
            details = json.loads(score_json)["evidence"]
            grouped[problem_id][artifact_id] = {"evidence_id": evidence_id, "status": status,
                                               "alignment": alignment,
                                               "mapped_answer": details["mapped_answer"],
                                               "upstream_parsed_answer": details["parsed_upstream_answer"],
                                               "reason": details["reason"],
                                               "passed": bool(passed) if passed is not None else None}
    return grouped


def historical_summary(state_dir: Path, import_id: str) -> tuple[dict, list, dict]:
    ledger = EvidenceLedger(state_dir / "state.sqlite")
    try:
        manifest = ledger.manifest(import_id)
        if manifest is None:
            raise ValueError("Unknown historical import ID")
        suite, tasks = load_suite(state_dir / "imports" / import_id / "suite.json")
        if suite["content_hash"] != manifest["reference_suite_hash"]:
            raise ValueError("Historical reference suite mismatch")
        model_ids = [artifact["artifact_id"] for artifact in manifest["catalog"]["artifacts"]]
        observations = _selected_observations(ledger, import_id, manifest["evaluator_id"])
        common, incomplete, task_status_counts = [], [], Counter()
        for task in tasks:
            records = observations.get(task.problem_id, {})
            valid = [records[model_id] for model_id in model_ids if model_id in records and
                     records[model_id]["alignment"] == "aligned" and records[model_id]["status"] == "scored" and
                     records[model_id]["passed"] is not None]
            successes = sum(record["passed"] is True for record in valid)
            failures = sum(record["passed"] is False for record in valid)
            if successes:
                status = "historical_success_observed"
            elif failures == len(model_ids):
                status = "historical_common_failure_requires_retest"
                common.append(task)
            elif failures:
                status = "incomplete_failure_evidence"
                incomplete.append(task.problem_id)
            else:
                status = "insufficient_evidence"
            task_status_counts[status] += 1
        # Explicit whitelist: no answers, source row text, chain of thought, or private file paths.
        catalog = manifest["catalog"]
        summary = {"schema_version": 1, "import_id": import_id, "synthetic": False,
                   "evidence_kind": manifest["evidence_kind"], "imported_at": manifest["imported_at"],
                   "reference_snapshot_id": manifest["reference_snapshot_id"],
                   "reference_source": {key: suite["source"][key] for key in
                                        ("benchmark_id", "dataset", "revision", "sha256", "split")},
                   "source_repository": catalog["repository"], "source_commit": catalog["repository_commit"],
                   "available_result_packages": catalog.get("available_result_packages"),
                   "model_identities": [{key: artifact.get(key) for key in
                                         ("artifact_id", "declared_model", "family", "identity_status", "shot_count_claim",
                                          "generation_protocol_status", "generation_protocol_hash", "inference_executed_at", "sha256")}
                                        for artifact in catalog["artifacts"]],
                   "artifacts": [{key: artifact[key] for key in
                                  ("artifact_id", "declared_model", "rows", "unique_question_ids", "missing_reference_tasks",
                                   "alignment_counts", "alignment_modes", "verdict_counts", "reason_counts")}
                                 for artifact in manifest["artifacts"]],
                   "reference_task_count": len(tasks), "evaluator_id": manifest["evaluator_id"],
                   "task_status_counts": dict(task_status_counts), "common_failure_count": len(common),
                   "incomplete_failure_count": len(incomplete),
                   "candidate_category_counts": dict(sorted(Counter(task.category for task in common).items())),
                   "paid_model_calls": 0, "generation_protocols_comparable": False,
                   "official_leaderboard_eligible": False,
                   "official_sota_fail": {"target_size": 1000, "actual_size": 0, "status": "not_published"},
                   "evolution_events": [],
                   "limitations": ["Published output provenance is pinned; model identities and run dates are unverified",
                                   "Filename shot counts do not establish a complete or shared execution protocol",
                                   "Only exactly aligned or explicitly mapped options with unchanged references can be scored",
                                   "Cross-protocol common failures are retrieval leads requiring fresh controlled evaluation",
                                   "No capability breakthrough, current-SOTA failure, or official score is inferred"]}
        return summary, common, observations
    finally:
        ledger.close()


def export_history(state_dir: Path, import_id: str, output_dir: Path, *, retest_limit: int = 100) -> dict:
    if not 1 <= retest_limit <= 12032:
        raise ValueError("retest_limit must be between 1 and 12032")
    summary, common, observations = historical_summary(state_dir, import_id)
    suite, _ = load_suite(state_dir / "imports" / import_id / "suite.json")
    model_ids = [model["artifact_id"] for model in summary["model_identities"]]
    public_candidates = []
    for task in sorted(common, key=lambda task: int(task.upstream_id)):
        public_candidates.append({"problem_id": task.problem_id, "revision_hash": task.revision_hash,
                                  "category": task.category, "status": "historical_common_failure_requires_retest",
                                  "model_count": len(model_ids), "protocols_comparable": False,
                                  "evidence_refs": [observations[task.problem_id][model_id]["evidence_id"] for model_id in model_ids]})
    output_dir.mkdir(parents=True, exist_ok=True)
    candidates_path = output_dir / "candidates.jsonl"
    candidates_path.write_text("".join(canonical(row) + "\n" for row in public_candidates), encoding="utf-8")
    summary["candidates_hash"] = digest(public_candidates)
    summary["export_hash"] = digest(summary)
    write_json(output_dir / "summary.json", summary)
    (output_dir / "report.md").write_text(history_report(summary, public_candidates[:20]), encoding="utf-8")
    # The full question set is deliberately local. It is separate from public index exports.
    local = state_dir / "imports" / import_id
    local_candidates = local / "candidates.private.jsonl"
    local_candidates.write_text("".join(canonical({"task": asdict(task),
                                                    "status": "historical_common_failure_requires_retest",
                                                    "observations": observations[task.problem_id]}) + "\n"
                                         for task in common), encoding="utf-8")
    groups = defaultdict(list)
    for task in common:
        groups[task.category].append(task)
    for values in groups.values():
        values.sort(key=lambda task: digest({"seed": 42, "id": task.problem_id}))
    selected = []
    for offset in range(max(map(len, groups.values()), default=0)):
        for category in sorted(groups):
            if offset < len(groups[category]) and len(selected) < retest_limit:
                selected.append(groups[category][offset])
        if len(selected) >= retest_limit:
            break
    retest_suite = None
    if selected:
        body = {"schema_version": 1, "source": suite["source"], "extractor_version": IMPORTER_VERSION,
                "selection": {"strategy": "historical_common_failure_category_round_robin/v1", "seed": 42,
                              "actual_size": len(selected), "requested_size": retest_limit,
                              "candidate_pool_size": len(common), "evidence_import_id": import_id,
                              "category_counts": dict(sorted(Counter(task.category for task in selected).items())),
                              "diversity_quota_exception": "single-source historical candidate pilot"},
                "tasks": [asdict(task) for task in selected]}
        retest_suite = local / f"retest-{len(selected)}-{digest(body)[:12]}.json"
        write_json(retest_suite, {"snapshot_id": "mmlu_pro_retest-" + digest(body)[:16],
                                 "content_hash": digest(body), **body}, immutable=True)
    preview_path = local / "preview.private.md"
    preview_lines = ["# 历史错题候选本地预览", "",
                     f"以下为复测队列前 12 题。参考答案尚未独立审核，{len(model_ids)} 个公开结果包均有保守规则确认的失败输出；完整协议未确认，因此只作为复测线索。", ""]
    for task in selected[:12]:
        preview_lines += [f"## {task.problem_id}", "", f"学科：{task.category}", "", task.question, ""]
        preview_lines += [f"- **{chr(65 + index)}.** {option}" for index, option in enumerate(task.options)]
        preview_lines += ["", f"题库参考答案：**{task.answer}**。", "",
                          "| 结果包 | 映射到当前选项的模型答案 | 证据 ID |", "| --- | --- | --- |"]
        preview_lines += [f"| {model_id} | {observations[task.problem_id][model_id]['mapped_answer']} | "
                          f"{observations[task.problem_id][model_id]['evidence_id']} |" for model_id in model_ids]
        preview_lines += [""]
    preview_path.write_text("\n".join(preview_lines), encoding="utf-8")
    return {"import_id": import_id, "common_failure_candidates": len(common),
            "public_report": str(output_dir / "report.md"), "public_summary": str(output_dir / "summary.json"),
            "public_candidates": str(candidates_path), "private_candidates": str(local_candidates),
            "private_preview": str(preview_path),
            "retest_suite": str(retest_suite) if retest_suite else None, "retest_size": len(selected),
            "paid_model_calls": 0}


def inspect_evidence(state_dir: Path, evidence_id: str) -> dict:
    ledger = EvidenceLedger(state_dir / "state.sqlite")
    try:
        row = ledger.db.execute("SELECT import_id, artifact_id, record FROM historical_attempts WHERE evidence_id = ?",
                                (evidence_id,)).fetchone()
        if row is None:
            raise ValueError("Unknown published evidence ID")
        import_id, artifact_id, record = row
        manifest = ledger.manifest(import_id)
        artifact = next(entry for entry in manifest["catalog"]["artifacts"] if entry["artifact_id"] == artifact_id)
        scores = [json.loads(item[0]) for item in ledger.db.execute(
            "SELECT record FROM historical_scores WHERE evidence_id = ? ORDER BY rowid", (evidence_id,))]
        output = state_dir / "review" / f"evidence-{digest(evidence_id)[:16]}.private.json"
        write_json(output, {"source_repository": manifest["catalog"]["repository"],
                            "source_commit": manifest["catalog"]["repository_commit"], "artifact": artifact,
                            "attempt": json.loads(record), "scores": scores})
        return {"evidence_id": evidence_id, "private_output": str(output), "paid_model_calls": 0}
    finally:
        ledger.close()


def history_report(summary: dict, examples: list[dict]) -> str:
    lines = ["# MMLU-Pro 公开逐题证据与历史错题候选", "",
             "本次导入的是真实公开模型输出，使用本地规则重新判分；未发起模型 API 请求。共同失败项是待复测的历史线索，不能代表当前强模型仍然失败。", "",
             f"- 导入 ID：`{summary['import_id']}`。",
             f"- [上游仓库固定提交]({summary['source_repository']}/tree/{summary['source_commit']}/eval_results)：`{summary['source_commit']}`。",
             f"- 登记的公开结果包：{summary['available_result_packages']} 个，本轮导入 {len(summary['artifacts'])} 个。",
             f"- 参考题库：{summary['reference_task_count']} 题，revision `{summary['reference_source']['revision']}`。",
             f"- 本地重新评分器：`{summary['evaluator_id']}`。", "", "## 对齐与重新评分", "",
             "| 上游声明模型 | 原始记录 | 成功 | 失败 | 未判分或隔离 | 缺失题 |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for artifact in summary["artifacts"]:
        counts = artifact["verdict_counts"]
        lines.append(f"| {artifact['declared_model']} | {artifact['rows']} | {counts.get('passed', 0)} | "
                     f"{counts.get('failed', 0)} | {counts.get('unscored', 0)} | {artifact['missing_reference_tasks']} |")
    lines += ["", "成功和失败仅统计题面、选项映射、学科与参考答案核对通过，且原始输出有明确唯一答案的记录。未判分与缺失不从原始记录或参考题库分母中删除。", "",
              "题面、选项或参考答案变化按记录隔离；不会用题号相同来覆盖内容变化。重复记录、无原始输出、答案解析歧义、越界选项，以及原预测与重新解析不一致，都不构成失败证据。", "",
              "## 历史共同失败候选", "",
              f"- 所选 {len(summary['artifacts'])} 个结果包均有有效失败证据：**{summary['common_failure_count']} 题**。",
              f"- 有失败但覆盖不足、且未观察到有效成功：{summary['incomplete_failure_count']} 题，另留待查。",
              "- 正式 SOTA-Fail：0 / 1000；Evolving 突破事件：0。", "",
              "这些包的完整执行协议及实际模型身份未确认。文件名中的 5-shot 仅作为上游声明保存，不据此认定不同模型使用相同提示、示例、预算或 grader。旧日志也不与当前 zero-shot runner 混排。", "",
              "## 候选学科覆盖", "", "| 学科 | 候选数 |", "| --- | ---: |"]
    lines += [f"| {key} | {value} |" for key, value in summary["candidate_category_counts"].items()]
    lines += ["", "## 前 20 条候选索引", "", "| 题号 | 学科 | 有效失败模型数 |", "| --- | --- | ---: |"]
    lines += [f"| {row['problem_id']} | {row['category']} | {row['model_count']} |" for row in examples]
    lines += ["", "## 使用与复核", "",
              "公开 candidates.jsonl 仅保留题号、revision 哈希和证据 ID；完整题面、选项、参考答案与证据位置保存在本地 imports 目录。原始回答和上游原预测保存在 SQLite，与新评分记录分开。", "",
              "复测队列按学科均衡抽取，可直接交给现有 run 命令。当前面板不包含 GPT-6.1、Kimi K3、当前 Qwen 或 Opus 的已核验逐题证据，仍需补测；不能把旧 Qwen、GPT-4o 或 Sonnet 的失败归到新模型上。", "",
              "模型发布日期或文件提交时间不当作执行时间；没有执行时间与同协议历史基线时，不生成跨月突破事件。", ""]
    return "\n".join(lines)
