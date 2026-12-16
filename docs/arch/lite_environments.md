# 轻量环境档位与等价对齐门禁（Lite Environments）

完整操作系统虚拟机、跨架构模拟镜像以及逐题冷构建的多服务容器栈往往会显著增加本地评测的硬件门槛与执行耗时。DynBench 遵循的核心原则是：**按「统一四级执行环境阶梯（`none → nondocker-sandbox → docker → kvm`）」优先选用最轻量、可复用、原生的执行层（绝不引入外部 Harbor 等独立编排运行时——对 Harbor 格式的上游任务包仅保留目录格式解析，底层执行全部统一收口在 DynBench 自有执行层内），但任何轻量档位在成为默认选项之前，必须先通过严格的「等价对齐门禁（Equivalence Alignment Gate）」，绝不以牺牲评分一致性换取运行速度。**

## 0. 统一四级执行环境回退阶梯（`ENVIRONMENT_LADDER`）

`src/dynbench/environments/profiles.py` 定义统一四级环境阶梯（`none → nondocker-sandbox → docker → kvm`）与路由函数 `resolve_environment_tier(...)`：

| 层级 | 标识 | 适用范围 | 选择与回退原则 |
| :---: | :--- | :--- | :--- |
| **L0** | `none` | 纯 API、规则/符号/裁判评测基准 | **首选**：无需任何沙箱或容器，零环境开销 |
| **L1** | `nondocker-sandbox` | 仅需隔离工作区、Python 运行时或只读资产的一般 Agent 与代码沙箱（如 `Tau2-Bench`、`GAIA2`、后续推广至全部 Tier-1 `composed` 基准） | **优先于 Docker**：通过 Linux `unshare` 等轻量隔离消除容器启停开销；通过三重等价门禁后 `auto` 自动优先选用，未对齐或无 Docker 时以 `lite-unverified` 显式分层运行 |
| **L2** | `docker` | 依赖完整系统级工具链、多语言编译环境、独立 Rootfs 或多服务编排的基准（SWE / Terminal / LiveCVE / WebArena-Pro / GPU Kernel） | 仅当任务无法安全落入通用轻量沙箱，或沙箱尚未通过等价门禁且宿主机具备 Docker 时使用 |
| **L3** | `kvm` | 必须运行完整操作系统桌面或移动模拟器的基准（Linux / Windows 11 / macOS / Android 桌面） | 仅用于 OS 级桌面/移动端交互任务，配合 `KVM WarmVMPool` 快照热恢复提速 |

## 1. 环境档位矩阵（`dynbench env profiles`）

`src/dynbench/environments/profiles.py` 维护各目标平台的官方基线（`official`）与轻量替代档位（`lite`）：

| 目标平台 | 官方基线（`official`） | 轻量替代档（`lite`） | 核心轻量化机制 |
| --- | --- | --- | --- |
| **Linux 桌面（OSWorld-Verified）** | `linux-kvm`（Ubuntu QEMU/KVM 完整虚拟机，`osworld-linux`） | `linux-container`（原生架构容器：Xvfb + 必需桌面应用 + guest server） | 移除整机虚拟机与 KVM 依赖，支持多架构原生并发执行 |
| **Windows 桌面（WAA）** | `win-official`（Windows 11 KVM 完整虚拟机，`waa-windows`） | `win-lite`（精简基础镜像 + `WinDesktopRecipe` 隐藏后台服务与关闭 QuickEdit） | 剔除非评测必需的预装与后台遥测组件，只读基础层叠加临时 Overlay |
| **macOS 桌面（MacAgentBench）** | `macos-qemu`（Linux KVM Path B QEMU 虚拟机，`macagentbench-upstream`） | `macos-tart`（Apple Silicon 原生 `Virtualization.framework` / `tart`） | 使用宿主机硬件原生虚拟化，避免跨指令集软件模拟 |
| **Android 桌面（AndroidWorld）** | `android-kvm`（开源 AOSP/AVD + KVM，`androidworld-upstream`） | `docker-redroid`（基于 Linux `binder_linux` 的轻量原生容器） | QuickBoot 快照与 qcow2 差分盘实现 2–4 秒任务级重置 |
| **SWE-bench** | `swe-official`（上游 x86_64 实例镜像） | `swe-native-aligned`（按官方 `pip freeze` 锁定重建的原生架构共享环境层） | 同 repo-version 复用依赖层，消除 ARM 宿主机的跨架构仿真开销 |
| **Harbor / 终端栈** | `harbor-cold`（每题本地从头执行 `docker build`） | `harbor-pinned-prebuilt`（通过 `harbor.pin_slice` 锁定 OCI digest 的预构建镜像） | 跳过重复编译，复用共享基础镜像层并保证 digest 不可变 |
| **一般 Agent 工具沙箱（规划中）** | `docker-container`（每题 `docker run` 只读工具容器） | `agent-nondocker`（`bwrap` / `proot` / 硬化隔离 `venv` + `rlimit`，无 Docker 依赖） | 面向 DSW 等无 Docker 算力节点，复用 JSON-line `tool_server.py` 协议并消除容器冷启动（设计蓝图见仓库 `docs/arch/collaborator_nondocker_handoff.md`） |

