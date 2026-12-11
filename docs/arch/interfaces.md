# 六层注入接口与扩展规范

DynBench 将前沿模型与智能体评测解耦为**六个正交、可插拔的标准注入层**（定义于 `src/dynbench/core/layer_contracts.py`），使纯文本推理、代码与算子沙箱、多步工具与外部 Agent Harness、内网 Sidecar 服务以及桌面虚拟机共享同一套 CLI 与 Python 扩展契约。

## 1. 六层注入架构与核心契约

| 层级 | 核心契约（`layer_contracts.py`） | 职责与边界 | 关联文档 |
| --- | --- | --- | --- |
| **01 数据层** | `DataRecipe`、`DataProvider` | 不可变版本切片、按需非侵入下载（`script` / `asset` / `hf-dataset`）、许可合规与答案隔离（`payload` / `reference`） | [声明式组合题型](composable_tasks.md) · [按需数据管理](../../data/benchmarks/README.md) |
| **02 模型层** | `ModelAdapter`、`ModelResponse` | 统一多协议调用（OpenAI Chat / Responses、Anthropic、Gemini）、本地缓存复放、共享限速、禁用静默回退与凭据隔离 | [快速开始](../../QUICKSTART.md) |
| **03 Harness 层** | `HarnessAdapter`、`HarnessBudget` | 将控制面与执行面分离，支持原生单轮/工具循环、容器注入 `v1` 与 stdio NDJSON `v2` 外部 Agent 热插拔 | [Harness 注入协议](harnesses.md) |
| **04 容器底座层** | `ContainerBaseSpec`、`ContainerRuntime` | 静态、只读、跨题复用的执行镜像与系统组件，强制 digest 锁定、`--network none`、只读根文件系统、资源限额与 `ContainerPool` 热容器池 | [受限网络与隔离](../platform/network.md) |
| **05 任务环境层** | `TaskEnvironment`、`EnvironmentState` | 按题动态实例化的可写世界：单题代码库、工具状态机（`env.py`）、内网 Sidecar 服务与桌面临时 Overlay，单轮结束即销毁 | [统一桌面平台](../platform/desktop_platform.md) · [轻量环境档位](lite_environments.md) |
| **06 评分器层** | `GraderAdapter`、`GradeResult` | 确定性规则、隔离脚本/单测、算子加速比、独立多裁判与官方对齐；硬不变量：**基础设施异常记为未评分（`passed: null`），绝不误判为模型答错** | [基准接入 SOP](onboarding_sop.md) · [三阶段验收 SOP](verification_sop.md) |

> **容器底座（04）与任务环境（05）的分界**：`04 容器底座`是静态只读、跨题复用的运行环境；`05 任务环境`是动态可写、按题挂载并随运行结束销毁的状态上下文。纯代码与脚本判分任务仅需 `04`，无需启动 `05`；而 SWE、Harbor、Sidecar 与桌面任务在 `04` 之上按题叠加 `05`。

`DataRecipe` 和 `GradeResult` 均可通过 `dynbench schema validate` 校验。目录加载时会检查 entry 或 source.json 中的配方。脚本配方使用 `script`，文件配方使用含来源及哈希的 `asset`。Hugging Face 配方指定数据集内的文件路径、版本及文件 SHA-256。版本可以写在 URI 的 `@revision` 中，也可以写在 `revision` 字段中，两处同时声明时必须一致。转换后的任务文件用 `source.json` 的 `tasks_sha256` 单独校验。

评分器返回 `GradeResult` 时，`completed` 对应布尔值 `passed`，其他已定义的评分状态对应 `passed: null`。导出的 JSON Schema 包含这项约束，外部适配器也可离线校验。

单轮题型的 `TaskKind.grade()` 可返回 `GradeResult` 或已有的字典格式。所有题型的最终结果在写入 journal 前都会检查 `passed`。例如，评分器给出 `environment_timeout_error` 却同时返回 `passed=false` 时，该行会记录为 `protocol_error` 和 `passed=null`，其余题继续执行。

