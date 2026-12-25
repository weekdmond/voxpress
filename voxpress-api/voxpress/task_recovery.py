"""Per-workspace recovery of unfinished automatic videos, including failed continuations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from voxpress.config import settings
from voxpress.db import session_scope
from voxpress.failures import LABELS, TRANSIENT_DOWNLOAD, classify_message
from voxpress.models import Article, Creator, Task, TaskArtifact, Transcript, Video
from voxpress.task_store import ACTIVE_STATUSES, emit_task_create

RERUN_STAGE_PROGRESS = {"download": 0, "transcribe": 40, "correct": 58, "organize": 72, "save": 92}
RECOVERY_DAYS = 30
COMPENSATION_LIMIT = 5


async def enqueue_rerun(s: AsyncSession, task: Task, stage: str, mode: str) -> Task:
    """The caller holds the parent task lock until commit."""
    detail = {
        "organize": "等待重跑 · 从整理开始",
        "resume": "等待重跑 · 从失败步骤继续",
        "full": "等待重跑 · 全链路",
        "compensate": "自动补偿 · 从失败步骤继续",
    }[mode]
    child = Task(
        source_url=task.source_url,
        title_guess=task.title_guess,
        creator_id=task.creator_id,
        video_id=task.video_id,
        trigger_kind="rerun",
        rerun_of_task_id=task.id,
        resume_from_stage=stage,
        stage=stage,
        progress=RERUN_STAGE_PROGRESS[stage],
        detail=detail,
    )
    s.add(child)
    await s.flush()
    if stage == "transcribe" and task.asr_job:
        child.asr_job = task.asr_job
        task.asr_job = {"continued_by": str(child.id)}
        child.detail = "等待续查已提交的百炼任务"
    if stage == "save":
        artifact = await s.get(TaskArtifact, task.id)
        if artifact and artifact.organized:
            s.add(TaskArtifact(task_id=child.id, organized=artifact.organized))
    return child


def _superseded():
    other = aliased(Task)
    return exists().where(
        other.id != Task.id,
        or_(
            other.rerun_of_task_id == Task.id,
            and_(
                or_(
                    other.video_id == Task.video_id,
                    and_(other.video_id.is_(None), other.source_url == Task.source_url),
                ),
                or_(
                    other.status.in_(ACTIVE_STATUSES),
                    tuple_(other.started_at, other.id) > tuple_(Task.started_at, Task.id),
                ),
            ),
        ),
    )


async def already_continued(s: AsyncSession, task: Task) -> bool:
    return bool(await s.scalar(select(_superseded()).select_from(Task).where(Task.id == task.id)))


def _eligible():
    return (
        Task.status == "failed",
        Task.article_id.is_(None),
        Task.creator_id == Video.creator_id,
        Creator.platform.in_(("douyin", "youtube")),
        ~exists().where(Article.video_id == Task.video_id),
        ~_superseded(),
    )


def _candidates(*, automatic: bool = False):
    query = (
        select(
            Task,
            Video,
            Creator,
            exists().where(Transcript.video_id == Task.video_id).label("transcript"),
            exists()
            .where(TaskArtifact.task_id == Task.id, TaskArtifact.organized.is_not(None))
            .label("organized"),
        )
        .join(Video, Video.id == Task.video_id)
        .join(Creator, Creator.id == Video.creator_id)
        .where(*_eligible())
    )
    if automatic:
        return query.where(
            Task.trigger_kind == "auto",
            Task.rerun_of_task_id.is_(None),
            Creator.processing_stopped_at.is_(None),
            Task.finished_at.between(
                func.now() - timedelta(days=7), func.now() - timedelta(minutes=30)
            ),
            or_(
                and_(
                    Task.stage == "download",
                    Task.failure_code.in_(TRANSIENT_DOWNLOAD),
                    Task.asr_job.is_(None),
                    Task.cost_pending.is_(False),
                    Task.cost_cny == 0,
                ),
                and_(
                    Task.stage == "transcribe",
                    Task.failure_code.in_(("poll", "model_timeout")),
                    Task.asr_job["id"].astext.is_not(None),
                ),
            ),
        )
    # Include failed children in the review list, never in scheduled compensation.
    family = select(Task.id).where(Task.trigger_kind == "auto").cte(recursive=True)
    family = family.union_all(select(Task.id).join(family, Task.rerun_of_task_id == family.c.id))
    return query.where(
        Task.id.in_(select(family.c.id)),
        func.coalesce(Task.finished_at, Task.started_at)
        >= func.now() - timedelta(days=RECOVERY_DAYS),
    )


@dataclass(frozen=True)
class Plan:
    action: str
    stage: str | None = None


def recovery_plan(
    task: Task, video: Video, creator: Creator, transcript: bool, organized: bool
) -> Plan:
    code = task.failure_code or classify_message(task.stage, task.error)
    if creator.processing_stopped_at:
        return Plan("来源已暂停，先恢复同步")
    if code == "no_speech":
        return Plan("先试听原片并核对语言设置")
    if code == "invalid_audio":
        return Plan("先检查音频文件和编码")
    if task.asr_job:
        if task.stage == "transcribe" and task.asr_job.get("id"):
            return Plan("续查原转写，避免再次提交", "transcribe")
        return Plan("先核对原转写的提交记录")
    # Older workers marked every interrupted ASR stage pending, including
    # pre-submit extraction failures and confirmed provider download failures.
    legacy_download = (
        task.stage == "transcribe"
        and task.failure_code is None
        and code in {"asr_download", "format"}
    )
    if (task.cost_pending and not legacy_download) or code in {
        "model_timeout",
        "uncertain",
        "poll",
    }:
        return Plan("先核对模型任务和费用")
    if task.stage == "save" and organized:
        return Plan("使用已整理的文稿保存", "save")
    if task.stage in {"correct", "organize"} and transcript:
        return Plan("复用已有逐字稿", task.stage)
    if task.stage not in {"download", "transcribe"} or task.cost_cny:
        return Plan("先核对已完成的步骤和费用")
    if code in {"login", "cookie"}:
        return Plan("先在设置中验证登录")
    if code in {"verification", "limited"}:
        return Plan("先确认平台限制已解除")
    if code == "denied":
        return Plan("确认访问恢复后重新获取", task.stage)
    if task.stage == "transcribe":
        if code not in {"asr_download", "format", "download", *TRANSIENT_DOWNLOAD}:
            return Plan("先核对转写失败详情")
        if video.audio_object_key:
            return Plan("复用归档音频转写", "transcribe")
        if video.media_object_key:
            return Plan("从归档视频提取音频", "transcribe")
        return Plan("重新获取字幕或音频", "transcribe")
    return Plan("重新获取视频", "download")


async def review_failures(s: AsyncSession, offset: int, limit: int) -> dict:
    query = _candidates()
    total = await s.scalar(select(func.count()).select_from(query.subquery()))
    rows = await s.execute(
        query.order_by(Task.started_at.desc(), Task.id).offset(offset).limit(limit)
    )
    items = []
    for task, video, creator, transcript, organized in rows:
        plan = recovery_plan(task, video, creator, transcript, organized)
        code = task.failure_code or classify_message(task.stage, task.error)
        items.append(
            {
                "id": task.id,
                "title": video.title,
                "creator": creator.name,
                "platform": creator.platform,
                "failed_at": task.finished_at or task.started_at,
                "duration_sec": video.duration_sec,
                "stage": task.stage,
                "reason": LABELS.get(code, LABELS["other"]),
                "audio_archived": bool(video.audio_object_key),
                "video_archived": bool(video.media_object_key),
                "action": plan.action,
                "can_resume": bool(plan.stage),
                "cost_pending": task.cost_pending,
                "check_access": code == "denied",
            }
        )
    return {"total": total, "items": items}


async def recover(
    s: AsyncSession,
    *,
    task_ids: list[UUID] | None = None,
    synced_creators: list[int] | None = None,
    reviewed_ids: tuple[UUID, ...] = (),
) -> tuple[list[UUID], list[UUID]]:
    automatic = task_ids is None
    query = _candidates(automatic=automatic)
    if automatic:
        if not settings.creator_auto_task_enabled or not synced_creators:
            return [], []
        query = query.where(Creator.id.in_(synced_creators))
        task_ids = list(
            await s.scalars(
                query.with_only_columns(Task.id)
                .order_by(Task.finished_at, Task.id)
                .limit(COMPENSATION_LIMIT)
            )
        )
    if not task_ids:
        return [], []
    # Lock first, then take a fresh READ COMMITTED snapshot. A waiting click may
    # otherwise see the old parent's state and miss a newly committed child.
    await s.execute(
        select(Task.id)
        .where(Task.id.in_(task_ids))
        .order_by(Task.started_at.desc(), Task.id)
        .with_for_update()
    )
    rows = await s.execute(
        query.where(Task.id.in_(task_ids)).order_by(Creator.id).with_for_update(of=[Creator, Video])
    )
    created = {}
    for task, video, creator, transcript, organized in rows:
        plan = recovery_plan(task, video, creator, transcript, organized)
        if not automatic and task.id not in reviewed_ids:
            if (
                task.cost_pending
                or (task.failure_code or classify_message(task.stage, task.error)) == "denied"
            ):
                continue
        if plan.stage:
            child = await enqueue_rerun(
                s, task, plan.stage, "compensate" if automatic else "resume"
            )
            created[task.id] = child.id
    return list(created.values()), [key for key in dict.fromkeys(task_ids) if key not in created]


async def compensate_failures(synced_creators: list[int]) -> int:
    if not synced_creators or not settings.creator_auto_task_enabled:
        return 0
    async with session_scope() as s:
        created, _ = await recover(s, synced_creators=synced_creators)
    for task_id in created:
        await emit_task_create(task_id)
    return len(created)
