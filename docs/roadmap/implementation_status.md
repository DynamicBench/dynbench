# 开发进度

当前版本：**v0.4.0**。

## 已完成

### 数据与来源

- [x] 官方模型报告与 benchmark 调研。
- [x] 固定版本 MMLU-Pro 导入与规范 JSONL adapter。
- [x] 4 个公开结果包、48,116 条逐题记录的对齐与重判。
- [x] 415 道历史共同失败候选、100 道固定复测队列。
- [x] manifest / ETag 扫描、版本差异和 metadata-only 更新。
- [x] 租约提取队列、断点恢复、错误重试与状态查询。

### 执行与评分

- [x] OpenAI-compatible、Responses、Claude Messages 和 ModelRouter。
- [x] 环境变量配置、能力检查、共享限流与运行锁。
- [x] 模型面板执行、调用上限、断点续跑和错误分类。
- [x] 选择题规则评分、追加式重判。
- [x] 多 Judge 一致判定、角色绑定、rubric 与协议版本。
- [x] 费用预留、增量与级联规划、显式并发执行接口。

### 题集与演化

- [x] 精确 / token 相似度检查、来源家族配额。
- [x] 按题目 revision 追加审核。
- [x] 有效失败面板、新鲜度检查与不可变集合。
- [x] 独立校准运行构建 Control、漂移检查。
- [x] 失败基线与两次独立成功确认 Evolving 事件。
- [x] 月份、模型家族、来源过滤与共有题月度队列。

### 扩展与发布

- [x] API Agent 生命周期、工具允许列表、步骤预算和轨迹。
- [x] MCP 工具桥、通用任务 / 资产与专用后端接口。
- [x] 提交包校验、审核记录和 Issue 表单。
- [x] 容器 Harness MVP：固定镜像、资源限制、无网络 Docker runner、结果/轨迹协议，以及 Codex / Claude Code 适配标识。
- [x] Linux Docker smoke image 已按 digest 构建并真实运行；run-id 恢复已验证，跨平台 backend registry 已提供扩展点。
- [x] HumanEval 风格 Python code grader image 已按 digest 真实运行，分别验证通过和失败候选；结果保持 answer-blind grader 边界。
- [x] DeepSeek 与 OpenLux 各完成 1 次真实代码生成→Docker grader 联调，均得到有效通过分数。
- [x] 接入 164 题固定 OpenAI HumanEval answer-blind snapshot，并在真实 Docker grader 中执行官方 test 函数 smoke。
- [x] Codex / Claude Code harness 支持 CLI stdout 结果模式，可通过配置替换命令和镜像，不耦合供应商 SDK。
- [x] 本机实际 Codex 0.162.1 与 Claude Code 2.1.310 已分别打包为 digest 固定镜像并通过 runner 完成版本 smoke；未复制认证目录或发起模型请求。
- [x] Harness stdout/stderr 在写入运行证据前按显式凭证白名单脱敏，并有回归测试。
- [x] **框架验收（已真实验证，2026-10-30，测试机全新克隆，`results/acceptance/framework-acceptance.json`）**：在空目录 `git clone` 后按 QUICKSTART 逐条执行（安装 → demo → 只填 `.env` 的 key 并复制示例 TOML → `dynbench fetch/doctor/run/select/report/export` 真实 MMLU-Pro 3 题 → `harness validate` → `dynbench pilot images/doctor/validate/fixture/real` → 新克隆内全量单元测试），21 步全部退出码 0，没有文档外操作。`pilot real` 用 `deepseek-flash`（返回 `deepseek-flash`）对 5 个 pilot benchmark 及 3 个上游切片各跑 2 题：16 题全部可判分，16 通过、0 失败；代码题 10 题在无网络 Docker grader 中真实判分；reference 均未进入模型输入；8 组 grader 负对照（空提交、错误实现）全部被判失败。第一次尝试因上游 task ID 含 `:` 导致 grader run ID 校验失败而中断，失败记录保留为 `framework-acceptance.attempt1-failed.json`，已修复。n 很小，不是榜单分数；authored-fixture 题是手写小题，只证明流程。
- [x] **流程验收：容器能否正确测评别人的东西（已真实验证，2026-10-30，测试机，`results/acceptance/pipeline-20261030/`）**：
  - 判分器安全：用 13 种恶意提交（伪造结果文件后退出、“永远相等”的对象、偷读隐藏测试、后台进程改写结果、杀进程、fork/内存炸弹、联网等）攻击两道真实题。旧判分器 v1 被骗过 7 次（`grader-adversarial.before-fix-v1.json`）。新判分器 v2 把提交代码和测试放进两个不同的低权限用户进程，只传普通数据值，隐藏测试只有 root 能读，结果最后由 root 写入；28/28 符合预期（攻击全被拒、正确解全通过）。
  - 判分器校准：HumanEval 全部 164 题、MBPP sanitized 全部 257 题，上游参考解 421/421 通过，错误解 421/421 被拒（不涉及模型）。v2 第一版误判 2 道 MBPP 参考解（Counter 结果处理错、单次调用 10 秒上限太短），记录保留，已修复。
  - 第三方 agent：`examples/byo-agent/` 模拟别人写的 agent（自己的 Dockerfile、非 root、只遵守 `harness/v1`，经白名单代理自己调 DeepSeek）。新命令 `dynbench pilot harness` 跑 8 个 benchmark 各 2 题：16/16 通过，0 运行错误，代码题由 Docker 判分器判分，reference 未进入 agent 输入，证据中没有 key；用无效 key 的对照 5/5 如实记为失败。
  - 新克隆复验收：`framework-acceptance.json` 现在还要求判分器对抗测试和第三方 agent 两项通过。
  - 只有代码路径/单元测试：非 Python 代码判分器、需要模型 API 以外工具的 agent。当前环境不可用：Windows/macOS Docker Desktop（测试机没有对应 context）。
