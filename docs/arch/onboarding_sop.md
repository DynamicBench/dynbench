# 基准接入 SOP

本规范定义人类开发者与 AI Coding Agent 向 DynBench 接入一个新基准的标准操作流程：遵循**一基准一分支**原则，仅修改当前基准专属文件，以 **`dynbench bench certify <id>`** 与 CI 合并门禁作为唯一客观完成标准。

> **权限红线**：接入贡献者与自动化工作代理严禁自行审批 `dynbench review`、发布公开题集、推送主干分支、修改其他基准条目，或将任何 API Key 写入 `.env` 以外的位置。

## 1. 环境准备与路径选择

```bash
git switch -c onboard/<benchmark-id> origin/main
python -m pip install -e '.[data]'
```

DynBench 当前优先维护核心前沿（T0）可执行基准目录，所有原始数据集均通过按需配方（`data_recipe`）下载至本地 `data/benchmarks/`，不向 Git 仓库提交庞大原始载荷。请根据上游数据结构选择最简洁的接入路径：

| 基准特征 | 推荐路径 | 说明 |
| --- | --- | --- |
| 位于 Hugging Face / GitHub / HTTPS 的标准表格或 JSONL（含题面、参考答案/选项/单测/图片） | **A. 自动 Intake 流水线** | 由 `dynbench intake` 探测结构、草拟声明式映射、自动转换并校验 |
| 已有可组合部件覆盖的多模态、多轮、工具/MCP、Sidecar、Harbor 或自定义规则基准 | **B. 声明式组合（`composed`）** | 零新增题型代码，直接编写 `composition` 声明与 `data_recipe`（见 [声明式组合题型](composable_tasks.md)） |
| 需要全新执行或判分逻辑（例如独立沙箱或新桌面适配器） | **C. 新增题型插件** | 在 `src/dynbench/benchmarks/kinds/` 实现 `TaskKind` 子类并补充单元测试 |
| 已接入基准的上游发布新版本（`maintain daily` 提示 `review_required`） | **D. 上游版本重锁** | 针对新 `revision` 重建切片、更新 `source.json` 并重新执行认证 |

## 2. 四种标准接入路径

### 路径 A：自动 Intake 流水线

适合结构清晰的问答、选择题、数学、单测代码与图文单选数据集：

```bash
# 1. 注册上游候选地址
dynbench intake register <hf://datasets/owner/name | git+https://github.com/owner/repo | https://.../file.jsonl>

# 2. 自动探测、生成声明式映射、转换并执行离线校验与对照
dynbench intake run <candidate> --config .local/models.toml --agent <fast_model> [--judge <judge_model>]

# 3. 查看暂存状态、映射定义与检查详情
dynbench intake show <candidate>
```

- 结果为 `staged` 时，检查 `<state>/intake/work/<candidate>/benchmark/` 下的生成产物，将基准 ID 重命名为规范 `<id>` 并提交构建/映射配方以便后续重锁。
- 结果为 `needs_review` 时，根据诊断原因手工补充映射并用 `--mapping mapping.json` 重跑；若现有映射词表无法表达，则转入路径 B 或路径 C。
- 若上游混合了多种答案形态，优先只抽取现有判分器能够准确判定的子集，并在 `source.json` 中显式写明筛选规则与丢弃数量。

### 路径 B：声明式组合与按需数据配方（推荐）

绝大多数前沿基准均可零代码通过 `task_kind: "composed"` 接入：

1. **编写按需拉取配方与构建脚本**：在 `scripts/data/` 提供只读取不可变 `revision` 与 SHA-256 锁定文件的构建脚本，或在条目中声明 `data_recipe`（`provider: "hf-dataset" | "asset" | "script"`）与 `license_policy`（`permissive` | `copyleft` | `pointer_only` | `gated`）。
   - 对于非商用或未声明许可的数据集（`pointer_only`），仓库内的 `tasks.jsonl` 仅保存任务 ID、上游定位与 SHA-256 哈希，严禁入库原始题面与长文本答案，运行时按需水合。
