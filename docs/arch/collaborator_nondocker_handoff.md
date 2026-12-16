# 协同开发者接手手册：T0 同步状态、14 基准零 Docker 筛选与非 Docker Sandbox 适配蓝图

> **更新日期**：2026-12-15 · **仓库主干**：`https://github.com/DynamicBench/dynbench`（单主干 `main`）· **文档站**：`https://dynamicbench.github.io/dynbench/`
> **前置总览**：基准六层接入与 0%-FN 核查全流程见 [collaborator_screening_handoff.md](collaborator_screening_handoff.md)；轻量档位与三重等价门禁规范见 [lite_environments.md](lite_environments.md)。

本文用于 **2026-12-15 阶段性同步与任务交接**，聚焦两项并行主线：
1. **即刻可跑的 14 个零 Docker T0 基准**（配套纯指针筛选包 `dynbench-t0-handoff-20261215.zip`，共 **7,799** 道残余/尾量题，零 Docker、零凭据互传）；
2. **新主线：面向 DSW / 无 Docker 环境的非 Docker Sandbox Runtime 封装与加速**（优先覆盖一般 Agent 任务，既作为无 Docker 算力节点的 Fallback，也作为 DynBench 减少容器冷启动开销的核心加速能力）。

---

## 0. 当前同步基线（已同步至 `main`）

| 维度 | 当前状态 | 说明 |
| :--- | :--- | :--- |
| **T0 核心清册** | **62 / 62（100%）已接入、认证与等价加速** | 全部为 **100% 官方全量或官方正式 Mini / Hard 子集（零自定义切分）**，总计 **24,869 题**；非 T0 统一归回 `configs/benchmarks/tracker.json`（未接入队列）。 |
| **已完赛并核查的 T0** | **32 / 62** | 31 个已写入 `results/sota/summary.json`（含 `58 active` + `16 hle-upstream candidate` 待人工维护者签发）+ `agentif-upstream` 707/707 全部跑完。 |
| **A1 回传复核结论** | **`beyond-aime` / `cmphysbench` 5 道双错题全部证伪** | 2026-12-15 对回传日志完成 0%-FN 法医复核：`beyond-aime:test-012`、`test-056` 为上游整数标答错误；`cmphysbench:082/083/084` 题干明示要求归一化但上游参考未归一化。5 题均已以仅指针格式登记至 `configs/benchmarks/errata.json`，仅余 **16 道 16k 截断题**需 `32k` 复测。 |
| **低成本初筛状态** | **`4090-0` 5 条泳道已全部优雅停机** | 已完整收获 `bbeh`、`charxiv` 尾量、`mmsi-bench`、`vision-deepresearch` 4 份 `handoff` 包，以及 `browsecomp`（剔除 199 已解）与 `screenspot-pro`（剔除 769 已解）增量成果，主节点当前等待订阅额度协调。 |
| **Docker / KVM 协作模式** | **确认采用方案 B（零凭据互传）** | 16 个需 Docker/KVM 的 T0 暂由 `4090-0` 保留运行，不互传 API Key/子 Key/中转端点；其中一般 Agent 任务逐步通过下方 **非 Docker Sandbox** 迁移解锁。 |
| **Hugging Face 数据面** | **4 表仅指针导出包已就绪（本地暂存，待维护者上传）** | 通过 `dynbench publish export-hf --output .local/hf-bundle` 生成 `benchmarks_status` / `errata_and_fixes` / `accel_equivalence` / `sota_fail`（0 泄露、`include_candidates=False`）。 |

> **协作红线**：严禁提交 `.env`、`.local/`、`data/benchmarks/`、原始题面/标准答案/模型原始回复；严禁脚本自动批准 `dynbench review` 或自动上传 HF；所有 PR 提交前须通过 4 项本地门禁。

---

## 1. 即刻可跑：14 个零 Docker T0 交接清单（`dynbench-t0-handoff-20261215.zip`）

配套离线交接包 `.local/dynbench-t0-handoff-20261215.zip`（约 **66 KB**，100% 纯指针，已通过 `site_sync.py --leak-check` 0 泄露校验）解压后包含 `MANIFEST.json`、`README.md`、`SHA256SUMS` 与 4 组任务清单：

