# 动态 Benchmark 开源项目计划

> 项目名：DynBench｜计划版本：v0.2｜更新日期：2026-10-22
> 目标：维护一个含 1,000 道代表性任务的 SOTA-Fail 题集，以及持续记录能力突破的 Evolving 动态题集；统一模型、Judge 与 Agent 接入和运行环境，以开源项目持续运营。
> 本文为实施设计；接口、目录、命令和时间安排不代表已完成开发或发布。

## 1. 产品定义与更新节奏

| 产品 | 规模与准入 | 用途与更新方式 |
| --- | --- | --- |
| **SOTA-Fail** | **该题集自身目标为 1,000 道**去重任务。在版本声明的模型面板、协议和有效尝试次数内，未观察到通过 | 探索能力边界；每周发布不可变快照。已被可靠解决的任务从后续版本退出，再从合格候选池补入 |
| **Evolving** | **动态集合，不固定题量，也不占 SOTA-Fail 名额**。上期有充分失败记录，本期出现经复测确认的成功 | 每日追加候选证据、每周更新已确认事件；提供按月、能力、模型和来源过滤的视图 |
| **Control** | 独立保留约 **100 道**有稳定结果、覆盖主要任务类型的校准题 | 检查接口、评分器和环境漂移；默认冻结，必要修订另发版本 |

SOTA-Fail 同时公布 `target_size=1000` 和 `actual_size`。试点从小规模起步，证据不足时公布缺口，不用坏题、缺测题或重复题补齐。Evolving 按事件保存、按题目展示，同一题被多个模型解决时追加证据，不重复增加题量。

**每天本地扫描与提取，每周审核并发布，每月形成冻结比较队列。** 模型运行按预算增量调度，不意味着每天全量重跑。参评系统只有在相同题集快照和协议下才能比较分数；滚动题集前后总分不能直接解释为能力增长。

SOTA-Fail 为空仅说明当前覆盖的题目各自曾被某个被测模型解决，不说明某个模型稳定解决全部题目，也不说明 Agent 已没有能力边界。

## 2. 系统分工与关键实体

### 2.1 本地维护与公开发布

- **本地维护端**：运行每日扫描器与 Agent，维护 SQLite 状态库、下载缓存、模型/Judge 配置、提取队列、失败复测、结果复核和发布候选包。
- **GitHub 开源端**：保存代码、公开配置、来源与版本索引、题集 manifest、可公开结果摘要及文档；Actions 负责校验、榜单生成、GitHub Pages 和发行构建。
- **用户端**：安装 Python 包，配置自己的模型/Judge API 或 Agent，运行指定快照，自愿导出并提交结果。

```mermaid
flowchart TD
  A["本地每日扫描与提取"] --> B["去重、质量检查与模型复测"]
  B --> C["候选数据 PR"]
  D["用户 Issue 提交"] --> E["无密钥校验与本地复核"]
  E --> C
  C --> F["CI 与维护者审核"]
  F --> G["受保护主分支"]
  G --> H["榜单、文档与 GitHub Pages"]
  G --> I["周题集与软件发行"]
```

### 2.2 核心实体

以下是数据契约；第一版用类型化 Python 数据结构、JSON Schema 与 SQLite/文件实现，无须拆成多个服务。

