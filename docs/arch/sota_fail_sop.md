# SOTA-Fail 与 Evolving 构建 SOP

本规范定义 DynBench 从已认证基准库中构建、维护并发布 **SOTA-Fail** 与 **Evolving** 动态题集的标准作业流程：结合**能力-成本帕累托前沿剪枝**、**阶梯难度漏斗**、**冻结多 SOTA 面板确认**、**假阴性独立审计**以及**千题级分片动态状态机**，确保每一道入选与毕业题目都有可复现的协议指纹与可审计证据链。

> **治理红线**：自动化筛选与状态同步流水线仅生成候选清单与待审归档包（强制标记 `human_review_required: true`）；任何 AI Agent 均不得自行批准 `dynbench review` 或发布正式快照，终审与发布必须由人类维护者完成。

## 1. 帕累托前沿标定（`dynbench sota pareto`）

在大规模筛选前，先在小切片上标定候选模型的能力与单题成本，剔除被帕累托支配的高成本低能力模型，并生成标准漏斗编排计划：

```bash
# 1. 小切片标定候选模型
dynbench bench run --select <benchmarks> \
  --config .local/models.toml \
  --models <cheap_model> <mid_model> <frontier_model> \
  --judge <judge_model> \
  --limit 2 --jobs 4 --keep-answers --cache pilot-v1 \
  --journal .local/pilot_pareto.jsonl

# 2. 计算能力-成本帕累托前沿与待审归档清单
dynbench sota pareto \
  --journal .local/pilot_pareto.jsonl \
  --prices .local/prices.toml \
  --target-tasks 1000 --panel-attempts 3 \
  --judge <judge_model> \
  --archive-out .local/sota_archive_manifest.json \
  --output .local/pareto_plan.json
```

关键输出契约：

- **`dynbench-pareto-plan/v1`**：采用统一单题成本口径（`usd_per_task`、`weighted_k_tokens_per_task` 或 `latency_s_proxy`，严禁混用单位），输出非支配前沿 `pareto.frontier`、被支配模型 `pareto.dominated` 以及分阶段执行命令；
- **`dynbench-sota-archive/v1`**：仅记录输入日志 SHA-256、前沿摘要、候选列表、强制 `human_review_required: true` 与 `manifest_sha256`，不含任何密钥或受限原始题面。

## 2. 六阶段阶梯筛题漏斗（S0–S5）

### 阶段 S0：准入与协议锁定
- 仅允许通过 [三阶段验收 SOP](verification_sop.md)（状态为 `certified`）的基准进入筛选；
- 统一锁定本批次六元组协议参数（模型、Harness、环境档位、`reasoning_effort`、输出上限、裁判指纹与缓存盐值）。

### 阶段 S1：轻量模型初筛（淘汰基础题）
使用帕累托前沿最廉价的锚点模型执行单轮筛选（`attempts = 1`），通过 `dynbench sota cascade` 过滤掉已经答对的简单题目，生成剩余题目过滤器：

```bash
dynbench bench run --select <benchmarks> --config .local/models.toml \
  --models <weak_model> --judge <judge_model> --attempts 1 --jobs 8 \
  --cache sota-s1 --journal .local/sota_s1_weak.jsonl

dynbench sota cascade --journal .local/sota_s1_weak.jsonl \
  --models <weak_model> --output .local/sota_s1_keep.json
```

### 阶段 S2：中等前沿模型复筛（淘汰中档题）
仅针对 `--task-filter .local/sota_s1_keep.json` 留下的未解题运行中等拐点模型，继续收窄候选范围：

```bash
dynbench bench run --select <benchmarks> --config .local/models.toml \
  --models <mid_model> --judge <judge_model> \
  --task-filter .local/sota_s1_keep.json \
  --attempts 1 --jobs 6 --cache sota-s2 --journal .local/sota_s2_mid.jsonl

dynbench sota cascade --journal .local/sota_s2_mid.jsonl \
  --models <mid_model> --output .local/sota_s2_keep.json
```

### 阶段 S3：主力强推理模型深筛（收敛前沿边界）
在 S2 残余集合上运行强推理模型（`attempts = 2`，开启 `--keep-answers`），进一步聚焦真正的前沿边界难题：

```bash
dynbench bench run --select <benchmarks> --config .local/models.toml \
  --models <strong_model> --judge <judge_model> \
  --task-filter .local/sota_s2_keep.json \
  --attempts 2 --keep-answers --jobs 4 --cache sota-s3 \
  --journal .local/sota_s3_strong.jsonl

dynbench sota cascade --journal .local/sota_s3_strong.jsonl \
  --models <strong_model> --output .local/sota_s3_keep.json
```

### 阶段 S4：跨家族多 SOTA 面板冻结确认（Frozen Multi-SOTA Panel）
选取至少 **3 个不同模型家族**的旗舰模型，在 S3 残余题上各自独立运行 `attempts = 3`（不同尝试使用独立缓存盐值），并通过 `dynbench sota panel` 冻结面板协议指纹与输出预算（任何来自不同协议或预算的记录在筛选时自动剔除并单独计数，绝不混算）：

```bash
dynbench bench run --select <benchmarks> --config .local/models.toml \
  --models <sota_a> <sota_b> <sota_c> --judge <judge_model> \
  --task-filter .local/sota_s3_keep.json --attempts 3 --keep-answers \
  --jobs 4 --journal .local/sota_s4_panel.jsonl

dynbench sota panel --journal .local/sota_s4_panel.jsonl \
  --panel <sota_a> <sota_b> <sota_c> --min-attempts 3 \
  --output .local/frozen_panel.json
```

