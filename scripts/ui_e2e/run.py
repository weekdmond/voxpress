"""Run from repository root using uv run --project voxpress-api python scripts/ui_e2e/run.py."""

import asyncio
import getpass
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = Path(__file__).resolve()


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def postgres(base, env):
    # Always start our own cluster. Never fall back to a configured DB.
    number = port()
    password = secrets.token_hex(20)
    pwfile = base / "pgpass"
    pwfile.write_text(password)
    data = base / "data"
    user = getpass.getuser()
    env["VOXPRESS_DB_URL"] = (
        f"postgresql+asyncpg://{user}:{password}@127.0.0.1:{number}/ui_test"
    )
    subprocess.run(
        [
            "initdb",
            "-D",
            data,
            "--auth-local=trust",
            "--auth-host=scram-sha-256",
            "--pwfile",
            pwfile,
            "-E",
            "UTF8",
            "--locale=C",
        ],
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "pg_ctl",
            "-D",
            data,
            "-o",
            f"-h 127.0.0.1 -p {number} -k {base}",
            "-l",
            base / "pg.log",
            "-w",
            "start",
        ],
        env=env,
        check=True,
    )
    try:
        subprocess.run(
            ["createdb", "-h", base, "-p", str(number), "ui_test"], env=env, check=True
        )
        yield
    finally:
        subprocess.run(
            ["pg_ctl", "-D", data, "-m", "fast", "-w", "stop"], env=env, check=True
        )


def providers():
    # Replace external transport only. The UI must exercise the real routes and tenant middleware.
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    from voxpress.pipeline import youtube_ytdlp as yt
    from voxpress.pipeline.douyin_scraper import (
        ScrapedCreator,
        ScrapedUserPage,
        ScrapedVideo,
    )
    from voxpress.pipeline.protocols import TranscriptResult
    from voxpress.pipeline.runner import TaskRunner
    from voxpress.routers import resolve, settings

    from voxpress import creator_sync, youtube_sync

    now = datetime.now(timezone.utc)
    channel = yt.YouTubeChannelInfo(
        "UCabcdefghijklmnopqrstuv", "@lab", "光谱课堂", followers=100000, video_count=3
    )
    videos = [
        yt._video_from_info(
            dict(
                id=f"LabVideo00{i}",
                title=f"光谱练习第{i}课",
                duration=44 + i,
                view_count=200 + i,
                like_count=5 + i,
                timestamp=int(now.timestamp()) - 3600 * i,
            ),
            channel=channel,
        )
        for i in range(1, 4)
    ]
    yt._fetch_channel_videos_sync = lambda *a, **kw: (channel, videos)
    youtube_sync.fetch_channel_feed = AsyncMock(return_value=videos)

    def probe(url, *args, **kwargs):
        if "RateLimit00" in url or (args and "ui-rate-limit" in (args[0] or "")):
            raise yt.YouTubeExtractError(
                "YouTube 视频元数据读取失败，请求被限流（HTTP 429）"
            )
        return next((v for v in videos if v.external_id in url), videos[0])

    yt._probe_video_sync = probe

    def transcript(url, cookie_text=None, proxy_url=None):
        if "ui-subtitle-limit" in (cookie_text or ""):
            raise yt.YouTubeTranscriptError("字幕暂时限流（HTTP 429）")
        return TranscriptResult(
            [(0, "实验第一句"), (21, "实验第二句")], source="youtube_subtitle"
        )

    yt._fetch_transcript_sync = transcript
    from voxpress.pipeline.stub import StubLLM

    original_organize = StubLLM.organize
    failures = set()

    async def fail_once(self, **kwargs):
        text = kwargs.get("transcript", "")
        if text.startswith("UI_FAIL_ONCE") and text not in failures:
            failures.add(text)
            raise RuntimeError("模拟整理失败")
        return await original_organize(self, **kwargs)

    StubLLM.organize = fail_once
    orig = TaskRunner._extractor_for_task

    async def extractor(self, task):
        if await self._task_platform(task) == "youtube":
            return yt.YouTubeExtractor()
        return await orig(self, task)

    TaskRunner._extractor_for_task = extractor

    async def page(uid, **kwargs):
        creator = ScrapedCreator(
            uid, "镜头课", "@lens", "摄影案例", "上海", True, 1024, 2048, 2, None
        )
        works = [
            ScrapedVideo(
                str(7350000000000000000 + i),
                f"构图训练{i}",
                78,
                15,
                308,
                2,
                2,
                1,
                int(now.timestamp()) - i * 600,
                None,
                f"https://www.douyin.com/video/{7350000000000000000 + i}",
            )
            for i in (1, 2)
        ]
        return ScrapedUserPage(creator, works)

    settings.probe_creator_access = AsyncMock(return_value=("镜头课", "构图训练1"))
    resolve.fetch_creator_page = creator_sync.fetch_creator_page = (
        settings.fetch_creator_page
    ) = page


async def bootstrap():
    from sqlalchemy import text
    from voxpress.config import settings
    from voxpress.db import engine

    from voxpress import auth

    assert (
        settings.db_url.startswith("postgresql+asyncpg://")
        and "@127.0.0.1:" in settings.db_url
    )
    assert settings.db_url.endswith("/ui_test") and settings.pipeline == "stub"
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION pg_trgm WITH SCHEMA public"))
    await auth.ensure_control_schema()
    await auth.provision_user(
        "owner",
        "林老师",
        os.environ["UI_PASSWORD"],
        is_admin=True,
        must_change_password=False,
    )
    await seed_recovery(await auth.provision_user(
        "reviewer", "恢复测试", os.environ["UI_PASSWORD"], must_change_password=False
    ))
    await engine.dispose()