| 优先级组 | 基准 ID | 官方全量 | 已解 / 已审 | **待跑题数** | 需裁判 | 清单路径（包内相对路径） | 推荐模型通道（基于 2026-12-15 DSW 实测） |
| :--- | :--- | ---: | ---: | ---: | :---: | :--- | :--- |
| **A · 已初筛残余（高 ROI，共 711 题）** | `charxiv-upstream` | 1,000 | 975 | **25** | 是 | `A-prescreened-residuals/charxiv-upstream/residual_filter.json` | 视觉强模型终审（`Claude Opus 4.8` / `GPT-6.2-Sol` + `qwen-plus` 裁判） |
| | `bbeh-upstream`（BBEH-mini） | 460 | 402 | **58** | 否 | `A-prescreened-residuals/bbeh-upstream/residual_filter.json` | 纯文本强模型终审（含 52 残余 + 6 未打分） |
| | `mmsi-bench-upstream` | 1,000 | 790 | **210** | 否 | `A-prescreened-residuals/mmsi-bench-upstream/residual_filter.json` | 多图空间推理强模型终审 |
| | `vision-deepresearch-upstream`（testmini） | 500 | 82 | **418** | 是 | `A-prescreened-residuals/vision-deepresearch-upstream/residual_filter.json` | 视觉多跳推理强模型（当前离线闭卷协议，注意保留协议锁） |
| **B · A1 截断 32k 复测（共 16 题）** | `beyond-aime-upstream` | 100 | 98 | **2** | 否 | `B-a1-retest-32k/residual_filter.json` | 新建独立日志，`--max-output-tokens 32768` |
| | `cmphysbench-upstream` | 98 | 84 | **14** | 是 | `B-a1-retest-32k/residual_filter.json` | 新建独立日志，`--max-output-tokens 32768` + `qwen-plus` 裁判 |
| **C · 原生音频专属（共 1,000 题）** | `mmau-mini-upstream` | 1,000 | 0 | **1,000** | 否 | `C-native-audio/mmau-mini-upstream.manifest.json`（全量，不传 filter） | **`Qwen3.8-Omni-Flash` → `Qwen3.5-Omni-Plus`** 级联（已验证原生 WAV 可用） |
| **D · 其余纯 API 增量/尾量（共 6,072 题）** | `labbench2-upstream` | 821 | 500 | **321** | 是 | `D-remaining-pure-api/labbench2-upstream.json` | 廉价模型初筛 → 强模型终审 |
| | `facts-grounding-upstream` | 860 | 500 | **360** | 是 | `D-remaining-pure-api/facts-grounding-upstream.json` | 长上下文初筛 → 强模型终审 |
| | `intphys2-upstream` | 1,012 | 500 | **512** | 否 | `D-remaining-pure-api/intphys2-upstream.json` | 多图/视频理解级联 |
| | `screenspot-pro-upstream` | 1,581 | 769 | **812** | 否 | `D-remaining-pure-api/screenspot-pro-upstream.json` | GUI 视觉定位（已剔除前 500 + Stage 1 已解 269） |
| | `healthbench-upstream`（Hard） | 1,000 | 0 | **1,000** | 是 | `D-remaining-pure-api/healthbench-upstream.manifest.json`（全量） | 官方 HealthBench-Hard 连续加权细则 + 独立裁判 |
| | `browsecomp-upstream` | 1,266 | 199 | **1,067** | 是 | `D-remaining-pure-api/browsecomp-upstream.json` | 已剔除 Stage 1 已解 199；无联网闭卷或接入联网适配后再跑 |
| | `hle-upstream` | 2,500 | 500 | **2,000** | 是 | `D-remaining-pure-api/hle-upstream.json` | 高难尾量，建议先跑轻量初筛再交双强模型 |
| **合计** | **14 个零 Docker T0** | **13,198** | **5,399** | **7,799** | — | 详见 `MANIFEST.json` | — |

### 1.1 推荐执行顺序与一键命令