| 实体 | 定义与关键字段 |
| --- | --- |
| `BenchmarkSource` | 一个上游 benchmark 项目。稳定 `benchmark_id`、别名、论文/仓库/数据地址、来源家族、许可证、追踪策略、观察引用和检查时间 |
| `BenchmarkVersion` | 上游某个固定内容快照。版本标签、Git/HF revision、资产与 grader 哈希、发布时间/发现时间、父版本、变更类别及处理记录 |
| `Problem` / `ProblemRevision` | 前者是题目稳定身份，后者是具体题面、答案和资产版本。保存上游题号、内容哈希、来源关系、重复簇、多样性标签、审核状态 |
| `TaskSpec` | 某题执行契约。绑定题目 revision、输入渲染、runner、提示词、工具权限、资源预算、环境和评分定义；生成 `protocol_hash` |
| `EnvironmentSpec` / `GraderSpec` | 环境声明 OCI digest 或专用平台要求；评分只允许 `rule / judge_model`，固定实现、阈值、rubric、依赖模型与版本 |
| `ModelEndpoint` | 运行时 API 配置：`config_id / model_name / url / key / protocol / capabilities`。凭证只在本地解析，不是公开数据实体 |
| `ModelSnapshot` | 被测模型或 Judge 的身份与时间：家族、请求名称、返回名称、可确认 revision、发布日期、首次可用时间、测试时间、身份核验程度 |
| `PanelSpec` | 某个 track 的筛选/复测模型清单、模型快照、尝试次数和通过判据；面板更新有版本，避免“当前所有模型”的范围不明确 |
| `EvalRun` / `Attempt` | 一次评测批次及其中的一次模型/Agent 执行。任务、模型、提示与解码配置、产物、轨迹、状态、成本和时间 |
| `ScoreRecord` | 对一次 Attempt 的一次判分。原生指标、通过判据、`passed`、grader/Judge 身份和证据；支持重判而不重新生成 |
| `CollectionSnapshot` | 三类题集或某一视图的固定成员列表、选择策略版本、证据引用和数据 manifest |
| `EvolutionEvent` | 同题同协议从失败到成功的事件。前后观测期、失败与成功证据、首次观测时间、确认状态和 `solved_by` |
| `Submission` | Issue 提交的结果包索引。Issue、内容哈希、结果包哈希、快照与协议、验证等级、审核决定和对应 PR |

**身份与版本规则：** 上游题号带 benchmark 命名空间，不能用行号作长期 ID。题目 revision、TaskSpec、评分和集合成员分别版本化；只改 grader 不改写题面。同一输出重判产生新 ScoreRecord，旧分数保留。跨来源同题通过重复簇关联，不删除来源与许可关系。

`protocol_hash` 在运行前解析角色绑定后计算，包含固定的 Judge 身份、rubric、输入构造、工具、环境及预算；不包含待比较模型身份或任何凭证。这样新模型可沿用同一协议参加比较，而更换 Judge 会产生新协议。

## 3. 模型 API 与两类评分器

### 3.1 商用 API 是正常依赖

任务不会因使用商业模型、远程 Judge 或收费工具而被排除。接入时分别声明执行依赖、评分依赖、预计费用、访问条件和可复现程度；数据许可、访问权限和技术适配状态独立管理。

被测模型和 Judge 使用统一配置列表。下面是拟定的 `.local/configs/models.local.yaml` 示例，示例地址不可直接使用。

```yaml
schema_version: 1
models:
  - config_id: target
    model_name: my-model
    url: https://my-model.example/v1
    key: env:TARGET_API_KEY
    protocol: openai_compatible
    capabilities: [text, image, tools]

  - config_id: judge_general
    model_name: chosen-judge-version
    url: https://my-judge.example/v1
    key: env:JUDGE_API_KEY
    protocol: openai_compatible
    capabilities: [text, image]

bindings:
  target: target
  judges:
    general: judge_general
```

`config_id` 是本地别名，`model_name` 是 API 请求参数，二者不能证明实际模型身份。保存服务端返回名称及可取得的版本；无法确认时记 `unknown`，不根据 URL 猜测。支持 OpenAI-compatible 与供应商原生 adapter，不假设多模态/音频 API 都遵循同一协议。

`key` 接受运行时值，示例默认使用环境变量引用；无认证的本地服务显式声明 `auth: none`。凭证不进入 manifest、配置哈希、结果包或日志。支持多个 Judge，通过 `judge.general`、`judge.audio` 等角色绑定；不同用户可使用各自 URL/key，无须把密钥交给项目。

### 3.2 包内声明依赖，运行前检查

包内提供每个任务的 `required_models`、模型角色、所需模态、grader 定义和建议配置，不内置凭证。任务可要求特定 Judge 型号/版本，也可声明可替代范围；正式榜锁定该快照的评分配置。

`dynbench doctor --suite <snapshot> --config .local/configs/models.local.yaml` 汇总依赖，检查配置、能力声明、环境和预算。认证/连通性探测采用显式选项，并提示可能产生的小额费用。

