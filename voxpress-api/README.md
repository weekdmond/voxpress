# VoxPress API

FastAPI + SQLAlchemy async + Postgres 16。当前真实链路已经切到：

- Douyin / F2 抓取视频元信息和媒体
- DashScope `qwen3-asr-flash-filetrans` 做转写
- DashScope Qwen 做纠错、整理和背景注
- OSS 做音频/视频归档

## 启动与账号

```bash
uv sync
uv run alembic upgrade head
# 仅本地 HTTP 开发：在 .env.local 设置 VOXPRESS_AUTH_COOKIE_SECURE=false
# 从终端静默读取初始密码，不要将密码写入命令参数或 shell 历史。
read -rs 'initial_password?Initial password: '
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

环境变量见 `.env.example`，完整迁移、重置密码、回滚及审计说明见 `../docs/accounts-operations.md`。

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

```bash
uv run pytest -q
uv run pytest -m live tests/test_background_notes_live.py -v
```

## 架构文档

- [ARCHITECTURE.md](/Users/auston/cowork/dy_docs/voxpress-api/ARCHITECTURE.md)
- [ARCHITECTURE-DIAGRAMS.md](/Users/auston/cowork/dy_docs/voxpress-api/ARCHITECTURE-DIAGRAMS.md)
