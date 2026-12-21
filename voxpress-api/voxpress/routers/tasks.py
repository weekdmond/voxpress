from __future__ import annotations

import asyncio
import csv
import io
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, Query, Request, Response
from sse_starlette.sse import EventSourceResponse
from sqlalchemy import Select, Text, case, cast, exists, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from voxpress.auth import session_is_valid
from voxpress.db import get_session
from voxpress.errors import CreatorStopped, InvalidUrl, TaskNotFound
from voxpress.local_sources import is_local, local_stage
from voxpress.models import Article, Creator, Task, TaskArtifact, TaskStageRun, Transcript, Video
from voxpress.schemas import (
    Page,
    TaskBatchIn,
    TaskCancelBatchIn,
    TaskCancelBatchOut,
    TaskCreateIn,
    TaskDetailOut,
    TaskOut,
    TaskRerunIn,
    TaskRerunOut,
    TaskSummaryOut,
)
from voxpress.sse import TaskEvent, TaskNotifications, subscribe_task_events
from voxpress.task_store import (
    ACTIVE_STATUSES,
    active_task_snapshot,
    build_task_detail_payload,
    build_task_payload,
    build_task_payloads,
    cancel_task as cancel_task_record,
    emit_task_create,
)
from voxpress.url_resolve import normalize_douyin_input

router = APIRouter(prefix="/api/tasks", tags=["tasks"])
STREAM_SESSION_CHECK_SECONDS = 20

RERUN_STAGE_PROGRESS = {
    "download": 0,
    "transcribe": 40,
    "correct": 58,
    "organize": 72,
    "save": 92,
}


async def _creator_is_stopped(s: AsyncSession, creator_id: int | None) -> bool:
    if creator_id is None:
        return False
    stopped_at = await s.scalar(
        select(Creator.processing_stopped_at).where(Creator.id == creator_id)
    )
    return stopped_at is not None


async def _ensure_creator_accepts_tasks(s: AsyncSession, creator_id: int | None) -> None:
    if creator_id is None:
        return
    row = await s.execute(
        select(Creator.name, Creator.processing_stopped_at).where(Creator.id == creator_id)
    )
    item = row.one_or_none()
    if item is None:
        return
    creator_name, stopped_at = item
    if stopped_at is not None:
        raise CreatorStopped(f"来源「{creator_name}」已暂停同步，请先恢复同步后再创建任务")


def _url_kind(url: str) -> str | None:
    url = normalize_douyin_input(url)
    if not url:
        return None
    if "v.douyin.com" in url:
        return "short"
    if "douyin.com/video/" in url:
        return "video"
    if "douyin.com/user/" in url:
        return "user"
    return None


def _local_now() -> datetime:
    return datetime.now().astimezone()


def _time_cutoff(value: str | None) -> datetime | None:
    if not value or value == "all":
        return None
    now = _local_now()
    if value == "1h":
        return now - timedelta(hours=1)
    if value == "24h":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if value == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if value == "7d":
        return now - timedelta(days=7)
    if value == "30d":
        return now - timedelta(days=30)
    return None


async def _create_task(
    s: AsyncSession,
    *,
    source_url: str,
    title_guess: str = "",
    creator_id: int | None = None,
    video_id: str | None = None,
    trigger_kind: str = "manual",
    rerun_of_task_id: UUID | None = None,
    resume_from_stage: str | None = None,
    stage: str = "download",
    progress: int = 0,
    detail: str | None = None,
) -> Task:
    await _ensure_creator_accepts_tasks(s, creator_id)
    task = Task(
        source_url=source_url,
        title_guess=title_guess,
        creator_id=creator_id,
        video_id=video_id,
        trigger_kind=trigger_kind,
        rerun_of_task_id=rerun_of_task_id,
        resume_from_stage=resume_from_stage,
        stage=stage,
        progress=progress,
        detail=detail,
    )
    s.add(task)
    await s.flush()
    return task


