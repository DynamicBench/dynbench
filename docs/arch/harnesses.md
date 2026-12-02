# Harness 注入协议与评测方法

DynBench 将**评测控制面**（题目、模型、预算、评分与证据）与**任务执行面**（Agent / Harness 在声明环境中的执行循环）彻底分离。无论是内置循环还是第三方 Coding Agent，都通过统一协议热插拔接入，并记录完整的协议指纹与可重判轨迹。

## 1. 能力声明与前置校验

每个 Harness 在 `src/dynbench/benchmarks/capabilities.py` 的 `HARNESSES` 中声明其支持的模型模态（`text`、`image`、`audio`）与动作能力（`shell`、`gui`、`browser`、`mcp`），并导出至 `configs/capabilities.json`：

- 题型与基准条目通过 `requires` 声明所需能力；
- 目录加载阶段即阻断能力不匹配的 Harness 组合，`bench run` 在发起任何付费请求前校验目标模型模态；
- 新增 Harness 后运行 `dynbench schema export` 同步更新 `configs/capabilities.json`。

## 2. 统一注入协议

`dynbench.execution.harness_v2.load_harness_spec()` 自动识别并加载以下标准协议：

### 2.1 容器内注入协议（`dynbench-injected-harness/v1`）

面向 Terminal-Bench、Harbor、SWE-bench 等要求 Agent 在**任务自有容器环境**内运行的基准。Harness 打包为按 digest 锁定的只读镜像 Bundle，挂载到 `/opt/dynbench-harness/`：

- `bin/healthcheck`：退出码 `0` 且输出 JSON `{"name": "...", "version": "..."}`，负责验证 Agent 所需的全部运行依赖；
- `bin/run`：读取 `/task/instruction.md` 与 `/opt/dynbench-harness/config.json`，在任务工作目录执行并可按轮打印 `DYNBENCH_TRACE {json}` 记录轨迹。

**多协议凭据映射（`api_protocol`）**：`src/dynbench/execution/injection.py` 支持四种声明式协议映射，宿主按变量名透传临时网关或模型凭据（绝不出现在命令行参数、结果行或日志中）：

| `api_protocol` | 注入容器的环境变量 |
| --- | --- |
| `openai` | `OPENAI_BASE_URL`、`OPENAI_API_KEY`、`OPENAI_MODEL` |
| `anthropic` | `ANTHROPIC_BASE_URL`、`ANTHROPIC_API_KEY`、`ANTHROPIC_MODEL` |
| `gemini` | `GEMINI_BASE_URL`、`GEMINI_API_KEY`、`GEMINI_MODEL` |
| `dual` | 同时注入 `OPENAI_*`、`ANTHROPIC_*` 与通用 `DYNBENCH_MODEL_*` 变量 |

单次注入执行流程：**只读拷入 Bundle → 写入宿主配置 → 健康检查（失败记为 `harness_error`、不计入模型失败）→ 开始计时并运行 Agent → 断开网络 → 容器外独立评分**。

```bash
dynbench bench run --select terminal-bench-2-0-upstream --limit 2 \
  --config .local/models.toml --models <model_id> \
  --harness examples/harnesses/mini-agent/harness.example.json \
  --journal .local/agent.jsonl
```

### 2.2 通用 Stdio NDJSON 协议（`dynbench-harness/v2`）

面向 `composed` 工具调用、MCP、受控网页访问及外部进程型 Agent，`ExternalHarnessSpec` + `run_external_episode()` 提供跨语言的标准 stdio NDJSON 双向通信协议：

- **Host → Harness**：`{"op": "init", "schema": "dynbench-harness/v2", "benchmark_id", "task_id", "prompt", "tools", "max_turns"}`
- **Harness → Host**：`{"op": "call", "name": "...", "arguments": {...}}` → Host 调度受控工具并返回 `{"op": "tool_result", "ok": ..., "result" | "error": ...}`
- **Harness → Host**：`{"op": "final", "text": "...", "usage": {...}}`

环境变量严格按 `env_allowlist` 透传，超时后强制终止子进程并安全回收全部标准流句柄。参考示例见 `examples/harnesses/stdio-v2/`。

### 2.3 主流 Coding Agent 适配器与统一技能同步

仓库在 `examples/harnesses/` 下提供开箱即用的参考适配器，覆盖主流编码智能体：

