"""Exercise real ASGI disconnects and PostgreSQL checkouts on a disposable database."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, text, update
from sse_starlette.sse import AppStatus

from voxpress import sse
from voxpress.db import engine, session_scope
from voxpress.models import Task
from voxpress.tenancy import event_channel, tenant_scope


@pytest.fixture(autouse=True)
async def stop_sse_watcher(monkeypatch):
    # The server normally fires this signal once per process. Pytest closes
    # each event loop separately, so drain only that loop's new watcher.
    existing = asyncio.all_tasks()
    yield
    watchers = [
        task
        for task in asyncio.all_tasks() - existing
        if getattr(task.get_coro(), "__name__", "") == "_shutdown_watcher"
    ]
    if watchers:
        monkeypatch.setattr(AppStatus, "should_exit", True)
        await asyncio.wait_for(asyncio.gather(*watchers), 2)


@asynccontextmanager
async def open_stream(accounts, *, block_send=False):
    """Unlike HTTPX's buffered ASGI transport, allow disconnect at any await."""
    request = accounts["a"].build_request("GET", "/api/tasks/stream")
    scope = {
        "type": "http",
        "method": "GET",
        "scheme": "https",
        "path": request.url.path,
        "query_string": b"",
        "http_version": "1.1",
        "headers": [(k.lower(), v) for k, v in request.headers.raw],
    }
    disconnect = asyncio.Event()
    started = asyncio.Event()
    messages = asyncio.Queue()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            started.set()
            assert message["status"] == 200
        elif message.get("body") and not message["body"].startswith(b":"):
            messages.put_nowait(message["body"])
            if block_send:
                await asyncio.Event().wait()

    app = asyncio.create_task(accounts["app"](scope, receive, send))
    try:
        await asyncio.wait_for(started.wait(), 3)
        yield messages, app
    finally:
        disconnect.set()
        await asyncio.wait_for(app, 3)


async def wait_for_listener(tenant, count):
    with tenant_scope(tenant):
        pattern = f"LISTEN%{event_channel()}%"
    async with asyncio.timeout(3):
        while True:
            async with engine.connect() as conn:
                actual = await conn.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                        "AND query ILIKE :pattern"
                    ),
                    {"pattern": pattern},
                )
            if actual == count:
                return
            await asyncio.sleep(0.01)


async def test_snapshot_releases_pool_before_sending(accounts):
    with tenant_scope(accounts["alice"]):
        async with session_scope() as db:
            await db.execute(update(Task).values(status="running"))
    async with open_stream(accounts, block_send=True) as (messages, _):
        body = await asyncio.wait_for(messages.get(), 3)
        assert b"event: task.update" in body
        assert str(accounts["ids"]["alice"][1]).encode() in body
        assert engine.pool.checkedout() == 0
    await wait_for_listener(accounts["alice"], 0)


async def test_disconnect_during_snapshot_does_not_interrupt_pool_cleanup(accounts, caplog):
    reading = asyncio.Event()
    invalidated = []

    def delay_read(conn, cursor, statement, *args):
        if "from tasks" in statement.lower() and not reading.is_set():
            reading.set()
            cursor.execute("SELECT pg_sleep(0.08)")

    def invalidate(*args):
        invalidated.append(True)

    event.listen(engine.sync_engine, "before_cursor_execute", delay_read)
    event.listen(engine.sync_engine, "invalidate", invalidate)
    try:
        async with open_stream(accounts):
            await asyncio.wait_for(reading.wait(), 3)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", delay_read)
        event.remove(engine.sync_engine, "invalidate", invalidate)
    assert engine.pool.checkedout() == 0
    assert "Exception terminating connection" not in caplog.text
    assert not invalidated
    await wait_for_listener(accounts["alice"], 0)


