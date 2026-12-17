# SpeechFolio (`VoxPress`)

> **把创作者讲过的内容，整理成能核对原话、可继续编辑的讲义、专栏与书稿。**
>
> Turn past talks into editable lessons, columns and book chapters you can check against the original recordings or transcripts.

对外品牌为 **SpeechFolio**（`app.speechfolio.com`），代码包与内部工程沿用代号 `voxpress`。系统按账号隔离 PostgreSQL Schema，支持抖音与 YouTube 链接导入、阿里云百炼（DashScope）转写纠错与长文整理、中文隐语背景注和受控主题分类。可下载原稿包用于授权精修，回写需由[已登录的客户端](voxpress-api/README.md#source-pack)完成。

**当前进度** · 文章库已具备批量加工能力，成书已有离线实验。[90 天规划](docs/PROJECT_PLAN.md)先验证[付费样章](PRODUCT_STRATEGY.md#pilot)，[本地 TXT、SRT、VTT 导入](docs/upgrades/2026-12-17-local-text-imports.md)已在本地验证，Folios 章节工作台仍处于[设计阶段](docs/upgrades/2026-12-15-source-backed-folios.md)。可查看[模拟样章与三份原始材料](docs/examples/quotation/README.md)，演练如何核对同一案例在不同课程中补充的条件。

## Monorepo 目录结构

```text
.
├── voxpress/              React 18 + TypeScript + Vite 前端工作台（含本地文件导入）
├── voxpress-api/          FastAPI + SQLAlchemy Async + PostgreSQL 16 + 5 阶段异步 Worker
├── voxpress-prompt-lab/   独立 Prompt 调优与 Eval 工作台（single_pass vs multi_pass 对照）
├── docs/                  统一文档中心（项目规划、市场调研、升级记录、历史归档）
├── scripts/               自动化部署脚本与 systemd 单元（voxpress-auto-deploy）
├── tools/                 成书编排与质量审计离线脚本（书稿分部、保留率审计、DB 回写）
├── exports/               离线成书与 Claude 审校导出样例
├── PRODUCT_STRATEGY.md    SpeechFolio 产品战略与付费试点
├── SPEECHFOLIO_BRAND.md   品牌识别、命名规范与文案手册
├── DEPLOYMENT.md          云端生产部署拓扑与建站指南
└── RUNBOOK.md             生产环境日常运维、故障排查与变更台账
```

## 核心技术栈

- **前端（`voxpress/`）**：React 18 · TypeScript 5 · Vite 5 · React Router v6 · TanStack Query v5 · CSS Modules · 本地 fetch 模拟
- **后端（`voxpress-api/`）**：Python 3.12 (`uv`) · FastAPI · SQLAlchemy 2.0 Async · `asyncpg` · Alembic · `sse-starlette` · Argon2 (`pwdlib`)
- **存储与隔离**：PostgreSQL 16（`public` 控制面 + `tenant_<uuid_hex>` 独立工作区 Schema，`pg_trgm` 三元组索引）· 阿里云 OSS（租户前缀隔离新归档）
- **AI 管线**：阿里云百炼 DashScope —— `qwen3-asr-flash-filetrans`（异步文件转写）· `qwen-turbo`（分块纠错与比例校验）· `qwen3.6-plus`（防过度压缩长文整理、背景注、受控主题与 7 类实体分类）
- **多源采集**：抖音（`f2` 签名 Web API + 媒体抽取）· YouTube（RSS / oEmbed 基础层 + `yt-dlp` 字幕优先与音频回退增强层）

## 本地快速启动

以下步骤均从仓库根目录开始，每个服务使用独立终端。只看界面可直接用[前端模拟模式](voxpress/README.md)。连接真实后端需要 PostgreSQL 16、可启用 `pg_trgm` 的开发数据库、`uv` 和 Node.js。

### 1. 后端与初始管理员工作区

新建本地工作区时，先创建空开发库。在 `voxpress-api/.env.local` 中设置自己的 `VOXPRESS_DB_URL` 和独立的媒体目录。已有环境请保留原配置，按[账号运维说明](docs/accounts-operations.md)处理存量迁移。

```bash
cd voxpress-api
test -f .env.local || cp .env.example .env.local
```

核对数据库与媒体目录。仅在本地 HTTP 开发时设置 `VOXPRESS_AUTH_COOKIE_SECURE=false`。保存配置后，在同一终端初始化并启动 API。

```bash
uv sync
uv run alembic upgrade head

# 仅首次初始化，密码至少 12 个字符
printf 'Initial password: '
read -rs initial_password
printf '\n'
printf '%s' "$initial_password" | uv run python -m voxpress.accounts bootstrap --username owner --password-stdin
unset initial_password

uv run uvicorn voxpress.main:app --host 127.0.0.1 --port 8787 --no-proxy-headers --workers 1
```

在第二个终端从仓库根目录启动 Worker。

```bash
cd voxpress-api
uv run python -m voxpress.worker
```

`VOXPRESS_PIPELINE=stub` 使用部分模拟处理器，仍需数据库，不能保证所有入口离线运行。`real` 模式按需使用平台、DashScope 和 OSS。新账号在 `/settings` 单独配置所需凭证。

### 2. 前端工作台

```bash
cd voxpress
npm install
VITE_USE_MOCK=false VITE_API_BASE=http://127.0.0.1:8787 \
  VITE_SSE_BASE=http://127.0.0.1:8787 npm run dev -- --host 127.0.0.1
```

浏览器访问 `http://127.0.0.1:5173/` 登录并修改初始密码。页面、API 和 SSE 统一使用 `127.0.0.1`，避免混用 `localhost` 导致实时任务连接收不到会话 Cookie。后端 `VOXPRESS_CORS_ORIGINS` 需包含页面的完整来源。

### 3. Prompt 评测台（可选）

```bash
cd voxpress-prompt-lab
uv sync
test -f .env || cp .env.example .env
test -f cases/case_001.json || cp cases/_template.json cases/case_001.json
# 配置独立的模型凭证，填写已获准用于评测的脱敏素材后再执行，可能产生费用
uv run pl run --version v0_single --cases cases/case_001.json
```

## 文档导航

- **战略、调研与整体规划**：[PRODUCT_STRATEGY.md](PRODUCT_STRATEGY.md) · [docs/MARKET_RESEARCH.md](docs/MARKET_RESEARCH.md) · [docs/PROJECT_PLAN.md](docs/PROJECT_PLAN.md) · [SPEECHFOLIO_BRAND.md](SPEECHFOLIO_BRAND.md)
- **文档总索引与升级记录**：[docs/README.md](docs/README.md) · [docs/UPGRADES.md](docs/UPGRADES.md)
- **后端架构与账号运维**：[voxpress-api/README.md](voxpress-api/README.md) · [voxpress-api/ARCHITECTURE.md](voxpress-api/ARCHITECTURE.md) · [docs/accounts-operations.md](docs/accounts-operations.md)
- **生产部署与运维手册**：[DEPLOYMENT.md](DEPLOYMENT.md) · [RUNBOOK.md](RUNBOOK.md)
