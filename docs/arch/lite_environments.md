# 轻量环境档位与等价对齐门禁（Lite Environments）

完整操作系统虚拟机、跨架构模拟镜像以及逐题冷构建的多服务容器栈往往会显著增加本地评测的硬件门槛与执行耗时。DynBench 遵循的核心原则是：**优先提供轻量、可复用、原生的替代环境档位，但任何轻量档位在成为默认选项之前，必须先通过严格的「等价对齐门禁（Equivalence Alignment Gate）」，绝不以牺牲评分一致性换取运行速度。**

## 1. 环境档位矩阵（`dynbench env profiles`）

`src/dynbench/environments/profiles.py` 维护各目标平台的官方基线（`official`）与轻量替代档位（`lite`）：

| 目标平台 | 官方基线（`official`） | 轻量替代档（`lite`） | 核心轻量化机制 |
| --- | --- | --- | --- |
| **Linux 桌面（OSWorld）** | `linux-kvm`（Ubuntu QEMU/KVM 完整虚拟机） | `linux-container`（原生架构容器：Xvfb + 必需桌面应用 + guest server） | 移除整机虚拟机与 KVM 依赖，支持多架构原生并发执行 |
| **Windows 桌面（WAA）** | `win-official`（标准 Windows 11 完整虚拟机） | `win-lite`（精简基础镜像 + `WinDesktopRecipe` 隐藏后台服务与关闭 QuickEdit） | 剔除非评测必需的预装与后台遥测组件，只读基础层叠加临时 Overlay |
| **macOS 桌面** | `macos-qemu`（x86_64 QEMU 虚拟机） | `macos-tart`（Apple Silicon 原生 `Virtualization.framework` / `tart`） | 使用宿主机硬件原生虚拟化，避免跨指令集软件模拟 |
| **SWE-bench** | `swe-official`（上游 x86_64 实例镜像） | `swe-native-aligned`（按官方 `pip freeze` 锁定重建的原生架构共享环境层） | 同 repo-version 复用依赖层，消除 ARM 宿主机的跨架构仿真开销 |
| **Harbor / 终端栈** | `harbor-cold`（每题本地从头执行 `docker build`） | `harbor-pinned-prebuilt`（通过 `harbor.pin_slice` 锁定 OCI digest 的预构建镜像） | 跳过重复编译，复用共享基础镜像层并保证 digest 不可变 |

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
