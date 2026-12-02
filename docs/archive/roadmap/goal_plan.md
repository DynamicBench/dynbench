# 推进清单

记录日期：2026-11-02。四个目标（统一接入平台、镜像与容器、SOTA-Fail 与 Evolving、Agent native 与社区共建）的 35 项待办，加上 M0 里三项上线工作（清理历史、推送并跑通 CI、文档站本地可预览），按依赖关系排成 M0–M6 七个里程碑，再加一组以后再做的事项。每个里程碑先写为什么排在这里，再列待办和验收条件。验收条件写的是怎么证明做完了，不是做了哪些代码。

待办的原文和所属目标以 `configs/inventory.json` 为准，首页和目标页都从那里生成；这里只负责排顺序和定验收标准。某项做完后，在 inventory 里把它从 `todo` 移到 `done`，再勾掉这里对应的一项。

## 顺序一览

| 里程碑 | 内容 | 依赖 | 涉及目标 |
| --- | --- | --- | --- |
| M0 | 仓库上 GitHub，CI 跑通，文档站本地可预览 | 无 | Agent native |
| M1 | 基于 magpie 的模型网关，每次运行签发临时 key | M0 | 统一接入、镜像与容器 |
| M2 | 每次运行正确注入并初始化 harness | M1 | 镜像与容器、统一接入 |
| M3 | benchmark 扩到能出正式分数的规模 | M1、M2 | 统一接入、镜像与容器 |
| M4 | 首个 SOTA-Fail 快照 | M3 | SOTA-Fail |
| M5 | 首批 Evolving 事件 | M4 | SOTA-Fail |
| M6 | agent 能照着做的接入与提交流程 | M0，部分依赖 M2 | Agent native、统一接入 |

M6 和 M3–M5 可以并行：M6 只依赖 M0 的 CI，以及 M2 的 harness 注入（agent 结果进入面板需要它）。

## M0 仓库、CI 与文档站

之后每个里程碑都要靠 CI 证明“新克隆能跑通”，所以先把仓库放上 GitHub，让检查真正跑起来。仓库是私有的，文档站以本地预览为主，不要求 GitHub Pages 上线。

- [x] 未推送的历史里去掉不能公开的文件：桌面平台配置里的宿主机路径改为 `DYNBENCH_IMAGES` / `DYNBENCH_NATIVE` 环境变量，验收时的账户快照不进仓库并加进 `.gitignore`；机器名和账户名只在运行时从 `DYNBENCH_PRIVATE_NAMES` 读取。
- [x] 推送到 GitHub，CI 两个任务（Python 3.11/3.12 测试，文档站构建与泄漏检查）都通过。
- [x] 合作者新克隆后按 `site/README.md` 一条命令在本地预览文档站；`pages.yml` 每次构建并保留产物，部署到 Pages 要等仓库变量 `PAGES_ENABLED` 设为 `true` 才开启。
- [ ] 配置 CODEOWNERS 与分支保护。
- [ ] 确定代码许可证。

验收：

- 在空目录新克隆，按 QUICKSTART 走一遍，全部退出码为 0。
- main 分支要求 CI 通过才能合并。
- 新克隆里 `cd site && npm ci && npm run dev` 能打开站点；构建产物的泄漏检查为 0 条（本机路径、主机名、IP、账户信息）。
- 仓库根目录有 LICENSE；首页装饰立绘写明不在代码许可范围内。

## M1 模型网关

现在 key 由环境变量直接透传进容器，接入每家模型都要单独写配置。先把模型接入收拢到一个网关，后面的 harness 注入和正式评测都走它。

