# 产品与推进计划

最近更新：2026-11-10。补充 [goal_plan.md](../archive/roadmap/goal_plan.md) 的 M0–M6：goal_plan 讲研究目标（SOTA-Fail / Evolving），
本文讲交付物和推进顺序。两者是一回事的两面：为了构造 SOTA-Fail 集，我们本来就要接入大量 benchmark，
这些接入本身就是一个可交付的 **benchmark 组合包**。

## 一、最终交付物

`pip install dynbench` 之后，用户（或用户的 agent）可以：

1. **选 benchmark**：搜索、浏览、多选（TUI 和非交互 CLI 两种入口）。
2. **配模型**：输入 API URL + key，包扫描 `/models` 并逐个实测哪些模型真能调用、能看图、能调工具，用户勾选。
3. **补角色**：选好 benchmark 后，告诉用户需要哪些模型角色（被测模型、LLM judge、奖励模型），缺的必须补上才能运行。
4. **选 harness**：直接 API、内置 agent loop，或按我们的接口接入自己的 agent（容器协议 `harness/v1`、注入协议
   `dynbench-injected-harness/v1`、MCP）。Codex / Claude Code 是内置选项。
5. **一键运行**：包自动下载并校验数据（sha256 固定）、拉取或构建镜像（digest 固定）、启动判分环境、跑评测、出报告。
   用户不用自己装各 benchmark 的依赖。
6. **API 服务**：`dynbench serve` 提供本地 HTTP API（列 benchmark、提交运行、查进度和结果），同时作为 MCP 服务给 agent 用。
7. **agent 可用**：仓库和包里都带 skill 文档与 MCP 工具，agent 能替用户完成安装、配置、运行和解读结果。

## 二、分层

| 层 | 职责 | 现状 |
|---|---|---|
| benchmark（题型插件 + 目录条目） | 来源与版本固定、prompt、判分 | 20 个条目、12 种题型 |
| 环境（镜像 / 容器 / 桌面虚拟机） | 任务环境与判分环境，默认无网络 | 有；缺预构建多架构镜像发布、按架构调度 |
| 模型（endpoint / 网关） | direct、ModelRouter、magpie；每次运行签发临时 key | 有；**扫描与能力探测已加** |
| harness（谁在用模型） | 单次 API、内置 agent loop、外部容器 agent、注入到任务容器的 agent、MCP | 外部容器已有；**注入已加**；MCP 未做 |
| 判分（规则 / 代码 / 裁判 / 奖励模型） | 规则与 Docker 代码判分；SimpleQA 用 LLM judge | judge 是全局一个；缺按 benchmark 声明角色、RM 服务 |

### LLM judge / 奖励模型 / 二级判分

很多 benchmark 是"规则 + 二级判分"：先用规则抽取，失败或开放题再交给 judge / RM。统一做法：

- **在 benchmark 条目里声明角色**：`roles: {judge: {protocol, recommended, prompt_ref}, reward_model: {...}}`。
  运行时由用户的模型配置填上，缺了在付费调用前报错（`setup` 已能识别 judge 缺失）。
- **两种部署**：
  - endpoint 模式：judge / RM 是一个模型 endpoint，和被测模型走同一网关。结果行记 judge 模型、prompt 哈希和原始判定。
  - 容器模式：judge / RM 打包成独立 Docker 服务（如本地 RM），用 `gateway-only` 网络接到判分容器；
    需要在工作环境里打分的 agent 任务，也可以把它注入任务容器。
- **可追加重判**：换 judge 只新增判定记录，不覆盖旧记录。judge 回复也进响应缓存，重判时不重复付费。

## 三、阶段计划与验收条件

状态：✅ 已完成并验证 · 🟡 部分完成 · ⬜ 未开始

### 阶段 A：本地跑通
- ✅ 同步测试机进度，合并到 main；code review 修复 SWE 评分 bug（补丁打不上被记为"未评分"）。
- ✅ arm64 / Docker Desktop 兼容：numpy wheel 的 arm64 哈希、containerd 镜像存储下 `name@id` 引用解析、wheel 重新下载、构建报错信息。
- 🟡 gpt-5.6-sol 本机实测：文本 6 个 benchmark 28/30，代码 / 裁判 / 图像 4 个 16/20；Terminal-Bench 待镜像构建完成。
  gpt-6.1-terra 网关侧对所有 prompt 返回 "prompt flagged"，恢复后重跑。
