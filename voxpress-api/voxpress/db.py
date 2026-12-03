from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy import event, text
from sqlalchemy.orm import DeclarativeBase, Session

from voxpress.config import settings
from voxpress.tenancy import require_tenant


class Base(DeclarativeBase):
    pass


engine = create_async_engine(
    settings.db_url,
    echo=False,
    pool_pre_ping=True,
)

SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


@event.listens_for(Session, "after_begin")
def _bind_workspace(session, transaction, connection) -> None:
    tenant = require_tenant()
    # SET LOCAL is reset at transaction end, including on pooled connections.
    # Never include public: a missing tenant table must fail closed.
    connection.execute(
        text("SELECT set_config('search_path', :path, true)"),
        {"path": f'"{tenant.schema}", pg_catalog'},
    )


async def get_session() -> AsyncIterator[AsyncSession]:
    require_tenant()
    async with SessionLocal() as session:
        yield session


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    require_tenant()
    async with SessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
