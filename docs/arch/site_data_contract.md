# 站点数据契约与公私配置边界

DynBench 的交互式 WebUI（首页 `/`、基准接入矩阵 `/benchmarks/`、动态排行榜 `/leaderboard/` 与控制台 `/console/`，均支持中英双语）采用**拆分式 JSON Feed 动态加载架构**，避免将庞大的全量数据内联进构建产物，同时确保静态站点与本地实时控制台使用完全一致的数据契约。

## 1. 公私配置边界与防泄漏门禁

仓库严格区分公开控制面与本地私密运行态：

| 分类 | 路径示例 | 是否入库 | 说明 |
| --- | --- | --- | --- |
| **公开配置与配方** | `configs/benchmarks/entries/`、`configs/inventory.json`、`configs/benchmarks/tracker.json`、`configs/i18n/en.json` | 入库 | 基准定义、许可策略、能力词表、认证指纹与双语词条 |
| **公开脱敏汇总** | `configs/benchmarks/certified/`、`results/coverage/summary.json`、`results/history/summary.json` | 入库 | 仅含计数、哈希、统计区间与公开模型标识，绝不含原始题面或回答 |
| **私密凭据与本地运行态** | `.env`、`.local/`、`data/benchmarks/` | **严禁入库** | API Key、本地模型配置 TOML、完整 `run.jsonl`、原始回答、按需下载的原始数据集 |

在生成站点数据及构建发布前，`scripts/site/site_sync.py --leak-check <dir>` 会强制扫描全部 HTML、JSON、Markdown、SVG 与内联脚本，一旦检测到以下任一特征立即中止并报错：

- 任意 API Key / Token / Bearer / JWT（`sk-*`、`hf_*`、`ghp_*`、`AKIA*`、`AIza*` 等）；
- 本机用户主目录绝对路径、内网或公网 IPv4 地址及私密代理端口；
- 账户财务字段及环境变量 `DYNBENCH_PRIVATE_NAMES` 中声明的私有主机或内部标识。

## 2. 静态站点与本地控制台同构 Feed

`scripts/site/site_sync.py`（静态生成至 `site/public/data/`）与 `dynbench console`（实时提供 `/api/*`）共用纯标准库模块 `src/dynbench/benchmarks/feeds.py`，产出完全一致的 JSON Schema：

| 逻辑 Feed | 静态路径（`site/public/data/`） | 实时接口（`dynbench console`） | Schema | 用途与体积预算 |
| --- | --- | --- | --- | --- |
| 清单索引 | `manifest.json` | `/api/manifest` | `dynbench-site-manifest/v1` | 服务发现、核心计数（含 `counts.lifecycle` 六阶段家族数与题数、`counts.sota_published`）、各 Feed 内容哈希（`?v=<sha256>`）与 `benchmarks_version`，始终 `< 2 KB` |
| 首页概览 | `overview.{zh,en}.json` | `/api/site/overview?lang=zh\|en` | `dynbench-site-overview/v1` | 首页 KPI、接入漏斗、公开赛道、架构目标、流程图数据、六层扩展 Hook 目录（`hooks`）与近期动态 |
| 基准轻量索引 | `benchmarks-index.{zh,en}.json` | `/api/benchmarks/index?lang=zh\|en` | `dynbench-benchmarks-index/v1` | 全部已接入与追踪中基准的摘要字段（每条 `< 1 KB`），支撑千级基准的即时检索、多维筛选与分页；每条带生命周期位掩码 `lc`，非零时带 `sf: [未解决, 已毕业]`；顶层 `lifecycle_labels` 按语言给出阶段名。不再携带 `hooks`（状态页从未使用，Hook 目录只在概览 Feed 中） |
| 生命周期流水线 | `pipeline.json`（不分语言） | `/api/pipeline` | `dynbench-pipeline/v1` | 六阶段家族数 / 条目数 / 题数、四分类问题/解决汇总（`outcome_taxonomy`）、按分级与领域的分布、演化统计（KM 生存曲线、首解模型、最近毕业、`pending_candidates` 待审候选计数）与勘误 / 加速台账摘要，始终 `≤ 20 KB` |
| 单基准详情 | `benchmarks/<id>.json` | `/api/benchmarks/<id>` | `dynbench-benchmark-detail/v2` | v1 的严格超集：完整目录条目、认证记录、已测模型、六层配置配方与中英说明，外加 §2.2 的 v2 字段（含 `outcome_taxonomy` 与零泄漏 `qa_showcase`）；按需懒加载，原始体积 `≤ 32 KB` |
| 通过率矩阵 | `matrix.json` | `/api/matrix` | `dynbench-matrix/v1` | 稀疏 `benchmark × model` 通过率统计（静态来自覆盖汇总；实时控制台额外合并本地日志） |
| 排行榜数据 | `leaderboard.{zh,en}.json` | `/api/leaderboard?lang=zh\|en` | `dynbench-leaderboard/v1` | 已发布赛道快照、冻结面板规格、目标题量与候选线索 |

