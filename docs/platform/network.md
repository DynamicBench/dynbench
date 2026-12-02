# 受限网络与隔离构建规范

DynBench 在执行阶段默认采用严格断网沙箱（`--network none`），而在本地准备阶段（构建判分镜像、Terminal-Bench / Harbor 任务镜像、原生 SWE-bench 镜像及拉取按需数据集）则需要通过宿主机网络访问软件源、镜像仓库或 Hugging Face。本文汇总网络隔离边界与受限网络环境下的常见构建配置。

## 1. 三类网络通道隔离原则

| 通道 | 适用阶段 | 网络策略与配置变量 |
| --- | --- | --- |
| **评测执行面** | `bench run` / `bench controls` 判分容器 | 默认 `--network none`、只读根文件系统；需要模型出口的外部 Harness 仅允许 `gateway-only`（`--internal` 内网网关）或 `model-api-only`（宿主机域名白名单代理） |
| **按需数据面** | `dynbench data pull` / `env pull` | 仅在需要时使用 `DYNBENCH_DATA_PROXY` 访问 Hugging Face / GitHub / HTTPS 资产，绝不影响模型 API 请求；`HF_TOKEN` 仅作为非重定向请求头发送至 `huggingface.co` |
| **镜像构建面** | `docker build` / `dynbench image internalize` | 仅在构建期显式传递 `DYNBENCH_BUILD_PROXY` 与 `DYNBENCH_BUILD_NO_PROXY`，绝不将构建代理或凭据固化进最终运行时镜像 |

## 2. 受限网络常见问题排查

### 2.1 容器构建期无法解析域名
- **症状**：构建时 `apt update` 报 `Temporary failure resolving`，或镜像内部化提示容器无法解析主机名。
- **原因**：Docker `daemon.json` 中硬编码了当前网络不可达的公共外部 DNS。
- **处理**：移除 `~/.docker/daemon.json` 中的静态 `"dns"` 字段，让 Docker 跟随宿主机 DNS 解析器并重启 Docker，随后验证：

```bash
docker run --rm ubuntu:22.04 getent hosts pypi.org
```

### 2.2 小请求正常但软件源大包下载超时
- **症状**：容器内拉取 `Packages.gz` 等大索引或二进制包反复超时，而宿主机直连同一地址正常。
- **原因**：Docker Desktop 启用全局系统代理时，容器流量全部经代理转发，导致本地可达的软件源与镜像站反而受代理带宽或超时限制。
- **处理**：在 Docker Desktop 的 **Settings → Resources → Proxies** 中将代理模式切换为手动，并在 **Bypass proxy settings for these hosts** 中为常用软件源配置直连豁免，例如：

```text
mirrors.tuna.tsinghua.edu.cn,mirrors.aliyun.com,ports.ubuntu.com,archive.ubuntu.com,security.ubuntu.com,pypi.org,files.pythonhosted.org,repo.anaconda.com,conda.anaconda.org
```

同时保持 GitHub、Docker Hub 等海外源继续经代理访问。

### 2.3 `apt` 忽略 `no_proxy` 环境变量
- **症状**：已配置 `no_proxy`，但容器构建过程中的 `apt` 依然经代理转发。
- **原因**：`apt` 仅读取 `http_proxy` 而不解析通用 `no_proxy` 列表。
- **处理**：优先按第 2.2 节在 Docker 层面配置代理绕过；若只能通过构建参数控制，同时设置 `DYNBENCH_BUILD_PROXY` 与包含软件源域名的 `DYNBENCH_BUILD_NO_PROXY`，DynBench 会在构建阶段自动写入对应的 `apt` 直连配置。

### 2.4 可选 Ubuntu 软件源镜像（`DYNBENCH_APT_MIRROR`）
设置 `DYNBENCH_APT_MIRROR`（例如 `http://mirrors.tuna.tsinghua.edu.cn`）可加速基础系统包安装。由于上游配方本身不按镜像源地址锁定包签名，使用合规镜像源不会破坏等价对齐承诺（`apt` 仍完整验证 GPG 包签名，且所选源会记录在构建元数据中）。由于精简基础镜像初期尚未安装 CA 根证书，建议配置 `http://` 协议地址。

### 2.5 Docker 构建磁盘空间耗尽
- **症状**：`apt` 误报 `At least one invalid signature was encountered` / `is not signed`，或镜像层写入异常中断。
- **原因**：Docker 虚拟磁盘剩余空间不足，导致 `apt` 无法写入临时文件，校验程序将 I/O 错误误报为签名失败。
- **处理**：清理无用构建缓存并根据需要调大 Docker 磁盘配额：

```bash
docker builder prune -af
```

`dynbench image internalize` 在启动构建前会自动检查可用磁盘空间，不足时直接提示。

### 2.6 Apple Silicon 运行 x86_64 镜像报 `exec format error`
- **症状**：在 ARM64 macOS 宿主机运行 x86_64 专用任务镜像（如官方 SWE-bench 镜像）时报 `exec format error`。
- **原因**：Docker 虚拟机内未正确注册 amd64 `binfmt_misc` 模拟器（常见于非正常终止 Docker 进程后）。
- **处理**：从菜单正常退出并重启 Docker Desktop，确认 **Settings → General** 中已开启 **Use Rosetta for x86/amd64 emulation**，随后验证：

```bash
docker run --rm --platform linux/amd64 alpine uname -m   # 预期输出 x86_64
```

> **提示**：按 `@sha256:` 拉取的镜像默认没有仓库标签，可能被 `docker image prune` 视为悬空镜像误删。DynBench 拉取官方镜像后会自动附带本地保留标签以防误清理；在 ARM 宿主机通过仿真运行 x86_64 任务时，结果行会显式标注 `emulated: true` 并相应放宽墙钟超时上限。
