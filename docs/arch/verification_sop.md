# 三阶段验收 SOP

本规范定义每个新接入 DynBench 的基准在正式晋升为**已认证（`certified`）**之前必须通过的三阶段闭环验收流程：**静态契约与无模型对照 → 独立评审交叉审查 → 锚点模型实测对齐**。未完整通过本流程的基准不得纳入正式榜单或 SOTA-Fail 筛题池。

## 1. 阶段 V1：静态契约、按需接口与无模型对照

由接入者或自动化接入代理在本地执行，确认基准遵守按需数据边界、零答案泄漏且判分器本身正确。

1. **按需数据与许可合规核查**
   - Git 仓库仅提交轻量配置、构建配方与哈希清单（`configs/benchmarks/entries/<id>.json`、`benchmarks/<id>/source.json` 等），严禁将大体积原始数据集、媒体文件或解压产物提交进仓库。
   - 远端资产统一锁定不可变 `revision` / commit 与 SHA-256 哈希；支持压缩包内单文件 HTTP Range 精确提取。
   - 许可策略为 `pointer_only`（非商用或未声明许可）的基准，严禁在仓库任务文件中存放原始题面或长文本答案，须通过运行时按需水合与字段指针映射加载。
2. **冷拉取与离线契约校验**

```bash
dynbench data pull --select <id>
dynbench bench validate --select <id> --limit 1
```

   必须全部通过 `tasks_sha256`、题量核对、上游资产 SHA-256 校验以及参考答案隔离检查（确保答案未泄漏进模型输入）。

3. **无模型正/负对照校验**

```bash
dynbench bench controls --select <id> --limit 1
```

   - 确定性规则、Docker 代码、Harbor、Repo-Patch、LiveCVE、FeatureBench、PHIBench、WebArena 与算子优化类基准必须通过全部正对照（参考解判定通过）与负对照（空答、错答、含糊作答判定失败）。
   - 多模态音频/视频 `composed` 基准须验证按需媒体提取、时长/大小边界与解码器（`ffmpeg`/`sox`）可用性；4-OS 桌面基准（Linux / Windows / macOS / Android KVM）须在具备对应虚拟化后端的宿主机上核验正/负对照，无后端宿主机跳过时必须在 PR 中显式说明。
   - 裁判类基准须使用真实裁判模型完成正/负样本校准，确保裁判输出可严格解析且区分度正确。
   - 无 GPU 宿主机上的算子优化基准允许跳过数值性能正对照，但运行期必须诚实返回未评分（`passed: null`，原因 `syntax-only-no-gpu`），严禁伪报通过。

## 2. 阶段 V2：独立评审交叉审查

由未参与该基准编写的独立评审者（人类维护者或独立只读评审代理，配套内置技能 `skills/verify-benchmark/SKILL.md`）开展盲审，阻断“自测放水”、占位逻辑与安全隐患。

以下任一阻断项不通过即直接打回重修：

| 审查维度 | 核查重点 | 阻断退回条件 |
| --- | --- | --- |
| **语义真实性** | 题面、选项、参考答案及多模态素材（图像 / 音频 / 视频帧）与上游原题逐一对应 | 存在占位文本、看图题缺图或人工编造参考答案 |
| **裁判与模板绑定** | `grader.fields` 与裁判提示词占位符严格匹配；视觉/视频裁判已开启 `include_images: true`；`roles.judge` 已声明 | 模板渲染缺键报错、视觉裁判未传图或硬编码非公开路由标识 |
| **沙箱安全与 Turn-1 零泄漏** | 容器判分默认无网（`--network none`）；隔离执行与防注入、防单测篡改、防符号链接穿越与流式防 DoS 全部达标（见下节清单） | 候选代码可读取参考答案、劫持 Python/动态库加载、篡改单测、穿越路径或触发 OOM/Zip Bomb |
| **许可、OCI 与哈希一致** | `source.json`、`entries/<id>.json`、OCI 镜像清单（`image_digests_file`/`image_pins_file`/`base_image_pins`）与物化任务校验和完全一致；受限许可零正文入库 | 校验和不一致、使用可变镜像 tag 或违规入库受限题面 |
| **全量自动化回归** | `python scripts/ci/check_contracts.py`、`python scripts/harness/sync_agent_skills.py --check` 与 `python -m pytest -q` 全量通过 | 引入任意契约冲突或测试回归 |

