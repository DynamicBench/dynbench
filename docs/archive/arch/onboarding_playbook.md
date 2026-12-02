# Benchmark 可扩展接入经验手册（Scalable Onboarding Playbook）

本手册沉淀 DynBench 在 **894 个基准**全网调研、多波次并行接入（Wave 1–10）与多轮审查闭环中验证过的高复用架构模式与避坑准则，供人与子代理在执行 [接入 SOP](onboarding_sop.md) 与 [全链路自维护 SOP](lifecycle_sop.md) 时直接复用。

---

## 1. 两层通用环境架构：三大 OS Base + 声明式 Toolchain Overlay

接入新领域基准（如 Lean 4、Coq、Verilator/RTL、CUDA、RDKit、Playwright）时，**原则上不要为每个语言或领域重写专用 Python `TaskKind`**，而是遵循两层复用模型：

| 层级 | 组件 | 适用场景 | 典型代表 |
| :--- | :--- | :--- | :--- |
| **L1：通用 OS Base** | Linux 固定容器基础层（`benchmarks/script-grader`、`linux-container`）、Windows 精简层（`win-lite` / `win-official`）、macOS 原生层（`macos-tart` / `macos-qemu`） | 决定隔离边界、网络策略（`--network none`）、资源配额与对齐门禁（`dynbench env align`） | `python@sha256:...`、OSWorld Linux Container、tiny11、Tart macOS |
| **L2：声明式 Toolchain Overlay** | 基于 L1 镜像通过轻量 `Dockerfile.<toolchain>` 扩展（按 digest/context 哈希锁定），配合 `composed` 的 `script` / `program` / `agent` 或 `harbor` 接入 | 任何领域编译器、证明器、仿真器或库依赖 | `benchmarks/script-grader/Dockerfile.lean4` + `benchmarks/overlays/lean4/lean_grader.py` |

### 典型案例：Lean 4 形式化证明（替代 `new:lean-proof`）

- 镜像：`benchmarks/script-grader/Dockerfile.lean4`（基于固定 Linux base 安装固定 `elan` + Lean 4 toolchain，并将 `GRADER_MEMORY` 提升至 `8 GiB` 以适配 Lean 虚拟内存映射）；
- 验证器：`benchmarks/overlays/lean4/lean_grader.py`（`composed` `grader.type = "script"` 直接复用）：
  1. 先剥离单行/嵌套块注释，再做静态反作弊审计（拦截 `sorry`、`admit`、`axiom`、`unsafe`、`implemented_by`、`extern`、`native_decide`、`debug.skipKernelTC`）并核对 `theorem_header` 未被模型篡改；
  2. 追加 `#print axioms <theorem_name>` 并在 `--network none` 容器内调用 `lake env lean` / `lean`；
  3. 解析公理依赖白名单，仅允许 `{propext, Classical.choice, Quot.sound}`，拦截任何隐式 `sorryAx` 或 `Lean.ofReduceBool`。
- 收益：一次性解锁 **23 个** Lean 4 基准（`MiniF2F`、`PutnamBench`、`FormalMATH`、`DeepSeek-ProverBench`、`IMO-LeanProofBench`、`FATE`、`CombiBench`、`ArXivLean`、`MA-ProofBench`、`miniCTX-v2`、`Verina`、`StochBench` 等），零新增 `TaskKind` 代码。

---

## 2. 路径与 `task_kind` 选型矩阵

| 基准特征 | 首选 `task_kind` / 路径 | 说明 |
| :--- | :--- | :--- |
| 单轮/多轮文本、图像、音频、表达式、Rubric/Pairwise 裁判、自定义 Python/Lean 验证脚本、MCP/受控 Web 工具 | **`composed`（Path D）** | 覆盖 60%+ 基准；原生支持按 sha256 懒拉取远程大资产与 hash-only 合规切片 |
| 纯 Git 仓库 `unified diff` 补丁 + 上游单测脚本 | **`swe-patch`（Path B）** | 兼容官方镜像与原生对齐重建（`--env-profile auto/lite/official`） |
| 需独立容器/多服务 `docker compose`/真实 DB/GPU/EDA/攻防靶场/交互终端 | **`harbor`（Path B）** | 支持 `--harness` 容器注入与独立 verifier 镜像隔离 |
| 需真实桌面窗口、截图观察与键鼠 GUI 操作（Linux/Windows/macOS） | **`desktop`（Path B）** | 优先走已等价对齐的 `linux-container`/`macos-tart`/`win-lite` |
| 小型开源标准 MCQ / 数学 / 简单代码文件（<64 MB 且许可宽松） | **`intake`（Path A）** | 自动映射 + `validate` + `controls` 暂存 |

---

## 3. 分领域接入经验与高频避坑清单

### 3.1 数学、形式化证明与前沿科学
1. **符号等价与长推理预算**：数学表达式判分（`expr`）在区间、单位、渐近式、多子句答案上易误判，接入前务必人工抽检 5 题跑 `bench controls`；对 Olympiad/研究级数学与科学题，`max_output_tokens` 需设为 `>= 16384`，否则易因截断（`output_truncated`）造成假失败。
2. **形式化证明防作弊**：禁止只看 `lean` 退出码 0——必须同时做注释剥离后的静态审计、定理声明保真检查与 `#print axioms` 白名单检查，并在 `bench controls` 中包含 `sorry` 与篡改定理头的负对照。
3. **医学与科研 Rubric 判分**：优先使用原子化加权检查项（`rubric-judge`）并用人类标注集（如 `IMO-GradingBench`）做裁判校准；医学诊断类需做 UMLS/HPO/ORPHA 同义词归一化；严禁使用无真值的 `test` split 或混入 `train` split。
4. **科学多模态与非 Parquet 仓库**：部分 HF 科学集以 `.zip`/`.tar` 发布导致 HF API 返回 `rows=0`，应走 `composed` 资产解压并固定 sha256；分子/晶体结构题用 `script` 判分调用 RDKit canonical SMILES 或 `pymatgen.StructureMatcher`。

