# SOTA-Fail 分层构建与帕累托筛题 SOP

本规范定义从已认证基准中以最低推理与裁判成本，逐步收敛并构建高置信度 **SOTA-Fail 候选集** 的标准作业流程。核心思路结合 **能力-成本帕累托前沿剪枝**（借鉴 Artificial Analysis Intelligence-vs-Price 曲线）与 **阶梯难度漏斗（Weak → Mid → Strong → Multi-SOTA Panel）**：先剔除被帕累托支配的高价低能模型，再用低成本模型淘汰简单与中等题，只把最硬的残余题送往跨家族旗舰面板多轮确认。

> **治理红线**：自动化流程只产出**待审归档包**（强制 `human_review_required: true`）；任何 AI Agent 不得自行执行 `dynbench review` 批准或公开发布 SOTA-Fail 集合，最终放行必须由人类维护者完成。

---

## 1. 帕累托前沿剪枝（`dynbench sota pareto`）

在全量筛题前，先用 1–5 题小切片标定候选模型，计算实证能力-成本前沿：

```bash
# 1. 小切片标定候选模型
dynbench bench run --select t0-probe --config .local/models.toml \
  --models cheap-model frontier-model --judge judge-model \
  --limit 1 --jobs 4 --keep-answers --cache pilot-v1 --journal .local/pilot_pareto.jsonl

# 2. 计算能力-成本帕累托前沿与 5 阶段执行计划
dynbench sota pareto --journal .local/pilot_pareto.jsonl \
  --prices .local/prices.toml --target-tasks 1000 --panel-attempts 3 \
  --judge judge-model --archive-out .local/sota_archive_manifest.json \
  --output .local/pareto_plan.json
```

核心输出契约：
- **`dynbench-pareto-plan/v1`**：统一成本口径（`usd_per_task` / `weighted_k_tokens_per_task` / `latency_s_proxy`，绝不混用单位），输出 `pareto.frontier`（从最便宜锚点到旗舰顶点）、被剪枝的 `pareto.dominated`、各阶段可执行 CLI 命令及预计降本比例。
- **`dynbench-sota-archive/v1`**：仅包含输入日志 SHA-256、前沿摘要、候选 ID、强制 `human_review_required: true` 与 `manifest_sha256`（不含任何密钥或受限原始题面）。

---

## 2. 六阶段阶梯漏斗（S0–S5）

### 阶段 S0：准入前提

- 仅允许已通过 [三阶段验收 SOP](verification_sop.md)（`certified`）的基准进入漏斗；
- 固定本批次六元组协议参数（模型、Harness、环境档位、`reasoning_effort`、`max_output_tokens`、统一裁判指纹与 `--cache` 盐值）。

### 阶段 S1：廉价模型初筛（Weak Tier — 淘汰简单题）

以最低单题成本快速过滤 50%–65% 的基础题（`attempts = 1`）：

```bash
dynbench bench run --select <benchmarks> --config .local/models.toml \
  --models <weak_model> --judge <judge> --attempts 1 --jobs 8 \
  --cache sota-s1 --journal .local/sota_s1_weak.jsonl
dynbench sota cascade --journal .local/sota_s1_weak.jsonl \
  --models <weak_model> --output .local/sota_s1_keep.json
```

凡在 S1 答对（`passed == true`）立即剔除，其余进入 S2。

### 阶段 S2：中等帕累托拐点复筛（Mid Tier — 淘汰中等题）

仅在 `--task-filter .local/sota_s1_keep.json` 上运行帕累托拐点模型，进一步过滤 35%–45% 中档题：

```bash
dynbench bench run --select <benchmarks> --config .local/models.toml \
  --models <mid_model> --judge <judge> --task-filter .local/sota_s1_keep.json \
  --attempts 1 --jobs 6 --cache sota-s2 --journal .local/sota_s2_mid.jsonl
dynbench sota cascade --journal .local/sota_s2_mid.jsonl \
  --models <mid_model> --output .local/sota_s2_keep.json
```

### 阶段 S3：强推理模型深筛（Strong Tier — 收敛至前沿边界）

使用主力强推理模型（`attempts = 2`，开启 `--keep-answers`）收敛至原始题库的约 10%–25%：

```bash
dynbench bench run --select <benchmarks> --config .local/models.toml \
  --models <strong_model> --judge <judge> --task-filter .local/sota_s2_keep.json \
  --attempts 2 --keep-answers --jobs 4 --cache sota-s3 \
  --journal .local/sota_s3_strong.jsonl
dynbench sota cascade --journal .local/sota_s3_strong.jsonl \
  --models <strong_model> --output .local/sota_s3_keep.json
```

### 阶段 S4：跨家族多 SOTA 旗舰面板确认（Frozen Multi-SOTA Panel）

至少选择 **3 个不同模型家族**的旗舰模型，在 S3 残余题上各自独立运行 `attempts = 3`（不同 `--cache` 盐值），并冻结面板协议指纹（不同协议的行自动丢弃不混算）：

```bash
dynbench bench run --select <benchmarks> --config .local/models.toml \
  --models <sota_a> <sota_b> <sota_c> --judge <judge> \
  --task-filter .local/sota_s3_keep.json --attempts 3 --keep-answers \
  --jobs 4 --journal .local/sota_s4_panel.jsonl
dynbench sota panel --journal .local/sota_s4_panel.jsonl \
  --panel <sota_a> <sota_b> <sota_c> --min-attempts 3 \
  --output .local/frozen_panel.json
```

**入围条件**：面板内全部旗舰模型均达到 `min_attempts = 3` 且 **全员 `0/3` 失败**，无系统性截断（`truncated == 0`）且无协议错误（`unscored == 0`）。

### 阶段 S5：假阴性审计与维护者终审归档

```bash
# 1. 独立裁判审计提取器误判、等价表述与题面歧义
dynbench sota verify --journal .local/sota_s4_panel.jsonl \
  --frozen-panel .local/frozen_panel.json --config .local/models.toml \
  --judge <independent_judge> --output .local/sota_s5_verify.json

# 2. 导出待审候选清单（附 95% Wilson 区间）
dynbench sota candidates --journal .local/sota_s4_panel.jsonl \
  --frozen-panel .local/frozen_panel.json
```

维护者复核 `suspect` 条目后，对确认无歧义的真难题执行 `dynbench review` 与 `dynbench sota collect` 冻结快照（非商用与 `none-declared` 基准对外仅发布 ID、哈希与统计区间）。

---

## 3. 成本估算参考（以 1,000 题为例）

| 阶段 | 模型层 | 预计入题量 | 尝试数 | 预计淘汰率 | 预计出题量 | 目的 |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| **S1** | 帕累托锚点廉价模型 | 1,000 | 1 | 50%–65% | ~400 | 低成本扫清基础题 |
| **S2** | 中等帕累托拐点模型 | ~400 | 1 | 35%–45% | ~240 | 过滤中等难度题 |
| **S3** | 主力强推理模型 | ~240 | 2 | 40%–50% | ~130 | 收敛至前沿边界 |
| **S4** | 3× 跨家族 SOTA 面板 | ~130 | 3 | 50%–65% | ~50–65 | 跨家族多轮确认 `0/K` |
| **S5** | 独立裁判 + 维护者终审 | ~50–65 | 1 | 10%–25% 假阴性 | ~40–50 | 排除误判、锁定真 SOTA-Fail |

相比直接用 3 个旗舰模型对 1,000 题各跑 3 次（9,000 次旗舰调用），阶梯漏斗仅需约 **1,170 次旗舰调用**，旗舰推理成本降低 **> 85%**。
