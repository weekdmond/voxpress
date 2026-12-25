# 独立账号运维

## 访问与数据归属

业务 API、原件下载、普通导出和实时事件要求登录。旧版原稿包仅限创建者读取。新版「发给 AI」默认复制阅读请求和当前文稿，只有主动生成的[限时只读链接](upgrades/2026-12-24-ai-reading.md)允许持有独立阅读凭证的人在无登录 Cookie 时读取所选内容。管理员可以创建、启停账号；业务数据仍限定在自己的工作区内。没有公开注册入口。

PostgreSQL 的 `public` 只放账号、会话、限时阅读授权、登录限流和操作审计；`tenant_<账号 UUID 去掉连字符>` 保存每个账号的全部业务表。业务会话每个事务使用 `SET LOCAL search_path`，不回退到 `public`。同一博主、视频可以由不同账号分别导入。后台任务和定时刷新使用对应账号的配置，服务器并发上限由所有账号共用。

本地音视频和分享包位于原媒体根目录下的 `tenants/<UUID>/audio`、`video`、`shares`。同级 `reading` 目录仅保存文章 ID 和内容指纹，过期清单在该工作区下次生成链接时清理。新 OSS 对象带 `tenants/<UUID>/` 前缀。原账号已有 OSS 对象保持原键，由原账号数据库记录引用。新账号不会继承旧 API Key、OSS 凭证或平台 Cookie。

[本地导入](upgrades/2026-12-17-local-text-imports.md)的 TXT、SRT、VTT 原件、定位与授权记录保存在租户数据库中。数据库备份也包含客户原件。删除文章和清理媒体缓存均保留这些原件。首版尚无原件过期清理或自助撤回，接收客户文件前须确认保留期限与撤回流程。

只读凭证最长有效 1 小时，创建会话失效时一并失效。阅读请求不会延长账号会话。持有者可以复制文稿，撤销链接无法收回已复制的内容。同一标签页内重新打开同一组文章的分享窗口可以撤销链接。刷新后如果要立即撤销该会话的全部链接，可退出登录。

## 工作区搜索隐私与旧索引清理

