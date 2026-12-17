# 2026-12-17 · 任务 CSV 导出与写请求来源校验

> 提交 `dee8a7e` 已合入本地 `main`。本文补记修复决策和本地回归结果。尚未部署，无数据库迁移。

## 行为变化

- [任务列表与 CSV](../../voxpress-api/voxpress/routers/tasks.py)共用查询。原导出接口向筛选函数传入不支持的 `status`，导致请求报错。现按相同的状态、阶段、时间、模型、关键词和排序取数，排序键相同时按任务 ID 升序。列表分页，CSV 导出全部命中项。原任务失败且最新后续重跑成功时，原任务按成功展示，重跑记录独立保留。
- [认证中间件](../../voxpress-api/voxpress/auth_middleware.py)要求非登录写请求同时携带有效会话、唯一可信的 `Origin` 和匹配的 `X-CSRF-Token`。未登录访问受保护接口返回 401。已登录但来源缺失、为空、重复或未获允许时返回 `403 origin_rejected`。来源通过而令牌无效时返回 `403 csrf_rejected`。仅 `POST /api/auth/login` 可省略来源，提供时仍需通过检查。
- 脚本客户端需显式提供配置允许的来源。原稿包的下载和回写继续受账号隔离保护，见[精修流程](../../voxpress-api/README.md#source-pack)。

## 验证与发布

修复前已复现导出异常和缺失来源被放行。修复后按[账号运维说明](../accounts-operations.md)在独立 PostgreSQL 16 临时库运行 `uv run pytest -q -rs -m 'not live'`，152 项通过、0 跳过，排除 1 项真实模型测试。重点用例见[导出与隔离](../../voxpress-api/tests/test_accounts_isolation.py)和[来源校验](../../voxpress-api/tests/test_auth_middleware.py)。变动的 Python 文件通过 Ruff，仓库另有两项既存 E402。

发布前按[运维手册](../../RUNBOOK.md#app-verification)核验主机、部署定时器和页面来源配置。发布后用测试账号检查改密、注销及带重跑记录的 CSV，核对未登录和不可信来源的拒绝结果。若客户端未带正确来源，优先修正客户端或允许列表，保留鉴权。若需回退导出改动，单独回退任务查询并复测来源校验，避免撤销写请求保护。
