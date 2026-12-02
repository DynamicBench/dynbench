# MMLU-Pro 公开逐题证据与历史错题候选

本次导入的是真实公开模型输出，使用本地规则重新判分；未发起模型 API 请求。共同失败项是待复测的历史线索，不能代表当前强模型仍然失败。

- 导入 ID：`history-bfc1e87fd22010cee32c`。
- [上游仓库固定提交](https://github.com/TIGER-AI-Lab/MMLU-Pro/tree/f418b116db00b065c2aea046518d8fcf74d39872/eval_results)：`f418b116db00b065c2aea046518d8fcf74d39872`。
- 登记的公开结果包：48 个，本轮导入 4 个。
- 参考题库：12032 题，revision `b189ec765aa7ed75c8acfea42df31fdae71f97be`。
- 本地重新评分器：`rule/imported_explicit_choice/v2`。

## 对齐与重新评分

| 上游声明模型 | 原始记录 | 成功 | 失败 | 未判分或隔离 | 缺失题 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Qwen1.5-72B-Chat | 12032 | 4426 | 3366 | 4240 | 0 |
| gpt-4o-2024-08-06 | 12032 | 8526 | 2707 | 799 | 0 |
| claude-3-5-sonnet-20241022 | 12032 | 8852 | 2485 | 695 | 0 |
| gemini-3.1-pro | 12020 | 10955 | 1021 | 44 | 12 |

成功和失败仅统计题面、选项映射、学科与参考答案核对通过，且原始输出有明确唯一答案的记录。未判分与缺失不从原始记录或参考题库分母中删除。

题面、选项或参考答案变化按记录隔离；不会用题号相同来覆盖内容变化。重复记录、无原始输出、答案解析歧义、越界选项，以及原预测与重新解析不一致，都不构成失败证据。

## 历史共同失败候选

- 所选 4 个结果包均有有效失败证据：**415 题**。
- 有失败但覆盖不足、且未观察到有效成功：290 题，另留待查。
- 正式 SOTA-Fail：0 / 1000；Evolving 突破事件：0。

这些包的完整执行协议及实际模型身份未确认。文件名中的 5-shot 仅作为上游声明保存，不据此认定不同模型使用相同提示、示例、预算或 grader。旧日志也不与当前 zero-shot runner 混排。

## 候选学科覆盖

| 学科 | 候选数 |
| --- | ---: |
| biology | 12 |
| business | 11 |
| chemistry | 19 |
| computer science | 17 |
| economics | 32 |
| engineering | 37 |
| health | 45 |
| history | 36 |
| law | 78 |
| math | 15 |
| other | 48 |
| philosophy | 31 |
| physics | 25 |
| psychology | 9 |

## 前 20 条候选索引

| 题号 | 学科 | 有效失败模型数 |
| --- | --- | ---: |
| mmlu_pro:test:125 | business | 4 |
| mmlu_pro:test:128 | business | 4 |
| mmlu_pro:test:240 | business | 4 |
| mmlu_pro:test:324 | business | 4 |
| mmlu_pro:test:473 | business | 4 |
| mmlu_pro:test:503 | business | 4 |
| mmlu_pro:test:554 | business | 4 |
| mmlu_pro:test:633 | business | 4 |
| mmlu_pro:test:662 | business | 4 |
| mmlu_pro:test:765 | business | 4 |
| mmlu_pro:test:807 | business | 4 |
| mmlu_pro:test:866 | law | 4 |
| mmlu_pro:test:901 | law | 4 |
| mmlu_pro:test:909 | law | 4 |
| mmlu_pro:test:912 | law | 4 |
| mmlu_pro:test:913 | law | 4 |
| mmlu_pro:test:934 | law | 4 |
| mmlu_pro:test:936 | law | 4 |
| mmlu_pro:test:946 | law | 4 |
| mmlu_pro:test:967 | law | 4 |

## 使用与复核

公开 candidates.jsonl 仅保留题号、revision 哈希和证据 ID；完整题面、选项、参考答案与证据位置保存在本地 imports 目录。原始回答和上游原预测保存在 SQLite，与新评分记录分开。

复测队列按学科均衡抽取，可直接交给现有 run 命令。当前面板不包含 GPT-6.1、Kimi K3、当前 Qwen 或 Opus 的已核验逐题证据，仍需补测；不能把旧 Qwen、GPT-4o 或 Sonnet 的失败归到新模型上。

模型发布日期或文件提交时间不当作执行时间；没有执行时间与同协议历史基线时，不生成跨月突破事件。
