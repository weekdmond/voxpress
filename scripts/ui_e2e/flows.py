"""Real UI workflows with synthetic content, including negative and cross-session checks."""

import json
import re
from contextlib import contextmanager
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from playwright.sync_api import expect, sync_playwright

TXT = "时间管理"
SRT = "镜头语言"
VTT = "系统设计"
FILES = {
    TXT + ".txt": "材料 A：先区分紧急和重要。\n\n第二段说明边界条件。".encode(),
    SRT
    + ".srt": "1\n00:00:01,234 --> 00:00:03,567\n长镜头示范\n\n2\n00:00:04,555 --> 00:00:12,010\n镜头二".encode(),
    VTT + ".vtt": "WEBVTT\n\n00:00.100 --> 00:03.500\n系统的边界与接口".encode(),
}
YT = "https://www.youtube.com/@lab"
DY = "https://www.douyin.com/user/MS4wLjABAAAAexample"
MARKER = "ui-only-placeholder"


def upload(name, data):
    return dict(name=name, mimeType="text/plain", buffer=data)


class Audit:
    def __init__(self, browser, url, password, out, results, engine, size=(1440, 900)):
        self.url, self.password, self.out, self.results, self.engine = (
            url,
            password,
            out,
            results,
            engine,
        )
        self.context = browser.new_context(
            viewport=dict(width=size[0], height=size[1]),
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            accept_downloads=True,
            has_touch=size[0] < 800,
        )
        self.context.route(
            "**/*",
            lambda route: (
                route.continue_()
                if route.request.url.startswith(self.url + "/")
                else route.abort()
            ),
        )
        # Observe native streams without substituting the transport. Some engines
        # only report the HTTP response to Playwright after the stream closes.
        self.context.add_init_script("""(() => {
            const streams = [];
            window.taskStreamStates = () => streams.map(s => s.readyState);
            window.EventSource = class extends EventSource {
                constructor(...args) {
                    super(...args);
                    if (new URL(this.url).pathname === '/api/tasks/stream') streams.push(this);
                }
            };
        })()""")
        self.g = self.context.new_page()
        self.g.set_default_timeout(4600)
        self.errors = []
        self.requests = []
        self.g.on("pageerror", lambda err: self.errors.append(str(err)[:150]))
        self.g.on("response", self.record)

    def record(self, r):
        path = urlsplit(r.url).path
        if path.startswith("/api/"):
            self.requests.append((r.request.method, path, r.status))

    def log(self, name, result, detail=""):
        print(self.engine, "PASS" if result else "FAIL", name, detail, flush=True)
        self.results.append(
            dict(engine=self.engine, case=name, passed=bool(result), detail=detail)
        )
        if not result:
            self.shot("issue-" + str(len(self.results)))

    @contextmanager
    def test(self, name):
        try:
            yield
        except Exception as ex:
            self.log(name, False, type(ex).__name__ + " " + str(ex)[:270])
        else:
            self.log(name, True)

    def shot(self, name):
        self.g.screenshot(
            path=self.out / (self.engine + "-" + name + ".png"), animations="disabled"
        )

    def go(self, path):
        self.g.goto(self.url + path, wait_until="domcontentloaded")
        self.g.wait_for_selector("main")
        self.g.wait_for_timeout(180)

    def btn(self, name):
        return self.g.get_by_role("button", name=name, exact=True).first

    def text(self, label):
        return self.g.get_by_text(label, exact=True).first

    def see(self, label, ms=5500):
        expect(self.g.locator("body")).to_contain_text(label, timeout=ms)

    def login(self, user="owner", pwd=None):
        self.g.locator("[autocomplete=username]").fill(user)
        self.g.locator("input[type=password]").fill(pwd or self.password)
        self.btn("登录").click()

    def stream_states(self, expected):
        self.g.wait_for_function(
            "states => JSON.stringify(taskStreamStates()) === JSON.stringify(states)",
            arg=expected,
        )

    def stream_navigation(self):
        with self.test("首页、文章和任务页连续切换 12 次仅建立一条任务流"):
            self.stream_states([1])
            for _ in range(4):
                for path, heading in [
                    ("/tasks", "内容任务"),
                    ("/articles", "文章列表"),
                    ("/", "提交新任务"),
                ]:
                    self.g.locator(f'nav a[href="{path}"]').click()
                    expect(self.g.locator("main")).to_contain_text(heading)
                    assert self.g.evaluate("taskStreamStates()") == [1]
            self.see("SpeechFolio 服务 · 运行中")

    def file(self, data):
        self.g.locator("input[type=file]").set_input_files(
            [upload(k, v) for k, v in data.items()]
        )

    def submit(self, count):
        self.g.get_by_role("checkbox").check()
        self.btn(f"导入并生成 {count} 篇文章").click()

    def history(self, name):
        return (
            self.g.locator('section[aria-label="导入记录"]')
            .get_by_text(name, exact=True)
            .locator("../..")
        )

    def link(self, uri):
        self.go("/")
        self.g.get_by_placeholder("粘贴抖音、YouTube 链接或分享文案").fill(uri)
        with self.g.expect_response("**/api/resolve") as response:
            self.btn("提交").click()
        return response.value

    def download(self, control):
        with self.g.expect_download(timeout=6500) as d:
            control.click()
        return d.value.path().read_bytes()

    def ai_reading(self, marker):
        g = self.g
        with self.test("AI 只读分享、无登录取文稿和撤销"):
            before = len(self.requests)
            self.btn("发给 AI").click()
            dialog = g.get_by_role("dialog", name="发给 AI")
            field = dialog.get_by_label("将复制的内容")
            prompt = field.input_value()
            manuscript = self.download(self.btn("下载文稿")).decode()
            assert marker in manuscript and prompt == "请先读完这篇文稿，等我提问。\n\n" + manuscript
            article_id = urlsplit(g.url).path.split("/")[-1]
            exported = self.context.request.get(self.url + "/api/articles/" + article_id + "/export.md")
            assert exported.ok and manuscript == exported.text().strip()
            assert not any(k in prompt for k in ("回写", "优化", "长镜头示范", "article_id", "local://"))
            assert not any("share/link" in path for _, path, _ in self.requests[before:])
            for label in ["ChatGPT", "Gemini", "Claude"]:
                href = dialog.get_by_role("link", name=label).get_attribute("href")
                assert href.startswith("https://") and "?" not in href
            if self.engine == "chromium":
                self.context.grant_permissions(["clipboard-read", "clipboard-write"])
                self.btn("复制阅读请求和全文").click()
                self.see("已复制，请粘贴到 AI 对话中")
                assert g.evaluate("navigator.clipboard.readText()") == prompt
                self.shot("ai-share")
            g.set_viewport_size({"width": 390, "height": 844})
            self.shot("ai-share-mobile")
            assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
            self.btn("生成只读链接").click()
            expect(self.btn("复制阅读请求和链接")).to_be_visible()
            url = field.input_value().splitlines()[-1]
            assert url.startswith(self.url + "/api/articles/share/read?key=")
            with httpx.Client(trust_env=False) as visitor:
                assert visitor.get(url).text == manuscript
                if self.engine == "chromium":
                    self.btn("复制阅读请求和链接").click()
                    g.wait_for_function("async () => (await navigator.clipboard.readText()).includes('/share/read?key=')")
                    assert g.evaluate("navigator.clipboard.readText()") == field.input_value()
                g.keyboard.press("Escape")
                expect(dialog).to_have_count(0)
                self.btn("发给 AI").click()
                self.btn("撤销链接").click()
                self.see("链接已撤销")
                assert visitor.get(url).status_code == 404
            assert field.input_value() == prompt
            g.keyboard.press("Escape")
            expect(dialog).to_have_count(0)
        g.set_viewport_size({"width": 1440, "height": 900})

    def base_flows(self):
        g = self.g
        with self.test("文章列表、分页和详情在运行脚本前声明不收录"):
            robots = self.context.request.get(self.url + "/robots.txt")
            assert robots.ok and robots.headers["content-type"].startswith("text/plain")
            policy = RobotFileParser()
            policy.parse(robots.text().splitlines())
            for path in (
                "/articles",
                "/articles?page=2",
                "/articles/00000000-0000-4000-8000-000000000001",
            ):
                url = self.url + path
                assert policy.can_fetch("Googlebot", url) and policy.can_fetch("bingbot", url)
                response = self.context.request.get(url)
                assert response.ok
                rules = g.evaluate(
                    """html => new DOMParser().parseFromString(html, "text/html")
                        .head.querySelector('meta[name="robots"]')?.content""",
                    response.text(),
                )
                assert rules and {"noindex", "nosnippet"} <= {s.strip() for s in rules.split(",")}
        with self.test("未登录拦截、错误密码和正确登录"):
            self.go("/")
            self.see("登录你的工作区")
            self.shot("login")
            self.login(pwd="wrong-for-test")
            self.see("账号或密码不正确")
            self.login()
            self.see("暂无运行中任务")
            self.shot("home")
        self.stream_navigation()
        with self.test("主导航、空状态和本地文件入口"):
            expect(
                g.get_by_role("navigation", name="主导航").locator("a")
            ).to_have_count(6)
            g.locator('a[href="/imports"]').first.click()
            self.see("导入后可在这里查看处理进度")
        with self.test("文件数上限与格式、大小、空内容检查"):
            self.go("/imports")
            self.file({f"{i}.txt": b"x" for i in range(11)})
            self.see("一次最多选择 10 个文件")
            self.file(
                {
                    "不支持.pdf": b"pdf",
                    "文件过大.txt": b"x" * (1024 * 1024 + 1),
                    "空白.txt": b" ",
                }
            )
            expect(g.get_by_text("未通过", exact=True)).to_have_count(3)
        with self.test("多格式预检、同批去重、坏文件跳过与授权门槛"):
            self.file(
                {**FILES, "副本.txt": FILES[TXT + ".txt"], "坏字幕.srt": b"no time"}
            )
            self.see("内容相同")
            self.see("未通过")
            expect(g.get_by_text("可导入", exact=True)).to_have_count(3)
            expect(self.btn("导入并生成 3 篇文章")).to_be_disabled()
            self.shot("preflight")
        with self.test("真实 Worker 处理三份素材，历史自动更新"):
            self.submit(3)
            expect(
                g.locator('section[aria-label="导入记录"] a', has_text="查看文章")
            ).to_have_count(3, timeout=18000)
            self.btn("清空选择").click()
            self.shot("history")
        with self.test("三种原件下载内容逐字节相同"):
            for name, expected in FILES.items():
                assert (
                    self.download(self.history(name).get_by_text("下载原件"))
                    == expected
                ), name
        with self.test("历史重复文件不再次创建任务"):
            self.file({"改名.txt": FILES[TXT + ".txt"]})
            self.see("不会重复计费")
            expect(g.get_by_role("checkbox")).to_have_count(0)
            self.btn("清空选择").click()
        with self.test("TXT 段落、SRT/VTT 时间戳、原文切换和原件链接"):
            for name, cue, text in [
                (TXT + ".txt", "第 1 段", "材料 A"),
                (VTT + ".vtt", "00:00:00.100", "系统的边界"),
                (SRT + ".srt", "00:00:01.234", "长镜头示范"),
            ]:
                self.go("/imports")
                self.history(name).get_by_text("查看文章").click()
                self.see(cue)
                self.btn("原始稿").click()
                self.see(text)
                self.btn("隐藏原稿").click()
                expect(self.btn("显示原稿")).to_be_visible()
                self.btn("显示原稿").click()
                self.see(text)
                assert self.download(self.text("下载原件")) == FILES[name]
        self.go("/imports")
        self.history(SRT + ".srt").get_by_text("查看文章").click()
        self.see("镜头二")
        self.article = urlsplit(g.url).path
        self.shot("article")
        with self.test("单篇 Markdown 导出"):
            assert SRT in self.download(self.btn("导出 .md")).decode()
        self.ai_reading(SRT)
        with self.test("文章标签按钮提供可观察操作"):
            self.go(self.article)
            self.see("镜头二")
            before = g.locator("main").inner_text()
            self.btn("标签").click()
            dialog = g.get_by_role("dialog", name="编辑文章标签")
            expect(dialog).to_be_visible()
            assert (
                g.locator("main").inner_text() != before
                or g.get_by_role("dialog").count()
            ), "点击后无界面变化"
            field = dialog.get_by_label("文章标签")
            original = field.input_value()
            field.fill("取消本次编辑")
            g.keyboard.press("Escape")
            expect(dialog).to_have_count(0)
            self.btn("标签").click()
            expect(field).to_have_value(original)
            self.btn("取消").click()
        self.edit_tags(self.article)
        with self.test("文章任务面板与重新整理的取消和确认"):
            self.go(self.article)
            self.btn("任务面板").click()
            self.see("任务元信息")
            self.btn("关闭").click()
            self.btn("重新整理").click()
            self.btn("取消").click()
            self.btn("重新整理").click()
            with g.expect_response("**/rebuild") as res:
                self.btn("确认重新整理").click()
            assert res.value.ok
            self.see("已加入重新整理队列")
        with self.test("文章搜索、详情和返回列表保留查询"):
            self.go("/articles")
            search = g.get_by_placeholder("搜索标题、摘要或正文关键词…")
            search.fill(SRT)
            expect(g.get_by_role("button", name="选择", exact=True)).to_have_count(1)
            self.text(SRT).click()
            self.see("长镜头示范")
            self.text("文章列表").click()
            expect(search).to_have_value(SRT)
            self.btn("重置").click()
            expect(search).to_have_value("")
        with self.test("全选三篇、批量导出三个可读文件"):
            self.go("/articles")
            self.shot("articles")
            downloads = []
            g.on("download", lambda d: downloads.append(d))
            self.btn("全选").click()
            self.btn("发给 AI").click()
            dialog = g.get_by_role("dialog", name="发给 AI")
            batch = dialog.get_by_label("将复制的内容").input_value()
            assert batch.startswith("请先读完这些文稿") and all(title in batch for title in (TXT, SRT, VTT))
            dialog.get_by_role("button", name="关闭").click()
            self.btn("导出").click()
            g.wait_for_timeout(1200)
            assert len(downloads) == 3 and all(
                d.path().stat().st_size > 0 for d in downloads
            ), len(downloads)
        with self.test("任务深链接、阶段信息和重跑"):
            self.go("/imports")
            self.history(TXT + ".txt").get_by_text("任务详情").click()
            self.see("任务元信息")
            assert "?task=" in g.url
            self.shot("task-drawer")
            with g.expect_response("**/api/tasks/rerun") as res:
                self.btn("从头重跑").click()
            assert res.value.ok and res.value.json()["processed"] == 1
        with self.test("任务搜索与状态过滤"):
            self.go("/tasks")
            g.get_by_placeholder("搜索任务 ID、文章标题…").fill("no-results-xyz")
            g.keyboard.press("Enter")
            g.wait_for_timeout(300)
            expect(g.get_by_role("button", name="查看详情", exact=True)).to_have_count(
                0
            )
            g.get_by_placeholder("搜索任务 ID、文章标题…").fill("")
            g.keyboard.press("Enter")
            g.wait_for_timeout(300)
            g.get_by_role("button", name=re.compile("^成功")).first.click()
            self.see(re.compile("completed", re.I))
            self.shot("tasks")

    def edit_tags(self, article):
        g = self.g
        endpoint = "**/api" + article
        tag = "构图练习" + self.engine
        field = g.get_by_role("textbox", name="文章标签")
        with self.test("标签提交失败保留草稿，重试去重并只更新标签"):
            # Local sources have no publication date and can land on any page.
            # Warm the matching list and facets before editing to catch stale filters.
            title = SRT if self.engine == "chromium" else self.engine
            self.go("/articles?" + urlencode({"q": title}))
            expect(g.get_by_role("button", name="选择", exact=True)).to_have_count(1)
            self.text(title).click()
            self.btn("标签").click()
            assert urlsplit(g.url).path == article
            draft = f"  #{tag}\n\n{tag} \n剪辑"
            field.fill(draft)

            def fail_patch(route):
                if route.request.method == "PATCH":
                    route.fulfill(status=503, json={"detail": "模拟保存失败"})
                else:
                    route.continue_()

            g.route(endpoint, fail_patch)
            try:
                self.btn("保存标签").click()
                self.see("标签保存失败")
                expect(field).to_have_value(draft)
                self.shot("tags-error")
            finally:
                g.unroute(endpoint, fail_patch)
            with g.expect_response(endpoint) as res:
                self.btn("保存标签").click()
            assert res.value.ok and res.value.request.post_data_json == {
                "tags": [tag, "剪辑"]
            }
            expect(
                g.locator("article").get_by_text("#" + tag, exact=True)
            ).to_have_count(1)
            self.see("标签已保存")
            self.see("长镜头示范" if self.engine == "chromium" else "跨浏览器资料")
        with self.test("新标签出现在列表筛选中，刷新后可清空"):
            g.locator("main").get_by_role("link", name="文章列表", exact=True).click()
            g.get_by_role("button", name=re.compile("^标签")).first.click()
            with g.expect_response(
                lambda r: (
                    urlsplit(r.url).path == "/api/articles"
                    and parse_qs(urlsplit(r.url).query).get("tag") == [tag]
                )
            ) as filtered:
                self.text("#" + tag).click()
            assert filtered.value.ok
            assert [
                "/articles/" + item["id"] for item in filtered.value.json()["items"]
            ] == [article]
            self.see("标签:#" + tag)
            expect(g.get_by_role("button", name="选择", exact=True)).to_have_count(1)
            self.shot("tags-filter")
            self.go(article)
            self.btn("标签").click()
            expect(field).to_have_value(tag + "\n剪辑")
            g.set_viewport_size({"width": 320, "height": 720})
            try:
                expect(field).to_be_in_viewport()
                expect(self.btn("保存标签")).to_be_in_viewport()
                assert g.evaluate("document.documentElement.scrollWidth") <= 321
                self.shot("tags-mobile")
            finally:
                g.set_viewport_size({"width": 1440, "height": 900})
            field.fill("")
            with g.expect_response(endpoint) as res:
                self.btn("保存标签").click()
            assert res.value.ok and res.value.json()["tags"] == []
            g.reload()
            self.btn("标签").click()
            expect(field).to_have_value("")
            self.btn("取消").click()

    def sources(self):
        g = self.g
        with self.test("首页拒绝播放列表及平台限流提示"):
            assert (
                self.link("https://www.youtube.com/playlist?list=PLDemoForUi").status
                == 400
            )
            self.see("暂不支持")
            assert (
                self.link("https://www.youtube.com/watch?v=RateLimit00").status == 502
            )
            self.see("429")
        with self.test("频道链接解析进入导入路由，暂停后阻止新任务，恢复同步"):
            resp = self.link(YT)
            self.creator = resp.json()["creator_id"]
            self.see("光谱练习第3课")
            assert urlsplit(g.url).path == f"/import/{self.creator}"
            self.btn("暂停同步").click()
            self.btn("确认暂停").click()
            expect(self.btn("恢复同步")).to_be_visible()
            expect(self.btn("选择")).to_be_disabled()
            assert self.link("https://youtu.be/LabVideo001").status == 409
            self.see("已暂停")
            self.go(f"/library/{self.creator}")
            self.btn("恢复同步").click()
            expect(self.btn("选择")).to_be_enabled()
        with self.test("抖音主页解析，博主列表按平台、关键词筛选"):
            assert self.link(DY).ok
            self.see("构图训练2")
            self.go("/library")
            self.see("镜头课")
            self.shot("library")
            g.get_by_label("平台筛选").select_option("youtube")
            self.see("1 位博主")
            expect(g.locator("main")).not_to_contain_text("镜头课")
            g.get_by_placeholder("搜索博主名或简介").fill("不存在的课程")
            self.see("0 位博主")
            g.get_by_placeholder("搜索博主名或简介").fill("光谱")
            g.locator("main").get_by_text("光谱课堂", exact=True).first.click()
            self.see("博主视频库")
            assert urlsplit(g.url).path == f"/library/{self.creator}"
        with self.test("博主术语保存、去重、刷新和清空"):
            self.go(f"/library/{self.creator}")
            self.text("转写术语 · 0").click()
            field = g.get_by_label("博主转写术语")
            field.fill("字" * 61)
            expect(self.btn("保存术语")).to_be_disabled()
            field.fill("Planet Labs\n星链，planet labs")
            with g.expect_response("**/asr-terms") as saved:
                self.btn("保存术语").click()
            assert saved.value.json()["asr_terms"] == ["Planet Labs", "星链"]
            self.go(f"/library/{self.creator}")
            self.text("转写术语 · 2").click()
            expect(field).to_have_value("Planet Labs\n星链")
            self.btn("清空").click()
            with g.expect_response("**/asr-terms") as cleared:
                self.btn("保存术语").click()
            assert cleared.value.json()["asr_terms"] == []
        with self.test("视频库全选入队，任务列表实时更新，文章可回看字幕"):
            self.go(f"/library/{self.creator}")
            self.btn("全选").click()
            self.shot("batch")
            with g.expect_response("**/api/tasks/batch") as res:
                self.btn("开始处理 3 条").click()
            assert len(res.value.json()["tasks"]) == 3
            g.wait_for_url("**/tasks")
            self.see("光谱练习")
            g.wait_for_timeout(5800)
            self.shot("batch-tasks")
            assert any(
                "/api/tasks/stream" in path and code == 200
                for _, path, code in self.requests
            )
            self.go(f"/library/{self.creator}")
            self.see("3 已转文章")
            self.text("光谱练习第1课").click()
            self.see("实验第一句")
        with self.test("模拟转写文件的毫秒时间、说话人和逐词展开"):
            def add_timing(route):
                response = route.fetch()
                article = response.json()
                article["segments"][0].update(
                    start_ms=120, end_ms=1234, speaker_id=0,
                    words=[dict(text="实验", start_ms=121, end_ms=350, punctuation="")],
                )
                route.fulfill(response=response, json=article)

            pattern = "**/api/articles/*"
            g.route(pattern, add_timing)
            try:
                g.reload()
                self.btn("原始稿").click()
                self.see("说话人 1 · 00:00:00.120")
                self.text("逐词时间 · 1").click()
                self.see("00:00:00.121 – 00:00:00.350")
            finally:
                g.unroute(pattern, add_timing)
        with self.test("手动执行系统任务并查看详情"):
            self.go("/tasks")
            self.btn("系统任务").click()
            self.btn("手动执行").click()
            self.see("来源定时刷新")
            g.wait_for_timeout(1200)
            self.btn("刷新").click()
            self.btn("查看详情").click()
            self.shot("system")
            self.see("失败 0")
        with self.test("单条视频提交和运行中取消"):
            assert self.link("https://www.douyin.com/video/7350000000000000001").ok
            self.see("任务已创建")
            with g.expect_response("**/cancel") as res:
                self.btn("取消").click()
            assert res.value.ok
        with self.test("单条 YouTube 链接创建任务"):
            assert self.link("https://youtu.be/LabVideo001").ok
            self.see("任务已创建")

    def asr_settings(self):
        with self.test("转写临时桶校验、保存、刷新、导出脱敏和清空"):
            self.go("/settings")
            g = self.g
            field = g.get_by_label("转写临时桶")
            button = self.btn("保存临时桶")
            self.see("cn-beijing")
            field.fill("https://invalid.example/")
            expect(button).to_be_disabled()
            self.see("桶名限")
            name = "test-asr-" + self.engine
            field.fill(" " + name + " ")
            with g.expect_response("**/api/settings") as saved:
                button.click()
            assert saved.value.json()["oss"]["asr_bucket"] == name
            self.go("/settings")
            expect(field).to_have_value(name)
            assert name not in self.download(self.btn("导出 JSON")).decode()
        with self.test("千问 3.1 设置、说话人分离和切回旧版"):
            model = g.get_by_label("转写模型")
            old = model.input_value()
            new = "qwen-audio-3.1-asr-flash-filetrans"
            with g.expect_response("**/api/settings") as changed:
                model.select_option(new)
            assert changed.value.json()["whisper"]["model"] == new
            speaker = g.get_by_label("说话人分离")
            with g.expect_response("**/api/settings") as enabled:
                speaker.click()
            assert enabled.value.json()["whisper"]["diarization_enabled"]
            expect(speaker).to_be_checked()
            self.go("/settings")
            expect(speaker).to_be_checked()
            expect(model).to_have_value(new)
            with g.expect_response("**/api/settings") as restored:
                model.select_option(old)
            assert not restored.value.json()["whisper"]["diarization_enabled"]
            expect(speaker).to_have_count(0)
            field.fill("")
            with g.expect_response("**/api/settings") as cleared:
                button.click()
            assert cleared.value.json()["oss"]["asr_bucket"] is None
            self.go("/settings")
            expect(field).to_have_value("")

    def settings(self):
        self.asr_settings()
        g = self.g
        with self.test("无效的抖音 Cookie 文件被拒绝"):
            self.go("/settings")
            inputs = g.locator("input[type=file]")
            inputs.nth(0).set_input_files(upload("bad.txt", b"not a cookie"))
            with g.expect_response("**/api/cookie") as res:
                self.btn("导入并测试").click()
            assert 400 <= res.value.status < 500
            self.see("请上传")
        for i, host, key, path in [
            (0, "douyin.com", "sessionid", "cookie"),
            (1, "youtube.com", "SID", "youtube-cookie"),
        ]:
            with self.test(host + " 模拟导入和重新测试"):
                self.go("/settings")
                content = f"# Netscape HTTP Cookie File\n.{host}\tTRUE\t/\tTRUE\t2147483647\t{key}\t{MARKER}\n"
                inputs.nth(i).set_input_files(
                    upload(f"fixture-{i}.txt", content.encode())
                )
                with g.expect_response("**/api/" + path + "/test") as res:
                    self.btn("导入并测试").click()
                assert res.value.ok
                self.see("测试通过")
                with g.expect_response("**/api/" + path + "/test") as retest:
                    inputs.nth(i).locator("..").get_by_role(
                        "button", name="重新测试", exact=True
                    ).click()
                assert retest.value.ok
        with self.test("模型配置保存、刷新不回显"):
            self.go("/settings")
            key = g.get_by_placeholder("sk-...")
            key.fill("sk-" + MARKER)
            with g.expect_response("**/api/settings") as res:
                self.btn("保存").click()
            assert res.value.ok
            self.go("/settings")
            expect(g.locator("input[type=password]").first).to_have_value("")
            self.see("已配置")
        with self.test("修改其他设置保留尚未保存的提示词草稿"):
            self.go("/settings")
            prompt = g.locator("textarea").last
            prompt.fill("尚未保存 · 核稿时保留所有限定条件")
            prompt.scroll_into_view_if_needed()
            self.shot("draft-before")
            with g.expect_response("**/api/settings"):
                g.locator("main input[type=number]").last.fill("17")
            g.wait_for_timeout(400)
            prompt.scroll_into_view_if_needed()
            self.shot("draft-after")
            assert "核稿时保留" in prompt.input_value(), (
                "切换另一设置导致未保存内容丢失"
            )
        with self.test("整理提示词保存并持久化"):
            self.go("/settings")
            prompt = g.locator("textarea").last
            prompt.fill(prompt.input_value() + "\n核稿验收样本")
            with g.expect_response("**/api/settings") as res:
                g.get_by_role("button", name="保存", exact=True).last.click()
            assert res.value.ok
            self.go("/settings")
            expect(prompt).to_have_value(re.compile("核稿验收样本"))
        with self.test("代理保存，设置 JSON 不含模型密钥及平台 Cookie"):
            self.go("/settings")
            proxy = g.get_by_placeholder("socks5://127.0.0.1:1080")
            proxy.fill("http://demo:synthetic-canary@127.0.0.1:18888")
            with g.expect_response("**/api/settings") as res:
                self.btn("保存代理").click()
            assert res.value.ok
            self.go("/settings")
            contents = self.download(self.btn("导出 JSON")).decode()
            assert json.loads(contents)["source"] == "speechfolio-settings"
            assert MARKER not in contents
        with self.test("设置 JSON 排除代理口令"):
            contents = self.download(self.btn("导出 JSON")).decode()
            assert "synthetic-canary" not in contents, "合成代理口令出现在导出 JSON 中"
        with self.test("移除代理并验证"):
            proxy.fill("")
            with g.expect_response("**/api/settings"):
                self.btn("保存代理").click()
            self.go("/settings")
            expect(proxy).to_have_value("")

    def service_errors(self):
        g = self.g
        with self.test("YouTube 元数据限流时不能提示 Cookie 测试通过"):
            self.go("/settings")
            data = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tui-rate-limit\n"
            g.locator("input[type=file]").nth(1).set_input_files(
                upload("limited.txt", data)
            )
            with g.expect_response("**/api/youtube-cookie/test") as res:
                self.btn("导入并测试").click()
            self.see("429")
            g.wait_for_timeout(300)
            self.shot("cookie-limit")
            assert (
                res.value.json().get("status") != "ok"
                and "YouTube Cookie 测试通过" not in g.locator("body").inner_text()
            ), "元数据探测 429 时返回 ok 并提示测试通过"

        def unavailable(r):
            r.fulfill(status=503, json={"detail": "模拟服务暂不可用"})

        for target, route, page, indicator, recovered in [
            ("设置", "/api/settings", "/settings", "加载中", "limited.txt"),
            ("文章列表", "/api/articles?", "/articles", "暂无文章", SRT),
            ("文章", "/api" + self.article, self.article, "加载中", "长镜头示范"),
        ]:
            with self.test(target + " 接口异常时提示错误并可重试"):
                pattern = "**" + route + ("*" if route.endswith("?") else "")

                g.route(pattern, unavailable)
                try:
                    start = len(self.requests)
                    self.go(page)
                    expect(g.locator("main").get_by_role("alert")).to_contain_text(
                        target + "加载失败"
                    )
                    network = [
                        status
                        for _, path, status in self.requests[start:]
                        if path == route.rstrip("?")
                    ]
                    assert network == [503, 503], f"瞬态错误请求次数不符 {network}"
                    self.shot(
                        "unavailable-"
                        + (page.strip("/") if target != "文章" else "article")
                    )
                    text = g.locator("main").inner_text()
                    if target == "文章列表":
                        assert "0 篇已整理" not in text
                    assert indicator not in text and any(
                        v in text for v in ("重试", "重新加载", "失败", "不可用")
                    ), f"503 请求 {len(network)} 次后仍显示{indicator}"
                finally:
                    g.unroute(pattern, unavailable)
                with g.expect_response(pattern) as retry:
                    self.btn("重试").click()
                assert retry.value.ok
                self.see(recovered)
                expect(g.locator("main").get_by_role("alert")).to_have_count(0)
        with self.test("后台刷新设置失败，重试前后均保留未保存的提示词"):
            self.go("/settings")
            draft = g.locator("textarea").last
            draft.fill("刷新失败后仍需要保留的输入")
            pattern = "**/api/settings"
            g.route(pattern, unavailable)
            try:
                youtube = g.locator("input[type=file]").nth(1).locator("..")
                youtube.get_by_role("button", name="重新测试", exact=True).click()
                self.see("设置刷新失败")
                expect(draft).to_have_value("刷新失败后仍需要保留的输入")
                self.btn("重试").scroll_into_view_if_needed()
                self.shot("settings-refresh")
            finally:
                g.unroute(pattern, unavailable)
            with g.expect_response(pattern) as response:
                self.btn("重试").click()
            assert response.value.ok
            expect(g.locator("main").get_by_role("alert")).to_have_count(0)
            expect(draft).to_have_value("刷新失败后仍需要保留的输入")
        with self.test("搜索失败不显示旧文章，重试沿用原搜索条件"):
            self.go("/articles")
            self.see(TXT)
            search = g.get_by_placeholder("搜索标题、摘要或正文关键词…")
            pattern = "**/api/articles?*"
            g.route(pattern, unavailable)
            try:
                search.fill(SRT)
                self.see("文章列表加载失败")
                expect(g.get_by_role("button", name="选择", exact=True)).to_have_count(
                    0
                )
                expect(g.locator("main")).not_to_contain_text("暂无文章")
                expect(search).to_have_value(SRT)
            finally:
                g.unroute(pattern, unavailable)
            self.btn("重试").click()
            expect(g.get_by_role("button", name="选择", exact=True)).to_have_count(1)
            expect(search).to_have_value(SRT)
            expect(self.text(SRT)).to_be_visible()

    def accounts(self):
        g = self.g
        initial = self.password + "X"
        changed = self.password + "Y"
        with self.test("管理员创建普通账号与审计记录"):
            self.go("/account")
            self.see("创建新账号")
            form = g.locator("form").filter(has_text="创建新账号")
            for i, v in enumerate(["editor", "编辑小组", initial]):
                form.locator("input").nth(i).fill(v)
            self.btn("创建账号").click()
            self.see("账号 editor 已创建")
            self.see("最近操作")
            self.shot("account")
        with self.test("首次登录必须改密，检查两次密码一致"):
            self.btn("退出登录").click()
            self.login("editor", initial)
            self.see("设置你的登录密码")
            inputs = g.locator("input[type=password]")
            for i, v in enumerate([initial, changed, initial]):
                inputs.nth(i).fill(v)
            self.btn("保存密码").click()
            self.see("两次输入的新密码不一致")
            inputs.nth(2).fill(changed)
            self.btn("保存密码").click()
            self.see("我的账号")
            expect(self.btn("创建账号")).to_have_count(0)
        with self.test("同一浏览器切换账号后列表清空，设置独立"):
            for path, empty, private in [
                ("/imports", "导入后可在这里查看处理进度", SRT),
                ("/settings", "未配置", "fixture-1.txt"),
                ("/articles", "0 篇已整理", TXT),
            ]:
                self.go(path)
                self.see(empty)
                expect(g.locator("body")).not_to_contain_text(private)
        with self.test("另一账号上传同名同内容，校对再整理，独立文章"):
            self.go("/imports")
            self.file({SRT + ".srt": FILES[SRT + ".srt"]})
            self.see("可导入")
            g.get_by_label("先校对再整理").check()
            self.submit(1)
            self.history(SRT + ".srt").get_by_text("查看文章").click(timeout=21000)
            self.see("镜头二")
            assert urlsplit(g.url).path != self.article
            self.shot("editor-article")
        with self.test("普通账号退出，管理员停用后阻止其登录，恢复启用"):
            self.go("/account")
            self.btn("退出登录").click()
            self.login()
            editor = g.locator("small").filter(has_text=re.compile("^editor ·")).locator("../..")
            editor.get_by_role("button", name="停用").click()
            expect(editor.get_by_role("button", name="启用")).to_be_visible()
            self.btn("退出登录").click()
            self.login("editor", changed)
            self.see("账号或密码不正确")
            self.login()
            editor.get_by_role("button", name="启用").click()
            expect(editor.get_by_role("button", name="停用")).to_be_visible()
        with self.test("返回管理员工作区仍能访问原始资料"):
            self.go(self.article)
            self.see("长镜头示范")
            self.go("/imports")
            self.see(TXT + ".txt")
            self.see(VTT + ".vtt")

    def robustness(self):
        g = self.g
        with self.test("整理阶段模拟失败，任务续跑成功"):
            self.go("/imports")
            self.file({"失败恢复.txt": b"UI_FAIL_ONCE test retry"})
            self.see("可导入")
            self.submit(1)
            history = self.history("失败恢复.txt")
            expect(history).to_contain_text("模拟整理失败", timeout=10000)
            history.get_by_text("任务详情").click()
            self.see("模拟整理失败")
            self.shot("failed-task")
            with g.expect_response("**/api/tasks/rerun") as res:
                self.btn("从 organize 续跑").click()
            assert res.value.json()["processed"] == 1
            g.wait_for_timeout(2600)
            self.go("/imports")
            expect(history.get_by_text("查看文章")).to_be_visible(timeout=9000)
        with self.test("文章删除取消、确认并保留原件"):
            self.go("/imports")
            item = self.history(VTT + ".vtt")
            deleted = item.get_by_text("查看文章").get_attribute("href")
            self.go("/articles")
            g.get_by_placeholder("搜索标题、摘要或正文关键词…").fill(VTT)
            expect(g.get_by_role("button", name="选择", exact=True)).to_have_count(1)
            self.btn("选择").click()
            self.btn("删除").click()
            self.btn("取消").click()
            self.btn("删除").click()
            with g.expect_response("**/api" + deleted) as res:
                self.btn("确认删除").click()
            assert res.value.status == 204
            self.go("/imports")
            expect(item).to_contain_text("原件已保存")
            assert self.download(item.get_by_text("下载原件")) == FILES[VTT + ".vtt"]
        with self.test("已删除文章的旧链接结束加载，提示可恢复操作"):
            start = len(self.requests)
            self.go(deleted + "?q=" + VTT)
            expect(g.get_by_role("alert")).to_contain_text(
                "找不到这篇文章", timeout=2500
            )
            self.shot("deleted-link")
            assert "加载中" not in g.locator("main").inner_text(), (
                "删除后的详情链接 404 后仍停在加载中"
            )
            assert [
                status
                for _, path, status in self.requests[start:]
                if path == "/api" + deleted
            ] == [404]
            g.get_by_role("link", name="返回文章列表").click()
            expect(g.get_by_placeholder("搜索标题、摘要或正文关键词…")).to_have_value(
                VTT
            )
            self.see("没有符合条件的文章")
            self.btn("没有符合条件的文章，重置筛选").click()
            self.see(SRT)
            self.go(deleted)
            g.get_by_role("link", name="查看导入记录").click()
            expect(item).to_contain_text("原件已保存")
            assert self.download(item.get_by_text("下载原件")) == FILES[VTT + ".vtt"]
        with self.test("模拟删除失败，保留勾选并明确提示失败"):
            self.go("/articles")
            g.get_by_placeholder("搜索标题、摘要或正文关键词…").fill(SRT)
            expect(g.get_by_role("button", name="选择", exact=True)).to_have_count(1)
            self.btn("选择").click()
            self.btn("删除").click()

            def fail_delete(route):
                if route.request.method == "DELETE":
                    route.fulfill(status=503, json={"detail": "模拟暂时无法删除"})
                else:
                    route.continue_()

            intercept = "**/api/articles/*"
            g.route(intercept, fail_delete)
            try:
                self.btn("确认删除").click()
                g.wait_for_timeout(550)
                self.shot("delete-error")
                assert self.btn("取消选择").is_visible() and any(
                    w in g.locator("body").inner_text()
                    for w in ("失败", "暂时无法删除", "重试")
                ), "请求失败后只提示已删除 0 篇，并清空选择"
            finally:
                g.unroute(intercept, fail_delete)
        with self.test("批次与分页，跨页勾选、取消和切换筛选"):
            self.go("/imports")
            for start in [1, 11]:
                self.file(
                    {
                        f"案例{i:02d}.txt": f"分页测试 {i}。".encode()
                        for i in range(start, start + 10)
                    }
                )
                expect(g.get_by_text("可导入", exact=True)).to_have_count(10)
                self.submit(10)
                expect(g.get_by_text("已提交", exact=True)).to_have_count(
                    10, timeout=9000
                )
                self.btn("清空选择").click()
            expect(
                g.locator('section[aria-label="导入记录"] a', has_text="查看文章")
            ).to_have_count(20, timeout=35000)
            self.btn("下一页").click()
            self.see("第 2 页")
            self.see(SRT + ".srt")
            self.go("/articles")
            self.btn("选择").click()
            g.get_by_role("link", name="›", exact=True).click()
            self.see("第 2 页")
            self.btn("选择").click()
            expect(g.locator("body")).to_contain_text(re.compile(r"2\s*篇已选中"))
            self.shot("pagination")
            g.get_by_placeholder("搜索标题、摘要或正文关键词…").fill(SRT)
            expect(self.btn("取消选择")).to_have_count(0)

    def usability(self):
        g = self.g
        with self.test("移动端搜索框可滚动到视口并输入"):
            g.set_viewport_size({"width": 390, "height": 844})
            for path in ["/articles", "/tasks", f"/library/{self.creator}"]:
                self.go(path)
                field = g.locator('main input[placeholder^="搜索"]').first
                field.scroll_into_view_if_needed()
                expect(field).to_be_in_viewport()
                field.fill("光谱")
                expect(field).to_have_value("光谱")
                g.keyboard.press("Enter")
            g.set_viewport_size({"width": 1440, "height": 900})
        with self.test("同会话另一标签页退出后，原标签页重新聚焦遮蔽文稿"):
            self.go(self.article)
            self.see("长镜头示范")
            second = self.context.new_page()
            try:
                second.goto(self.url + "/account")
                second.get_by_role("button", name="退出登录").click()
                expect(second.get_by_text("登录你的工作区")).to_be_visible()
                g.bring_to_front()
                g.wait_for_timeout(2000)
                self.shot("after-logout")
                assert "长镜头示范" not in g.locator("body").inner_text(), (
                    "重新聚焦 2 秒后仍显示旧稿件"
                )
            finally:
                second.close()
        with self.test("刷新后原标签页要求重新登录"):
            g.reload()
            self.see("登录你的工作区")

    def p1_regressions(self):
        g = self.g
        with self.test("重新登录后仍显示元数据限流，未误标为已验证"):
            self.go("/settings")
            self.login()
            self.see("limited.txt")
            self.see("暂未验证")
            self.see("元数据请求被限流（HTTP 429）")
        with self.test("字幕限流时仅元数据可用，刷新后保留说明"):
            self.go("/settings")
            data = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tui-subtitle-limit\n"
            g.locator("input[type=file]").nth(1).set_input_files(
                upload("subtitles.txt", data)
            )
            with g.expect_response("**/api/youtube-cookie/test") as result:
                self.btn("导入并测试").click()
            assert result.value.json()["status"] == "partial"
            self.see("仅元数据可用")
            expect(g.locator("body")).not_to_contain_text("YouTube Cookie 测试通过")
            self.go("/settings")
            self.see("元数据可读取，字幕请求被限流")
            self.text("仅元数据可用").scroll_into_view_if_needed()
            self.shot("partial")
        with self.test("延迟保存期间继续输入，草稿分开保留与恢复"):
            self.go("/settings")
            organizer, corrector = (
                g.locator("textarea").last,
                g.locator("textarea").first,
            )
            secret = g.locator("input[type=password]").first
            proxy = g.get_by_placeholder("socks5://127.0.0.1:1080")
            organizer.fill("第一版整理")
            corrector.fill("未提交纠错内容")
            secret.fill("synthetic-model-key")
            proxy.fill("https://proxy.invalid:8888")
            held = []

            def delay_patch(route):
                if route.request.method == "PATCH":
                    held.append(route)
                else:
                    route.continue_()

            g.route("**/api/settings", delay_patch)
            try:
                with g.expect_request(
                    lambda r: r.method == "PATCH" and r.url.endswith("/api/settings")
                ):
                    g.get_by_role("button", name="保存", exact=True).last.click()
                organizer.fill("第二版仍在编辑")
                assert len(held) == 1
                with g.expect_response("**/api/settings") as response:
                    held.pop().continue_()
                assert response.value.json()["prompt"]["template"] == "第一版整理"
                self.text("已保存").wait_for()
                expect(organizer).to_have_value("第二版仍在编辑")
                self.shot("draft-inflight")
                g.get_by_role("button", name="恢复当前", exact=True).nth(2).click()
                expect(organizer).to_have_value("第一版整理")
                expect(corrector).to_have_value("未提交纠错内容")
                expect(secret).to_have_value("synthetic-model-key")
                expect(proxy).to_have_value("https://proxy.invalid:8888")
            finally:
                for route in held:
                    route.abort()
                g.unroute("**/api/settings", delay_patch)
        with self.test("代理保存后只回显端点，导出仅保留配置标记"):
            self.go("/settings")
            proxy = g.get_by_placeholder("socks5://127.0.0.1:1080")
            proxy.fill(
                "http://tester:synthetic-private@proxy.invalid:9191/secret?token=test"
            )
            with g.expect_response("**/api/settings") as response:
                self.btn("保存代理").click()
            endpoint = "http://proxy.invalid:9191"
            assert response.value.json()["youtube_proxy"] == {"url": endpoint}
            expect(proxy).to_have_value(endpoint)
            self.go("/settings")
            expect(proxy).to_have_value(endpoint)
            data = self.download(self.btn("导出 JSON")).decode()
            assert json.loads(data)["settings"]["youtube_proxy"] == {"configured": True}
            assert all(
                fragment not in data
                for fragment in ("synthetic-private", "proxy.invalid", "token=test")
            )
            proxy.fill("")
            with g.expect_response("**/api/settings"):
                self.btn("保存代理").click()
        with self.test("部分删除后仅保留失败项，重试只发送该项"):
            self.go("/articles?q=案例")
            rows = g.get_by_role("button", name="选择", exact=True)
            expect(rows).to_have_count(20)
            rows.nth(0).click()
            rows.nth(1).click()
            expect(g.locator("body")).to_contain_text(re.compile(r"2\s*篇已选中"))
            self.btn("删除").click()
            deletes = []

            def fail_one(route):
                if route.request.method == "DELETE":
                    deletes.append(route.request.url)
                    if len(deletes) == 1:
                        route.fulfill(status=503, json={"detail": "模拟暂时无法删除"})
                        return
                route.continue_()

            g.route("**/api/articles/*", fail_one)
            try:
                self.btn("确认删除").click()
                self.see("另有 1 篇失败")
                expect(g.locator("body")).to_contain_text(re.compile(r"1\s*篇已选中"))
                expect(
                    g.get_by_role("button", name="取消选择", exact=True)
                ).to_have_count(1)
                expect(
                    g.get_by_role("button", name="选择", pressed=True, exact=True)
                ).to_have_count(1)
                self.shot("delete-partial")
                self.btn("删除").click()
                with g.expect_response(
                    lambda r: r.request.method == "DELETE"
                ) as response:
                    self.btn("确认删除").click()
                assert response.value.status == 204
                expect(self.btn("取消选择")).to_have_count(0)
                assert (
                    len(deletes) == 3
                    and deletes[0] != deletes[1]
                    and deletes[0] == deletes[2]
                )
            finally:
                g.unroute("**/api/articles/*", fail_one)
        with self.test("另一标签页改登普通账号后，管理员设置和输入草稿均被清空"):
            self.go("/settings")
            self.see("subtitles.txt")
            g.locator("textarea").last.fill("管理员未保存草稿")
            second = self.context.new_page()
            try:
                second.goto(self.url + "/account")
                second.get_by_role("button", name="退出登录").click()
                self.see("登录你的工作区")
                self.stream_states([2])
                second.locator("[autocomplete=username]").fill("editor")
                second.locator("input[type=password]").fill(self.password + "Y")
                second.get_by_role("button", name="登录", exact=True).click()
                self.see("未配置")
                self.stream_states([2, 1])
                expect(g.locator("body")).not_to_contain_text("subtitles.txt")
                expect(g.locator("textarea").last).not_to_have_value("管理员未保存草稿")
                expect(g.locator("textarea").last).not_to_have_value("第一版整理")
                self.shot("switched-account")
            finally:
                second.close()
        with self.test("浏览器无 BroadcastChannel 时，后台标签页同步退出"):
            self.context.add_init_script(
                "Object.defineProperty(window, 'BroadcastChannel', {value: undefined})"
            )
            self.go("/account")
            self.see("修改密码")
            second = self.context.new_page()
            try:
                second.goto(self.url + "/account")
                second.get_by_role("button", name="退出登录").click()
                self.see("登录你的工作区")
                expect(g.locator("body")).not_to_contain_text("修改密码")
            finally:
                second.close()
        with self.test("无广播的会话过期后，聚焦复核并清空文稿"):
            self.go(self.article)
            self.login()
            self.see("长镜头示范")
            self.context.clear_cookies()
            with g.expect_response("**/api/auth/session") as response:
                g.evaluate("window.dispatchEvent(new Event('focus'))")
            assert response.value.status == 401
            self.see("登录你的工作区")
            expect(g.locator("body")).not_to_contain_text("长镜头示范")

    def recovery(self):
        g = self.g
        with self.test("运行监控区分需核查与可续跑的历史任务"):
            self.go("/tasks")
            self.login("reviewer")
            self.btn("运行监控").click()
            self.see("未完成的自动转译 · 2")
            self.see("未识别到有效语音")
            self.see("费用待核")
            expect(g.get_by_label("选择恢复样本2")).to_be_disabled()
            self.shot("monitor")
            g.set_viewport_size({"width": 390, "height": 844})
            self.shot("monitor-narrow")
            assert g.evaluate("document.documentElement.scrollWidth") <= 391
            g.set_viewport_size({"width": 1440, "height": 900})
        with self.test("确认费用前可取消，批量续跑跳过需核查视频"):
            g.get_by_label("全选本页可续跑项 (1)").check()
            self.btn("续跑所选 (1)").click()
            self.see("请先核对原模型调用及账单")
            self.btn("取消").click()
            self.btn("续跑所选 (1)").click()
            with g.expect_response("**/api/system-jobs/recover") as result:
                self.btn("已核对，确认续跑").click()
            assert result.value.ok and result.value.json()["processed"] == 1
            self.see("未完成的自动转译 · 1")
            self.see("恢复样本2")
            expect(self.btn("续跑所选 (0)")).to_be_disabled()
            assert sum(path.endswith("/recover") for _, path, _ in self.requests) == 1

    def layout(self):
        g = self.g
        paths = {
            "home": "/",
            "imports": "/imports",
            "library": "/library",
            "creator": f"/library/{self.creator}",
            "import": f"/import/{self.creator}",
            "articles": "/articles",
            "article": self.article,
            "tasks": "/tasks",
            "monitor": "/tasks?scope=monitor",
            "account": "/account",
            "settings": "/settings",
        }
        matrix = []
        for name, path in paths.items():
            self.go(path)
            g.wait_for_timeout(160)
            for width in (1440, 1024, 861, 768, 390, 320):
                g.set_viewport_size({"width": width, "height": 844})
                g.wait_for_timeout(85)
                result = g.evaluate("""() => ({width:document.documentElement.scrollWidth,
                nav:document.querySelectorAll('nav a').length, chars:document.querySelector('main').innerText.length,
                outside:[...document.querySelectorAll('main input:not([type=hidden])')].filter(x=>x.offsetWidth>0 && x.getBoundingClientRect().x>innerWidth).map(x=>x.placeholder)})""")
                matrix.append(dict(page=name, viewport=width, **result))
                if width == 390:
                    self.shot("mobile-" + name)
            g.set_viewport_size({"width": 1440, "height": 900})
        (self.out / "layout.json").write_text(
            json.dumps(matrix, ensure_ascii=False, indent=2)
        )
        bad = [
            f"{m['page']}@{m['viewport']}"
            for m in matrix
            if m["width"] > m["viewport"] + 1 or m["chars"] < 10 or m["nav"] != 6
        ]
        self.log("11 路由 × 6 宽度导航、正文与页面级横向溢出", not bad, ",".join(bad))

    def cross_browser(self):
        g = self.g
        with self.test("跨浏览器登录和首页"):
            self.go("/")
            self.login()
            self.see("提交新任务")
            self.shot("home")
        self.stream_navigation()
        self.asr_settings()
        with self.test("跨浏览器上传、生成、核对原文与下载"):
            self.go("/imports")
            name = self.engine + ".txt"
            data = ("跨浏览器资料 " + self.engine).encode()
            self.file({name: data})
            self.see("可导入")
            self.submit(1)
            history = self.history(name)
            history.get_by_text("查看文章").click(timeout=16000)
            self.see("跨浏览器资料")
            self.shot("article")
            assert self.download(self.text("下载原件")) == data
        self.ai_reading(self.engine)
        self.edit_tags(urlsplit(g.url).path)
        with self.test("小屏主导航逐个切换"):
            g.set_viewport_size({"width": 390, "height": 844})
            for path, heading in [
                ("/library", "博主列表"),
                ("/articles", "文章列表"),
                ("/tasks", "内容任务"),
                ("/settings", "配置导出"),
                ("/account", "修改密码"),
                ("/", "提交新任务"),
            ]:
                g.locator(f'nav a[href="{path}"]').click()
                expect(g.locator("main")).to_contain_text(heading)
                assert g.evaluate("document.documentElement.scrollWidth") <= 391
            self.shot("mobile-home")
        with self.test("退出后刷新保留登录门槛"):
            self.go("/account")
            self.stream_states([1])
            self.btn("退出登录").click()
            self.see("登录你的工作区")
            self.stream_states([2])
            g.reload()
            self.see("登录你的工作区")
            self.stream_states([])


def suite(url, password, out):
    import os

    results = []
    with sync_playwright() as pw:
        for engine in os.environ.get("UI_BROWSERS", "chromium,firefox,webkit").split(
            ","
        ):
            browser = getattr(pw, engine).launch()
            print(engine, browser.version, flush=True)
            try:
                run = Audit(browser, url, password, out, results, engine)
                try:
                    if engine == "chromium":
                        run.base_flows()
                        run.sources()
                        run.settings()
                        run.service_errors()
                        run.accounts()
                        run.robustness()
                        run.layout()
                        run.usability()
                        run.p1_regressions()
                        run.recovery()
                    else:
                        run.cross_browser()
                    run.log(
                        "浏览器未捕获异常",
                        not run.errors,
                        str(run.errors) if run.errors else "",
                    )
                except Exception as err:
                    run.log("流程中断", False, str(err)[:250])
                (out / f"{engine}-network.json").write_text(
                    json.dumps(run.requests, indent=2)
                )
            finally:
                browser.close()
            (out / "results.json").write_text(
                json.dumps(results, indent=2, ensure_ascii=False)
            )
    print("passed", sum(x["passed"] for x in results), "total", len(results))
    if any(not row["passed"] for row in results):
        raise SystemExit(1)