```bash
# 0. 更新仓库主干并校验交接包完整性
git checkout main && git pull --ff-only origin main
unzip dynbench-t0-handoff-20261215.zip -d .local/
(cd .local/dynbench-t0-handoff-20261215 && shasum -a 256 -c SHA256SUMS)

# 1. 最快收口：B 组 A1 16 题 32k 复测（约 10 分钟，独立新日志不与 16k 混用）
dynbench data pull --select beyond-aime-upstream --select cmphysbench-upstream
python -u scripts/sota/run_cascade.py \
  --config .local/models.toml \
  --stages gpt-6.2-sol:1,claude-opus-4.8:1 --gates gpt-6.2-sol,claude-opus-4.8 \
  --select beyond-aime-upstream \
  --initial-filter .local/dynbench-t0-handoff-20261215/B-a1-retest-32k/residual_filter.json \
  --max-output-tokens 32768 --jobs 2 --out-dir .local/a1-retest-32k/beyond-aime
python -u scripts/sota/run_cascade.py \
  --config .local/models.toml \
  --stages gpt-6.2-sol:1,claude-opus-4.8:1 --gates gpt-6.2-sol,claude-opus-4.8 \
  --select cmphysbench-upstream --judge qwen-plus \
  --initial-filter .local/dynbench-t0-handoff-20261215/B-a1-retest-32k/residual_filter.json \
  --max-output-tokens 32768 --jobs 2 --out-dir .local/a1-retest-32k/cmphysbench

# 2. 高性价比：A 组 4 个已初筛残余包（711 题；以 bbeh-upstream 为例）
dynbench data pull --select bbeh-upstream
python -u scripts/sota/run_cascade.py \
  --config .local/models.toml \
  --stages claude-opus-4.8:1,gpt-6.2-sol:1 --gates claude-opus-4.8,gpt-6.2-sol \
  --select bbeh-upstream \
  --initial-filter .local/dynbench-t0-handoff-20261215/A-prescreened-residuals/bbeh-upstream/residual_filter.json \
  --max-output-tokens 16384 --jobs 4 --out-dir .local/stage2/bbeh-upstream

# 3. 原生音频独占通道：C 组 mmau-mini-upstream（1,000 题，先用 --limit 5 冒烟确认）
dynbench data pull --select mmau-mini-upstream
python -u scripts/sota/run_cascade.py \
  --config .local/models.toml \
  --stages qwen3.8-omni-flash:1,qwen3.5-omni-plus:1 --gates qwen3.8-omni-flash,qwen3.5-omni-plus \
  --select mmau-mini-upstream --limit 5 --jobs 2 --max-output-tokens 4096 \
  --out-dir .local/stage2/mmau-mini-smoke
```

> **模型接口注意（2026-12-15 实测结论）**：
> - `Claude Opus 4.8`：走 Anthropic Messages 协议，文本与工具调用均已实测通过；
> - `GPT-6.2-Sol`：纯文本走 Chat Completions，**凡涉及工具调用（`tools`）务必配置 `protocol = "openai_responses"`**（Chat Completions 工具调用返回 400）；
> - `GPT-6.3-Astra`：当前网关返回 HTTP 500 路由不可用，暂不纳入面板；
> - **回传合并**：将 `.local/stage2/<id>/stage*.jsonl`、`panel.json`、`screen.json`、`verify.json` 私密回传后，主节点直接执行 `dynbench sota merge-handoff` 完成指纹强校验与归档。

---

## 2. 新主线：非 Docker Sandbox Runtime 架构与加速适配

在 DSW 等无法安装 Docker Daemon 的算力环境（以及高并发 CPU 集群 / macOS 本机）上，为一般 Agent 任务构建轻量级 **非 Docker Sandbox Runtime** 具有双重价值：
1. **环境解耦（Fallback）**：不再被 Docker Daemon / root 权限卡死，让 DSW 与普通开发机直接参与一般 Agent 与代码类 T0 评测；
2. **原生加速（Engineering Acceleration）**：跳过 `docker run`、`overlayfs` 挂载、镜像解压与 daemon IPC，纯 Python 工具态与轻量代码沙箱的单题启动耗时可从 **300–1,500 ms** 压缩到 **10–40 ms**（预计 **5×–20×** 加速），完全符合 DynBench 的 **Profiling-First + 等价门禁** 加速路线。