2. **创建单基准配置文件 `configs/benchmarks/entries/<id>.json`（`dynbench-benchmark/v1`）**：

```json
{
  "schema": "dynbench-benchmark/v1",
  "catalog": {
    "benchmark_id": "<id>",
    "task_kind": "composed",
    "provenance": "upstream",
    "tasks": "benchmarks/<id>/tasks.jsonl",
    "source": "benchmarks/<id>/source.json",
    "data_recipe": {
      "provider": "hf-dataset",
      "uri": "hf://datasets/owner/name",
      "revision": "<pinned-commit-sha>",
      "license_policy": "permissive"
    },
    "composition": {
      "inputs": {},
      "interaction": {"type": "single"},
      "answer": {},
      "grader": {}
    },
    "default_limit": 10,
    "tags": ["upstream", "<area>"]
  },
  "upstream": {
    "family": "<project>",
    "location": "hf://datasets/owner/name",
    "observer": "hf-dataset",
    "adapter": "pinned-slice",
    "license": "<SPDX>"
  }
}
```

- `observer` 支持 `hf-dataset`、`git-remote`、`https-file` 与 `directory`；`upstream.adapter` 统一使用已注册的 `pinned-slice`（严禁填写未注册的自定义 adapter 名导致维护工作流阻塞）。
- `source.json` 必须完整锁定不可变 40 位 `revision`（或文件 `sha256`）及资产哈希（支持 `files`、`asset_file`/`asset_sha256`、`asset_files`、`upstream_files`、`shards`、`parquet_path`/`parquet_sha256`、`assets`）；容器或虚拟机类基准须额外锁定 OCI digest 清单（如 `image_digests_file`、`image_pins_file`、`base_image_pins` 或 Harbor `pin_slice` 产出的 `@sha256:` 不可变 digest），绝不使用可变镜像 tag。
- **执行环境从简原则（`none → nondocker-sandbox → docker → kvm`）**：接入新基准时按统一四级环境阶梯选取最轻可行层——纯 API/规则基准不声明容器需求；仅需隔离工作区与 Python/工具运行时的基准优先对接通用非 Docker 沙箱接口，而非默认绑死重型 Docker 镜像；绝不依赖外部 Harbor 运行时（仅做格式解析，执行统一走 DynBench 自有沙箱/容器层）。
- **双轨裁判模型分级（必填 · `configs/benchmarks/judge_policy.json`）**：凡声明 `roles.judge` 的基准，接入时必须调研上游论文/代码是否约束裁判模型，并在 `configs/benchmarks/judge_policy.json` 中显式归类为以下两类之一：
  1. **`equivalence_checker`（等价核验回退 / Check Model 占位符）**：题目有明确标准答案，裁判仅弥补字符/正则匹配不足，确认事实或符号等价；不绑定单一上游商业模型，评测时统一选用足够强且**非同家族自判**的通用 Check Model（如 `qwen-plus`、`deepseek-v4.1-flash`、`gemini-4-hydrogen`）；
  2. **`rubric_scorer`（主观打分 / 多维 Rubric / 监视器 Value Model）**：裁判按多维细则打分或监视轨迹，其校准直接决定基准得分；必须登记 `official_judge_models`，正式评测与榜单须对齐官方裁判模型，严禁静默替换混算。

### 已注册题型矩阵（`TaskKind` Registry）

接入前先通过 `dynbench bench kinds` 或 `configs/capabilities.json` 确认可复用的内置题型（当前共 19 个注册 `TaskKind`）：

