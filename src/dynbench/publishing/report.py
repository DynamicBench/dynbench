from __future__ import annotations

from pathlib import Path

from ..adapters.benchmarks.mmlu_pro import load_suite
from ..core.io import digest, now, write_json
from ..maintenance.state import Ledger
from ..selection.panel import evaluate_panel


def public_summary(state_dir: Path, run_id: str) -> dict:
    ledger = Ledger(state_dir / "state.sqlite")
    try:
        manifest = ledger.run(run_id)
        suite, tasks = load_suite(state_dir / "runs" / run_id / "suite.json")
        if suite["content_hash"] != manifest["suite_content_hash"]:
            raise ValueError("Run suite mismatch")
        panel = evaluate_panel(manifest, tasks, ledger.latest(run_id), ledger.latest_scores(run_id))
        # Construct from an explicit whitelist, never by removing a blacklist from private run data.
        return {
            "schema_version": 1, "run_id": run_id, "created_at": manifest["created_at"],
            "snapshot_id": manifest["snapshot_id"], "protocol_hash": manifest["protocol_hash"],
            "synthetic": manifest["synthetic"], "verification_level": manifest["verification_level"],
            "official_leaderboard_eligible": False,
            "model_identities": manifest["models"],
            "source": {key: suite["source"][key] for key in
                       ("benchmark_id", "dataset", "revision", "file", "sha256", "license", "split")},
            "sample": suite["selection"],
            "protocol": manifest["protocol"],
            "limitations": ["Single-source pilot with unreviewed tasks; no official SOTA-Fail collection",
                            "Custom zero-shot protocol; not comparable with official benchmark scores",
                            "Synthetic outputs are pipeline tests, not model capability evidence"] if manifest["synthetic"] else
                           ["Single-source pilot with unreviewed tasks; no official SOTA-Fail collection",
                "Custom zero-shot protocol; model identities and outputs are not independently verified"],
            **panel,
        }
    finally:
        ledger.close()


def export_summary(state_dir: Path, run_id: str, destination: Path) -> dict:
    result = public_summary(state_dir, run_id)
    result["export_hash"] = digest(result)
    write_json(destination, result)
    return result


def markdown_report(result: dict) -> str:
    synthetic = result["synthetic"]
    lines = ["# DynBench 试点运行报告", "", "本次使用真实来源题目。" +
             ("模型输出为确定性模拟，仅用于检查流水线，不代表任何真实模型成绩。" if synthetic else
              "模型输出来自配置的 API；模型身份与成绩尚未独立复核。"), "",
             f"- 运行：`{result['run_id']}`",
             f"- 数据快照：`{result['snapshot_id']}`",
             f"- 数据 revision：`{result['source']['revision']}`",
             f"- 协议哈希：`{result['protocol_hash']}`",
             f"- 样本：{result['sample']['actual_size']} 题，{len(result['sample']['category_counts'])} 个学科。",
             "- 协议：自定义 zero-shot，明确 FINAL 选项；不能与官方 MMLU-Pro 成绩直接比较。", "",
             "## 覆盖与结果", "",
             "| 模型配置 | 计划尝试 | 有效判分 | 成功 | 失败 | 故障 | 未判分 | 未运行 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for model_id, metrics in result["models"].items():
        lines.append(f"| {model_id} | " + " | ".join(str(metrics[key]) for key in
                     ("expected_attempts", "valid_attempts", "successes", "failures", "errors", "unscored", "not_run")) + " |")
    lines += ["", "故障、未判分和未运行始终保留在计划尝试分母中。conditional_accuracy 仅作为有效样本上的条件统计，不是完整覆盖成绩。", "",
              "## 候选筛选", "",
              f"- 真实失败候选：{len(result['failure_candidates'])} 题，仍需题目与面板审核。",
              f"- 模拟面板全部有效且失败：{len(result['demo_all_failed'])} 题，仅用于检查筛选逻辑。",
              "- 本运行报告不执行正式题集准入；已审核集合通过 collection / publish 单独管理。", "", "## 学科覆盖", "",
              "| 学科 | 题量 |", "| --- | ---: |"]
    lines += [f"| {category} | {count} |" for category, count in result["sample"]["category_counts"].items()]
    lines += ["", "## 数据与证据位置", "", "本地 SQLite、原始模型文本和分数记录位于 `.local/`。公开 JSON 仅包含白名单摘要、哈希与证据 ID，不包含题目答案、原始输出、endpoint 或凭证。", "",
              "重判追加 ScoreRecord；同一 run ID 再次执行会跳过已完成尝试，使用 --retry-errors 可以为失败槽位新增 Attempt。", ""]
    return "\n".join(lines)