续跑按 `(model_config_id, benchmark_id, task_id, attempt, source_revision, resume_fingerprint)` 匹配记录。指纹覆盖任务文件、运行协议、模型与角色配置、harness 和输出预算。调整编译 CPU 配额、临时文件系统大小或 `--keep-answers` 后，已评分的行仍可复用。续跑时开启 `--keep-answers` 只能取回原 journal 已保存的答案文本。更改评分器实现后，按接入 SOP 归档旧 journal 和缓存，使用新路径与新 cache salt 重跑。

DashScope 的音频 Chat Completions 端点可在模型 TOML 中设置 `audio_data_uri = true`。适配器会把本地音频编码为带 MIME 类型的 data URI。默认的 OpenAI 兼容端点沿用裸 Base64。该选项计入模型配置指纹。

## 2. 无状态热容器池（`ContainerPool`）

针对 `script-grader`、`python-code-grader` 及 `LayeredImageSpec` 衍生的无状态离线判分任务，`src/dynbench/execution/pool.py` 中的 `ContainerPool` 实现了 `ContainerRuntime` 协议，在消除逐题 `docker run` 冷启动开销的同时保持严格的逐题隔离：

- **仅接受离线与 digest 锁定底座**：仅允许 `network == "none"` 且按完整 `@sha256:` 锁定的 `ContainerBaseSpec` 镜像进入复用池；
- **独占签出与 `--init` 回收**：每个热容器启用 Docker `--init` 进程回收器，同一时刻至多执行一个任务；
- **完整临时目录擦除**：每次任务前后均清空 `/input`、`/output` 与 `/tmp`（包括隐藏点文件），`/input` 权限严格限定为 `0700`；
- **残余进程零容忍淘汰**：任务退出后遍历 `/proc/<pid>/status` 与 `cmdline`，若发现除 PID 1 与驻留守护进程之外的任何残余进程，立即触发 `docker rm -f -v` 销毁该容器，绝不放回复用池；
- **确定性资源释放**：注册 `atexit` 钩子并在 `close()` 中统一清理全部活跃容器。

## 3. 统一 CLI 命令参考

所有公开子命令均为非交互式并输出结构化 JSON，完整安装与模型配置见 [快速开始](../../QUICKSTART.md)。

### 基准检索、预检与按需拉取

```bash
# 搜索基准并查看角色、模态与宿主机需求
dynbench bench search <keywords>

# 查看可分发的待接入队列与共享题型
dynbench bench queue

# 非交互式宿主机与凭据预检
dynbench setup --non-interactive --select <id> --url <base_url> --key-env API_KEY --judge <judge_model>

# 探测端点可用模型与模态并写出本地配置
dynbench models scan --url <base_url> --key-env API_KEY --write-config .local/models.toml

# 按需拉取数据切片、共享判分镜像与任务镜像
dynbench data status --select <id>
dynbench data pull --select <id>
dynbench env pull --select <id> --limit 2
dynbench env profiles
```

### 校验、对照、运行与认证

```bash
# 离线校验配置契约、资产哈希与参考答案隔离
dynbench bench validate --select <id> --limit 2

# 无模型正负对照检查（验证判分器接受参考解、拒绝错答/空答）
dynbench bench controls --select <id> --limit 2

# 统一运行评测（支持并发、续跑、本地缓存复放与外部 Harness 注入）
dynbench bench run --select <id> --config .local/models.toml --models <model_id> \
  --limit 2 --jobs 4 --resume --cache v1 --journal .local/run.jsonl

# 运行需要裁判或外部 Harness 的基准
dynbench bench run --select <id> --config .local/models.toml --models <model_id> \
  --judge <judge_model> --harness examples/harnesses/mini-agent/harness.example.json \
  --journal .local/agent.jsonl

# 产出标准认证记录
dynbench bench certify <id> --config .local/models.toml --models <model_id> \
  --limit 2 --output configs/benchmarks/certified/<id>.json
```

### SOTA-Fail 筛选、统计与动态状态同步

