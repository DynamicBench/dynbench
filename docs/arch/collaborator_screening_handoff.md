# 协同开发者全流程手册：接入、加速、多级测试、题目核查与任务分工

本文面向与主维护者并行推进 **DynBench** 的协同开发者，完整说明一个基准从**接入统一六层系统 → 性能分析与等价加速 → 多级测试与通过判定 → 题目对齐与 0%-FN 逐题核查 → 归档回传**的全链路逻辑，并给出**可直接认领、零冲突的并行分工包**。

> **协作红线（必须严格遵守）**
> 1. **凭据隔离**：所有 API Key 与网关地址仅存于本机 `.env`（`chmod 600`）与 `.local/models.toml`，严禁写入仓库、日志或命令行参数。
> 2. **仅指针原则（Pointer-Only）**：严禁将原始题面、标准答案、模型原始回复、`.local/` 日志提交到 Git；仓库仅提交轻量接入代码、`data_recipe` 哈希锁、勘误指针、加速等价记录与公开脱敏汇总。
> 3. **维护者终审**：脚本与 Agent 仅产出待审候选与审计报告；正式发布、状态机终审签发与 Hugging Face 上传均需人类维护者确认。

---

## 全链路总览（从接入到 SOTA-Fail 归档）

```mermaid
flowchart LR
    S1["1. 接入系统<br/>六层契约 + on-demand 锁哈希<br/>L0 对照 + L1 冒烟 certify"] --> S2["2. 优化加速<br/>Profiling-First 定位瓶颈<br/>100% 等价证明 + 零泄露"]
    S2 --> S3["3. 多级测试<br/>帕累托标定 → 廉价初筛<br/>→ 冻结双门禁 (--stop-on-pass)"]
    S3 --> S4["4. 题目核查<br/>官方金标重放 + 0%-FN 五查<br/>区分能力不足 vs 坏题/环境"]
    S4 --> S5["5. 归档与回传<br/>errata / acceleration PR<br/>+ sota-state 统一汇总"]
```

---

## 1. 如何接入整个系统（六层统一架构）

DynBench 通过 **六层可插拔架构**（`Data` / `Model` / `Harness` / `Container` / `Environment` / `Grader`，详见 [interfaces.md](interfaces.md) 与 [onboarding_sop.md](onboarding_sop.md)）接入全部基准，同时向 Coding Agent 暴露标准化技能 [add-benchmark](../../skills/add-benchmark/SKILL.md)。

### 1.1 认领与选择接入路径

```bash
# 查看当前就绪队列（按 T0/T1/T2 与优先级排序）
dynbench bench queue
```

按复杂度优先顺序选择接入路径：
1. **Path B · `composed` 声明式组合题型（首选）**：无需写新 Kind，仅通过 `configs/benchmarks/entries/<id>.json` 中的 `composition` 组合单/多轮对话、图像/视频/音频、工具/MCP、容器执行、规则/符号/排序/裁判/细则评分器（详见 [composable_tasks.md](composable_tasks.md)）。
2. **Path A · 自动 Intake**：标准表格式 QA / MCQ / 数学 / 代码数据集，可先 `dynbench intake` 探索再手写确定性映射。
3. **Path C · 复用已注册专用 `TaskKind`**：已有 19 种注册题型（`desktop` 四端 KVM、`harbor`、`repo-patch`、`swe-patch`、`featurebench`、`livecve`、`phibench`、`webarena`、`terminal` 等），仅当现有能力确无法表达时才新增 Kind 并更新 `configs/capabilities.json`。

### 1.2 单个基准必须提交的文件（分支 `onboard/<id>`）

| 文件 | 职责与硬性约束 |
| :--- | :--- |
| `configs/benchmarks/entries/<id>.json` | 声明 `task_kind`、能力需求（`model`/`host` 硬件如 `docker`/`gpu`/`kvm`）、`roles`（是否需要 `judge`）、`data_recipe`（按需拉取，严禁入库原题）与 `upstream.adapter = "pinned-slice"`。 |
| `benchmarks/<id>/source.json` | 锁定 **40 位上游 Git/HF Commit SHA**、每个上游文件 SHA-256 与生成 `tasks.jsonl` 的 SHA-256；记录抽样/过滤规则与剔除条数。 |
| `benchmarks/<id>/fetch.py` | 按需拉取并物化到 gitignored 的 `data/benchmarks/<id>/tasks.jsonl`；**携带 `Authorization` 头的 HF 脚本必须挂 `HTTPRedirectHandler`**（禁止 HTTPS 降级且跨域名重定向时剥离鉴权头）。 |
| `configs/benchmarks/certified/<id>.json` | 由付费 `bench certify` 自动生成的认证记录（锁定 `entry`/`source`/`tasks` 三重指纹）。 |