async def seed_recovery(tenant):
    from voxpress.db import session_scope
    from voxpress.models import Creator, Task, Video
    from voxpress.tenancy import tenant_scope

    with tenant_scope(tenant):
        async with session_scope() as s:
            creator = Creator(platform="youtube", external_id="lab", handle="@lab", name="光谱课堂")
            s.add(creator)
            await s.flush()
            for index, error in enumerate([
                "Requested format is not available", "SUCCESS_WITH_NO_VALID_FRAGMENT",
            ], 1):
                video = Video(
                    id=f"youtube:LabVideo00{index}", creator_id=creator.id, title=f"恢复样本{index}",
                    source_url=f"https://www.youtube.com/watch?v=LabVideo00{index}", duration_sec=45,
                )
                s.add(video)
                await s.flush()
                s.add(Task(
                    video_id=video.id, creator_id=creator.id, source_url=video.source_url,
                    title_guess=video.title, trigger_kind="auto", status="failed",
                    stage="transcribe", error=error, cost_pending=index == 1,
                ))


def server():
    import uvicorn
    from starlette.exceptions import HTTPException
    from starlette.staticfiles import StaticFiles
    from voxpress.main import app

    providers()
    static = StaticFiles(directory="dist", html=True)

    async def dispatch(scope, receive, send):
        if scope["type"] != "http" or scope["path"].startswith("/api/"):
            return await app(scope, receive, send)
        try:
            return await static(scope, receive, send)
        except HTTPException as e:
            if e.status_code != 404:
                raise
            return await static({**scope, "path": "/index.html"}, receive, send)

    uvicorn.run(
        dispatch, host="127.0.0.1", port=int(os.environ["UI_PORT"]), access_log=False
    )


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@contextmanager
def sandbox(out):
    with (
        tempfile.TemporaryDirectory(dir="/tmp", prefix="sfui-") as folder,
        ExitStack() as stack,
    ):
        base = Path(folder)
        env = {
            k: v
            for k, v in os.environ.items()
            if k in {"HOME", "PATH", "USER", "LANG", "TMPDIR", "VIRTUAL_ENV"}
        }
        number, password = port(), secrets.token_hex(14)
        url = f"http://127.0.0.1:{number}"
        env.update(
            UI_PASSWORD=password,
            UI_PORT=str(number),
            VITE_API_BASE="",
            VITE_SSE_BASE="",
            VITE_USE_MOCK="false",
            VITE_ENABLE_TWEAKS="false",
            VOXPRESS_PIPELINE="stub",
            VOXPRESS_AUTH_COOKIE_SECURE="false",
            VOXPRESS_CORS_ORIGINS=url,
            VOXPRESS_CREATOR_REFRESH_ENABLED="false",
            VOXPRESS_CREATOR_AUTO_TASK_ENABLED="false",
            VOXPRESS_WORKER_POLL_INTERVAL_MS="180",
            VOXPRESS_AUDIO_DIR=str(base / "audio"),
            VOXPRESS_VIDEO_DIR=str(base / "video"),
            PYTHONHASHSEED="7",
        )
        subprocess.run(
            ["npm", "run", "build", "--", "--outDir", str(base / "dist")],
            cwd=ROOT / "voxpress",
            env=env,
            check=True,
        )
        stack.enter_context(postgres(base, env))
        subprocess.run(
            [sys.executable, SCRIPT, "bootstrap"], cwd=base, env=env, check=True
        )
        for role in ["server", "worker"]:
            log = stack.enter_context((out / f"{role}.log").open("w"))
            proc = subprocess.Popen(
                [sys.executable, SCRIPT, role],
                cwd=base,
                env=env,
                stdout=log,
                stderr=log,
            )
            stack.callback(stop, proc)
        for _ in range(150):
            try:
                with urlopen(url + "/api/health", timeout=1) as res:
                    if res.status == 200:
                        break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError("API failed to start")
        yield url, password


if __name__ == "__main__":
    os.umask(0o077)
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    if mode in {"bootstrap", "worker", "server"}:
        # Subprocesses must use the cluster created by sandbox(), never local .env files.
        db = os.environ.get("VOXPRESS_DB_URL", "")
        if not (
            Path.cwd().name.startswith("sfui-")
            and (Path.cwd() / "data" / "postmaster.pid").exists()
            and "@127.0.0.1:" in db
            and db.endswith("/ui_test")
            and os.environ.get("VOXPRESS_PIPELINE") == "stub"
        ):
            raise SystemExit("Start the suite without subprocess options")

        def loopback_only(event, args):
            if (
                event == "socket.connect"
                and isinstance(args[1], tuple)
                and args[1][0] not in ("127.0.0.1", "::1")
            ):
                raise RuntimeError("Offline test cannot contact an external host")

        sys.addaudithook(loopback_only)
    if mode == "bootstrap":
        asyncio.run(bootstrap())
    elif mode == "server":
        server()
    elif mode == "worker":
        from voxpress.worker import main

        providers()
        main()
    else:
        out = Path(
            os.environ.get(
                "UI_RESULTS", ROOT / "screenshots" / time.strftime("ui-%Y%m%d-%H%M%S")
            )
        ).resolve()
        out.mkdir(parents=True, exist_ok=True)
        with sandbox(out) as (url, password):
            from flows import suite

            suite(url, password, out)
        if "Exception terminating connection" in (out / "server.log").read_text():
            raise SystemExit("Database connection cleanup failed. Check server.log")
