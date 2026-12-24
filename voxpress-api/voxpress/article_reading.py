"""Narrow read credentials for the exact manuscripts previewed by the owner."""

from __future__ import annotations

import asyncio
import re
import secrets
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse, Response
from pydantic import Field
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from voxpress import auth
from voxpress.config import settings
from voxpress.db import engine, get_session, session_scope
from voxpress.errors import ApiError, NotFound
from voxpress.markdown import strip_background_notes_md
from voxpress.models import Article
from voxpress.schemas import ArticleShareIn
from voxpress.tenancy import Tenant, require_tenant, tenant_scope

router = APIRouter(prefix="/api/articles/share", tags=["articles"])
READ_PATH = "/api/articles/share/read"
LIFETIME = timedelta(hours=1)
READ_HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}


class ReadingSelection(ArticleShareIn):
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


def _manifest(digest: str) -> Path:
    require_tenant()
    return settings.tenant_audio_dir.parent / "reading" / f"{digest}.json"


def _save_manifest(digest: str, selection: ReadingSelection) -> None:
    path = _manifest(digest)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cutoff = (auth.now() - LIFETIME).timestamp()
    for item in path.parent.glob("*.json"):
        try:
            if item.stat().st_mtime < cutoff:
                item.unlink()
        except FileNotFoundError:
            pass
    with path.open("x", encoding="utf-8") as f:
        f.write(selection.model_dump_json())


def _manuscript(title: str, content: str) -> str:
    body = strip_background_notes_md(content)
    if not body:
        raise NotFound("文稿为空，请重新选择文章")
    heading = f"# {title.strip()}"
    if not title.strip() or body.splitlines()[0].strip() == heading:
        return body
    return f"{heading}\n\n{body}"


async def _render(s: AsyncSession, ids: list[UUID]) -> str:
    ordered = list(dict.fromkeys(ids))
    rows = await s.execute(
        select(Article.id, Article.title, Article.content_md).where(Article.id.in_(ordered))
    )
    by_id = {row.id: _manuscript(row.title, row.content_md) for row in rows}
    if len(by_id) != len(ordered):
        raise NotFound("部分文章已不可用，请重新选择")
    return "\n\n---\n\n".join(by_id[aid] for aid in ordered)


@router.post("/preview")
async def preview(payload: ArticleShareIn, s: AsyncSession = Depends(get_session)):
    markdown = await _render(s, payload.article_ids)
    return {"markdown": markdown, "fingerprint": auth.token_digest(markdown)}


@router.post("/link")
async def create_link(
    payload: ReadingSelection, request: Request, s: AsyncSession = Depends(get_session)
):
    markdown = await _render(s, payload.article_ids)
    if auth.token_digest(markdown) != payload.fingerprint:
        raise ApiError("文稿已更新，请重新打开分享窗口", status_code=409)
    token = secrets.token_urlsafe(32)
    digest = auth.token_digest(token)
    expires_at = auth.now() + LIFETIME
    await asyncio.to_thread(_save_manifest, digest, payload)
    try:
        await s.execute(
            insert(auth.read_grants).values(
                token_hash=digest,
                session_hash=request.state.identity.token_hash,
                expires_at=expires_at,
            )
        )
        await s.commit()
    except Exception:
        _manifest(digest).unlink(missing_ok=True)
        raise
    return {"url": f"{READ_PATH}?key={token}", "id": digest, "expires_at": expires_at}


@router.delete("/link/{grant_id}", status_code=204)
async def revoke_link(grant_id: str, request: Request, s: AsyncSession = Depends(get_session)):
    if not re.fullmatch("[a-f0-9]{64}", grant_id):
        raise NotFound("链接不存在")
    result = await s.execute(
        delete(auth.read_grants).where(
            auth.read_grants.c.token_hash == grant_id,
            auth.read_grants.c.session_hash == request.state.identity.token_hash,
        )
    )
    await s.commit()
    if result.rowcount:
        _manifest(grant_id).unlink(missing_ok=True)
    return Response(status_code=204)


async def read_with_grant(token: str | None) -> Response:
    unavailable = PlainTextResponse("链接无效或已过期", status_code=404, headers=READ_HEADERS)
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return unavailable
    digest = auth.token_digest(token)
    grants, sessions, users = auth.read_grants, auth.sessions, auth.users
    now = auth.now()
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                select(users.c.id, users.c.username)
                .join(sessions, sessions.c.user_id == users.c.id)
                .join(grants, grants.c.session_hash == sessions.c.token_hash)
                .where(
                    grants.c.token_hash == digest,
                    grants.c.expires_at > now,
                    sessions.c.expires_at > now,
                    sessions.c.last_seen_at > now - timedelta(minutes=settings.auth_idle_minutes),
                    users.c.disabled.is_(False),
                    users.c.must_change_password.is_(False),
                )
            )
        ).first()
    if not row:
        return unavailable

    with tenant_scope(Tenant(row.id, row.username)):
        try:
            data = await asyncio.to_thread(_manifest(digest).read_bytes)
            selection = ReadingSelection.model_validate_json(data)
            async with session_scope() as s:
                markdown = await _render(s, selection.article_ids)
        except (FileNotFoundError, ValueError, NotFound):
            return unavailable
        if auth.token_digest(markdown) != selection.fingerprint:
            return unavailable
        return PlainTextResponse(markdown, headers=READ_HEADERS)
