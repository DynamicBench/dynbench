# DynBench 文档目录

所有文档按角色与层级组织；面向外部用户与贡献者的现行规范均同步至 [在线文档站](https://dynbench-site.vercel.app/start/vision/)（配套 10 套交互流程图）。

## 一 · 入门与快速上手

- [README](../README.md)：项目概览、30 秒零费用上手与核心命令
- [QUICKSTART](../QUICKSTART.md)：本地完整演练（隔离密钥、按需拉取、容器自检与文档预览）
- [AGENTS.md](../AGENTS.md)：面向 AI Coding Agent 的非交互 CLI 与 MCP 指南
- [CONTRIBUTING.md](../CONTRIBUTING.md) · [SECURITY.md](../SECURITY.md)：贡献规范与安全边界

## 二 · 评测框架与六层架构

- [六层注入接口与扩展规范](arch/interfaces.md)：数据、模型、Harness、容器、环境、评分器的统一契约
- **数据与任务层**
  - [声明式组合题型与资产注入](arch/composable_tasks.md)
  - [按需数据下载与缓存管理](../data/benchmarks/README.md)
- **执行与 Harness 层**
  - [Harness 注入协议与评测方法](arch/harnesses.md)（已合并容器协议、外部 Bundle 热插拔、Stdio/MCP、ATIF 轨迹与统计检验）
  - [算子优化评测与 GPU 沙箱](arch/kernel_optimization.md)
- **跨平台环境与隔离**
  - [统一桌面平台](platform/desktop_platform.md)
  - [跨平台验收边界](platform/cross_platform_benchmarks.md)
  - [轻量环境档位与等价门禁](arch/lite_environments.md)
  - [受限网络与隔离构建](platform/network.md)
- **数据边界与控制台**
  - [站点数据契约与公私配置边界](arch/site_data_contract.md)
  - [本地控制台](arch/console.md)

## 三 · 标准操作流程（SOP）

- **基准接入与维护**
  - [全链路自维护 SOP](arch/lifecycle_sop.md)（10 阶段演进闭环）
  - [基准接入 SOP](arch/onboarding_sop.md)（人类与 Agent 共用流程）
  - [接入新 Benchmark 开发参考](arch/adding_benchmarks.md)
  - [自动发现与 Intake 流水线](arch/intake.md)
- **验收与 SOTA-Fail**
  - [三阶段验收 SOP](arch/verification_sop.md)（V1 静态契约 → V2 无模型对照 → V3 实测与对齐）
  - [SOTA-Fail 分层构建与帕累托筛题 SOP](arch/sota_fail_sop.md)

## 四 · 状态、报告与归档

- [已验证功能状态](roadmap/implementation_status.md) · [更新日志](../CHANGELOG.md)
- [T0 探针实测报告](reports/t0_probe_verification.md) · [公开基准调研参考](roadmap/benchmark_survey.md)
- `docs/archive/`：历史规划草案、单题调研笔记与已合并旧版文档归档（不纳入公开文档站主导航）
