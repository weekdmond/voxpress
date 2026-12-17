"""Tenant-local import policy shared by HTTP entry points and the worker."""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from voxpress.config import settings
from voxpress.errors import ApiError, CreatorStopped
from voxpress.models import Creator, LocalImportRequest, LocalSource, Task, Transcript, Video
from voxpress.runtime_settings import load_dashscope_runtime_settings
from voxpress.tenancy import require_tenant
from voxpress.text_import import PARSER_VERSION, ParsedText

AUTHORIZATION = "store_and_process_with_configured_model_v1"
LOCAL_STAGES = {"correct": 58, "organize": 72, "save": 92}


class ImportConflict(ApiError):
    status_code = 409
    code = "import_conflict"


def is_local(video_id: str | None, source_url: str | None = None) -> bool:
    return (video_id or "").startswith("local:") or (source_url or "").startswith("local://")


async def ensure_model(s: AsyncSession) -> None:
    if (
        settings.pipeline == "real"
        and not (await load_dashscope_runtime_settings(session=s)).enabled
    ):
        raise ImportConflict(
            "当前账号尚未配置可用的 DashScope 模型，请先前往设置", code="model_missing"
        )


async def local_stage(
    s: AsyncSession, video_id: str | None, requested: str | None, *, enqueue: bool
) -> str:
    """Never fall back to remote extraction for text, even on a full rerun."""
    if not video_id:
        raise ImportConflict("缺少原始素材，请补传文件")
    source = await s.get(LocalSource, video_id, with_for_update=enqueue)
    if source is None or source.authorization != AUTHORIZATION:
        raise ImportConflict("缺少授权的原始素材，请补传文件")
    stage = requested if requested in LOCAL_STAGES else source.initial_stage
    if not enqueue and requested != stage:
        raise ImportConflict("本地文本禁止下载和音频转写")
    if stage != "save":
        await ensure_model(s)
    if enqueue and await s.scalar(
        select(Task.id)
        .where(
            Task.video_id == video_id,
            Task.status.in_(("queued", "running")),
        )
        .limit(1)
    ):
        raise ImportConflict("此素材已有任务正在处理，请等待完成")
    transcript = await s.get(Transcript, video_id)
    if not transcript or not transcript.raw_text:
        # Restore the working transcript from the stored version, never from a platform.
        await s.refresh(source, ["segments"])
        if not source.segments:
            raise ImportConflict("缺少原始段落，请补传文件")
        if not transcript:
            transcript = Transcript(video_id=video_id)
            s.add(transcript)
        transcript.raw_text = "\n".join(row["text"] for row in source.segments)
        transcript.correction_status = "pending" if stage == "correct" else "skipped"
        transcript.corrected_text = transcript.corrections = None
        await s.flush()
    return stage


async def submit_import(
    s: AsyncSession,
    parsed: ParsedText,
    request_id: UUID,
    stage: str,
) -> tuple[LocalSource, Task | None]:
    # Serialize only this tenant's small import transactions. Unique constraints
    # protect both keys even if two browser tabs submit simultaneously.
    await s.execute(select(func.pg_advisory_xact_lock(require_tenant().id.int % (1 << 63))))
    receipt = await s.get(LocalImportRequest, request_id)
    existing = await s.scalar(select(LocalSource).where(LocalSource.sha256 == parsed.sha256))
    if receipt and (not existing or existing.video_id != receipt.video_id):
        raise ImportConflict("此请求标识已用于其他文件，请重新选择文件")
    if existing:
        if not receipt:
            s.add(LocalImportRequest(request_id=request_id, video_id=existing.video_id))
        return existing, None
    await ensure_model(s)
    creator = await s.scalar(
        select(Creator)
        .where(
            Creator.platform == "local",
            Creator.external_id == "files",
        )
        .with_for_update()
    )
    if not creator:
        creator = Creator(
            platform="local",
            external_id="files",
            name="本地素材",
            handle="TXT / SRT / VTT",
            import_method="local",
            video_count=0,
        )
        s.add(creator)
        await s.flush()
    if creator.processing_stopped_at:
        raise CreatorStopped("本地素材处理已暂停")
    creator.video_count += 1
    creator.recent_update_at = func.now()
    version = uuid4().hex
    video = Video(
        id=f"local:{version}",
        source_url=f"local://{version}",
        title=parsed.name.rsplit(".", 1)[0],
        creator_id=creator.id,
        published_at=None,
        duration_sec=0,
    )
    s.add(video)
    await s.flush()
    source = LocalSource(
        video_id=video.id,
        sha256=parsed.sha256,
        kind=parsed.kind,
        filename=parsed.name,
        original=parsed.original,
        segments=parsed.segments,
        segment_count=len(parsed.segments),
        character_count=len(parsed.text),
        parser_version=PARSER_VERSION,
        initial_stage=stage,
        authorization=AUTHORIZATION,
    )
    transcript = Transcript(
        video_id=video.id,
        raw_text=parsed.text,
        segments=[],
        correction_status="pending" if stage == "correct" else "skipped",
    )
    task = Task(
        source_url=video.source_url,
        title_guess=video.title,
        creator_id=creator.id,
        video_id=video.id,
        stage=stage,
        progress=LOCAL_STAGES[stage],
        detail="本地文本 · 等待校对" if stage == "correct" else "本地文本 · 等待整理",
    )
    s.add_all([source, transcript, task])
    await s.flush()
    s.add(LocalImportRequest(request_id=request_id, video_id=video.id))
    return source, task