- [x] **DeepSeek 官方 API 复测（已真实验证，2026-10-30，测试机，`results/acceptance/deepseek-official-*.json`）**：按官方文档核对 base URL、模型名、思考模式开关（`thinking`，默认开启，思考 token 计入 `max_tokens`）和 usage 字段；新增模型配置项 `thinking = "enabled"|"disabled"`，记录推理 token、缓存命中 token 与 `output_truncated`。`deepseek-flash`（默认思考）、`deepseek-flash` 关闭思考、`deepseek-v4-pro` 三组各 17 题全部通过，请求与返回模型一致，9 道代码题在无网络 Docker grader 判分，负对照全部被拒，reference 未进入模型输入；64 token 截断探针保留 1 个真实失败（HumanEval 输出截断）。样本很小，不是榜单分数。
- [x] **benchmark 插件化（已真实验证，2026-10-31，测试机，`results/acceptance/plugins-20261031/`）**：所有 benchmark 写在 `configs/benchmarks/catalog.json`，每条指定一个题型插件（`mcq`、`math`、`code`、`judge-qa`、`terminal`、`desktop`），统一用 `dynbench bench validate/plan/prepare/controls/run` 运行，结果行字段一致，支持断点续跑（journal）。新接入 Terminal-Bench（7 道 easy 题，上游 Dockerfile 按 digest 固定基础镜像、上游 pytest 判分）和 SimpleQA（10 题，上游裁判提示词）。对照 48/48 符合预期（Terminal-Bench 空操作全失败、参考解全通过；裁判对照用 flash/pro 两种裁判各 6/6）。`deepseek-flash` 真实结果：Terminal-Bench 7/7、SimpleQA 4/10（裁判 `deepseek-v4-pro`）、原 8 个 benchmark 回归 16/16、桌面 macOS TextEdit 0/1（通过同一入口）；reference 未进入模型输入。顺带修复：`docker run` 超时后容器不会被杀（曾有 6 个判分容器挂了约 10 小时）。只有代码路径/单元测试：WAA、OSWorld 本轮未通过新入口重跑；Anthropic/Responses 多轮请求。写法见 [adding_benchmarks.md](../arch/adding_benchmarks.md)。样本很小，不是榜单分数；Terminal-Bench 用的是我们自己的 agent 协议（每轮一个 bash 块、无网络），不能和官方榜直接比。
- [x] **M3 首批 10 个 benchmark（已真实验证，2026-11-03，测试机，`results/acceptance/m3-20261103/`）**：按 [integration_plan.md](../archive/roadmap/integration_plan.md) 接入 SuperGPQA、AIME 2025、MATH-500、IFEval、HumanEval+、MMMU-Pro、SWE-bench Verified，Terminal-Bench 从 7 题扩到 22 题，再重新验证 OSWorld、WAA、macOS 移植任务。新增题型 `math-expr`、`instruction-following`、`code-numpy`、`mcq-image`、`swe-patch`；`maintain daily` 用 Hugging Face、git 远端、HTTPS 文件和目录四种观察器跟踪所有上游。所有 benchmark 的 controls 全部符合预期（SWE-bench 金标补丁全通过、空补丁全失败；Terminal-Bench 空操作全失败、参考解全通过；三个桌面各 6/6）。一个外部 OpenAI 兼容模型的实测：SuperGPQA 9/10、AIME 2025 9/10、MATH-500 9/10、IFEval 8/10、HumanEval+ 4/5、SimpleQA 4/10、MMMU-Pro 5/5、SWE-bench Verified 3/3、Terminal-Bench 15/22（controls 44/44）；共 85 题 66 通过；reference 均未进入模型输入。本轮修复：MATH-500 判分器 v1 把正确的 `FINAL: \(12\)` 和带千位分隔的参考答案判错（2/10 → v2 9/10）；一次回复都没拿到的 agent 回合曾被记为模型失败；同一秒结束的两次运行会互相覆盖报告；120 秒的请求超时会切断长思考回复（新增 `timeout_s`，传输错误的 6 题用 900 秒重跑后都拿到回复）。桌面三平台本轮只跑 controls。n 很小，不是榜单分数。
- [x] `dynbench pilot` 统一入口：`images`（用仓库 Dockerfile 构建并写 `.local/images.lock.json`）、`doctor`（Docker / 出网代理 / 镜像预检，不发请求）、`validate`、`fixture`、`real`（多选、数学、代码三类题统一入口，附 grader 负对照）。
- [x] 五个 pilot benchmark 的声明式目录与离线验收：MMLU-Pro、HumanEval、HumanEval-mini、MBPP-mini、GSM8K-mini；统一检查任务 hash、答案隔离、版本和 harness protocol hash。
- [x] 五个 pilot fixture 各完成 2 道题的真实 Linux Docker harness / grader 边界验收；这些运行使用确定性 fixture harness，不代表真实模型分数，运行证据见 `results/smoke/benchmark-pilot-real.json`。
- [x] 真实 `deepseek-flash` 小样本复测五个 pilot benchmark，各 1 次 API 调用；5 次均得到可判分结果，4 题通过，1 题因输出截断被代码 grader 判定失败，证据见 `results/smoke/real-model-pilot.json`。
- [x] Docker Desktop context 路由、context probe 和手动 CI 入口：**只有代码路径和单元测试**。
- [x] **已真实验证（2026-10-30，`results/acceptance/`，全部在测试机上）**：同一 pinned harness/grader digest、同一 `HumanEval/0` task、同一 verifier，在测试机 `default`（Docker 29.1.3，x86_64）经 `DockerContextBackend` 真实执行并通过；负对照（错误逻辑、空提交）被 grader 判失败。此矩阵为 fixture harness 证据，不是模型分数。
- [x] `HarnessSpec.transfer="copy"`（`docker create`+`docker cp`）已在测试机真实使用；镜像校验要求请求的 manifest digest 等于 `.Id` 或出现在 `RepoDigests`。daemon 在另一台虚拟机里的场景只有单元测试覆盖。
- [x] **真实模型复测（`deepseek-flash`，返回 `deepseek-flash`）**：8 个 benchmark 各 1 题（MMLU-Pro / GSM8K / MBPP-sanitized 上游切片 + HumanEval + 4 个 authored fixture），8/8 可判分、8 通过、0 失败；代码题 grader 在 Docker 中真实执行；reference 未进入模型输入。n=1，不是榜单分数。
- [x] **桌面平台本轮复测（已真实验证，2026-10-30 13:09-14:29，测试机，`results/acceptance/rerun-20261030/summary.json`）**：同样的层链和 9 个任务重新真实执行，Windows → macOS → Linux 轮流开机，每次新 overlay，结束后容器全部删除。对照 9/9 正常（负对照全失败、正对照全通过）；真实视觉模型 8/18 通过：Windows WAA 4/6（sonnet-4-6 3/3，gpt-5.4-mini 1/3）、macOS 移植任务 2/6（sonnet-4-6 2/3，gpt-5.4-mini 0/3）、Linux OSWorld 2/6（各 1/3）。sonnet 在 macOS TextEdit 失败是因为连续输出 harness 不支持的 `triple_click` 动作（动作集缺口，不是判分错误）。（更正：当时探针图片本身有问题，`deepseek-flash` 实际可以看图，见 `results/acceptance/vision-probe-20261030.json`；`deepseek-v4-pro` 接口接受图片但看不到内容。）与上一轮相比结果有波动，每任务 1 次不能当稳定分数。
- [x] **DeepSeek 桌面三平台（已真实验证，2026-10-30 14:58-16:14，测试机，`results/acceptance/deepseek-desktop-20261030/summary.json`）**：用 DeepSeek 官方接口的 `deepseek-flash`（开思考 / 关思考两种设置，max_tokens 3000，每题 15 步、跑 1 次）只看截图操作 Windows（WAA 官方判分）、macOS（移植任务）、Linux（OSWorld 官方判分）各 3 题。对照 18/18 正常（负对照全失败、正对照全通过）；模型 3/18 通过：开思考 2/9（Windows 文件管理器、macOS 移动文件夹），关思考 1/9（Linux os/28cc3b7e）。所有请求 HTTP 200，返回模型均为 `deepseek-flash`，reference 未进入模型输入。本轮发现并修复 3 个框架问题：配置名较长时虚拟机控制通道路径超长（AF_UNIX path too long）、模型回复 JSON 解析过严、不认 `meta_l` 这类底层按键名；修复前的轮次保留在 `deepseek-desktop-20261030-superseded/`，不计入成绩。`deepseek-v4-pro` 接口接受图片但看不到内容（`vision-probe-20261030.json`），未跑桌面任务。n 很小，不是榜单分数。
- [x] **统一桌面平台（已真实验证，测试机 KVM，一次只开一台虚拟机）**：每个 OS 一个只读 base layer（`win-base` tiny11 / `mac-base` Docker-OSX / `linux-base` OSWorld Ubuntu）→ adapter layer → 每次运行的临时 overlay；环境类和 benchmark adapter 类分层继承，详见 [desktop_platform.md](../platform/desktop_platform.md)。每个 OS 3 个任务，负对照/正对照全部正常；真实视觉模型（claude-sonnet-4-6、gpt-5.4-mini）结果：Windows WAA 3/6、Linux OSWorld 2/6、macOS 移植任务 3/6（三平台同一 agent loop v3；sonnet-4-6 7/9，gpt-5.4-mini 1/9），失败全部保留。不是官方榜单成绩；macOS 不是 MacArena 官方复现。
- [x] **adapter layer 已真实构建**：`mac-desktop`（`MacDesktopRecipe`：自动登录、干净桌面）在 `mac-base` 上构建、冻结并开机验证到 Dock/Finder 桌面；`win-desktop`（`WinDesktopRecipe`：guest server 隐藏启动、关闭 QuickEdit、干净 Documents）在 `win-base` 上构建、冻结，开机 18.4 秒到桌面，无可见控制台窗口。Linux 的 adapter layer 只有代码路径和单元测试。
- [x] Linux allowlist proxy 已部署并真实验证：DeepSeek/OpenLux 允许，非白名单域名 403，专用 bridge 直连被防火墙阻断，`model-api-only` runner 已接入。
- [x] DeepSeek 与 OpenLux 各完成 3 题真实 API smoke run；报告仅发布白名单摘要，不作为正式榜单证据。
- [x] 静态结果站、题集发行、源码 ZIP 与 wheel 构建。
- [x] CI、提交校验、手动发布工作流模板。
- [x] 23 份 schema、依赖版本锁定、247 项离线测试（2026-11-03 在测试机全量运行，全部通过）。

