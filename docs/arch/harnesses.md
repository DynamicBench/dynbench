# Harness 注入协议与评测方法

DynBench 将**评测控制面**（题目、模型、预算、评分与证据）与**任务执行面**（Agent / Harness 在声明环境中的执行闭环）严格分离。无论基准是纯文本推理、容器代码执行、终端/SWE 任务还是桌面 GUI，外部与内置 Harness 均通过统一协议接入。

---

## 1. 能力声明与前置校验

每个 Harness 在 `src/dynbench/benchmarks/capabilities.py` 的 `HARNESSES` 中声明其支持的输入模态（`text`、`image`、`audio`）与动作能力（`shell`、`gui`、`browser`、`mcp`），并导出至 `configs/capabilities.json`。

- 题型与 catalog 条目通过 `requires` 声明题目所需能力；
- 加载目录时若 Harness 不满足需求即被拒绝，`bench run` 在发出任何付费请求前校验模型模态支持；
- 新增 Harness 时需先在 `HARNESSES` 登记，再运行 `dynbench schema export` 同步 `configs/capabilities.json`。

---

## 2. 注入与执行协议

DynBench 针对不同任务形态提供三种统一接口，由 `dynbench.execution.harness_v2.load_harness_spec()` 自动识别与加载：

### 2.1 注入到任务容器的外部 Agent Bundle（`--harness bundle.json`）

针对 Terminal-Bench、SWE-bench 等要求 Agent 在**任务自有容器环境**内操作的基准，Harness 打包为按 digest 锁定的 Bundle（文件挂载在 `/opt/dynbench-harness/`）：

- `bin/healthcheck`：退出码 `0` 且输出 `{"name": ..., "version": ...}`，负责校验 Agent 正常运行所需的全部依赖（不仅是 CLI 可启动）。
- `bin/run`：读取 `/task/instruction.md` 与 `/opt/dynbench-harness/config.json`，在任务工作目录内执行，仅通过代理环境变量 `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL`（或 `ANTHROPIC_*`）访问模型；可按轮输出 `DYNBENCH_TRACE {json}` 记录轨迹。

每次运行流程：**只读拷入 Bundle → 写入宿主配置 → 健康检查（失败记 `harness_error`、不计分）→ 计时执行 Agent → 断开网络 → 容器外独立判分**。

```bash
dynbench bench run --select terminal-bench-2-0-upstream --limit 2 \
  --config .local/models.toml --models <model_id> \
  --harness examples/harnesses/mini-agent/harness.example.json
```

内置参考 Bundle 位于 `examples/harnesses/mini-agent`（纯标准库 Python）与 `examples/harnesses/codex`（版本锁定于 `codex.lock.json`，可通过 `scripts/harness/build_codex_bundle.py` 构建）。

### 2.2 通用 Stdio / MCP 协议（`dynbench-harness/v2`）

针对混合环境（`composed` 工具调用 / MCP / `WebHost` 与桌面环境），`ExternalHarnessSpec` + `run_external_episode()` 提供标准 NDJSON stdio 桥接：

- **Host → Harness**：`{"op": "init", "schema": "dynbench-harness/v2", "benchmark_id", "task_id", "prompt", "tools", "max_turns"}`
- **Harness → Host**：`{"op": "call", "name": "...", "arguments": {...}}` → Host 调度受控工具并返回 `{"op": "tool_result", "ok": ..., "result"|"error": ...}`
- **Harness → Host**：`{"op": "final", "text": "...", "usage": {...}}`

环境变量严格按 `env_allowlist` 透传，超时强制终止并安全回收全部标准流句柄。

### 2.3 独立容器任务协议（`HarnessSpec`）

适用于自带固定镜像 digest 的独立容器 Agent：读取只读挂载的 `/input/task.json`（绝不含参考答案与评分规则），将输出写入：

```text
/output/result.json       # 必须为 JSON object
/output/trace.jsonl       # 可选，每行一个 JSON object
/output/artifacts/**      # 可选，供独立评分器读取的产物
```

