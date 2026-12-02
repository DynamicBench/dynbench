# 六层注入接口与扩展规范

DynBench 把一次前沿评测解耦为 **六个标准可插拔注入层**，让纯文本问答、代码与算子沙箱、多步工具与外部 Agent Harness、多容器内网与桌面 VM 共享同一条统一流水线与同一套 CLI / Python 契约。

## 六层注入架构总览

| 层级 | 职责 | 核心适配与扩展点 | 关联文档 |
| --- | --- | --- | --- |
| **01 数据** | 固定版本切片、按需非侵入式下载、答案隔离（`payload` / `reference`） | HTTPS / HF / Git / Archive / Kaggle 资产流、`data_recipe`、`dynbench data pull` | [声明式组合题型](composable_tasks.md) · [按需数据下载](../../data/benchmarks/README.md) |
| **02 模型** | 统一多协议调用、本地缓存复放、速率与预算控制、凭证隔离 | `openai_chat`、`openai_responses`、`anthropic_messages`、`CachingAdapter`、`SharedRateLimiter` | [安装与命令总览](../../README.md) |
| **03 Harness** | 控制面与执行面分离，支持原生循环与外部 Agent 容器/进程热插拔注入 | 原生单轮 / 工具循环、容器与外部 Agent Bundle（`codex`、`claude-code`、`mini-agent`、`byo`）、Stdio/MCP 与 ATIF 轨迹 | [Harness 注入协议与评测方法](harnesses.md) |
| **04 容器底座** | 静态只读底座镜像、必要系统组件（如 `ffmpeg` / Python / CUDA / OS Base）与隔离边界（`--network none`、只读根、资源限额） | `DockerRunner`、`script-grader`、`LayeredImageSpec`（官方底座 + 系统组件覆盖层）、三平台只读 OS Base | [受限网络与隔离构建](../platform/network.md) · [算子优化沙箱](kernel_optimization.md) |
| **05 任务环境** | 按题动态注入的可交互世界：单题代码库/工作区文件、工具状态机（`env.py`）、内网 Sidecar 业务服务与桌面临时 Overlay，用后即毁 | `swe-patch` / Harbor task dir、`interaction.environment`（`env.py`）、`interaction.services`（`--internal`）、`ephemeral overlay` | [统一桌面平台](../platform/desktop_platform.md) · [轻量环境档位](lite_environments.md) |
| **06 评分器** | 确定性规则、沙箱脚本/单测、算子加速比、独立多裁判与官方分数对齐 | `exact` / `regex` / `math` / `script` / `program` / `kernel-opt` / `judge`、`bench controls`、`bench certify` | [接入 SOP](onboarding_sop.md) · [三阶段验收 SOP](verification_sop.md) |

> **容器底座（04）vs 任务环境（05）边界**：`04 容器底座`是**静态、只读、跨题复用**的执行载体与系统依赖（Base + `ffmpeg`/CUDA/工具链 + 安全隔离）；`05 任务环境`是**动态、可写、按题实例化**的文件/代码库/状态机/业务服务/桌面 Overlay（每轮运行结束即销毁）。因此纯代码与算子沙箱只需 `04`、直接跳过 `05`，而 Agent / SWE / Sidecar / Desktop 基准则在 `04` 之上按题叠加 `05`。
>
> **公私配置边界**：仓库内仅存放公开的 benchmark 配方、题型契约与聚合覆盖计数；API Key 仅存于本地 `.env`，运行日志、模型 TOML 与原始回答均留在 `.local/`，站点同步与 CI 会强制执行 `--leak-check`。详见[站点数据契约与公私配置边界](site_data_contract.md)。

## 统一 CLI 入口（推荐主流程）

在项目根目录运行命令。完整安装与模型配置参考 [README](../../README.md) 与 [快速开始](../../QUICKSTART.md)。

