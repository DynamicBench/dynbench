# 统一桌面与移动端平台（Linux / Windows / macOS / Android）

DynBench 采用一套统一的跨操作系统分层虚拟机与轻量容器架构承载所有桌面及移动端 GUI 基准，避免为每个基准重复维护独立的虚拟机镜像或交互脚本。同一台 Linux KVM 宿主机上所有 guest 均运行在按 digest 锁定的容器化 QEMU/KVM 运行时中，并按需支持轻量替代档位（如 Linux 容器桌面、Android Redroid 容器与内存快照秒级重置，见 [轻量环境档位与等价门禁](../arch/lite_environments.md)）。

## 1. 三层磁盘镜像结构

```text
base layer（每个操作系统一份，只读且 SHA-256 锁定）
  └─ adapter layer（可选：为特定基准安装必需软件、已登录桌面快照或环境微调，只读锁定）
       └─ task overlay（每次运行新建的临时 qcow2 差分盘，任务结束即销毁）
```

| 操作系统 | `base layer` | 基础构建内容 | 锁定运行时镜像 |
| --- | --- | --- | --- |
| **Linux** | `linux-base` | OSWorld 官方 Ubuntu 22.04 桌面镜像（含 `:5000` guest server） | `ghcr.io/dynamicbench/base-vm-linux` / `happysixd/osworld-docker@sha256:0e6497a9…` |
| **Windows** | `win-base` | 精简 Windows 11 无人值守安装 + Python 3.10 + WAA/OSWorld 兼容 guest server（`:5000`） | `ghcr.io/dynamicbench/base-vm-windows` / `dockurr/windows@sha256:16fd7c39…` |
| **macOS** | `mac-base` | Docker-OSX macOS 15 x86_64 桌面镜像，开启仅限 verifier 使用的密钥 SSH | `ghcr.io/dynamicbench/base-vm-macos` / `sickcodes/docker-osx@sha256:3a3c82c7…` |
| **Android** | `android-base` | 开源 AOSP/AVD 系统镜像（按需拉取至 `${DYNBENCH_IMAGES}`）+ QuickBoot 快照 + 隐藏 ADB verifier 通道 | `ghcr.io/dynamicbench/base-android-emulator`（或轻量 `docker-redroid`） |

> **内存快照秒级重置**：`QMPClient`（`save_snapshot` / `load_snapshot`）与 `QemuDockerVM`（`save_ready_snapshot` / `reset_to_snapshot`）支持在已登录空闲桌面态保存实时内存 + 磁盘快照，单题环境重置可从 60–120s 冷启动压缩至 2–5s。

内置只读 `adapter layer`（由 `src/dynbench/platforms/recipes.py` 中的 `LayerRecipe` 子类可复现构建）：

- **`win-desktop`**（基于 `win-base`）：通过 `WinDesktopRecipe` 将自启 guest server 改为无窗口后台启动、关闭控制台 QuickEdit（防止误点击阻塞服务）并清理安装残留；
- **`mac-desktop`**（基于 `mac-base`）：通过 `MacDesktopRecipe` 配置桌面自动登录、关闭睡眠与窗口恢复、清理用户残留并屏蔽安装占位卷自动挂载；
- Linux 桌面基准默认直接使用干净的 `linux-base`（或在支持容器档位时使用原生 `linux-container`）。

## 2. 宿主机路径变量与构建工具

层链与资源配置声明在 `configs/platforms/desktop.json`，宿主机路径完全通过环境变量注入，仓库内不保存任何本机路径：

| 环境变量 | 用途 |
| --- | --- |
| `DYNBENCH_IMAGES` | 存放只读基础层/适配层磁盘（`layers/`）、verifier 密钥（`keys/`）、官方评估器缓存（`cache/`）与单次运行临时盘（`runs/`） |
| `DYNBENCH_NATIVE` | 存放上游官方评测框架检出目录（如 `WindowsAgentArena/`、`OSWorld/`） |

在宿主机 `.env` 或 shell 中配置上述变量后，通过 `scripts/desktop/build_base.py` 管理镜像层生命周期：