### 2.1 六阶段生命周期

生命周期描述基准**接入之后**的动态流水线，与描述接入进度的 Rung 阶梯（已认证 → 已调研）相互独立。每个阶段对单个 catalog 条目独立判定（不要求前一阶段已达成），家族聚合规则为：任一条目达成即达成、题数为已达成条目之和、时间取最早。只有已接入（integrated）家族参与聚合；追踪项即使引用了已有 catalog 条目也不继承其生命周期。

| 位 | 键名 | 达成条件（单个条目） | 题数口径 | 时间 `at` | 数据源 |
| --- | --- | --- | --- | --- | --- |
| 0 | `onboarded` | 认证状态为 `certified` | 条目 `tasks` | `certified_at` | 认证记录 |
| 1 | `optimized`（可选） | 至少一条加速记录的 `benchmark_ids` 含该条目，且 `zero_leak_verified: true`、`equivalence_proof` 非空；`"*"` 全局记录不计入 | 条目 `tasks` | 最早 `verified_at` | `configs/benchmarks/acceleration.json` |
| 2 | `evaluated` | `tasks_tested > 0`（覆盖汇总或公开快照 `screening.scored`）；有面板筛选时 `sub: "screened"` | 已打分题数 | `screening.screened_at` | `results/coverage/summary.json`、`results/sota/` |
| 3 | `audited` | 公开快照 `audit.audited_at` 非空 | `audit.audited_tasks`（无则回退 `audit.verified`） | `audit.audited_at` | `results/sota/summary.json` |
| 4 | `archived` | 公开快照 `archive.archived_at` 非空 | 非 candidate 任务数 | `archive.archived_at` | `results/sota/summary.json` |
| 5 | `sota_fail` | 至少 1 条 `active` 或 `graduated` 任务（待维护者审阅的 `pending_candidates` 仅在 `sub` 与 `evolution` 计数，绝不提前标记 `active`） | `active + graduated` | 最早 `activated_at` | `results/sota/tasks/*.jsonl` |

每个阶段输出为 `StageCell`：`{reached, at, tasks, optional?, sub?}`；未达成时 `at = null`、`tasks = 0`。索引中的 `lc` 第 i 位表示第 i 个阶段已达成。

`results/sota/` 是由维护者审阅后手动提交的公开快照（`dynbench-public-sota/v1`）。该目录不存在时，`feeds.load_public_sota()` 返回 `published: false`，阶段 3–5 与演化统计如实为空，不造数。任务行只允许白名单指针字段，`candidate` 行在读取时即被丢弃，`first_solver` 经 `_public_model_label` 脱敏。

演化统计用 Kaplan–Meier 估计解决时间：已毕业任务为事件，`active` / `disputed` 任务在构建时间处右删失，`retired` 不计入；`S(t) = ∏(1 − d_j / n_j)`，中位解决时间取 `S(t) ≤ 0.5` 的最小 t，曲线未降到 0.5 时为 `null`（界面显示“未达到，> max_days 天”），曲线点数降采样到 ≤ 64。

### 2.2 单基准详情 v2 新增字段