| 题型分类 | 注册 `TaskKind` | 典型适用场景与运行时 |
| --- | --- | --- |
| **声明式组合（首选）** | `composed` | 单/多轮文本、图像、音频（`audio`）、视频帧（`video`）、工具调用/MCP、Sidecar 服务、算子优化与裁判/规则组合判分 |
| **交互式容器与代码仓库** | `harbor`, `repo-patch`, `livecve`, `featurebench`, `phibench`, `webarena`, `swe-patch`, `terminal` | 容器沙箱多轮 Shell/浏览器/补丁评测（`repo-patch` 跨语言补丁、`livecve` CVE 复现与修复、`featurebench` 特性级任务、`phibench` 工具链/环境构建、`webarena` WebArena-Pro 容器栈） |
| **4-OS 桌面虚拟化** | `desktop` | 统一支持 Linux KVM（OSWorld-Verified）、Windows 11 KVM（WAA）、macOS KVM Path B（MacAgentBench）与 Android AVD/KVM（AndroidWorld）四类 OS 桌面环境 |
| **代码单测沙箱** | `code`, `code-numpy` | 无网 Docker 隔离执行 Python/NumPy 单测 |
| **基础规则与裁判题型** | `mcq`, `mcq-image`, `math`, `math-expr`, `instruction-following`, `judge-qa`, `livebench-reasoning` | 标准选择题、图文单选、数学等价、指令遵循与经典裁判问答 |

### 路径 C：新增共享题型插件

仅当 `composed` 现有部件无法表达新的执行环境或判分语义时，才新增题型插件：

1. 在 `src/dynbench/benchmarks/kinds/` 下新增 `TaskKind` 子类，必须同时实现答案隔离校验、完整 `controls`（正/负/含糊作答对照）与官方评分器对齐（优先锁定并移植上游评分器）。
2. 在 `src/dynbench/benchmarks/kinds/__init__.py` 注册新题型，并运行 `dynbench schema export` 同步更新 `configs/capabilities.json`（这是新增题型时唯一允许修改的共享文件）。
3. 编写基于模拟模型与模拟 Docker 的离线单元测试，确保 `python -m pytest -q` 全绿。

### 路径 D：上游版本重锁与定期维护节律

当上游数据集、评测脚本或镜像依赖更新后，按以下固定节律与重锁规范执行：

1. **周度巡检（Weekly Fingerprint & Upstream Drift Sweep）**：运行 `dynbench maintain daily --registry configs/sources.json` 与零成本只读维护审计命令：

```bash
dynbench maintain audit --only-certified --fail-on-issues
# 可选：--all-catalog（全目录核查）、--sota-state-dir <path>、--stale-days 90
```

该命令封装 `dynbench.maintenance.build_maintenance_plan`（严格 `paid_model_calls == 0`），以结构化 JSON 输出全部已认证基准的 `source.json` 上游漂移、OCI 镜像清单哈希、`configs/benchmarks/certified/*.json` 指纹一致性及 SOTA-Fail 状态队列；配合 `--fail-on-issues` 可在存在 P0/P1 问题时以非零退出码直接阻断 CI/Cron。
2. **上游重锁操作**：使用原构建脚本针对新不可变 `revision` 重建切片，同步更新 `benchmarks/<id>/source.json`、`data_recipe.revision` 与受影响的 OCI digest 清单，重新执行第 3 节的认证门禁，并在提交说明中写明上游变更内容（新增题目、修正答案、题量变化）。
3. **季度目录剪枝（Quarterly T0/T1/T2 Inventory Pruning）**：按季度复盘 `configs/inventory.json` 与 `configs/benchmarks/tracker.json` 中的 T0/T1/T2 基准分层，淘汰饱和或失活基准，并对超期（默认 > 90 天）认证记录安排抽样复核刷新。
4. **修复后归档与干净重跑协议（Post-fix Archive + Clean Re-run）**：凡修复评分器、答案提取器、镜像依赖或重锁上游版本后，必须先归档修复前的旧评测日志与缓存，再使用全新的 `--cache` 盐值与干净日志路径重新执行冒烟与评测，严禁将修复前后的结果行混算。

## 3. 认证门禁（`dynbench bench certify`）