def _task_filters(
    *,
    stage: str | None,
    time_range: str | None,
    q: str | None,
    model: str | None,
) -> list[Any]:
    clauses: list[Any] = []
    if stage:
        clauses.append(Task.stage == stage)
    cutoff = _time_cutoff(time_range)
    if cutoff is not None:
        clauses.append(Task.started_at >= cutoff)
    if model:
        clauses.append(
            exists(
                select(TaskStageRun.id).where(
                    TaskStageRun.task_id == Task.id,
                    TaskStageRun.model == model,
                )
            )
        )
    if q:
        like = f"%{q.strip()}%"
        clauses.append(
            or_(
                cast(Task.id, Text).ilike(like),
                Task.title_guess.ilike(like),
                exists(select(Creator.id).where(Creator.id == Task.creator_id, Creator.name.ilike(like))),
                exists(
                    select(Article.id).where(
                        or_(Article.id == Task.article_id, Article.video_id == Task.video_id),
                        Article.title.ilike(like),
                    )
                ),
            )
        )
    return clauses


def _task_status_requires_effective_status(status: str | None) -> bool:
    return status in {"done", "failed"}


def _task_status_filter(raw_status, effective_status, requested_status: str | None):
    if not requested_status or requested_status == "all":
        return None
    if requested_status == "active":
        return raw_status.in_(ACTIVE_STATUSES)
    return effective_status == requested_status


def _task_status_candidate_clauses(status: str | None) -> list[Any]:
    if not status or status == "all":
        return []
    if status == "active":
        return [Task.status.in_(ACTIVE_STATUSES)]
    if status == "done":
        return [Task.status.in_(("done", "failed"))]
    if status == "failed":
        return [Task.status == "failed"]
    return [Task.status == status]


def _effective_task_status_select(clauses: list[Any], *, status: str | None = None):
    base = (
        select(
            Task.id.label("id"),
            Task.status.label("raw_status"),
        )
        .where(*clauses)
        .cte("task_base")
    )

    first_child = aliased(Task)
    descendants = (
        select(
            base.c.id.label("root_id"),
            first_child.id.label("id"),
            first_child.status.label("status"),
            first_child.started_at.label("started_at"),
        )
        .select_from(base.join(first_child, first_child.rerun_of_task_id == base.c.id))
        .cte("task_descendants", recursive=True)
    )

    next_child = aliased(Task)
    descendants = descendants.union_all(
        select(
            descendants.c.root_id,
            next_child.id,
            next_child.status,
            next_child.started_at,
        ).select_from(descendants.join(next_child, next_child.rerun_of_task_id == descendants.c.id))
    )

    ranked_descendants = (
        select(
            descendants.c.root_id,
            descendants.c.status.label("latest_status"),
            func.row_number()
            .over(
                partition_by=descendants.c.root_id,
                order_by=(
                    descendants.c.started_at.desc().nulls_last(),
                    descendants.c.id.desc(),
                ),
            )
            .label("rn"),
        )
        .subquery()
    )
    latest_descendant = (
        select(ranked_descendants.c.root_id, ranked_descendants.c.latest_status)
        .where(ranked_descendants.c.rn == 1)
        .subquery()
    )
    effective_status = case(
        (
            (base.c.raw_status == "failed") & (latest_descendant.c.latest_status == "done"),
            literal("done"),
        ),
        else_=base.c.raw_status,
    ).label("effective_status")
    stmt = (
        select(
            base.c.id,
            base.c.raw_status,
            effective_status,
        )
        .select_from(base.outerjoin(latest_descendant, latest_descendant.c.root_id == base.c.id))
    )
    status_filter = _task_status_filter(base.c.raw_status, effective_status, status)
    if status_filter is not None:
        stmt = stmt.where(status_filter)
    return stmt


def _task_sort_order(sort: str) -> list[Any]:
    sort = sort or "started_at:desc"
    field, _, direction = sort.partition(":")
    desc = direction != "asc"
    expr = {
        "started_at": Task.started_at,
        "elapsed_ms": Task.elapsed_ms,
        "total_tokens": Task.total_tokens,
        "cost_cny": Task.cost_cny,
    }.get(field, Task.started_at)
    return [expr.asc().nulls_last()] if not desc else [expr.desc().nulls_last(), Task.started_at.desc()]


def _task_list_queries(
    *,
    status: str | None,
    stage: str | None,
    time_range: str | None,
    q: str | None,
    model: str | None,
    sort: str,
) -> tuple[Select[tuple[UUID]], Select[tuple[int]]]:
    """Build the same ordered selection for paginated lists and full CSV exports."""
    clauses = _task_filters(stage=stage, time_range=time_range, q=q, model=model)
    clauses.extend(_task_status_candidate_clauses(status))
    if _task_status_requires_effective_status(status):
        filtered = _effective_task_status_select(clauses, status=status).subquery()
        ids = select(Task.id).join(filtered, filtered.c.id == Task.id)
        count = select(func.count()).select_from(filtered)
    else:
        ids = select(Task.id).where(*clauses)
        count = select(func.count()).select_from(Task).where(*clauses)
    return ids.order_by(*_task_sort_order(sort), Task.id), count


