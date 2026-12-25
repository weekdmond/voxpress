from __future__ import annotations

from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select

from voxpress.config import settings
from voxpress.db import session_scope
from voxpress.failures import needs_asr_review
from voxpress.models import Article, Creator, Task, TaskArtifact, TaskStageRun, Transcript, Video
from voxpress.schemas import first_grapheme
from voxpress.sse import publish_task_event
from voxpress.task_status import load_effective_status_map
from voxpress.task_metrics import merge_usage

ACTIVE_STATUSES = ("queued", "running")
STAGE_SEQUENCE = ("download", "transcribe", "correct", "organize", "save")
PRIMARY_MODEL_STAGE_PRIORITY = ("organize", "correct", "transcribe")


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _elapsed_ms(task: Task) -> int | None:
    if task.elapsed_ms is not None:
        return int(task.elapsed_ms)
    if task.finished_at and task.started_at:
        return max(0, int((task.finished_at - task.started_at).total_seconds() * 1000))
    return None


@dataclass(slots=True)
class ClaimedTask:
    id: UUID
    stage: str
    lease_owner: str
    origin_request_id: UUID | None = None


async def _load_video(s, task: Task) -> Video | None:
    if task.video_id:
        video = await s.get(Video, task.video_id)
        if video is not None:
            return video
    return await s.scalar(
        select(Video).where(Video.source_url == task.source_url).order_by(Video.updated_at.desc()).limit(1)
    )


async def _load_article(s, task: Task, video: Video | None) -> Article | None:
    if task.article_id:
        article = await s.get(Article, task.article_id)
        if article is not None:
            return article
    if video is None:
        return None
    return await s.scalar(select(Article).where(Article.video_id == video.id).limit(1))


def _run_usage(run: TaskStageRun) -> dict[str, int | float]:
    return {
        "cost_pending": bool(run.cost_pending),
        "input_tokens": int(run.input_tokens or 0),
        "output_tokens": int(run.output_tokens or 0),
        "total_tokens": int(run.total_tokens or 0),
        "cost_cny": float(run.cost_cny or 0.0),
    }


def _serialize_stage_run(run: TaskStageRun) -> dict[str, Any]:
    return {
        "stage": run.stage,
        "attempt": run.attempt,
        "status": run.status,
        "provider": run.provider,
        "model": run.model,
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "duration_ms": run.duration_ms,
        **_run_usage(run),
        "detail": run.detail,
        "error": run.error,
    }


def _pick_primary_model(runs: list[TaskStageRun]) -> str | None:
    run_map = {run.stage: run.model for run in runs if run.model}
    for stage in PRIMARY_MODEL_STAGE_PRIORITY:
        if run_map.get(stage):
            return run_map[stage]
    for run in runs:
        if run.model:
            return run.model
    return None


async def _build_task_payload_from_session(
    s,
    task: Task,
    *,
    include_stage_runs: bool = False,
) -> dict[str, Any]:
    effective_statuses = await load_effective_status_map(s, [task])
    creator = await s.get(Creator, task.creator_id) if task.creator_id else None
    video = await _load_video(s, task)
    article = await _load_article(s, task, video)
    runs = (
        list(
            (
                await s.scalars(
                    select(TaskStageRun)
                    .where(TaskStageRun.task_id == task.id)
                    .order_by(TaskStageRun.started_at.asc().nulls_last(), TaskStageRun.stage.asc())
                )
            ).all()
        )
        if include_stage_runs
        else list(
            (
                await s.scalars(
                    select(TaskStageRun)
                    .where(TaskStageRun.task_id == task.id)
                    .order_by(TaskStageRun.started_at.asc().nulls_last(), TaskStageRun.stage.asc())
                )
            ).all()
        )
    )
    payload = {
        "id": str(task.id),
        "source_url": task.source_url,
        "title_guess": task.title_guess,
        "creator_id": task.creator_id,
        "creator_name": creator.name if creator else None,
        "creator_initial": first_grapheme(creator.name) if creator else None,
        "stage": task.stage,
        "status": effective_statuses.get(task.id, task.status),
        "progress": task.progress,
        "eta_sec": task.eta_sec,
        "detail": task.detail,
        "article_id": str(task.article_id) if task.article_id else (str(article.id) if article else None),
        "article_title": article.title if article else None,
        "duration_sec": int(video.duration_sec or 0) if video else 0,
        "cover_url": (video.cover_url if video else None),
        "error": task.error,
        "trigger_kind": task.trigger_kind,
        "rerun_of_task_id": str(task.rerun_of_task_id) if task.rerun_of_task_id else None,
        "resume_from_stage": task.resume_from_stage,
        "primary_model": _pick_primary_model(runs),
        "models": list(dict.fromkeys(run.model for run in runs if run.model)),
        "elapsed_ms": _elapsed_ms(task),
        "input_tokens": int(task.input_tokens or 0),
        "output_tokens": int(task.output_tokens or 0),
        "total_tokens": int(task.total_tokens or 0),
        "cost_cny": float(task.cost_cny or 0.0),
        "cost_pending": task.cost_pending,
        "started_at": _iso(task.started_at),
        "updated_at": _iso(task.updated_at),
        "finished_at": _iso(task.finished_at),
    }
    if include_stage_runs:
        payload["stage_runs"] = [_serialize_stage_run(run) for run in runs]
    return payload