- [x] 模型接入层基于 [magpie](https://github.com/yetone/magpie) 构建：按 commit 固定引入，订阅、API key 和本地模型统一成 OpenAI / Anthropic / Gemini 兼容接口，与 direct、ModelRouter 并列作为网关。
- [x] 经 magpie 的评测请求只指定单个 `provider/model`、不用路由组，失败直接报错不回退；每次请求记下实际服务的模型和用量。
- [x] 每次运行由宿主签发临时网关 key（限定模型与预算），容器只拿到网关地址和这把 key，真实凭证留在宿主。

验收：

- 同一道题经 direct 和经 magpie 各跑一次，结果行字段一致；结果行里有 `served_model` 和用量。
- 配置了路由组或回退的请求被拒绝，并给出明确错误。
- 临时 key 超出预算或换用别的模型时被网关拒绝；运行结束后 key 失效。
- 容器内的环境变量、文件和运行证据里都找不到真实凭证（加一条回归测试）。
- magpie 的版本固定在某个 commit，升级要单独提交。

2026-11-02 在测试机上验收：magpie 固定在 `a3768cd`，经 OpenAI 兼容接口接一个外部模型。同一道题 direct 和 magpie 各跑一次，答案、字段和用量一致，`served_model` 分别是 `<model>` 和 `<provider>/<model>`。临时 key 换模型返回 `gateway_refused`，30 token 预算在第三次请求返回 `budget_exhausted`，撤销后探测为 401。示例 harness 在 `gateway-only` 网络下经临时 key 跑完 5 个 pilot benchmark 各 1 题，全部通过；报告和运行状态里找不到真实凭证，容器只能连到网关。凭证隔离的回归测试在 `tests/test_magpie.py`。

## M2 harness 注入与初始化

DynBench 的核心要求是每次运行都把 harness 正确装进容器、初始化好，再开始计时。Codex、Claude Code 这类现成 agent 是第一批要接的。

- [ ] 每次运行都把 harness 正确注入并初始化到任务容器：镜像按 digest 固定，版本与配置哈希写进结果行，健康检查通过后才开始计时。
- [ ] Codex / Claude Code 镜像改为按固定版本安装 CLI，配置文件由宿主按任务生成，不带本机登录状态。
- [ ] Codex / Claude Code 经模型网关接通模型，在任务容器里跑真实任务。
- [ ] 正式 Dockerfile 与镜像构建，桌面镜像可复现。
- [ ] 更小的基础镜像与预构建缓存。

验收：

- 结果行有 harness 镜像 digest、harness 版本、配置哈希和健康检查耗时；健康检查失败时记为 `harness_error`，不计入模型失败。
- 换一台干净主机，从 Dockerfile 重新构建，得到相同的 CLI 版本和配置哈希。
- 镜像里没有任何登录状态目录；只用 M1 的临时 key 就能跑通。
- Codex 和 Claude Code 各在 Terminal-Bench 上跑完至少 3 题，判分走上游测试，reference 没有进入 agent 输入。
- 桌面镜像按文档从零构建，层的哈希与锁文件一致。

## M3 正式规模

现有 benchmark 都是小切片，只能证明流程走得通。这一步把它们扩到能出分数的规模，再补上清单里还没接的 benchmark。

- [ ] 现有小切片扩到能出正式分数的规模。
- [x] 按清单接入剩下的 benchmark（MMMU-Pro、SWE-bench Verified）；首批 10 个见 [integration_plan.md](integration_plan.md)。
- [x] MMMU-Pro：direct-api 支持图像输入，并把图像摘要纳入 prompt 哈希。
- [x] MMMU-Pro：核对图像资产许可，只登记可分发的切片（图像不进仓库，只记 sha256）。
- [x] SWE-bench Verified：新增仓库级补丁题型，载入仓库快照、收集补丁、在官方评估镜像里跑测试。
- [x] SWE-bench Verified：按实例固定环境镜像 digest（官方预构建镜像，不在本地构建）。
- [ ] 跨 benchmark 对齐：同协议分组汇总，加置信区间。
- [ ] 代码、浏览器等专用 runner，硬超时与隔离。
- [ ] 实际价格与账单对账，裁判和工具逐步计费。

验收：

- 每个 benchmark 至少 100 题（或上游全集），可以断点续跑；中断后重跑不重复付费。
- 汇总表每格带 95% 置信区间，只把同协议的结果放在一起比较。
- MMMU-Pro 上，不支持图像的模型在付费调用前就被拒绝；支持图像的模型跑通至少 20 题。
- SWE-bench Verified 用上游金标补丁跑全部通过、用空补丁跑全部失败，然后再跑模型。
- 超时的 runner 一定被杀掉，容器被回收（加一条回归测试）。
- 一轮正式运行的估算费用与供应商账单相差不超过 5%。

## M4 首个 SOTA-Fail 快照

有了正式规模的分数，才能可信地说“当前最强的模型都做不对”。这一步把发现、调度、复测和审核串起来，发布第一份快照。

- [ ] 论文、RSS、GitHub、Hugging Face 的发现与版本观察器。
- [ ] 安装定时任务，接通自动评测执行器。
- [ ] 当前强模型面板的 100 题候选复测。
- [ ] 跨运行证据汇总、模型面板冻结与状态迁移。
- [ ] 2000 题以上的相似度后端与重复簇裁决。
- [ ] 人工审核后发布首个 SOTA-Fail 快照。
- [ ] 周榜、月榜页面与覆盖矩阵。

验收：

- 上游出新版本后，下一次 `maintain daily` 能发现它，并只对变化的部分排队。
- 定时任务连续运行 7 天，没有重复付费，预算不超上限。
- 快照里每道题都有：冻结的模型面板、每个模型的有效尝试、审核记录，且单一来源家族不超过 5%。
- Control 题的通过率落在预期区间内，漂移检查通过。
- 站点的周榜页面从快照文件生成，覆盖矩阵上能看出哪些 benchmark 和模型还没覆盖。

## M5 首批 Evolving 事件

- [ ] 积累独立复测结果，发布首批 Evolving 事件。

验收：

- 每个事件都有失败基线和两次独立成功，并经 `evolve confirm` 确认。
- 协议修订（换提示词、换预算、换判分器）不会被记成能力突破。
- 月度冻结后的集合不再改动，之后的变化记到下个月。

## M6 Agent native 与社区提交

目标是让一个 agent 只读仓库里的契约，就能接入一个新 benchmark 或提交一份结果，维护者只审结果。

- [x] 编写 add-benchmark skill（`.claude/skills/add-benchmark/SKILL.md`，2026-11-15）：两次复测，ARC-Challenge 人工介入 0 次，Omni-MATH 1 次（补跑 certify）。
- [ ] 提供 DynBench 的 MCP 服务：agent 通过它查接入清单、跑离线校验、提交结果。
- [ ] 上游出新版本时自动开草稿 PR：追踪、提取、校验一条线走完。
- [ ] 接通 Issue 元数据与证据资产获取，提交在 Issue 上得到自动反馈。
- [ ] agent 结果进入标准评测面板和题集。
- [ ] 配置 PyPI / OCI 发行身份和正式发布流程。

验收：

- 让一个没看过本仓库的 agent 只用 skill 和 MCP 服务接入一个小 benchmark，`bench validate` 和 `bench controls` 都通过，维护者没有手动改代码。
- MCP 服务没有密钥也能用；提交结果之前先跑完和 CI 相同的离线校验。
- 上游版本变化能自动产生一个草稿 PR，CI 在上面跑通。
- 在 Issue 里提交结果后，几分钟内得到校验结果评论。
- 打一个版本 tag 后，wheel 和镜像由发布工作流构建并推送，不需要在本机操作。
- M2 里 Codex / Claude Code 的结果和 direct-api 的结果出现在同一张面板上，按 harness 区分。

## 以后再做

这些依赖外部条件（硬件、平台、上游数据），不阻塞前面的里程碑。

- [ ] 原生音频、视频输入。
- [ ] GPU 运行层。
- [ ] Windows、macOS 上 Docker Desktop 的真实 runner 验收。

[开发进度](implementation_status.md) · [接入 benchmark](../arch/adding_benchmarks.md)