| 情况 | 默认行为 |
| --- | --- |
| 缺少所选任务必需的角色、URL、凭证或模态 | 运行前报错，列出受影响任务和修复方式，避免先产生大量推理成本 |
| 缺少未选择任务的可选依赖 | Warning，不阻断当前运行 |
| 显式指定 `--allow-partial` | 允许探索性运行；缺项标 `not_run` 并显示覆盖率，不进入完整覆盖的正式总榜 |
| API 限流、临时故障或认证失败 | 有界重试或配置报错，不记为模型答错 |
| Judge 调用失败或无法判定 | 标 `unscored`，进入重试/审核，不自动判错 |
| 换用其他 Judge | 新建评分协议，标为自定义评测；完成统一重判前不与官方分数混排 |

### 3.3 评分器只有两类

| 类型 | 覆盖范围 | 固定内容 |
| --- | --- | --- |
| `rule` | Exact match、数值容差、结构约束、单元测试、代码执行、环境状态、程序化指标 | 规则代码、测试、依赖环境、阈值、聚合方式 |
| `judge_model` | 模型对答案、产物或轨迹的判定；允许多个 Judge 或多阶段流程 | 模型身份、rubric、提示模板、输入构造、采样、解析器、组合规则 |

统一接口为 `score(task, attempt, context) -> ScoreRecord`。输出包含 `status / native_metrics / passed / pass_rule / evaluator_id / evidence_ref`，无法判分时 `passed=null`。保留上游指标名称、范围和方向，不用统一 0/1 覆盖原生指标。

复杂任务可组合 rule 与 judge_model，例如先运行测试、再判定报告质量；组合写入固定 GraderSpec，不增加第三种类别。人工审核负责坏题确认、争议与 rubric 修订，属于治理流程，不是第三类运行时 grader。

Judge 或 rubric 变化产生新 evaluator。需要继续跨月比较时，用同一新 evaluator 重判前后保存的输出；不能重判就标不可比，不把评分器变化算成模型突破。

## 4. 每日本地扫描、状态与版本更新

### 4.1 每日流水线

维护者本地通过 cron、systemd timer 或平台调度器运行 `dynbench maintain daily`：

1. **发现新项目**：扫描论文/RSS、官方评测框架目录、数据平台、社区推荐，同时登记新模型发布信息。
2. **检查已有来源**：检查所有到期 active benchmark 的 release、tag、相关分支、数据 revision 和资产，包含已有 finished 版本的项目。
3. **冻结变化**：先看 ETag、commit 和 manifest；无变化只更新时间，不反复调用 Agent。变化后解析固定 revision，生成差异报告。
4. **增量提取**：优先使用官方数据和 runner；Agent 辅助适配草稿、分类和异常整理。已批准 adapter 自动运行，新执行代码先审查。
5. **去重与检查**：完成来源级、精确内容和近重复检查，更新来源证据、分类、许可与质量状态。
6. **调度评测**：仅运行新增、改变、证据过期或需复测任务；费用超限保留待处理状态。
7. **写回本地状态**：保存游标、重试和审核证据，每周导出经过检查与脱敏的候选发布包。

SQLite 管队列与状态，JSON/Parquet 管版本化数据；第一版无需消息队列或集群。处理键包含上游快照、pipeline/extractor 版本，重复运行幂等。抓取与处理分别推进游标，失败可续跑。本机停机后补查遗漏时间段，展示最近成功扫描时间，不把停机误报为“无更新”。

### 4.2 状态分为三层

| 字段 | 取值 | 语义 |
| --- | --- | --- |
| `source_status` | `reported / released / others` | 只有公告、已有可获取资源/运行入口，或暂无法归类；受控访问/商用 API 不自动归入 others |
| `processing_status` | `discovered / queued / extracting / validating / finished / retryable_error / blocked` | 某个固定版本在本项目的处理进度 |
| `tracking_status` | `active / paused / retired` | 项目是否继续扫描；暂停/退休需原因和操作记录 |

列表可显示 **reported / released / finished / others**，旁边同时展示最新观察版本、最后完成版本、`needs_update` 和阻塞原因。`finished` 仅表示该版本已提取、规范化并检查完成，不表示模型已解题或来源停止追踪。

例：`FooBench v1: finished` 保持；发现 v2 新增 `v2: queued`，项目继续 active。页面显示“v1 已完成，v2 待处理”。处理错误有独立 reason，不放入无解释的 others。

### 4.3 v1 → v2 的自动检查

GitHub 同时监测 releases、tags 与受关注分支，不能只看 latest release；HF 检查 dataset refs/commit 和文件 manifest。官方 API 提供这些能力；本地轮询使用条件请求、分页和限流退避。[1][2]