## 2. 三重等价对齐门禁（Equivalence Alignment Gate）

所有轻量档位的核验记录统一持久化在 `<state>/images/env-profiles.json`（或 SWE 对应的对齐记录文件）中，必须同时满足以下三项检查方可标记为 `aligned`：

1. **软件与能力清单校验（`manifest_ok`）**：逐项核对关键运行时版本、系统/语言依赖包、必需桌面应用以及 guest server 接口是否与官方基线一致；任何已知差异必须显式登记而非隐藏。
2. **正对照等价校验（`oracle_parity`）**：在官方基线与轻量档位上使用同一批代表性任务的参考解（oracle / gold patch）运行评测，两者的通过结论必须完全一致。
3. **负对照等价校验（`noop_parity`）**：在两种环境上执行空操作或错误补丁（no-op / empty patch），两者必须一致判定为失败，确保轻量化改造不会引入环境残留或误判通过。

## 3. 运行期档位选择与防混算约束

通过 `--env-profile auto | lite | official` 控制运行期环境选择，所选档位与对齐状态会自动写入结果行及六元组协议指纹（`ProtocolFingerprint`）：

- **`auto`（默认）**：仅当本地存在已通过三重门禁的对齐记录时自动启用 `lite`（记录为 `lite-aligned`）；否则安全回退至官方基线（记录为 `official-fallback`）。
- **`lite`**：显式强制使用轻量档位；若缺少对齐记录，结果行会明确标注 `lite-unverified`，并在 SOTA-Fail 冻结面板筛选中禁止与官方或已对齐结果混算。
- **`official`**：强制使用官方基线环境，用于复现对照、边界争议仲裁或首次生成对齐基线。

```bash
# 查看当前宿主机所有支持的环境档位、对齐状态与主机需求
dynbench env profiles
dynbench env profiles --target linux-desktop

# 评测时显式指定环境档位（默认 auto）
dynbench bench run --select osworld-linux --env-profile auto \
  --config .local/models.toml --models <model_id> --journal .local/run.jsonl
```

## 4. 新增轻量环境档位的标准步骤

1. 在 `src/dynbench/environments/profiles.py` 的 `BUILTIN_PROFILES` 中声明目标档位、基线名称、构建配方与宿主机前置需求；
2. 提交可复现的构建配方（如 `LayerRecipe` 子类或锁定依赖版本的瘦身 Dockerfile）；
3. 在同一批代表性任务上对照官方基线运行清单校验与正/负对照，通过 `profiles.record_alignment(...)` 写入实测对齐记录；
4. 验证 `--env-profile auto` 能正确识别对齐状态并在结果行中保留完整的 `env_profile` 审计元数据。

## 5. 全本地 4 层可组合镜像与单机全 OS 统一调度（`dynbench env compose`）

为了避免维护庞大的外部预构建镜像仓库，DynBench 提供完全本地化、基于 BuildKit 内容哈希缓存的 4 层组合构建引擎（`src/dynbench/platforms/composable_env.py`）：