- ✅ SWE-bench 在 ARM 主机上本机运行：官方 x86_64 镜像经 Docker amd64 模拟运行（`--platform linux/amd64`），
  命令和测试的墙钟上限按倍数放宽，结果行记 `emulated`。Apple M2 实测：controls 4/4（金标补丁通过、空补丁失败），每题判分 3–5 s。
- 🟡 **A6 环境内化：原生自建、对齐官方**（SWE-bench ✅：2 个实例原生 arm64 与官方完全对齐）。原则：任务环境最终都在本机架构上原生构建，按官方配方，并逐项和官方环境对齐；
  只有对齐检查通过的原生镜像才默认使用，否则退回官方镜像（必要时模拟）。三步：
  1. 读官方环境：OS 版本、语言运行时的确切版本、包清单（`pip freeze` / `conda list` / `dpkg`）、仓库 tree 哈希。
  2. 原生重建：用官方自己的配方（SWE-bench：`swebench` 4.1.0 `make_test_spec(arch=...)`，arm64 与 x86_64 只差基础平台和
     Miniconda 安装包），再加一层把包版本钉成官方清单；环境层按 env key 共享，后续实例只需构建实例层。
  3. 对齐验证：清单一致（OS、Python、pip、仓库 tree），并且金标补丁和空补丁在两种镜像上每个决定性测试的状态都一致。
  对齐记录写在 `<state>/images/swe-native.json`，结果行记 `image_source`（`native-aligned` / `official`）。
  `--swe-images auto|official|native` 控制选择。网络受限的主机用 `DYNBENCH_BUILD_PROXY` / `DYNBENCH_BUILD_NO_PROXY` /
  `DYNBENCH_APT_MIRROR`，构建记录里写明用了哪些。
  同样的模式随后用于：Terminal-Bench（上游 Dockerfile 已在本机原生构建，补清单对比）、Linux 桌面容器（见 A5）。
- 🟡 **A5 桌面 benchmark 本机运行（跨平台后端）**（Linux 容器后端 ✅：M2 上 OSWorld controls 20/20、模型 4/5；macOS / Windows 待做）。现在的桌面层是"Docker 容器里跑 QEMU + KVM"，只能在 Linux x86 + KVM 上跑；
  Apple M1/M2 的 Docker Desktop 没有 `/dev/kvm`（嵌套虚拟化要 M3 以后）。用户用什么平台都要能跑，所以按主机选后端：
  - Linux + KVM：现有后端不变。
  - macOS（Apple Silicon）：macOS 客户机用 Virtualization.framework（`tart`），是真 macOS，比 docker-osx 更接近真实用户环境；
    Linux 客户机用 OSWorld 官方的 VMware Fusion arm64 镜像（或 `tart` 的 arm64 Ubuntu）。
  - Windows 客户机：x86 主机用现有 dockur/KVM 或 Hyper-V；Apple Silicon 上只能是 Windows on ARM（WAA 任务需逐个确认兼容）。
  - 截图和输入：KVM 后端走 QMP；其它后端走 VNC（tart、VMware 都提供）或 OSWorld 客户机内的服务，结果行记录用的是哪条通道。
  - 最终每种主机都要支持，按主机自动选后端（检测 KVM / HVF / Hyper-V、架构）；结果行记 `vm_backend` 和输入输出通道。
  - Linux 桌面还要有**容器后端**（不需要虚拟机，原生架构，所有主机通用）：按 A6 的方式从 OSWorld 官方 VM 镜像读出软件清单
    和客户机服务，在容器里重建同样的应用和服务，用 OSWorld 自带的正负对照验证对齐后再使用。
  验收：本机（M2）上 OSWorld Linux 和 macOS 移植任务各 3 题的负对照、正对照全部正常，再跑真实模型。