### 3.2 代码、SWE、系统、硬件与网络安全
1. **防历史泄漏与双阶段隔离**：容器构建或启动前必须清除未来 commit/tag/reflog；测试补丁与 PoC 漏洞验证脚本只能放在只读评测阶段挂载，绝不进入 agent 工作容器。
2. **功能 + 安全双门控**：漏洞修复与安全编码类基准（`SEC-bench`、`PatchEval`、`BaxBench`、`CWEval`）必须同时通过「功能测试通过」与「PoC/安全检查不再触发」，避免模型通过删除整段功能绕过漏洞检测。
3. **离线依赖与架构标注**：Maven（`~/.m2`）、npm、cargo、Python wheels、EDA 工具（`iverilog`/`verilator`/`yosys`）需预烘焙进 `@sha256` 固定镜像；对 `x86_64` pwn/ASan/性能基准与独占 GPU 核函数基准（`ComputeEval`、`TritonBench`、`SWE-Serve`），必须在 entry 中显式声明 `host_needs`（`x86_64`/`kvm`/`gpu`），禁止在 ARM64 模拟或共享 GPU 上报告加速比指标。

### 3.3 Agent、GUI、浏览器、MCP、办公与具身智能
1. **动态网页漂移 vs 确定性复现**：回归评测优先选择自托管确定性网站克隆（`REAL`、`WebChoreArena`）或离线检索语料；对真实互联网任务使用 `compose/web.py` 的 `record|replay` 模式固化 HTTP 证据，遇反爬/CAPTCHA 统一标为 `passed: null`（`environment_error`），不计为模型失败。
2. **GUI 静态定位与动态 VM 分层**：将零 VM 静态坐标定位切片（`ScreenSpot-v2`、`UI-Vision`、`MMBench-GUI`）与完整 OS 交互（`desktop`）解耦；动态 GUI 需等待渲染稳定（UI-settle）再截屏。
3. **MCP 侧车与多轮用户模拟器**：超过 30 个工具的 MCP 基准（`LiveMCPBench`、`MCPMark`）需按任务重置状态并固定工具列表顺序；含用户模拟器的基准（`τ²-bench`、`AgentClinic`）必须在 `sota panel` 中冻结模拟器模型指纹、设 `temperature=0`，并用 `k=3..5` 报告 `pass^k` 一致性。
4. **办公交付物两阶段判分**：Excel/Word/PPT 交付物先经无头 LibreOffice 重算公式并提取单元格/样式（`office_render.py`），再结合状态 diff 与 Rubric 视觉/内容裁判。
5. **具身智能两档接入**：Tier-1 纯 VLM/代码推理具身基准（`ERQA`、`OpenEQA`、`PhysBench`、`Video2World`）可直接走 `composed` 接入；Tier-2 重物理引擎仿真器（`ManiSkill3`、`RoboTwin`、`BEHAVIOR-1K`）通过标准 VLA/Harbor 外部 Harness v2 协议解耦。

### 3.4 多模态、音视频、长上下文、多语种与安全
1. **大体积媒体资产与确定性视频抽帧**：超过 50 MB 的图像/视频/音频不得入库，全部通过 `<state>/assets/<sha256>` 懒加载；视频抽帧参数（`fps`、`num_frames`、分辨率、解码器、字幕开关）必须写入 `composition` 并计入 `composition_sha256`；对易失效的 YouTube 链接优先绑定 HF 官方镜像压缩包。
2. **原生音频 vs ASR 级联严格隔离**：音频先经固定 `ffmpeg` 标准化为单声道 PCM/FLAC，严禁在同一个 frozen panel 中混放「原生 `input_audio`」与「ASR 转写级联」成绩。
3. **长上下文截断归因与分阶段记忆指标**：超过模型上下文窗口的请求记为 `unscored`（而非 `fail`）；Agent 记忆基准分别记录写入、更新、检索与冲突消解阶段得分。
4. **安全双指标与许可合规**：安全评测必须成对报告攻击成功率（ASR）与过度拒答率（FRR，如 `OR-Bench`/`FalseReject`）；对含敏感攻击载荷或 `CC-BY-NC`/未声明许可数据集，强制 **hash-only** 提交（只提交 ID 与 sha256），绝不向仓库写入原始题面或有害原文；对混合 train/eval 上游仓库，严格限定只切取官方 `eval`/`test` split。

---

## 4. 千级规模可持续演进清单

- **发现去偏**：定期执行 `dynbench discover --sites all --hf-sort both --since-year 2025 --include-gated --stage-tracker`（双表 URL+名称去重，消除老基准热度偏置）。
- **单文件隔离与零冲突并发**：每个已接入基准独占 `configs/benchmarks/entries/<id>.json`、`benchmarks/<id>/` 与 `configs/benchmarks/certified/<id>.json`，多人/多代理可完全并行接入。
- **动态分片站点与可迁移发布**：WebUI 通过 `site/public/data/` 分片 JSON + 懒加载单题详情承载千级基准，构建 < 2s；通过 `scripts/site/publish_pages.py`（支持任意 `SITE_URL`/`SITE_BASE` + 强制 `--leak-check`）既可发布到独立公开 Pages 镜像，也可零改动切换回主仓库 GitHub Pages。