应用域名下的工作区共用静态入口。即使会话接口拒绝匿名访问，前端路由仍可返回 HTTP 200。入口 HTML 在脚本执行前声明 `noindex` 和 `nosnippet`，文章 API 通过 `X-Robots-Tag` 声明同样的限制。访问控制继续由登录和单独的阅读凭证负责。保留可抓取的登录入口，让搜索引擎能[看到防收录指令](https://developers.google.com/search/docs/crawling-indexing/block-indexing?hl=zh-cn)。

1. 发布后检查 `/robots.txt` 返回纯文本，`/articles`、带分页的列表和单篇网址的原始 HTML 都有防收录标记。无痕访问只显示登录页。未登录请求文章列表、单篇和 Markdown 导出应返回 401。用测试文稿验证主动签发的链接可以匿名读取、撤销后返回 404。
2. 由有权限的站点管理员在 [Google Search Console](https://support.google.com/webmasters/answer/9689846?hl=zh-Hans) 使用“暂时移除网址”。精确移除 `https://app.speechfolio.com/articles` 和已收录的带参数列表网址，详情使用前缀 `https://app.speechfolio.com/articles/`。尾部斜杠用于限定目录，不能覆盖列表本身。按 [Bing Webmaster Tools 指引](https://www.bing.com/webmasters/help/block-urls-264e560b) 分别处理 Bing 中存在的旧结果。
3. 只提交工作区页面网址。不要提交正文、分享凭证或整个域名，不要撤销正常分享。临时移除后检查受理状态，待重新抓取后再核对索引和摘要。记录检查时间与结果，实际单篇网址仅存放在受限的本地清单中。

## 首次迁移

1. 先停止自动部署定时器及 API/worker，备份整个数据库、本地媒体和当前部署。用 `pg_restore --file=/dev/null` 检查数据库备份可读。
2. 安装新后端依赖，运行 `alembic upgrade head`，给旧数据增加可为空的导入归属字段。
3. 通过 stdin 向 `python -m voxpress.accounts bootstrap --username auston --display-name Auston --password-stdin` 提供至少 12 位的初始密码。CLI 创建控制表、管理员，事务内移动原业务表和版本表；随后迁移本地媒体。原记录的历史操作者仍标记为未知。
4. 发布新前端。API 使用 `--no-proxy-headers` 启动，保留真实传输对端；转发地址单独存储，不当作已验证身份。生产保持 `VOXPRESS_AUTH_COOKIE_SECURE=true`，CORS 仅允许实际前端域名。
5. 验证未登录业务接口 401、健康检查 200、初始账号要求改密；核对迁移前后的记录数和内容校验值。确认后恢复 worker 和自动部署。

密码使用 Argon2；数据库仅存会话令牌的 SHA-256。Cookie 为 Secure、HttpOnly、SameSite=Lax，最长 12 小时、闲置 60 分钟失效。修改密码或停用账号会撤销原会话。首次登录必须改密。

## 常规操作

- 创建用户：管理员登录「我的账号」页面，填写账号、显示名称和初始密码，私下告知本人。
- 忘记密码：服务器进入后端目录，通过 stdin 运行 `.venv/bin/python -m voxpress.accounts reset-password --username <账号> --password-stdin`。这会撤销该账号所有会话并要求下次登录改密。
- 数据迁移：`.venv/bin/alembic upgrade head` 自动遍历全部账号，包括停用账号。仅支持连接数据库执行迁移，不使用离线 SQL 脚本生成模式。
- 批处理：历史回刷/重分类 CLI 必须传 `--username <账号>`。没有账号上下文的业务 SQLAlchemy 会话会拒绝执行。
- 备份：备份整个数据库，不能只备份 `public`。同时保留媒体目录；OSS 对象不包含在 PostgreSQL 备份中。
- 回滚：停止服务，恢复迁移前的完整数据库、媒体目录和旧代码；先在入口限制访问，不能直接把无登录保护的旧版本重新暴露公网。迁移后的新用户数据需先另行备份。

## 操作审计与历史证据

`public.audit_events` 记录写请求的账号、请求编号、路径、时间、结果、传输对端和转发地址。请求体、密码、Cookie、会话令牌与服务密钥不写入审计。普通账号只能读取自己的审计记录；运维可在数据库中调查匿名拒绝记录。记录保留 180 天。

新建博主记录保存 `imported_by_user_id`、`import_request_id`、`import_method`；视频任务的 `requested_by_user_id`、`origin_request_id` 将发起请求关联到后续后台导入。旧数据只确认归入原管理员的工作区，不据此推断原导入者。

2026-12-03 排查时，保留的 Nginx 日志（包括压缩轮转）、系统日志以及 api.log / worker.log 中没有 10 月 19 日对应的导入记录，无法确认来源 IP 或操作者。不能仅从账号名称、导入批次推断归属。当天使用的 App 地址已过时，访问前先看[主机核验记录](../RUNBOOK.md#app-verification)。

## 测试

在 `voxpress-api/` 运行。普通测试用 `uv run pytest -q -rs -m 'not live'` 显式排除外部模型。未设置 `VOXPRESS_TEST_DATABASE` 时，隔离和迁移集成测试会跳过。

集成测试会清理测试对象，只能使用名称含 `voxpress_auth_test_` 的一次性空库，禁止指向生产或开发业务数据库。以下示例假设本地 PostgreSQL 16 在默认端口，当前用户有建库和启用 `pg_trgm` 的权限。建库失败时不要复用已有库。

```bash
test_db="voxpress_auth_test_$(date +%Y%m%d%H%M%S)_$$"
createdb -h 127.0.0.1 -p 5432 -U "$(id -un)" "$test_db" && \
  VOXPRESS_TEST_DATABASE=1 \
  VOXPRESS_DB_URL="postgresql+asyncpg://$(id -un)@127.0.0.1:5432/$test_db" \
  uv run pytest -q -rs -m 'not live'
```

检查 `test_accounts_isolation.py` 与 `test_accounts_migration.py` 均执行且无跳过。记录测试结果后，按本地测试库管理流程清理本次创建的空库。
