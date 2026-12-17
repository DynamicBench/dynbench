# 一般 Agent 的离线 Linux 沙箱

当前支持 Tau2-Bench 和 GAIA2 的 composed 工具交互。官方路径继续使用 Docker。轻量路径复用各自的 tool_server.py、固定版本的 env.py、JSON 行协议和原判分器。模型与裁判在宿主调用，沙箱只收到环境输入和工具请求。

## 运行条件

在仓库根目录使用 Linux x86_64、CPython 3.12 和已安装的 DynBench。先运行自检。

~~~bash
python -c 'from dynbench.execution import probe_nondocker_capabilities as probe; print(probe())'
~~~

以输出的 ready 和 active_backend 为准。当前执行器使用 Linux user、mount、PID、IPC、network 命名空间，需要宿主允许映射 UID/GID 0 和 52005、建立只读挂载和切换根目录。仅能运行 unshare -Urn 的机器仍可能无法执行。其他隔离工具只进入诊断，缺少必要条件时拒绝执行。macos-sandbox 仅保留注册入口。

## 准备环境

在联网的准备机下载固定源包和带哈希的 wheel。每个基准可单独准备。下列命令会下载数据，不会调用模型。

~~~bash
umask 077
assets=.local/agent-assets
mkdir -p "$assets"
curl -fL https://codeload.github.com/sierra-research/tau2-bench/tar.gz/768f3d8fe8528b4f32a5096f9ed008ae50f48ead -o "$assets/tau2-bench.tar.gz"
curl -fL https://codeload.github.com/facebookresearch/meta-agents-research-environments/tar.gz/a9fd2edccb4bc7e22fbf45c8482a5fef30a2a5a4 -o "$assets/gaia2.tar.gz"
for name in tau2-bench gaia2; do
  dynbench data pull --select "$name-upstream"
  python -m pip download --only-binary=:all: --require-hashes \
    -r "benchmarks/$name-upstream/requirements-nondocker.txt" -d "$assets/$name-wheels"
done
~~~

GAIA2 还需要 296 个后端文件。在装有与对应 Dockerfile 相同版本 huggingface-hub 的准备环境内，复用仓库下载器。下载目录的本地索引不属于原始文件树。

~~~bash
python benchmarks/gaia2-upstream/env/download_fs.py 132e26376f5e963bb59f64bcccdd02188cb08dee "$assets/snapshot"
python - "$assets" <<'PY'
import shutil, sys
from pathlib import Path
root = Path(sys.argv[1])
shutil.copytree(root / "snapshot", root / "backing", ignore=shutil.ignore_patterns(".cache"))
PY
~~~

在运行机离线构建。脚本核验源包、wheel 和后端文件树，按内容缓存独立包目录，预编译带源码哈希的字节码。默认状态目录为 .local。若使用自定义状态目录，准备、数据拉取和运行时需指定同一目录。

~~~bash
python scripts/host/prepare_agent.py --select tau2-bench-upstream --assets "$assets"
python scripts/host/prepare_agent.py --select gaia2-upstream --assets "$assets"
dynbench bench controls --select tau2-bench-upstream --env-profile lite --limit 2
~~~

GAIA2 使用模型判分。未配置裁判时，controls 会将它列入 without_controls，不能据此认定校准通过。下列命令会发起模型请求，须在确认预算并配置本地模型后运行。两题 GAIA2 对照最多有六次裁判调用，重试另计。交互式冒烟的请求量由工具轮数决定。每种环境使用独立的日志文件。

~~~bash
dynbench bench controls --select gaia2-upstream --env-profile lite --limit 2 \
  --config .local/models.toml --judge "$JUDGE"
dynbench bench run --select gaia2-upstream --env-profile lite --limit 2 \
  --config .local/models.toml --models "$SUBJECT" --judge "$JUDGE" --journal .local/gaia2-lite.jsonl
dynbench bench run --select tau2-bench-upstream --env-profile lite --limit 2 \
  --config .local/models.toml --models "$SUBJECT" --journal .local/tau2-lite.jsonl
~~~

## 隔离与证据边界

- 只运行已审核的环境、依赖和启动器。沙箱独立挂载只读运行库、工具脚本、数据和临时文件系统。宿主项目目录、凭据、宿主 /proc 和系统设备均不挂载。进程使用最小环境变量集合，按 CPU 时间、虚拟内存、单文件大小、文件描述符和进程数限制资源。
- 起始服务只保留切换身份所需的能力。原版工具服务在构造环境实例前降权。退出时回收进程组和 PID 命名空间。资源限制按进程或用户计量，同一宿主的并发任务可能共享 UID 的进程额度。CPU 亲和性只能按整核运行。
- 通用 Harness 接口当前接受离线 Python 的 -c 命令，输出标准 RunEvidence。镜像引用仅保留为对照信息。执行身份绑定实际运行时，禁止透传凭据、宿主网络、GPU、额外能力和可写根目录。
- 轻量显式选择在未对齐时写入 lite-unverified 和 env_fingerprint。续跑、响应缓存和面板校验都检查环境身份。验证前禁止把这些数据与官方结果合并。
- auto 只在具体环境指纹匹配，且 manifest_ok、oracle_parity、noop_parity 同时为真、有实际对照题时使用 lite-aligned。其余情况保留官方路径。生产对齐需在同机同题运行 Docker 和轻量版，逐题比较 passed、score、grader_status。登记前应同时报告冷启动、热启动和全程墙钟时间。单机离线回放不能证明 Docker 等价或加速比。