### 2.1 Step 0：5 分钟 DSW / 宿主机内核原语探测脚本

动手写代码前，先在目标 DSW 环境跑一次探测，确认宿主机支持的最高隔离等级：

```bash
bash -c '
echo "=== Kernel & User ==="
uname -a; id; cat /proc/sys/kernel/unprivileged_userns_clone 2>/dev/null || true
cat /proc/sys/user/max_user_namespaces 2>/dev/null || true

echo "=== Isolation Binaries ==="
for bin in bwrap unshare proot apptainer singularity podman slirp4netns pasta firejail sandbox-exec; do
  command -v "$bin" && "$bin" --version 2>&1 | head -n 1 || echo "  [missing] $bin"
done

echo "=== Test UserNS + MountNS + NetNS ==="
unshare -Urn true 2>&1 && echo "  [OK] unshare -Urn (user+net ns)" || echo "  [NO] unshare -Urn"
unshare -Urm true 2>&1 && echo "  [OK] unshare -Urm (user+mount ns)" || echo "  [NO] unshare -Urm"
if command -v bwrap >/dev/null 2>&1; then
  bwrap --ro-bind / / --tmpfs /tmp --unshare-net --die-with-parent /bin/true 2>&1 \
    && echo "  [OK] bwrap full sandbox" || echo "  [NO] bwrap full sandbox"
fi

echo "=== Python rlimit & cgroup ==="
python3 -c "import resource, os; print(\"RLIMIT_NOFILE:\", resource.getrlimit(resource.RLIMIT_NOFILE)); print(\"RLIMIT_AS:\", resource.getrlimit(resource.RLIMIT_AS)); print(\"cpus:\", os.cpu_count())"
cat /proc/self/cgroup 2>/dev/null | head -n 5 || true
'
```

根据探测结果自动落入三级隔离能力：
- **Level 3（首选 · 内核级命名空间隔离）**：`bwrap`（Bubblewrap）或 `unshare -Urmn` 可用 → 支持只读根文件系统 `--ro-bind`、`/assets` 精确挂载、独立网络命名空间 `--unshare-net`、PID 命名空间 `--unshare-pid` 与 `--die-with-parent`，隔离强度最接近 Docker 且无 daemon 开销；
- **Level 2（用户态隔离）**：`proot` / `apptainer`（Linux）或 `sandbox-exec`（macOS）可用 → 支持虚拟路径重映射（`/assets/...`）与文件系统根目录限制；
- **Level 1（硬化子进程隔离 · 适用纯 Python 工具态与受控评测）**：`unshare`/`bwrap` 被容器内 seccomp 禁止时（常见于部分 DSW 容器），使用隔离 `venv` + `env -i` 凭据清除 + 独立临时工作区 + `os.setsid()` 进程组清理 + `resource.setrlimit`（CPU/RAM/FSIZE/NOFILE）+ 无公网代理守卫 + `validate_mount_target` 路径校验。

### 2.2 Step 1：23 个容器/KVM T0 的三档非 Docker 可行性分级