### 阶段 B：可交付的包（产品主线）
| 项 | 状态 | 验收 |
|---|---|---|
| B1 打包：wheel 带 catalog / 任务 / schema；checkout 外数据写到 `~/.cache/dynbench` | ✅ | 全新 venv `pip install` wheel，在任意目录 `bench search`、`models scan`、`bench run` 真实跑通（已验证） |
| B2 模型扫描 `dynbench models scan` | ✅ | 真实端点：gpt-5.6-sol 判为 text/image/tools 可用，gpt-6.1-terra 判为 `upstream_policy_refusal` |
| B3 benchmark 搜索与需求检查 `bench search`、`setup` | ✅ | 列出角色（judge）、主机需求（docker / x86_64 / kvm）、模型能力缺口 |
| B4 TUI `dynbench setup` | 🟡 | curses 多选已有；待真实终端里人工走一遍，再补"选 harness"和"直接开跑"两步 |
| B5 `env pull`：按所选 benchmark 预拉镜像和数据，失败时给出原因 | ✅ | 新机器上一条命令把所选 benchmark 准备好，`bench run` 不再触发下载 |
| B6 harness 注入（M2） | 🟡（mini-agent、Codex 在 Terminal-Bench 实测通过；待 Claude Code bundle 与网关 key 实测） | 注入、健康检查、凭证隔离、计时、记录已完成并有测试；待在 Terminal-Bench 上用 mini-agent 真实跑通，再做 Codex / Claude Code bundle |
| B7 judge / RM 角色统一 | 🟡 | 条目声明角色；SimpleQA 改用声明式角色；judge 回复进缓存；RM 容器模式有一个可运行示例 |
| B8 `dynbench serve`：HTTP API + MCP | ✅ | agent 只通过 MCP 完成 search → setup → run → 读结果 |
| B9 agent 设置：`AGENTS.md`、skill 文档（安装、配置、运行、添加 benchmark） | 🟡 | 一个没看过仓库的 agent 照着 skill 在新机器上跑通一个 benchmark |
| B10 发布流程：版本号、changelog、PyPI / OCI 身份 | ⬜ | 需要维护者确认后再做 |
| B11 本地控制台 `dynbench console`（[console.md](../arch/console.md)）：开发进度、接入漏斗与看板、分发 worker 实时日志、评测运行，只读、每 5 秒刷新；站点上同一页面显示构建时快照 | ✅ | 用真实 `.local`（wave-6 的 12 个 worker、5 个历史轮次、8 个运行）实测：五个分区在浅色 / 深色、中文 / 英文下都显示真实数据；日志与报告已去密钥；静态构建通过泄漏检查 |

### 阶段 C：评测加速
| 项 | 状态 | 验收 |
|---|---|---|
| C1 响应缓存（`--cache SALT`）：按请求 + attempt salt 复用，命中标记、不计费用 | ✅ | 同一轮跑两次：38 s → 0.13 s，6/6 命中，第二次用量为 0 |
| C2 并发执行：按模型限流和 Docker 资源并行跑题，结果写入顺序固定 | ✅ | 30 题文本题墙钟时间至少降到 1/4，结果与串行逐行一致（实测 1179 s → 93 s） |
| C3 容器复用：同一判分镜像批量判多题，而不是一题一个容器 | 不做（已测量） | Apple M2 实测每题判分约 0.2 s，其中容器启动约 0.18 s；复用最多省约 0.15 s/题，远小于模型延迟（秒级），且会破坏"每个提交一个全新容器"的隔离。`--jobs` 并行已覆盖判分耗时 |
| C4 镜像与精简环境优化（[lite_environments.md](../arch/lite_environments.md)）：精简 OS/容器档位（tiny11 `win-lite`、OSWorld Linux 容器、原生 SWE 重建、Harbor 预构建 digest 复用）与等价对齐门禁（`dynbench env profiles`、`--env-profile auto/lite/official`） | 🟡（档位注册表、对齐门禁、`env profiles` CLI 与单元测试已落地；`win-lite`/`linux-container`/`swe-native-aligned` 已实机验证，待补齐对齐记录持久化与多架构统一构建） | 精简环境经清单+正负对照等价验证后才由 `auto` 启用，资源与启动加速有记录 |
| C5 按架构调度：x86-only 任务派到远端 x86 主机 | ⬜ | 在 Mac 上提交的 SWE-bench 任务在远端 x86 测试机执行并回收结果 |
| C6 供应商 prompt cache 适配（Anthropic `cache_control`、OpenAI 前缀缓存） | ✅ | 多轮 agent 任务的缓存命中 token 被记录 |
| C7 推理档位与判分器提速：`models.toml` / CLI `reasoning_effort` 配置与常驻 `math-verify` 符号判分子进程 | ✅ | 不同 `reasoning_effort` 产生独立指纹不混入面板；`math-expr` 400 题对照从 10+ 分钟降至 35.9 s，全量 pytest 降至 ~35 s |

