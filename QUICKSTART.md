# 快速开始（Linux + Docker）

本文是一台 Linux 机器上从零开始的完整流程，`scripts/acceptance/framework_acceptance.py`
会在全新克隆里逐条执行这里的命令来验收。Windows / macOS / Docker Desktop
适配暂不在这条主线上，见文末。

## 0. 前提

- Linux x86_64，Python ≥ 3.11，Docker Engine；当前用户在 `docker` 组里
  （`docker info` 不需要 sudo 即可运行）。
- 一次性（需要 root）：为 `model-api-only` 网络策略的 harness 安装出网白名单代理
  和 `dynbench-egress` 网络：`sudo bash scripts/host/setup_allowlist_proxy.sh`。
  只跑 CLI 评测和代码 grader 不需要这一步；`dynbench pilot doctor` 会告诉你缺什么。

## 1. 安装

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[data]'
dynbench --help
```

## 2. 跑通本地示例（不调用 API）

```bash
mkdir -p .local
dynbench dataset import --manifest examples/manifest.json --limit 3 > .local/demo-suite.json
DYNBENCH_DEMO_SUITE="$(python -c 'import json; print(json.load(open(".local/demo-suite.json"))["suite"])')"

dynbench run --suite "$DYNBENCH_DEMO_SUITE" \
  --config configs/examples/models.demo.toml \
  --run-id demo-001 --attempts 2 --max-calls 12

dynbench report --run-id demo-001 --output .local/reports/demo-001.md
```

报告里的模型输出是确定性模拟，只检查流水线，不是模型成绩。

## 3. 配置 API

```bash
cp .env.example .env
chmod 600 .env
mkdir -p .local/configs && cp configs/examples/models.example.toml .local/configs/models.local.toml
```

在 `.env` 里填 `DEEPSEEK_API_KEY=...`。示例 TOML 里的 `deepseek-flash` 可直接使用；
其他条目需要把 `model_name` 换成你的账号可用的模型，并填对应的 key。
TOML 只写 key 的变量名（`key_env`），报告里不会出现 key。

## 4. 第一次真实评测（MMLU-Pro）

```bash
dynbench fetch --limit 3 > .local/suite.json
DYNBENCH_SUITE="$(python -c 'import json; print(json.load(open(".local/suite.json"))["suite"])')"

dynbench doctor --suite "$DYNBENCH_SUITE" \
  --config .local/configs/models.local.toml --models deepseek-flash

dynbench run --suite "$DYNBENCH_SUITE" \
  --config .local/configs/models.local.toml --models deepseek-flash \
  --run-id first-run --attempts 1 --max-output-tokens 2048 --max-calls 3
```

`doctor` 不发请求，只检查配置和 key 是否就位。

## 5. 查看结果

```bash
dynbench select --run-id first-run
dynbench report --run-id first-run --output .local/reports/first-run.md
dynbench export --run-id first-run --output .local/reports/first-run.json
```

| 路径 | 内容 |
| --- | --- |
| `.local/reports/` | 报告与统计 |
| `.local/runs/<run-id>/` | 运行配置与题集快照 |
| `.local/state.sqlite` | 执行和评分记录 |
| `.local/maintenance.sqlite` | 维护、审核和预算记录 |

同一命令可续跑，`--retry-errors` 重试故障，新的评测配置使用新 run ID。

## 6. 五个 pilot benchmark

目录在 `configs/examples/benchmarks.pilot.json`：MMLU-Pro、HumanEval、HumanEval-mini、
MBPP-mini、GSM8K-mini（各 2 题），另附 MMLU-Pro / GSM8K / MBPP 的上游真实切片。
每条都标了 `provenance`：`upstream` 是固定版本的公开数据，`authored-fixture`
是手写小题，只用来检查流程。

```bash
dynbench pilot images      # 用仓库里的 Dockerfile 构建 harness/grader，写 .local/images.lock.json
dynbench pilot doctor      # 检查 Docker、出网代理、镜像、目录；不发请求
dynbench pilot validate    # 离线检查任务 hash 和答案隔离
dynbench pilot fixture     # 确定性 fixture harness 在 Docker 里跑；只证明边界，不是模型分数
dynbench pilot real --config .local/configs/models.local.toml --models deepseek-flash --limit 1
```

DeepSeek 按官方文档配置：`.env` 写 `DEEPSEEK_API_KEY`，base URL 用 `https://api.deepseek.com`。
思考模式默认开启，思考 token 计入输出上限，建议 `--max-output-tokens` 用 4096（2048 常被截断，4096 下难的 MMLU-Pro 题仍有约 5% 被截断）；
要关闭思考可用示例里的 `deepseek-flash-nothink`（`thinking = "disabled"`），更强的模型用 `deepseek-pro`。