保存 `last_checked_at / last_successful_check_at / latest_observed_version / latest_finished_version / next_check_at / needs_update`，以及数据、答案、grader、环境和许可各自的哈希。

| 上游变化 | 处理动作 |
| --- | --- |
| README 排版或链接变化 | 更新元数据，不重跑模型 |
| 新增题目、split 或资产 | 建新版本，增量提取与验证 |
| 题面、选项、输入资产改变 | 新建 ProblemRevision，重评受影响任务 |
| 答案或 grader 修正 | 保留旧记录，按条件重判/重跑；记修订，不算模型进步 |
| 工具、提示词、预算、环境改变 | 新建 TaskSpec/环境版本，检查兼容性与重跑范围 |
| 删除题目或许可改变 | 新版本标记并复核，保持历史审计链，调整后续分发 |
| 同名 tag 指向新 SHA 或资产被替换 | 标 `upstream_rewrite`，建新快照，不覆盖旧版 |
| 超时、404 或鉴权失败 | 记录失败并重试，不直接认定已删除 |

检测、提取与候选更新每日运行；正式题集只从通过检查的快照发布。执行代码、判分语义和许可变化需要审核，不把未经检查的上游修改直接带入正式榜。

## 5. 失败筛选、来源与多样性治理

### 5.1 级联筛选与失败证据

使用“低成本模型 3 轮 → 2–3 个强模型 → 多家族代表面板复测”。名单和次数进入每个 track 的 PanelSpec，前两级只用于降本。上游逐题日志可作线索；只有总分的论文/榜单不能定位全失败题。

正式 SOTA-Fail 要求题目和参考结果有效、声明面板有效覆盖完整、没有确认成功、协议明确。强模型失败不能推出其他模型都失败。缺测、API/环境故障、评分异常分别记录；预算用尽按事先声明的协议判分。

逐题公开每模型成功数/有效尝试数、家族覆盖、最后复测时间和证据来源。不把相关模型与重复尝试合成独立随机样本，推断“所有未来模型都不会”。新模型出现后优先复测相关任务，尚未复测的题标证据待更新。

### 5.2 来源必须长期维护

来源和题目均记录官方地址、论文引用、数据/代码/资产各自许可、上游题号与 revision、发布时间/发现时间、获取方式、可分发范围、原始指标、adapter 版本、已知问题和审核记录。维护 `derived_from / subset_of / translated_from / revision_of` 关系，转载与衍生 benchmark 归入共同来源家族。

只有人工判分的来源，先确认能否建立等价的 rule/judge_model 协议；尚不能可靠自动评分的任务保留索引和待适配状态。题目可运行、内容可公开、结果可信是不同属性，不因“用了商用 API”统一排除。

### 5.3 多样性和去重可审计

| 维度 | 示例 |
| --- | --- |
| 能力 | 知识、推理、数学、规划、代码、工具使用、指令遵循 |
| 领域 | 科学、工程、人文、业务、日常环境 |
| 模态与语言 | 文本、图像、音频、视频、混合；中文、英文、多语种 |
| 任务形态 | 选择/短答、长生成、程序、代码修复、交互式 Agent |
| 来源与时间 | benchmark 家族、原始数据来源、发布日期、公开时长 |
| 执行条件 | 工具/网络、平台、算力、时间与费用预算 |
| 评分与失败特征 | rule/judge_model、可验证程度、稳定失败/偶发成功、故障类别 |

分类词表和配额存入版本化配置；必填标签可为 unknown 但需说明，定期复核 Agent 分类。每周发布覆盖矩阵、来源分布、配额缺口、重复簇数量及新增/退出原因。

去重分三层：① 合并同一来源的论文/仓库/数据入口；② 对原始及保守规范化内容、附件做精确 hash；③ 用 MinHash/embedding 发现近似题，再确认或按簇限制配额。保留代码空格、数学符号与选项顺序；翻译、换数值和不同图像通常作为关联变体，不直接删除。

SOTA-Fail 默认单一 benchmark **家族**不超过 5%（1,000 题中约 50 题），同源衍生集合并计算。层内选代表题，不按失败率直接取前 1,000；配额例外必须披露。Evolving 事件流保留全部合格突破，不为配额删掉事实；面向开发的快速评测视图再按多样性抽样，并报告覆盖偏差。

