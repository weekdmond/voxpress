# SpeechFolio API（`voxpress-api`）

FastAPI + SQLAlchemy async + Postgres 16。当前真实链路已经切到：

- Douyin / F2 抓取视频元信息和媒体
- DashScope `qwen3-asr-flash-filetrans` 做转写
- DashScope Qwen 做纠错、整理和背景注
- OSS 做音频/视频归档

## 启动与账号

在 `voxpress-api/` 中运行。首次使用先按[本地启动说明](../README.md)配置专用开发库和媒体目录。

```bash
uv sync
uv run alembic upgrade head
# 仅本地 HTTP 开发：在 .env.local 设置 VOXPRESS_AUTH_COOKIE_SECURE=false
# 从终端静默读取初始密码，不要将密码写入命令参数或 shell 历史。
printf 'Initial password: '
read -rs initial_password
printf '\n'
printf '%s' "$initial_password" | uv run python -m voxpress.accounts bootstrap --username owner --password-stdin
unset initial_password

# 终端 1
uv run uvicorn voxpress.main:app --host 127.0.0.1 --port 8787 --no-proxy-headers --workers 1
# 终端 2
uv run python -m voxpress.worker
```

`bootstrap` 只运行一次：创建管理员并将原有业务表及本地文件归入该账号。首次登录必须修改密码。其他账号通过「我的账号」页面创建，从空白工作区开始；每人单独配置 DashScope、OSS、抖音和 YouTube Cookie。环境变量里的旧服务凭证只在初始管理员迁移时复制，不再对其他账号兜底。

除了登录、会话检查和最小健康检查，所有 API、SSE、媒体及导出均要求登录。API 客户端先调用 `POST /api/auth/login`，保存响应 Cookie 和 `csrf_token`。不要在脚本或文档中保存真实密码。

除登录外，`POST`、`PATCH`、`PUT`、`DELETE` 请求必须携带会话 Cookie、匹配的 `X-CSRF-Token` 和一个列入 `VOXPRESS_CORS_ORIGINS` 的 `Origin`。脚本客户端需显式设置来源。登录可省略 `Origin`，提供时同样校验。来源校验失败返回 `403 origin_rejected`。

环境变量见 `.env.example`，完整迁移、重置密码、回滚及审计说明见[账号运维](../docs/accounts-operations.md)。

<a id="source-pack"></a>

## 原稿包与外部精修

1. 登录后通过 `POST /api/articles/share/claude` 创建原稿包。创建者在自己的工作区使用 `GET /api/articles/share/s/{share_id}` 下载 Markdown。分享 ID 只标识文件，不授予访问权限。
2. 先核对客户授权和文件内容。若允许使用 Claude 等外部工具，只提交获准的材料，请对方返回候选稿。不要向外部工具发送会话 Cookie、CSRF 令牌、内部路径或凭证。若只需文件交付，核稿后保存文档即可。
3. 确需更新文章时，先保留原稿并检查文章是否已被他人修改。由创建原稿包的工作区使用已认证客户端调用 `POST /api/articles/share/s/{share_id}/writeback`，携带上述三项认证信息。按[请求模型](voxpress/schemas.py)传入 `articles` 列表，每项至少有包内文章的 `id` 和 `content_md`。
4. 对照 `updated_ids` 和 `missing_ids` 逐条核实。该[接口](voxpress/routers/articles.py)直接更新文章，没有章节版本保护。不要把 HTTP 200 当作整批成功，也不要在未复核时覆盖当前稿。

## 验证

```bash
curl localhost:8787/api/health       # 仅返回 {ok, db}
curl -i localhost:8787/api/creators  # 未登录必须为 401
```

## 结构

```text
voxpress/
├── main.py
├── config.py
├── db.py
├── models.py
├── schemas.py
├── task_store.py
├── worker.py
├── creator_sync.py
├── creator_refresh.py
├── media_store.py
├── system_job_store.py
├── jobs/
│   └── rebackfill_background_notes.py
├── routers/
│   ├── articles.py
│   ├── creators.py
│   ├── health.py
│   ├── settings.py
│   ├── system_jobs.py
│   ├── tasks.py
│   └── videos.py
└── pipeline/
    ├── corrector.py
    ├── dashscope.py
    ├── douyin_scraper.py
    ├── douyin_video.py
    ├── protocols.py
    ├── runner.py
    └── stub.py
```

## 回刷背景注

```bash
uv run python -m voxpress.jobs.rebackfill_background_notes --username owner \
  --since 2026-04-01 \
  --dry-run \
  --out /tmp/background_notes_diff.csv
```

实际写回时加上 `--apply` 和 `--backup`。

## 测试

日常测试显式排除真实模型调用。未启用一次性数据库时，隔离与迁移用例会跳过，详见[测试库说明](../docs/accounts-operations.md)。

```bash
uv run pytest -q -rs -m 'not live'
uv run ruff check .
```

以下用例可能调用外部服务并计费，仅在已获准且具备测试配置时单独执行。

```bash
uv run pytest -m live tests/test_background_notes_live.py -v
```

## 架构文档

- [ARCHITECTURE.md](ARCHITECTURE.md)
- [ARCHITECTURE-DIAGRAMS.md](ARCHITECTURE-DIAGRAMS.md)
