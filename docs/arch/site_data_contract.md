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
| 清单索引 | `manifest.json` | `/api/manifest` | `dynbench-site-manifest/v1` | 服务发现、核心计数、各 Feed 内容哈希（`?v=<sha256>`）与 `benchmarks_version`，始终 `< 2 KB` |
| 首页概览 | `overview.{zh,en}.json` | `/api/site/overview?lang=zh\|en` | `dynbench-site-overview/v1` | 首页 KPI、接入漏斗、公开赛道、架构目标、流程图数据与近期动态 |
| 基准轻量索引 | `benchmarks-index.{zh,en}.json` | `/api/benchmarks/index?lang=zh\|en` | `dynbench-benchmarks-index/v1` | 全部已接入与追踪中基准的摘要字段（每条 `< 1 KB`），支撑千级基准的即时检索、多维筛选与分页 |
| 单基准详情 | `benchmarks/<id>.json` | `/api/benchmarks/<id>` | `dynbench-benchmark-detail/v1` | 完整目录条目、认证记录、已测模型、六层配置配方与中英说明，仅在用户展开行或打开详情抽屉时按需懒加载 |
| 通过率矩阵 | `matrix.json` | `/api/matrix` | `dynbench-matrix/v1` | 稀疏 `benchmark × model` 通过率统计（静态来自覆盖汇总；实时控制台额外合并本地日志） |
| 排行榜数据 | `leaderboard.{zh,en}.json` | `/api/leaderboard?lang=zh\|en` | `dynbench-leaderboard/v1` | 已发布赛道快照、冻结面板规格、目标题量与候选线索 |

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
