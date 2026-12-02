# 更新日志

本文件记录 DynBench 公开版本的核心功能演进与接口变更。

## v0.4.0 — 六层注入架构、按需数据面与动态 SOTA-Fail 状态机

### 六层可插拔架构与执行引擎
- **六层强类型契约**：在 `src/dynbench/core/layer_contracts.py` 定义覆盖数据（`DataRecipe` / `DataProvider`）、模型（`ModelAdapter`）、Harness（`HarnessAdapter` / `HarnessBudget`）、容器底座（`ContainerBaseSpec` / `ContainerRuntime`）、任务环境（`TaskEnvironment` / `EnvironmentState`）与评分器（`GraderAdapter` / `GradeResult`）的正交接口。
- **热容器工作池（`ContainerPool`）**：为无状态离线代码/脚本判分提供线程安全容器复用池，内置 `--init`、点文件级临时目录擦除与残余进程检测淘汰机制，在消除冷启动开销的同时严格维持单题隔离。
- **统一外部 Harness 注入**：
  - 容器注入协议 `dynbench-injected-harness/v1` 新增多协议凭据映射（`api_protocol: openai | anthropic | gemini | dual`）；
  - 新增通用 stdio NDJSON 协议 `dynbench-harness/v2` 与六元组协议指纹（`ProtocolFingerprint`）、ATIF 兼容轨迹存储（`dynbench-trace/v1`）；
  - 提供 `codex`、`claude-code`、`cursor`、`antigravity`、`mini-agent` 与 `stdio-v2` 参考适配器，以及多编码智能体统一技能同步工具（`skills/` + `scripts/harness/sync_agent_skills.py`）。

### 数据面解耦与基准目录
- **GitHub 控制面 + Hugging Face 数据面分离**：Git 仓库仅保留轻量配置、配方（`data_recipe`：`script` / `asset` / `hf-dataset`）与 SHA-256 哈希清单；原始切片按需拉取至本地 `data/benchmarks/` 并执行哈希校验，支持 `permissive`、`copyleft`、`pointer_only` 与 `gated` 四类许可策略。
- **一基准一文件目录**：所有基准配置拆分至 `configs/benchmarks/entries/<id>.json`（`dynbench-benchmark/v1`），配套声明式 `composed` 题型（图文、音频、视频抽帧、多轮对话、受控工具与 MCP、Sidecar 内网服务与 Harbor 任务栈）。
- **准入门禁与验收闭环**：提供 `dynbench bench certify <id>`、`scripts/ci/certify_changed.py` 与三阶段验收规范（静态契约、无模型对照、锚点模型对齐）；提供 `dynbench env profiles` 精简环境档位与等价对齐门禁。

### SOTA-Fail / Evolving 动态筛选与发布
- **大规模分片状态机**：新增 `dynbench sota sync-state`，以按 `benchmark_id` 分片的 JSONL 与追加事件日志追踪千题级以上的 SOTA-Fail 候选、活跃难题、Evolving 毕业事件及争议项，并支持一键导出至 Hugging Face Parquet 数据集格式（`DynamicBench/sota-fail`）。
- **统计与防污染工具**：新增 `dynbench sota pareto`、`cascade`、`panel`、`verify`、`stats` 与 `compare`，内置无偏 `pass@k` / `pass^k`、精确双尾 McNemar 检验、配对 Bootstrap 95% 置信区间、知识截止日期切片与裁判位置偏置审计。
- **分级验证与社区提交**：明确区分为 `official_verified`（官方独立验证）与 `community_reported`（社区自报/材料校验）两个验证层级。

### 本地控制台与静态站点
- **双模同构数据契约**：`scripts/site/site_sync.py` 与 `dynbench console` 共用 `dynbench.benchmarks.feeds`，产出一致的拆分式静态/实时 JSON Feed（支持 `ETag` 304 条件校验、中英双语切换与强制 `--leak-check` 防泄漏扫描）。

---

## v0.3.0 — 扩展契约、多裁判重判与任务维护流水线

- 新增类型化扩展契约、JSON Schema 导出（`dynbench schema export`）与能力词表校验。
- 新增上游来源观察器（`hf-dataset`、`git-remote`、`https-file`、`manifest`、`directory`）与增量维护队列。
- 新增保守预算预留、共享限速器、断点续跑与多裁判重判协议。
- 新增 `dynbench bench` 插件化统一入口、权限分离的代码判分容器以及统一桌面平台（Linux / Windows / macOS 三层虚拟化架构）。
- 新增本地 `.env` 字面量加载（不执行 shell 展开）、禁止静默模型回退与结果脱敏存储。

## v0.2.0 — 历史公开输出重判

- 支持离线导入固定版本的 MMLU-Pro 公开逐题输出包，并在不发起付费调用的情况下按保守规则重判。
- 支持题目、选项与参考答案变更审计，导出历史共同失败线索与复测队列。

## v0.1.0 — 初始框架

- 实现固定版本基准采样、多协议模型配置适配器、规则判分、可续跑执行与公开摘要导出。