async def _resolve_rerun_stage(s: AsyncSession, task: Task, mode: str) -> str | None:
    if task.status in {"queued", "running"}:
        return None
    transcript_exists = False
    organized_ready = False
    if task.video_id:
        transcript_exists = (
            await s.scalar(select(Transcript.video_id).where(Transcript.video_id == task.video_id).limit(1))
        ) is not None
    if task.stage == "save":
        artifact = await s.get(TaskArtifact, task.id)
        organized_ready = bool(artifact and artifact.organized)

    if is_local(task.video_id, task.source_url):
        if mode == "resume" and task.status not in {"failed", "canceled"}:
            return None
        requested = {"organize": "organize", "resume": task.stage}.get(mode)
        if requested == "save" and not organized_ready:
            requested = "organize"
        return await local_stage(s, task.video_id, requested, enqueue=True)

    if mode == "full":
        return "download"
    if mode == "organize":
        return "organize" if transcript_exists else None
    if task.status not in {"failed", "canceled"}:
        return None
    if task.stage == "download":
        return "download"
    if not task.video_id:
        return "download"
    if task.stage == "transcribe":
        if task.asr_job and not task.asr_job.get("id"):
            return None  # Unknown POST outcome or already transferred to another task.
        return "transcribe"
    if task.stage == "correct":
        return "correct" if transcript_exists else "download"
    if task.stage == "organize":
        return "organize" if transcript_exists else "download"
    if task.stage == "save":
        if organized_ready:
            return "save"
        if transcript_exists:
            return "organize"
        return "download"
    return "download"


@router.get("", response_model=Page[TaskOut])
async def list_tasks(
    s: AsyncSession = Depends(get_session),
    status: str | None = Query(None),
    stage: str | None = Query(None),
    model: str | None = Query(None),
    time_range: str | None = Query(None),
    since: str | None = Query(None),
    q: str | None = Query(None),
    sort: str = Query("started_at:desc"),
    page: int = Query(1, ge=1),
    offset: int | None = Query(None, ge=0),
    limit: int = Query(20, ge=1, le=200),
) -> Page[TaskOut]:
    ids, count = _task_list_queries(
        status=status,
        stage=stage,
        time_range=time_range or since,
        q=q,
        model=model,
        sort=sort,
    )
    resolved_offset = offset if offset is not None else max(0, (page - 1) * limit)
    total = int(await s.scalar(count) or 0)
    task_ids = list((await s.scalars(ids.offset(resolved_offset).limit(limit))).all())
    payloads = await build_task_payloads(task_ids)
    payload_map = {item["id"]: item for item in payloads}
    ordered = [payload_map[str(task_id)] for task_id in task_ids if str(task_id) in payload_map]
    return Page(items=[TaskOut.model_validate(item) for item in ordered], cursor=None, total=total)