> **共享文件边界**：特性分支开发时不要改动 `configs/inventory.json`、`configs/benchmarks/tracker.json`、`configs/i18n/en.json` 或 `configs/benchmarks/catalog.json`；合入 `main` 时再统一登记并执行 `python scripts/site/site_sync.py` 校验中英 0 未翻译 / 0 冗余。

### 1.3 接入完成门禁（全绿才可合入）

```bash
# 离线零费用验证（冷拉取 → 静态校验 → 正/反/模糊/空答对照 → 离线认证）
rm -rf data/benchmarks/<id>
dynbench data pull --select <id>
dynbench bench validate --select <id>
dynbench bench controls --select <id>
dynbench bench certify <id>

# 付费小切片冒烟认证（有 judge 角色必加 --judge；难数学/长推理加 --max-output-tokens 16384）
dynbench bench certify <id> \
  --config .local/models.toml --models <cheap_model> \
  [--judge <judge_model>] --limit 2 \
  --output configs/benchmarks/certified/<id>.json

# 合并门禁（校验变更基准、25 项 Schema 契约、单测与全库维护审计）
python scripts/ci/certify_changed.py --base main
python scripts/ci/check_contracts.py
dynbench maintain audit --only-certified --fail-on-issues
python -m pytest -q
```

---

## 2. 如何构建多级测试与判定“测试通过”

DynBench 将评测严格分为 **5 个递进层级（L0–L4）**，确保先用零成本/低成本把绝大多数已解题与坏题筛掉，只把最硬的题交给昂贵前沿模型：

| 层级 | 目标 | 核心命令 | “通过”判定标准 |
| :--- | :--- | :--- | :--- |
| **L0 · 静态契约与无模型对照** | 验数据结构、零泄答、判分器区分力 | `bench validate` + `bench controls` | 0 参考答案泄露；金标 100% 过、错答/模糊答/空答 100% 拒。 |
| **L1 · 冒烟认证（Certify）** | 验端到端调用、提取、容器与裁判可用 | `bench certify <id> --limit 2` | 8 项检查全 `pass`；**允许模型答错，但严禁 `unscored` 或 `truncated`**。 |
| **L2 · 帕累托小切片标定** | 淘汰性价比被支配的模型，锁定廉价初筛器 | `dynbench sota pareto` | 统一单题成本口径，输出非支配前沿与预估调用预算。 |
| **L3 · 级联双门禁筛选（Cascade Dual-Gate）** | 淘汰 50%–95% 简单题，筛出双门全败候选 | `scripts/sota/run_cascade.py` | 见下方 **测试通过与单题状态语义**。 |
| **L4 · 0%-FN 法医复核与动态演进** | 剔除所有假阴性，维护 SOTA-Fail 题库 | `sota panel/screen/verify` + 人工/子代理逐题复核 | 4 项核查零缺陷 + 维护者签发 → `active`；新模型在同协议指纹下做对 → `graduated`。 |

### 2.1 级联双门禁筛选架构（`scripts/sota/run_cascade.py`）

```mermaid
flowchart LR
    A["Stage 0 · 端点预检<br/>certified + 长上下文无静默截断"] --> B["Stage 1 · 廉价/快模型初筛<br/>--stop-on-pass 淘汰已解题"]
    B --> C["Gate 1 · 前沿门禁 A<br/>--task-filter 仅跑 Stage 1 失败题"]
    C --> D["Gate 2 · 前沿门禁 B<br/>--task-filter 仅跑 Gate 1 失败题"]
    D --> E["双门禁 0/2 全败候选<br/>进入 L4 0%-FN 法医核查"]
```

### 2.2 严格的“测试通过 / 失败 / 未打分”判定规则