- [x] **本机接力验证（2026-11-10，Apple Silicon Mac + Docker Desktop，gpt-5.6-sol）**：测试机上的 `site-docs` 进度和未提交改动合并进 main；修复 SWE-bench 补丁打不上时被记为"未评分"的评分问题。arm64 / Docker Desktop 上能跑：numpy 判分镜像补 arm64 wheel 哈希；containerd 镜像存储下 `name@<id>` 解析不了时改用裸镜像 ID；wheel 下载失败后不再留空目录；`bench prepare` 单个任务镜像失败不再中断全部。gpt-5.6-sol 实测：文本 6 个 benchmark 28/30，代码 / 裁判 / 图像 4 个（MBPP、HumanEval+、SimpleQA、MMMU-Pro）16/20，全部可判分。gpt-6.1-terra 该网关对所有 prompt 返回 "prompt flagged"，未能使用。样本很小，不是成绩。
- [x] **可安装包与 setup（2026-11-10）**：wheel 内置 catalog、任务、schema；在仓库外 `pip install` 后可直接 `bench search`、`models scan`、`bench run`（已在全新 venv 实测）。`dynbench models scan` 对真实端点逐个探测 text / image / tools；`bench search`、`setup`（curses TUI + 非交互）列出角色、主机需求和能力缺口；`env pull` 一条命令准备所选 benchmark，跳过本机跑不了的（如 arm64 上的 SWE-bench）。
- [x] **模型角色（2026-11-10）**：题型和 catalog 条目声明 `judge` / `reward_model` 角色，`--role NAME=CONFIG_ID` 填充，付费请求前检查。修复：原先缺 judge 时要等跑到该 benchmark 才报错，前面的 benchmark 已经付费。
- [x] **harness 注入（M2，2026-11-10，代码路径与单元测试）**：`dynbench-injected-harness/v1` bundle 拷入 terminal / SWE 任务容器，健康检查通过后才计时，失败记 `harness_error` 不计分；默认用网关临时 key（`gateway-only` 网络），显式 `credential: host-key` 才用宿主 key 并如实记录；参考实现 `examples/harnesses/mini-agent`；Codex bundle `examples/harnesses/codex`（固定 0.167.0）。本机真实验证（gpt-5.6-sol，Terminal-Bench）：内置 loop 5/5，注入 mini-agent 3/3，注入 Codex 3/3。
- [x] **评测加速（2026-11-10）**：`--cache SALT` 响应缓存（同一轮重跑 38 s → 0.13 s，6/6 命中，第二次用量为 0；不同 salt 不共用回复）；`--jobs N` 并行，共享线程安全的限流，结果顺序与串行一致（真实调用 30 题：串行 1179 s，`--jobs 8` 93 s，约 12.7 倍，两次都是 28/30、0 未评分）。
- [x] **SOTA-Fail 新流水线（2026-11-10）**：`dynbench sota screen` 从 `bench run` 日志筛候选并给每个 benchmark 评分卡（小样本不评"饱和"）；`sota candidates` / `sota collect` 用同一份审核记录和 `freeze` 格式生成候选集合。
- [x] **SWE-bench 在 Apple M2 本机运行（2026-11-10）**：官方 x86_64 镜像经 Docker amd64 模拟运行，结果行记 `emulated: true`。controls 4/4（2 个实例的金标补丁通过、空补丁失败）；gpt-5.6-sol 2 题 1 通过（pytest-5631 FAIL_TO_PASS 1/1、PASS_TO_PASS 15/15；pytest-7982 FAIL_TO_PASS 0/1），每题 65–95 s。n 很小，不是成绩。
- [x] **SWE-bench 官方镜像内化（2026-11-11，Apple M2）**：用官方配方（`swebench` 4.1.0 `make_test_spec(arch="arm64")`）原生构建，再钉成官方镜像的 Python 版本与 `pip freeze`。2 个实例的原生 arm64 镜像与官方 x86_64 镜像对齐：OS、Python 3.9.20、仓库 tree、pip 全部一致；金标补丁与空补丁在两边每个决定性测试的状态一致。`--swe-images auto` 默认使用；gpt-5.6-sol 在原生镜像上 2/2，判分耗时比模拟快约 2.5 倍（1.2 s / 2.4 s 对 3.1 s / 5.3 s）。
- [x] **发现 → 转换 → 筛题，端到端（2026-11-11）**：`dynbench discover` 找到 MathArena 的 AIME 2026、HMMT February 2026（未跟踪），按固定版本转成目录条目并登记上游跟踪，`bench validate` 和 `bench controls` 通过（HMMT 165 项）。gpt-5.6-sol 每题 2 次独立尝试：AIME 2026 20/20（`saturated`），HMMT 16/20，筛出 2 道"两次都失败"的候选。用 `--keep-answers` 复核发现两道都是**判分器假阴性**：模型答案与标准答案等价但写法不同（`\frac{100(2^{100}-1)}{2^{101}-1}` 对 `50(1-\frac{1}{2^{101}-1})`；一个 Cardano 形式的根数值上等于 `(3+\sqrt6)^{-1/3}`）。数学判分器升级到 v3：字符串规则不等时再用 `math-verify` 0.9.0 判符号/数值等价（子进程、带超时），结果行记 `equivalence`。v3 下 HMMT 与 MATH-500 的 465 项 controls 全部通过，重判后 HMMT 10/10，候选清零。
- [x] **OSWorld 桌面在 Apple M2 本机运行，无虚拟机（2026-11-11）**：按 OSWorld 官方客户机配方（`desktop_env/server/README.md`）构建 arm64 容器：systemd、GNOME on Xorg（dummy 驱动 1920×1080）、PulseAudio、logind 与用户级 D-Bus、OSWorld 客户机服务；截图走客户机服务，动作走 xdotool（X 层），结果行记 `vm_backend: container`。主机无 KVM 时自动选容器后端。controls 20/20（10 个负对照全失败、10 个正对照全通过，官方评估器），每次开机约 4 秒。gpt-5.6-sol 5 题 4 通过。修过的问题都是对照查出来的：GNOME 需要 logind、gsettings 需要用户级 D-Bus 才能持久化、任务设置依赖 `~/Desktop`、一个评估器依赖 `bc`。容器镜像目前是本地标签，结果行记录镜像 ID。
- [x] **SWE-bench 10 个实例内化**：9 个与官方完全对齐；pytest-7432 只有仓库文件权限位不同（官方镜像提交了 `chmod -R 777`），内容与行为对齐，比较改为按内容并单列权限差异。
- [x] **发现与服务（2026-11-10）**：`dynbench discover` 搜 HF / GitHub 未跟踪的 benchmark，按相关度排序，只出审核清单；`dynbench serve` 提供 MCP（stdio）和本地 HTTP，agent 可走完 search → run → status（已实测）。`AGENTS.md` 写明 agent 的使用流程和规则。