@router.get("/summary", response_model=TaskSummaryOut)
async def tasks_summary(
    s: AsyncSession = Depends(get_session),
    status: str | None = Query(None),
    stage: str | None = Query(None),
    model: str | None = Query(None),
    time_range: str | None = Query(None),
    since: str | None = Query(None),
    q: str | None = Query(None),
) -> TaskSummaryOut:
    clauses = _task_filters(
        stage=stage,
        time_range=time_range or since,
        q=q,
        model=model,
    )
    clauses.extend(_task_status_candidate_clauses(status))
    filtered_statuses = _effective_task_status_select(clauses, status=status).subquery()
    task_rows = (
        select(
            Task.id.label("id"),
            Task.started_at.label("started_at"),
            Task.cost_cny.label("cost_cny"),
            Task.cost_pending.label("cost_pending"),
            Task.total_tokens.label("total_tokens"),
            Task.elapsed_ms.label("elapsed_ms"),
            filtered_statuses.c.effective_status.label("effective_status"),
        )
        .join(filtered_statuses, filtered_statuses.c.id == Task.id)
        .subquery()
    )
    today_cutoff = _local_now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_tasks = int(
        await s.scalar(
            select(func.count()).select_from(task_rows).where(task_rows.c.started_at >= today_cutoff)
        )
        or 0
    )
    today_success = int(
        await s.scalar(
            select(func.count()).select_from(task_rows).where(
                task_rows.c.started_at >= today_cutoff,
                task_rows.c.effective_status == "done",
            )
        )
        or 0
    )
    today_failed = int(
        await s.scalar(
            select(func.count())
            .select_from(task_rows)
            .where(
                task_rows.c.started_at >= today_cutoff,
                task_rows.c.effective_status == "failed",
            )
        )
        or 0
    )
    denom = today_success + today_failed
    success_rate = round((today_success / denom) * 100, 1) if denom else 0.0
    subtotal, pending = (
        await s.execute(
            select(func.sum(task_rows.c.cost_cny), func.bool_or(task_rows.c.cost_pending)).where(
                task_rows.c.started_at >= today_cutoff
            )
        )
    ).one()
    total_cost = float(subtotal or 0)
    total_tokens = int(
        await s.scalar(
            select(func.coalesce(func.sum(task_rows.c.total_tokens), 0)).where(
                task_rows.c.started_at >= today_cutoff
            )
        )
        or 0
    )
    avg_elapsed = int(
        await s.scalar(
            select(func.coalesce(func.avg(task_rows.c.elapsed_ms), 0)).where(
                task_rows.c.started_at >= today_cutoff,
                task_rows.c.elapsed_ms.is_not(None),
            )
        )
        or 0
    )
    status_count_rows = (
        await s.execute(
            select(task_rows.c.effective_status, func.count())
            .select_from(task_rows)
            .group_by(task_rows.c.effective_status)
        )
    ).all()
    status_counts = {"running": 0, "queued": 0, "done": 0, "failed": 0, "canceled": 0}
    for effective_status, count in status_count_rows:
        if effective_status in status_counts:
            status_counts[effective_status] = int(count)
    status_counts["active"] = status_counts["running"] + status_counts["queued"]
    model_rows = (
        await s.execute(
            select(TaskStageRun.model, func.count(func.distinct(TaskStageRun.task_id)))
            .where(
                TaskStageRun.model.is_not(None),
                TaskStageRun.task_id.in_(select(filtered_statuses.c.id)),
            )
            .group_by(TaskStageRun.model)
        )
    ).all()
    return TaskSummaryOut(
        today_tasks=today_tasks,
        today_success_rate=success_rate,
        today_cost_cny=total_cost,
        today_cost_pending=bool(pending),
        today_total_tokens=total_tokens,
        avg_elapsed_ms=avg_elapsed,
        status_counts=status_counts,
        model_facets=[
            {"value": str(model_name), "count": int(count)}
            for model_name, count in sorted(model_rows, key=lambda row: (-int(row[1]), str(row[0])))
            if model_name
        ],
    )


@router.post("", response_model=TaskOut)
async def create_task(
    payload: TaskCreateIn, s: AsyncSession = Depends(get_session)
) -> TaskOut:
    url = normalize_douyin_input(payload.url)
    kind = _url_kind(url)
    if kind is None:
        raise InvalidUrl("链接无法识别或非抖音域名")
    if kind == "user":
        raise InvalidUrl("创作者主页请先用 /creators/resolve，再用 /tasks/batch 创建任务")
    task = await _create_task(s, source_url=url, trigger_kind="manual")
    await s.commit()
    await s.refresh(task)
    await emit_task_create(task.id)
    payload = await build_task_payload(task.id)
    assert payload is not None
    return TaskOut.model_validate(payload)


@router.post("/batch")
async def create_batch(payload: TaskBatchIn, s: AsyncSession = Depends(get_session)) -> dict:
    video_ids = payload.video_ids or []
    if not video_ids:
        raise InvalidUrl("video_ids 不能为空")
    await _ensure_creator_accepts_tasks(s, payload.creator_id)

    stmt = select(Video).where(Video.id.in_(video_ids))
    if payload.creator_id is not None:
        stmt = stmt.where(Video.creator_id == payload.creator_id)
    rows = (await s.scalars(stmt)).all()
    found = {v.id: v for v in rows}
    stopped_creator_ids = {
        int(creator_id)
        for creator_id, stopped_at in (
            await s.execute(
                select(Creator.id, Creator.processing_stopped_at).where(
                    Creator.id.in_({v.creator_id for v in rows})
                )
            )
        ).all()
        if stopped_at is not None
    }

    created: list[Task] = []
    for vid in video_ids:
        v = found.get(vid)
        if not v or v.creator_id in stopped_creator_ids or is_local(v.id, v.source_url):
            continue
        task = await _create_task(
            s,
            source_url=v.source_url,
            title_guess=v.title,
            creator_id=v.creator_id,
            video_id=v.id,
            trigger_kind="batch",
        )
        created.append(task)
    await s.commit()
    for t in created:
        await emit_task_create(t.id)
    return {"tasks": [TaskOut.model_validate(item).model_dump() for item in await build_task_payloads([t.id for t in created])]}


