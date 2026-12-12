# 协同开发者筛选管线说明与任务分工指南

本文面向与主维护者并行推进 **DynBench T0/T1 基准评测与 SOTA-Fail 筛选** 的协同开发者，说明当前正在运行的**级联双门禁筛选管线（Cascade Dual-Gate Pipeline）**构造、本地配置模板、0%-FN 核查标准，以及**可直接认领、零冲突的分工任务包**。

> **协作边界红线**
> 1. **凭据隔离**：所有 API Key 与网关配置仅存于本机 `.env`（`chmod 600`）与 `.local/models.toml`，严禁写入仓库、日志或命令行参数。
> 2. **仅指针原则（Pointer-Only）**：严禁将原始题面、标准答案、模型原始回复、`.local/` 日志提交到 Git；仓库仅提交轻量接入代码、勘误指针、加速等价记录与公开脱敏汇总。
> 3. **维护者终审**：脚本与 Agent 仅产出 `candidate` / `disputed` 审计结果；`candidate -> active` 正式签发与 Hugging Face 上传必须由人类维护者执行。

---

## 1. 当前筛选管线构造（Cascade Dual-Gate）

DynBench 当前采用**成本最优的级联双门禁漏斗**，核心入口为 [`scripts/sota/run_cascade.py`](../../scripts/sota/run_cascade.py) 与 `dynbench sota` 子命令族：

```mermaid
flowchart LR
    A["Stage 0 · 准入与端点预检<br/>certified + 长上下文无截断探针"] --> B["Stage 1 · 廉价/快模型初筛<br/>--stop-on-pass 淘汰 50%-95% 已解题"]
    B --> C["Gate 1 · 前沿门禁 A<br/>仅跑 Stage 1 失败题 (--task-filter)"]
    C --> D["Gate 2 · 前沿门禁 B<br/>仅跑 Gate 1 失败题 (双门禁 0/2 全败)"]
    D --> E["0%-FN 逐题法医核查<br/>剔除判分/截断/坏题/环境假阴性"]
    E --> F["sota-state 同步 & 归档<br/>candidate(待签发) / disputed / errata"]
```

### 关键机制说明

1. **单调剪枝与 `--stop-on-pass`**：
   - `run_cascade.py` 按 `--stages modelA:k1,modelB:k2,...` 顺序推进；每道题只要在任意前置阶段或第 1 次尝试 `passed=True`，即立刻停止后续尝试与昂贵门禁调用。
   - 阶段 `k` 结束后自动调用 `dynbench sota cascade` 生成 `stageK-<model>.next-filter.json`，下一阶段通过 `--task-filter` 仅评测未通过题与 `unscored` 题。
2. **双门禁严格准入（`--gates`）**：
   - 候选进入 0%-FN 核查前，必须在全部声明的门禁模型（例如两个异构前沿模型家族）上均取得明确的 `passed=False`（`passed=null` 的 `unscored`、输出截断或容器异常一律重跑，不计入能力不足）。
3. **动态配额熔断器（`--check-quota`）**：
   - 支持 `--forbid-accounts provider:user@example.com --forbid-served-only`（禁止触碰特定个人/保留账号，触发即以退出码 `42` 立即中止）与 `--max-quota-drop-pct` / `--max-quota-drop-7d-pct`（单阶段掉量超阈值以退出码 `43` 优雅停机）。
4. **并发与硬件加速参数**：
   - `--jobs N` 控制模型请求并发（受 `models.toml` 中 `requests_per_minute` 限制）；
   - `--grade-jobs M` 将容器/GPU/并发裁判评分与模型推理彻底解耦（配合 `ContainerPool` 复用、`GPUAllocator` 与并发 `rubric_judge`）；
   - 桌面 KVM 基准设置 `DYNBENCH_KVM_WARM_POOL=1` 启用 QMP 快照热池恢复；
   - **所有筛选命令必须带 `--resume --keep-answers`**，保证断点续跑与本地 0%-FN 逐题复核有据可查。

---

## 2. 协同开发者 5 分钟环境初始化

