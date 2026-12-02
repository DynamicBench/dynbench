# 跨平台任务与验收边界

模型 API 和操作系统执行环境是两个独立依赖。API 可以生成答案或操作计划，不能提供 Windows/macOS 内核、桌面应用、GUI 状态或 Docker daemon。因此 Linux Docker 上的同一题只能证明任务协议和容器隔离，不能证明原生 Windows/macOS 行为。

适合作为后续真实接入的公开任务源：

- **Windows Agent Arena**：真实 Windows 环境中的应用、浏览器、文件管理器、设置、VS Code 等任务；官方首版包含 154 个任务。它的验收应在 Windows VM/主机执行，并把环境快照、应用版本和任务 verifier 一起记录。
- **OSWorld**：跨 Ubuntu、Windows 和 macOS 的真实桌面任务，使用执行检查验证文件、应用状态和工作流结果。它适合统一任务 schema，但不能把 Linux Docker 当成 Windows/macOS 替代品。
- **MacArena**：基于 Apple Silicon macOS VM 的原生 macOS 任务，覆盖 macOS 应用和系统工作流。它需要 macOS/Apple Silicon runner 或远程 VM，普通 Docker context 不足以证明原生 macOS 行为。

DynBench 的做法：一个统一桌面平台，而不是每个 benchmark 一套容器（详见 [desktop_platform.md](desktop_platform.md)）。

1. 每个 OS 一个只读、sha256 固定的 base layer（Windows=tiny11，macOS=Docker-OSX，Linux=OSWorld Ubuntu），
   benchmark 需要的额外配置做成 adapter layer（`LayerRecipe` 子类），每次运行在最上面新建一个临时 overlay。
2. 环境类 `DesktopEnvironment → QemuDockerVM → WindowsVM / MacOSVM / LinuxVM` 提供同一套截图 + 键鼠动作接口；
   benchmark 类 `BenchmarkAdapter → WAAAdapter / OSWorldAdapter / PortedTaskAdapter` 负责任务、setup 和判分。
3. 每个任务都跑负对照（不操作必须失败）和正对照（已知正确操作必须通过），证明 verifier 能区分成败。
4. 容器类 benchmark 用 `DockerContextBackend`，报告记录 `platform`、`docker_context`、daemon 版本、架构、镜像 digest 和网络策略。

当前状态（`results/acceptance/acceptance-report.json`，全部在测试机上执行，2026-10-30；三个桌面平台统一使用 agent loop v3）：

- 已真实验证：
  - Linux Docker（测试机 `default`，Docker 29.1.3 x86_64）：同一 pinned harness/grader digest、同一 `HumanEval/0`、同一 verifier 的 fixture harness 通过；grader 负对照被拒绝。这是隔离与协议证据，不是模型分数。
  - `deepseek-flash` 真实调用 8 个 benchmark 各 1 题：8 通过、0 失败；代码题在 Docker grader 中判分；reference 未进入模型输入。
  - 原生 Windows（tiny11，Windows 11 Pro 23H2 22631，KVM）：3 个 WAA 任务 + 官方 evaluator，层链 `win-base` → `win-desktop`，对照全部正常；真实模型 3/6（sonnet-4-6 3/3，gpt-5.4-mini 0/3）。早先一轮 0/6 的根因是 guest server 的 cmd 窗口抢占桌面焦点，已由 `win-desktop` 层修复，旧记录保留为已取代。
  - 原生 Linux 桌面（OSWorld Ubuntu 22.04，KVM）：3 个 OSWorld 任务 + 官方 evaluator，对照全部正常；真实模型 2/6（sonnet-4-6 1/3，gpt-5.4-mini 1/3）。
  - 原生 macOS（x86，Docker-OSX/KVM，macOS 15.8.2）：3 个 DynBench 移植任务 + 私有 verifier，在真实构建的 adapter layer `mac-desktop` 上运行，对照全部正常；真实模型 3/6（sonnet-4-6 3/3，gpt-5.4-mini 0/3）。不是 MacArena 官方复现，也不是 Apple Silicon。
  - **2026-10-30 本轮复测**（`results/acceptance/rerun-20261030/summary.json`）：三平台 9 个任务重新真实执行，对照全部正常；真实模型 Windows 4/6、macOS 2/6、Linux 2/6（共 8/18），失败保留；本轮桌面任务用 OpenLux 视觉模型（此前“deepseek-flash 不支持图片”的结论是探针图片错误导致，已更正，DeepSeek 桌面结果见下）。
  - **2026-10-30 DeepSeek 桌面复测**（`results/acceptance/deepseek-desktop-20261030/summary.json`）：`deepseek-flash` 开/关思考各跑三平台 9 题，对照全部正常；模型 3/18 通过（开思考 2/9，关思考 1/9），失败保留。
- 只有代码路径/单元测试：`desktop-linux`/`desktop-windows` 的 `DockerContextBackend` 路由；Linux 的 adapter layer（构建路径通用且有测试，但 OSWorld 任务目前直接跑在 `linux-base` 上）。
- 嵌套虚拟化探测（`results/acceptance/nested-virt/`）：测试机支持嵌套虚拟化；Windows 虚拟机开 `VMX=Y` 后报告虚拟化可用，macOS 虚拟机加 `+vmx` 后 `kern.hv_support=1`。说明两台虚拟机里可以尝试安装 Docker Desktop，但尚未安装和运行。
- 当前环境不可用：macOS Docker Desktop、Windows Docker Desktop（测试机上没有这些 context），报告中标记为 `unavailable`，未用 Linux 结果替代；MacArena 官方 Apple Silicon 环境不可用。