@router.post("/rerun", response_model=TaskRerunOut)
async def rerun_tasks(payload: TaskRerunIn, s: AsyncSession = Depends(get_session)) -> TaskRerunOut:
    rows = (
        await s.scalars(
            select(Task)
            .where(Task.id.in_(payload.task_ids))
            .order_by(Task.started_at.desc(), Task.id)
            .with_for_update()
        )
    ).all()
    task_map = {task.id: task for task in rows}
    created: list[UUID] = []
    skipped: list[UUID] = []
    for task_id in dict.fromkeys(payload.task_ids):
        task = task_map.get(task_id)
        if task is None:
            skipped.append(task_id)
            continue
        if await _creator_is_stopped(s, task.creator_id):
            skipped.append(task_id)
            continue
        rerun_stage = await _resolve_rerun_stage(s, task, payload.mode)
        if rerun_stage is None:
            skipped.append(task_id)
            continue
        next_task = await _create_task(
            s,
            source_url=task.source_url,
            title_guess=task.title_guess,
            creator_id=task.creator_id,
            video_id=task.video_id,
            trigger_kind="rerun",
            rerun_of_task_id=task.id,
            resume_from_stage=rerun_stage,
            stage=rerun_stage,
            progress=RERUN_STAGE_PROGRESS[rerun_stage],
            detail=(
                "等待重跑 · 从整理开始"
                if payload.mode == "organize"
                else "等待重跑 · 从失败步骤继续"
                if payload.mode == "resume"
                else "等待重跑 · 全链路"
            ),
        )
        if rerun_stage == "transcribe" and task.asr_job:
            next_task.asr_job = task.asr_job
            task.asr_job = {"continued_by": str(next_task.id)}
            next_task.detail = "等待续查已提交的百炼任务"
        if rerun_stage == "save":
            artifact = await s.get(TaskArtifact, task.id)
            if artifact and artifact.organized:
                s.add(TaskArtifact(task_id=next_task.id, organized=artifact.organized))
        created.append(next_task.id)
    await s.commit()
    for task_id in created:
        await emit_task_create(task_id)
    return TaskRerunOut(
        requested=len(payload.task_ids),
        processed=len(created),
        task_ids=created,
        skipped_ids=skipped,
    )


@router.post("/cancel", response_model=TaskCancelBatchOut)
async def cancel_tasks(payload: TaskCancelBatchIn, s: AsyncSession = Depends(get_session)) -> TaskCancelBatchOut:
    rows = (await s.scalars(select(Task).where(Task.id.in_(payload.task_ids)))).all()
    task_map = {task.id: task for task in rows}
    processed = 0
    skipped: list[UUID] = []
    for task_id in payload.task_ids:
        task = task_map.get(task_id)
        if task is None or task.status not in ACTIVE_STATUSES:
            skipped.append(task_id)
            continue
        await cancel_task_record(task_id)
        processed += 1
    return TaskCancelBatchOut(requested=len(payload.task_ids), processed=processed, skipped_ids=skipped)


@router.get("/export")
async def export_tasks(
    s: AsyncSession = Depends(get_session),
    status: str | None = Query(None),
    stage: str | None = Query(None),
    model: str | None = Query(None),
    time_range: str | None = Query(None),
    since: str | None = Query(None),
    q: str | None = Query(None),
    sort: str = Query("started_at:desc"),
) -> Response:
    ids, _ = _task_list_queries(
        status=status,
        stage=stage,
        time_range=time_range or since,
        q=q,
        model=model,
        sort=sort,
    )
    task_ids = list((await s.scalars(ids)).all())
    payloads = await build_task_payloads(task_ids)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "任务 ID",
            "状态",
            "阶段",
            "文章标题",
            "创作者",
            "触发方式",
            "开始",
            "结束",
            "耗时(ms)",
            "tokens",
            "成本(¥)",
            "错误信息",
            "费用状态",
            "重跑来源任务 ID",
        ]
    )
    for item in payloads:
        writer.writerow(
            [
                item["id"],
                item["status"],
                item["stage"],
                item.get("article_title") or item.get("title_guess") or "",
                item.get("creator_name") or "",
                item.get("trigger_kind") or "",
                item.get("started_at") or "",
                item.get("finished_at") or "",
                item.get("elapsed_ms") or 0,
                item.get("total_tokens") or 0,
                item.get("cost_cny") or 0,
                item.get("error") or "",
                "待核" if item.get("cost_pending") else "已估算",
                item.get("rerun_of_task_id") or "",
            ]
        )
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="voxpress-tasks.csv"'},
    )


