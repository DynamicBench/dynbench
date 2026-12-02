# 官方模型报告中的 Benchmark 调研与试点选型

报告核查日期：2026-10-22；逐题证据更新：2026-10-23。近期官方报告主要强调代码 Agent、工具工作流、计算机操作和科学任务；早期代表性技术报告仍适合补齐基础能力来源。首轮选择 MMLU-Pro 验证数据与证据闭环，后续优先适配环境型任务。

以下是本轮查到的代表性报告和近期发布材料。技术报告、发布博客及系统卡分别标注；“重复出现”仅指所列材料，不代表已统计全行业使用频率。本文不转录模型分数，也不把不同 harness、预算、数据版本和工具设置下的分数混为同一协议。

## 代表性报告覆盖

| 官方材料 | 本轮确认的主要评测项 | 对接入的启示 |
| --- | --- | --- |
| [Qwen3 Technical Report](https://arxiv.org/html/2505.09388v1)，2025 技术报告 | Base：MMLU、MMLU-Pro、MMLU-Redux、BBH、SuperGPQA、GSM8K、MATH、EvalPlus 等；Post-training：GPQA-Diamond、LiveBench、IFEval、MATH-500、AIME 2024/2025、ZebraLogic、AutoLogi、BFCL v3、LiveCodeBench v5 等 | 区分 Base 与指令模型；MMLU-Pro 在文中属于 Base 评测，采用 5-shot CoT |
| [Qwen3.8-Max 官方发布材料](https://qwen.ai/blog?id=qwen3.8)，近期评测表 | Terminal-Bench 2.1、SWE-bench Pro、DeepSWE 1.1、PaperBench；CoWorkBench、SkillsBench、Toolathlon Verified；GPQA Diamond、HLE、IFBench、MRCR v2、LongBench v2 等 | 大量工作流与内部评测；列出名字不等于数据与 grader 已开放。本轮正文解析为空，近期项目名依据官方页面的可检索评测表登记，具体数据可用性仍需逐项核查 |
| [Kimi K2 技术报告](https://arxiv.org/html/2507.20534v1)，2025-07-28；[官方技术博客](https://www.kimi.com/en/blog/kimi-k2) | MMLU-Pro、MMLU-Redux、GPQA-Diamond、SuperGPQA、HLE；AIME、MATH-500、ZebraLogic；LiveCodeBench v6、SWE-bench Verified/Multilingual、TerminalBench、Aider-Polyglot；τ²-bench、AceBench | 同一 SWE-bench 下包含不同执行方式和尝试口径；不能只按 benchmark 名合并分数 |
| [Kimi K2.5 官方技术博客](https://www.kimi.com/en/blog/kimi-k2-5)，代表性多模态评测 | HLE、AIME 2025、HMMT 2025、GPQA-Diamond、IMO-AnswerBench；BrowseComp、WideSearch；SWE-bench Verified/Multilingual/Pro、Terminal-Bench 2.0；MMMU-Pro、ZeroBench、WorldVQA、OmniDocBench、LongBench v2 等 | 工具、上下文管理、thinking 模式和重复次数均影响协议。官方处理部分服务故障的方式与本项目不同，应单独记录 |
| [Kimi K3 技术报告 v2](https://arxiv.org/html/2607.24653v2)，2026-08-07；[官方技术博客](https://www.kimi.com/en/blog/kimi-k3) | GPQA Diamond、HLE；DeepSWE 1.1、Terminal-Bench 2.1、Program Bench、SWE Marathon、FrontierSWE、PostTrain Bench、MLS Bench Lite；OfficeQA Pro、SpreadsheetBench 2、MCP Atlas、AutomationBench、BrowseComp；MMMU-Pro、PerceptionBench、ZeroBench 等 | 脚注明确不同 Agent harness、GPU 环境和 Judge；报告还区分单步与 Agent 任务的 top-p，不能从博客概括成全任务统一参数 |
| [DeepSeek-R1 官方报告与结果表](https://github.com/deepseek-ai/DeepSeek-R1)，代表性开放模型材料 | MMLU-Pro、GPQA-Diamond、IFEval、SimpleQA、FRAMES、AIME、MATH-500、LiveCodeBench、Codeforces、SWE-bench Verified 等 | 补充基础能力来源；保留生成长度和采样口径，不能把多次采样统计等同于单次可靠成功 |
| [GPT-6.1 Sol 官方发布评测](https://openai.com/index/introducing-gpt-6-1-sol/)，2026-09-29；[API 模型文档](https://developers.openai.com/api/docs/models/gpt-6.1-sol) | DeepSWE 1.1、GDP.pdf、AutomationBench 1.0.6、OSWorld 2.0 offline、Terminal-Bench Science 0.1，以及内部事实性评测 | 这是近期发布评测，不是公开全量 benchmark 清单；OSWorld 使用 partial reward，不能直接当作二元通过率 |
| [Claude Opus 5.5 官方发布评测](https://www.anthropic.com/claude-opus-5-5)，近期材料 | Terminal-Bench 4.0、FrontierCode v1.1、CursorBench 4.0、GDPval-AA v2.1、AutomationBench、HLE with tools、Terminal-Bench-Science 0.1、OSWorld 2.1、Chartography | 部分评测采用 fallback 模型；必须保存系统身份，不能只把结果记到一个模型名下 |

## 来源池与接入优先级

这些优先级是本项目的工程选择。除首个 MMLU-Pro 数据源外，本轮未逐一完成数据、资产、执行环境及分发许可审核。

| 能力方向 | 所列报告中重复出现或近期重点采用的 benchmark | 初步接入判断 |
| --- | --- | --- |
| 综合知识与科学推理 | MMLU-Pro、GPQA-Diamond、HLE、SuperGPQA | MMLU-Pro 先接；GPQA 检查访问条件；HLE 需处理多模态与短答案判分 |
| 数学与逻辑 | AIME、MATH-500、HMMT、ZebraLogic、AutoLogi | 适合后续文本来源；数学等价性与原始题目权利需另审 |
| 程序生成 | LiveCodeBench、EvalPlus | 后续需要隔离代码运行环境；先固定题目时间段和官方测试版本 |
| 仓库级软件工程 | SWE-bench Verified/Pro/Multilingual、DeepSWE 1.1、FrontierCode | 很符合能力边界目标，但先建设容器、Agent 生命周期和资源预算 |
| 终端与科研 Agent | Terminal-Bench 2.0/2.1/4.0、Terminal-Bench Science 0.1、PaperBench | 优先作为第二阶段研究对象；不同版本及 Science 分支独立登记 |
| 搜索与工具 | BrowseComp、WideSearch、τ²-bench、BFCL、MCP Atlas、AutomationBench | 需要受控工具与可复现服务；不能由直接问答 runner 代替 |
| 办公与计算机使用 | GDP.pdf、GDPval-AA、SpreadsheetBench、OSWorld | 需资产、产物和环境验收；GDP.pdf 与 GDPval-AA 不是同一个 benchmark |
| 多模态与长上下文 | MMMU-Pro、ZeroBench、OmniDocBench、PerceptionBench、MRCR v2、LongBench v2 | 后续按模型能力、资产许可和评分依赖分别适配 |

## 首个数据源 MMLU-Pro

[官方数据卡](https://huggingface.co/datasets/TIGER-Lab/MMLU-Pro)提供多学科选择题，声明 MIT 许可；[官方仓库](https://github.com/TIGER-AI-Lab/MMLU-Pro)提供评测实现。数据包含 `question_id / question / options / answer / answer_index / category / src`，适合固定题号、保留来源并进行确定性评分。

本轮冻结以下来源信息，完整机器可读配置见 `../../registry/benchmarks/mmlu_pro.json`：

- HF revision：`b189ec765aa7ed75c8acfea42df31fdae71f97be`。
- 文件：`data/test-00000-of-00001.parquet`，4,144,185 字节。
- SHA256：`0e24a191921c2f453518a537a8b2117bd137e7714d4ef1565e9ba06c1ecb9ad8`。
- 原始 test split：12,032 道题；本轮每学科选 3 道，共 42 道。
- 抽样：按题号和 seed 的 SHA256 在学科内排序，再按学科轮流取题；保留选项顺序与原始题面。
- 评分：自定义 zero-shot 提示，要求 `FINAL: A` 形式的明确选项；缺失、歧义或越界答案记为 `unscored`，不加入失败证据。
- 执行器只接收题面、选项和学科，不接收答案及上游参考推理。

选择它是为了快速验证基础设施。它并非本轮发现的最新困难 benchmark，也不保证这些样本能让当前强模型失败。正式 SOTA-Fail 还需要扩展来源、完整强模型面板、坏题检查、近重复复核及独立证据。

本轮数据留在 `.local/`，只公开索引与结果摘要。保留上游 `src`，后续分发题面时继续核查原始来源归属，避免把数据卡许可当成所有衍生资产的统一许可。

## 下一数据源的决定条件

先以真实模型完成本试点，核对失败题和评分。随后优先比较 Terminal-Bench 与 SWE-bench 系列的官方 runner：能固定版本、许可清楚、能本地隔离运行、验收可靠且成本可控的来源先接。近期报告中的内部评测先登记为索引，不因报告展示成绩就假定可以提取逐题数据。

## 已接入的公开逐题证据

报告汇总分不能推断具体错题，但 benchmark 官方仓库可能另外提供逐题结果。[MMLU-Pro 固定提交的 eval_results 目录](https://github.com/TIGER-AI-Lab/MMLU-Pro/tree/f418b116db00b065c2aea046518d8fcf74d39872/eval_results)含 48 个结果包。本轮已固定并导入其中四包，累计 48,116 条记录：Qwen1.5-72B-Chat、GPT-4o-2024-08-06、Claude-3-5-Sonnet-20241022、Gemini-3.1-Pro。包名是模型身份线索，不能独立验证实际模型。

[上游评测代码](https://github.com/TIGER-AI-Lab/MMLU-Pro/blob/f418b116db00b065c2aea046518d8fcf74d39872/evaluate_from_api.py)保存题号、原预测及原始回答。本项目保留这些记录，再用严格的明确选项解析与固定参考题库重判；不采用其随机回退或任意末尾字母解析。

与当前 test split 对齐后，得到 415 道四包均有有效失败记录的候选，覆盖全部 14 个学科。题面、选项、参考答案变化及不明确输出均隔离，详见 [历史证据报告](../../results/history/report.md) 和 [机器可读证据目录](../../registry/evidence/mmlu_pro_results.json)。

这使初步筛选不必重新生成所有模型答案。下一步先在均衡抽取的 100 道候选上补测当前模型，建立协议完整的新基线。完整生成协议、执行日期不明确的旧日志只能作为历史线索，不直接产生正式 SOTA-Fail 或 Evolving 事件。

## 2024–2026 前沿与经典 Benchmark 全景清单更新（2026-11-29 程序化全景普查）

为避免人工盘点遗漏，本轮对 **arXiv 2024–2026（经 HF Papers API 索引 882 篇）**、**Hugging Face Hub（560+ 高赞/高下载数据集）**、**GitHub Search（200+ 高星评测仓库）** 以及四大主流开源评测注册表（**`harbor-framework/harbor-datasets` 102 项**、**`UKGovernmentBEIS/inspect_evals` 131 项**、**`EvolvingLMMs-Lab/lmms-eval` 372 项**、**`open-compass/opencompass` 260 项**）进行了程序化交叉挖掘，并对每一项候选通过 Hugging Face / GitHub API 实测核验仓库可达性、许可与门禁状态。

经去重核验后，于 `configs/benchmarks/tracker.json` 累计增补 **193 个** 2024–2026 前沿与经典基线基准（其中 2024 年基准累计跟踪 **107 项**），全库跟踪与已接入总规模达到 **298 个**（已接入 34 个 / 39 条目 / 27 L1 认证，覆盖全部 13 个能力领域）：

| 能力领域 | 总规模 | 2025–2026 前沿代表 | 2024 核心基准代表 | 早期经典基线 |
| --- | ---: | --- | --- | --- |
| 多模态 / 空间 / OCR / 音视频 (`multimodal`) | **52** | ZeroBench、Video-MME v2、VSI-Bench、OmniSpatial、ChartQAPro、OmniDocBench、olmOCR-Bench、OCRBench v2、EMMA、VCode、MMAR、WorldSense | CV-Bench、MathVerse、MMT-Bench、MuirBench、MEGA-Bench、MMLongBench-Doc、DP-Bench、MVBench、MLVU、LVBench、TempCompass、TemporalBench、3DSRBench、Big Bench Audio、VL-RewardBench、Plot2Code、Design2Code、MATH-Vision、Video-MME、LongVideoBench、MMAU、VoiceBench、BLINK、V*Bench、MME-RealWorld、MMStar、HallusionBench、CharXiv | MMMU / MMMU-Pro、MathVista、MMBench、AI2D、DocVQA、CMMMU |
| 综合知识与前沿科学 (`knowledge`) | **40** | HLE / HLE-Diamond、PHYBench、MedXpertQA、LEXam、HiPhO、BixBench、ReplicationBench、NewtonBench、MMLU-ProX、Last Translation | LAB-Bench、ChemBench、DiscoveryBench、FinBen、Global-MMLU、MMLU-Redux 2.0、MixEval、Aya Eval、SciBench、SciKnowEval | GPQA Diamond、MMLU / MMLU-Pro、CMMLU、C-Eval、MedQA、PubMedQA、LegalBench、AGIEval、Belebele |
| Agent / 工具 / 联网 / 攻防 (`agent`) | **40** | GAIA 2、BountyBench、CyberGym、CVE-Bench、SkillsBench、Toolathlon、BrowseComp-Plus、WideSearch、ClawBench、WildClawBench、MCP Atlas、AutomationBench、DRACO、DABstep、MedAgentBench、ACEBench | WorkArena++、WebVoyager、AssistantBench、TravelPlanner、ToolSandbox、BALROG、TheAgentCompany、AppWorld、Cybench、BFCL / τ²-bench | GAIA、Mind2Web、WebArena、AgentBench |
| 仓库级软件工程 (`swe`) | **31** | DeepSWE v1.1、Terminal-Bench 2.1 / 4.0、SWE-bench Pro、SWE-bench Live、Multi-SWE-bench、FeatureBench、SWE-Lancer、GSO、CRUST-Bench、SlopCodeBench、BeyondSWE、SWE-Explore、SREGym、DevOps-Gym、GitGoodBench、ProgramBench、SWE Atlas | SWE-bench Verified、OpenRCA、ScienceAgentBench、Commit0、MLE-bench、RE-Bench、CORE-Bench | — |
| 数学与形式化证明 (`math`) | **30** | IMO-AnswerBench、ArXivMath-2026、HMMT Feb 2026、BeyondAIME、AMO-Bench、OlymMATH、IneqMath、ProcessBench、LiveMathBench | U-MATH、OlympiadBench、Omni-MATH、PutnamBench、FrontierMath、LiveBench Math、GSM-Symbolic、GSM-Plus | MATH-500、AIME、GSM8K、MGSM、miniF2F |
| 代码生成 / SQL / 内核 / 硬件 (`code`) | **20** | KernelBench、CVDP、Spider 2.0、AlgoTune、LiveCodeBench Pro | LiveCodeBench、BigCodeBench、USACO、SciCode、CRUXEval、Aider Polyglot | HumanEval / HumanEval+、MBPP / MBPP+、BIRD-SQL、DS-1000、CodeContests |
| 安全 / 红队 / 提示注入 (`safety`) | **17** | AgentDoG、CyberSecEval 2/3/4、MASK | WMDP、AgentDojo、AgentHarm、HarmBench、StrongREJECT、JailbreakBench、SORRY-Bench、WildGuardTest、CoCoNot、PrivacyLens、InjecAgent、MSSBench、VLSBench | XSTest |
| 指令遵循 / 写作 / 裁判元评测 (`instruction`) | **15** | RewardBench 2、Arena-Hard-Auto v2、IFBench、Multi-IF、WritingBench、JSONSchemaBench、MultiChallenge、Role-Play-Bench | JudgeBench、FollowBench、ComplexBench、WildBench、AlpacaEval 2.0 | IFEval、MT-Bench |
| 逻辑与抽象推理 (`reasoning`) | **15** | ARC-AGI-2 / ARC-AGI-3、BBEH、EnigmaEval、ZebraLogic | NaturalPlan、RuleArena、MuSR、LiveBench Reasoning | ARC-AGI-1、BIG-Bench Hard、ACPBench、ARC-Challenge |
| 长上下文与跨会话记忆 (`long-context`) | **14** | CL-bench、LongMemEval、LongBench v2、NoLiMa、MRCR v2 | RULER、HELMET、InfiniteBench、BABILong、LongCite、LoCoMo、LongGenBench、ChatRAG Bench、NeedleBench | — |
| 事实性 / 幻觉 / 拒答校准 (`factual`) | **13** | SimpleQA Verified、AA-Omniscience、AbstentionBench、HealthBench、SealQA、BullshitBench | SimpleQA、Chinese-SimpleQA、CRAG、RAGBench、FRAMES、FinanceBench | TruthfulQA |
| 桌面与移动端 GUI (`gui`) | **7** | OSWorld 2.x、ScreenSpot-Pro、OSWorld-G | OSWorld-Linux、WindowsAgentArena、AndroidWorld、VLABench | — |
| 办公交付物与企业流程 (`office`) | **6** | GDPval-AA、OfficeQA、CRMArena-Pro、Finance Agent Benchmark、AA-Briefcase | SpreadsheetBench | — |

完整机器可读状态（含阶段、优先级、许可、上游仓库、接入 kind 与认证记录）见 `configs/benchmarks/tracker.json` 与动态 WebUI `/benchmarks/`。
