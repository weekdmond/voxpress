from __future__ import annotations

from uuid import UUID
from fastapi import APIRouter, Request, Response, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, update, delete
from sqlalchemy.exc import IntegrityError

from voxpress import auth
from voxpress.config import settings
from voxpress.db import engine
from voxpress.tenancy import require_tenant

router = APIRouter(prefix="/api/auth", tags=["accounts"])


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class PasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class UserIn(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]+$")
    display_name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=12, max_length=256)
    is_admin: bool = False


class UserStateIn(BaseModel):
    disabled: bool


def set_cookie(response: Response, token: str):
    response.set_cookie(
        auth.cookie_name(),
        token,
        max_age=settings.auth_session_hours * 3600,
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite="lax",
        path="/",
    )


def user_payload(tenant):
    return {
        "id": str(tenant.id),
        "username": tenant.username,
        "display_name": tenant.display_name,
        "is_admin": tenant.is_admin,
        "must_change_password": tenant.must_change_password,
    }


def require_admin():
    tenant = require_tenant()
    if not tenant.is_admin:
        raise HTTPException(403, "需要管理员权限")
    return tenant


@router.post("/login")
async def login(payload: LoginIn, request: Request, response: Response):
    username = payload.username.strip().lower()
    peer = request.client.host if request.client else "unknown"
    if not await auth.allow_login(username, peer):
        raise HTTPException(429, "尝试次数过多，请 15 分钟后再试")
    async with engine.connect() as conn:
        row = (
            (await conn.execute(select(auth.users).where(auth.users.c.username == username)))
            .mappings()
            .first()
        )
    valid = await auth.verify_password(payload.password, row["password_hash"] if row else None)
    if not valid or row["disabled"]:
        raise HTTPException(401, "账号或密码不正确")
    request.state.authenticated_actor_id = row["id"]
    async with engine.begin() as conn:
        old = request.cookies.get(auth.cookie_name())
        if old:
            await conn.execute(
                delete(auth.sessions).where(auth.sessions.c.token_hash == auth.token_digest(old))
            )
        token, csrf = await auth.issue_session(row["id"], conn=conn)
    set_cookie(response, token)
    return {"user": auth.public_user(row), "csrf_token": csrf}


@router.get("/session")
async def session(request: Request):
    identity = request.state.identity
    if not identity:
        raise HTTPException(401, "请先登录")
    return {"user": user_payload(identity.tenant), "csrf_token": identity.csrf_token}


@router.post("/logout", status_code=204)
async def logout(request: Request, response: Response):
    async with engine.begin() as conn:
        await conn.execute(
            delete(auth.sessions).where(
                auth.sessions.c.token_hash == request.state.identity.token_hash
            )
        )
    response.delete_cookie(
        auth.cookie_name(),
        path="/",
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite="lax",
    )


@router.post("/password")
async def change_password(payload: PasswordIn, request: Request, response: Response):
    tenant = require_tenant()
    async with engine.connect() as conn:
        row = (
            (await conn.execute(select(auth.users).where(auth.users.c.id == tenant.id)))
            .mappings()
            .one()
        )
    if not await auth.verify_password(payload.current_password, row["password_hash"]):
        raise HTTPException(400, "当前密码不正确")
    if payload.current_password == payload.new_password:
        raise HTTPException(400, "新密码不能与当前密码相同")
    hashed = await auth.hash_password(payload.new_password)
    async with engine.begin() as conn:
        changed = (
            (
                await conn.execute(
                    update(auth.users)
                    .where(
                        auth.users.c.id == tenant.id,
                        auth.users.c.password_hash == row["password_hash"],
                    )
                    .values(password_hash=hashed, must_change_password=False)
                    .returning(auth.users)
                )
            )
            .mappings()
            .first()
        )
        if not changed:
            raise HTTPException(409, "密码已变更，请重新登录")
        await conn.execute(delete(auth.sessions).where(auth.sessions.c.user_id == tenant.id))
        token, csrf = await auth.issue_session(tenant.id, conn=conn)
    set_cookie(response, token)
    return {"user": auth.public_user(changed), "csrf_token": csrf}


@router.get("/users")
async def list_users():
    require_admin()
    async with engine.connect() as conn:
        rows = (
            (await conn.execute(select(auth.users).order_by(auth.users.c.created_at)))
            .mappings()
            .all()
        )
    return {
        "items": [
            {**auth.public_user(r), "disabled": r["disabled"], "created_at": r["created_at"]}
            for r in rows
        ]
    }


@router.post("/users", status_code=201)
async def create_user(payload: UserIn):
    require_admin()
    try:
        tenant = await auth.provision_user(
            payload.username.lower(),
            payload.display_name,
            payload.password,
            is_admin=payload.is_admin,
        )
    except IntegrityError as exc:
        raise HTTPException(409, "账号已存在") from exc
    return {"user": user_payload(tenant)}


@router.patch("/users/{user_id}")
async def update_user(user_id: UUID, payload: UserStateIn):
    actor = require_admin()
    if user_id == actor.id:
        raise HTTPException(400, "不能停用自己的账号")
    async with engine.begin() as conn:
        row = (
            (
                await conn.execute(
                    update(auth.users)
                    .where(auth.users.c.id == user_id)
                    .values(disabled=payload.disabled)
                    .returning(auth.users)
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise HTTPException(404, "账号不存在")
        if payload.disabled:
            await conn.execute(delete(auth.sessions).where(auth.sessions.c.user_id == user_id))
    return {"user": {**auth.public_user(row), "disabled": row["disabled"]}}


@router.get("/audit")
async def list_audit():
    tenant = require_tenant()
    async with engine.connect() as conn:
        query = (
            select(auth.audit_events)
            .where(auth.audit_events.c.actor_id == tenant.id)
            .order_by(auth.audit_events.c.created_at.desc())
            .limit(100)
        )
        rows = (await conn.execute(query)).mappings().all()
    return {"items": [dict(r) for r in rows]}