async def _task_notifications() -> AsyncIterator[TaskNotifications]:
    # The request outlives the streaming response's cancellation scope, including
    # disconnects while its generator is suspended at a yield.
    async with subscribe_task_events() as notifications:
        yield notifications


@asynccontextmanager
async def _stream_read() -> AsyncIterator[None]:
    # AnyIO repeats cancellation at every await, including SQLAlchemy's cleanup.
    # Bound the read with a single asyncio timeout and never shield a network send.
    await anyio.lowlevel.checkpoint_if_cancelled()
    with anyio.CancelScope(shield=True):
        async with asyncio.timeout(10):
            yield
    await anyio.lowlevel.checkpoint_if_cancelled()


@router.get("/stream")
async def stream_tasks(
    request: Request,
    notifications: Annotated[TaskNotifications, Depends(_task_notifications, scope="request")],
) -> EventSourceResponse:
    token_hash = request.state.identity.token_hash

    async def event_gen():
        # Flush the stream even if there are no active tasks. Some browsers
        # wait for body bytes before firing open, otherwise delayed until ping.
        yield {"comment": "connected"}
        async with _stream_read():
            snapshot = await active_task_snapshot()
            if not await session_is_valid(token_hash):
                return
        for payload in snapshot:
            yield TaskEvent("update", payload["id"]).sse(payload)
        del snapshot

        while True:
            # EventSourceResponse owns the disconnect receiver. No detached
            # anext() task or second consumer of ASGI receive is needed.
            ev = None
            with anyio.move_on_after(STREAM_SESSION_CHECK_SECONDS) as wait:
                ev = await notifications.get()
            if ev is None and not wait.cancelled_caught:
                return
            async with _stream_read():
                if not await session_is_valid(token_hash):
                    return
                if ev is None:
                    continue
                payload = (
                    {"id": ev.task_id}
                    if ev.kind == "remove"
                    else await build_task_payload(ev.task_id)
                )
            if payload is not None:
                yield ev.sse(payload)

    return EventSourceResponse(event_gen(), ping=20)


@router.get("/{task_id}", response_model=TaskOut)
async def get_task(task_id: UUID) -> TaskOut:
    payload = await build_task_payload(task_id)
    if payload is None:
        raise TaskNotFound(f"task {task_id} not found")
    return TaskOut.model_validate(payload)


@router.get("/{task_id}/detail", response_model=TaskDetailOut)
async def get_task_detail(task_id: UUID) -> TaskDetailOut:
    payload = await build_task_detail_payload(task_id)
    if payload is None:
        raise TaskNotFound(f"task {task_id} not found")
    return TaskDetailOut.model_validate(payload)


@router.post("/{task_id}/cancel", response_model=TaskOut)
async def cancel_task(task_id: UUID) -> TaskOut:
    t = await cancel_task_record(task_id)
    if not t:
        raise TaskNotFound(f"task {task_id} not found")
    payload = await build_task_payload(task_id)
    if payload is None:
        payload = {
            "id": str(t.id),
            "source_url": t.source_url,
            "title_guess": t.title_guess,
            "creator_id": t.creator_id,
            "creator_name": None,
            "creator_initial": None,
            "stage": t.stage,
            "status": t.status,
            "progress": t.progress,
            "eta_sec": t.eta_sec,
            "detail": t.detail,
            "article_id": str(t.article_id) if t.article_id else None,
            "duration_sec": 0,
            "error": t.error,
            "started_at": t.started_at,
            "updated_at": t.updated_at,
            "finished_at": t.finished_at,
        }
    return TaskOut.model_validate(payload)


# Export router alias for main.py
_ = Annotated  # keep import
