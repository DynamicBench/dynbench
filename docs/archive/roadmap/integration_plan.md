# 首批 10 个 benchmark 的接入计划

记录日期：2026-11-03。M3 要求 benchmark 扩到能出正式分数的规模，并补上清单里还没接的。这份计划挑出第一批 10 个，覆盖问答、文本输出、代码、多模态、终端 agent、仓库级补丁，以及 Linux、Windows、macOS 三个桌面环境，并写清每个 benchmark 从发现到汇报要走完的流程。

## 每个 benchmark 都要走完的流程

1. **追踪**：在 `configs/sources.json` 登记上游位置和观察方式。Hugging Face 数据集按数据集 commit 观察，GitHub 仓库按 `git ls-remote` 的分支 head 观察；`dynbench maintain daily` 发现新版本时只对变化的部分排队。
2. **固定**：切片脚本只读按 revision 和 sha256 固定的上游文件，哈希不符就停；`source.json` 写明数据集、revision、文件、sha256、许可和选题规则。
3. **接入**：题目里给模型看的内容放 `payload`，判分用的放 `reference`；catalog 条目注明题型、来源和 `requires`。
4. **校验**：`bench validate` 检查 reference 没有进入模型输入；`bench controls` 不调模型，证明判分器拒绝错误答案，有金标的题型同时证明它接受金标。
5. **实测**：用一个外部 OpenAI 兼容模型跑 `bench run --journal --resume`，中断后重跑不重复付费；结果行带 `served_model`、用量和协议哈希。
6. **汇报**：结果写进 `results/`，inventory、推进清单、开发进度和更新日志随之更新，文档站从这些文件生成。

## 第一批 10 个

| 类别 | benchmark | 题型 | 要补的能力 | 许可与分发 |
| --- | --- | --- | --- | --- |
| 问答 | SuperGPQA | `mcq`（最多 10 个选项） | 无 | ODC-BY，切片可提交 |
| 数学 | AIME 2025 | `math`（整数答案） | 无 | CC BY-NC-SA 4.0，只用于非商业评测 |
| 数学 | MATH-500 | 新题型 `math-expr` | LaTeX 答案规范化后比较 | 上游未标许可，题目来自 MATH（MIT） |
| 文本输出 | IFEval | 新题型 `instruction-following` | 上游指令检查器的纯 Python 实现 | Apache-2.0 |
| 代码 | HumanEval+ | `code` | 带 numpy 的判分镜像 | Apache-2.0 |
| 多模态 | MMMU-Pro | 新题型 `mcq-image` | direct-api 发送图像，图像摘要纳入 prompt 哈希 | Apache-2.0；图像不进仓库，只记 sha256，运行时从固定的上游文件取 |
| agent / Linux | Terminal-Bench | `terminal` | 扩大切片 | Apache-2.0 |
| agent / Linux | SWE-bench Verified | 新题型 `swe-patch` | 在官方评估镜像里给模型 shell，收集补丁，跑 FAIL_TO_PASS / PASS_TO_PASS | 上游未标许可，题目来自公开仓库 |
| Linux 桌面 | OSWorld | `desktop` | 已接入，重新验证 | Apache-2.0 |
| Windows 桌面 | Windows Agent Arena | `desktop` | 已接入，重新验证 | MIT |
| macOS 桌面 | macOS 移植任务 | `desktop` | 已接入，重新验证 | 本仓库移植 |

GPQA 需要登录授权，且上游要求不要公开题目，这一批不接。LiveCodeBench 和工具调用类 benchmark 留到下一批。

## 顺序

1. 观察器：加 Hugging Face 数据集和 git 远端两种观察方式，把所有已接入的 benchmark 登记进 `configs/sources.json`。
2. 问答与文本：SuperGPQA、AIME 2025、MATH-500、IFEval、HumanEval+、MMMU-Pro，各自先过 `validate` 和 `controls`。
3. agent 与 Linux：SWE-bench Verified 新题型，金标补丁全部通过、空补丁全部失败；Terminal-Bench 扩大切片。
4. 桌面：三个桌面环境各跑一遍 controls（负控制 + oracle）。
5. 实测：每个 benchmark 用外部模型跑一轮，记录通过率、失败原因和费用。
6. 文档与 CI：inventory、推进清单、开发进度和更新日志更新，跑一遍与 CI 相同的检查。

## 验收

- 10 个 benchmark 都在 catalog 里，都能被 `maintain daily` 观察到版本。
- 每个 benchmark 的 `validate` 和 `controls` 全部通过；有金标的题型证明金标能通过。
- 每个 benchmark 至少有一轮真实模型的结果，断点续跑不重复付费。
- 仓库里没有凭证、本机路径、主机名和地址；不可分发的资产（图像、授权数据）只记哈希。

## 结果（2026-11-03，测试机）

证据在 `results/acceptance/m3-20261103/`（只有计数和哈希，`summary.json` 由 `scripts/acceptance/summarize_bench_reports.py` 生成）。实测模型是一个外部 OpenAI 兼容模型，经它自己的网关调用，输出上限 8192 token。SimpleQA 的裁判也用它。每个 benchmark 只跑一个小切片、每题一次，不是榜单分数。