- [x] **接入流水线与并发接入基础（2026-11-12 至 11-14）**：`dynbench intake`（发现 → 检查上游 → 便宜模型写声明式映射 →
  转换 → validate / controls → 暂存，支持 HF / GitHub / HTTPS，选择题、数学、表达式、judge 简答、代码、看图选择题，每日定时）；
  catalog 拆成每个 benchmark 一个文件（`configs/benchmarks/entries/<id>.json`）；`dynbench bench certify <id>` 作为接入完成的唯一判定；
  接入 SOP 供人和子代理照做。51 个真实候选中 13 个自动暂存（尚未写入 catalog，等维护者决定）。见 [intake.md](../arch/intake.md)、
  [onboarding_sop.md](../arch/onboarding_sop.md)。

- [x] **`add-benchmark` skill（2026-11-15）**：把 SOP 包成子代理清单（输入、禁止项、步骤、交回报告含付费请求和需要帮助的点）。
  只给 skill、输入和预算复测两次：`onboard/arc-challenge-upstream`（1150 题 mcq，介入 0 次，付费 2 次）、
  `onboard/omni-math-upstream`（100 题 math-expr，介入 1 次：`--max-output-tokens 16384` 补跑 smoke，付费共 6 次）。
  两分支合并门槛均 ok，尚未合并。skill 已按两份交回报告修订。

