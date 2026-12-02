# 受限网络下的构建与运行

DynBench 会在本机构建镜像：判分镜像、Terminal-Bench 任务镜像、原生 SWE-bench 镜像、桌面容器。
在需要代理的网络里（例如国内），下面三个问题都出现过，症状各不相同，先按顺序排查。

## 1. 容器解析不了域名

症状：`apt update` 报 `Temporary failure resolving`；`dynbench image internalize` 报
"containers on this Docker daemon cannot resolve host names"。

原因：Docker 的 `daemon.json` 写死了外网 DNS（如 `1.1.1.1` / `8.8.8.8`），在这里不可达或被拦截。

处理：删掉 `~/.docker/daemon.json` 的 `"dns"` 项，让 Docker Desktop 用自带的解析器（跟随宿主 DNS），然后重启 Docker。
验证：`docker run --rm ubuntu:22.04 getent hosts pypi.org`。

## 2. 小请求正常，大文件卡住

症状：容器里拉 `Packages.gz` 这类几 MB 以上的文件超时或极慢，apt 反复 `Ign:`，宿主上同一个 URL 却很快。

原因：Docker Desktop 的代理设为 "system" 时，容器的 HTTP/HTTPS 全部经宿主的系统代理转发；代理对国内源也很慢
（实测 70 KB/s，直连 12 MB/s）。宿主上的 `curl` 不走系统代理，所以宿主看不出问题。

处理：Docker Desktop → Settings → Resources → Proxies 改为手动，代理地址照旧，
在 "Bypass proxy settings for these hosts" 里加上软件源和包仓库，例如：

```
mirrors.tuna.tsinghua.edu.cn,mirrors.aliyun.com,ports.ubuntu.com,archive.ubuntu.com,security.ubuntu.com,
pypi.org,files.pythonhosted.org,repo.anaconda.com,conda.anaconda.org
```

GitHub、Docker Hub 等仍经代理。验证：在容器里下载一个大文件看速度。

## 3. apt 不认 `no_proxy`

症状：设了 `no_proxy`，apt 仍然经代理下载。

原因：apt 只读 `http_proxy`，不读 `no_proxy`。

处理：按第 2 条在 Docker 层面绕过即可；只能用构建参数时，设 `DYNBENCH_BUILD_PROXY` 和包含 Ubuntu 源的
`DYNBENCH_BUILD_NO_PROXY`，DynBench 会在镜像里写 apt 配置让 apt 直连。

## 可选：Ubuntu 镜像源

`DYNBENCH_APT_MIRROR`（如 `http://mirrors.tuna.tsinghua.edu.cn`）让构建从镜像源取包。官方配方本来就不锁 apt 包版本，
换源不影响对齐承诺；用了哪个源写在构建记录里。基础镜像里还没有 CA 证书，所以用 `http://`（apt 照样校验包签名）。

各镜像源在不同网络下差别很大（实测阿里云 35 KB/s、清华 11 MB/s），先测再选。

## 4. Docker 磁盘满了

症状：apt 报 `At least one invalid signature was encountered` / `is not signed`，或者某个镜像层莫名失败，
而同一个源在别处正常。

原因：Docker 的虚拟磁盘满了，apt 写不了临时文件，gpgv 的失败被报成签名错误。构建缓存增长很快
（一晚上失败和重试的构建累积了 38 GB）。

处理：`docker builder prune -af` 清构建缓存；需要的话在 Docker Desktop → Resources 调大磁盘。
`dynbench image internalize` 现在会先检查剩余空间，不够时直接说明。

## 5. amd64 镜像报 `exec format error`

症状：在 Apple Silicon 上跑 x86_64 镜像（如官方 SWE-bench 镜像）报 `exec format error`。

原因：Docker 虚拟机里没有注册 amd64 模拟器（`/proc/sys/fs/binfmt_misc` 为空）。强制结束 Docker 进程后重启时出现过。

处理：从菜单正常退出 Docker Desktop 再启动，确认 Settings → General 里 "Use Rosetta for x86/amd64 emulation" 已开启。
验证：`docker run --rm --platform linux/amd64 alpine uname -m` 输出 `x86_64`。另外，按 digest 拉取的镜像没有标签，
`docker image prune` 会把它们当成悬空镜像删掉；DynBench 现在拉取后会给官方镜像打本地标签。
