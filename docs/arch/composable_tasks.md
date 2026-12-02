# 声明式组合题型与资产注入（`composed`）

传统题型插件往往将“输入形态、执行环境、交互方式与判分规则”硬编码在同一 Python 类中，每出现一种新组合都需要编写独立代码。DynBench 的 **`composed` 声明式组合题型** 将一次任务拆解为五个正交部件注册表，通过 JSON 配置即可组合出多模态、多轮对话、受控工具、MCP、内网 Sidecar 与 Harbor 容器基准，无需为常见变体新增题型代码。

## 1. 五大可组合部件

| 部件 | 解决的核心问题 | 内置能力示例 |
| --- | --- | --- |
| `assets` | 任务需要哪些外部文件、从何处拉取 | `hf://datasets/<repo>@<rev>/<path>`、`https://...`、`git+https://...@<commit>#<path>`；全部按 SHA-256 锁定，首次使用时按需下载至本地资产缓存，永不提交到 Git |
| `inputs` | 模型在推理时能看到什么 | 基于任务字段与文本资产的 Prompt 模板；原生 `images`、`audio`、`video`（由 `compose/media.py` 确定性抽帧）；超长文档与挂载进环境的工作文件 |
| `environment` | 任务在什么沙箱环境中运行 | `none`（纯 API）；按 digest 锁定的容器镜像或构建配方（默认 `--network none`）；Harbor 单容器或多服务 Compose 内网栈；受控 MCP 服务 |
| `interaction` | 模型与环境如何交互 | `single`（单轮问答）；`chat`（固定历史上下文）；`multi-turn`（带真实助手回复的顺序多轮）；`tools`（针对沙箱 `env.py` 或 MCP 服务调用工具，可选用户模拟器 `user_simulator`）；`agent`（在锁定镜像内运行终端循环并从指定产物文件读取答案） |
| `answer` + `grader` | 如何提取答案并判定结果 | 提取器：`final-line`、`boxed`、`json-field`、`last-line`、`regex`、`whole`、`code`；评分器：`exact`、`choice`、`number`、`expr`、`set-f1`、`grid`、`similarity`、`abstain`、`bbox`、`ranking`、`safety-dual`、`judge`、`rubric-judge`、`pairwise-judge`、`script`、`program`、`kernel-opt`、`calls`、`env-state`、`all` |

在基准条目 `configs/benchmarks/entries/<id>.json` 中声明 `"task_kind": "composed"` 与 `"composition": {...}` 即可生效；单个任务行也可通过 `"composition"` 字段局部覆盖配置，使同一基准支持多种题型或答案格式。

## 2. 强制执行的不变量

所有 `composed` 基准在校验与运行期必须遵守以下五条契约：

1. **严格版本与哈希锁定**：缺少 SHA-256 的资产、未按 `@sha256:` 锁定的镜像或未固定的构建配方都会在 `dynbench bench validate` 阶段被直接拒绝。下载过程自动尊重 `DYNBENCH_DATA_PROXY`（仅作用于数据面，不经过模型 API）与 `HF_TOKEN`（仅发送至 `huggingface.co`）。
2. **参考答案严格隔离**：`reference` 字段与评分器专用资产绝不会进入模型输入或任务执行容器，`bench validate` 会在离线阶段对渲染后的输入执行泄漏检测。
3. **统一结果行与组合指纹**：每条结果行自动附带 `composition_sha256` 指纹，确保不同组合配置产出的结果在 SOTA-Fail 筛选与统计对比时不会混算。
4. **评分器自带无模型对照**：每种内置评分器都声明对应的正/负对照规则（参考解必过；错答、空答、含糊作答必挂；裁判型执行校准样本），`bench controls` 与 `bench certify` 自动执行。
5. **默认离线与最小权限隔离**：容器环境默认 `--network none`、只读根文件系统、丢弃 Linux capabilities 并施加资源上限；如需受控出网（如网关代理或域名白名单），必须显式声明并记录到结果行中。

## 3. 核心交互与环境形态

### 3.1 多模态与办公交付物
- **图文 / 音频 / 视频**：支持原生图片块、标准 `input_audio` 块以及视频确定性抽帧，所有媒体文件的 SHA-256 自动计入 `prompt_sha256`；
- **办公文档交付物**：支持将智能体生成的 `docx`、`xlsx`、`pptx`、PDF 文本层与纯文本文件从沙箱复制至只读评分镜像提取文本并交由 `script` / `rubric-judge` / `pairwise-judge` 组合评分（`all` 评分器要求全部子项同时通过）。

### 3.2 沙箱代码、算子与 Harbor 任务栈
- **`script` 与 `program` 评分器**：在断网容器内执行官方锁定评测脚本或多语言标准输入输出测试套件（支持独立 `checker`）；
- **`kernel-opt` 算子评分器**：面向 GPU / 高性能算子优化任务，分为编译与正确性校验、加速比测量两阶段；在无 GPU 宿主机上仅做语法检查并诚实记为未评分（`passed: null`，原因 `syntax-only-no-gpu`），绝不伪报通过；
- **Harbor 单容器与多服务 Compose 栈**：直接消费带 `task.toml`、任务镜像与独立 `verifier` 的 Harbor 切片。所有镜像需经 `harbor.pin_slice` 解析并锁定不可变 OCI digest；评分阶段若试图在线安装公网依赖会被明确拒绝。

### 3.3 工具调用、MCP、Sidecar 与受控网页访问
- **沙箱 `tools` 与 MCP 服务**：统一转换三种模型协议的工具调用格式；支持通过 stdio JSON-RPC 挂载 MCP 服务（工具命名为 `<server>__<tool>`，并可通过隐藏的 `state_tool` 供 `env-state` 评分器读取环境终态）；
- **内网 Sidecar 业务服务**：可在任务私有 `--internal` 网络上挂载健康检查通过的业务容器，通过 `state_command` 采集终态供 `env-state` 判分，对照阶段回放 `reference.solution_commands` 验证判分器；
- **受控 Web 录制与回放**：`tools` 交互支持声明 `web: {"mode": "record | replay | live", "allowlist": [...], "search_backend_env": "..."}`，通过统一工具暴露 `web_fetch` 与 `web_search`：默认拒绝全部域名及内网/回环地址，限制响应体积与耗时，并在 `record` 模式下留存按内容寻址的响应证据，支持 `replay` 模式离线复现与重判。
