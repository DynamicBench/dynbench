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

### 阶段 S0：准入、双门禁预检与协议锁定
- 仅允许通过 [三阶段验收 SOP](verification_sop.md)（状态为 `certified` 且认证指纹无漂移）的基准进入筛选；
- 统一锁定本批次六元组协议参数（模型、Harness、环境档位、`reasoning_effort`、输出上限、裁判指纹与缓存盐值）；
- **双轨裁判对齐与跨网关合并规则（`configs/benchmarks/judge_policy.json`）**：
  - **`equivalence_checker`（等价核验占位符）**：统一选用非同家族自判的通用 Check Model（如 `qwen-plus` / `deepseek-v4.1-flash` / `gemini-4-hydrogen`）；跨节点合并（`dynbench sota merge-handoff`）时，核心题面与评分器指纹（`tasks_sha256` / `task_protocol_hash` / `composition_sha256` / `grader` / `source_revision` / `max_output_tokens`）仍保持 100% 严锁，允许同规范模型跨网关合并及经审计的非自判 Check Model 替换（写入 `merge_report.json["fingerprint_parity"]["judge_audit"]`，严禁同家族自判）；
  - **`rubric_scorer`（官方绑定 Value Model / Rubric 裁判）**：最终正式评测必须对齐 `official_judge_models`；除同规范模型跨网关等价外，替换不同裁判模型仍严格触发 `ProtocolDriftError` 阻断混算。
- **门禁 1 — 长上下文端点无静默截断强制预检（Mandatory Un-truncated Long-Context Endpoint Check）**：
  - 在启动任何大规模 SOTA-Fail 筛选前，必须对全部面板模型与裁判端点执行超长上下文（输入与输出）探针检查；
  - **高危警示**：部分中转代理或兼容网关会在不报错的情况下对长提示词或长工具输出执行**静默中段截断（例如插入 `[... bytes omitted ...]` 或静默裁切上下文窗口）**，导致模型缺失关键题面或上下文证据、系统性制造假阴性并污染整个 SOTA-Fail 候选池；
  - 一旦探测到静默中段截断或非预期的上下文裁切，必须立即中止该端点、切换至已验证的无截断直连端点，并将受污染日志按“修复后归档 + 干净重跑”协议隔离归档，绝不可混入冻结面板。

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

> **多阶段自动级联与执行加速（`scripts/sota/run_cascade.py`）**：生产环境可使用 `scripts/sota/run_cascade.py` 串联多阶段 `--stop-on-pass` 漏斗、双门禁（`--gates`）与动态配额熔断（`--check-quota`、`--forbid-accounts`、`--max-quota-drop-pct`），并通过以下透传参数启用执行期加速，无需手工注入环境变量：
> - `--grade-jobs N`：透传至 `dynbench bench run --grade-jobs N`，将硬件判分并发（Docker/GPU/KVM）与 `--jobs` LLM 推理并发解耦；
> - `--prefetch-images`：透传至 `dynbench bench run --prefetch-images`，按局部性分组提前异步预拉下一批容器镜像；
> - `--kvm-warm-pool`：在子进程环境中启用 `DYNBENCH_KVM_WARM_POOL=1`，为桌面基准启用只读 CoW 热池快速恢复。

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

### 阶段 S5：门禁 2 —— 0%-FN 假阴性独立取证审计与维护者终审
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

**0%-FN 失败取证分类法（Forensic Taxonomy）**：任何 `0/K` 共同失败候选在进入人类维护者终审前，必须按以下五类逐一排除假阴性，**仅第 5 类允许进入 SOTA-Fail 候选池**：