async def _build_task_payloads_from_session(
    s,
    tasks: list[Task],
    *,
    include_stage_runs: bool = False,
) -> list[dict[str, Any]]:
    if not tasks:
        return []

    task_ids = [task.id for task in tasks]
    creator_ids = {task.creator_id for task in tasks if task.creator_id is not None}
    explicit_video_ids = {task.video_id for task in tasks if task.video_id}
    fallback_source_urls = {task.source_url for task in tasks if not task.video_id}
    explicit_article_ids = {task.article_id for task in tasks if task.article_id is not None}

    creators = {
        creator.id: creator
        for creator in (
            (await s.scalars(select(Creator).where(Creator.id.in_(creator_ids)))).all() if creator_ids else []
        )
    }

    videos_by_id = {
        video.id: video
        for video in (
            (await s.scalars(select(Video).where(Video.id.in_(explicit_video_ids)))).all() if explicit_video_ids else []
        )
    }
    videos_by_source: dict[str, Video] = {}
    if fallback_source_urls:
        rows = (
            await s.scalars(
                select(Video)
                .where(Video.source_url.in_(fallback_source_urls))
                .order_by(Video.updated_at.desc())
            )
        ).all()
        for video in rows:
            videos_by_source.setdefault(video.source_url, video)

    resolved_videos = []
    for task in tasks:
        video = videos_by_id.get(task.video_id) if task.video_id else None
        if video is None:
            video = videos_by_source.get(task.source_url)
        if video is not None:
            resolved_videos.append(video)
    resolved_video_ids = {video.id for video in resolved_videos}

    articles_by_id = {
        article.id: article
        for article in (
            (await s.scalars(select(Article).where(Article.id.in_(explicit_article_ids)))).all()
            if explicit_article_ids
            else []
        )
    }
    articles_by_video = {
        article.video_id: article
        for article in (
            (await s.scalars(select(Article).where(Article.video_id.in_(resolved_video_ids)))).all()
            if resolved_video_ids
            else []
        )
    }

    runs_by_task: dict[UUID, list[TaskStageRun]] = defaultdict(list)
    runs = (
        await s.scalars(
            select(TaskStageRun)
            .where(TaskStageRun.task_id.in_(task_ids))
            .order_by(TaskStageRun.started_at.asc().nulls_last(), TaskStageRun.stage.asc())
        )
    ).all()
    for run in runs:
        runs_by_task[run.task_id].append(run)
    effective_statuses = await load_effective_status_map(s, tasks)

    payloads: list[dict[str, Any]] = []
    for task in tasks:
        creator = creators.get(task.creator_id) if task.creator_id is not None else None
        video = videos_by_id.get(task.video_id) if task.video_id else None
        if video is None:
            video = videos_by_source.get(task.source_url)
        article = articles_by_id.get(task.article_id) if task.article_id is not None else None
        if article is None and video is not None:
            article = articles_by_video.get(video.id)
        task_runs = runs_by_task.get(task.id, [])
        payload = {
            "id": str(task.id),
            "source_url": task.source_url,
            "title_guess": task.title_guess,
            "creator_id": task.creator_id,
            "creator_name": creator.name if creator else None,
            "creator_initial": first_grapheme(creator.name) if creator else None,
            "stage": task.stage,
            "status": effective_statuses.get(task.id, task.status),
            "progress": task.progress,
            "eta_sec": task.eta_sec,
            "detail": task.detail,
            "article_id": str(task.article_id) if task.article_id else (str(article.id) if article else None),
            "article_title": article.title if article else None,
            "duration_sec": int(video.duration_sec or 0) if video else 0,
            "cover_url": video.cover_url if video else None,
            "error": task.error,
            "trigger_kind": task.trigger_kind,
            "rerun_of_task_id": str(task.rerun_of_task_id) if task.rerun_of_task_id else None,
            "resume_from_stage": task.resume_from_stage,
            "primary_model": _pick_primary_model(task_runs),
            "models": list(dict.fromkeys(run.model for run in task_runs if run.model)),
            "elapsed_ms": _elapsed_ms(task),
            "input_tokens": int(task.input_tokens or 0),
            "output_tokens": int(task.output_tokens or 0),
            "total_tokens": int(task.total_tokens or 0),
            "cost_cny": float(task.cost_cny or 0.0),
            "cost_pending": task.cost_pending,
            "started_at": _iso(task.started_at),
            "updated_at": _iso(task.updated_at),
            "finished_at": _iso(task.finished_at),
        }
        if include_stage_runs:
            payload["stage_runs"] = [_serialize_stage_run(run) for run in task_runs]
        payloads.append(payload)
    return payloads


