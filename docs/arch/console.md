# 本地实时控制台（`dynbench console`）

`dynbench console` 在本机回环地址启动一个零外部依赖的只读 WebUI 控制台，将基准接入漏斗、认证状态、本地评测运行日志与并行接入任务汇总在同一界面，并支持每 5 秒自动增量刷新。

线上文档站的「控制台」页面（`/console/`）复用同一套前端代码：静态部署时展示构建期快照，由 `dynbench console` 托管时自动切换至实时 JSON 接口。

## 1. 启动方式

```bash
dynbench console                                  # 默认启动于 http://localhost:4330/DynBench/console/
dynbench console --state-dir .local --port 4330   # 指定本地状态目录与监听端口
dynbench console --no-build                       # 跳过站点重建，直接托管已有的 site/dist
```

安全与运行约束：

- **默认仅绑定回环地址**：接口不设鉴权，默认仅监听 `localhost`；若通过 `--host` 暴露到外部网卡，命令行会给出明确安全警告；
- **严格只读**：绝不修改仓库文件或状态目录，除 `GET` / `HEAD` 外的全部 HTTP 方法均返回 `405`；
- **强制实时脱敏**：全部日志、报告与接口响应在输出前都会自动抹除 API Key（`sk-*`、`Bearer *`、`hf_*`、`ghp_*`、`*_API_KEY=*` 等）以及 `DYNBENCH_PRIVATE_NAMES` 中声明的私密名称。

## 2. 页面视图

| 视图分区 | 实时模式内容 | 静态快照模式 |
| --- | --- | --- |
| **总览** | 核心 KPI、接入生命周期漏斗（点击直接跳转）、认证等级与覆盖分布、活跃任务与近期动态 | KPI、漏斗与认证动态 |
| **基准矩阵** | 按阶段或分发状态分组的看板，点击卡片懒加载单基准详情；`benchmark × model` 通过率矩阵 | 看板与覆盖汇总矩阵 |
| **并行任务** | 并行接入批次汇总与单任务卡片（排队 / 运行 / 认证 / 完成 / 失败 / 受阻），支持查看实时脱敏日志尾部、交回报告与工作笔记 | 仅展示可分发队列 |
| **评测运行** | 本地每次运行的进度、通过 / 失败 / 未评分与缓存命中计数，支持按 `benchmark × model` 展开 | 不展示本地运行记录 |

页面支持浅色 / 深色主题与中英双语切换，所有状态均同时使用清晰文字与图标标识。

## 3. 只读 JSON 接口

全部接口均为 `GET` 请求，返回带 `ETag` 头的 JSON（支持 `If-None-Match` 返回 `304 Not Modified`），内部短周期缓存约 2 秒：

| 路径 | 返回内容 |
| --- | --- |
| `/api/manifest` | 同构站点清单（`dynbench-site-manifest/v1`，`mode: "live"`） |
| `/api/site/overview?lang=zh\|en` | 首页与总览聚合指标、漏斗与近期仓库提交 |
| `/api/benchmarks/index?lang=zh\|en` | 轻量基准索引（规则与 `site_sync.py` 共享自 `dynbench.benchmarks.board`） |
| `/api/benchmarks/<id>` | 单个基准的完整条目、认证记录、已测模型与活跃任务状态 |
| `/api/matrix` | `benchmark × model` 通过矩阵（覆盖汇总 + 本地实时日志） |
| `/api/leaderboard?lang=zh\|en` | 动态榜单状态与候选摘要 |
| `/api/dispatch` | 本地并行接入批次与各任务运行状态 |
| `/api/dispatch/<batch>/<worker>/log?tail=200` | 最近 N 行脱敏后的执行事件日志 |
| `/api/dispatch/<batch>/<name>/report` | 脱敏后的交回报告或汇总 Markdown |
| `/api/runs` | `<state>/service-runs/*/` 与 `<state>/journals/*.jsonl` 评测运行聚合 |

运行状态判定规则：目录存在 `report.json` 记为 `finished`；近期有日志写入或关联进程存活记为 `running`；日志包含未捕获异常堆栈记为 `failed`；其余记为 `stopped`。结果行中的 `passed: null` 始终统计为「未评分（`unscored`）」，绝不计入模型失败。

## 4. 状态目录约定与核心源码

并行调度器将批次状态写入 `<state>/dispatch/<batch>/batch.json`（或 `wave.json`）与 `<state>/dispatch/<batch>/<id>/status.json`，控制台仅以只读方式解析。若状态目录不存在，所有列表返回空数组而非报错。

- 核心服务：`src/dynbench/service/console.py`
- 共享状态与 Feed 规则：`src/dynbench/benchmarks/board.py`、`src/dynbench/benchmarks/feeds.py`
- 前端页面：`site/src/webui/console/`
- 单元测试：`tests/test_console.py`