```bash
# 1. 搜索与预检目标基准
dynbench bench search <keywords>
dynbench setup --non-interactive --select <id> --url <base_url> --key-env API_KEY

# 2. 按需懒加载数据与所需镜像（仅拉取所选基准，不污染仓库）
dynbench env pull --select <id> --limit 2

# 3. 校验答案隔离与判分对照
dynbench bench validate --select <id> --limit 2
dynbench bench controls --select <id> --limit 2

# 4. 运行评测（支持断点续跑、缓存复放与外部 Harness 注入）
dynbench bench run --select <id> --config .local/models.toml --models <model_id> \
  --journal .local/run.jsonl --resume --cache v1
dynbench bench run --select terminal-bench-2-0-upstream --config .local/models.toml \
  --models <model_id> --harness examples/harnesses/mini-agent/harness.example.json --journal .local/run.jsonl

# 5. 筛选 SOTA-Fail 候选并冻结面板
dynbench sota panel --journal .local/run.jsonl --panel <m1,m2> --min-attempts 2 --output .local/panel.json
dynbench sota screen --journal .local/run.jsonl --frozen-panel .local/panel.json
```

---

## 底层运行与维护子命令参考

以下子命令覆盖底层数据集导入、历史错题重判、来源维护与预算调度。

### 准备题集与变量

```bash
mkdir -p .local
dynbench fetch --limit 3 > .local/suite.json
DYNBENCH_SUITE="$(python -c 'import json; print(json.load(open(".local/suite.json"))["suite"])')"
DYNBENCH_CONFIG=.local/configs/models.modelrouter.local.toml
DYNBENCH_RUN=modelrouter-001
```

下文的题号、run ID、集合路径按实际输出替换。

## 模型评测与报告

```bash
dynbench doctor --suite "$DYNBENCH_SUITE" --config "$DYNBENCH_CONFIG" --models router-claude

dynbench run --suite "$DYNBENCH_SUITE" --config "$DYNBENCH_CONFIG" --models router-claude \
  --run-id "$DYNBENCH_RUN" --attempts 1 --max-output-tokens 2048 --max-calls 3

dynbench select --run-id "$DYNBENCH_RUN"
dynbench report --run-id "$DYNBENCH_RUN" --output .local/reports/modelrouter-001.md
dynbench export --run-id "$DYNBENCH_RUN" --output .local/reports/modelrouter-001.json
dynbench rescore --run-id "$DYNBENCH_RUN"
```

同一 `run` 命令续跑；追加 `--retry-errors` 重试故障槽位。`rescore` 重判已保存输出。

## 数据导入

```bash
dynbench fetch --limit 42
dynbench fetch --limit 42 --parquet /path/to/test.parquet
dynbench dataset import --manifest examples/manifest.json --limit 3
```

JSONL 格式见 [示例任务](../../examples/tasks.jsonl)，manifest 格式见 [示例 manifest](../../examples/manifest.json)。

## 历史错题导入

```bash
dynbench history fetch
dynbench fetch --limit 12032 > .local/full-suite.json
DYNBENCH_FULL_SUITE="$(python -c 'import json; print(json.load(open(".local/full-suite.json"))["suite"])')"

dynbench history import --suite "$DYNBENCH_FULL_SUITE" \
  --retest-limit 100 --output-dir .local/reports/history > .local/history-import.json
DYNBENCH_RETEST_SUITE="$(python -c 'import json; print(json.load(open(".local/history-import.json"))["retest_suite"])')"

dynbench run --suite "$DYNBENCH_RETEST_SUITE" --config "$DYNBENCH_CONFIG" \
  --models router-claude --run-id retest-001 --attempts 1 --max-calls 10
```

导入命令返回完整候选、可读预览和复测队列路径。查看原始证据：

```bash
dynbench history inspect --evidence-id <evidence-id>
dynbench history export --import-id <import-id> --retest-limit 100
```

## 来源维护

```bash
dynbench maintain daily --registry configs/examples/sources.example.json --extract
dynbench maintain daily --registry configs/examples/sources.example.json --force
dynbench maintain status
dynbench maintain work --max-jobs 10 --limit 100 --retry-errors
dynbench maintain requeue --job-id <job-id>
```

| 注册表示例 | 来源 |
| --- | --- |
| `configs/examples/sources.example.json` | 本地演示数据 |
| `configs/examples/sources.mmlu_pro.example.json` | 固定版本 MMLU-Pro |

`daily` 扫描到期来源，`--extract` 处理提取队列，`--force` 立即检查。可将 `daily` 命令加入 cron / systemd timer。

## 预算与调度

复制 [价格表示例](../../configs/examples/prices.example.toml)，填写实际费率：