async def active_task_snapshot() -> list[dict[str, Any]]:
    """Release the read transaction before sending any task payloads."""
    async with session_scope() as s:
        rows = await s.scalars(
            select(Task).where(Task.status.in_(ACTIVE_STATUSES)).order_by(Task.started_at.asc())
        )
        return await _build_task_payloads_from_session(s, list(rows))


async def build_task_payload(task_id: UUID | str) -> dict[str, Any] | None:
    async with session_scope() as s:
        task = await s.get(Task, task_id)
        if task is None:
            return None
        payloads = await _build_task_payloads_from_session(s, [task])
        return payloads[0] if payloads else None


async def build_task_payloads(task_ids: list[UUID | str]) -> list[dict[str, Any]]:
    async with session_scope() as s:
        tasks = list((await s.scalars(select(Task).where(Task.id.in_(task_ids)))).all())
        task_map = {task.id: task for task in tasks}
        ordered = [task_map[task_id] for task_id in task_ids if task_id in task_map]
        return await _build_task_payloads_from_session(s, ordered)


async def build_task_detail_payload(task_id: UUID | str) -> dict[str, Any] | None:
    async with session_scope() as s:
        task = await s.get(Task, task_id)
        if task is None:
            return None
        payloads = await _build_task_payloads_from_session(s, [task], include_stage_runs=True)
        if not payloads:
            return None
        payload = payloads[0]
        payload["available_rerun_modes"] = await available_rerun_modes(task.id, session=s)
        return payload


async def emit_task_update(task_id: UUID | str) -> None:
    await publish_task_event("update", task_id)


async def emit_task_create(task_id: UUID | str) -> None:
    await publish_task_event("create", task_id)


async def emit_task_remove(task_id: UUID | str) -> None:
    await publish_task_event("remove", task_id)


class LeaseLost(RuntimeError):
    pass


async def _db_now(s) -> datetime:
    return await s.scalar(select(func.clock_timestamp()))


async def _check_expiry(s, task: Task) -> None:
    if task.lease_expires_at is None or task.lease_expires_at <= await _db_now(s):
        raise LeaseLost(f"expired lease for {task.id}")


async def require_lease(s, task_id: UUID, lease_owner: str, stage: str | None = None) -> Task:
    # Check the database clock *after* acquiring the row lock, including after a wait.
    task = await s.get(Task, task_id, with_for_update=True, populate_existing=True)
    if (
        not task
        or task.status != "running"
        or not lease_owner
        or task.lease_owner != lease_owner
        or (stage is not None and task.stage != stage)
    ):
        raise LeaseLost(f"lost lease for {task_id}")
    await _check_expiry(s, task)
    return task


