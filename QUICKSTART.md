# 快速开始

本指南演示如何在本地安装 DynBench、隔离模型凭据、按需拉取目标基准与底座环境，并完成首次评测与 SOTA-Fail 筛选。所有核心命令均为非交互式并输出结构化 JSON，可供人类开发者与 AI Coding Agent 共用。

## 1. 环境准备与安装

前提条件：

- Python 3.11 及以上版本；
- Docker Engine / Docker Desktop（运行代码、终端、SWE 或容器化基准时需要，当前用户可直接执行 `docker info`）。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[data]'
dynbench --help
```

## 2. 隔离密钥与模型发现

所有 API Key 统一存放在本地 `.env` 文件中，配置文件仅引用环境变量名（`key_env`），严禁将真实密钥写入 TOML、命令行参数或提交至 Git 仓库。

```bash
cp .env.example .env
chmod 600 .env
# 在 .env 中填入对应服务的环境变量，例如：
# OPENAI_API_KEY=...
```

使用 `dynbench models scan` 自动探测目标端点 `/models` 的文本、视觉与工具调用能力，并生成本地模型配置文件：

```bash
dynbench models scan \
  --url https://api.openai.com/v1 \
  --key-env OPENAI_API_KEY \
  --write-config .local/models.toml
```

如需限制探测范围，可追加 `--models <id1> <id2>`。对于返回 `upstream_policy_refusal` 或 `auth_error` 的模型，扫描报告会显式标注不可用原因。

## 3. 搜索基准与按需拉取

DynBench 仓库仅提交轻量的基准配置、配方与哈希清单，不会将庞大的上游原始数据集存入 Git。使用 `bench search` 定位基准，并通过 `data pull` / `env pull` 仅下载当前需要运行的切片与容器镜像：

```bash
# 按关键词搜索已接入的基准及其角色、模态与宿主机需求
dynbench bench search mmlu swe terminal

# 检查所选基准在当前宿主机上的可执行状态与缺失项
dynbench setup --non-interactive \
  --select supergpqa-upstream \
  --url https://api.openai.com/v1 \
  --key-env OPENAI_API_KEY

# 按需拉取数据缓存（写入 gitignored 的 data/benchmarks/）
dynbench data status --select supergpqa-upstream
dynbench data pull --select supergpqa-upstream

# 一次性准备共享判分镜像、按需数据与任务镜像
dynbench env pull --select supergpqa-upstream --limit 2
```

## 4. 离线校验与无模型对照

在发起任何付费模型请求之前，先执行离线校验与无模型正负对照，确保任务文件哈希、参考答案隔离以及判分器本身正确无误：

```bash
# 校验配置契约、资产哈希与答案隔离（零 API 调用）
dynbench bench validate --select supergpqa-upstream --limit 2

# 运行无模型正负对照：错答/空答/含糊作答必须判失败，参考解必须判通过
dynbench bench controls --select supergpqa-upstream --limit 2
```

## 5. 统一运行评测与外部 Harness 注入

`dynbench bench run` 统一驱动所有题型，并支持并发限速（`--jobs`）、断点续跑（`--resume`）、本地缓存复放（`--cache`）及外部 Agent 热插拔（`--harness`）：

```bash
# 运行标准基准（小样本快速验证建议先用 --limit 2）
dynbench bench run \
  --select supergpqa-upstream \
  --config .local/models.toml \
  --models <model_id> \
  --limit 2 --jobs 4 --resume --cache v1 \
  --journal .local/run.jsonl

# 对需要裁判的基准（如 judge-qa / rubric-judge），显式绑定 --judge 或 --role judge=...
dynbench bench run \
  --select simpleqa-upstream \
  --config .local/models.toml \
  --models <model_id> \
  --judge <judge_model_id> \
  --limit 2 --journal .local/judge-run.jsonl

# 注入外部容器 Agent Harness（如 mini-agent / codex / claude-code / cursor / antigravity）
dynbench bench run \
  --select terminal-bench-2-0-upstream \
  --config .local/models.toml \
  --models <model_id> \
  --harness examples/harnesses/mini-agent/harness.example.json \
  --limit 2 --journal .local/agent-run.jsonl
```

结果逐行追加到 `--journal` 指定的 JSONL 文件。`passed: null` 表示未评分，统计通过率时会排除这类结果。如需在本地保留提取后的最终答案以便复核，可追加 `--keep-answers`。

`--resume` 按题目、尝试次数和 `resume_fingerprint` 匹配已有结果，并重试限流等暂时性错误。更换数据切片、模型或裁判配置、harness、推理参数或输出预算后，下一次运行会重新评测。旧版 journal 中缺少该指纹的行会保留，再次运行这些题会产生新的模型请求。

## 6. SOTA-Fail 筛选与动态状态同步

完成多模型、多轮次（`--attempts N`）评测后，可冻结面板协议指纹并筛选全员未通过的 SOTA-Fail 候选：

```bash
# 1. 冻结多模型面板（锁定模型配置指纹、输出预算与尝试次数）
dynbench sota panel \
  --journal .local/run.jsonl \
  --panel <model_a> <model_b> <model_c> \
  --min-attempts 3 \
  --output .local/panel.json

# 2. 筛选 SOTA-Fail 候选与统计置信区间（自动过滤非同一协议的行）
dynbench sota screen \
  --journal .local/run.jsonl \
  --frozen-panel .local/panel.json

# 3. 同步至分片动态状态机并按需导出 Hugging Face Parquet 数据表
dynbench sota sync-state \
  --journal .local/run.jsonl \
  --frozen-panel .local/panel.json \
  --export-hf-dir .local/hf-sota-fail
```

> 自动化流水线仅生成候选清单与待审归档包；正式审核（`dynbench review`）与版本发布需由维护者确认。

## 7. 启动本地实时控制台与文档预览

使用 `dynbench console` 可在本机回环地址启动只读 WebUI 看板，实时查看基准接入矩阵、评测运行日志与模型通过率：

```bash
dynbench console --state-dir .local --port 4330
```

如需本地预览或构建文档站（需 Node 22+）：

```bash
cd site && npm ci && npm run dev
```

## 下一步阅读

- [六层注入接口与扩展规范](docs/arch/interfaces.md)
- [按需数据下载与缓存管理](data/benchmarks/README.md)
- [Harness 注入协议与评测方法](docs/arch/harnesses.md)
- [基准接入 SOP](docs/arch/onboarding_sop.md)
- [SOTA-Fail 与 Evolving 构建 SOP](docs/arch/sota_fail_sop.md)
- [文档目录](docs/README.md)
