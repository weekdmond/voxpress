from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select

from voxpress.config import settings
from voxpress.creator_sync import fetch_creator_page, load_cookie_text, upsert_scraped_page
from voxpress.db import session_scope
from voxpress.models import Creator
from voxpress.pipeline.douyin_scraper import ScrapeError
from voxpress.system_job_store import (
    SystemJobAlreadyRunning,
    finish_system_job_run,
    start_system_job_run,
    system_job_heartbeat,
)

logger = logging.getLogger(__name__)
_background_runs: set[asyncio.Task[None]] = set()


class CreatorBackfillNotFound(Exception):
    pass


class CreatorBackfillStopped(Exception):
    pass


@dataclass(frozen=True)
class CreatorBackfillTarget:
    creator_id: int
    platform: str
    sec_uid: str
    name: str
    listed_video_count: int
    cookie_text: str | None


async def _load_target(creator_id: int) -> CreatorBackfillTarget:
    async with session_scope() as s:
        creator = await s.scalar(
            select(Creator).where(Creator.id == creator_id).limit(1)
        )
        if creator is None or creator.platform == "local":
            raise CreatorBackfillNotFound(str(creator_id))
        if creator.processing_stopped_at is not None:
            raise CreatorBackfillStopped(creator.name)
        cookie_text = await load_cookie_text(s)
        return CreatorBackfillTarget(
            creator_id=creator.id,
            platform=creator.platform,
            sec_uid=creator.external_id,
            name=creator.name,
            listed_video_count=creator.video_count,
            cookie_text=cookie_text,
        )


def _scope(target: CreatorBackfillTarget) -> str:
    return f"{target.name} · 全量作品"


def _detail(trigger_kind: str, target: CreatorBackfillTarget) -> str:
    prefix = "首次导入后自动补齐" if trigger_kind == "auto" else "手动补齐博主作品"
    return f"{prefix} · 主页标注 {target.listed_video_count} 条"


async def _is_creator_stopped(creator_id: int) -> bool:
    async with session_scope() as s:
        stopped_at = await s.scalar(
            select(Creator.processing_stopped_at).where(Creator.id == creator_id)
        )
    return stopped_at is not None


async def _execute_run(run_id: UUID, target: CreatorBackfillTarget) -> None:
    try:
        if await _is_creator_stopped(target.creator_id):
            await finish_system_job_run(
                run_id,
                status="skipped",
                detail=f"补齐 {target.name} 已跳过 · 来源已暂停同步",
                total_items=target.listed_video_count,
                skipped_items=target.listed_video_count,
            )
            return
        if target.platform == "youtube":
            from voxpress.youtube_sync import sync_youtube_channel_by_id

            async with system_job_heartbeat(run_id):
                _creator, processed, _task_ids = await sync_youtube_channel_by_id(
                    target.sec_uid,
                    max_videos=None,
                    prune_missing=True,
                )
            total = max(target.listed_video_count, processed)
            await finish_system_job_run(
                run_id,
                status="done",
                detail=f"补齐 {target.name} · 已入库 {processed}/{total} 条视频",
                total_items=total,
                processed_items=processed,
                skipped_items=max(0, total - processed),
            )
            return

        if not target.cookie_text or not target.cookie_text.strip():
            await finish_system_job_run(
                run_id,
                status="skipped",
                detail="未导入抖音 Cookie，无法补齐来源作品",
                total_items=target.listed_video_count,
                skipped_items=target.listed_video_count,
            )
            return

        async with system_job_heartbeat(run_id):
            page = await fetch_creator_page(
                target.sec_uid,
                cookie_text=target.cookie_text,
                max_videos=None,
            )
            if await _is_creator_stopped(target.creator_id):
                await finish_system_job_run(
                    run_id,
                    status="skipped",
                    detail=f"补齐 {target.name} 已跳过 · 来源已暂停同步",
                    total_items=target.listed_video_count,
                    skipped_items=target.listed_video_count,
                )
                return
            async with session_scope() as s:
                # Douyin's web list can omit recent or restricted works even
                # when the profile count says they exist. Backfill must not
                # treat omitted rows as deleted content.
                await upsert_scraped_page(s, page, prune_missing=False)

        total = max(page.creator.video_count or 0, target.listed_video_count or 0, len(page.videos))
        processed = len(page.videos)
        skipped = max(0, total - processed)
        status = "done" if page.complete else "failed"
        detail = _douyin_backfill_detail(page.creator.name, processed=processed, total=total, complete=page.complete)
        if not page.complete:
            detail = f"{detail} · 抓取中途失败，保留已入库部分"
        await finish_system_job_run(
            run_id,
            status=status,
            detail=detail,
            total_items=total,
            processed_items=processed,
            skipped_items=skipped,
        )
        logger.info(
            "creator backfill finished: creator_id=%s processed=%s total=%s complete=%s",
            target.creator_id,
            processed,
            total,
            page.complete,
        )
    except asyncio.CancelledError:
        await finish_system_job_run(
            run_id,
            status="skipped",
            detail="补齐任务被取消",
            total_items=target.listed_video_count,
        )
        raise
    except ScrapeError as exc:
        await finish_system_job_run(
            run_id,
            status="failed",
            detail=f"补齐 {target.name} 失败",
            error=str(exc),
            total_items=target.listed_video_count,
        )
    except Exception as exc:
        logger.exception("creator backfill crashed: creator_id=%s", target.creator_id)
        await finish_system_job_run(
            run_id,
            status="failed",
            detail=f"补齐 {target.name} 异常退出",
            error=str(exc),
            total_items=target.listed_video_count,
        )