| 字段 | 内容 |
| --- | --- |
| `entry_ids` | 该家族的 catalog 条目 id |
| `identity` | `tier`、`license`、`license_class`、`pointer_only`（许可类别不属于 permissive / project 时为真）、`upstream`（url、location、revision 及前 12 位、observer、adapter）、`selection`（上游题数、选取题数、丢弃数与 DynBench 自写的选取规则，≤ 600 字符） |
| `lifecycle` | `{stages: Record<阶段, StageCell>, furthest, mask}` |
| `cli` | 仅已接入家族：`pull`（`dynbench data pull`）、`run`（`dynbench bench run … --limit 2`，有 judge 角色时追加 `--role judge=<config_id>`）、`certify`（每个条目一行 `dynbench bench certify`） |
| `screening` | 筛选漏斗：题数、已打分、面板筛选、0/K 共同失败、0%-FN 核查、SOTA 未解决 / 已毕业、待审候选计数（`pending_candidates`）、打分分布（`unit` 为 `task×model` 或 `task×model×attempt`）与匿名化模型覆盖汇总；`source` 为 `coverage` 或 `public-sota` |
| `outcome_taxonomy` | 四分类问题/解决统计：`solved`（已解决题数与毕业统计）、`unsolved_blocked`（阻塞/缺模态/未评分基础设施题数）、`unsolved_capability`（`active` + `pending_review` 能力不足题数）、`unsolved_task_defect`（争议与已核查缺陷/勘误题数） |
| `qa_showcase` | 仅已接入家族，严格零泄漏（通过 G1–G8）：`walkthrough`（基于 G3 模板或结构化协议生成的输入形态、输出格式、判分规则与 3 条 DynBench 合成对照轨迹 `pass_example` / `fail_example` / `hedge_example`）与 `notable_tasks`（仅指针 `task_id`、分桶、状态与经 G3 扫描的简明诊断） |
| `evolution` | `{published, km, tasks_inline, tasks_file}`；≤ 60 条 SOTA 任务时直接内嵌指针行 |
| `ledger` | 该家族条目的勘误行（`kind` 为 `dynbench_fix` / `upstream_defect` / `environment`，`fix_commit` 链接到仓库提交，上游未修复时为 `null`）、加速行（`speedup_x` 取第一个 `*_speedup_x` 指标）与全局优化列表 `global_acceleration` |
| `provenance` | `generated_at`、`repo_head`、`feeds_version` |

勘误与加速台账由 `src/dynbench/benchmarks/ledgers.py` 统一读取和校验，`dynbench publish export-hf` 与站点 Feed 共用同一套规则：每条记录必须声明 `pointer_only: true`，不得出现原始题面键（`prompt`、`question`、`reference_answer` 等），可选的 `task_refs` 只接受任务 id。`site_sync.py` 在写出 `pipeline.json` 和每个详情文件前再做一次原始题面键扫描，并校验所有基准 id 符合路由规则 `^[a-z0-9][a-z0-9._-]*$` 且不是保留字 `index`、`_`、`pipeline`。

## 3. 双模自适应客户端（`site/src/webui/dataClient.ts`）

1. 每个交互页面仅向 React 根节点注入极简引导参数（`{ lang, baseUrl, repo }`），不在 HTML 中硬编码大体积数据。
2. 页面挂载时 `detectDataSource(baseUrl)` 探测 `/api/manifest`：
   - **实时模式（`dynbench console`）**：识别 `mode === "live"` 后直接请求 `/api/*`，携带 `If-None-Match`（`ETag`）实现无变更 `304 Not Modified` 空响应，并在前台每 5 秒（后台标签页每 15 秒）轮询刷新；
   - **静态模式（静态部署 / `astro preview`）**：先以 `cache: 'no-cache'` 拉取 `manifest.json`，再凭 `?v=<sha256>` 按需加载本页所需 Feed，实现数据更新即刻失效旧缓存。
3. **外置数据基址覆盖**：静态站点支持通过 `window.__DYNBENCH_DATA_BASE__` 或 `<meta name="dynbench-data-base" content="...">` 将数据面指向独立的数据分支或对象存储 CDN，实现文档与数据解耦刷新。

## 4. 独立刷新数据面与发布校验

当仅更新基准接入状态或覆盖汇总而未修改页面代码时，无需重新构建 Astro，只需独立刷新 JSON Feed 并执行防泄漏检查：

```bash
# 仅重新生成拆分式公开 JSON Feed
python3 scripts/site/site_sync.py --data-only

# 对生成的数据目录执行严格防泄漏扫描
python3 scripts/site/site_sync.py --leak-check site/public/data
```

全站构建与发布前校验：

```bash
python3 scripts/site/site_sync.py
(cd site && SITE_URL=https://dynamicbench.github.io SITE_BASE=/dynbench npm run build)
python3 scripts/site/site_sync.py --leak-check site/dist
```