```bash
# 1. 拉取主干并安装依赖（推荐 Python 3.11/3.12）
git clone https://github.com/DynamicBench/dynbench.git && cd dynbench
python -m venv .venv && source .venv/bin/activate
python -m pip install -e '.[data]'

# 2. 写入本机密钥（仅本机使用，严禁提交）
cat > .env << 'EOF'
PRIMARY_API_KEY=your_api_key_here
HF_TOKEN=your_optional_hf_token_here
EOF
chmod 600 .env

# 3. 编写本机模型配置（.local/models.toml，仅引用环境变量名）
mkdir -p .local
cat > .local/models.toml << 'EOF'
[[models]]
config_id = "frontier-a"
model_name = "provider-a/model-a"
capabilities = ["text", "image", "tools"]
protocol = "openai_compatible"
stream = true
url = "https://your-gateway.example/v1"
key_env = "PRIMARY_API_KEY"
requests_per_minute = 30
timeout_s = 600

[[models]]
config_id = "frontier-b"
model_name = "provider-b/model-b"
capabilities = ["text", "image", "tools"]
protocol = "openai_compatible"
stream = true
url = "https://your-gateway.example/v1"
key_env = "PRIMARY_API_KEY"
requests_per_minute = 30
timeout_s = 600

[[models]]
config_id = "fast-judge"
model_name = "provider-a/fast-judge-model"
capabilities = ["text", "image", "tools"]
protocol = "openai_compatible"
stream = true
url = "https://your-gateway.example/v1"
key_env = "PRIMARY_API_KEY"
requests_per_minute = 60
timeout_s = 300
EOF

# 4. 零费用预检：拉取数据与确认环境就绪
dynbench setup --non-interactive --select beyond-aime-upstream \
  --url https://your-gateway.example/v1 --key-env PRIMARY_API_KEY
```

> **长上下文中转端点必查项**：部分第三方中转代理会在 prompt 超过 ~120 KB 时静默截断输入（返回体无报错，但日志出现 `[... N bytes omitted ...]` 或输入 token 异常偏低）。跑长上下文/代码库基准前，务必先用 `--limit 2 --keep-answers` 抽查输入 token 与回答内容确认无静默截断。

---

## 3. 标准单基准筛选与 0%-FN 核查命令

以任意已认证基准 `<benchmark_id>` 为例（无裁判基准省略 `--judge`）：

```bash
# Step 1: 按需拉取数据与镜像
dynbench data pull --select <benchmark_id>
dynbench env pull --select <benchmark_id>

# Step 2: 先跑 2 题冒烟确认端点、提取与判分正常
python -u scripts/sota/run_cascade.py \
  --config .local/models.toml \
  --stages frontier-a:1,frontier-b:1 \
  --gates frontier-a,frontier-b \
  --select <benchmark_id> \
  --limit 2 --jobs 2 --grade-jobs 4 \
  --max-output-tokens 8192 \
  [--judge fast-judge] \
  --out-dir .local/screening/<benchmark_id>-smoke

# Step 3: 全量级联双门禁筛选（支持断点 --resume）
python -u scripts/sota/run_cascade.py \
  --config .local/models.toml \
  --stages frontier-a:1,frontier-b:1 \
  --gates frontier-a,frontier-b \
  --select <benchmark_id> \
  --limit 100000 --jobs 4 --grade-jobs 4 \
  --max-output-tokens 8192 \
  [--judge fast-judge] \
  --out-dir .local/screening/<benchmark_id>

# Step 4: 冻结面板、筛出双门禁全败候选并执行自动假阴性初筛
dynbench sota panel \
  --journal .local/screening/<benchmark_id>/stage*.jsonl \
  --panel frontier-a frontier-b --min-attempts 1 \
  --output .local/screening/<benchmark_id>/panel.json

dynbench sota screen \
  --journal .local/screening/<benchmark_id>/stage*.jsonl \
  --frozen-panel .local/screening/<benchmark_id>/panel.json \
  --output .local/screening/<benchmark_id>/screen.json

dynbench sota verify \
  --journal .local/screening/<benchmark_id>/stage*.jsonl \
  --screen .local/screening/<benchmark_id>/screen.json \
  --output .local/screening/<benchmark_id>/verify.json
```

### 0%-FN 逐题核查四项清单（每一道双门禁失败题必查）

对 `screen.json` 中每道候选失败题，按以下 4 项排除假阴性（宁缺毋滥，疑似即归入 `excluded` 或 `disputed`）：

1. **提取与判分对齐**：检查 `answer_extracted` 与 `answer_raw`；确认不是正则提取遗漏、单位换算（如 `46.00` vs `0.46`）或裁判格式误判。
2. **上下文与输出截断**：检查 `truncated`、输入字节长度与输出 token，排除静默输入截断或 `max_output_tokens` 不足。
3. **上游题目/答案缺陷**：对照原题、原图或官方测试脚本，排除标答错误、多解歧义、隐藏测试点与 docstring 矛盾（命中则记入 `configs/benchmarks/errata.json`）。
4. **容器与运行环境异常**：排除 OOM、无网环境访问外网、缺失二进制或非确定性超时。

---

## 4. 当前进度与推荐分工包（零冲突并行）

截至当前基线，**74 个已认证基准**（62 个 T0 + 12 个 T1）的分工切分如下：

