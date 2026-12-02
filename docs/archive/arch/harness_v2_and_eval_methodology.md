# 通用任务定义、Harness Protocol v2 与评测方法规范

本文档定义 DynBench 面向 298+ 跨模态/跨环境基准的下一代通用接口与评测方法标准。

## 1. 多模态与非二元任务定义扩展

### 1.1 原生音频与图像内容固定（`composed`）
- `composed` 的 `inputs` 除 `images` 外，原生支持 `audio` 字段（资产名或 `payload.<field>` 列表），由 `compose/assets.py` 自动识别 `wav` / `mp3` / `flac` / `ogg` / `m4a` 并按 `input_audio` 标准结构编码；
- `adapters/models/api.py` 的 `content_for()` 原生透传 `openai_compatible` 与 `openai_responses` 的 `input_audio` 块，并对暂不支持原生音频的协议（如 `anthropic_messages`）显式抛出 `ValueError`；
- 每条运行结果行自动记录 `input_audio_sha256` 并将其纳入 `prompt_sha256`，保证输入字节级可复现。

### 1.2 非二元连续指标一等公民化
除二元 `passed: bool | None` 外，所有评分器（`rubric-judge`、`pairwise-judge`、`env-state`、`script` 等）均可输出标准化：
- `score: float`（如 0–1 rubric 得分、加速比、动作效率、部分奖励分）；
- `metric_kind: str`（`binary` | `rubric` | `pairwise` | `speedup` | `efficiency` | `partial_reward` | `continuous`）。

`selection/stats.py` 自动对连续指标聚合 `mean_score`、`median_score`、`p25_score`、`p75_score`，并在 `compare` 中输出连续分差的配对 Bootstrap 95% 置信区间。

## 2. 六元组实验指纹与 Harness Protocol v2

### 2.1 六元组协议指纹（`ProtocolFingerprint`）
`src/dynbench/execution/harness_v2.py` 定义了不可变的六元组身份：

```text
(model_id, harness_id, harness_version, env_profile, reasoning_effort, tool_budget)
```

`TaskKind.base_row()` 自动将其规范化哈希 `protocol_fingerprint_sha256` 写入每一条 journal 行，彻底避免榜单混算不同 harness、精简环境档位或推理预算的实验结果。

### 2.2 外部 Harness 通用注入协议（`dynbench-harness/v2`）
针对非容器或混合环境（`composed` tools / MCP / `WebHost` 与 `desktop`），`ExternalHarnessSpec` + `run_external_episode()` 提供标准 NDJSON stdio 桥接：
- **Host → Harness**：`{"op": "init", "schema": "dynbench-harness/v2", "benchmark_id", "task_id", "prompt", "tools", "max_turns"}`
- **Harness → Host**：`{"op": "call", "name": "...", "arguments": {...}}` → Host 调度受控工具/MCP/浏览器并返回 `{"op": "tool_result", "ok": ..., "result"|"error": ...}`
- **Harness → Host**：`{"op": "final", "text": "...", "usage": {...}}`
- 凭证严格按 `env_allowlist` 透传，超时强制终止并安全回收全部标准流句柄。

### 2.3 ATIF 兼容轨迹信封（`dynbench-trace/v1`）
`TraceEnvelope` 与 `TraceStore` 将完整多轮交互（每步角色、工具调用、入参哈希、耗时、token、产物哈希与最终环境状态）标准化持久化到 `<state>/traces/<benchmark_id>/`，支持 `OSWorld-Pro`、`AgentDoG`、`ProcessBench` 等过程级基准的**离线重判**，无需重跑模型。

## 3. 统计学与防污染评测方法

`src/dynbench/selection/stats.py`（通过 `dynbench sota stats` 与 `dynbench sota compare` 调用）内置 5 项标准统计方法（零第三方科学计算依赖）：
1. **能力上限 vs 稳定性**：同时报告无偏组合估计 `pass@k` 与连续通过可靠性 `pass^k = (c/n)^k`。
2. **配对显著性检验**：对共享 `(benchmark_id, task_id, attempt)` 的两模型输出精确双尾 **McNemar p-value** 与固定种子 **配对 Bootstrap 95% CI**。
3. **成本-精度帕累托前沿**：按 `mean_tokens` 与 `pass_rate` 自动标记非支配模型（`pareto_optimal`）。
4. **防污染时间切片**：按 `--cutoff YYYY-MM-DD` 与任务/基准 `release_date` 切分 `pre_cutoff` / `post_cutoff` 成绩及各自 Wilson 95% 区间。
5. **裁判偏置审计**：统计 `judge_unparsed_rate`、`position_consistency_rate` 与 `position_bias_detected` 数量。
