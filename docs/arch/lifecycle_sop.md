# DynBench 全链路自维护 SOP（10 阶段闭环）

本文档定义 DynBench 面向**持续演进与人机协同自维护**的标准作业流程，覆盖从外部基准发现、接入认证到 SOTA-Fail 筛题、精简环境校准与统计实验的全部 10 个阶段。

> **治理红线（所有人类与 AI Agent 均须遵守）**：严禁提交 `.env` / `.local/` 或任何密钥；严禁 Agent 代为批准 `dynbench review`、发布正式集合或推送 release；大批量运行前必须先汇报预计请求数并以 `--limit 2` 验证。

---

## 阶段 1：多源周期探索（Discovery）

定期扫描 Hugging Face、GitHub、arXiv 与主流评测注册表，对照 `configs/sources.json` 与 `configs/benchmarks/tracker.json` 双重去重：

```bash
dynbench discover --site all --hf-sort both --include-gated --stage-tracker --output .local/discover.json
```

新发现项必须经上游 API 核验（非 404、记录真实许可与访问门槛）后，再合入 `configs/benchmarks/tracker.json` 与 `configs/i18n/en.json`。

## 阶段 2：上游版本跟踪（Tracking & Maintenance）

监控已接入 benchmark 上游是否发布新 commit、新切片或勘误：

```bash
dynbench maintain daily --registry configs/sources.json --extract
```

遇到 `review_required` 时按 [基准接入 SOP](onboarding_sop.md) 的 **Path C（Re-pin）** 重建切片并刷新认证指纹。

## 阶段 3：入池预检与排队（Precheck & Queue）

查看可派单队列、需先建的共享能力以及许可/判分预检：

```bash
dynbench bench queue --priority 1
```

**许可红线**：`non-commercial` 或 `none-declared` 许可的上游基准**严禁**提交明文题干，必须走 `composed` hash-only 模式（仅保存 `id` + 文件 `sha256` + 逐题 `question_sha256`），由 `bench certify` 强制拦截。

## 阶段 4：隔离波次分发（Dispatch）

如需批量并行接入，可使用 `scripts/dispatch/codex_wave.py` 在独立 git worktree 中按波次派发无头 worker（自动隔离 `.wave.env` 与防重锁；严禁把「共享 kind 开发」与「依赖该 kind 的 benchmark 接入」放进同一波）：

```bash
python scripts/dispatch/codex_wave.py prepare --wave wave-t0-1 --tier T0 --limit 4 --worker-model <worker-model>
python scripts/dispatch/codex_wave.py run --wave wave-t0-1 --concurrency 3
python scripts/dispatch/codex_wave.py harvest --wave wave-t0-1 --apply
```

## 阶段 5：标准化接入与第三方扩展（Onboarding）

遵循 [基准接入 SOP](onboarding_sop.md) 的 4 条路径：
- **Path A (`intake`)**：标准公开问答/选择/代码数据集；
- **Path B (Hand-built)**：容器任务（`harbor` / `swe-patch` / `terminal`）或新 kind；
- **Path C (Re-pin)**：上游版本刷新；
- **Path D (`composed`)**：优先用于多模态、多轮对话、工具/MCP、受控联网、自定义 `checker`、rubric/pairwise 裁判与 hash-only 集，无需新增 kind 代码。
- **第三方零改码运行**：外部团队可直接传入 `--entry /path/to/my-bench.json` 运行 `bench validate / controls / run`。
- **硬件声明**：条目可声明 `host_needs`（如 `["docker", "gpu"]`、`min_ram_gb:32`），由 `setup` / `env pull` 自动核对宿主机能力。

## 阶段 6：离线校验、对照认证与 CI 门禁（Certify & Gate）

每个新接入或变更的 benchmark 必须通过完整认证并提交 `configs/benchmarks/certified/<id>.json`：

```bash
dynbench bench certify <id> --config .local/models.toml --models <cheap-model> --limit 2 [--judge <judge-model>] \
  --output configs/benchmarks/certified/<id>.json
python scripts/ci/certify_changed.py --base origin/main
python -m unittest discover -s tests -q
python scripts/ci/check_contracts.py
```

**验收标准**：`certify_changed.py` 返回 `"ok": true`；全量测试 0 失败；23 份 schema 契约与 `configs/capabilities.json` 完全一致。

## 阶段 7：低成本级联筛题与 SOTA-Fail 闭环（Cascade → Screen → Verify）

详见 [SOTA-Fail 分层构建与帕累托筛题 SOP](sota_fail_sop.md)，核心命令流如下：

```bash
# 1. 廉价模型初筛并保留答复以便审计
dynbench bench run --config .local/models.toml --models <cheap-model> \
  --select <bench> --keep-answers --journal .local/journals/cheap.jsonl

# 2. 过滤简单题，生成疑难残差任务过滤器
dynbench sota cascade --journal .local/journals/cheap.jsonl --output .local/reports/hard_plan.json

# 3. 仅在疑难残差集上运行前沿旗舰面板
dynbench bench run --config .local/models.toml --models <frontier-model-a> <frontier-model-b> \
  --select <bench> --task-filter .local/reports/hard_plan.json --attempts 3 --keep-answers \
  --journal .local/journals/frontier.jsonl

# 4. 冻结面板 -> 筛选全败候选 -> 独立裁判有效性校验 -> 维护者人工复核
dynbench sota panel --journal .local/journals/frontier.jsonl \
  --panel <frontier-model-a> <frontier-model-b> --min-attempts 3 --output .local/panel.json
dynbench sota screen --journal .local/journals/frontier.jsonl --frozen-panel .local/panel.json
dynbench sota verify --journal .local/journals/frontier.jsonl \
  --frozen-panel .local/panel.json --config .local/models.toml --judge <judge-model>
```

## 阶段 8：精简执行环境校准与加速（Lite Alignment）

所有非官方精简环境（如 `win-lite`、`linux-container`、`macos-tart`、`swe-native-aligned`）必须通过 **Equivalence Alignment Gate（等价对齐门禁）** 才能被 `--env-profile auto` 自动选用：

```bash
dynbench env profiles
dynbench env align win-lite --manifest-ok --oracle-parity --noop-parity --tasks-checked 3 \
  --boot-s 18.4 --ram-gb 6.0 --disk-gb 48.0 --note "verified against official Win11 VM"
dynbench bench run --select <id> --config .local/models.toml --models <model_id> \
  --env-profile auto --jobs 4 --resume --cache attempt-1 --journal .local/run.jsonl
```

## 阶段 9：统计显著性实验与裁判去偏校准（Stats & Judge Audit）

正式实验必须锁定六元组协议指纹（`protocol_fingerprint_sha256`）并开启裁判去偏审计：

```bash
dynbench sota stats --journal .local/run.jsonl --cutoff 2025-12-31 --output .local/stats.json
dynbench sota compare --journal .local/run.jsonl --model-a <m1> --model-b <m2> --output .local/compare.json
```

`pairwise-judge` 默认执行双序位置去偏并记录 `position_consistent`；高严谨实验可开启 `strict_consistency: true` 将位置翻转判例记为 `judge_position_bias`。

## 阶段 10：代码审查、站点同步与防泄漏门禁（Review & Sync）

每次框架或清单迭代均执行：
1. **契约与测试门禁**：`python -m unittest discover -s tests -q`、`python scripts/ci/check_contracts.py`；
2. **动态站点同步与泄漏全扫**：`cd site && SITE_BASE=/ npm run build && python3 ../scripts/site/site_sync.py --leak-check dist`；
3. **PR 合并**：经 GitHub Actions 全量检查通过后合入 `main`。
