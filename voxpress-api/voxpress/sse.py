from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import anyio
import asyncpg
from sqlalchemy import text
from sqlalchemy.engine import make_url

from voxpress.config import settings
from voxpress.db import engine
from voxpress.tenancy import event_channel

TaskEventKind = Literal["create", "update", "remove"]


@dataclass(slots=True)
class TaskEvent:
    kind: TaskEventKind
    task_id: str

    def sse(self, payload: dict) -> dict[str, str]:
        return {
            "event": f"task.{self.kind}",
            "data": json.dumps(payload, default=str, ensure_ascii=False),
        }


def _asyncpg_connect_args() -> dict:
    url = make_url(settings.db_url)
    return {
        "user": url.username,
        "password": url.password,
        "database": (url.database or "").lstrip("/"),
        "host": url.host or "127.0.0.1",
        "port": url.port or 5432,
    }


async def publish_task_event(kind: TaskEventKind, task_id: UUID | str) -> None:
    payload = json.dumps({"kind": kind, "task_id": str(task_id)}, ensure_ascii=False)
    async with engine.begin() as conn:
        await conn.execute(
            text("select pg_notify(:channel, :payload)"),
            {"channel": event_channel(), "payload": payload},
        )


TaskNotifications = asyncio.Queue[TaskEvent | None]


@asynccontextmanager
async def subscribe_task_events() -> AsyncIterator[TaskNotifications]:
    channel = event_channel()
    queue = TaskNotifications(maxsize=512)

    def _terminated(_: asyncpg.Connection) -> None:
        # A dead LISTEN connection must end the HTTP stream so EventSource
        # can reconnect and fetch a fresh snapshot.
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait(None)

    def _listener(_: asyncpg.Connection, __: int, ___: str, payload: str) -> None:
        try:
            data = json.loads(payload)
            event = TaskEvent(kind=data["kind"], task_id=str(data["task_id"]))
            queue.put_nowait(event)
        except Exception:
            return

    conn = await asyncpg.connect(**_asyncpg_connect_args(), timeout=5)
    try:
        conn.add_termination_listener(_terminated)
        await conn.add_listener(channel, _listener)
        yield queue
    finally:
        # A dedicated connection drops all LISTEN registrations on close, including
        # when setup failed. A separate UNLISTEN could itself fail before close.
        with anyio.CancelScope(shield=True):
            await conn.close(timeout=3)