### 5.4 Evolving 的跨月口径

固定题目 revision 和执行/评分协议，允许模型版本更新；保留旧模型锚点检查评测漂移。上期没有充分记录只记“首次观测成功”，不记跨月突破。成功须经独立复测，次数与阈值由任务协议预先固定。

记录模型发布日期、首次可用时间、最后已知失败、首次观测成功、确认时间；真实获得能力的日期未知则留空。Agent 框架、工具或预算同时变化时归为系统演化；评分器/题目纠错另归修订。

首次失败转成功事件按题目、协议和事件类型去重，同题新增成功模型扩充 `solved_by`。若后续要记录回归、再次解决等重复转变，另加观测周期 ID，避免覆盖旧事件。

按月冻结 Evolving 队列，报告开发者模型的通过率、覆盖率、成本与分项表现。不同月份队列组成不同，不能用裸总分直接绘制进步曲线。

## 6. 执行环境、容器与 Agent

使用组合式接口，避免每个 benchmark 各写一个包办全部逻辑的超类。

| 接口 | 职责 |
| --- | --- |
| `BenchmarkAdapter` | `check_updates / fetch / extract`：固定上游版本并输出题目与 TaskSpec |
| `ModelAdapter` | 解析 ModelEndpoint、处理 provider 协议、返回响应与身份信息 |
| `AgentAdapter` | 默认/用户 Agent 接入，收集产物、轨迹、框架与代码版本 |
| `EnvironmentAdapter` | `prepare / reset / run / teardown`：每次尝试隔离并回收资源 |
| `Grader` | `RuleGrader`、`JudgeModelGrader` 两个实现，统一返回 ScoreRecord |
| `Selector / Publisher` | 根据证据、来源和配额生成快照，构建公开数据与发行 manifest |

MCP 用于向 Agent 提供受限工具/上下文，不替代任务生命周期和评分。[3] 同时支持默认 Agent 调用模型 API，以及用户自带 Agent。宿主管理会话、重置、预算、回收和最终验收；MCP 服务版本、工具轨迹、产物及代码 revision 绑定到 Attempt。

镜像按环境维护：CPU 基础、GPU 运行层、代码执行、浏览器/Agent，以及必要的任务专用镜像。优先复用官方镜像，锁定 digest 和依赖；同一环境供多个任务复用。镜像不包含 key，不默认捆绑大题库、权重或隐藏测试。

Linux 是默认参考平台。Windows/macOS 原生任务通过专用 runner/虚拟机接入，不假设通用“Mac Docker”能运行所有原生任务。EnvironmentSpec 声明 OS/架构、CPU/GPU、内存、网络、外部服务和重置方式；收费外部服务允许接入，费用、版本及凭证分别配置。

不可信代码使用独立受限沙箱，限制时间、资源和网络，不可访问宿主 Docker socket、维护者凭证或隐藏答案。API/Judge 由受控调用层连接配置服务，离线 grader 默认禁网；无法冻结的外部服务标注可复现性限制，并记录访问时间与可保存证据。

## 7. GitHub Issue、榜单与 Pages 自动化

### 7.1 提交流程

用户由 CLI 导出只含允许公开字段的结果包，再用 GitHub Issue Form 提交；表单规范输入，validator 仍须重新检查。[4]

1. **提交**：提供模型/Agent 身份、快照 ID、协议、结果包地址及 SHA256、复现说明和公开授权。不提交 key、认证头或完整本地配置。
2. **无密钥校验**：主分支固定 validator 检查体积/格式、哈希、题号、缺测、重复提交、版本一致性，重算聚合分。
3. **本地复核**：维护者确认后进入本地队列；使用已审查 rule 和自有 Judge 配置，必要时独立重跑。任意公开 Issue 不直接触发付费调用。
4. **生成数据 PR**：可信脚本只写允许路径的 Submission 和公开摘要。审批绑定 Issue 内容哈希与结果包哈希，修改后重新验证。
5. **合并发布**：CI 与维护者审核通过后合入 main，自动生成榜单 JSON、文档与 Pages；每周形成题集快照和变化报告。

Issue 可引用 Agent 仓库 commit/镜像 digest，但平台不据此自动执行提交者代码；新 adapter、grader、执行镜像走独立审查。结果下载限制来源、重定向、体积与超时，MVP 优先使用单个结构化数据文件。