1. **单题结果三态（写入 journal JSONL）**：
   - `passed: true`（**通过**）：模型在允许尝试次数内正确解出该题；在 `--stop-on-pass` 下立即停止后续尝试，且**单调剔除**出下一级昂贵门禁（保证数学上零漏筛）。
   - `passed: false`（**有效失败**）：模型给出完整作答（未截断、无容器/API 异常），经确定性单测或裁判判定错误；仅当**全部声明的门禁模型（`--gates`）均明确 `passed: false`** 时，才进入候选池。
   - `passed: null`（**`unscored`，绝不算模型失败**）：任何 API 报错、容器 OOM/超时、输出或裁判截断（`truncated` / `judge_truncated`）、镜像缺失均记为 `unscored`。必须通过 `--resume` 自动重跑（`runner.py` 会跳过已完整打分题、仅重试瞬态 `unscored` 行），或先修环境后再重跑。
2. **断点续跑与指纹一致性**：
   - 所有正式筛选必须开启 `--resume --keep-answers`；
   - `_resume_fingerprint` 绑定模型参数与外部 grader/judge 模板摘要（不含 `--cache` 盐值），修完判分器 Bug 后应**先归档旧日志再使用新 `--cache` 盐值干净重跑**，绝不混用新旧判分结果。
3. **动态配额熔断器（`--check-quota`）**：
   - 必须配置 `--forbid-accounts provider:user@example.com --forbid-served-only`（触碰保留账号以退出码 `42` 立即熔断）与 `--max-quota-drop-pct` / `--max-quota-drop-7d-pct`（单阶段掉量超阈值以退出码 `43` 优雅停机）。

---

## 3. 如何进行优化加速与等价性证明

DynBench 遵循 **Profiling-First（先剖析瓶颈，再优化，必须证明 100% 判分等价与零状态泄露）** 规范，目前 **62/62（100%）T0 基准**均已具备实测加速方案。新增基准或扩展优化时按以下四步执行：

1. **剖析真实瓶颈（拒绝盲目微调）**：先用 `--limit 10` 拆分计时，区分是 **冷容器/冷 VM 启动**、**C++/CUDA 编译**、**镜像拉取/IO**、**串行裁判延迟**、**多媒体解帧/Parquet 扫描**，还是 **全量面板冗余调用**。
2. **优先复用框架级通用加速原语**：
   - **容器与硬件池**：`ContainerPool`（融合 3-Exec 后处理与工作区清洗，支持 3.7×–4.8×）、`--grade-jobs M` 推理/评分流水线解耦、`GPUAllocator` 多卡独占调度；
   - **编译与镜像局部性**：只读 `:ro` `CheckerCompileCache`（C++ 校验器 8,000×+）、`ImageLocality` 按镜像聚簇 + `AsyncImagePrefetcher` 异步预拉取 + `parallel_prepare_records`（SWE/安全类 2.4×–5.3×）；
   - **桌面 KVM 热池**：`DYNBENCH_KVM_WARM_POOL=1` 启用 QMP 快照热恢复（Linux/Windows/macOS/Android 42×–867× 启动加速，每题独立 CoW overlay）；
   - **裁判与多模态加速**：题内并发 `rubric_judge` / 双序并发 `pairwise_judge`（最高 6.17×）、校准快裁判路由（最高 28.75×）、音视频单飞解帧与 Parquet Row-Group LRU 缓存（2.6×–154×）；
   - **级联单调剪枝**：`run_cascade.py` + `--stop-on-pass` 消除 45%–100% 前沿模型冗余调用。
3. **100% 等价与零泄露验证（强制）**：
   - 在真实切片上对比优化前（冷顺序基线）与优化后（并发/复用池）的逐题 `passed`、`score`、`grader_status`（或 `max_abs_err`、解帧字节），确认 **bit-for-bit 完全一致**；
   - 校验无跨题残留进程、无符号链接逃逸、无临时文件污染（补齐 `tests/` 回归单测）。
4. **登记台账**：将实测前后耗时、加速比、等价证明与提交 SHA 以仅指针格式追加到 `configs/benchmarks/acceleration.json`（`zero_leak_verified: true`）。

---

## 4. 如何检查题目（官方对齐 + 0%-FN 五项法医核查）