| 归因分类 | 典型特征 | 强制处置动作 |
| --- | --- | --- |
| 1. `truncation`（截断假阴性） | `output_truncated: true`、推理未收尾或网关静默中段截断（`[... bytes omitted ...]`） | 调高 `--max-output-tokens` 或更换无截断端点，归档旧日志后干净重跑 |
| 2. `infra_oom`（基础设施/OOM 错误） | 容器/KVM OOM、超时、依赖拉取失败、`passed: null`（`unscored`） | 修复宿主机/容器资源或环境配置后重跑，绝不计为模型失败 |
| 3. `judge_fn`（提取器/裁判假阴性） | 正则误截断、LaTeX/代码块等价表述被拒、视觉裁判未传图或提示词歧义 | 修复提取器或裁判模板，归档旧日志后干净重跑并更新认证指纹 |
| 4. `upstream_defect`（上游真值/题面缺陷） | 上游参考答案错误、评分标准自相矛盾、素材损坏或题目无解 | 标记 `disputed` / `retired`，记录取证说明并移出候选池 |
| 5. `true_sota_fail`（真实 SOTA-Fail） | 已排除 1–4 项、正/负对照健康、跨家族面板全员有效 `0/K` 失败 | 保留在 `candidates` 队列，移交人类维护者执行 `dynbench review` |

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
- **GitHub 控制面（单一事实来源）**：
  - 基准状态、认证记录、0%-FN 缺陷修复台账（`configs/benchmarks/errata.json`）与等价加速台账（`configs/benchmarks/acceleration.json`）统一维护在 GitHub 仓库中；
  - SOTA-Fail 动态状态机按 `benchmark_id` 分片存放于 `<sota-state-dir>/tasks/<benchmark_id>.jsonl`，辅以只追加的事件日志 `events.jsonl` 与汇总文件 `summary.json`。按基准分片可消除多维护者并发合入冲突，并保持 PR Diff 清晰可审。
- **Hugging Face 单向公开数据面（4 表 Parquet，维护者显式触发）**：
  - 通过 `dynbench publish export-hf` 从 GitHub 单向导出 4 张标准化指针表（Parquet + JSONL 镜像、`README.md` YAML `configs:` 卡片与 `manifest.json` SHA-256 摘要），严禁反向在 HF 侧直接修改数据：
    1. `data/benchmarks_status/`（`benchmarks_status`）：全量追踪、已接入与已认证基准状态表；
    2. `data/errata_and_fixes/`（`errata_and_fixes`）：经 0%-FN 审计核实并修复的基准/评分器/环境缺陷台账；
    3. `data/accel_equivalence/`（`accel_equivalence`）：经 Profiling-First 与等价性证明验证的加速优化台账；
    4. `data/sota_fail/`（`sota_fail` / `sota_events`）：`tasks_state.parquet` 与 `events.parquet` 动态状态与事件表。
  - **严格安全默认值**：`dynbench publish export-hf` 默认排除未审批的 `status == "candidate"` 候选行（仅当显式传入 `--include-candidates` 生成本地预审包时才包含，并在 `manifest.json` 强制写入 `"preview_only": true`），并在写盘前执行内置隐私/密钥/私网路径防泄漏扫描；导出命令仅落盘至本地暂存目录（`"uploaded": false`），正式上传 HF 必须由人类维护者手工确认后执行。

```bash
# 1. 同步分片动态状态机
dynbench sota sync-state \
  --journal .local/sota_s4_panel.jsonl \
  --frozen-panel .local/frozen_panel.json \
  --verify .local/sota_s5_verify.json \
  --confirm-passes 2 \
  --sota-state-dir .local/sota-state

# 2. 维护者单向暂存 4 表 Hugging Face 公开数据包（默认剔除未审 candidate，不自动上传）
dynbench publish export-hf \
  --output .local/hf-bundle \
  --sota-state-dir .local/sota-state \
  --hf-org DynamicBench --hf-repo dynbench

# 3. 维护者生成静态站点公开 SOTA 快照（零模型调用、仅指针白名单、剔除 candidate、不自动提交）
dynbench sota publish-site \
  --sota-state-dir .local/sota-state \
  --frozen-panel .local/frozen_panel.json \
  --screen .local/sota_s4_screen.json \
  --verify .local/sota_s5_verify.json \
  --hf-bundle-manifest .local/hf-bundle/manifest.json \
  --output results/sota
```

