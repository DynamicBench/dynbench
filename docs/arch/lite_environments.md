# 精简执行环境与等价对齐门禁（Lite Environments）

重型原生环境（完整 Windows 11 虚拟机、完整 Ubuntu QEMU/KVM 虚拟机、ARM 主机上模拟运行的 x86\_64 SWE-bench 镜像、逐题冷构建 Harbor 栈）是评测成本和墙钟耗时的主要瓶颈。

DynBench 的原则是：**能精简、能共享、能原生化就尽量降本提速，但任何精简环境都必须先过「等价对齐门禁」才能作为默认配置，绝不用牺牲评测一致性换速度。**

## 1. 现有精简档位矩阵（`dynbench env profiles`）

| 目标平台 | 官方基线 (`official`) | 精简/加速档 (`lite`) | 核心优化手段 | 预估收益（对比官方） | 验证状态 |
| --- | --- | --- | --- | --- | --- |
| **Windows 桌面（WAA）** | `win-official`（完整 Win11 Pro，12 GB RAM / 80 GB 盘 / ~65 s 开机） | `win-lite`（tiny11 23H2 + `WinDesktopRecipe` 隐藏 guest server、关闭 QuickEdit、无 UWP 冗余） | 剔除 Defender/遥测/预装应用，只读基础层 + 临时 overlay | 启动 **~3.5×**（18.4 s）、内存 **-50%**、磁盘 **-40%** | KVM 实机已验证开机与 3 题 WAA 对照 |
| **Linux 桌面（OSWorld）** | `linux-kvm`（OSWorld Ubuntu 22.04 QEMU/KVM，4 GB RAM / 50 GB 盘 / ~45 s 开机） | `linux-container`（原生架构容器：Xvfb + 必需桌面应用 + `:5000` guest server） | 去掉整台 VM 与 KVM 依赖，全平台原生运行，支持并发 | 启动 **~12.9×**（3.5 s）、内存 **-62.5%**、磁盘 **-88%** | ARM64 实测 OSWorld 20/20 对照通过 |
| **macOS 桌面** | `macos-qemu`（Docker-OSX x86\_64 QEMU，8 GB RAM / 128 GB 盘 / ~75 s 开机） | `macos-tart`（Apple Silicon `Virtualization.framework` / `tart`） | 硬件原生虚拟化，去掉 x86 模拟开销 | 启动 **~5×**（15 s）、磁盘 **-64.8%** | 代码路径已接，待 Apple Silicon 全套对照 |
| **SWE-bench** | `swe-official`（官方 x86\_64 镜像，ARM 下经 binfmt 模拟） | `swe-native-aligned`（`swe_native.py` 按官方 `pip freeze` 钉死的原生架构重建 + 共享 conda 环境层） | 同 repo-version 共享环境层，去掉 amd64 模拟 | 启动 **~3.4×**、内存 **-50%**、磁盘 **-68.8%** | ARM64 实测 2 实例与官方完全对齐 |
| **Harbor / 终端栈** | `harbor-cold`（每题本地从头 `docker build`） | `harbor-pinned-prebuilt`（`harbor.pin_slice` 匿名 OCI 解析 digest，直接拉取共享基础层预构建镜像） | 跳过重复编译，层间复用 + digest 不可变固定 | 启动 **~12×**、磁盘 **-62.5%** | 代码与单元测试通过，实测解析 SWE-bench Pro V2 镜像 |

## 2. 等价对齐门禁（Equivalence Alignment Gate）

所有精简环境统一由 `src/dynbench/environments/profiles.py` 管理，校验记录写入 `<state>/images/env-profiles.json`：

1. **软件与能力清单一致（`manifest_ok`）**：必需的运行时版本、系统/Python 依赖、桌面应用、guest server 接口与官方基线逐项比对，差异明示不隐藏。
2. **双对照行为一致（`oracle_parity` + `noop_parity`）**：在官方环境与精简环境上分别跑正对照（oracle / gold patch）与负对照（no-op / empty patch），决定性测试结果必须完全一致。
3. **运行期透明选择（`--env-profile auto|lite|official`）**：
   - `auto`（默认）：仅当 `<state>/images/env-profiles.json`（或 `swe-native.json`）存在已通过的对齐记录时启用 `lite`（结果记 `lite-aligned`），否则自动退回 `official`（`official-fallback`）。
   - `lite`：显式强制启用精简环境；若无对齐记录则标记 `lite-unverified`，避免混入正式 SOTA-Fail 面板。
   - `official`：强制使用官方基线，用于复现对照或仲裁边界案例。

## 3. 使用命令

```bash
# 查看所有环境的 official vs lite 档位、对齐状态与预估资源节省
dynbench env profiles
dynbench env profiles --target windows-desktop

# 评测时指定环境档位（默认 auto）
dynbench bench run --select waa-windows --env-profile auto --config models.toml --models <id>
dynbench bench run --select osworld-linux --env-profile lite --config models.toml --models <id>
```

## 4. 新增精简环境的接入流程

1. 在 `src/dynbench/environments/profiles.py` 的 `BUILTIN_PROFILES` 中登记档位规格（基线、配方路径、估算资源与主机需求）。
2. 提供可复现的精简构建配方（如 Windows 的 `WinDesktopRecipe`、Linux 的 `benchmarks/desktop-container/linux-osworld`、或瘦身 Dockerfile）。
3. 在同一批代表性任务上对比官方基线跑完清单校验 + 正/负对照，通过 `profiles.record_alignment(...)` 写入对齐记录与实测启动/内存/磁盘指标。
4. 对齐通过后，`--env-profile auto` 自动切换到精简环境，并保留结果行中的 `env_profile` 元数据供审计与面板冻结校验。