@pytest.mark.parametrize("during_send", [False, True])
async def test_disconnect_releases_listen_connection(accounts, during_send):
    alice = accounts["alice"]
    async with open_stream(accounts, block_send=during_send) as (messages, _):
        await wait_for_listener(alice, 1)
        if during_send:
            with tenant_scope(alice):
                await sse.publish_task_event("remove", accounts["ids"]["alice"][1])
            assert b"event: task.remove" in await asyncio.wait_for(messages.get(), 3)
    await wait_for_listener(alice, 0)
    assert engine.pool.checkedout() == 0


async def test_events_stay_in_workspace_and_stop_on_logout(accounts):
    alice = accounts["alice"]
    task_id = accounts["ids"]["alice"][1]
    async with open_stream(accounts) as (messages, app):
        await wait_for_listener(alice, 1)
        with tenant_scope(accounts["bob"]):
            await sse.publish_task_event("remove", accounts["ids"]["bob"][1])
        with tenant_scope(alice):
            await sse.publish_task_event("update", task_id)
        body = await asyncio.wait_for(messages.get(), 3)
        assert b"event: task.update" in body
        payload = json.loads(body.split(b"data: ", 1)[1])
        assert payload["id"] == str(task_id)
        assert (await accounts["a"].post("/api/auth/logout")).is_success
        with tenant_scope(alice):
            await sse.publish_task_event("remove", task_id)
        await asyncio.wait_for(app, 3)
        assert messages.empty()
    await wait_for_listener(alice, 0)


async def test_repeated_stream_disconnects_leave_no_transactions(accounts, caplog):
    alice = accounts["alice"]

    async def connect_and_leave():
        async with open_stream(accounts):
            pass

    for _ in range(4):
        await asyncio.gather(*(connect_and_leave() for _ in range(5)))
        assert engine.pool.checkedout() == 0
        await wait_for_listener(alice, 0)
    async with engine.connect() as conn:
        idle = await conn.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                "AND state LIKE 'idle in transaction%'"
            )
        )
    assert idle == 0
    assert "Exception terminating connection" not in caplog.text
    assert (await accounts["a"].get("/api/tasks")).status_code == 200


async def test_failed_listen_closes_connection(accounts, monkeypatch):
    conn = AsyncMock(spec=sse.asyncpg.Connection)
    conn.add_listener.side_effect = RuntimeError("LISTEN failed")
    monkeypatch.setattr(sse.asyncpg, "connect", AsyncMock(return_value=conn))
    with tenant_scope(accounts["alice"]), pytest.raises(RuntimeError, match="LISTEN failed"):
        async with sse.subscribe_task_events():
            pytest.fail("A failed listener must not serve events")
    conn.close.assert_awaited_once()


async def test_lost_database_listener_ends_stream_for_browser_reconnect(accounts, monkeypatch):
    import asyncpg

    connections = []

    async def connect(**kwargs):
        conn = await asyncpg.connect(**kwargs)
        connections.append(conn)
        return conn

    monkeypatch.setattr(sse, "asyncpg", SimpleNamespace(connect=connect))
    alice = accounts["alice"]
    async with open_stream(accounts) as (_, app):
        await wait_for_listener(alice, 1)
        connections[0].terminate()
        done, _ = await asyncio.wait({app}, timeout=2)
        assert app in done
    async with open_stream(accounts) as (messages, _):
        with tenant_scope(alice):
            await sse.publish_task_event("remove", accounts["ids"]["alice"][1])
        assert b"event: task.remove" in await asyncio.wait_for(messages.get(), 3)
    await wait_for_listener(alice, 0)


async def test_logout_without_events_exits_on_next_session_check(accounts, monkeypatch):
    from voxpress.routers import tasks

    monkeypatch.setattr(tasks, "STREAM_SESSION_CHECK_SECONDS", 0.05)
    async with open_stream(accounts) as (_, app):
        await wait_for_listener(accounts["alice"], 1)
        assert (await accounts["a"].post("/api/auth/logout")).is_success
        await asyncio.wait_for(app, 2)
    await wait_for_listener(accounts["alice"], 0)