**入围硬标准**：面板中每个旗舰模型均达到 `min_attempts = 3` 且**全员 `0/3` 失败**，同时无系统性输出截断（`truncated == 0`）且无基础设施/协议错误（`unscored == 0`）。

### 阶段 S5：假阴性独立审计与维护者终审
使用独立裁判自动审查提取器误判、数学等价表述、多解歧义或坏题，生成带 95% Wilson 置信区间的待审候选列表：

```bash
dynbench sota verify --journal .local/sota_s4_panel.jsonl \
  --frozen-panel .local/frozen_panel.json \
  --config .local/models.toml --judge <independent_judge> \
  --output .local/sota_s5_verify.json

dynbench sota candidates --journal .local/sota_s4_panel.jsonl \
  --frozen-panel .local/frozen_panel.json \
  --verify .local/sota_s5_verify.json
```

被 `sota verify` 标记为 `suspect` 的题目自动排除出候选池；人类维护者复核剩余题目后执行 `dynbench review` 与 `dynbench sota collect`（默认满足单一基准家族占比不超过 5% 及三层去重约束），冻结正式快照。受限许可（`pointer_only`）基准对外仅发布题目 ID、哈希与统计区间。

## 3. 千题级分片动态状态机与 Hugging Face 同步

为支撑超过 1,000 道乃至万题级规模的长期 SOTA-Fail 与 Evolving 演进追踪，`src/dynbench/selection/dynamic_state.py` 实现了**Git 友好的分片动态状态机（`SotaDynamicState`）**与 **Hugging Face Parquet 导出**：

### 3.1 题目生命周期状态
每道题以规范键 `<benchmark_id>/<task_id>` 唯一标识，经历五种明确状态：

| 状态 | 含义 |
| --- | --- |
| `candidate` | 经冻结面板筛出、等待维护者审核的新增共同失败候选 |
| `active` | 经维护者确认的现役 SOTA-Fail 成员，随新一代模型发布持续复测 |
| `graduated` | 原 `active` 题目被新模型在同一协议下连续或独立通过达到 `--confirm-passes`（默认 2 次）后正式毕业，记入 **Evolving** 事件流 |
| `disputed` | 复核中发现提取偏差、数据污染或评分器缺陷而被挂起的争议题 |
| `retired` | 上游撤回、合并去重或被新版本取代的退役题 |

### 3.2 控制面与数据面存储结构
- **GitHub 控制面（分片 JSONL）**：按 `benchmark_id` 分片存放于 `<sota-state-dir>/tasks/<benchmark_id>.jsonl`，辅以只追加的事件日志 `events.jsonl` 与汇总文件 `summary.json`。按基准分片可消除多维护者并发合入冲突，并保持 PR Diff 清晰可审。
- **Hugging Face 数据面（`DynamicBench/sota-fail`）**：通过 `--export-hf-dir` 自动导出标准化 Parquet 数据表（`tasks_state.parquet`、`events.parquet`）、`manifest.json` 与数据集卡片，供社区直接用 DuckDB / Pandas / HF Datasets 查询与复现。

```bash
dynbench sota sync-state \
  --journal .local/sota_s4_panel.jsonl \
  --frozen-panel .local/frozen_panel.json \
  --verify .local/sota_s5_verify.json \
  --confirm-passes 2 \
  --sota-state-dir .local/sota-state \
  --export-hf-dir .local/hf-sota-fail \
  --hf-org DynamicBench --hf-repo sota-fail
```

### 3.3 Evolving 毕业机制
当某道 `active` 题目在新模型复测中达到 `--confirm-passes` 次独立有效通过时，`sync-state` 自动将其状态迁移至 `graduated`，并在 `events.jsonl` 追加一条 `dynbench-sota-event/v1` 毕业记录（包含前置失败证据、新通过模型及确认次数）。后续周期的 SOTA-Fail 快照不再收录已毕业题目，并从已审合格候选池中按多样性配额补充，已发布的历史周快照保持不可变。

## 4. 社区提交与双层验证等级

DynBench 对所有榜单成绩与外部提交严格区分两类验证层级（`verification_tier`），绝不混排：

| 验证层级（`verification_tier`） | 准入方式 | 展示规则 |
| --- | --- | --- |
| **`official_verified`** | 由维护者在统一冻结协议、受控容器/网关与独立裁判下完成全量或抽样复跑核验（对应 `verification_level: verified`） | 进入正式 SOTA-Fail / Evolving 主榜，完整披露复跑范围（`full_rerun` / `sample_rerun` / `rescore`）与核验日期 |
| **`community_reported`** | 社区通过 GitHub Issue / PR 提交脱敏结果包，经无密钥 CI 校验器（`dynbench submission validate`）核对体积、哈希、题号与聚合一致性（对应 `self_reported` / `validated`） | 展示在社区提交专区并明确标注「社区自报 / 材料已校验」，在完成官方独立复现前不与 `official_verified` 成绩混排 |

> **内部校准集边界**：约 100 题的 `Control` 校准集仅作为内部回归与漂移监测基准，不纳入公开排行榜，也不占用 SOTA-Fail 或 Evolving 名额。
