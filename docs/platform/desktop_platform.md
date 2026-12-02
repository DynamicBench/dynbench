# 统一桌面平台（Windows / macOS / Linux）

目标：一套平台承载所有桌面 benchmark，而不是每个 benchmark 各带一个容器/虚拟机。
所有 guest 都在测试机上的 pinned Docker 镜像里的 QEMU/KVM 虚拟机，同一时刻只运行一台。

## 三层结构

```
base layer（每个 OS 一个，只读、sha256 固定）
  └─ adapter layer（可选：某个 benchmark 需要的额外软件/文件，只读）
       └─ task overlay（每次运行新建的 qcow2，运行结束即删除）
```

| OS | base layer | 来源 | runtime 镜像 |
| --- | --- | --- | --- |
| Windows | `win-base` | tiny11 2311（Windows 11 Pro 23H2 22631.2715）无人值守安装 + Python 3.10 + 与 WAA/OSWorld 兼容的 guest server（:5000） | `dockurr/windows@sha256:16fd7c39…` |
| macOS | `mac-base` | Docker-OSX 安装的 macOS 15.8.2 Sequoia x86_64，完成设置助手，开启 Remote Login（仅 verifier 用的密钥 SSH） | `sickcodes/docker-osx@sha256:3a3c82c7…` |
| Linux | `linux-base` | OSWorld 官方 Ubuntu 22.04 镜像（含 :5000 guest server） | `happysixd/osworld-docker@sha256:0e6497a9…` |

已构建的 adapter layer：

| adapter layer | parent | 加了什么 | 构建方式 |
| --- | --- | --- | --- |
| `win-desktop`（sha256 `b7a32ff6…`） | `win-base` | 把开机自启的 guest server 改成隐藏启动（`wscript.exe //B` + VBS，窗口样式 0），不再在桌面中央弹出抢焦点的 cmd 窗口；关闭控制台 QuickEdit（避免点击冻结服务）；清理用户文件 | `WinDesktopRecipe`（`src/dynbench/platforms/recipes.py`） |
| `mac-desktop`（sha256 `2b188c91…`） | `mac-base` | 自动登录到 dynbench 桌面会话（`/etc/kcpassword` + `autoLoginUser`）、关闭睡眠/屏保、关闭窗口恢复并清空重启后要恢复的 App 列表、清掉安装期遗留的用户文件、把 docker-osx 必挂的 64 MiB BaseSystem 占位盘格式化为 FAT32 并设为不自动挂载 | `MacDesktopRecipe`（`src/dynbench/platforms/recipes.py`） |

层定义在 `configs/platforms/desktop.json`。其中宿主机路径写成两个环境变量，仓库里不带任何本机路径：

| 变量 | 放什么 |
| --- | --- |
| `DYNBENCH_IMAGES` | 层磁盘（`layers/<name>/`）、macOS verifier 密钥（`keys/`）、官方 evaluator 缓存（`cache/`）、每次运行的 overlay（`runs/`） |
| `DYNBENCH_NATIVE` | 上游 checkout：`WindowsAgentArena/`、`OSWorld/`（含它的 `.venv`） |

在 KVM 宿主机上把两者写进仓库根目录的 `.env`（见 `.env.example`）或 shell 环境，shell 里的值优先，可以用 `~`。
变量没设时，加载 WAA / OSWorld 任务会报错并指出是哪个变量；移植的 macOS 任务随仓库分发，不受影响。

构建/校验用 `scripts/desktop/build_base.py`：

- `finalise <layer>`：冻结已构建的层（hash、只读、写 `layer.json`）；
- `build <adapter-layer> --secret-file F --out R`：在 parent 上新建可写 overlay 作为该层磁盘，启动虚拟机，
  按 `LayerRecipe` 子类逐步执行（只记录步骤名、命令 hash、返回码；sudo 密码只走 stdin，不记录），
  关机后自动 finalise；
- `boot-check <env> --out R`：在 task overlay 上开机，等到桌面就绪，检查桌面是否干净，保存截图 hash；
- `verify <layer>`：检查整条链存在、只读、sha256 固定。