题目检查贯穿**接入验收**与**筛选复核**两个阶段，核心原则是 **0% 假阴性（宁缺毋滥，只要无法 100% 证明是模型真实能力不足，就绝不纳入 SOTA-Fail）**：

### 4.1 接入期对齐检查
- **官方实现核对**：核对官方 repo 的 prompt 模板、split 过滤规则（如未标注 held-out 集）、答案抽取逻辑与评分脚本；
- **金标 / Oracle 重放**：容器/代码/工程类基准务必在真实沙箱内重放官方 `gold` 或 `solution/solve.sh`，确保官方标答在无网隔离容器内通过；
- **锚点抽样比对**：必要时运行 `dynbench sota align-sample` 对比官方日志与 DynBench 判分结果，排查系统性偏差。

### 4.2 筛选期 0%-FN 逐题五查清单
对 `dynbench sota screen` 筛出的每一道双门禁失败题，逐题检查本地 `--keep-answers` 日志：

1. **提取与裁判误判**：对照 `answer_raw` 与 `answer_extracted`，排除正则漏提、Markdown 代码块围栏、单位/货币换算（如 `46.00` vs `0.46`、`CHF 2,150` vs `$2150`）或过严 LLM 裁判误判。
2. **输入静默截断与输出截断**：检查 `truncated`、`max_output_tokens` 与 prompt 字节数——**高危坑：部分中转代理会在 prompt 超过 ~120 KB 时不报错静默截断（出现 `[... N bytes omitted ...]`）**，凡命中一律排除并换无截断端点重跑。
3. **多轮工具步数上限（`max_turns`）**：部分模型端点每轮只发 1 个 tool call（无并行工具调用），容易在低 `max_turns` 下触发 `episode_status="max_turns"` 与空答案；发现后须调高 `max_turns` 对齐官方步数再重测。
4. **上游题目/标答/单测缺陷**：复核原题、原图（视觉题放大 2×–8× 检查坐标框/图例）或官方单测代码，排除标答拼写错、图框标错、多合理目标、docstring 与单测矛盾、无附件题。
5. **沙箱与硬件环境异常**：排除无网容器访问公网、root 权限绕过 `chmod 000`、镜像缺包（如 `einops`/`numpy`）、VRAM OOM 或异构 GPU 硬件标定基线差异（如 H100 `ref_speedup` 在 4090 上连官方 Oracle 都跑不过）。

### 4.3 检查后的标准分流
- **DynBench 自身接入/判分 Bug** → 修代码 + 补回归测试 + 归档旧日志 + 用新 `--cache` 重跑；
- **上游坏题 / 环境不兼容** → 登记仅指针勘误到 `configs/benchmarks/errata.json`（已入池的标为 `disputed`）；
- **五查全部干净、两代前沿模型均真实做错** → 归入 `VERIFIED_VALID_SOTA_FAIL` 候选并撰写脱敏法医失败诊断（严禁包含任何标答字面串）。

---

## 5. 5 分钟本机初始化与标准运行命令

```bash
# 1. 拉取主干并安装依赖（Python 3.11/3.12）
git clone https://github.com/DynamicBench/dynbench.git && cd dynbench
python -m venv .venv && source .venv/bin/activate
python -m pip install -e '.[data]'

# 2. 写入本机密钥（严禁提交）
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

# 4. 单基准按需拉取 → 2 题冒烟 → 全量级联双门禁筛选 → 冻结筛题与自动假阴性初筛
dynbench data pull --select <benchmark_id>
dynbench env pull --select <benchmark_id>

python -u scripts/sota/run_cascade.py \
  --config .local/models.toml \
  --stages frontier-a:1,frontier-b:1 --gates frontier-a,frontier-b \
  --select <benchmark_id> --limit 2 --jobs 2 --grade-jobs 4 \
  --max-output-tokens 8192 [--judge fast-judge] \
  --out-dir .local/screening/<benchmark_id>-smoke

python -u scripts/sota/run_cascade.py \
  --config .local/models.toml \
  --stages frontier-a:1,frontier-b:1 --gates frontier-a,frontier-b \
  --select <benchmark_id> --limit 100000 --jobs 4 --grade-jobs 4 \
  --max-output-tokens 8192 [--judge fast-judge] \
  --out-dir .local/screening/<benchmark_id>

dynbench sota panel --journal .local/screening/<benchmark_id>/stage*.jsonl \
  --panel frontier-a frontier-b --min-attempts 1 \
  --output .local/screening/<benchmark_id>/panel.json
dynbench sota screen --journal .local/screening/<benchmark_id>/stage*.jsonl \
  --frozen-panel .local/screening/<benchmark_id>/panel.json \
  --output .local/screening/<benchmark_id>/screen.json
dynbench sota verify --journal .local/screening/<benchmark_id>/stage*.jsonl \
  --screen .local/screening/<benchmark_id>/screen.json \
  --output .local/screening/<benchmark_id>/verify.json
```