async def start_creator_backfill_run(
    *,
    creator_id: int,
    trigger_kind: str = "manual",
    background: bool = False,
) -> UUID:
    target = await _load_target(creator_id)
    run_id = await start_system_job_run(
        job_key="creator_backfill",
        job_name="博主作品补齐",
        trigger_kind=trigger_kind,
        scope=_scope(target),
        detail=_detail(trigger_kind, target),
    )
    if background:
        task = asyncio.create_task(
            _execute_run(run_id, target),
            name=f"creator-backfill:{creator_id}:{run_id}",
        )
        _background_runs.add(task)
        task.add_done_callback(_background_runs.discard)
        return run_id
    await _execute_run(run_id, target)
    return run_id


def schedule_creator_backfill_retry(
    *,
    creator_id: int,
    trigger_kind: str = "auto",
) -> None:
    task = asyncio.create_task(
        _retry_start_creator_backfill_run(creator_id=creator_id, trigger_kind=trigger_kind),
        name=f"creator-backfill-retry:{creator_id}",
    )
    _background_runs.add(task)
    task.add_done_callback(_background_runs.discard)


async def _retry_start_creator_backfill_run(
    *,
    creator_id: int,
    trigger_kind: str,
) -> None:
    attempts = settings.creator_backfill_retry_attempts
    interval = settings.creator_backfill_retry_interval_sec
    for attempt in range(1, attempts + 1):
        await asyncio.sleep(interval)
        try:
            run_id = await start_creator_backfill_run(
                creator_id=creator_id,
                trigger_kind=trigger_kind,
                background=True,
            )
        except SystemJobAlreadyRunning:
            logger.info(
                "creator backfill retry waiting: creator_id=%s attempt=%s/%s",
                creator_id,
                attempt,
                attempts,
            )
            continue
        except CreatorBackfillNotFound:
            logger.info("creator backfill retry cancelled: creator_id=%s not found", creator_id)
            return
        except CreatorBackfillStopped:
            logger.info("creator backfill retry cancelled: creator_id=%s stopped", creator_id)
            return
        logger.info("creator backfill retry started: creator_id=%s run_id=%s", creator_id, run_id)
        return
    logger.warning("creator backfill retry exhausted: creator_id=%s attempts=%s", creator_id, attempts)


def _douyin_backfill_detail(name: str, *, processed: int, total: int, complete: bool) -> str:
    detail = f"补齐 {name} · 已入库 {processed}/{total} 条视频"
    missing = max(0, total - processed)
    if complete and missing:
        detail = f"{detail} · 抖音接口未返回 {missing} 条，已保留库内已有作品"
    return detail


async def cancel_background_backfills() -> None:
    for task in list(_background_runs):
        task.cancel()
    for task in list(_background_runs):
        with suppress(asyncio.CancelledError):
            await task