macOS 环境默认使用 `mac-desktop`，Windows 环境默认使用 `win-desktop`；Linux 的 OSWorld 任务目前直接跑在 `linux-base` 上（官方镜像已是干净桌面，暂不需要 adapter layer）。
三个平台使用同一个 agent loop（`dynbench-desktop-episode/v3`）：每步动作后先等待，再截图直到连续两帧相同（最长 8 秒），记录 `screen_changed`；给模型的历史包含动作、画面是否变化和截短的思路，思路本身不落盘。
新增一个 adapter layer = 写一个 `LayerRecipe` 子类 + 在 `desktop.json` 里登记，不需要新的容器或镜像。

## 类层次

```
DesktopEnvironment                      统一接口：start / observe / act / guest / stop / evidence
  └─ QemuDockerVM                       overlay、QMP、端口、网络、证据记录、拆除
       ├─ WindowsVM   (dockur/windows)  guest = HttpGuest(:5000)
       ├─ LinuxVM     (osworld-docker)  guest = HttpGuest(:5000)
       └─ MacOSVM     (docker-osx)      guest = SshGuest(:10022)

BenchmarkAdapter                        load / setup / grade / reset（预置非目标状态）
  ├─ OfficialEvaluatorAdapter           在 sidecar 里调用 benchmark 官方 getters + metrics
  │    ├─ WAAAdapter                    在 pinned windowsarena/winarena 镜像里跑官方 evaluator
  │    └─ OSWorldAdapter                用 OSWorld 官方 venv 跑官方 evaluator
  └─ PortedTaskAdapter                  DynBench 移植任务（setup/check 命令），macOS 使用

LayerRecipe                             adapter layer 的构建步骤（在可写层磁盘上通过 verifier 通道执行）
  └─ MacDesktopRecipe                   mac-desktop：自动登录 + 干净桌面
```

新增 benchmark = 写一个 `BenchmarkAdapter` 子类（必要时加一个 adapter layer），不需要新的容器体系。

## 统一的观测、动作和记录

- 观测：只有 QMP `screendump` 截图（不给可访问性树，不给 guest shell）。
- 动作：`click / double_click / right_click / type / key / scroll / wait / done / fail`，
  通过 QMP 键盘和绝对坐标 tablet 在虚拟机外部注入，三个 OS 完全相同（`platforms/actions.py`）。
- verifier 通道（HTTP guest server 或 SSH）只给 setup/判分使用，模型看不到。
- 每个 episode 写一份 `dynbench-desktop-episode/v2` 记录：任务 hash、指令 hash、每步截图/提示/动作 hash、
  requested/returned model、token 用量、verifier 结果、runtime 镜像 digest、层 sha256、Docker daemon 信息、
  网络策略、拆除结果。不保存 API key、提示词、原始回答或截图。

## 判分可信度：两个对照

每个任务都同时跑：

- **负对照**（`negative_control`）：不做任何操作直接判分，必须失败；
- **正对照**（`oracle_control`）：harness 通过 verifier 通道执行已知正确的命令，必须通过。

两者都成立才说明 verifier 能区分成功与失败（`grader_controls_ok`）。对照不是模型成绩。
若 golden image 已经处于目标状态（例如时区本来就是目标时区），用 adapter 的 `reset` 预置非目标状态。

不可行任务（OSWorld / WAA 的 `infeasible`，以及移植任务里 `check: {"infeasible": true}`）按上游规则判分：
只有最后一个动作是 `fail` 才得 1 分；可行任务以 `fail` 结束一律 0 分。这类任务的正对照是
`{"final_action": "fail"}`，不执行命令，直接以 FAIL 结束 episode；负对照不做动作、以 `max_steps` 结束，必须失败。
agent 默认最多 15 步，与 OSWorld、WAA 的默认值相同。

## 网络

虚拟机容器接在专用 bridge 网络 `dynbench-egress`（由 `scripts/host/setup_allowlist_proxy.sh` 创建）。宿主机 DOCKER-USER
规则丢弃该网段的外网流量，只放行网关上的 allowlist 代理（guest 未配置使用）。模型 API 只由宿主机 harness 调用。
端口只发布到 127.0.0.1。

## 一条命令复跑

```bash
# 单个平台
python3 scripts/desktop/run_desktop_task.py --env windows --adapter waa --task all \
  --negative-control --oracle-control --model claude-sonnet --model gpt-mini \
  --out results/acceptance/native-windows-unified
# 全部平台（依次运行）+ 生成验收报告
python3 scripts/acceptance/run_acceptance.py --rerun-desktop
```