`pilot real` 对每个 benchmark 调用真实模型，代码题交给无网络的 Docker grader 判分，
并附带 grader 负对照（空提交、错误实现必须判失败）。报告写到 `.local/reports/`，
只保存配置指纹、返回模型、token 用量、响应哈希和判分结果，不保存 key、提示词或原始回答。
本机构建的镜像 ID 会和示例配置里的 digest 不同（Docker 构建不可逐位复现），
报告会记录实际使用的 digest 和来源（`local-build-lock` 或 `config-pinned`）。

## 6b. 全部 benchmark 的统一入口：`dynbench bench`

每个能跑的 benchmark 是一个文件 `configs/benchmarks/entries/<id>.json`（由 `configs/benchmarks/catalog.json`
索引）。每条写明 `task_kind`
（怎么出题、怎么判分），同一套命令跑所有种类，结果行格式一样：

| 种类 | 判分 | 例子 |
| --- | --- | --- |
| `mcq` / `math` | 规则匹配最后一行 `FINAL:` | MMLU-Pro、GSM8K |
| `code` | 无网络 Docker 判分器跑隐藏测试 | HumanEval、MBPP |
| `judge-qa` | 用 benchmark 自带的判分提示词让裁判模型判 | SimpleQA |
| `terminal` | 模型在任务自己的容器里操作 shell，结束后在同一容器跑上游 pytest | Terminal-Bench |
| `desktop` | 截图操作 KVM 虚拟机，结束后跑 benchmark 自带 verifier | WAA、OSWorld、移植 macOS 任务 |

```bash
dynbench bench validate --select all          # 离线检查，不发请求
dynbench bench plan --select terminal         # 列出需要的镜像、裁判模型、虚拟机
dynbench bench prepare --select terminal      # 一次性准备（构建任务镜像）
dynbench bench controls --select terminal     # 不调模型：空操作必须判失败，参考解必须判通过
dynbench bench run --config .local/configs/models.local.toml --models deepseek-flash \
    --select default --max-output-tokens 4096 --journal .local/journals/run.jsonl --resume
dynbench bench run ... --select judge --judge deepseek-pro   # SimpleQA 需要指定裁判模型
```

`--select` 可以写 benchmark id、标签或 `all`，可重复；不写就跑标了 `default` 的 8 个。
`--journal ... --resume` 每做完一题就追加一行，中断后重跑会跳过已完成的题，不重复花钱。
新增 benchmark 的写法见 [adding_benchmarks.md](docs/arch/adding_benchmarks.md)。
`dynbench pilot ...` 保留不变，内部走同一套插件。

## 6c. 按需数据缓存（`data/benchmarks/`）与帕累托低成本筛题

仓库仅保存轻量哈希清单与拉取配方，所有远程数据集（Parquet / JSONL / CSV / Harbor 目录）在调用时按需下载至 gitignored `data/benchmarks/` 并做 SHA-256 校验：

```bash
dynbench data status --select all
dynbench data pull --select t0-probe
dynbench data clean --select t0-probe
```