| benchmark | 切片 | controls | 实测通过 | 备注 |
| --- | --- | --- | --- | --- |
| SuperGPQA | 10 | 3/3 | 9/10 | |
| AIME 2025 | 10 | 3/3 | 9/10 | 第一轮 1 题在约 6 分钟时传输错误，超时改为 900 秒后只重跑这一题，通过 |
| MATH-500 | 10 | 60/60 | 9/10 | 判分器 v1 只有 2/10：模型写 `FINAL: \(12\)`，参考答案写 `11,\! 111`，两处都没规范化。v2 修复后重新调用模型 |
| IFEval | 10 | 104/104 | 8/10 | |
| HumanEval+ | 5 | 38/38 | 4/5 | 代码在无网络的 numpy 判分镜像里执行 |
| SimpleQA | 10 | 6/6 | 4/10 | 上游裁判提示词 |
| MMMU-Pro | 5 | 33/33 | 5/5 | 图像经 API 发送，sha256 进 prompt 哈希 |
| SWE-bench Verified | 3 | 20/20 | 3/3 | 第三题第一轮就传输错误，补丁为空，报告里当时记成了失败；900 秒超时下重跑，通过 |
| Terminal-Bench | 22 | 44/44 | 15/22 | 空操作全失败、参考解全通过。第一轮 14/22，其中 4 题传输错误；900 秒超时下重跑这 4 题，1 题通过 |
| OSWorld | 3 | 6/6 | 本轮未跑模型 | |
| Windows Agent Arena | 3 | 6/6 | 本轮未跑模型 | |
| macOS 移植任务 | 3 | 6/6 | 本轮未跑模型 | |

本轮修掉的问题：

- `math-expr` 判分器 v2：去掉 FINAL 行外层的 `\(...\)` / `\[...\]`，纯数字去掉千位分隔逗号（`1,2,3` 这类列表不受影响）。
- Terminal-Bench 去掉 `catch-me-if-you-can`：它的 compose 命令要启动服务，我们的容器只运行 `sleep infinity`，参考解因此失败。切片现在 22 题。
- agent 题型（`terminal`、`swe-patch`）一次回复都没拿到的回合，`passed` 记为空值，不再算作模型失败。
- 所有传输错误都在约 367 秒时结束，正好是 120 秒客户端超时连试三次加退避：模型长时间思考时一个回复超过 120 秒。新增模型配置项 `timeout_s`（默认 120），本轮重跑用 900 秒，6 道题全部拿到回复。第一轮的报告放在 `superseded/`。
- 同一秒结束的两次运行会写到同一个报告文件，后写的覆盖前一个；默认文件名现在冲突时加后缀。

上游漂移复查：OSWorld 上游比固定的 `044bc33` 多 44 个提交，改动在 `desktop_env.py` 的按键自动重复和 `general.py` / `utils.py` 新增的 metric。我们的 3 个任务只用 `exact_match` 和 `vm_command_line`，这两处没变，所以保持原来的固定版本。WAA、Hugging Face 数据集和 Terminal-Bench 都与固定版本一致。

## 与上游协议的对齐

判分规则都来自上游；提示词和 agent 协议有几处是我们自己的，分数因此不能直接和上游榜单比。

| benchmark | 与上游一致 | 不同之处 |
| --- | --- | --- |
| SuperGPQA | 题目、选项、答案字母 | 提示词要求以 `FINAL: <字母>` 结尾，不用上游的 few-shot / CoT 模板 |
| AIME 2025、MATH-500 | 题目和参考答案；MATH-500 用 hendrycks `math_equivalence` 的移植 | 同样是 `FINAL:` 模板；另外去掉千位分隔逗号 |
| IFEval | 严格 prompt 级准确率，检查器移植自固定提交的 `evaluation_lib` | 需要 langdetect / NLTK 的 5 类指令不支持，切片里不含这些题 |
| HumanEval+ | HumanEval 提示词，用 plus 测试判分 | plus 测试不给模型看 |
| SimpleQA | 原样使用上游 `GRADER_TEMPLATE` 和裁决解析 | 裁判模型不是上游用的那个 |
| MMMU-Pro | 题目、图像、答案 | `<image N>` 改写为 `[image N]`；最多 10 个选项 |
| SWE-bench Verified | 官方实例镜像，按 swebench 4.1.0 的 apply 回退和 FAIL_TO_PASS / PASS_TO_PASS 规则重写 | 模型用我们自己的 bash 代码块协议修改 `/testbed`；判分时 pip 离线安装 |
| Terminal-Bench | 任务、镜像、测试 | 无网络、pytest 固定到离线 wheel；agent 用 bash 代码块协议，不是上游的 tmux 会话 |
| OSWorld、WAA | 官方 setup controller、getter 和 metric（固定提交）；最多 15 步；不可行任务只有以 `fail` 结束才得分 | 观测只有截图（不给可访问性树），动作经 QMP 注入，不走 pyautogui；截图缩到 1280 宽 |
| macOS 移植任务 | 没有官方开放的 x86 evaluator，任务是本仓库写的 | 检查是 guest 里的 shell 命令；不可行任务按 OSWorld 规则判分 |

[推进清单](goal_plan.md) · [开发进度](implementation_status.md)