- `build <adapter-layer>`：在父层之上创建可写层并按 `LayerRecipe` 逐步执行（仅记录步骤名、命令哈希与返回码，密码经 stdin 传递且绝不落盘），完成后自动冻结；
- `finalise <layer>`：计算 SHA-256、设为只读并写入 `layer.json`；
- `boot-check <env>`：在临时 Overlay 上冷启动桌面并检查就绪状态与截图哈希；
- `verify <layer>`：校验整条继承链存在、只读且哈希与声明一致。

## 3. 核心抽象与扩展方式

```text
DesktopEnvironment                      统一生命周期接口：start / observe / act / guest / stop / evidence
  ├─ QemuDockerVM                       Overlay 管理、QMP 通道、网络隔离、证据采集与自动回收
  │    ├─ LinuxVM     (osworld-docker)  guest = HttpGuest(:5000)
  │    ├─ WindowsVM   (dockur/windows)  guest = HttpGuest(:5000)
  │    └─ MacOSVM     (docker-osx)      guest = SshGuest(:10022)
  ├─ ContainerDesktop                   Linux 轻量容器桌面档位（Xvfb + 隔离容器）
  └─ AndroidEnvironment                 Android AVD/KVM 与 Redroid 容器，隐藏 ADB verifier 通道

BenchmarkAdapter                        load / setup / grade / reset
  ├─ OfficialEvaluatorAdapter           在独立 sidecar / verifier 中调用上游官方 getters 与 metrics
  │    ├─ OSWorldAdapter                调用 OSWorld 官方评估环境
  │    ├─ WAAAdapter                    调用锁定镜像内的 WAA 官方评估器
  │    ├─ MacAgentBenchAdapter          调用 MacAgentBench 官方评估器
  │    └─ AndroidWorldAdapter           调用 AndroidWorld 官方评估器
  └─ PortedTaskAdapter                  基于受控 setup/check 命令的跨平台移植任务
```

新增桌面基准只需实现一个 `BenchmarkAdapter` 子类（必要时补充对应的 `LayerRecipe` 适配层）并在 `desktop.json` 中登记，无需引入新的虚拟化栈。

## 4. 统一观测、动作、安全与双对照

- **纯视觉观测**：模型仅接收通过 QMP `screendump` 采集的屏幕截图，不读取无障碍树，也不暴露 guest shell；
- **统一外部动作注入**：`click`、`double_click`、`right_click`、`type`、`key`、`scroll`、`wait`、`done`、`fail` 均由 `platforms/actions.py` 经 QMP 虚拟键盘与绝对坐标指针在虚拟机外部注入；动作后自动等待画面稳定（连续两帧一致）并记录 `screen_changed`；
- **隐藏 Verifier 通道**：HTTP guest server 或 SSH 通道仅向宿主机 setup 与判分器开放，对模型完全不可见；
- **网络与端口隔离**：虚拟机容器接入专用隔离桥接网络，宿主机防火墙阻断其默认外网出站，端口仅绑定至本机回环地址，模型 API 统一由宿主机侧调用；
- **正/负双对照门禁**：每道任务均验证负对照（无操作必须失败）与正对照（经 verifier 执行参考步骤必须通过，不可行任务以 `{"final_action": "fail"}` 为正对照）；
- **脱敏运行存证**：每个 episode 记录任务哈希、指令哈希、每步截图与动作哈希、模型与用量、镜像 digest、层 SHA-256 与资源回收结果，绝不落盘 API Key、原始提示词或截图原文。

## 5. 常用复测命令

```bash
# 运行单个桌面平台任务及正/负对照
python3 scripts/desktop/run_desktop_task.py \
  --env linux --adapter osworld --task all \
  --negative-control --oracle-control \
  --model <model_id> --out .local/desktop-linux

# 通过统一 bench 入口运行并指定环境档位（auto | lite | official）
dynbench bench run --select osworld-linux --env-profile auto \
  --config .local/models.toml --models <model_id> --limit 2 \
  --journal .local/desktop.jsonl
```