### 7.2 验证等级与排行榜

| 等级 | 已确认内容 | 展示方式 |
| --- | --- | --- |
| `self_reported` | 用户自行声称的成绩 | 社区提交列表 |
| `validated` | 格式、哈希、覆盖率和聚合一致 | “材料已校验”，不等同独立复现 |
| `verified` | 在声明范围内独立重判/重跑和必要抽检 | 正式榜，并显示核验范围与日期 |

`verification_scope` 另记 `rescore / sample_rerun / full_rerun`；只重判不证明输出确由该模型生成。模型身份用 `identity_status` 单列，自定义 endpoint 复测不自动认证真实权重。正式排名资格还需满足该 track 的复测与身份要求，只有重判的记录不与完整复测记录混排。签名证明来源和完整性，不独自证明成绩真实。

按快照、track、工具/预算和评分协议分组排名，显示完成/判分覆盖率及费用。缺项不从分母悄悄删除；不完整运行仅展示分项。周榜对应固定周快照，月榜对应固定月队列；跨快照通过共有题或冻结锚点分析。

公开题用于开发复现；可单独设置小型隐藏验证题或可控变体作抽检，不改变公开 1,000 题的定义。隐藏资产与答案留在维护方，不进入公共仓库或 Pages。

### 7.3 第一版只保留三个工作流

| 文件 | 触发与职责 | 权限 |
| --- | --- | --- |
| `ci.yml` | PR：代码/schema/fixture、脱敏、数据路径、统计、文档预览 | 无模型 key、无部署权限 |
| `submission-check.yml` | Issue opened/edited/reopened：校验结果包并反馈 | 校验 job 只读，评论 job 仅增加 `issues: write` |
| `publish.yml` | main 合并后更新 Pages；每周处理审核后的题集；受保护 tag 构建 pip/OCI | Pages、包和镜像发布权限按 job 隔离 |

Pages 先构建 artifact，再由具有 `pages: write`、`id-token: write` 的受保护部署 job 发布。[5] 页面只读取规范化 JSON、转义用户字段，不接收 API key 或调用模型。

Pages 部署 job 只允许从 main 构建；pip/OCI 发行 job 只接受受保护的版本 tag，并验证 tag 指向已合并 main 的提交。定时或手动运行同样检查 ref 与权限，不凭事件类型直接放行。

题集每周更新不要求 pip 每周升级：代码使用语义版本，题集使用日期/周编号，镜像跟代码和环境变化更新。当没有足够新审核数据时，周流程报告无新增/待处理，不把候选冒充正式版。

MVP 本地可信脚本创建 PR、维护者合并；完全自动化后再考虑受限 GitHub App。工作流显式编排，不依赖机器人打标签/push 自动触发下一环；GitHub 对 `GITHUB_TOKEN` 触发事件有特殊规则。[6]

## 8. 仓库与目录架构

单仓库起步，代码、公开定义、运行产物和文档分明。