- [x] **T0 通用框架全量推进（Wave-3 & Wave-4）、按需接口核验与双 SOP 固化（2026-12-01，Apple Silicon + Linux x86_64/KVM 测试机审计）**：
  - **按需数据层（`data/benchmarks/`）**：新增 `src/dynbench/core/data.py`、`dynbench data {status,pull,clean}`，以及纯标准库 HTTP Range `zip_member` / `tar_member` 单文件按需提取与 `kaggle://` 按需竞赛源（`Authorization` 跨域名自动剥离、严格防路径遍历与参数注入）；全库 **0** 处未固定版本 `datasets-server` URL、**0** 原始多 MB 数据集入库、**0** 限商用文本泄露。
  - **全量基准调研与分级（严格聚焦 LLM / Agent + `code2image`/`code2video` + 高层具身 Agent）**：覆盖 **1,160** 个跨 13 大领域的 LLM/Agent 基准（T0 162 / T1 507 / T2 354 / T3 137，0 未知许可，1,395/1,395 中英双语 0 回退；已排除纯像素/视频/3D/TTS 生成基准，并将 `behavior-1k` 等 10 项底层连续 Action 机器人策略仿真保留在 `T3`）。
  - **T0 全量通用框架接入与对齐升级（153 / 162 T0 已入库，94.4%；非私有 T0 接入率 96.8%）**：包含 **139** 个按需哈希固定 `t0-probe`（`composed` 137 + `harbor` 2，全库入库家族 **173** 个、目录条目 **178** 个）；仅余 **9** 项真实未接入 T0（4 项私有/闭源仅作记录、1 项 `pathmmu` 表单已提交待作者人工审批、4 项经 Linux x86_64/KVM 测试机实测的硬性磁盘/特权/Android 模拟器阻塞：`webarena` 1TB、`exploitbench` 单题 65–70 GB、`mobileworld` 强制 `--privileged` DinD、`androidworld` 需 KVM Android AVD 新题型）。Wave-4 新增 **12 项高难 T0 基准**：`mind2web-2`（HF 解锁）、`rexrank`（`ReXGradient-160K` 4 张真实脱敏胸片 PNG + 零原文入库）、`ovo-bench`（`tar_member` Range 跳过 150 GB 分卷 tar）、`mle-bench`（`kaggle://` + Docker 子进程 RMSLE）、`bioml-bench`（ProteinGym DMS + Docker 子进程 Spearman）、`gaia2`、`mcp-universe`、`game-arena`、`webarena-verified`、`os-harm`、`sandbox-escape-bench`（无特权隔离边界分析）、以及 **`webarena-pro`（官方 61.4 MB 多架构 `webarenapro/flight-search` 实时容器 sidecar + `/api/eval/state` 服务端校验）**。
  - **实测框架与对齐验证（仅做测试验证，不产出 SOTA-Fail 候选）**：139/139 `t0-probe` 通过 `bench validate`；所有新 Docker/确定性 controls 全绿；Wave-4 全部 12 项新 T0 在 `gpt-6.1-terra` 上实测 **12/12 完整评分、8/12 通过（66.7%）、0 未评分、0 截断**（含实时 `webarena-pro` sidecar、`mle-bench`、`bioml-bench`、`ovo-bench`、`gaia2`、`game-arena`、`os-harm`、`webarena-verified`）；`--cache` 热回放 12 基准实现 **739.5×** 加速。
  - **接入后双 SOP 固化**：新增 [verification_sop.md](../arch/verification_sop.md)（V1 确定性/按需门禁 → V2 独立 Agent 交叉审查 → V3 抽样锚定模型对齐）与 [sota_fail_sop.md](../arch/sota_fail_sop.md)（S0 已认证 → S1 弱模型 → S2 中等模型帕累托拐点 → S3 强模型 → S4 多 SOTA 旗舰面板 ≥3 家族×3 次独立尝试 → S5 独立裁判复核与仅人工审核）。
  - **WebUI 海报风视觉升级**：彩色卡片标题丝带 + 透明贴角 AI 拟人点缀（`PerchedSticker`）+ 页脚探头点缀 + 排行榜帕累托 5 阶段卡片，多端响应式验证并通过 Vercel 生产发布。

