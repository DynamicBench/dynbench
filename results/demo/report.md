# DynBench 试点运行报告

本次使用真实来源题目。模型输出为确定性模拟，仅用于检查流水线，不代表任何真实模型成绩。

- 运行：`mmlu-pro-demo`
- 数据快照：`mmlu_pro-53eccdad70ee3a25`
- 数据 revision：`b189ec765aa7ed75c8acfea42df31fdae71f97be`
- 协议哈希：`6f0f069f5a731d5aaaf68546f08e471206c4134e2074b9365e34165d96eafc53`
- 样本：42 题，14 个学科。
- 协议：自定义 zero-shot，明确 FINAL 选项；不能与官方 MMLU-Pro 成绩直接比较。

## 覆盖与结果

| 模型配置 | 计划尝试 | 有效判分 | 成功 | 失败 | 故障 | 未判分 | 未运行 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| demo_alpha | 84 | 71 | 8 | 63 | 5 | 8 | 0 |
| demo_beta | 84 | 74 | 10 | 64 | 4 | 6 | 0 |

故障、未判分和未运行始终保留在计划尝试分母中。conditional_accuracy 仅作为有效样本上的条件统计，不是完整覆盖成绩。

## 候选筛选

- 真实失败候选：0 题，仍需题目与面板审核。
- 模拟面板全部有效且失败：15 题，仅用于检查筛选逻辑。
- 正式 SOTA-Fail：0 / 1000，本轮未发布正式题集。

## 学科覆盖

| 学科 | 题量 |
| --- | ---: |
| biology | 3 |
| business | 3 |
| chemistry | 3 |
| computer science | 3 |
| economics | 3 |
| engineering | 3 |
| health | 3 |
| history | 3 |
| law | 3 |
| math | 3 |
| other | 3 |
| philosophy | 3 |
| physics | 3 |
| psychology | 3 |

## 数据与证据位置

本地 SQLite、原始模型文本和分数记录位于 `.local/`。公开 JSON 仅包含白名单摘要、哈希与证据 ID，不包含题目答案、原始输出、endpoint 或凭证。

重判追加 ScoreRecord；同一 run ID 再次执行会跳过已完成尝试，使用 --retry-errors 可以为失败槽位新增 Attempt。