| 档位与推进阶段 | T0 基准列表（共 23 个） | `task_kind` | 为什么适合 / 不适合非 Docker | 预期加速与落地难度 |
| :--- | :--- | :--- | :--- | :--- |
| **Tier 1 · 首批落地（一般 Agent / 代码沙箱，优先做）** | **未完赛 5 个**：`gaia2-upstream`（160）、`tau2-bench-upstream`（114）、`apex-agents-upstream`（480）、`spreadsheetbench-2-upstream`（247）、`arxivlean-upstream`（53）；<br>**已审计可复用加速 6 个**：`mcpmark-upstream`（71）、`devrev-enterprise-bench-upstream`（42）、`baxbench-upstream`（196）、`bigcodebench-upstream`（1,140）、`livecodebench-upstream`（1,055）、`aethercode-upstream`（384） | 全部 `composed` | 绝大多数通过 `Composed._sandbox()` + `compose/tools.py` 的 **JSON-line stdin/stdout `tool_server.py`** 运行纯 Python 环境状态机或独立脚本判分器，不依赖 systemd/特权内核模块；`arxivlean` 仅需宿主机 `elan`/Lean4 工具链与预缓存 `.olean`。 | **难度低–中**；消除容器启停后预期 **5×–20×** 加速；**单套实现即可同时覆盖 11 个 T0**。 |
| **Tier 2 · 第二阶段（OCI Rootfs 解包 + Rootless 执行）** | `swe-bench-pro-upstream`（Hard-51）、`swe-bench-multilingual-upstream`（300）、`terminal-bench-4-upstream`（66）、`long-horizon-terminal-bench-upstream`（77）、`featurebench-upstream`（100）、`hwe-bench-upstream`（172）、`livecvebench-upstream`（130） | `harbor` / `repo-patch` / `featurebench` / `livecve` | 一题一镜像且依赖系统级 apt/编译器/多语言工具链；需要通过 `skopeo` / `umoci` / OCI layer 解包到只读 squashfs/目录 + Overlay/CoW，再经 `bwrap` / `proot` 执行。若 DSW 禁止 `userns`，仅能用 `proot`（有 ptrace 性能折损，需实测取舍）。 | **难度中–高**；强依赖 DSW 是否开放 `bwrap`/`unshare -Urm` 或 `proot`。 |
| **Tier 3 · 明确不做非 Docker（继续保留 `4090-0`）** | `webarena-pro-upstream`（146，多站点后端容器编排）+ 4 个 KVM 桌面：`osworld-linux`（360）、`waa-windows`（154）、`androidworld-upstream`（116）、`macagentbench-upstream`（676） | `webarena` / `desktop` | 依赖完整 OS 内核虚拟化（`/dev/kvm`）、图形会话或重型多服务网络栈；在 DSW 无特权容器内强行模拟维护成本极高且难以保证对齐等价。 | **不做非 Docker**；继续由 `4090-0` KVM WarmVMPool 与 Docker 负责。 |

### 2.3 Step 2：DynBench 统一接口落地蓝图（对齐现有代码骨架）

不要另起炉灶写一套独立评测器——**严格沿用 DynBench 现有三处原生扩展接缝**，确保所有已有 CLI、断点续跑、协议指纹与 0%-FN 核查无缝兼容：

```mermaid
flowchart TB
    CLI["dynbench bench run --env-profile auto|lite|official"] --> PROFILES["src/dynbench/environments/profiles.py<br/>注册 agent-nondocker 档位 + 三重等价门禁"]
    PROFILES --> SEAM1["接缝 A · Composed 工具与脚本沙箱<br/>src/dynbench/compose/tools.py<br/>src/dynbench/benchmarks/kinds/composed.py:_sandbox()"]
    PROFILES --> SEAM2["接缝 B · 通用容器后端注册表<br/>src/dynbench/execution/backends.py<br/>ExecutionBackend Protocol + BackendRegistry"]
    SEAM1 --> L3["Level 3: BubblewrapSandbox (bwrap)"]
    SEAM1 --> L2["Level 2: ProotSandbox / SeatbeltSandbox"]
    SEAM1 --> L1["Level 1: HardenedSubprocessSandbox (venv+rlimit)"]
    SEAM2 --> NDB["NonDockerSandboxBackend<br/>platform='linux-sandbox' | 'macos-sandbox'"]
```

具体改动清单（按模块拆分，适合分 2–3 个小 PR 渐进合入）：

1. **模块 1 · 内核原语探测与非 Docker 沙箱底座（`src/dynbench/execution/nondocker.py` + `backends.py`）**：
   - 新增 `probe_nondocker_capabilities() -> dict`，结构化返回 `level`（`"bwrap" | "proot" | "seatbelt" | "subprocess"`）、`userns`、`netns`、`bwrap_path`、`proot_path` 与缺失项诊断；
   - 在 `src/dynbench/execution/backends.py` 中：
     - 扩展 `BackendRegistry.register()` 允许 `"linux-sandbox"` 与 `"macos-sandbox"` 平台标签；
     - 新增 `NonDockerSandboxBackend` 实现 `ExecutionBackend` Protocol（`check()`、`run(spec, task, ...) -> RunEvidence`），统一走 `RunEvidence` 证据链。