def _release(task: Task) -> None:
    task.lease_owner = None
    task.lease_expires_at = None
    task.last_heartbeat_at = None
    task.updated_at = _now()


async def _current_run(s, task: Task) -> TaskStageRun | None:
    return await s.scalar(
        select(TaskStageRun).where(
            TaskStageRun.task_id == task.id,
            TaskStageRun.stage == task.stage,
            TaskStageRun.attempt == task.attempt_count,
        )
    )


def _set_usage(row: TaskStageRun | Task, usage: dict) -> None:
    row.input_tokens = int(usage["input_tokens"])
    row.output_tokens = int(usage["output_tokens"])
    row.total_tokens = int(usage["total_tokens"])
    row.cost_cny = float(usage["cost_cny"])
    row.cost_pending = bool(usage["cost_pending"])


async def _rollup_task_metrics(s, task: Task) -> None:
    runs = (await s.scalars(select(TaskStageRun).where(TaskStageRun.task_id == task.id))).all()
    _set_usage(task, merge_usage(*[_run_usage(run) for run in runs]))
    task.elapsed_ms = _elapsed_ms(task)


def _end_run(run: TaskStageRun, status: str, detail: str | None, error: str | None) -> None:
    now = _now()
    run.status = status
    run.finished_at = run.updated_at = now
    run.started_at = run.started_at or now
    run.duration_ms = max(0, int((now - run.started_at).total_seconds() * 1000))
    run.detail = detail or run.detail
    run.error = error


async def _interrupt(s, task: Task, error: str | None, *, canceled: bool = False) -> None:
    run = await _current_run(s, task)
    if run is not None and not run.finished_at:
        _end_run(run, "canceled" if canceled else "failed", task.detail, error)
        if run.provider == "dashscope" and task.stage != "transcribe":
            # ASR marks pending before POST and reconciles it at the terminal response.
            run.cost_pending = True
        await _rollup_task_metrics(s, task)


