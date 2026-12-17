# SpeechFolio Frontend (`voxpress`)

SpeechFolio Web 工作台支持账号登录、抖音和 YouTube 链接导入、任务实时监控、原稿对照和原稿包下载。首页及博主列表可[导入本地 TXT、SRT、VTT](../docs/upgrades/2026-12-17-local-text-imports.md)，预检、入队与原件下载需要连接后端。Folios 章节编辑仍在[设计阶段](../docs/upgrades/2026-12-15-source-backed-folios.md)。

## 技术栈

React 18 · TypeScript 5 · Vite 5 · React Router v6 · TanStack Query v5 · CSS Modules · `sonner`

## 快速开始

在 `voxpress/` 下运行。只看界面时，[本地模拟](src/mocks/install.ts)拦截 fetch，任务进度使用模拟事件。真实会话、租户隔离和 SSE 需要连接后端验证。

```bash
npm install
VITE_USE_MOCK=true npm run dev -- --host 127.0.0.1

# 在另一终端检查
npm run typecheck   # TypeScript 严格类型检查
npm run build       # 类型检查并构建生产静态包至 dist/
```

## 环境变量

连接本地后端时，在 `.env` 中同时设置 API 与 SSE，重启开发服务器并访问 `http://127.0.0.1:5173/`。

```dotenv
VITE_API_BASE=http://127.0.0.1:8787
VITE_SSE_BASE=http://127.0.0.1:8787
VITE_USE_MOCK=false
VITE_ENABLE_TWEAKS=false
```

```bash
npm run dev -- --host 127.0.0.1
```

若登录正常但任务不更新，检查 [SSE 地址](src/lib/sse.ts)是否与 API 使用相同主机，以及 `/api/tasks/stream` 是否带有当前会话。后端允许来源应包含页面的协议、主机和端口。生产构建读取 `.env.production`，修改 `VITE_*` 后需重新运行 `npm run build`。

## 外部精修

登录用户可以下载 Markdown 原稿包。仅在作者授权后，向外部编辑工具提供获准的内容并索取候选稿。当前[对话框](src/components/ClaudeShare/ClaudeShareDialog.tsx)生成的提示词还要求外部直接下载、回写，单凭链接无法完成这些操作。请略去这两条指令，保留本地审校结果。当前界面尚无候选稿导入和版本比较流程。确需更新文章时，按[后端回写说明](../voxpress-api/README.md#source-pack)由已登录的工作区客户端执行。

## 页面与目录结构

```text
src/
├── main.tsx / router.tsx          应用入口、认证会话包裹与 React Router v6 路由表
├── layouts/AppShell.tsx           响应式侧边栏导航 + 主内容壳层（支持桌面与移动端适配）
├── pages/
│   ├── Home.tsx                   首页：抖音/YouTube 链接智能解析进度面板、运行中任务与近期文章
│   ├── Library.tsx                来源/博主库：多平台筛选、受众与文章统计
│   ├── Import.tsx                 来源详情与视频库：多维筛选、跨页批量选择建任务、后台补齐、暂停/恢复同步
│   ├── Articles.tsx               文章资产库：创作者/受控主题/标签 Facet 筛选、跨页批处理、成本指标
│   ├── Article.tsx                双栏阅读器：整理稿 + 背景注 + 命名实体 vs 逐字稿分段/纠错高亮对照
│   ├── Tasks.tsx                  任务中心：内容任务链（SSE 实时更新、阶段耗时与费用、断点重跑）+ 系统定时任务
│   ├── Settings.tsx               配置中心：DashScope 密钥与模型并发、Prompt 模板、抖音/YouTube Cookie 与代理探测
│   └── Account.tsx                我的账号：密码修改、管理员开户/停用、当前工作区操作审计记录
├── components/
│   ├── ClaudeShare/               生成原稿包、精修提示词和需鉴权的操作地址
│   ├── Reader/                    阅读器、来源信息卡、背景注与原稿对照抽屉
│   ├── Task/                      五阶段任务链条、进度卡片与任务详情抽屉
│   ├── Sidebar/ ArtCard/ ArtRow/ Stepper/ TweaksPanel/
│   └── primitives/                基础 UI 原语组件
├── features/
│   ├── auth/                      登录拦截、首次强制改密、跨标签页会话切换清理
│   └── tasks/                     SSE 状态订阅与运行中任务 Hook
├── lib/                           fetch + X-CSRF-Token 封装、SSE 客户端、格式化工具
├── hooks/                         跨页选择（useCrossPageSelection）、本地持久化状态
├── styles/                        设计 Token（tokens.css）、全局重置与排版变量
└── mocks/                         fetch 模拟处理器与演示数据
```