2. **模块 2 · `composed` 一般 Agent 工具沙箱无缝路由（`src/dynbench/compose/tools.py` & `composed.py`）**：
   - `T.Sandbox` 本身只通过 **JSON-line stdin/stdout**（`json_pipe_send` / `json_pipe_readline`）与 `tool_server.py` 通信（`op: "tools" | "call" | "state"`），天然与底层隔离机制解耦！
   - 抽取最小公共协议基类 / 工厂 `open_tool_sandbox(runtime="docker"|"nondocker", ...)`：
     - Docker 模式保持现有 `T.Sandbox` 零改动；
     - 非 Docker 模式按探测等级启动 `bwrap` / `proot` / 硬化 `venv` 子进程运行同一个 `tool_server.py` 与 pinned environment script，将 `mounts` 映射至只读资产目录（校验复用 `validate_mount_target`），临时可写工作区挂载为每题独立 `tempfile.TemporaryDirectory`。
   - 对 `composed` 下的 `script` / `program` 代码判分器（`src/dynbench/compose/runners.py`），复用同一套隔离执行器作为 Tier 1 第二步扩展。
3. **模块 3 · 环境档位、协议指纹与三重等价对齐门禁（`src/dynbench/environments/profiles.py`）**：
   - 在 `BUILTIN_PROFILES` 注册：
     - `"agent-nondocker"`（`target="composed-agent"`, `tier="lite"`, `backend="nondocker-sandbox"`, `official_baseline="docker-container"`, `host_needs=()`）；
   - 严格遵守防混算铁律：
     - `--env-profile auto` 仅在 `<state>/images/env-profiles.json` 中存在通过 **`manifest_ok` + `oracle_parity` + `noop_parity`** 的记录时自动切入 `lite-aligned`，否则无 Docker 时给出清晰提示或回退；
     - 开发与调试期显式传 `--env-profile lite` 运行，结果行自动打标 `env_profile: "lite-unverified"`，**绝不与官方 Docker 面板静默混算**；
   - 首批拿 **`tau2-bench-upstream`（114 题）** 与 **`gaia2-upstream`（160 题）** 在 `4090-0` 上与官方 Docker 跑双边对齐对照（100% `passed`/`score`/`grader_status` bit-for-bit 一致），通过后即可升级为 `lite-aligned` 并登记进 `configs/benchmarks/acceleration.json`。

### 2.4 Step 3：非 Docker 沙箱必须守住的 6 条安全与防污染底线

| 编号 | 风险 | 强制防护措施 |
| :---: | :--- | :--- |
| 1 | **环境变量 / API Key 泄露** | 子进程必须使用 **`env -i`** 清空父进程环境，仅注入显式白名单（`PATH`、`LANG=C.UTF-8`、`HOME=<task_tmp>`、`TMPDIR=<task_tmp>`、`PYTHONNOUSERSITE=1`），严禁透传 `.env`、HF Token 或云端凭据。 |
| 2 | **跨题文件污染与路径逃逸** | 每题独占全新 `tmp_root`；只读资产禁止可写挂载；复用 `validate_mount_target` + `Path.resolve().is_relative_to(...)` 拒绝 `..` 与符号链接逃逸；`close()` 时 `shutil.rmtree(..., ignore_errors=True)` 彻底清理。 |
| 3 | **僵尸进程与 Fork 炸弹** | `subprocess.Popen(..., start_new_session=True)` 独占进程组；`close()` / 超时一律 `os.killpg(pgid, SIGKILL)` 整组回收；Linux 下配合 `prctl(PR_SET_PDEATHSIG, SIGKILL)` 或 `bwrap --die-with-parent`。 |
| 4 | **内存 / CPU / 磁盘失控** | `preexec_fn` 设置 `resource.setrlimit`：`RLIMIT_CPU`、`RLIMIT_AS`（匹配 `memory_mb`）、`RLIMIT_FSIZE`（防写爆磁盘）、`RLIMIT_NOFILE`、`RLIMIT_NPROC`（匹配 `pids_limit`）。 |
| 5 | **无网评测越权访问外网** | Level 3 用 `bwrap --unshare-net` / `unshare -Urn` 真断网；Level 1 在无法开 netns 时，除清空代理并设 `http_proxy=http://127.0.0.1:0` 外，通过 `sitecustomize.py` 注入只读 socket 守卫（`network="none"` 时拒绝非 loopback `socket.connect`），防止被测代码偷偷连外网。 |
| 6 | **环境依赖漂移（对齐失真）** | 每个 Tier 1 基准在 `benchmarks/<id>/` 锁定非 Docker Python 依赖清单（如 `requirements-nondocker.txt` + hash），通过 `uv venv` / 缓存目录按内容哈希复用只读 `venv`，确保与官方 Dockerfile `pip freeze` 关键版本一致并通过 `manifest_ok`。 |