---

## 6. 当前进度与推荐分工包（零冲突并行）

截至当前基线：**74 个已认证基准**（62 T0 + 12 T1，共 80,796 题），**62/62（100%）T0 已完成等价加速优化**（15 条实测加速记录，含答案哈希裁判缓存、解耦长尾流水线与单点熔断隔离），**40 / 62 个 T0 已完成 0%-FN 逐题核查**（累计确认 **74 道**有效 SOTA-Fail：`58 active` 已上线 + `16 hle-upstream candidate` 待签发）。

### 主节点（Docker / KVM / GPU）已完成 / 独占负责（无 Docker 协作者无需重复）
- **已完成 0%-FN 核查（40 个 T0）**：`aa-lcr`、`aa-omniscience`、`aethercode`、`agentif`、`aime-2026`、`arc-agi-2`、`baxbench`、`bbeh`、`bigcodebench`（v2）、`charxiv`、`control-arena`、`devrev-enterprise-bench`、`erqa`、`evmbench`、`facts-grounding`、`forecastbench`、`frontierscience`、`gaia2`、`game-arena`、`hle`、`ifbench`、`imo-proofbench`、`intphys2`、`kernelbench`、`livecodebench`、`loca-bench`、`longmemeval`、`matharena-apex`、`mcpmark`、`mle-bench`、`mmmu-pro`、`multichallenge`、`nolima`、`osworld-g`、`phi-bench`、`schemearena`、`screenspot-pro`、`sol-execbench`、`video-mme-v2`、`vsi-bench`。
- **主节点运行中 & 独占的全部 Docker / KVM / GPU 基准（共 16 个未核查 T0）**：
  - 容器 / SWE / Harbor / 安全 / 工具（12 个）：`swe-bench-pro-upstream`、`swe-rebench-v2-upstream`、`featurebench-upstream`、`livecvebench-upstream`、`hwe-bench-upstream`、`long-horizon-terminal-bench-upstream`、`terminal-bench-4-upstream`、`spreadsheetbench-2-upstream`、`arxivlean-upstream`、`apex-agents-upstream`、`tau2-bench-upstream`、`webarena-pro-upstream`；
  - 桌面 / 移动 KVM（4 个）：`osworld-linux`、`androidworld-upstream`、`waa-windows`、`macagentbench-upstream`。
- **主节点运行中的其余非容器 T0**：`deepresearch-bench-ii-upstream`、`labbench2-upstream`（前 500）、`healthbench-upstream`（前 500）、`vision-deepresearch-upstream`。

### 按宿主机能力拆分：无 Docker 协作者 vs Docker 主节点分工包

#### A. 无 Docker / 纯 API 协作者专属分工（任意 macOS / Linux，零容器、零 KVM、零 GPU）