### 阶段 D：benchmark 收集与维护
| 项 | 状态 | 验收 |
|---|---|---|
| D1 已接入 benchmark 的上游版本跟踪（`maintain daily`） | ✅（已有） | 上游出新版本后下一次运行能发现，只对变化部分排队 |
| D2 新 benchmark 发现：HF、GitHub 起步，后续加 arXiv / 模型报告 | ✅ | 输出待审核候选清单（名称、来源、许可证、规模、题型猜测），不自动接入 |
| D3 转换：候选 → 条目草稿（agent 按 skill 生成），`bench validate` + `bench controls` 通过才算接入 | ✅（AIME 2026、HMMT Feb 2026 经 discover 接入） | 用这个流程接入至少 1 个新 benchmark |
| D4 benchmark 评级 | 🟡 | `sota screen` 已给出评分卡（面板通过率、未评分率、截断失败、controls、候选产出、小样本保护）；待加污染风险、许可证、成本、更新频率 |
| D5 收集流程自身的维护：观察器健康检查、失败告警、同源去重 | ✅（健康检查、连续失败、过期检测、`maintain daily` 不健康时退出码 3；`discover` 同源去重：已跟踪源的镜像列入 `likely_mirrors`，同名候选合并到 `same_name`，实测 209 个候选合并 5 组） | 观察器失败会在报告里出现，不会静默 |

### 阶段 F：benchmark 接入流水线（自动化，主线）
目标：从发现到接入走成一条自动流水线，agent 只做便宜的判断，所有结果都由代码检查。
`dynbench intake`：登记 → 检查上游（固定 revision 和文件哈希，抽样） → agent 写**声明式映射**（不写代码） →
通用转换 → `bench validate` + `bench controls`（对每道转换后的题） → 暂存 → 维护者 `intake integrate`（写入 catalog 和上游跟踪）。
状态和每一步记录在 `<state>/intake/`（每个候选一个 JSON + 事件日志）。

| 项 | 状态 | 验收 |
|---|---|---|
| F1 候选登记与状态（registered / inspected / mapped / converted / checked / staged / needs_review / rejected / integrated） | ✅ | `intake register` / `from-discover` / `status` / `show` / `reject` |
| F2 上游检查：HF 数据集、GitHub 仓库（浅克隆固定 commit，一题一文件的仓库自动汇总）、HTTPS 文件；固定 revision 和文件 sha256，字段统计和样本 | ✅ | MATH-500 检查结果与手写切片的 revision 和文件哈希一致 |
| F3 agent 写映射（gemini-3.8-flash；gpt-6.1-terra 网关恢复后可换），被拒时带错误重试一次 | ✅ | 结构化 JSON，只用固定词汇；`unsupported` 写明原因 |
| F4 通用转换：mcq / math / math-expr / judge-qa / code / code-numpy / mcq-image | ✅；terminal、SWE、桌面仍需手工 | MATH-500 经 agent 映射后 98 题，与手写切片完全一致（另 2 题被 controls 剔除，手写脚本剔除的也是这 2 题） |
| F5 自动门槛：validate、controls、答案出现在题面里的题剔除（≤5%，超过则拒绝映射） | ✅ | 8 个真实候选：1 个通过并暂存，7 个给出可读原因 |
| F6 `intake integrate`：写入 benchmarks/、catalog、`configs/sources.json`（之后由 `maintain daily` 跟踪） | ✅ | 测试覆盖；真实候选尚未写入 catalog（需维护者决定） |
| F7 定时：`intake daily`（discover → 登记新候选 → run → JSON + Markdown 日报），`scripts/host/intake-daily.sh` + launchd 示例 | ✅ | 每日一次，只花 agent 调用（实测约 1 次/候选，约 6k token） |
| F8 judge-qa 暂存前用 judge 模型校准（`--judge`）；GitHub / HTTPS 来源 | ✅ | SimpleQA 校准 6/6（gemini-4-argon）；TruthfulQA、LiveBench math 经校准后暂存 |

