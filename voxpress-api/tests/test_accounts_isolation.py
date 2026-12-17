"""Real PostgreSQL isolation checks; only run against an explicit disposable test DB."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, text

from voxpress import auth
from voxpress.config import settings
from voxpress.db import engine, session_scope
from voxpress.models import Creator, Article, Task, TaskStageRun
from voxpress.tenancy import tenant_scope, current_tenant, event_channel
from voxpress.media_store import audio_object_key, TenantMediaStore
from voxpress.runtime_settings import (
    load_dashscope_runtime_settings,
    build_dashscope_runtime_settings,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.getenv("VOXPRESS_TEST_DATABASE"), reason="Requires disposable VOXPRESS_TEST_DATABASE"
    ),
]


async def test_anonymous_cannot_read_write_stream_or_export(accounts):
    app = accounts["app"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://testserver"
    ) as client:
        for path in [
            "/api/creators",
            "/api/articles",
            "/api/settings",
            "/api/tasks/export",
            "/api/tasks/stream",
            "/openapi.json",
            "/api/articles/share/s/aaaaaaaaaaaa",
            "/api/videos/same-video-id/media",
        ]:
            response = await client.get(path)
            assert response.status_code == 401, (path, response.text)
            assert response.headers["cache-control"] == "no-store"
        response = await client.post(
            "/api/resolve", json={"url": "https://www.douyin.com/user/test"}
        )
        assert response.status_code == 401
        assert (await client.get("/api/health")).json() == {"ok": True, "db": True}
    assert current_tenant() is None


async def test_cross_account_objects_and_settings_are_isolated(accounts):
    a, b = accounts["a"], accounts["b"]
    for client, name in [(a, "alice"), (b, "bob")]:
        response = await client.get("/api/creators")
        assert response.status_code == 200, response.text
        assert response.json()["total"] == 1
        assert response.json()["items"][0]["name"] == name
        articles = (await client.get("/api/articles")).json()
        assert articles["items"][0]["title"] == f"{name} article"
        assert (await client.get("/api/tasks")).json()["items"][0]["title_guess"] == f"{name} task"
    alice_article, alice_task = accounts["ids"]["alice"]
    for path in [f"/api/articles/{alice_article}", f"/api/tasks/{alice_task}"]:
        assert (
            await b.get(path, headers={"x-user-id": str(accounts["alice"].id)})
        ).status_code == 404
    assert (await b.delete(f"/api/articles/{alice_article}")).status_code == 404
    assert (await a.get(f"/api/articles/{alice_article}")).status_code == 200
    assert (
        await b.patch("/api/settings", json={"dashscope": {"api_key": "bob-new-secret"}})
    ).status_code == 200
    for tenant in [accounts["alice"], accounts["bob"]]:
        with tenant_scope(tenant):
            expected = "alice-secret" if tenant.username == "alice" else "bob-new-secret"
            assert (await load_dashscope_runtime_settings()).api_key == expected
            assert build_dashscope_runtime_settings(None).api_key == ""


async def test_task_export_matches_paginated_list_and_rerun_status(accounts):
    a = accounts["a"]
    original = accounts["ids"]["alice"][1]
    rerun, failed, queued, running = (uuid4() for _ in range(4))
    now = datetime.now(timezone.utc)
    with tenant_scope(accounts["alice"]):
        async with session_scope() as session:
            root = await session.get(Task, original)
            root.status = "failed"
            root.started_at = now - timedelta(days=10)
            for i, (task_id, status) in enumerate(
                [(rerun, "done"), (failed, "failed"), (queued, "queued"), (running, "running")]
            ):
                session.add(
                    Task(
                        id=task_id,
                        source_url=root.source_url,
                        title_guess="重跑,成功" if task_id == rerun else "其他任务",
                        stage="save" if task_id == rerun else "download",
                        status=status,
                        rerun_of_task_id=original if task_id == rerun else None,
                        trigger_kind="rerun" if task_id == rerun else "manual",
                        started_at=now - timedelta(minutes=5 - i),
                    )
                )
            await session.flush()
            session.add(TaskStageRun(task_id=original, stage="organize", model="test-model"))

    for filters, expected in [
        ({}, [running, queued, failed, rerun, original]),
        (
            {"status": "all", "sort": "total_tokens:asc"},
            sorted([original, rerun, failed, queued, running]),
        ),
        ({"status": "done", "sort": "started_at:asc"}, [original, rerun]),
        ({"status": "failed"}, [failed]),
        ({"status": "active"}, [running, queued]),
        ({"status": "queued"}, [queued]),
        ({"status": "done", "stage": "save", "model": "test-model"}, [original]),
        ({"status": "done", "since": "7d"}, [rerun]),
        ({"q": "重跑"}, [rerun]),
        ({"status": "failed", "stage": "save"}, []),
    ]:
        listed = []
        for offset in range(0, max(len(expected), 1), 2):
            page = await a.get("/api/tasks", params={**filters, "offset": offset, "limit": 2})
            assert page.status_code == 200, page.text
            assert page.json()["total"] == len(expected)
            listed.extend((item["id"], item["status"]) for item in page.json()["items"])
        assert [tid for tid, _ in listed] == list(map(str, expected)), filters
        if original in expected:
            assert (str(original), "done") in listed
        response = await a.get("/api/tasks/export", params=filters)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/csv")
        rows = csv.DictReader(io.StringIO(response.text))
        assert [(row["任务 ID"], row["状态"]) for row in rows] == listed, filters


async def test_concurrent_pool_reuse_and_commit_keep_workspace(accounts):
    async def check(tenant):
        with tenant_scope(tenant):
            async with session_scope() as session:
                assert (await session.get(Creator, 1)).name == tenant.username
                await session.commit()
                schema = await session.scalar(text("SELECT current_schema()"))
                assert schema == tenant.schema
                assert await session.scalar(select(Creator.name)) == tenant.username

    await asyncio.gather(
        *(check(accounts["alice"] if i % 2 else accounts["bob"]) for i in range(30))
    )
    assert current_tenant() is None
    with pytest.raises(RuntimeError, match="authenticated workspace"):
        async with session_scope():
            pass


async def test_csrf_and_password_revocation(accounts):
    a = accounts["a"]
    old_cookie = a.cookies.get(auth.cookie_name())
    response = await a.post(
        "/api/auth/password",
        headers={"x-csrf-token": ""},
        json={"current_password": "Alice-Password-123!", "new_password": "Alice-New-Password-456!"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "csrf_rejected"
    response = await a.post(
        "/api/auth/password",
        headers={"origin": "https://evil.invalid"},
        json={"current_password": "Alice-Password-123!", "new_password": "Alice-New-Password-456!"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "origin_rejected"
    response = await a.post(
        "/api/auth/password",
        json={"current_password": "Alice-Password-123!", "new_password": "Alice-New-Password-456!"},
    )
    assert response.status_code == 200, response.text
    assert not await auth.session_is_valid(auth.token_digest(old_cookie))
    assert "httponly" in response.headers["set-cookie"].lower()
    assert "secure" in response.headers["set-cookie"].lower()
    assert "samesite=lax" in response.headers["set-cookie"].lower()
    assert (await a.get("/api/creators")).status_code == 200
    a.headers["x-csrf-token"] = response.json()["csrf_token"]
    assert (await a.post("/api/auth/logout")).status_code == 204
    assert (await a.get("/api/creators")).status_code == 401


async def test_admin_creates_empty_workspace_and_disables_sessions(accounts):
    a, b = accounts["a"], accounts["b"]
    spec = {"username": "charlie", "display_name": "Charlie", "password": "Charlie-Initial-123!"}
    assert (await b.post("/api/auth/users", json=spec)).status_code == 403
    response = await a.post("/api/auth/users", json=spec)
    assert response.status_code == 201, response.text
    uid = response.json()["user"]["id"]
    c = await accounts["login"]("charlie", spec["password"])
    assert (await c.get("/api/creators")).status_code == 403
    response = await c.post(
        "/api/auth/password",
        json={"current_password": spec["password"], "new_password": "Charlie-Private-456!"},
    )
    assert response.status_code == 200, response.text
    c.headers["x-csrf-token"] = response.json()["csrf_token"]
    assert (await c.get("/api/creators")).json()["total"] == 0
    assert (await c.get("/api/articles")).json()["total"] == 0
    assert (await c.get("/api/tasks")).json()["total"] == 0
    config = (await c.get("/api/settings")).json()
    assert not config["dashscope"]["configured"]
    assert not config["oss"]["configured"]
    token = c.cookies.get(auth.cookie_name())
    assert (await a.patch(f"/api/auth/users/{uid}", json={"disabled": True})).status_code == 200
    assert not await auth.session_is_valid(auth.token_digest(token))
    assert (await c.get("/api/creators")).status_code == 401


async def test_media_exports_and_clients_use_separate_namespaces(accounts):
    from pathlib import Path

    a, b = accounts["a"], accounts["b"]
    paths = []
    keys = []
    channels = []
    stores = TenantMediaStore()
    instances = []
    for tenant in [accounts["alice"], accounts["bob"]]:
        with tenant_scope(tenant):
            paths.append(settings.tenant_audio_dir)
            keys.append(audio_object_key("same-video-id", Path("a.m4a")))
            channels.append(event_channel())
            instances.append(stores._client.__self__)
    assert paths[0] != paths[1] and keys[0] != keys[1] and channels[0] != channels[1]
    assert instances[0] is not instances[1]
    with tenant_scope(accounts["alice"]):
        root = settings.tenant_audio_dir.parent / "shares"
        root.mkdir(parents=True)
        (root / "aaaaaaaaaaaa.md").write_text("alice private export")
    assert (await a.get("/api/articles/share/s/aaaaaaaaaaaa")).text == "alice private export"
    assert (await b.get("/api/articles/share/s/aaaaaaaaaaaa")).status_code == 404


async def test_audit_does_not_contain_credentials(accounts):
    a = accounts["a"]
    response = await a.post(
        "/api/auth/users",
        json={"username": "david", "display_name": "David", "password": "David-SECRET-password!"},
    )
    assert response.status_code == 201, response.text
    async with engine.connect() as conn:
        rows = (await conn.execute(select(auth.audit_events))).mappings().all()
    serialized = json.dumps([dict(r) for r in rows], default=str)
    for secret in [
        "David-SECRET-password!",
        "Alice-Password-123!",
        a.cookies.get(auth.cookie_name()),
        a.headers["x-csrf-token"],
    ]:
        assert secret not in serialized
    created = [r for r in rows if r["path"] == "/api/auth/users" and r["status_code"] == 201]
    assert created and created[-1]["actor_id"] == accounts["alice"].id
    response = await accounts["b"].get("/api/auth/audit")
    assert all(r["actor_id"] == str(accounts["bob"].id) for r in response.json()["items"])


async def test_login_rate_limit_and_idle_expiry(accounts):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=accounts["app"]), base_url="https://testserver"
    ) as client:
        for _ in range(10):
            response = await client.post(
                "/api/auth/login", json={"username": "nobody", "password": "wrong"}
            )
            assert response.status_code == 401
        assert (
            await client.post("/api/auth/login", json={"username": "nobody", "password": "wrong"})
        ).status_code == 429
    token = accounts["b"].cookies.get(auth.cookie_name())
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE public.auth_sessions SET last_seen_at=now()-interval '2 hours' WHERE token_hash=:hash"
            ),
            {"hash": auth.token_digest(token)},
        )
    assert (await accounts["b"].get("/api/creators")).status_code == 401


async def test_real_notifications_do_not_cross_workspaces(accounts, monkeypatch):
    from voxpress import sse

    ready = {accounts[name].id: asyncio.Event() for name in ["alice", "bob"]}

    # Subscribe through the production generator. Readiness is observed in PostgreSQL,
    # not inferred from a fixed delay or a mocked notification transport.
    async def receive(tenant, subscribed):
        with tenant_scope(tenant):
            stream = sse.listen_task_events()
            pending = asyncio.create_task(anext(stream))
            try:
                for _ in range(200):
                    async with engine.connect() as connection:
                        active = await connection.scalar(
                            text(
                                "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                                "AND query ILIKE :query"
                            ),
                            {"query": f"LISTEN%{event_channel()}%"},
                        )
                    if active:
                        subscribed.set()
                        break
                    await asyncio.sleep(0.01)
                assert subscribed.is_set(), "Listener did not become ready"
                return await pending
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await stream.aclose()

    futures = {
        name: asyncio.create_task(receive(accounts[name], ready[accounts[name].id]))
        for name in ["alice", "bob"]
    }
    try:
        await asyncio.wait_for(asyncio.gather(*(r.wait() for r in ready.values())), 5)
        with tenant_scope(accounts["alice"]):
            await sse.publish_task_event("create", accounts["ids"]["alice"][1])
        assert (await asyncio.wait_for(futures["alice"], 3)).task_id == str(
            accounts["ids"]["alice"][1]
        )
        await asyncio.sleep(0.05)
        assert not futures["bob"].done()
        with tenant_scope(accounts["bob"]):
            await sse.publish_task_event("update", accounts["ids"]["bob"][1])
        assert (await asyncio.wait_for(futures["bob"], 3)).task_id == str(accounts["ids"]["bob"][1])
    finally:
        for future in futures.values():
            future.cancel()
        await asyncio.gather(*futures.values(), return_exceptions=True)


async def test_worker_claims_and_import_attribution_follow_owner(accounts, monkeypatch):
    from voxpress import worker
    from voxpress.task_store import claim_next_task
    from voxpress.tenancy import current_request_id

    async def save_creator(stage, task_id, lease_owner):
        tenant = current_tenant()
        async with session_scope() as session:
            task = await session.get(Task, task_id)
            assert task.requested_by_user_id == tenant.id
            assert task.origin_request_id == current_request_id()
            assert (
                await load_dashscope_runtime_settings(session=session)
            ).api_key == f"{tenant.username}-secret"
            session.add(
                Creator(
                    id=2,
                    platform="douyin",
                    external_id="new-video-author",
                    handle="new",
                    name=tenant.username,
                    import_method="video",
                )
            )

    monkeypatch.setattr(worker, "_run_claimed_task", save_creator)
    request_ids = {name: uuid4() for name in ["alice", "bob"]}
    for name in ["alice", "bob"]:
        with tenant_scope(accounts[name]):
            async with session_scope() as session:
                task = await session.get(Task, accounts["ids"][name][1])
                task.status = "queued"
                task.origin_request_id = request_ids[name]

    async def run(name):
        with tenant_scope(accounts[name]):
            claimed = await claim_next_task("save", worker_name=name)
            assert claimed.id == accounts["ids"][name][1]
            await worker._run_with_origin("save", claimed)
            async with session_scope() as session:
                creator = await session.get(Creator, 2)
                assert creator.imported_by_user_id == accounts[name].id
                assert creator.import_request_id == request_ids[name]

    await asyncio.gather(run("alice"), run("bob"))


async def test_share_writeback_and_exports_with_identical_ids(accounts):
    a, b = accounts["a"], accounts["b"]
    # The same video, article, task and exported filename exist in both schemas.
    article_id, task_id = accounts["ids"]["alice"]
    with tenant_scope(accounts["bob"]):
        async with session_scope() as s:
            bob_article, bob_task = accounts["ids"]["bob"]
            await s.delete(await s.get(Task, bob_task))
            await s.flush()
            article = await s.get(Article, bob_article)
            article.id = article_id
            article.content_md = "bob private text"
            await s.flush()
            s.add(
                Task(
                    id=task_id,
                    article_id=article_id,
                    creator_id=1,
                    video_id=article.video_id,
                    status="done",
                    stage="save",
                    source_url="bob-source",
                )
            )

    response = await a.post("/api/articles/share/claude", json={"article_ids": [str(article_id)]})
    assert response.status_code == 200, response.text
    share = response.json()
    assert "alice article" in (await a.get(share["download_url"])).text
    assert (await b.get(share["download_url"])).status_code == 404
    updates = {"articles": [{"id": str(article_id), "content_md": "alice revision"}]}
    assert (await b.post(share["writeback_url"], json=updates)).status_code == 404
    path = f"/api/articles/{article_id}/export.md"
    assert (await a.get(path)).text == "private text"
    assert (await b.get(path)).text == "bob private text"
    assert (await a.post(share["writeback_url"], json=updates)).json()["updated"] == 1
    for client, owner, content in [(a, "alice", "alice revision"), (b, "bob", "bob private text")]:
        md = await client.get(path)
        assert md.text == content and str(article_id) in md.headers["content-disposition"]
        rows = list(csv.DictReader(io.StringIO((await client.get("/api/tasks/export")).text)))
        assert [(r["任务 ID"], r["创作者"]) for r in rows] == [(str(task_id), owner)]