```bash
# 计算能力-成本帕累托前沿与阶梯筛题计划
dynbench sota pareto --journal .local/pilot.jsonl --target-tasks 1000 --output .local/pareto.json

# 生成廉价层筛题过滤器并传递给下一阶段 --task-filter
dynbench sota cascade --journal .local/s1.jsonl --models <weak_model> --output .local/keep.json

# 冻结多 SOTA 模型面板指纹与预算
dynbench sota panel --journal .local/panel.jsonl --panel <m1> <m2> <m3> \
  --min-attempts 3 --output .local/panel.json

# 筛选全员未通过候选与假阴性独立裁判核验
dynbench sota screen --journal .local/panel.jsonl --frozen-panel .local/panel.json
dynbench sota verify --journal .local/panel.jsonl --frozen-panel .local/panel.json \
  --config .local/models.toml --judge <judge_model> --output .local/verify.json

# 更新分片动态状态机并导出 Hugging Face Parquet 数据集
dynbench sota sync-state --journal .local/panel.jsonl --frozen-panel .local/panel.json \
  --export-hf-dir .local/hf-sota-fail

# 统计分析与双模型配对显著性检验（pass@k / pass^k / McNemar / Bootstrap CI）
dynbench sota stats --journal .local/panel.jsonl --cutoff 2026-01-01
dynbench sota compare --journal .local/panel.jsonl --model-a <m1> --model-b <m2>
```

### 控制台、MCP 与契约工具

```bash
# 启动本机只读实时 WebUI 控制台
dynbench console --state-dir .local --port 4330

# 启动标准 stdio / HTTP MCP 服务供外部 Agent 调用
dynbench serve
dynbench serve --http 8765

# 导出并校验 JSON Schema 与能力词表
dynbench interfaces
dynbench schema list
dynbench schema export
```

## 4. Python API 与扩展注册

公开扩展接口统一从 `dynbench.api` 与 `dynbench.core.layer_contracts` 导入：

| 扩展类别 | 核心接口 |
| --- | --- |
| 六层主契约 | `DataRecipe`、`DataProvider`、`ModelAdapter`、`HarnessAdapter`、`HarnessBudget`、`ContainerBaseSpec`、`ContainerRuntime`、`TaskEnvironment`、`EnvironmentState`、`GraderAdapter`、`GradeResult` |
| 热容器执行 | `ContainerPool`（`dynbench.execution.pool`） |
| 来源观察器 | `SourceObserver`（内置 `hf-dataset`、`git-remote`、`https-file`、`manifest`、`directory`）、`Registry` |
| Agent 与 MCP 工具 | `DirectAgent`、`ToolRegistry`、`MCPToolProvider`、`ToolTransport` |
| 通用任务与资产 | `GenericTask`、`GenericInput`、`Asset`、`TaskSpec` |
| 统计与提交验证 | `SubmissionVerifier`、`SotaDynamicState` |

示例：使用 `MCPToolProvider` 将受控 MCP 工具接入 `DirectAgent`：

```python
from dynbench.api import DirectAgent, MCPToolProvider, ToolRegistry

def build_agent(model_adapter, transport):
    tools = ToolRegistry()
    provider = MCPToolProvider(transport, allowed={"lookup"}, revision="server-v1")
    provider.register(tools)
    return DirectAgent(model_adapter, tools=tools), provider
```

示例：使用 `ContainerPool` 执行无状态离线判分：

```python
from dynbench.core.layer_contracts import ContainerBaseSpec
from dynbench.execution.pool import ContainerPool

spec = ContainerBaseSpec(image="python-code-grader@sha256:<64-hex>", network="none")
with ContainerPool(max_per_image=4) as pool:
    result = pool.exec_task(spec, command=["python3", "/grader/run.py"], files={"task.json": b"{}"})
```

> **公私配置边界**：仓库仅提交公开的基准配置、题型契约与脱敏汇总指标；API Key 仅留在 `.env`，本地运行日志、模型 TOML 与原始回答均位于 `.local/`，站点同步与 CI 强制执行 `--leak-check`。详见[站点数据契约与公私配置边界](site_data_contract.md)。