**2026-11-12 夜间自主推进计划**（维护者授权：不必询问，按目标推进；不推送、不发布、不替维护者 integrate 或审核）：
1. F7 每日自动化：`dynbench intake daily` 一条命令完成 discover → 登记新候选 → intake run → 写日报（JSON + Markdown），
   重复运行不重复登记、不重复花钱；附 launchd / cron 示例。验收：在真实网络上跑通一次。
2. F4 扩展：`code`（HumanEval / MBPP 式测试）转换，带 oracle（参考解必须通过、空解必须失败）。验收：用 MBPP 或
   HumanEval+ 走 intake 得到与手写切片一致的题。
3. F8a：judge-qa 候选在暂存前用 judge 模型跑 controls（gold 判对、错误答案判错）。
4. F8b：GitHub 仓库与 HTTPS 文件来源的检查（固定 commit / sha256）。
5. F4 扩展：`mcq-image`（图像按 sha256 固定，不进仓库）。
6. 用真实候选端到端跑 daily，记录产出率、失败原因分布和成本。
预算：agent 只用 gemini-3.8-flash，夜间总计不超过约 300 次调用；所有改动带测试，全量测试保持通过。

**夜间结果（2026-11-13 早）**：1–6 全部完成，见 [intake.md](../arch/intake.md)。51 个真实候选（discover 找到的 41 个 +
10 个已知公开 benchmark）：13 个自动通过并暂存，38 个给出原因（agent 判定不适合 20、免费预检拦下 10、上游没有可读数据 8）。
已知公开 benchmark 10 个中 9 个暂存：AI2 ARC、SVAMP、GSM-Plus、TruthfulQA、AIME 2024、AMC 23、HumanEval、Omni-MATH、
LiveBench math；TheoremQA 未通过（开放式答案带图）。discover 找到的新候选多数是日志、结果或 agent 轨迹，不是题。
agent 共 39 次调用、约 24 万 token（gemini-3.8-flash）；judge 校准另用 gemini-4-argon 约 30 次。暂存的 13 个都没有写入 catalog，等维护者决定。

### 阶段 G：并发接入的基础（2026-11-14）
目标：多个 worker（人或子代理）同时接入不同 benchmark，互不冲突，完成与否由一条命令判定。