> **可选扩展 · `Qwen-Plus` 联网搜索适配**：若后续需在无 Serper/Tavily Key 的环境下跑联网模式（如 `browsecomp` / `vision-deepresearch` / `deepresearch-bench-ii` 联网对照），可在 `src/dynbench/compose/web.py` 新增只读检索 provider（包装 DashScope `qwen-plus` 联网返回的标准 `{title, url, snippet}` 列表），同样受 `ProtocolFingerprint` 显式区分，不与离线闭卷混算。

### 2.5 Step 4：推荐两周推进节奏与 PR 验收门禁

1. **里程碑 M1（Day 1–2）**：
   - 在 DSW 运行 2.1 节探测脚本，确认可用隔离等级（`bwrap` / `proot` / `subprocess`）；
   - 同步收口 **B 组 A1 16 题 32k 复测** 与 **A 组 `charxiv`（25）+ `bbeh`（58）**（半天即可完成 3 个 T0 收尾！）。
2. **里程碑 M2（Day 3–6 · PR #1 `feat/nondocker-sandbox-core`）**：
   - 落地 `src/dynbench/execution/nondocker.py` + `backends.py` 注册 + `profiles.py`（`agent-nondocker`）+ `compose/tools.py` 非 Docker `tool_server.py` 沙箱；
   - 补齐 6 条安全红线的单元测试（`env -i` 凭据不可见、路径逃逸拒绝、进程组超时清理、`rlimit` 生效、`network="none"` 拦截、跨题零状态泄露）；
   - 用 **`tau2-bench-upstream`** 与 **`gaia2-upstream`** 跑通 `dynbench bench controls --env-profile lite` 与 `--limit 2` 冒烟。
3. **里程碑 M3（Day 7–10 · PR #2 `accel/nondocker-tier1-parity`）**：
   - 主节点在 `4090-0` 上跑 Docker vs Non-Docker 双边等价对照（`manifest_ok` / `oracle_parity` / `noop_parity` + 实测墙钟加速比），通过后写入 `configs/benchmarks/acceleration.json`；
   - 解锁 DSW 侧直接跑 **`tau2-bench`（114）**、**`gaia2`（160）**、**`apex-agents`（480）**、**`spreadsheetbench-2`（247）** 等一般 Agent T0。
4. **并行主线**：按预算节奏推进 **C 组 `mmau-mini-upstream`（1,000 题原生音频）** 与 **A/D 组其余零 Docker T0**。

**提 PR 前四项必跑门禁（单主干 `main`，基于特性分支提 PR）**：

```bash
python -m pytest -q
python scripts/ci/check_contracts.py
python scripts/site/site_sync.py --leak-check site/public/data
dynbench maintain audit --only-certified --fail-on-issues
```

---

## 3. 2026-12-16 架构定调与最新分工更新

### 3.1 统一四级执行环境阶梯（`none → nondocker-sandbox → docker → kvm`）

- 明确**不依赖外部 Harbor 等碎片化运行时**（对上游 Harbor 目录格式仅保留数据/校验脚本解析，底层执行全部统一收口到 DynBench 自有执行层），统一为四级阶梯（`src/dynbench/environments/profiles.py:ENVIRONMENT_LADDER`）：**无环境（`none`）→ 通用非 Docker 沙箱（`nondocker-sandbox`）→ Docker 容器（`docker`）→ KVM 桌面虚拟机（`kvm`）**。
- 原则：**能不用环境就不用；需要隔离工作区或 Python/工具运行时，通过等价门禁后默认优先使用非 Docker 沙箱（更轻、更快）；仅系统级多语言编译/多服务/完整 OS 才回退到 Docker 或 KVM**。
- `src/dynbench/benchmarks/gate.py` 已在 `main` 上修复 `unlisted_fixture: true` 过滤逻辑（不再误扫 5 个已降级旧 fixture），`feat/nondocker-sandbox-core` rebase `main` 后即可直接全绿提 PR。

