from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

from pwdlib import PasswordHash
from sqlalchemy import (
    Table,
    Column,
    MetaData,
    Text,
    Boolean,
    DateTime,
    Integer,
    ForeignKey,
    select,
    insert,
    update,
    delete,
    text,
    func,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.dialects.postgresql import insert as pg_insert

from voxpress.config import settings
from voxpress.db import engine, Base
from voxpress.tenancy import Tenant

control_metadata = MetaData(schema="public")
users = Table(
    "app_users",
    control_metadata,
    Column("id", PGUUID(as_uuid=True), primary_key=True),
    Column("username", Text, nullable=False, unique=True),
    Column("display_name", Text, nullable=False),
    Column("password_hash", Text, nullable=False),
    Column("is_admin", Boolean, nullable=False, server_default="false"),
    Column("disabled", Boolean, nullable=False, server_default="false"),
    Column("must_change_password", Boolean, nullable=False, server_default="true"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
sessions = Table(
    "auth_sessions",
    control_metadata,
    Column("token_hash", Text, primary_key=True),
    Column(
        "user_id",
        PGUUID(as_uuid=True),
        ForeignKey("public.app_users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("csrf_token", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("last_seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("expires_at", DateTime(timezone=True), nullable=False, index=True),
)
read_grants = Table(
    "auth_read_grants",
    control_metadata,
    Column("token_hash", Text, primary_key=True),
    Column(
        "session_hash",
        Text,
        ForeignKey("public.auth_sessions.token_hash", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("expires_at", DateTime(timezone=True), nullable=False, index=True),
)
login_limits = Table(
    "auth_login_limits",
    control_metadata,
    Column("bucket", Text, primary_key=True),
    Column("attempts", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
audit_events = Table(
    "audit_events",
    control_metadata,
    Column("id", PGUUID(as_uuid=True), primary_key=True),
    Column("request_id", PGUUID(as_uuid=True), nullable=False, index=True),
    Column(
        "actor_id",
        PGUUID(as_uuid=True),
        ForeignKey("public.app_users.id", ondelete="SET NULL"),
        index=True,
    ),
    Column("action", Text, nullable=False),
    Column("method", Text, nullable=False),
    Column("path", Text, nullable=False),
    Column("status_code", Integer),
    Column("peer_ip", Text),
    Column("forwarded_for", Text),
    Column("cf_connecting_ip", Text),
    Column("user_agent", Text),
    Column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    ),
    Column("completed_at", DateTime(timezone=True)),
)

password_hasher = PasswordHash.recommended()
_dummy_hash = password_hasher.hash(secrets.token_urlsafe(32))


def now():
    return datetime.now(timezone.utc)


def cookie_name():
    return "__Host-speechfolio_session" if settings.auth_cookie_secure else "speechfolio_session"


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def as_tenant(row) -> Tenant:
    return Tenant(
        row["id"],
        row["username"],
        row["display_name"],
        row["is_admin"],
        row["must_change_password"],
    )


def public_user(row) -> dict:
    return {
        key: row[key]
        for key in ("id", "username", "display_name", "is_admin", "must_change_password")
    }


async def ensure_control_schema():
    async with engine.begin() as conn:
        await conn.run_sync(control_metadata.create_all)


async def active_tenants() -> list[Tenant]:
    async with engine.connect() as conn:
        rows = (
            (
                await conn.execute(
                    select(users).where(users.c.disabled.is_(False)).order_by(users.c.created_at)
                )
            )
            .mappings()
            .all()
        )
    return [as_tenant(row) for row in rows]


async def hash_password(password: str) -> str:
    return await asyncio.to_thread(password_hasher.hash, password)


async def verify_password(password: str, stored: str | None) -> bool:
    try:
        result = await asyncio.to_thread(password_hasher.verify, password, stored or _dummy_hash)
        return bool(result and stored)
    except (ValueError, TypeError):
        return False


async def allow_login(username: str, peer_ip: str) -> bool:
    window = int(time.time()) // 900
    # The transport peer is used for throttling. Forwarded headers are never trusted here.
    for category, value, limit in [("peer", peer_ip, 100), ("user", username, 10)]:
        bucket = f"{category}:{window}:{token_digest(value)}"
        async with engine.begin() as conn:
            statement = pg_insert(login_limits).values(bucket=bucket, attempts=1)
            statement = statement.on_conflict_do_update(
                index_elements=["bucket"], set_={"attempts": login_limits.c.attempts + 1}
            ).returning(login_limits.c.attempts)
            attempts = (await conn.execute(statement)).scalar_one()
        if attempts > limit:
            return False
    return True


@dataclass(frozen=True)
class Identity:
    tenant: Tenant
    token_hash: str
    csrf_token: str


async def identify(token: str | None, *, touch=True) -> Identity | None:
    if not token or not 40 <= len(token) <= 128:
        return None
    digest = token_digest(token)
    cutoff = now() - timedelta(minutes=settings.auth_idle_minutes)
    async with engine.begin() as conn:
        row = (
            (
                await conn.execute(
                    select(users, sessions.c.csrf_token, sessions.c.last_seen_at)
                    .join(sessions, sessions.c.user_id == users.c.id)
                    .where(
                        sessions.c.token_hash == digest,
                        users.c.disabled.is_(False),
                        sessions.c.expires_at > now(),
                        sessions.c.last_seen_at > cutoff,
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        if touch and row["last_seen_at"] < now() - timedelta(seconds=30):
            await conn.execute(
                update(sessions).where(sessions.c.token_hash == digest).values(last_seen_at=now())
            )
    return Identity(as_tenant(row), digest, row["csrf_token"])


async def session_is_valid(digest: str) -> bool:
    async with engine.connect() as conn:
        return bool(
            (
                await conn.execute(
                    select(sessions.c.token_hash)
                    .join(users, users.c.id == sessions.c.user_id)
                    .where(
                        sessions.c.token_hash == digest,
                        users.c.disabled.is_(False),
                        sessions.c.expires_at > now(),
                        sessions.c.last_seen_at
                        > now() - timedelta(minutes=settings.auth_idle_minutes),
                    )
                )
            ).scalar()
        )


async def issue_session(user_id: UUID, *, conn=None) -> tuple[str, str]:
    token = secrets.token_urlsafe(48)
    csrf = secrets.token_urlsafe(32)
    statement = insert(sessions).values(
        token_hash=token_digest(token),
        user_id=user_id,
        csrf_token=csrf,
        expires_at=now() + timedelta(hours=settings.auth_session_hours),
    )
    if conn is not None:
        await conn.execute(statement)
    else:
        async with engine.begin() as connection:
            await connection.execute(statement)
    return token, csrf


async def provision_user(
    username: str,
    display_name: str,
    password: str,
    *,
    is_admin=False,
    adopt_legacy=False,
    must_change_password=True,
):
    from voxpress import models  # noqa: F401
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    user_id = uuid4()
    tenant = Tenant(user_id, username, display_name, is_admin, must_change_password)
    hashed = await hash_password(password)
    async with engine.begin() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(88031203)"))
        if adopt_legacy:
            assert not (await conn.execute(select(func.count()).select_from(users))).scalar_one(), (
                "Owner already provisioned"
            )
            assert (await conn.execute(text("SELECT to_regclass('public.creators')"))).scalar(), (
                "No legacy dataset to adopt"
            )
        await conn.execute(
            insert(users).values(
                id=user_id,
                username=username,
                display_name=display_name,
                password_hash=hashed,
                is_admin=is_admin,
                must_change_password=must_change_password,
            )
        )
        await conn.execute(text(f'CREATE SCHEMA "{tenant.schema}"'))
        if adopt_legacy:
            for table in [*Base.metadata.sorted_tables, None]:
                name = table.name if table is not None else "alembic_version"
                await conn.execute(
                    text(f'ALTER TABLE public."{name}" SET SCHEMA "{tenant.schema}"')
                )
            # Existing environment secrets belong only to the original owner.
            from voxpress.runtime_settings import (
                build_dashscope_runtime_settings,
                build_oss_runtime_settings,
            )
            from dataclasses import asdict

            for key, builder in [
                ("dashscope", build_dashscope_runtime_settings),
                ("oss", build_oss_runtime_settings),
            ]:
                old = (
                    await conn.execute(
                        text(f'SELECT value FROM "{tenant.schema}".settings WHERE key=:key'),
                        {"key": key},
                    )
                ).scalar()
                value = asdict(builder(old))
                await conn.execute(
                    text(
                        f'INSERT INTO "{tenant.schema}".settings(key,value) VALUES (:key,CAST(:value AS jsonb)) ON CONFLICT(key) DO UPDATE SET value=excluded.value'
                    ),
                    {"key": key, "value": __import__("json").dumps(value)},
                )
        else:
            await conn.run_sync(
                lambda c: Base.metadata.create_all(
                    c.execution_options(schema_translate_map={None: tenant.schema})
                )
            )
            cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
            cfg.set_main_option(
                "script_location", str(Path(__file__).resolve().parents[1] / "alembic")
            )
            head = ScriptDirectory.from_config(cfg).get_current_head()
            await conn.execute(
                text(
                    f'CREATE TABLE "{tenant.schema}".alembic_version(version_num varchar(32) NOT NULL PRIMARY KEY)'
                )
            )
            await conn.execute(
                text(f'INSERT INTO "{tenant.schema}".alembic_version VALUES (:head)'),
                {"head": head},
            )
    return tenant


async def start_audit(request, request_id: UUID, actor_id: UUID | None):
    event_id = uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            insert(audit_events).values(
                id=event_id,
                request_id=request_id,
                actor_id=actor_id,
                action="http.write",
                method=request.method,
                path=request.url.path[:500],
                peer_ip=request.client.host if request.client else None,
                forwarded_for=request.headers.get("x-forwarded-for", "")[:1024],
                cf_connecting_ip=request.headers.get("cf-connecting-ip", "")[:100],
                user_agent=request.headers.get("user-agent", "")[:300],
            )
        )
    return event_id


async def finish_audit(event_id, status: int, actor_id=None):
    values = {"status_code": status, "completed_at": now()}
    if actor_id is not None:
        values["actor_id"] = actor_id
    async with engine.begin() as conn:
        await conn.execute(
            update(audit_events).where(audit_events.c.id == event_id).values(**values)
        )


async def prune_auth_history():
    async with engine.begin() as conn:
        await conn.execute(delete(read_grants).where(read_grants.c.expires_at <= now()))
        await conn.execute(delete(sessions).where(sessions.c.expires_at < now()))
        await conn.execute(
            delete(login_limits).where(login_limits.c.created_at < now() - timedelta(days=2))
        )
        await conn.execute(
            delete(audit_events).where(audit_events.c.created_at < now() - timedelta(days=180))
        )
