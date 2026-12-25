"""Douyin page reader. No shared browser or per-account data in global state."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress

from voxpress.config import settings
from voxpress.douyin_access import DouyinIssue, ScrapeError
from voxpress.pipeline.douyin_web import MAX_OUTPUT, READER_READY, browse
from voxpress.tenancy import require_tenant

# Cap the local Chromium footprint across this process's tenants.
_slots = asyncio.Semaphore(2)
_QUEUE_TIMEOUT = 15
_SLOT_DELAYS = (0, 0.25, 0.5, 1, 2, 2, 2)


async def _request(payload: dict) -> dict:
    path = settings.douyin_browser_socket
    if path is None:
        return await browse(payload)
    # systemd can drop connections at MaxConnections, including while a
    # previous instance exits. Only retry before handing over any credentials.
    for delay in _SLOT_DELAYS:
        if delay:
            await asyncio.sleep(delay)
        reader, writer = await asyncio.open_unix_connection(path, limit=MAX_OUTPUT)
        try:
            try:
                ready = await asyncio.wait_for(reader.readline(), 4)
            except TimeoutError:
                stage = "detail" if payload["mode"] == "video" else "profile"
                raise ScrapeError(DouyinIssue(stage=stage, reason="browser_busy")) from None
            except ConnectionResetError:
                continue
            if not ready:
                continue
            if ready != READER_READY:
                raise ValueError("Unexpected browser handshake")
            writer.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
            data = await reader.readline()
            if not data or len(data) > MAX_OUTPUT + 1:
                raise ValueError("Empty or oversized browser response")
            return json.loads(data)
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
    stage = "detail" if payload["mode"] == "video" else "profile"
    raise ScrapeError(DouyinIssue(stage=stage, reason="browser_busy"))


async def read_page(mode: str, target: str, cookie: str, limit: int | None = 1) -> dict:
    require_tenant()
    stage = "detail" if mode == "video" else "profile"
    # The home page, deep link and response may take up to 12 + 15 + 24 s,
    # before browser startup and the socket handshake.
    timeout = 480 if limit is None else 65
    try:
        try:
            await asyncio.wait_for(_slots.acquire(), _QUEUE_TIMEOUT)
        except TimeoutError:
            raise ScrapeError(DouyinIssue(stage=stage, reason="browser_busy")) from None
        try:
            async with asyncio.timeout(timeout):
                payload = await _request(dict(mode=mode, target=target, cookie=cookie, limit=limit))
        finally:
            _slots.release()
        if not isinstance(payload, dict):
            raise ValueError("Unexpected browser response")
        if payload.get("issue"):
            issue = DouyinIssue.model_validate(payload["issue"])
            if not (mode == "user" and payload.get("user") and payload.get("aweme_list")):
                raise ScrapeError(issue)
        return payload
    except TimeoutError:
        raise ScrapeError(DouyinIssue(stage=stage, reason="timeout")) from None
    except (OSError, ValueError):
        raise ScrapeError(DouyinIssue(stage=stage, reason="browser_unavailable")) from None
