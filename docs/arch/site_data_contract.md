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
| 基准轻量索引 | `benchmarks-index.{zh,en}.json` | `/api/benchmarks/index?lang=zh\|en` | `dynbench-benchmarks-index/v1` | 全部已接入与追踪中基准的摘要字段（每条 `< 1 KB`），支撑千级基准的即时检索、多维筛选与分页；每条带生命周期位掩码 `lc`、最佳覆盖通过率 `best_rate`（`{model, rate, passed, n} \| null`），非零时带 `sf: [未解决, 已毕业]`；顶层 `lifecycle_labels` 按语言给出阶段名 |
| SOTA-Fail 题库 | `sota-fail/index.json` | `/api/sota-fail/index` | `dynbench-sota-fail-showcase/v1` | 全站独立 SOTA-Fail 题库 Feed：冻结双门面板元数据、状态计数（`active` / `candidate_verified` / `graduated` / `disputed`）、分面聚合（`facets`）、Top-3 焦点基准（`spotlight`）与逐题 L0 指针 + 经审计双语诊断 + 模型胜负矩阵（`tasks`，严格受 `PUBLIC_SHOWCASE_KEYS` 白名单约束） |
| 生命周期流水线 | `pipeline.json`（不分语言） | `/api/pipeline` | `dynbench-pipeline/v1` | 六阶段家族数 / 条目数 / 题数、四分类问题/解决汇总（`outcome_taxonomy`）、按分级与领域的分布、演化统计（KM 生存曲线、首解模型、最近毕业、`pending_candidates` 待审候选计数）与勘误 / 加速台账摘要，始终 `≤ 20 KB` |
| 单基准详情核心 | `benchmarks/<id>.json` | `/api/benchmarks/<id>` | `dynbench-benchmark-detail/v3` | 极简任务优先核心载荷（`≤ 12 KB`，无合成轨迹与全局台账冗余）：Hero 状态胶囊 `status_pill`、精简 `identity`、四指标 `kpis`、最多 6 道真实 `featured_tasks` 与 `featured_total`、诚实空态说明 `empty_reason`、单行 `cli_run` / `console_cmd`、`has_protocol` / `has_engineering` 标记、`outcome_taxonomy` 与 `provenance` |
| 单基准协议分片 | `benchmarks/<id>.protocol.json` | `/api/benchmarks/<id>/protocol` | `dynbench-benchmark-protocol/v1` | 懒加载协议分片：完整 `protocol` 数组（含 G1 结构骨架与 G3 门禁模板）、完整 `cli`（`pull` / `run` / `certify` / `harness`）与 `selection` |
| 单基准工程分片 | `benchmarks/<id>.engineering.json` | `/api/benchmarks/<id>/engineering` | `dynbench-benchmark-engineering/v1` | 懒加载工程分片：仅限本基准的 `errata` 与 `acceleration`（绝不重复铺陈全局优化记录，仅带 `global_accel_count`）、`lifecycle`、`entries`、`workers`、`screening`（含 `per_model`）与 `evolution`（`km` / `tasks_file` / `summary`） |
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

### 2.2 单基准详情 v3、懒加载分片与 SOTA-Fail 题库契约

WebUI v6 采用任务优先的分层载荷模型，将单基准详情拆分为极简核心（`dynbench-benchmark-detail/v3`）与两份按标签页懒加载的分片，并新增独立的 `sota-fail/index.json`（`dynbench-sota-fail-showcase/v1`）：

1. **三层内容披露边界（L0 / L1 / L2）**：
   - **L0（默认上线，静态站点允许全部许可）**：仅含 `canonical_key`、`task_id`、`revision_short`、状态、`area`、`failure_mode`、维护者策展的零泄漏双语失败诊断（`results/sota/showcase/<catalog_id>.jsonl`）、脱敏模型胜负矩阵（`models`）、审计时间戳、`errata_id`、上游链接与本地复现命令（`dynbench data pull --select <cid> && dynbench console --task <canonical_key>`），不含任何第三方原始题面或标准答案。
   - **L1（可选，默认关闭）**：`excerpt: null`、`license.preview: false`，不自动抽取第三方题目文本。
   - **L2（仅限本机 `dynbench console`）**：通过 `GET /api/benchmarks/<id>/task/<task_id>` 在 `127.0.0.1` 实时读取用户本地拉取的完整题面、媒体、参考答案与原始模型回复，绝不写入 Git 或静态构建产物。
2. **严格白名单与参考答案子串防泄漏门禁（Reference-Substring Leak Guard）**：
   - 公开 SOTA-Fail 题目行严格受 `feeds.PUBLIC_SHOWCASE_KEYS`（16 键）与 `feeds.PUBLIC_SOTA_TASK_KEYS` 约束，并通过 `ledgers.check_payload_keys()` 与 `core.privacy.scan_text_for_leaks()` 双重校验。
   - `dynbench sota publish-site` 在合并 `results/sota/showcase/<catalog_id>.jsonl` 时，若本机存在 `data/benchmarks/<catalog_id>/tasks.jsonl`（或 `benchmarks/<catalog_id>/tasks.jsonl`），以零模型调用只读方式抽取规范化后的参考答案 / 标准解 / 细则 / 测试断言字符串，一旦任一 `≥ 12` 字符的规范化参考子串出现在 `diagnosis.zh` 或 `diagnosis.en` 中，立即拒绝发布。
3. **核心与懒加载字段划分**：
   - **核心 `benchmarks/<id>.json`（`v3`）**：`status_pill`、`identity`（精简 `note` / `upstream` / `license` / `blocker`）、`kpis`（`tasks` / `tested` / `best` / `sota` / `errata`）、`featured_tasks`（最多 6 条，按 `active → graduated → disputed` 排序）、`featured_total`、`empty_reason`（`active == 0` 时的诚实单行原因，如截断排除计数）、`cli_run`、`console_cmd`、`has_protocol`、`has_engineering`、`outcome_taxonomy`、`provenance`。彻底移除合成轨迹（`synthetic_traces`）、逐基准六层 `recipe` 与重复的 `global_acceleration`。
   - **协议分片 `benchmarks/<id>.protocol.json`**：完整 `protocol` 数组、`cli`（`pull` / `run` / `certify` / `harness`）与 `selection`。
   - **工程分片 `benchmarks/<id>.engineering.json`**：仅本基准的 `errata` / `acceleration`、`global_accel_count`、`lifecycle`、`entries`、`workers`、`screening`（含 `per_model`）与 `evolution`（`km` / `tasks_file` / `summary`）。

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