在基准文件全部定稿后，执行认证命令并保存认证记录（之后若再改动基准文件会导致指纹过期，需要重跑）：

```bash
# 1. 免费离线全检（目录契约、哈希锁定、答案隔离、无模型对照）
dynbench bench certify <id>

# 2. 带小样本真实冒烟的完整认证并落盘记录
dynbench bench certify <id> \
  --config .local/models.toml \
  --models <fast_model> \
  [--judge <judge_model>] \
  --limit 2 \
  --output configs/benchmarks/certified/<id>.json
```

认证记录仅包含文件指纹（entry / tasks / source 的 SHA-256）、冒烟模型名、检查结果与日期，绝不写入任何密钥或原始回答。

放行要求：状态必须为 `pass`，或所有 `skipped` 项均符合以下允许范围：

| 检查项跳过情况 | 是否允许 |
| --- | --- |
| 裁判型基准跳过 `controls` | 不允许：最终认证必须显式传入 `--judge` |
| 桌面型基准跳过 `controls` | 仅当当前宿主机缺少对应桌面虚拟化后端时允许，须在 PR 说明中注明 |
| 跳过 `upstream` 检查 | 仅允许 `provenance` 为 `authored-fixture` 或 `ported` 的条目 |
| 跳过 `smoke` 检查 | 不允许：最终认证必须完成小样本真实冒烟（默认 2 题；长推理数学题建议显式调大 `--max-output-tokens` 避免截断） |

对于耗时的终端 / SWE / Harbor 基准，可使用 `--controls-limit N` 对对照题量做抽样并在报告中写明抽样数。

## 4. 本地回归与 PR 合并门禁

提交前只纳入当前基准专属文件（`benchmarks/<id>/`、`configs/benchmarks/entries/<id>.json`、`configs/benchmarks/certified/<id>.json`、对应构建脚本，以及路径 C 的题型代码与单测），禁止修改 `configs/benchmarks/catalog.json`、`configs/sources.json` 或其他基准文件。

运行全套本地校验与合并门禁：

```bash
python -m pytest -q
python scripts/ci/check_contracts.py
python scripts/ci/certify_changed.py --base origin/main
dynbench maintain audit --only-certified --fail-on-issues
```

CI 会在每个 Pull Request 上无密钥重跑 `scripts/ci/certify_changed.py`：对所有新增或修改的基准核验离线契约、认证记录完整性及文件指纹一致性。PR 说明应清晰列出：认证记录状态、题量与筛选规则、许可策略、未覆盖的宿主机检查项及冒烟调用次数。

## 5. 多 Agent 并行接入与队列分发

`configs/benchmarks/tracker.json` 维护待接入与追踪中的基准元数据，`dynbench bench queue` 自动计算就绪任务与需优先建设的共享题型：

```bash
dynbench bench queue --only ready --priority 1   # 列出可立即并行接入的就绪基准
dynbench bench queue --only kinds                # 按解锁基准数量排序列出待建共享题型
```

- **单基准并行隔离**：每个编码智能体领取一个 `ready` 基准及独立分支，调用内置 `add-benchmark` 技能（单一真相源位于 `skills/add-benchmark/SKILL.md`，已同步至 Claude Code / Codex / Antigravity / Cursor）。
- **共享文件由维护者统一合入**：并行工作代理不直接编辑 `tracker.json`、`inventory.json` 或 `configs/i18n/en.json`，而是在交回报告中提供建议条目，由维护者在合入时统一更新并验证站点同步。
- **验收晋升**：完成 `bench certify`（L1）后，随着覆盖率运行（`scripts/data/build_coverage.py`，L2）、独立评审代理抽查（L3）及维护者人工复核（L4，写入 `configs/benchmarks/reviews/<id>.json`），基准状态会在站点的交互式[接入矩阵](https://dynamicbench.github.io/dynbench/benchmarks/)中自动更新。完整三阶段验收标准见 [三阶段验收 SOP](verification_sop.md)。
