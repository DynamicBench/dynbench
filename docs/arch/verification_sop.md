# Benchmark 接入后三阶段验证 SOP（Verification SOP）

本规范定义每个新接入 DynBench 的 Benchmark 在晋升为 **已认证（`certified`）** 之前必须通过的三阶段验证闭环：**接入自检 → 独立 Agent 交叉审查 → 抽样特定模型结果对齐**。未通过本 SOP 的基准不得进入正式榜单或 SOTA-Fail 筛题池。

---

## 阶段 V1：接入静态、按需接口与无模型对照门禁（由接入者执行）

**目标**：确认基准采用纯粹的按需接口、零原始数据入库、零答案泄露，且判分器本身正确。

1. **按需接口核查（On-Demand Compliance）**
   - 仓库内仅提交轻量配置与哈希清单：`configs/benchmarks/entries/<id>.json`、`benchmarks/<id>/{tasks.jsonl, source.json}`（或按需 `data_recipe` 配方），**禁止**把原始数据集、大体积媒体或解压产物提交到 git。
   - 远端资产优先使用不可变 commit/revision 锁定（`hf://datasets/<repo>@<rev>/<path>`、`git+https://...@<commit>#<path>` 或带 `zip_member` HTTP Range 精确抽取），避免依赖无版本 API。
   - 非商用（`CC-BY-NC-*` / `none-declared` / `other`）基准严禁在 `tasks.jsonl` 中存放原始题面或长文本答案，必须走 `inputs.fields` + `reference.<key>.from` 哈希锁定。
2. **冷拉取与零模型校验**
   ```bash
   dynbench data pull --select <id>
   dynbench bench validate --select <id> --limit 1
   ```
   - 必须通过 `tasks_sha256`、`tasks_count`、上游资产 SHA-256 与参考答案隔离（`leaks() == False`）。
3. **无模型正/负对照（Controls）**
   ```bash
   dynbench bench controls --select <id> --limit 1
   ```
   - 确定性 / Docker / Harbor / `kernel-opt` 基准必须通过全套正对照（参考解/金标 `expected_pass=true`）与负对照（错解/空答/含糊作答 `expected_pass=false`）。
   - 无 GPU 宿主机上的 GPU 算子优化任务允许跳过 GPU 数值正对照，但实跑必须诚实返回 `passed: null`（`syntax-only-no-gpu`），不得伪报 `passed: true`。

---

## 阶段 V2：独立评审 Agent 交叉审查（与接入者隔离）

**目标**：由未参与该基准编写的独立 `research` 评审 Agent 进行盲审，阻断“自测放水”、占位 stub 和安全漏洞。

**强制审查清单（任一 P0 即打回重修）**：

| 检查维度 | 必查项 | 失败判定（P0） |
| --- | --- | --- |
| **语义真实性** | 题面、选项、参考答案、媒体（图/音频/视频帧）与上游原题一一对应 | 元数据占位 stub、无图看图题、编造合成答案 |
| **裁判与模板绑定** | `grader.fields` 与模板占位符逐一匹配；视觉/视频裁判开启 `include_images: true`；`roles.judge` 已声明 | 占位符 `KeyError`、视觉题未传图、写死内部模型路由 ID |
| **执行安全与隔离** | 容器判分无网（`network="none"`）、候选代码独立子进程运行且严禁父进程 `pickle.load`、路径遍历受 `is_relative_to` 保护 | 候选代码可在裁判进程读参考答案或伪造输出 |
| **许可与哈希一致** | `source.json`、`entries/<id>.json`、`tasks.jsonl` 三方 SHA-256 与题量一致；NC/ND 零原始正文入库 | 哈希不匹配或泄露受限题面 |
| **自动化回归** | `scripts/ci/check_contracts.py` 与 `python -m unittest discover -s tests -q` 全绿 | 任意契约或单测回归 |

---

## 阶段 V3：抽样特定模型结果与官方对齐验证（Alignment Check）

**目标**：验证真实模型在该基准上的输入渲染、答案提取、截断表现与判分逻辑与官方实现高度对齐。

1. **抽样运行指定锚点模型**
   - 选取 1–2 个能力已知的锚点模型（例如 1 个轻量快速模型 + 1 个强推理模型），在固定协议下运行 `N = 5–20` 题（首轮接入探针 `N = 1–5`；正式扩量前 `N ≥ 20`）：
   ```bash
   dynbench bench run --select <id> --config <models.toml> \
     --models <anchor_fast> <anchor_strong> --judge <unified_judge> \
     --limit 10 --keep-answers --journal .local/align_<id>.jsonl
   ```
2. **四项对齐核验指标**
   - **提取器对齐（Extractor Audit）**：抽检 `answer_extracted` 与原始回复，确认无正则误截断、无 `no_final_answer` 假错、无 LaTeX/代码块解析偏差。
   - **截断与预算核查**：检查 `truncated` 比例；若强模型因 `max_output_tokens` 截断导致假阴性，先调大预算再复测。
   - **官方脚本/分数对齐**：
     - 有官方评测脚本的基准：拿同一批模型回复在官方脚本与 DynBench 判分器上双跑，逐题比对一致率目标 **≥ 98%**（确定性任务要求 **100%**）；
     - 有公开基准分数的基准：在 `N ≥ 30` 抽样上比对 95% Wilson 置信区间与官方报告是否一致（无系统性偏移）。
   - **独立裁判抽检**：对裁判打分基准，人工或第二裁判复核至少 5 题 `passed=false` 与 5 题 `passed=true` 的理由，排除模板歧义。
3. **认证落盘**
   - 满足 V1 + V2 + V3 后，运行 `dynbench bench certify <id>` 并记录对齐报告（样本量、锚点模型、一致率、日期、遗留已知边界），基准正式晋升为 `certified`。