提供 `codex/v1` 与 `claude-code/v1` 稳定标识（`dynbench.execution.codex_harness`、`claude_code_harness`），支持 `stdout-text`、`stdout-json` 与 `file` 结果模式，核心 runner 不耦合任何厂商 SDK。

---

## 3. 六元组协议指纹与轨迹存证

### 3.1 不可变六元组协议指纹（`ProtocolFingerprint`）

`src/dynbench/execution/harness_v2.py` 为每次实验构造不可变六元组身份：

```text
(model_id, harness_id, harness_version, env_profile, reasoning_effort, tool_budget)
```

`TaskKind.base_row()` 自动将其哈希 `protocol_fingerprint_sha256` 写入每条 `run.jsonl` 结果行，防止榜单混算不同 Harness、精简环境档位或推理预算的实验。

### 3.2 ATIF 兼容轨迹信封（`dynbench-trace/v1`）

`TraceEnvelope` 与 `TraceStore` 将完整多轮交互（角色、工具调用、入参哈希、耗时、token、产物哈希与环境终态）持久化到本地 `<state>/traces/<benchmark_id>/`，支持过程级基准的**离线重判**，无需重跑模型。

---

## 4. 多模态输入、连续指标与统计评测方法

### 4.1 原生图文与音频固定

- `composed` 的 `inputs` 原生支持 `images` 与 `audio`（自动识别 `wav` / `mp3` / `flac` / `ogg` / `m4a` 并编码为标准 `input_audio` 块）；
- 对不支持原生音频的协议显式报错而非静默降级；
- 结果行自动记录 `input_audio_sha256` 并纳入 `prompt_sha256`，保证输入字节级可复现。

### 4.2 非二元连续指标

除二元 `passed: bool | None` 外，所有评分器均可输出标准化 `score: float` 与 `metric_kind`（`binary` | `rubric` | `pairwise` | `speedup` | `efficiency` | `partial_reward` | `continuous`），由 `selection/stats.py` 自动聚合均值、中位数、分位数与配对 Bootstrap 置信区间。

### 4.3 内置统计学与防污染工具

`dynbench sota stats` 与 `dynbench sota compare` 内置 5 项零第三方依赖统计方法：

1. **能力上限与稳定性**：同步输出无偏组合估计 `pass@k` 与连续通过可靠性 `pass^k = (c/n)^k`；
2. **配对显著性检验**：对共享 `(benchmark_id, task_id, attempt)` 的双模型输出精确双尾 **McNemar p-value** 与固定种子 **配对 Bootstrap 95% CI**；
3. **成本-精度帕累托前沿**：自动标记非支配模型（`pareto_optimal`）；
4. **防污染时间切片**：按 `--cutoff YYYY-MM-DD` 切分 `pre_cutoff` / `post_cutoff` 成绩与 95% Wilson 区间；
5. **裁判偏置审计**：统计 `judge_unparsed_rate`、`position_consistency_rate` 与 `position_bias_detected`。

---

## 5. 安全隔离与可选模型网关

- **默认离线沙箱**：`--network none`、只读根文件系统、临时 `/tmp`、CPU/内存/PID/超时上限、丢弃 Linux capabilities、`no-new-privileges` 与只读输入挂载。
- **跨平台 Docker Context**：Windows / macOS 主机通过固定 `docker_context` 与 `DockerContextBackend` 接入，支持 `transfer: "copy"` 与 `scripts/host/probe_docker_contexts.py` 探测。
- **可选域名白名单代理与内部网关**：
  - `network: model-api-only` 配合 `scripts/host/setup_allowlist_proxy.sh`（允许域名通过环境变量 `DYNBENCH_ALLOWED_DOMAINS` 配置）；
  - `network: gateway-only` 支持将任务容器接入无外网出口的 `--internal` 网络，并搭配可选的开源网关 [magpie](https://github.com/yetone/magpie)（镜像版本固定在 `configs/gateways/magpie.json`，每次运行签发一次性临时 key 并在结束后自动撤销，真实 provider 凭证永不进入任务容器；示例配置见 `configs/examples/gateway.magpie.example.json`）。
