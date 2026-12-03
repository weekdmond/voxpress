import asyncio
from logging.config import fileConfig

from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

from voxpress.config import settings as vp_settings
from voxpress.db import Base
from voxpress import models  # noqa: F401  (register mappers)

config = context.config
config.set_main_option("sqlalchemy.url", vp_settings.db_url)

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    has_users = connection.execute(text("SELECT to_regclass('public.app_users')")).scalar()
    ids = (
        connection.execute(text("SELECT id FROM public.app_users ORDER BY created_at"))
        .scalars()
        .all()
        if has_users
        else []
    )
    schemas = [f"tenant_{user_id.hex}" for user_id in ids] or ["public"]
    connection.commit()
    for schema in schemas:
        connection.execute(
            text("SELECT set_config('search_path', :path, false)"), {"path": f'"{schema}", public'}
        )
        connection.commit()
        context.configure(
            connection=connection, target_metadata=target_metadata, version_table_schema=schema
        )
        with context.begin_transaction():
            context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""

    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