构建低成本 **SOTA-Fail** 候选集时，可先对小样本跑多模型试探，再用 `dynbench sota pareto` 基于能力-成本帕累托曲线生成 5 阶段级联筛题、裁判审计与人工审核归档方案（详见 [SOTA-Fail 与帕累托构建 SOP](docs/arch/sota_fail_sop.md)）：

```bash
dynbench sota pareto --journal .local/journals/run.jsonl \
  --target-tasks 1000 --panel-attempts 3 \
  --judge judge-model \
  --archive-out .local/sota_archive.json \
  --output .local/pareto_plan.json
```

## 7. 自定义容器 harness

Harness 配置必须使用固定 image digest。输入任务写入容器的
`/input/task.json`，结果从 `/output/result.json` 或声明的 stdout 模式采集：

```bash
dynbench harness validate --config configs/examples/harness.example.json
dynbench harness run --config .local/configs/your-harness.json \
  --task benchmarks/docker-python-smoke/task.json --run-id harness-001
```

Codex 和 Claude Code 的统一入口分别是 `codex/v1` 与 `claude-code/v1`；
完整协议和安全边界见 [Harness 文档](docs/arch/harnesses.md)。

## 8. 接入别人的 agent / 任务

别人的 agent 只要遵守 `harness/v1`（读 `/input/task.json`，写 `/output/result.json`，
填 `answer` 或 `code` 字段），就能用同一套题和同一个 grader 评测。示例在
`examples/byo-agent/`：它有自己的 Dockerfile，经出网白名单代理调用 DeepSeek。

```bash
docker build -t byo-agent:local examples/byo-agent      # 记下输出的 sha256:... 镜像 ID
sed "s/byo-agent@sha256:REPLACE_WITH_LOCAL_IMAGE_ID/byo-agent@<镜像ID>/" examples/byo-agent/harness.json > .local/configs/byo-harness.json
dynbench pilot harness --harness .local/configs/byo-harness.json --limit 1
```

agent 只拿到不含答案的题面；选择题和数学题按精确匹配判分，代码题交给 Docker grader。
grader 把提交代码和测试放在两个不同的低权限用户进程里：提交代码读不到测试、
写不了结果文件，也不能用“永远相等”的对象骗过断言。自检：

```bash
PYTHONPATH=src python scripts/acceptance/run_grader_adversarial.py   # 13 种攻击 x 2 题必须全被拒，正确解必须通过
```

换别人的任务集：写成同样的 JSONL（`payload` 给模型/agent，`reference` 只给 grader），
加到 `configs/examples/benchmarks.pilot.json`，`dynbench pilot validate` 会检查答案隔离。
`scripts/acceptance/run_grader_calibration.py` 用整套上游参考解校准 grader（参考解必须全过、错误解必须全挂）。


## 9. 一键自检（全新克隆）

```bash
python scripts/acceptance/framework_acceptance.py --env-from .env --model deepseek-flash
```

它会把当前提交克隆到空目录，按本文第 1–6、8 步逐条执行（只从 `--env-from` 按变量名
复制 key），再在新克隆里跑 `PYTHONPATH=src python -m unittest discover -s tests`，
结果写入 `results/acceptance/framework-acceptance.json`。

## 10. 本地预览文档站

文档站与动态 WebUI 基于 Astro + Starlight，本地预览需要 Node 22+：

```bash
cd site && npm ci && npm run dev   # http://localhost:4321/DynBench/
```

构建、泄漏检查和生产发布说明见 [site/README.md](site/README.md)。

## 多平台与桌面环境

Linux 容器、macOS（含 Apple Silicon 自动仿真与 Tart VM）及 Windows 桌面底座的跨平台适配策略与边界说明见 [cross_platform_benchmarks.md](docs/platform/cross_platform_benchmarks.md) 与 [desktop_platform.md](docs/platform/desktop_platform.md)。

[六层接口规范](docs/arch/interfaces.md) · [文档目录](docs/README.md) · [已验证功能状态](docs/roadmap/implementation_status.md)