async def claim_next_task(stage: str, *, worker_name: str) -> ClaimedTask | None:
    while True:
        async with session_scope() as s:
            task = await s.scalar(
                select(Task)
                .where(
                    Task.stage == stage,
                    or_(
                        and_(
                            Task.status == "queued",
                            or_(Task.run_after.is_(None), Task.run_after <= func.now()),
                        ),
                        and_(
                            Task.status == "running",
                            or_(
                                Task.lease_expires_at.is_(None), Task.lease_expires_at <= func.now()
                            ),
                        ),
                    ),
                )
                .order_by(Task.started_at.asc(), Task.updated_at.asc())
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if task is None:
                return None
            if task.status == "running":
                await _interrupt(s, task, "租约已过期")
            now = await _db_now(s)
            if task.attempt_count >= settings.task_max_stage_attempts:
                task.status = "failed"
                task.error = f"{stage} 阶段已达到 {task.attempt_count} 次执行上限"
                task.finished_at = now
                _release(task)
                task.elapsed_ms = _elapsed_ms(task)
                claimed = None
            else:
                task.status = "running"
                task.lease_owner = f"{worker_name}:{uuid4()}"
                task.lease_expires_at = now + timedelta(seconds=settings.task_lease_seconds)
                task.last_heartbeat_at = task.updated_at = now
                task.attempt_count += 1
                task.error = None
                s.add(
                    TaskStageRun(
                        task_id=task.id,
                        stage=stage,
                        attempt=task.attempt_count,
                        started_at=now,
                        status="running",
                    )
                )
                claimed = ClaimedTask(task.id, stage, task.lease_owner, task.origin_request_id)
        await emit_task_update(task.id)
        if claimed:
            return claimed


async def heartbeat(task_id: UUID, *, lease_owner: str) -> bool:
    async with session_scope() as s:
        try:
            task = await require_lease(s, task_id, lease_owner)
        except LeaseLost:
            return False
        now = await _db_now(s)
        task.last_heartbeat_at = task.updated_at = now
        task.lease_expires_at = now + timedelta(seconds=settings.task_lease_seconds)
    return True


async def update_task_progress(
    task_id: UUID,
    *,
    lease_owner: str,
    stage: str,
    provider: str,
    model: str | None,
    progress: int,
    detail: str,
) -> None:
    async with session_scope() as s:
        task = await require_lease(s, task_id, lease_owner, stage)
        run = await _current_run(s, task)
        if run is None or run.finished_at:
            raise LeaseLost(f"missing active attempt for {task_id}")
        task.progress = progress
        task.eta_sec = None
        if stage == "transcribe" and task.asr_job and task.asr_job.get("id"):
            model = task.asr_job["model"]
            detail = f"续查原百炼任务 · {model}"
        run.detail = task.detail = detail
        run.model = model
        run.provider = provider
        task.updated_at = _now()
    await emit_task_update(task_id)


async def begin_asr_job(task_id: UUID, owner: str, metadata: dict) -> None:
    """Commit the intent before POST. A crash in the uncertain window must not replay it."""
    async with session_scope() as s:
        task = await require_lease(s, task_id, owner, "transcribe")
        run = await _current_run(s, task)
        if task.asr_job is not None or not run or run.finished_at:
            raise LeaseLost("转写任务已提交或租约已失效")
        task.asr_job = {**metadata, "run": str(run.id)}
        run.model = metadata["model"]
        run.cost_pending = True
        await _rollup_task_metrics(s, task)


async def accept_asr_job(task_id: UUID, owner: str, provider_id: str) -> None:
    async with session_scope() as s:
        task = await require_lease(s, task_id, owner, "transcribe")
        job = task.asr_job
        run = await _current_run(s, task)
        if not job or job.get("id") or not run or job["run"] != str(run.id):
            raise LeaseLost("转写提交记录已变更")
        run.asr_provider_id = provider_id
        task.asr_job = {**job, "id": provider_id}


async def settle_asr_job(
    task_id: UUID, owner: str, provider_id: str | None, usage: dict | None
) -> None:
    """Assign the bill to the original POST exactly once, even across manual resumes."""
    async with session_scope() as s:
        task = await require_lease(s, task_id, owner, "transcribe")
        job = task.asr_job
        if not job or job.get("id") != provider_id:
            raise LeaseLost("转写任务编号已变更")
        if job.get("settled"):
            return
        run = await s.get(TaskStageRun, UUID(job["run"]))
        if not run or run.stage != "transcribe" or run.asr_provider_id != provider_id:
            raise RuntimeError("找不到转写提交记录")
        original = (
            task if run.task_id == task_id else await s.get(Task, run.task_id, with_for_update=True)
        )
        if usage is None:
            # Confirmed rejection or failure. Never release an ambiguous submission.
            task.asr_job = None
            run.cost_pending = False
        else:
            _set_usage(run, usage)
            task.asr_job = {**job, "settled": True}
        await _rollup_task_metrics(s, original)


async def record_usage(task_id: UUID, lease_owner: str, stage: str, usage: dict) -> None:
    """Checkpoint each provider response, even if subsequent parsing or calls fail."""
    async with session_scope() as s:
        task = await require_lease(s, task_id, lease_owner, stage)
        run = await _current_run(s, task)
        if run is None or run.finished_at:
            raise LeaseLost(f"missing active attempt for {task_id}")
        _set_usage(run, merge_usage(_run_usage(run), usage))
        await _rollup_task_metrics(s, task)


@asynccontextmanager
async def stage_result(
    task_id: UUID,
    lease_owner: str,
    stage: str,
    *,
    next_stage: str | None,
    progress: int,
    detail: str,
    provider: str | None = None,
    model: str | None = None,
    error: str | None = None,
):
    """Write business data, finalize the attempt and transition in one short transaction."""
    async with session_scope() as s:
        task = await require_lease(s, task_id, lease_owner, stage)
        run = await _current_run(s, task)
        if run is None or run.finished_at:
            raise LeaseLost(f"missing active attempt for {task_id}")
        yield s, task
        if provider:
            run.provider = provider
        if model:
            run.model = model
        _end_run(run, "failed" if error else "done", detail, error)
        task.progress = progress
        task.detail = detail
        task.error = None
        if next_stage is None:
            if stage != "save" or task.article_id is None:
                raise RuntimeError("任务尚未保存文章")
            task.status = "done"
            task.finished_at = _now()
        else:
            if STAGE_SEQUENCE.index(next_stage) <= STAGE_SEQUENCE.index(stage):
                raise ValueError("Stage transition must move forward")
            task.stage = next_stage
            task.attempt_count = 0
            task.status = "queued"
            task.run_after = await _db_now(s)
        await _rollup_task_metrics(s, task)
        await s.flush()
        await _check_expiry(s, task)
        _release(task)
    await emit_task_update(task_id)
    if next_stage is None:
        await emit_task_remove(task_id)


async def mark_task_failed(
    task_id: UUID,
    *,
    lease_owner: str,
    error: str,
    retryable: bool = False,
    failure_code: str | None = None,
) -> bool:
    async with session_scope() as s:
        try:
            task = await require_lease(s, task_id, lease_owner)
        except LeaseLost:
            return False
        await _interrupt(s, task, error)
        if task.stage == "transcribe" and failure_code in {"model_timeout", "poll"}:
            retryable = retryable and bool(task.asr_job and task.asr_job.get("id"))
        if retryable and task.attempt_count < settings.task_max_stage_attempts:
            delay = min(60, 2**task.attempt_count)
            if task.stage == "download" and failure_code:
                delay = min(600, 30 * 2 ** (task.attempt_count - 1))
            task.status = "queued"
            task.run_after = await _db_now(s) + timedelta(seconds=delay)
            if task.stage == "transcribe":
                action = "续查原任务" if task.asr_job else "重试转写"
                task.detail = (
                    f"{error}，{delay} 秒后{action}"
                    f"（第 {task.attempt_count + 1}/{settings.task_max_stage_attempts} 次）"
                )
            else:
                task.detail = f"下载暂时失败，{delay} 秒后重试（第 {task.attempt_count + 1}/{settings.task_max_stage_attempts} 次）"
        else:
            task.status = "failed"
            task.error = error
            task.failure_code = failure_code
            task.finished_at = _now()
            task.elapsed_ms = _elapsed_ms(task)
        _release(task)
    await emit_task_update(task_id)
    return True


async def cancel_task(
    task_id: UUID,
    *,
    detail: str = "已取消",
    lease_owner: str | None = None,
) -> Task | None:
    async with session_scope() as s:
        if lease_owner is None:  # Explicit user cancellation.
            task = await s.get(Task, task_id, with_for_update=True)
        else:
            task = await require_lease(s, task_id, lease_owner)
        if task is None or task.status not in ACTIVE_STATUSES:
            return task
        task.status = "canceled"
        task.detail = detail
        task.finished_at = _now()
        task.elapsed_ms = _elapsed_ms(task)
        await _interrupt(s, task, None, canceled=True)
        _release(task)
    await emit_task_update(task_id)
    await emit_task_remove(task_id)
    return task


async def load_active_task_ids() -> list[UUID]:
    async with session_scope() as s:
        return list(
            (
                await s.scalars(
                    select(Task.id)
                    .where(Task.status.in_(ACTIVE_STATUSES))
                    .order_by(Task.started_at.asc(), Task.updated_at.asc())
                )
            ).all()
        )


async def available_rerun_modes(task_id: UUID | str, *, session=None) -> dict[str, bool]:
    async def _compute(s) -> dict[str, bool]:
        task = await s.get(Task, task_id)
        if task is None:
            return {"resume": False, "organize": False, "full": False}
        transcript_exists = False
        if task.video_id:
            transcript_exists = (
                await s.scalar(select(TaskArtifact.task_id).where(TaskArtifact.task_id == task.id).limit(1))
            ) is not None or (
                await s.scalar(select(Transcript.video_id).where(Transcript.video_id == task.video_id).limit(1))
            ) is not None
        can_resume = task.status in {"failed", "canceled"} and not needs_asr_review(task)
        can_organize = bool(task.status in {"done", "failed", "canceled"} and task.video_id and transcript_exists)
        can_full = task.status in {"done", "failed", "canceled"}
        return {"resume": can_resume, "organize": can_organize, "full": can_full}

    if session is not None:
        return await _compute(session)
    async with session_scope() as s:
        return await _compute(s)
