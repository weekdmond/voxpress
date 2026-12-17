# SpeechFolio 文档中心

本目录汇总 SpeechFolio（代码代号 `VoxPress`）的产品规划、市场竞品调研、架构规范、运维说明、升级设计记录以及早期归档文档。

## 1. 战略、调研与项目规划（必读）

- [产品战略](../PRODUCT_STRATEGY.md) · 首轮客户、[样章规格与试验报价](../PRODUCT_STRATEGY.md#pilot)、文集与成书的分工和继续投入条件。
- [模拟交付样章](./examples/quotation/README.md) · 《如何给新客户报价》的目录、正文、来源附录、审校记录和三份虚构课程材料。可用于导入与核稿演练。
- [项目整体规划](./PROJECT_PLAN.md) · 90 天四阶段计划、[质量验收](./PROJECT_PLAN.md#quality)、[工程风险台账](./PROJECT_PLAN.md#backlog)与订单复盘。
- [市场与竞品调研](./MARKET_RESEARCH.md) · 直接成书竞品、相邻工具、人工替代方案、盲审方法和[订单成本测算](./MARKET_RESEARCH.md#order-cost)。
- [本地素材导入与 Folios 章节溯源提案](./upgrades/2026-12-15-source-backed-folios.md) · [文本导入](./upgrades/2026-12-17-local-text-imports.md)已在本地验证，章节修订、引用与交付仍待实施。
- [品牌与视觉文案规范](../SPEECHFOLIO_BRAND.md)：SpeechFolio 命名体系、文案库、模块术语与合规提示词。

## 2. 架构与子工程文档

- [仓库总览与本地开发启动](../README.md)
- [后端 API 与 Worker 说明](../voxpress-api/README.md)
- [后端架构详解](../voxpress-api/ARCHITECTURE.md) · [架构图集](../voxpress-api/ARCHITECTURE-DIAGRAMS.md)
- [前端工作台说明](../voxpress/README.md)
- [Prompt 调优与评测工作台](../voxpress-prompt-lab/README.md)

## 3. 运维、部署与多租户管理

- [生产环境部署指南](../DEPLOYMENT.md)：阿里云双机/单机拓扑、Nginx 反代（含 SSE 配置）、OSS 与成本测算。
- [生产日常运维手册](../RUNBOOK.md#app-verification) · 发布前先核验 App 主机身份及自动部署状态。旧地址仅供历史排查。
- [多租户独立账号运维手册](./accounts-operations.md)：管理员初始化、Schema 级数据隔离、密码重置、备份恢复与审计策略。

## 4. 升级设计记录（Upgrade Records）

所有涉及数据库 Schema、AI 管线策略、Prompt/Taxonomy、后台定时任务或核心交互的升级均记录在 [UPGRADES.md](./UPGRADES.md)：

- [2026-12-17 本地文本导入与原稿核对（本地验证）](./upgrades/2026-12-17-local-text-imports.md)
- [2026-12-17 任务 CSV 导出与写请求来源校验（本地验证）](./upgrades/2026-12-17-task-export-and-origin.md)
- [2026-12-15 本地素材导入与 Folios 章节溯源（提案）](./upgrades/2026-12-15-source-backed-folios.md)
- [2026-12-04 MonoCloud 官方客户端代理链路恢复](./upgrades/2026-12-04-monocloud-official-client.md)
- [2026-12-03 私有账号与 Schema 级工作区隔离](./upgrades/2026-12-03-private-accounts.md)
- [2026-05-06 YouTube 无官方 API 双层接入设计](./upgrades/2026-05-06-youtube-no-official-api.md)
- [2026-04-29 移动端响应式适配](./upgrades/2026-04-29-mobile-adaptation.md)
- [2026-04-28 受控主题 Taxonomy 升级](./upgrades/2026-04-28-tag-topic-taxonomy.md)
- [2026-04-28 标签与命名实体清洗](./upgrades/2026-04-28-tags-entities-cleanup.md)

## 5. 早期历史文档归档（`archive/2026-04/`）

以下文件为 2026 年 4 月单机原型期或早期迭代评审记录，仅供追溯历史上下文参考，**不代表当前线上架构**：

- [`voxpress-design-v0.4.md`](./archive/2026-04/voxpress-design-v0.4.md)：早期 macOS 本地 `mlx-whisper + Ollama` 设计稿（已由 DashScope + 多租户云端架构替代）。
- [`handoff/`](./archive/2026-04/handoff/)：早期 UI 1:1 视觉与静态原型交接包。
- [`REVIEW_v1.md`](./archive/2026-04/REVIEW_v1.md) · [`REVIEW_v2.md`](./archive/2026-04/REVIEW_v2.md)：2026-04 后端代码评审快照。
- [`PR_PLAN.md`](./archive/2026-04/PR_PLAN.md) · [`PR_PLAN_EXECUTABLE.md`](./archive/2026-04/PR_PLAN_EXECUTABLE.md) · [`NOTES_2026-04-28.md`](./archive/2026-04/NOTES_2026-04-28.md)：早期迭代拆解笔记。