1. **Layer A · 极简 OS 基座（`environments/base/`）**：`python-3.12-slim`、`ubuntu-24.04`、`cuda-12.4`、`desktop-linux`、`vm-linux`、`vm-windows`、`vm-macos`、`android-emulator`（全部由 CI 预构建至 GHCR 并按 `spec_hash` 自动跳过未变更镜像），统一内置 `tini` 与最小依赖。
2. **Layer B · 共享能力工具包（`environments/packs/`）**：`media`（新版加速 `ffmpeg` / `sox` / `imagemagick`）、`code`、`science`、`browser`、`kernel`（`cmake` / `ninja-build` / `triton` 算子编译与 CPU 预检），不同基准跨任务复用同一底层缓存并默认开启工程加速（如更快的媒体解码器与 `uv` 缓存），同时严格锁定上游基准自身版本与官方评分器。
3. **Layer C · 基准专属适配层（`benchmark_overlay`）**：按需叠加单个基准特有的系统软件、依赖包或配置文件。
4. **Layer D · 单题动态叠加层（`task_overlay`）**：针对“一题一环境”的场景，轻量任务直接挂载进常驻 `ContainerPool`，需独立软件环境的任务则在本地 BuildKit 之上增量叠薄层并按 `spec_hash` 复用。

在单台支持 KVM（`/dev/kvm`）的 Linux 宿主机上，`resolve_host_execution_plan` 提供统一的多 OS（含移动端 Android）与无卡 GPU 调度接口：
- `linux`（CLI / Code / SWE / Harbor / GPU）：本地 Docker + `--gpus` + `ContainerPool`；若本机无物理 GPU，可显式选择 `--gpu-backend remote-gpu-runner`（或 `DYNBENCH_GPU_BACKEND=ssh://...` / `modal:...` / `runpod:...`）派发远端 GPU 测速，或 `--gpu-backend cpu-kernel-precheck` 在无卡环境运行 `nvcc` 静态编译门禁与 `TRITON_INTERPRET=1` 数值正确性预检（禁用 GPU 速度指标且不混入正式 GPU 榜单）；
- `linux-desktop`：轻量容器桌面（Xvfb + XFCE + VNC）或 KVM；
- `android-emulator`：开源 AOSP/AVD + KVM（QuickBoot 快照 + qcow2 差分盘，2–4 秒任务级重置），或经等价门禁对齐后的轻量原生容器 `docker-redroid`（基于 Linux `binder_linux`，无 QEMU 开销），亦支持 `DYNBENCH_ANDROID_BACKEND` 远端 ADB/AVD 派发；
- `windows-desktop`：Docker 封装的 KVM 来宾（`docker-kvm-windows`）；
- `macos-desktop`：Apple Silicon 原生 `macos-tart`，或通过 `DYNBENCH_MACOS_BACKEND` / `--desktop-backend` 接入用户自备的统一 KVM/远端执行后端。

```bash
# 查看所有内置极简基座与共享能力包
dynbench env compose --list

# 渲染组合 Dockerfile（如 ubuntu-24.04 + media 加速包 + science 包）
dynbench env compose --base ubuntu-24.04 --pack media --pack science --render

# 检查当前宿主机的统一多 OS 执行规划或本地构建
dynbench env compose --base desktop-linux --pack browser --target-os linux-desktop --plan
dynbench env compose --base ubuntu-24.04 --pack media --build

# 优先复用 CI 预构建的 GHCR 极简 Base（无需 Docker Hub 账号，离线自动回退本地全量构建）
dynbench env compose --base ubuntu-24.04 --pack media --prebuilt-base-registry ghcr.io/dynamicbench --build
```

CI 侧通过 `.github/workflows/base-images.yml` 利用公开仓库免费的原生 `ubuntu-24.04`（`amd64`）与 `ubuntu-24.04-arm`（`arm64`）运行器，仅在 `environments/base/*.json` 的 `spec_hash` 发生变化时自动重建并推送多架构极简 Base 至 `ghcr.io/dynamicbench/base-<id>:spec-<hash16>`（使用内置 `GITHUB_TOKEN`，无需注册 Docker Hub 账号），同时将锁定的 `base-images-manifest.json` 发布到滚动 GitHub Release `base-images`。
