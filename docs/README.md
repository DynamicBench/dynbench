# DynBench 文档目录

所有公开技术文档均按使用阶段与架构职责精简整理，并自动同步至 [DynBench 在线文档站](https://dynamicbench.github.io/dynbench/start/vision/)。

## 一 · 入门上手

- [项目总览与命令速查](../README.md)：项目定位、30 秒零费用验证与核心命令
- [快速开始](../QUICKSTART.md)：安装、凭据隔离、按需拉取数据、统一评测与 SOTA-Fail 筛选
- [本地控制台](arch/console.md)：`dynbench console` 实时看板与只读 JSON API
- [更新日志](../CHANGELOG.md)：公开版本变更记录

## 二 · 架构与扩展

- [六层注入接口与扩展规范](arch/interfaces.md)：数据、模型、Harness、容器底座、任务环境与评分器的统一契约、`ContainerPool` 与 Python API
- [声明式组合题型与资产注入](arch/composable_tasks.md)：使用 `composed` 声明式配置覆盖多模态、多轮工具、MCP、Sidecar 与 Harbor 任务
- [按需数据下载与缓存管理](../data/benchmarks/README.md)：GitHub 控制面与 Hugging Face 数据面边界、`data_recipe` 配方与许可策略
- [Harness 注入协议与评测方法](arch/harnesses.md)：容器注入 `v1`（多协议映射）、Stdio `v2`、主流 Coding Agent 适配器、技能同步与统计评测方法
- [轻量环境档位与等价门禁](arch/lite_environments.md)：官方基线与轻量替代档位的 Manifest + Oracle + No-op 三重等价对齐规范
- [站点数据契约与公私配置边界](arch/site_data_contract.md)：静态与实时同构 JSON Feed、缓存策略及防泄漏门禁

## 三 · 评测与榜单

- [SOTA-Fail 与 Evolving 构建 SOP](arch/sota_fail_sop.md)：阶梯筛题漏斗、冻结多 SOTA 面板、假阴性审计、分片动态状态机与社区分级验证
- [协同开发者筛选管线与任务分工指南](arch/collaborator_screening_handoff.md)：Cascade Dual-Gate 管线构造、5 分钟初始化、0%-FN 核查清单与零冲突并行分工包（Pack A–D）
- [三阶段验收 SOP](arch/verification_sop.md)：静态契约与对照门禁、独立评审审查与锚点模型对齐核验

## 四 · 平台与贡献

- [基准接入 SOP](arch/onboarding_sop.md)：新增基准（自动 Intake / 声明式组合 / 自定义题型 / 上游重锁）的标准流程与合并门禁
- [统一桌面平台](platform/desktop_platform.md)：Linux / Windows / macOS / Android 三层只读镜像与临时 Overlay 虚拟化平台
- [受限网络与隔离构建](platform/network.md)：离线评测隔离、镜像构建代理配置与常见故障排查
- [AGENTS.md](../AGENTS.md)：面向 AI Coding Agent 的非交互 JSON CLI、MCP 服务与安全操作边界
- [贡献指南](../CONTRIBUTING.md) · [安全策略](../SECURITY.md)
