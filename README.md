# DynBench

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![Live Site](https://img.shields.io/badge/WebUI%20%26%20Docs-dynamicbench.github.io%2Fdynbench-a9444c.svg)](https://dynamicbench.github.io/dynbench/)
[![HF Datasets](https://img.shields.io/badge/HuggingFace-DynamicBench%2Fsota--fail-FFD21E.svg)](https://huggingface.co/datasets/DynamicBench/sota-fail)

开源的动态前沿评测框架与 **SOTA-Fail / Evolving** 持续追踪体系：通过**六层可插拔注入架构**（数据 · 模型 · Harness · 容器底座 · 任务环境 · 评分器）将多样化基准统一纳入同一流水线，按需拉取数据与底座镜像而不污染仓库，面向人类开发者与 AI Coding Agent 共用同一套结构化 JSON 接口。

[公开站点与实时看板](https://dynamicbench.github.io/dynbench/) · [分层文档与流程图](https://dynamicbench.github.io/dynbench/start/vision/) · [快速开始](QUICKSTART.md) · [贡献指南](CONTRIBUTING.md) · [Agent 手册](AGENTS.md) · [安全策略](SECURITY.md)

---

## 核心特性

- **六层可插拔注入架构**：将纯推理问答、代码/算子沙箱、多步外部 Agent Harness（`claude-code`、`codex`、`mini-agent`、`byo --harness`）与多容器/桌面 GUI 统一归纳进同一执行轨道（详见 [六层注入接口规范](docs/arch/interfaces.md)）。
- **非侵入按需数据与底座构建层**：仓库仅保留轻量配方与 SHA-256 哈希指针，调用 `dynbench data pull` / `env pull` 时才拉取选定切片至 gitignored `data/benchmarks/`；底座镜像通过 `LayeredImageSpec` 叠加轻量构建层，不修改上游镜像仓库。
- **严谨对照与阶梯认证**：每套基准均须经过静态契约校验与无模型正负对照（`bench controls`），按 `已调研 → 可运行 → 已对齐 → 已认证` 单一阶梯如实标注状态（受阻项附带明确原因）。
- **低成本帕累托 SOTA-Fail 闭环**：结合能力-成本帕累托前沿与阶梯漏斗，在冻结六元组协议指纹与 95% 威尔逊置信区间下持续筛出并追踪 **SOTA-Fail** 与 **Evolving** 动态能力边界（`Control` 严格作为内部校准集，绝不混入公开榜）。
- **严格公私边界**：`.env`、`.local/`、`data/benchmarks/` 与原始回答永不入库，站点与发布包均强制通过 `--leak-check` 门禁。

| 维度 | 核心能力 | 常用命令 |
| --- | --- | --- |
| **基准检索与队列** | 追踪 **1,160** 个前沿基准（13 大领域，T0–T3 / S0 分级；已接入 167 个家族 / 170 条配置，其中 68 条完成端到端认证，实时状态见[接入矩阵](https://dynamicbench.github.io/dynbench/benchmarks/)） | `dynbench bench search` · `bench queue` · `bench kinds` |
| **按需数据与构建** | 仅下载选定基准的哈希锁定切片与所需容器构建层 | `dynbench data status` · `data pull` · `env pull` |
| **模型发现与隔离** | 自动探测 `/models` 的文本/视觉/工具能力；配置仅写 `key_env` 变量名 | `dynbench models scan` · `setup --non-interactive` |
| **统一运行与热插拔** | 并发限速、断点续跑、本地缓存零费用复放、外部 Agent 热插拔 | `bench validate` · `bench controls` · `bench run --harness` |
| **SOTA-Fail 与统计** | 帕累托剪枝、阶梯筛题、冻结面板、`pass@k`/`pass^k`、McNemar/Bootstrap 检验 | `sota pareto` · `cascade` · `panel` · `screen` · `stats` |
| **单向 HF 数据面导出** | 4 张指针级 Parquet/JSONL 公开表（基准状态 · 0%-FN 缺陷勘误 · 等价加速台账 · SOTA-Fail 动态状态）与内置防泄漏门禁 | `dynbench publish export-hf` |
| **本地控制台与 MCP** | 本地实时 WebUI 看板；标准 stdio / HTTP MCP Server 供外部 Agent 调度 | `dynbench console` · `dynbench serve` |

---

## 30 秒零费用上手（无需 API Key）

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[data]'

# 1. 查看 CLI 与内置能力
dynbench --help
dynbench bench search mmlu

# 2. 运行离线契约与无模型正负对照（0 付费请求，验证安装与评分器闭环）
dynbench bench validate --select mmlu_pro-upstream
dynbench bench controls --select mmlu_pro-upstream --limit 2
```

---

## 接入真实模型与外部 Harness

### 1. 隔离密钥并扫描模型端点

```bash
printf 'OPENAI_API_KEY=your_key_here\n' > .env && chmod 600 .env
dynbench models scan --url https://api.openai.com/v1 \
  --key-env OPENAI_API_KEY --write-config .local/models.toml
```

### 2. 按需拉取数据并运行评测

```bash
# 按需拉取选定基准切片与镜像
dynbench env pull --select supergpqa-upstream --limit 2

# 统一运行（支持 --resume 断点续跑、--cache 本地复放、--jobs 并发）
dynbench bench run --select supergpqa-upstream --config .local/models.toml \
  --models <model_id> --limit 2 --jobs 4 --resume --cache v1 \
  --journal .local/run.jsonl

# 热插拔外部 Agent Harness（claude-code / codex / mini-agent / byo）
dynbench bench run --select terminal-bench-2-0-upstream --config .local/models.toml \
  --models <model_id> --harness examples/harnesses/mini-agent/harness.example.json \
  --journal .local/agent.jsonl
```

### 3. 冻结面板与 SOTA-Fail 筛选

```bash
dynbench sota panel --journal .local/run.jsonl --panel <m1> <m2> --min-attempts 3 --output .local/panel.json
dynbench sota screen --journal .local/run.jsonl --frozen-panel .local/panel.json

# 维护者单向暂存 4 表 Hugging Face 公开数据面（严格指针级、默认剔除未审 candidate、永不自动上传）
dynbench publish export-hf --output .local/hf-bundle --sota-state-dir .local/sota-state
```

> 公开榜单与 Hugging Face 4 表数据面（`benchmarks_status`、`errata_and_fixes`、`accel_equivalence`、`sota_fail` / `sota_events`）仅发布经维护者复核（`dynbench review`）的指针级元数据与 **SOTA-Fail** / **Evolving** 快照；**Control** 仅作内部漂移校准。

---

## 开发、测试与文档站

```bash
# 全量单测与契约门禁（unittest 与 pytest 均兼容）
python -m unittest discover -s tests -q
python scripts/ci/check_contracts.py

# 本地构建与预览文档站 / WebUI（Node 22+）
cd site && npm ci && SITE_URL=https://dynamicbench.github.io SITE_BASE=/dynbench npm run build
python3 ../scripts/site/site_sync.py --leak-check dist
```

完整目录导航见 [docs/README.md](docs/README.md)，贡献规范见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 开源许可

本项目代码与文档采用 [Apache License 2.0](LICENSE) 许可。上游基准数据集均按需拉取且遵循其各自许可；文档站装饰立绘的独立版权署名见 [NOTICE](NOTICE) 与 `site/src/content/docs/project/credits.mdx`。