| 项 | 状态 | 验收 |
|---|---|---|
| G1 一个 benchmark 一个文件：`configs/benchmarks/entries/<id>.json`（`dynbench-benchmark/v1`，catalog 条目 + 上游跟踪）；`catalog.json` 只剩索引 | ✅ | 迁移前后 22 个条目、17 个上游跟踪完全一致；`intake integrate` 只写新文件，共享文件不动 |
| G2 `dynbench bench certify <id>`：条目文件、catalog、固定版本、每道题的 validate 和 controls、上游跟踪、许可证、可选 smoke | ✅ | 规则、代码、看图、judge（含真实 judge + smoke 全通过）、terminal、桌面、fixture 各类条目给出正确结论 |
| G3 接入 SOP（[onboarding_sop.md](../arch/onboarding_sop.md)）：选路径、每步产出、验收、交回内容、并发规则 | ✅ | 站点发布 |
| G4 试点：3 个 needs_review 里值得接入、风格不同的 benchmark，各派一个子代理按 SOP 做 | 🟡（3 个分支 `onboard/{theoremqa,music-reasoning,livebench-reasoning}-upstream` 离线 certify 均通过：TheoremQA 747 题 judge-qa，交回时已跑真实 judge + smoke；music-reasoning 128 题（16 种模式只取 pitch_count，手写 mapping）；LiveBench reasoning 197 题，新 kind 移植上游打分器，许可证未声明只提交 id 和哈希。后两个已补跑付费 certify（gemini-3.8-flash，`--limit 2`，2026-11-15）：music-reasoning controls 3/3、smoke 2/2；LiveBench controls 641/641、smoke 2/2（smoke 只验证协议，不是分数）。人工介入次数和成本没有留下记录。2026-11-15 用 `add-benchmark` skill 复测 2 个新 benchmark（只给 skill、输入和预算，不回答问题）：`onboard/arc-challenge-upstream` 1150 题 mcq（丢 22 道数字标签题），人工介入 0 次，付费 2 次；`onboard/omni-math-upstream` 100 题 math-expr（build script，丢 39 道 prose/方程/图题/controls），agent 2 次 + smoke 2 次，smoke 因 4096 输出上限截断而失败、超预算停下，维护者用 `--max-output-tokens 16384` 补跑 2 次通过，人工介入 1 次。两分支合并门槛均 ok。SOP 已按试点修订：手写 mapping、取子集、移植上游打分器、注册 kind 的共享文件例外、无许可证只存哈希、交回前跑付费 certify。分支等维护者合并） | 子代理独立通过 certify；记录人工介入次数和成本 |
| G5 把 SOP 包成 `add-benchmark` skill | 🟢（`.claude/skills/add-benchmark/SKILL.md`：输入、禁止项、步骤、交回报告含付费请求和需要帮助的点；已按两次复测修订：先提交再过门槛、可直接手写 mapping、slice 取整个 split、难题加 `--max-output-tokens`、smoke 预算含一次重试、检查暂存 math gold） | 试点后按实际问题修订 |
| G6 合并门槛：PR 改动的 benchmark 由 CI 重跑离线 certify，并要求提交与当前文件指纹一致的付费 certify 记录 `configs/benchmarks/certified/<id>.json`；PR 模板列出交回内容 | ✅（`scripts/ci/certify_changed.py`，CI `benchmarks` job；本地测试通过，尚未在 GitHub 上实际跑过） | 缺记录、记录过期、smoke 未跑、judge controls 未跑都会挡住合并；不需要密钥 |

### 阶段 E：SOTA-Fail 与 Evolving
| 项 | 状态 | 验收 |
|---|---|---|
| E1 快速筛题 `dynbench sota screen` | ✅ | 只计已评分行；缓存命中不算独立尝试；截断失败、controls 失败单独列出 |
| E2 新旧流水线打通：`bench run` 的结果接入 `evaluate_panel` / 审核 / `build_fail_collection` | ✅ | 用 bench 日志构建 SOTA-Fail 候选集合，审核记录和快照格式与旧流程一致 |
| E3 冻结强模型面板，每题多次独立尝试 | ✅（`--attempts N`、per-attempt cache salt；`sota panel` 冻结面板：每个模型的配置指纹和输出上限、尝试次数、内容哈希；`--frozen-panel` 只保留同协议的行，其余计入 `dropped_rows`，collection 记录 `panel_hash`） | 面板与尝试次数写进快照；同协议才比较 |
| E4 人工审核后发布首个 SOTA-Fail 快照 | ⬜ | 需要维护者审核（内部 Control 校准同步通过） |
| E5 Evolving：失败基线之后出现两次独立成功即记为事件；协议修订不算能力突破 | ⬜ | 积累多轮复测后做 |

## 四、执行顺序

1. **A 收尾**：Terminal-Bench 本机跑通（内置 loop + 注入 mini-agent），本机跑不了的给出主机提示。
2. **B7 judge 角色**，以及 **E2 新旧流水线打通**：这两项决定 SOTA-Fail 能不能用上全部 20 个 benchmark。
3. **C2 并发**：收益最大的加速。
4. **B5 env pull** 与 **B4 TUI 补全**：让包在新机器上真正一键可用。
5. **B8 serve / MCP**、**B9 agent skill**。
6. **D2 发现**（HF + GitHub）与 **D4 评级补全**。
7. **E3** 起的正式复测与快照草稿，等维护者审核。

## 五、工作规则

- 只在本地 `dev` 分支提交，`main` 快进跟随；不推送、不发布，除非维护者确认。
- 每一项都要有测试，全量测试保持通过；能真实验证的都真实跑一次，结果写进
  [implementation_status.md](implementation_status.md)。
- 真实调用只用小切片（每个 benchmark ≤10 题），夜间总量 ≤ 300 次左右。
- 所有分数都标明模型和样本量；小样本不当成绩。
