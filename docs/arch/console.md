# 本地控制台

`dynbench console` 在本机起一个只读的网页控制台，把开发进度、benchmark 接入状态、分发出去的接入 worker 和评测运行放在一页里，每 5 秒刷新。
站点上的「控制台」页面（`/DynBench/console/`）是同一个页面：发布的站点没有接口，只显示构建时的快照；由 `dynbench console` 提供时自动切到实时数据。

## 运行

```bash
dynbench console                                  # http://localhost:4330/DynBench/console/
dynbench console --state-dir .local --port 4330   # 指定状态目录和端口
dynbench console --no-build                       # 不重新构建站点，直接用 site/dist
```

- 在仓库 checkout 里运行（需要 `site/`）。站点没构建或比源文件旧时，先跑 `npm ci`（没装依赖时）和 `npm run build`；没有 npm 时只提供 JSON 接口。
- 默认只绑定本机回环地址。接口不鉴权，`--host` 设成对外的地址会把它暴露给整个网络，命令会给出警告。
- 只读：不写仓库，也不写状态目录；除 GET/HEAD 外的请求一律 405。
- 返回的所有文本都去掉了密钥（`sk-…`、`Bearer …`、`hf_…`、`ghp_…`、`*_API_KEY=…` 等）和 `DYNBENCH_PRIVATE_NAMES` 里的名字。

## 页面

| 分区 | 内容 | 快照模式 |
|---|---|---|
| 总览 | KPI 卡片、接入漏斗（已发现 → 仅论文 → 已发布数据 → 接入中 → 已接入 → 认证通过，点击跳到对应阶段）、验证等级与测试覆盖、正在进行的 worker 和评测、最近动态（提交、certify、worker 状态变化、运行） | KPI、漏斗、certify 动态 |
| Benchmark | 按生命周期阶段或可分发状态排的看板，点卡片看详情（条目、certify 状态、接入 worker）；benchmark × 模型通过矩阵（来源可选覆盖汇总或运行日志） | 看板、覆盖汇总矩阵 |
| 分发 | 批次汇总条（各状态数量、会话、续接、工具调用、用时）和当前批次的 worker 看板（排队中 / 运行中 / 认证中 / 完成 / 失败 / 受阻），卡片显示 benchmark、agent、模型、用时、轮次、工具调用、最后一条消息和 certify 结果；点开看实时日志、交回报告和 worker 笔记。下面是分发队列和历史轮次 | 只有分发队列 |
| 评测运行 | 每次运行的进度、通过 / 失败 / 未评分、缓存命中，展开看每个 benchmark × 模型 | 不显示 |
| 开发计划 | [已验证功能状态](../roadmap/implementation_status.md)的进度与勾选清单 | 显示 |

状态都同时用文字标出，不只靠颜色；浅色、深色主题和中英文都支持（计划条目和仓库说明保持中文原文）。

## 接口

都是 GET，返回 JSON，按请求现算，缓存约 2 秒。

| 路径 | 内容 |
|---|---|
| `/api/overview` | 计数、漏斗、仓库 HEAD / 分支 / 最近 20 个提交、最近动态 |
| `/api/benchmarks?lang=zh\|en` | 和站点状态页同一套规则（`dynbench.benchmarks.board`）算出的 certify 状态、等级、覆盖、生命周期、可分发状态（`dispatch_of`，同 `bench queue`），每个 benchmark 的接入 worker，以及运行日志里的 benchmark × 模型矩阵 |
| `/api/dispatch` | 批次和 worker；没有 `wave.json` 的旧目录（`round-1` …）作为历史轮次，带 `summary.md` 和交回报告列表 |
| `/api/dispatch/<wave>/<worker>/log?tail=200` | worker 日志的最后 N 行，codex 事件整理成一行一条，已去密钥 |
| `/api/dispatch/<wave>/<name>/report` | worker 的 `report.md`（或 `last_message.md`），旧轮次里的 `<name>.md` |
| `/api/dispatch/<wave>/<worker>/notes` | worker 的 `worker-notes.md`（调度器从 worktree 复制过来），已去密钥 |
| `/api/runs` | `<state>/service-runs/*/`（`dynbench serve` 的 `start_run` 写的 journal、request、report）和 `<state>/journals/*.jsonl` |
| `/api/plan` | 计划阶段与条目、勾选清单计数 |