| 路径 | 内容 |
| --- | --- |
| `src/dynbench/core/` | 实体、ID/哈希、schema、配置与接口协议 |
| `src/dynbench/discovery/` | 来源发现、更新检查、版本差异 |
| `src/dynbench/adapters/benchmarks/` | benchmark 加载、提取和原生 runner 适配 |
| `src/dynbench/adapters/models/` | API URL/key、provider 协议与模态能力 |
| `src/dynbench/adapters/agents/` | 默认/自带 Agent、MCP 会话与轨迹 |
| `src/dynbench/environments/` | 容器、浏览器、代码和专用平台生命周期 |
| `src/dynbench/graders/rule/` | 规则、程序执行及测试评分 |
| `src/dynbench/graders/judge_model/` | 模型判分、rubric 执行与输出解析 |
| `src/dynbench/selection/` | 去重、多样性、失败面板和演化事件 |
| `src/dynbench/maintenance/` | 本地日任务、状态库、队列、预算和恢复 |
| `src/dynbench/submissions/` | 提交校验、脱敏和审核状态 |
| `src/dynbench/publishing/`、`src/dynbench/cli/` | 榜单/发行生成和命令入口 |
| `registry/benchmarks/`、`registry/versions/` | 来源档案、上游版本与追踪策略 |
| `registry/models/`、`registry/panels/` | 公开模型时间线和面板；无 endpoint 密钥 |
| `tasks/`、`rubrics/`、`schemas/` | 可公开任务契约、Judge rubric 与实体 schema |
| `policies/` | `taxonomy.yaml`、`diversity.yaml`、`selection.yaml`、审核/发布规则 |
| `configs/examples/` | 模型/Judge/Agent 示例，只有环境变量引用 |
| `collections/sota_fail/`、`collections/evolving/`、`collections/control/` | 不可变快照、月度视图与选择报告 |
| `data/indexes/`、`results/public/`、`submissions/` | 公开题目索引、结果/事件摘要和已接收提交；大文件只存引用及校验和 |
| `docker/` | 基础/专用 Dockerfile、锁定依赖和环境说明 |
| `scripts/` | 本地调度/导出/构建薄入口，业务逻辑复用包内实现 |
| `site/`、`docs/` | 静态站模板和文档源码，榜单由数据生成 |
| `tests/fixtures/` | 合法小样本、官方参考结果、脱敏和版本迁移用例 |
| `.github/ISSUE_TEMPLATE/`、`.github/workflows/`、`.github/CODEOWNERS` | 提交/来源/问题表单、三个 workflow、关键路径审核人 |
| `pyproject.toml`、`uv.lock`、`README.md` | 打包、依赖锁、最短使用路径 |
| `LICENSE`、`NOTICE`、`CONTRIBUTING.md`、`SECURITY.md`、`CHANGELOG.md` | 许可、归属、贡献、漏洞反馈和变更记录 |

本地统一放 `.local/`：`state.sqlite`、`configs/`、`cache/`、`runs/`、`review/`、`secrets/`；均不提交。公开产物必须通过导出器写到 `results/public/` 等目录，不直接上传本地 runs。

Wheel 只包含代码、schema、配置示例和小索引；题库/日志按固定 revision/hash 下载。MVP 使用 Git + 版本化 Parquet/JSONL（HF Dataset 或 Release），OCI 镜像放 GHCR；暂不引入必需的 DVC、额外对象存储平台或数据库服务。

## 9. 密钥、代码与文档的最小维护规范

**密钥：** 用户 key 留在用户本地，维护者模型/Judge key 留在维护端；榜单和 Pages 无需商业 API key。发行身份只授予对应 job，优先短期授权，必要 secret 使用受保护 environment。GitHub 日志自动脱敏不是可靠边界，项目自行控制导出字段、认证头、URL 凭据及异常请求信息。[7]

维护方不把自有 key 发往 Issue 指定的任意 URL，而使用批准的 endpoint 映射。结果包和配置哈希都不含 key、secret 哈希或可恢复变体；凭证不进入镜像层、build args、公开缓存和 fixture。

`.gitignore` / `.dockerignore` 至少覆盖如下内容；`.env.example` 仅放变量名和说明。

```gitignore
.local/
.env
.env.*
!.env.example
*.local.yaml
*.local.yml
*.local.json
.venv/
__pycache__/
.pytest_cache/
build/
dist/
site/_build/
```

`.gitignore` 不会移除已经提交的秘密：CI 增加凭证扫描，泄漏时撤销/轮换并清理公开历史与日志。不全局忽略 JSON/CSV，以免误丢公开 manifest。

`.dockerignore` 另外排除 `.git/` 和不需要进入构建上下文的本地资产；发布 wheel 使用明确的包含清单，避免意外携带本地配置与日志。

**GitHub 权限：** 默认只读，按 job 增权。Issue 内容作为数据解析，不拼入 shell/模板代码；公共提交不触发维护者机器的 self-hosted runner，不用带 secret/写权限的工作流执行未审查 PR 代码。官方文档明确提示这些不可信输入与 checkout 风险。[8]

**代码：** main 受保护；workflow、grader、协议和 release manifest 由 CODEOWNERS 审核。依赖与 Actions 固定版本/commit，定期用集中维护 PR 更新。测试重点是版本迁移、去重边界、官方 fixture、grader 变化、缺依赖、统计分母和脱敏；普通 PR 使用 mock API，不依赖付费调用。

**文档：** README 保持安装—配置—运行—提交四步；`docs/` 维护快速开始、架构/schema、benchmark 接入、评分/选择规则、本地维护、结果提交六类文档。字段和默认配置尽量自动生成；方法变化同时更新策略版本与 CHANGELOG。

