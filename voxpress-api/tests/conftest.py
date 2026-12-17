"""Shared accounts on an explicitly designated disposable PostgreSQL database."""

import os
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text

from voxpress import auth
from voxpress.config import settings
from voxpress.db import engine, session_scope
from voxpress.main import create_app
from voxpress.models import Article, Creator, SettingEntry, Task, Video
from voxpress.tenancy import tenant_scope


@pytest_asyncio.fixture
async def accounts(monkeypatch, tmp_path):
    if not os.getenv("VOXPRESS_TEST_DATABASE"):
        pytest.skip("Requires disposable VOXPRESS_TEST_DATABASE")
    assert "voxpress_auth_test_" in settings.db_url, "Refusing to use a non-test database"
    monkeypatch.setattr(settings, "cors_origins", "https://testserver")
    monkeypatch.setattr(settings, "auth_cookie_secure", True)
    monkeypatch.setattr(settings, "audio_dir", tmp_path / "audio")
    monkeypatch.setattr(settings, "video_dir", tmp_path / "video")
    monkeypatch.setattr(settings, "dashscope_api_key", "ENV-OWNER-SECRET")
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public"))
    await auth.ensure_control_schema()
    alice = await auth.provision_user(
        "alice", "Alice", "Alice-Password-123!", is_admin=True, must_change_password=False
    )
    bob = await auth.provision_user("bob", "Bob", "Bob-Password-123!", must_change_password=False)
    ids = {}
    for tenant in [alice, bob]:
        with tenant_scope(tenant):
            async with session_scope() as session:
                c = Creator(
                    id=1,
                    platform="douyin",
                    external_id="same-platform-id",
                    handle="same-handle",
                    name=tenant.username,
                    verified=False,
                    followers=0,
                    total_likes=0,
                    video_count=1,
                )
                session.add(c)
                await session.flush()
                video = Video(
                    id="same-video-id",
                    creator_id=1,
                    title=f"{tenant.username} private video",
                    duration_sec=60,
                    source_url="https://www.douyin.com/video/123",
                    published_at=datetime.now(timezone.utc),
                )
                session.add(video)
                await session.flush()
                aid = uuid4()
                tid = uuid4()
                ids[tenant.username] = (aid, tid)
                session.add(
                    Article(
                        id=aid,
                        video_id=video.id,
                        creator_id=1,
                        title=f"{tenant.username} article",
                        summary="",
                        content_md="private text",
                        content_html="<p>private text</p>",
                        word_count=12,
                        published_at=datetime.now(timezone.utc),
                    )
                )
                await session.flush()
                session.add(
                    Task(
                        id=tid,
                        creator_id=1,
                        video_id=video.id,
                        article_id=aid,
                        source_url=video.source_url,
                        stage="save",
                        status="done",
                        title_guess=f"{tenant.username} task",
                    )
                )
                session.add(
                    SettingEntry(key="dashscope", value={"api_key": f"{tenant.username}-secret"})
                )
    app = create_app()
    clients = []

    async def login(username, password):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://testserver"
        )
        clients.append(client)
        response = await client.post(
            "/api/auth/login", json={"username": username, "password": password}
        )
        assert response.status_code == 200, response.text
        client.headers["x-csrf-token"] = response.json()["csrf_token"]
        client.headers["origin"] = "https://testserver"
        return client

    a = await login("alice", "Alice-Password-123!")
    b = await login("bob", "Bob-Password-123!")
    yield {
        "alice": alice,
        "bob": bob,
        "a": a,
        "b": b,
        "app": app,
        "ids": ids,
        "login": login,
        "tmp_path": tmp_path,
    }
    for client in clients:
        await client.aclose()
    async with engine.begin() as conn:
        rows = (await conn.execute(select(auth.users.c.id))).scalars().all()
        for uid in rows:
            await conn.execute(text(f'DROP SCHEMA "tenant_{uid.hex}" CASCADE'))
        await conn.run_sync(auth.control_metadata.drop_all)
    await engine.dispose()
