"""Single-file requests give each item in a batch its own transaction and failure."""

from __future__ import annotations

from typing import Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from voxpress.config import settings
from voxpress.db import get_session
from voxpress.errors import NotFound
from voxpress.local_sources import ImportConflict, ensure_model, submit_import
from voxpress.models import Article, LocalSource, Task
from voxpress.schemas import LocalSourceOut
from voxpress.task_store import emit_task_create
from voxpress.text_import import MAX_BYTES, InvalidTextFile, ParsedText, parse_text

router = APIRouter(prefix="/api/imports", tags=["imports"])


async def _upload(request: Request) -> ParsedText:
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        raise InvalidTextFile("请提交单个文件")

    async def limited_stream():
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_BYTES + 16384:
                raise MultiPartException("too large")
            yield chunk

    try:
        form = await MultiPartParser(
            request.headers, limited_stream(), max_files=1, max_fields=0
        ).parse()
    except (MultiPartException, ValueError) as exc:
        if str(exc) == "too large":
            raise InvalidTextFile("单个文件不能超过 1 MiB", status_code=413) from exc
        raise InvalidTextFile("请每次提交一个有效文件") from exc
    try:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise InvalidTextFile("缺少文件")
        return parse_text(file.filename or "", await file.read(MAX_BYTES + 1))
    finally:
        await form.close()


def _history_query():
    latest = (
        select(Task.id)
        .where(Task.video_id == LocalSource.video_id)
        .order_by(Task.started_at.desc(), Task.id.desc())
        .limit(1)
        .correlate(LocalSource)
        .scalar_subquery()
    )
    return (
        select(LocalSource, Task, Article.id)
        .outerjoin(Task, Task.id == latest)
        .outerjoin(Article, Article.video_id == LocalSource.video_id)
    )


def _item(source: LocalSource, task: Task | None, article_id: UUID | None) -> dict:
    return {
        **LocalSourceOut.model_validate(source).model_dump(),
        "article_id": article_id,
        "task_id": task.id if task else None,
        "status": task.status if task else None,
        "stage": task.stage if task else None,
        "progress": task.progress if task else None,
        "error": task.error if task else None,
    }


@router.get("")
async def history(
    s: AsyncSession = Depends(get_session),
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
):
    rows = await s.execute(
        _history_query()
        .order_by(
            LocalSource.imported_at.desc(),
            LocalSource.video_id,
        )
        .offset(offset)
        .limit(limit)
    )
    return {
        "items": [_item(*row) for row in rows],
        "total": await s.scalar(select(func.count()).select_from(LocalSource)),
        "pipeline": settings.pipeline,
    }


@router.post("/preview")
async def preview(request: Request, s: AsyncSession = Depends(get_session)):
    parsed = await _upload(request)
    duplicate = (
        await s.execute(_history_query().where(LocalSource.sha256 == parsed.sha256))
    ).one_or_none()
    if not duplicate:
        await ensure_model(s)
    return {
        "filename": parsed.name,
        "kind": parsed.kind,
        "sha256": parsed.sha256,
        "segment_count": len(parsed.segments),
        "character_count": len(parsed.text),
        "first": parsed.segments[0] | {"text": parsed.segments[0]["text"][:160]},
        "duplicate": _item(*duplicate) if duplicate else None,
    }


@router.post("")
async def create(
    request: Request,
    request_id: UUID,
    authorized: bool = False,
    stage: Literal["correct", "organize"] = "organize",
    s: AsyncSession = Depends(get_session),
):
    if not authorized:
        raise ImportConflict(
            "请先确认有权保存和处理素材", status_code=403, code="authorization_required"
        )
    parsed = await _upload(request)
    source, task = await submit_import(s, parsed, request_id, stage)
    item = (await s.execute(_history_query().where(LocalSource.video_id == source.video_id))).one()
    await s.commit()
    if task:
        await emit_task_create(task.id)
    return {"duplicate": task is None, "item": _item(*item)}


@router.get("/{video_id}/original")
async def original(video_id: str, s: AsyncSession = Depends(get_session)):
    row = await s.get(LocalSource, video_id, options=[undefer(LocalSource.original)])
    if row is None:
        raise NotFound("找不到原始文件")
    return Response(
        row.original,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(row.filename, safe='')}",
            "X-Content-Type-Options": "nosniff",
        },
    )