**本地运营：** 日任务设置费用/并发上限、断点重试和成功时间；状态库及难重建的审核/证据作私有备份。扫描、模型与发布权限分开；Agent 生成候选和受限数据变更，不能自行改发布 workflow 或批准自己的评分代码。

## 10. 实施顺序与复用资源

以下按 1–2 名核心开发者初步估算，实际取决于环境适配和评测预算；不是对 1,000 道合格失败题交付日期的保证。

| 阶段 | 交付 | 验收 |
| --- | --- | --- |
| 第 1–2 周：定义闭环 | 实体/schema、API 列表、两类 grader、本地状态机；5–10 个来源、约 100 道候选 | 可配置商用 Judge、自定义 endpoint；缺项提前报错；daily 幂等，v1 finished 后仍检测 v2 |
| 第 3–6 周：开源 MVP | 文本和一类代码任务、容器、级联、来源/多样性报告、pip、Issue 校验和 Pages | 连续周发布；逐题证据可追溯；故障/坏题不算失败，公开仓库无 key |
| 第 7–12 周：扩展 | 多模态、Agent/MCP、专用环境、独立复核、动态 Evolving 与月度视图 | 异构任务按契约运行；Judge/题目修订不误算能力突破 |
| 持续运营 | SOTA-Fail 扩充至 **1,000 道合格任务**并维护；Control 独立约 100；Evolving 持续增长 | 每周公布缺口、多样性/来源覆盖、证据新鲜度、环境成功率、工时与费用 |

每版必须通过来源/许可、任务与 grader、版本、去重/配额、统计分母和脱敏检查。优先接入已有稳定 runner 的来源，再通过贡献扩展；“已发现”“可运行”“进入正式集”分别统计。

| 方向 | 优先复用资源 |
| --- | --- |
| 任务和模型执行 | [lm-evaluation-harness](https://github.com/EleutherAI/lm-evaluation-harness)、[OpenCompass](https://github.com/open-compass/opencompass) |
| Agent 与工具 | [Inspect AI](https://inspect.aisi.org.uk/)、[MCP](https://modelcontextprotocol.io/) |
| 代码与环境 | [SWE-bench](https://github.com/swe-bench/SWE-bench)、[EvalPlus](https://github.com/evalplus/evalplus) |
| 动态题库参考 | [LiveBench](https://github.com/livebench/livebench)、[LiveCodeBench](https://github.com/LiveCodeBench/LiveCodeBench) |
| 数据与打包 | [HF Dataset Cards](https://huggingface.co/docs/hub/datasets-cards)、[uv](https://docs.astral.sh/uv/guides/package/) |
| 镜像与站点 | [Docker Buildx](https://docs.docker.com/build/building/multi-platform/)、[GHCR](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)、[GitHub Pages](https://docs.github.com/en/pages/getting-started-with-github-pages/using-custom-workflows-with-github-pages) |

接入时分别核查代码、数据和资产许可；代码开源不自动意味着所有题目可再分发。

### 实现依据

以下为官方接口和运行约束依据，其余流程、阈值和目录为项目设计。

1. [GitHub Releases API](https://docs.github.com/en/rest/releases/releases)；[REST API 最佳实践](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api)：release/tag 区别、条件请求和限流。
2. [HF HfApi](https://huggingface.co/docs/huggingface_hub/en/package_reference/hf_api)：数据 refs、revision 和文件信息。
3. [MCP Architecture](https://modelcontextprotocol.io/docs/learn/architecture)：上下文/工具协议与宿主分工。
4. [GitHub Issue Forms](https://docs.github.com/en/communities/using-templates-to-encourage-useful-issues-and-pull-requests/syntax-for-issue-forms)：结构化提交入口。
5. [Pages 自定义工作流](https://docs.github.com/en/pages/getting-started-with-github-pages/using-custom-workflows-with-github-pages)：构建 artifact、部署权限与 environment。
6. [工作流触发规则](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)：机器人事件与后续 CI。
7. [Actions Secrets](https://docs.github.com/en/actions/concepts/security/secrets)：secret 使用及自动脱敏限制。
8. [Script injections](https://docs.github.com/en/actions/concepts/security/script-injections)；[Secure use](https://docs.github.com/en/actions/reference/security/secure-use)：不可信输入、checkout 和权限隔离。