## TODO

### 数据与实测

- [x] magpie 网关镜像在 Apple M2 本机按固定 commit 构建并启动（`--local-clone` + `DYNBENCH_BUILD_PROXY`，2026-11-12）；网关拒绝未带 key 的请求。
- [ ] 模型接入层基于 [magpie](https://github.com/yetone/magpie) 构建：按 commit 固定引入，订阅、API key 和本地模型统一成 OpenAI / Anthropic / Gemini 兼容接口，与 direct、ModelRouter 并列作为网关。评测请求只指定单个 `provider/model`、不用路由组，失败直接报错不回退；每次请求记下实际服务的模型和用量。
- [ ] 完成当前强模型面板的 100 题候选复测。
- [x] 接入 5–10 个独立真实 benchmark（M3 首批 10 个，见上；都是小切片，扩到正式规模见下一条）。
- [x] 结果汇总加置信区间：`bench run` 摘要与 `sota screen` 评分卡给出 95% Wilson 区间（`pass_rate_ci95`），未评分行不进分母（2026-11-12）。
- [x] **100 题一轮（2026-11-12，Apple M2，gpt-5.6-sol，`.local/runs/r100/`）**：12 个文本 / 代码 / 图像 benchmark，切片扩到 100 题（AIME 2025/2026、HMMT、HumanEval+ 用全部 30/30/33/36 题），共 929 题，全部评分。总通过 783/929 = 84.3%（95% 区间 81.8–86.5%）。分项：GSM8K 99/100，MATH-500 96/100，HumanEval+ 34/36，AIME 2025 28/30，MMLU-Pro 92/100，IFEval 92/100，AIME 2026 27/30，MMMU-Pro 89/100，MBPP 85/100，HMMT Feb 2026 27/33，SuperGPQA 75/100，SimpleQA 39/100。SimpleQA 的 judge 与被测模型是同一个（gpt-5.6-sol），结果仅作流程验证。1179 次 HTTP 请求（含限流重试和 judge），输出 62 万 token（其中推理 48 万）。第一遍 28 行被限流，`--resume` 两遍后全部补齐。所有扩大后的切片判分 controls 通过。单模型面板下 `sota screen` 列出 146 个未解出的题，只是单次失败，不是 SOTA-Fail 候选。
  实测中发现并修复：`--resume` 原先不重试限流行；judge 被限流的行也要重试；筛题把续跑补回的行算成额外的未评分行（HMMT 被误评为 unreliable-protocol），又把 judge 重试时的缓存回放丢掉（SimpleQA 少 9 题）。
- [x] **全链路验证：gpt-6.1-terra（2026-11-19/20，Apple M2）**。`models scan`：text / image / tools 三项可用（此前该模型被网关拒绝）。按 kind 各跑 2 题（`--limit 2`，SimpleQA / TheoremQA 的裁判也用 Terra，仅作流程验证）：
  文本 / 代码 / 裁判 / 看图 22 个条目 44/44 评分、40 通过；终端（内置循环）2/2，SWE-bench Verified 2/2（原生 arm64 对齐镜像，非模拟，断网判分），OSWorld（容器后端，无需 KVM）2/2；注入 harness（mini-agent，`host-key`）终端 2/2、SWE 1/1；macOS 移植任务（tart 后端，基础虚拟机首次自动创建，启动 30 s，VNC 操作）0/1：用满 15 步未完成，同后端正负对照 2/2 正常，判分可信。
  实测发现并修复：① 一个 benchmark 取数据超时会让整个 run 退出 → 记为 `environment_error` 行继续跑，`--resume` 重试；② 注入 harness 在模型调用失败、一步没做时被判为“失败” → 改为未评分 `model_error`；③ math-expr 把 `(2014!)^{2014}` 判错（math-verify 把 `n!^k` 读成 `(n^k)!`），且其数值绝对容差会把 `9/(20!)^3` 判成等于 `1/(20!)^3` → grader v4；④ `setup` 把 OSWorld 判为需要 KVM（实际有容器后端）、`--select` 不认 `all` / 逗号；⑤ tart 后端在基础虚拟机不存在时直接失败 → 首次自动从固定镜像创建；⑥ harness 失败行在 `--resume` 时不重试。
  环境：容器访问模型端点要绕过 Docker Desktop 的系统代理（`OverrideProxyExclude` 加入端点域名）；HF 数据经代理用 `bench prepare` 预取。Windows 桌面（WAA）需要 x86 + KVM，本机不能跑。
- [x] **分发第 1 轮（2026-11-20，外部调度员 + 较弱模型的子代理，5 批 23 个 benchmark，付费 30 次）**：认证并合并 SimpleQA Verified（999 题）、ArXivMath 2026-08（55 题），ARC-Challenge 补齐到 1172 题；其余因共享能力缺口停下并给出可复现证据。worker 守住了规则（不改共享文件、不推送、不超预算），调度员恢复会话时超过并发上限一次、误用代理一次。
  worker 发现并已修复的共享判分漏洞：选择题接受 “B or A”、整数题把 18.5 / “18 or 19” 读成 18、math-expr 接受 `\text{ or }` 两头押和多余百分号、judge-qa 沿用上游解析把 “Answer: B” 读成正确；许可分类补上 CDLA-Permissive。修复后所有已接入 benchmark 的对照和全部标准答案复核通过，SimpleQA Verified、ArXivMath、ARC 用新判分器重新认证通过。历史 SimpleQA / TheoremQA 裁判结果只存了哈希，无法确认是否受旧解析影响，需重跑裁判。
  跟踪清单按报告修正：可直接分发从 34 个降到 18 个，新增 10 种共享题型；任务单增加派单前预检。
- [ ] 桌面镜像可复现构建。
- [x] 用真实模型调用复测 pilot benchmark（见上）；fixture harness 验收不能替代模型评测。
- [x] 稳定性复测：deepseek-flash、输出上限 4096、每个 benchmark 最多 10 题、跑 3 轮：45/44/44（共 48 题），11 个失败中 8 个是思考用满 4096 被截断（`results/acceptance/stability-20261030/`）。4 个自编 fixture 只有 2 题。
- [ ] 增加论文、RSS、GitHub、HF 原生发现与版本观察器。
- [ ] 完成题目人工审核，发布首个 SOTA-Fail 快照。
- [ ] 积累真实独立复测结果，发布 Evolving 事件。

### 调度与质量

- [ ] 安装定时任务，接通自动评测执行器。
- [ ] 完善跨运行证据汇总、模型面板冻结和状态迁移。
- [ ] **以后再做（不属于本次框架验收）**：Windows Docker Desktop、macOS Docker Desktop 的真实 runner 验收（测试机无 `desktop-linux`/`desktop-windows` context）。不配置也不测试任何远程 Docker context：测试机保持独立。Docker Desktop 上运行 Linux 镜像也只能证明容器兼容性，不能证明原生 GUI 行为。
- [ ] 接入实际价格、账单对账、Judge / 工具每步费用控制。
- [ ] 扩展 2000 题以上的相似度后端和重复簇裁决。

### Agent 与多模态

- [ ] 每次运行都把 harness 正确注入并初始化到任务容器：镜像按 digest 固定，版本与配置哈希写进结果行，健康检查通过后才开始计时。
- [ ] 每次运行由宿主签发临时网关 key（限定模型与预算），容器只拿到网关地址和这把 key，真实凭证留在宿主。
- [ ] Codex / Claude Code 镜像改为按固定版本安装 CLI，配置由宿主按任务生成，不带本机登录状态；经模型网关跑真实任务。
- [ ] 提供 DynBench 的 MCP 服务，供 agent 查接入清单、跑离线校验、提交结果（属于 agent native 目标，不是评测 harness 的前提）。
- [ ] 接入原生图像、音频、视频 API 与专用评分器。
- [ ] 实现代码、浏览器等专用 runner、硬超时和隔离环境。
- [ ] 将 Agent 结果接入标准评测面板与题集。
- [ ] 增加正式 Dockerfile、镜像构建、联网 allowlist proxy 与受限容器执行验证。

### GitHub 与发行

- [ ] 接通 GitHub Issue 元数据及证据资产获取。
- [ ] 配置实际 CODEOWNERS 和分支保护。
- [ ] 确定项目代码许可证。
- [ ] 配置 PyPI / OCI 发行身份及正式发布流程（文档站本地预览已可用，Pages 部署按需用 `PAGES_ENABLED` 开启）。

[安装与运行](../../README.md) · [功能用法](../arch/interfaces.md)