### 已完成 / 主节点推进中（协同开发者**无需重跑**）
- **已完成 0%-FN 核查归档（34 个 T0）**：`aa-lcr`、`aa-omniscience`、`aethercode`、`agentif`（重跑 U73 中）、`aime-2026`、`arc-agi-2`、`baxbench`、`bbeh`、`bigcodebench`（v2）、`charxiv`、`control-arena`、`devrev-enterprise-bench`、`erqa`、`evmbench`、`facts-grounding`、`forecastbench`、`frontierscience`、`game-arena`、`ifbench`、`imo-proofbench`、`intphys2`、`kernelbench`、`livecodebench`、`loca-bench`、`longmemeval`、`matharena-apex`、`mcpmark`、`mle-bench`、`mmmu-pro`、`multichallenge`、`nolima`、`osworld-g`、`screenspot-pro`、`sol-execbench`。
- **主节点运行中（Stage 1 已跑完，正在跑 Gate 2 与核查）**：`gaia2-upstream`、`tau2-bench-upstream`、`apex-agents-upstream`、`deepresearch-bench-ii-upstream`、`labbench2-upstream`、`healthbench-upstream`、`vision-deepresearch-upstream`、`hle-upstream`、`phi-bench-upstream`、`schemearena-upstream`、`spreadsheetbench-2-upstream`、`video-mme-v2-upstream`、`vsi-bench-upstream`。

### 推荐协同开发者认领的 4 个独立分工包

| 分工包 | 适用机器 | 基准列表（均为已认证 `certified`） | 预计题量 | 关键运行参数与注意事项 |
| :--- | :--- | :--- | :---: | :--- |
| **Pack A · 纯 CPU / 零 Docker 高产 T1 数学与科学包**（**最快上手**） | 任意 macOS / Linux（无需 Docker/GPU） | `beyond-aime-upstream`（100）<br>`amo-bench-upstream`（50，需 `--judge`）<br>`cmphysbench-upstream`（98，需 `--judge`）<br>`climaqa-upstream`（562，需 `--judge`）<br>`culturalbench-upstream`（1,227）<br>`assaybench-upstream`（1,919） | **3,956** | 零容器依赖，直接 `--jobs 6 --max-output-tokens 16384`（数学/物理题）；1 天内可全部跑完并产出首批 T1 SOTA-Fail。 |
| **Pack B · 重型 SWE / 安全容器 T0 包** | Linux x86_64 + Docker（建议 ≥128 GB 空闲磁盘、≥32 GB 内存） | `swe-bench-pro-upstream`<br>`swe-rebench-v2-upstream`<br>`featurebench-upstream`<br>`livecvebench-upstream`<br>`hwe-bench-upstream`<br>`long-horizon-terminal-bench-upstream` | ~1,500+ | 先执行 `dynbench env pull --select <id>`；使用 `--jobs 2 --grade-jobs 4` 避免镜像磁盘打满；定期 `docker system prune`。 |
| **Pack C · 桌面与离线 Web GUI KVM 包** | Linux x86_64 + `/dev/kvm` + Docker | `osworld-linux`<br>`waa-windows`<br>`webarena-pro-upstream`<br>`androidworld-upstream`<br>`macagentbench-upstream` | ~800+ | 详见 [统一桌面平台](../platform/desktop_platform.md)；启用 `DYNBENCH_KVM_WARM_POOL=1` 可提速 42× 启动等待；建议 `--jobs 2`。 |
| **Pack D · 音频与门控 T0 专项包** | 拥有原生音频 API 或已签署 HF 协议的账号 | `audiobench-upstream`（需支持 `audio_data_uri = true` 的音频模型）<br>`terminal-bench-4-upstream`（需 HF 账号在数据集页面点击 Agree） | ~500+ | 音频配置在 `.local/models.toml` 中设置 `audio_data_uri = true` 与 `capabilities = ["text", "audio"]`。 |

---

## 5. 成果回传与合入流程

每个基准完成双门禁筛选与 0%-FN 核查后，请按如下方式回传（**绝不直接提交原始 JSONL 到公开 Git**）：

1. **通过 Git PR 提交公开指针变更**（独立分支 `screen/<benchmark_id>`）：
   - **上游坏题/判分勘误**：追加仅指针记录到 `configs/benchmarks/errata.json`（仅含 `task_refs`、`defect_category`、`summary`、`disposition`，零原题文本）。
   - **新发现的性能优化**：追加等价证明与实测数据到 `configs/benchmarks/acceleration.json`。
   - **判分器对齐修复**：若核查中发现 DynBench 判分器与官方偏差，提交修复代码 + 回归单测 + `bench certify` 更新记录。
   - 提交前执行三项门禁：
     ```bash
     python -m pytest -q
     python scripts/ci/check_contracts.py
     python scripts/site/site_sync.py --leak-check site/public/data
     ```
2. **通过私密离线通道回传原始日志包给主维护者统一汇总 `sota-state`**：
   - 打包 `.local/screening/<benchmark_id>/` 下的 `stage*.jsonl`、`panel.json`、`screen.json`、`verify.json` 与 `audit.json`（含逐题排除理由与确认的 `task_id`）。
   - 主维护者在统一面板上运行 `dynbench sota sync-state` 与 `dynbench sota publish-site`，完成全库去重、状态机更新与维护者终审。