| 目录 | 适配对象 | 协议类型 |
| --- | --- | --- |
| `examples/harnesses/codex/` | OpenAI Codex CLI | `v1` 容器注入（支持 `scripts/harness/build_codex_bundle.py` 锁定构建） |
| `examples/harnesses/claude-code/` | Anthropic Claude Code | `v1` 容器注入（`api_protocol: anthropic` / `dual`） |
| `examples/harnesses/cursor/` | Cursor Agent CLI | `v1` 容器注入 |
| `examples/harnesses/antigravity/` | Antigravity Agent | `v1` 容器注入（`api_protocol: gemini` / `dual`） |
| `examples/harnesses/mini-agent/` | 零依赖 Python 参考 Agent | `v1` 容器注入 |
| `examples/harnesses/stdio-v2/` | 进程外通用工具循环 Agent | `v2` stdio NDJSON |

**单一真相源的开发者技能同步**：面向贡献与维护工作流的 Agent Skills 统一维护在 `skills/<name>/SKILL.md`（内置 `add-benchmark`、`verify-benchmark`、`sota-fail-screen`），由 `scripts/harness/sync_agent_skills.py` 一键镜像到全部 4 个编码智能体发现目录：

- Claude Code：`.claude/skills/<name>/SKILL.md`
- Codex：`.codex/skills/<name>/SKILL.md` 与 `.agents/skills/<name>/SKILL.md`
- Antigravity：`.agents/skills/<name>/SKILL.md`
- Cursor：`.cursor/skills/<name>/SKILL.md` 与 `.cursor/rules/dynbench.mdc`

```bash
python scripts/harness/sync_agent_skills.py         # 同步所有镜像目录
python scripts/harness/sync_agent_skills.py --check # CI 一致性校验
```

## 3. 六元组协议指纹与 ATIF 轨迹存证

### 3.1 不可变六元组协议指纹（`ProtocolFingerprint`）

每次评测运行都会在 `src/dynbench/execution/harness_v2.py` 中构造不可变六元组：

```text
(model_id, harness_id, harness_version, env_profile, reasoning_effort, tool_budget)
```

其哈希 `protocol_fingerprint_sha256` 自动写入每条 `run.jsonl` 结果行，防止榜单与统计对比误将不同 Harness、环境档位或推理预算的实验结果混算。

### 3.2 ATIF 兼容轨迹信封（`dynbench-trace/v1`）

`TraceEnvelope` 与 `TraceStore` 将多轮交互（角色、工具调用、入参哈希、耗时、token、产物哈希与环境终态）持久化到本地 `<state>/traces/<benchmark_id>/`，支持过程级与裁判类基准的**离线重判**，无需重新调用被测模型。

## 4. 连续指标与内置统计评测方法

除二元通过判定 `passed: bool | None` 外，评分器统一支持标准化连续分值 `score: float` 与 `metric_kind`（`binary` | `rubric` | `pairwise` | `speedup` | `efficiency` | `partial_reward` | `continuous`）。

`dynbench sota stats` 与 `dynbench sota compare` 内置 5 项零第三方依赖统计分析：

1. **能力上限与稳定性**：同步报告无偏组合估计 `pass@k` 与连续通过可靠性 `pass^k = (c/n)^k`；
2. **配对显著性检验**：在共享 `(benchmark_id, task_id, attempt)` 上计算精确双尾 **McNemar p-value** 与固定种子 **配对 Bootstrap 95% 置信区间**；
3. **成本-精度帕累托前沿**：自动标记非支配模型（`pareto_optimal`）；
4. **知识截止时间切片**：按 `--cutoff YYYY-MM-DD` 拆分 `pre_cutoff` / `post_cutoff` 成绩与 95% Wilson 区间；
5. **裁判偏置审计**：统计 `judge_unparsed_rate`、`position_consistency_rate` 与 `position_bias_detected`。

## 5. 安全隔离与可选模型网关

- **默认离线沙箱**：`--network none`、只读根文件系统、临时 `/tmp`、CPU / 内存 / PID / 超时限制、丢弃 Linux capabilities 与 `no-new-privileges`；
- **跨平台 Docker Context**：通过固定 `docker_context` 与 `DockerContextBackend` 支持远程或桌面容器上下文；
- **受控模型访问**：支持域名白名单代理（`network: model-api-only`）以及无外网出口的 `--internal` 网关网络（`network: gateway-only`），可搭配可选网关（如 [magpie](https://github.com/yetone/magpie)）为每次运行签发一次性临时 key 并在结束后自动撤销，真实 provider 凭据永不进入任务容器。