| 分工包 | 类型 | 基准列表（100% 零 Docker） | 预计题量 | 关键参数与提示 |
| :--- | :--- | :--- | :---: | :--- |
| **Pack A1 · 新认证 T1 科学数学筛选包**（**最优先、零冲突**） | 筛选 + 0%-FN 核查 | `beyond-aime-upstream`（100）<br>`amo-bench-upstream`（50，需 `--judge`）<br>`cmphysbench-upstream`（98，需 `--judge`）<br>`climaqa-upstream`（562，需 `--judge`）<br>`culturalbench-upstream`（1,227）<br>`assaybench-upstream`（1,919） | **3,956** | 全为纯 Python + API，直接 `--jobs 6 --max-output-tokens 16384`；无需 Docker 即可产出首批 T1 SOTA-Fail。 |
| **Pack A2 · 剩余零 Docker T0 与经典 T1 对照筛选包** | 筛选 + 0%-FN 核查 | T0：`browsecomp-upstream`（1,266，需 `--judge`）、`audiobench-upstream`（1,913，需音频 API）<br>T1 对照：`ifeval-upstream`（100）、`omni-math-upstream`（100）、`simpleqa-upstream`（100，需 `--judge`）、`mmlu_pro-upstream`（102）、`supergpqa-upstream`（102） | **3,683** | `browsecomp-upstream` 在内存中 XOR 解密，零容器；音频题在 `models.toml` 声明 `capabilities = ["text", "audio"]` 与 `audio_data_uri = true`。 |
| **Pack A3 · 零 Docker `composed` 新基准批量接入**（289 个就绪公开 T1） | 新基准接入 PR（`onboard/<id>`） | **2026 P1 优先队列**：<br>• 数学推理：`ma-proofbench`、`matharena-brokenarxiv`、`combibench`、`brokenmath`<br>• 科学领域：`physics-yale`、`livemedbench`、`bioprobench`、`chemcotbench`<br>• 多模态/音视频：`cc-ocr-v2`、`holi-spatial`、`lvomnibench`、`revsi`、`audiomarathon`<br>• 安全/评测：`diagsafe`、`reviewbench`、`browsecomp-plus` | 按批认领（每批 3–5 个） | 严选 `kind` 为 `composed` / `mcq` / `math-expr` / `judge-qa` / `instruction-following` 且 `host_needs == []` 的公开基准；全程纯 Python 即可跑通 `bench certify` 与 PR 门禁。 |

> **如何一键确认某基准不需要 Docker？**
> - 已接入基准：查看 `configs/benchmarks/entries/<id>.json` 中无 `host_needs: ["docker"|"kvm"|"gpu"]` 且无 `Dockerfile`；
> - 待接入队列：运行 `dynbench bench queue` 优先选择 `kind=composed` / `math-expr` / `mcq` / `judge-qa` 且不需要代码/系统沙箱执行的基准；凡需 `harbor` / `repo-patch` / `featurebench` / `livecve` / `desktop` / `webarena` / 自定义 `Dockerfile` 的基准统一留给 Docker/KVM 主节点。

#### B. Docker / KVM / GPU 主节点分工（仅限具备 Docker / `/dev/kvm` / GPU 的 Linux 机器）

| 分工包 | 适用机器 | 基准范围 |
| :--- | :--- | :--- |
| **Pack B · 重型容器 / SWE / Harbor / 安全包** | Linux x86_64 + Docker（≥128 GB 磁盘） | 上述 12 个未核查容器 T0 + 待接入 Docker T1（`deepswe`、`airs-bench`、`clawmark`、`exploitgym`、`discoverphysics`、`evo-bench`、`enterpriseclawbench`） |
| **Pack C · 桌面与移动 KVM 包** | Linux x86_64 + `/dev/kvm` + Docker | `osworld-linux`、`waa-windows`、`androidworld-upstream`、`macagentbench-upstream`、`egousebench`（启用 `DYNBENCH_KVM_WARM_POOL=1` 热池提速 42×–867×） |

---

## 7. 成果回传与合入流程

1. **通过 Git PR 提交公开变更**（分支 `onboard/<id>` / `accel/<id>` / `screen/<id>`）：
   - 新接入基准：entry + `benchmarks/<id>/` + certified 记录；
   - 勘误与加速：追加指针记录到 `configs/benchmarks/errata.json` / `configs/benchmarks/acceleration.json`；
   - 判分器修复：修复代码 + 回归测试 + 刷新 certify 记录；
   - 提 PR 前必跑四项门禁：
     ```bash
     python -m pytest -q
     python scripts/ci/check_contracts.py
     python scripts/site/site_sync.py --leak-check site/public/data
     dynbench maintain audit --only-certified --fail-on-issues
     ```
2. **通过私密离线通道回传筛选原始包给主维护者统一归档**：
   - 打包 `.local/screening/<benchmark_id>/` 下的 `stage*.jsonl`、`panel.json`、`screen.json`、`verify.json` 与 `audit.json`（含逐题五查结论与确认 `task_id`），由主维护者统一合入 `sota-state` 并审签发布。