> **维护者门禁（`publish-site`）**：`dynbench sota publish-site` 以只读方式读取 `--sota-state-dir`，严格剔除 `candidate` 行（G4）、对 `first_solver` 执行公开名脱敏（G6）并通过字段白名单与防泄漏扫描后写出 `results/sota/summary.json` 与 `results/sota/tasks/<catalog_id>.jsonl`；它绝不自动 `git commit` 或批准审核。在维护者人工审阅并提交 `results/sota/` 之前，站点 `/benchmarks/` 与各详情页的阶段 04–06 与演化面板保持诚实的「尚未发布」空状态。

### 3.3 Evolving 毕业机制与定期同步节律
当某道 `active` 题目在新模型复测中达到 `--confirm-passes` 次独立有效通过（且严格满足 `output_truncated == false` 与 `task_revision == rec["revision_hash"]`，防止截断输出或上游重锁后的旧记录误触发毕业）时，`sync-state` 自动将其状态迁移至 `graduated`，并在 `events.jsonl` 追加一条 `dynbench-sota-event/v1` 毕业记录（包含前置失败证据、新通过模型及确认次数）。后续周期的 SOTA-Fail 快照不再收录已毕业题目，并从已审合格候选池中按多样性配额补充，已发布的历史周快照保持不可变。

**定期追踪、状态同步与修复重跑节律**：
- **周度（Weekly）**：执行上游漂移与认证指纹巡检（`dynbench maintain daily --registry configs/sources.json` + `dynbench maintain audit --only-certified --sota-state-dir .local/sota-state --stale-days 90 --fail-on-issues`，严格零模型调用）并同步 `sota sync-state`，自动汇出待审 `candidate` / `disputed` 队列（强制 `human_review_required: true`）与预算账户余量（`BudgetAccount`）；
- **月度 / 新旗舰发布**：针对维护计划标出的超 30 天未复测 `active` 任务发起受预算保护的增量复测与毕业判定；
- **季度（Quarterly）**：执行 T0/T1/T2 基准目录与 `tracker.json` 剪枝及超期认证记录刷新；
- **修复后归档 + 干净重跑（Post-fix Archive + Clean Re-run）**：凡修复端点截断、评分器/提取器假阴性或完成基准重锁后，必须先归档旧日志与旧缓存，换用新 `--cache` 盐值重新运行完整样本，再生成新的 `frozen_panel.json` 并执行 `sota verify` 与 `sota sync-state`。

## 4. 社区提交与双层验证等级

DynBench 对所有榜单成绩与外部提交严格区分两类验证层级（`verification_tier`），绝不混排：

| 验证层级（`verification_tier`） | 准入方式 | 展示规则 |
| --- | --- | --- |
| **`official_verified`** | 由维护者在统一冻结协议、受控容器/网关与独立裁判下完成全量或抽样复跑核验（对应 `verification_level: verified`） | 进入正式 SOTA-Fail / Evolving 主榜，完整披露复跑范围（`full_rerun` / `sample_rerun` / `rescore`）与核验日期 |
| **`community_reported`** | 社区通过 GitHub Issue / PR 提交脱敏结果包，经无密钥 CI 校验器（`dynbench submission validate`）核对体积、哈希、题号与聚合一致性（对应 `self_reported` / `validated`） | 展示在社区提交专区并明确标注「社区自报 / 材料已校验」，在完成官方独立复现前不与 `official_verified` 成绩混排 |

> **内部校准集边界**：约 100 题的 `Control` 校准集仅作为内部回归与漂移监测基准，不纳入公开排行榜，也不占用 SOTA-Fail 或 Evolving 名额。
