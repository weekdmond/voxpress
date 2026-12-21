# SpeechFolio 浏览器回归

从仓库根目录运行。需要 PostgreSQL 16（含 pg_trgm，initdb、pg_ctl、createdb 在 PATH 内）、uv、Node.js 和前端依赖。首次在干净的工作区执行 `npm --prefix voxpress ci` 安装前端依赖。

```sh
uv run --project voxpress-api playwright install chromium firefox webkit
uv run --project voxpress-api python scripts/ui_e2e/run.py
```

入口会编译前端、启动仅监听回环地址的临时数据库、初始化账号、启动 API 与 Worker，最后运行 Playwright。浏览器通过实际登录拿到会话，前端自行处理 CSRF。程序退出时关闭子进程和临时集群。请以可运行 initdb 的普通用户执行。

- Chromium 运行主流程和 10 个路由的布局检查。Firefox、WebKit 验证独立的登录、文件导入、生成、下载、移动导航及退出流程。只跑一个浏览器可以设置 `UI_BROWSERS=chromium`。
- 2026-12-18 的 P1 回归在原有 60 项基础上增加 8 项 Chromium 检查，覆盖元数据与字幕限流、保存中继续编辑、代理脱敏、部分删除重试、跨标签页切换账号、无广播通道时退出、聚焦复核。比较不同版本的结果时使用浏览器名称和用例名称，新增用例会影响序号。
- 后续回归在三种浏览器中检查标签保存失败、去重、列表筛选、窄屏编辑和清空。Chromium 还检查设置与文章读取失败后的重试、保留搜索条件和草稿、删除文章后的列表返回与原件下载。
- 三种浏览器各增加一项任务流检查，登录后在首页、任务和文章之间连续切换 12 次，确认只建立一条原生 EventSource 连接。退出和切换账号时检查旧连接关闭。服务停止后若 API 日志出现 `Exception terminating connection`，脚本会返回非零退出码。
- 三种浏览器各检查一次转写临时桶的输入、保存、刷新、导出脱敏和清空。布局矩阵合并计为 1 项。临时桶权限、上传、清理和失败重试由[后端专项测试](../../voxpress-api/tests/test_asr_audio.py)覆盖。
- 三种浏览器还会切换 Audio 3.1、启用说话人分离并刷新验证，再切回旧版。Chromium 额外检查博主术语边界、去重和清空，以及用模拟时间轴展开说话人和逐词时间。完整运行共 88 项。
- 输出默认放在已忽略的 `screenshots/ui-日期-时间/`。可用 `UI_RESULTS` 指定独立目录。结果包括 `results.json`、`layout.json`、不含请求体和查询参数的请求记录、截图与本地进程日志。检查失败返回非零退出码。提交测试代码时请排除运行产物。
- React 端关闭 mock。API 和 Worker 从独立临时目录启动，测试仅使用临时数据库和虚构文件。前端只访问测试站点，平台来源、Cookie 探测、媒体和模型使用固定样本或项目自带的 stub。整理失败、HTTP 429、404、503 等测试检查错误后的用户体验，预期后端日志中会出现模拟错误。
- 默认不访问生产站点，不上传 OSS，不向 Claude 发送内容。导出仅校验本机下载。浏览器不是实体移动设备。测试未涵盖真实代理、模型质量、收费、设备键盘、系统级分享和线上业务数据。
- 测试以预期产品行为断言。不要把已发现的问题改为预期通过，修复后复跑同一套检查。