### 3.2 全部 62 T0 双轨裁判模型分级（`configs/benchmarks/judge_policy.json`）

对全部 62 个 T0 完成梳理（41 无裁判 + 12 `equivalence_checker` + 9 `rubric_scorer`），并已写入 `src/dynbench/selection/judge_policy.py` 与 `handoff.py`：

- **`equivalence_checker`（等价核验回退 / Check Model 占位符）**：题目有明确标答，裁判仅解决字符/符号等价匹配；统一选用足够强的**非同家族自判** Check Model（如 `qwen-plus`、`deepseek-v4.1-flash`、`gemini-4-hydrogen`）。`merge-handoff` 在核心题面/评分器指纹 100% 严锁的前提下，自动放行同规范模型跨网关合并与经审计的非自判 Check Model 替换（写入 `merge_report.json["fingerprint_parity"]["judge_audit"]`）。
- **`rubric_scorer`（主观打分 / 多维 Rubric / 监视器 Value Model）**：最终正式评测须对齐 `official_judge_models`；替换不同裁判模型仍严格触发 `ProtocolDriftError`。

14 个零 Docker T0 裁判分工速查：

| 类别 | 基准列表 | 裁判口径 |
| :--- | :--- | :--- |
| **无裁判（6 个，直接全速跑）** | `bbeh`（58）、`mmsi-bench`（210）、`beyond-aime`（2）、`mmau-mini`（1,000）、`screenspot-pro`（812）、`intphys2`（512） | 无需裁判模型 |
| **`equivalence_checker`（6 个，通用 Check Model）** | `cmphysbench`（14，已跑完）、`charxiv`（25，已跑完）、`vision-deepresearch`（418）、`browsecomp`（1,067）、`labbench2`（321）、`hle`（2,000） | 统一用非自判 Check Model（`qwen-plus` / `deepseek-v4.1-flash` / `gemini-4-hydrogen` 均可）；已跑完的 `cmphysbench` 与 `charxiv` 均**无需重跑强模型** |
| **`rubric_scorer`（2 个，对齐官方 Value Model）** | `healthbench-upstream`（Hard-1,000，官方 `gpt-4.1`）、`facts-grounding-upstream`（360 尾量，官方三家族裁判委员会 `gemini-1.5-pro` + `gpt-4o` + `claude-3.5-sonnet`） | 廉价初筛可单独建日志，**最终正式评测须对齐官方裁判模型**（且禁止自判） |

### 3.3 下一阶段分工（代码开发与结果跑测分离并行）

- **主维护者侧（本地 + `4090-0`）**：
  1. 评审并合并 Yujie 的 PR #1（`feat/nondocker-sandbox-core`），在 `4090-0` 完成 `Tau2-Bench` + `GAIA2` 同机 Docker vs Non-Docker 三重等价门禁与 ABA 测速，登记 `acceleration.json`；
  2. 将通用非 Docker 沙箱扩展到其余 Tier-1 `composed` 基准（`apex-agents`、`spreadsheetbench-2`、`arxivlean` 及代码/工具类 T0）并统一清理代码架构；
  3. 在 `4090-0` 承接 16 个重型容器/KVM T0 的正式评测与全库 0%-FN 合并归档。
- **协作者侧（DSW + 前沿 API）**：
  1. Rebase `main`（已含 `gate.py` 修复）并推送 `feat/nondocker-sandbox-core` 提 PR #1；
  2. 私密回传已跑完的 A1 16 题 32k 与 CharXiv 25 题原始日志；
  3. 聚焦推进零 Docker T0 筛选：优先 6 个无裁判基准 + 4 个未跑 `equivalence_checker` 基准（`vision-deepresearch` / `browsecomp` / `labbench2` / `hle`），最后按官方裁判口径收口 `healthbench-hard` 与 `facts-grounding`。