运行的状态：有 `report.json` 为完成；没有时，两分钟内 journal 或日志有写入（或目录里 `pid` 文件的进程还活着）为运行中；日志里有 Traceback 为失败；否则为「已停止写入」。`passed: null` 记为未评分，不算失败。

## 分发状态约定

调度器写这些文件，控制台只读。缺字段或未知状态都能显示。

`<state>/dispatch/<wave>/wave.json`：

```json
{"schema": "dynbench-dispatch-wave/v1", "wave": "wave-6", "created_at": "2026-11-29T16:11:14Z",
 "agent": "codex", "agent_version": "0.172.0", "model": "<worker-model>", "concurrency": 3,
 "base": "dev@<sha>", "workers": ["aa-lcr"], "kind_workers": ["browsing"]}
```

`<state>/dispatch/<wave>/<id>/status.json`：

```json
{"schema": "dynbench-dispatch-worker/v1", "wave": "wave-6", "id": "aa-lcr",
 "kind": "benchmark | shared-kind | research", "benchmark": "aa-lcr", "final_id": "aa-lcr-upstream",
 "branch": "onboard/aa-lcr-w6", "worktree": "<path>", "agent": "codex", "model": "<worker-model>",
 "state": "queued | running | certifying | done | failed | blocked",
 "started_at": "ISO or null", "updated_at": "ISO", "finished_at": "ISO or null", "exit_code": null,
 "turns": 0, "tool_calls": 0, "commits": [{"sha": "…", "subject": "…"}],
 "certify": {"result": "pass | pass-with-skips | fail | null", "at": null, "record": null},
 "gate": {"result": "ok | fail | null"}, "requests": {"model": null},
 "summary": "last agent message (<= 2000 chars)", "blocked_on": null, "log": "codex.jsonl", "report": "report.md",
 "continues": 0, "errors": ["last error messages"], "pid": 12345, "thread": "<codex thread id>"}
```

同目录还有 `brief.json`、`prompt.md`、`codex.jsonl`（`codex exec --json` 的事件，一行一个）、`last_message.md`、`report.md`、`worker-notes.md`。

- `continues`：调度器在新的 Codex 会话里续接 worker 的次数（共 `continues + 1` 个会话），卡片上显示为「续接」；批次汇总里合计会话、续接、轮次、工具调用、提交和累计用时。
- `errors`：最近几条错误，抽屉里列出；`pid` 用来判断进程是否还在（运行中但进程不在时标出）。
- `worker-notes.md` 在抽屉的「笔记」页显示，打开时每 10 秒刷新。

分发脚本（`scripts/dispatch/codex_wave.py`，见 [onboarding_sop.md](onboarding_sop.md)「Automated waves」）还会写：
`continues`（续接的新会话数）、`errors`（最近的 Codex 错误）、`pid`；收回（`harvest --apply`）后写
`harvested: {"at", "action", "log"}`。worker 的 `.local/worker-notes.md` 每次续接前复制为同目录的 `worker-notes.md`；
波次目录下 `harvest.md` / `harvest.json` 记录收回结果和所有「需要帮助」。

- 有 `harvested` 的 worker 卡片显示「已收回」和处理方式；`harvest.json`（`{at, applied, rows: [{id, state, action, log, help_needed}]}`）
  在分发页的「收回结果」里显示，需要帮助的事项单独列在最上面；`harvest.md` 由「完整收回报告」打开
  （`/api/dispatch/<wave>/harvest/report`）。

- `wave.json` 里列出但还没有目录的 worker 显示为排队中。
- `turns`、`tool_calls` 或 `summary` 缺失时从 `codex.jsonl` 统计（`turn.started`、完成的 `command_execution` / `file_change` / `mcp_tool_call`、最后一条 `agent_message`）。
- 运行中或认证中、但 `updated_at` 超过 10 分钟没变的 worker 标为「超过 10 分钟没有更新」。

## 代码

- `src/dynbench/service/console.py`：聚合、去密钥、HTTP 服务（标准库）。
- `src/dynbench/benchmarks/board.py`：certify 状态、等级、覆盖、生命周期、漏斗和计划解析，`scripts/site/site_sync.py` 也用它生成 `public.json`，两边结论一致。
- `site/src/webui/console/`：React 页面；`snapshot.ts` 从 `public.json` 生成快照，`live.ts` 检测并轮询接口。
- 测试：`tests/test_console.py`。