### 2.1 Turn-1 零泄漏与完整性核查清单（P0 阻断项）

对所有代码、终端、仓库补丁、Harbor、WebArena、音频/视频处理与按需数据拉取路径，独立评审者必须逐项核实以下安全边界：

1. **Python 隔离启动与反注入**：评分器与辅助脚本在容器内须使用 `python3 -I -S`（禁用 `PYTHONPATH`、`PYTHONSTARTUP`、当前工作目录与用户 `site-packages`），并审计工作区与系统目录，阻断候选代码通过 `/etc/ld.so.preload`、`sitecustomize.py`、`usercustomize.py` 或 `*.pth` 钩子劫持评分进程。
2. **评分前测试集强制还原（`HEAD` Test Restore）**：对 `repo-patch`、`swe-patch`、`featurebench`、`livecve`、`phibench` 等仓库修改类题型，评分前必须从只读快照或 `git checkout HEAD -- <test_paths>`（并清理未追踪测试覆写文件）强制恢复官方测试文件，禁止候选补丁修改测试用例自判通过。
3. **符号链接与路径穿越防护（`O_NOFOLLOW`）**：宿主机及容器内读取任务资产、媒体文件、补丁输出或结果 JSON 时，必须使用 `O_NOFOLLOW`（拒绝符号链接逃逸）并校验 `Path.resolve().is_relative_to(allowed_root)`；严禁在父进程中 `pickle.load` 或 `import` 不可信候选代码。
4. **流式防 DoS 与 Parquet/压缩包边界**：所有 HTTP Range 拉取、压缩包解压与 Parquet 读取必须采用流式分块读写，并显式限制单文件字节数、解压总字节/压缩比以及 Parquet 行组/单元格体积上限，防止畸形输入触发磁盘打满或 OOM。

## 3. 阶段 V3：锚点模型实测与官方对齐验证

在真实模型调用下验证输入渲染、答案提取、输出预算与判分结果均与上游官方实现高度一致。

1. **锚点模型抽样评测**

   选取 1–2 个能力基线已知的锚点模型（如轻量快速模型 + 强推理模型），在固定协议下抽样运行（首轮接入冒烟 `N = 2–5`，正式扩量对齐 `N ≥ 20`）：

```bash
dynbench bench run --select <id> \
  --config .local/models.toml \
  --models <anchor_fast> <anchor_strong> \
  --judge <unified_judge> \
  --limit 10 --keep-answers \
  --journal .local/align_<id>.jsonl
```

2. **四项对齐核验指标**
   - **答案提取核查**：抽检 `answer_extracted` 与原始回复，排查正则误截断、LaTeX / 代码块格式解析偏差或误判为无最终答案的假阴性；
   - **输出预算与截断审计**：检查 `output_truncated` 比例；若强推理模型因输出上限过低频繁截断，须先调高 `max_output_tokens` 再复测；
   - **官方脚本与分数对齐**：
     - 上游提供官方判分脚本时，使用同一批模型输出双跑官方脚本与 DynBench 评分器，逐题一致率目标 **≥ 98%**（确定性规则与代码单测要求 **100%**）；
     - 仅有公开基准总分时，在 `N ≥ 30` 样本上比对 95% Wilson 置信区间与公开报告是否存在系统性偏移；
   - **裁判抽检**：对裁判打分类基准，人工或第二独立裁判复核至少 5 题通过样本与 5 题失败样本的判分依据，排除提示词歧义。

3. **认证记录落盘与晋升**

   全部满足 V1 + V2 + V3 后，生成并提交认证记录 `configs/benchmarks/certified/<id>.json`（由 `dynbench bench certify <id>` 产出），评审意见追加至 `configs/benchmarks/reviews/<id>.json`，基准正式晋升为 `certified`。