```bash
cp -n configs/examples/prices.example.toml .local/configs/prices.local.toml

dynbench budget plan --suite "$DYNBENCH_SUITE" --config "$DYNBENCH_CONFIG" \
  --models router-claude --prices .local/configs/prices.local.toml --attempts 1

dynbench run --suite "$DYNBENCH_SUITE" --config "$DYNBENCH_CONFIG" --models router-claude \
  --run-id budgeted-001 --attempts 1 --max-calls 3 \
  --budget-usd 0.10 --prices .local/configs/prices.local.toml

dynbench schedule plan --suite "$DYNBENCH_SUITE" --config "$DYNBENCH_CONFIG" \
  --models router-claude --previous-runs budgeted-001 \
  --output .local/plans/incremental.json
```

预算按 run ID 保留，采用费用预留和用量结算。示例费率需替换；账单核对列入 [TODO](../roadmap/implementation_status.md#todo)。

级联规划使用 `--stages <JSON路径>`，内容如 `[["cheap"],["strong"]]`。执行接口：

```python
from dynbench.api import IncrementalScheduler

def execute_jobs(jobs, handler):
    return IncrementalScheduler().execute(jobs, handler, max_jobs=10, workers=2)
```

## Judge 重判

```bash
dynbench judge rescore --source-run-id "$DYNBENCH_RUN" --run-id judged-001 \
  --config "$DYNBENCH_CONFIG" --judges router-claude \
  --rubric configs/examples/rubric.example.md --max-calls 3
```

角色绑定写入模型 TOML：

```toml
[bindings.judges]
general = ["router-claude"]
```

然后用 `--role general` 替换 `--judges router-claude`。`--retry-unscored` 重试未判分输出。多个 Judge 一致时判分，故障或分歧记为 `unscored`。

## 去重审核与失败集

```bash
dynbench dedupe --suites "$DYNBENCH_SUITE" \
  --threshold 0.85 --output .local/review/duplicates.json

dynbench review --suite "$DYNBENCH_SUITE" --task-id <task-id> \
  --decision approved --reviewer <reviewer> --reason '题目和参考答案已核对'

dynbench collection build --run-id <baseline-run-id> --target-size 1000
```

集合从已审核、面板覆盖完整且有效失败的题目中选择。可用 `--max-family-share`、`--families <JSON映射>` 和 `--max-age-days` 设置来源配额及新鲜度。

## Control 与 Evolving

以下 run ID 对应独立完成的真实评测，保持题目 revision、协议及尝试预算一致。

```bash
dynbench collection control --runs calibration-001 calibration-002 --limit 100
dynbench collection drift --snapshot <control-json> --run-id calibration-003

dynbench evolve confirm --baseline <baseline-run-id> --confirmations success-001 success-002
dynbench evolve list --month 2026-10 --family claude --source mmlu_pro

dynbench collection monthly --before <baseline-run-id> --after success-001 --month 2026-10
```

| 命令 | 输入要求 |
| --- | --- |
| `collection control` | 相同模型面板的两次独立稳定运行，以及题目审核 |
| `collection drift` | 冻结 Control 集合与待检查运行 |
| `evolve confirm` | 充分失败基线、已审核题目、同一模型身份的两次独立成功 |
| `collection monthly` | 同 revision、同协议和同尝试次数的共有题 |

## Agent 与 MCP

```bash
dynbench agent run --suite "$DYNBENCH_SUITE" --task-id <task-id> \
  --config "$DYNBENCH_CONFIG" --model router-claude --run-id agent-001 \
  --max-steps 1 --max-seconds 120 --max-output-tokens 1024
```

结果与轨迹保存在 `.local/agent-runs/<run-id>/`。

MCP 工具桥接接收已初始化、提供 `call` / `close` 的 transport：

```python
from dynbench.api import DirectAgent, MCPToolProvider, ToolRegistry

def create_agent(model_adapter, transport):
    tools = ToolRegistry()
    provider = MCPToolProvider(transport, allowed={"lookup"}, revision="server-v1")
    provider.register(tools)
    return DirectAgent(model_adapter, tools=tools), provider
```

工具 Agent 使用 `TaskSpec(tools=("lookup",))` 和 `EnvironmentSpec(network="allowlisted-tools", max_steps=10)`。运行结束后调用 `provider.close()`。

## 提交与发布

### 校验结果包

```bash
dynbench submission validate --bundle <result-json> --snapshot <collection-json>
dynbench review --kind submission --entity-id <submission-id> \
  --decision approved --reviewer <reviewer> --reason '结果与证据已核对'
```

结果包字段：

```json
{
  "schema_version": 1,
  "snapshot_id": "collection-id",
  "protocol_hash": "protocol-hash",
  "model": {"requested_model": "model-name", "declared_revision": "unknown", "family": "model-family"},
  "attempts_per_task": 2,
  "results": [
    {"problem_id": "task-id", "revision_hash": "revision-hash", "slot": 0,
     "status": "scored", "passed": true, "evidence_sha256": "evidence-sha256"}
  ]
}
```

### 发行题集

```bash
dynbench review --kind release --entity-id <collection-content-hash> \
  --decision approved --reviewer <reviewer> --reason '成员和证据已审核'
dynbench publish release --snapshot <collection-json> --output-dir .local/releases
```

### 构建站点与源码包

```bash
dynbench publish site --runs "$DYNBENCH_RUN" --output-dir .local/site
dynbench publish package --output dist/DynBench-github-source.zip
```

| GitHub 工作流 | 用途 |
| --- | --- |
| `ci.yml` | 测试、schema 校验、本地来源闭环；文档站构建与泄露检查 |
| `submission.yml` | 校验 PR 中的结果包与集合 |
| `pages.yml` | main 上文档或数据变化时构建 `site/` 文档站并保留为产物；仓库变量 `PAGES_ENABLED=true` 且 Pages 来源设为 GitHub Actions 时才部署。本地预览见 `site/README.md` |
| `publish.yml` | 手动构建源码 ZIP 和 wheel |

## Python API 与 schema

```bash
dynbench interfaces
dynbench schema list
dynbench schema export --output-dir .local/schemas
dynbench schema validate --entity BenchmarkVersion --input examples/manifest.json
```

| 扩展类型 | Python 接口 |
| --- | --- |
| 来源与数据 | `SourceObserver`、`BenchmarkAdapter`、`Registry` |
| 模型与执行 | `ModelAdapter`、`TaskRunner`、`EnvironmentAdapter` |
| 评分 | `Grader`、`ContextGrader`、`JudgeModelGrader` |
| Agent 与工具 | `AgentAdapter`、`ToolRegistry`、`ToolTransport` |
| 通用任务与资产 | `GenericTask`、`GenericInput`、`Asset` |
| 相似度 | `SimilarityIndex` |
| 提交与传输 | `SubmissionVerifier`、`IssueTransport`、`ReleaseTransport` |
| 发布 | `Publisher` |

从 `dynbench.api` 导入接口。`daily` 默认已注册五种观察方式，`configs/sources.json` 按它们登记了 catalog 里每个上游 benchmark：

| observer | location | revision |
| --- | --- | --- |
| `manifest` | 本地或 HTTPS 的 `BenchmarkVersion` JSON | 清单里写的 |
| `hf-dataset` | `hf://datasets/<owner>/<name>` | 数据集 commit；每个文件记 LFS sha256 或 git blob |
| `git-remote` | `git+https://<host>/<owner>/<repo>` | `git ls-remote` 的 `HEAD` |
| `https-file` | 单个 HTTPS 文件 | 内容 sha256 前 16 位 |
| `directory` | 本仓库里的目录 | 全部文件哈希的摘要 |

`adapter: pinned-slice` 不重新切片，只核对观察到的版本是否仍包含切片固定的那些文件（数据集）或固定的 commit（仓库）；对得上就完成，对不上就记为 `blocked`、原因 `review_required`，等维护者重新固定并重建切片。

注册自己的来源实现：

```python
from pathlib import Path
from dynbench.api import ManifestObserver, Registry, daily, source_registry

observers = Registry()
observers.register("manifest", ManifestObserver())
result = daily(
    Path(".local"),
    source_registry(Path("configs/examples/sources.example.json")),
    observers=observers,
)
```

[快速开始](../../QUICKSTART.md) · [已完成与 TODO](../roadmap/implementation_status.md)
