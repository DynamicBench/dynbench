# 按需数据下载与缓存管理（`data/benchmarks/`）

除本说明文件外，`data/benchmarks/` 目录完全处于 `.gitignore` 忽略范围内，用于在评测或预检时**按需下载、物化并校验**选定基准的数据集与哈希锁定资产。

## 1. 控制面与数据面边界

DynBench 严格分离轻量的代码控制面与庞大的原始评测数据面，避免 Git 仓库膨胀并确保严格遵守各上游基准的数据许可协议：

| 平面 | 托管位置 | 存放内容 |
| --- | --- | --- |
| **控制面（Control Plane）** | GitHub 仓库（`configs/benchmarks/entries/`、`benchmarks/<id>/`、`environments/`） | 基准配置条目、声明式组合规则、上游直连 `fetch.py` / `data_recipe`、本地 4 层镜像配方与不可变 SHA-256 哈希清单 |
| **数据面（Data Plane）** | 各上游官方源（直连拉取，不二次搬运） + Hugging Face 原生产物（`DynamicBench/sota-fail`） | 上游原始题面与大体积资产直连官方源按固定 commit 拉取；HF 仅维护 DynBench 原生的动态 SOTA-Fail / Evolving Parquet 状态表与自研优化集 |
| **本地缓存（Local Cache）** | `data/benchmarks/`（默认，可通过 `DYNBENCH_DATA_DIR` 重定向） | 按内容哈希去重存储的远端文件与本地物化的 `tasks.jsonl` |

## 2. `data_recipe` 拉取配方类型

`DataRecipe`（定义于 `src/dynbench/core/layer_contracts.py`）支持三类标准按需拉取驱动（`provider`）：

| `provider` | 适用场景 | 工作机制 |
| --- | --- | --- |
| `hf-dataset` | 官方 Hugging Face 托管数据集或 DynBench 原生数据集（如 `DynamicBench/sota-fail`） | 锁定不可变数据集 commit `revision` 与 `split`，按需流式下载并生成或校验本地任务文件 |
| `asset` | 单个或多个远端文件（`hf://`、`https://`、`git+https://` 或压缩包成员） | 按内容 SHA-256 存入 `data/benchmarks/_assets/<sha256>`，支持 HTTP Range 精准抽取与多基准共享复用 |
| `script` | 需要执行官方格式归一化或特定抽样规则的上游数据集（如 `bbeh-upstream`、`arc-agi-2-upstream`） | 调用 `benchmarks/<id>/fetch.py`，按固定 commit 直连官方上游物化到 `data/benchmarks/<id>/tasks.jsonl` 并强制校验 `sha256` |

## 3. 许可策略（`license_policy`）

每个基准的 `data_recipe` 与 `source.json` 必须显式声明许可分类，并在校验门禁中强制执行：

| 许可策略 | 适用范围 | 分发与入库规则 |
| --- | --- | --- |
| `permissive` | MIT、Apache-2.0、BSD、CC-BY-4.0、CDLA-Permissive 等宽松许可 | 允许在 Hugging Face 镜像标准切片，也支持直接从上游按需拉取 |
| `copyleft` | GPL / AGPL / CC-BY-SA 等传染性许可 | 按原许可条款保留署名与同协议声明，隔离在按需数据面中按哈希拉取 |
| `pointer_only` | 非商用（`CC-BY-NC-*`）、禁止衍生或未声明许可（`none-declared`）的上游基准 | GitHub 仓库与公开快照**严禁**存放原始题面与长文本答案，仅保存任务 ID、上游指针与 SHA-256 校验和，运行时在用户本地按需水合 |
| `gated` | 需要上游授权或同意协议的受限数据集 | 运行时使用用户本地 `.env` 凭据直连上游拉取，公开镜像不转存原始文件 |

## 4. 常用命令

```bash
# 查看所有或指定基准的本地缓存状态与按需配方覆盖情况
dynbench data status
dynbench data status --select all

# 仅下载并校验所选基准的数据与资产（支持 benchmark ID 或标签）
dynbench data pull --select bbeh-upstream arc-agi-2-upstream

# 清理指定基准的本地缓存（绝不会修改任何 Git 跟踪文件）
dynbench data clean --select bbeh-upstream
```

## 5. 目录结构与环境变量

本地缓存目录结构：

- `data/benchmarks/_assets/<sha256>`：按内容寻址的共享远端文件，跨基准复用且免重复下载；
- `data/benchmarks/<benchmark_id>/raw/`：上游压缩包或快照原始下载缓存；
- `data/benchmarks/<benchmark_id>/tasks.jsonl`：未入库基准在本地按需物化生成的标准任务文件。

相关环境变量（写在 `.env` 或 shell 环境中）：

- `DYNBENCH_DATA_DIR`：覆盖默认 `data/benchmarks/` 路径，便于将大体积媒体数据集存放到独立磁盘卷；
- `DYNBENCH_DATA_PROXY`：仅用于数据集拉取（Hugging Face / GitHub / HTTPS）的代理地址，不影响模型 API 通道；
- `HF_TOKEN`：访问受限 Hugging Face 数据集时使用，且仅作为非重定向请求头发送至 `huggingface.co`。
