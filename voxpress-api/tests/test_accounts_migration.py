"""Rehearse production upgrade and owner adoption on a disposable database."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from sqlalchemy import select, text
from voxpress import auth
from voxpress.config import settings
from voxpress.db import engine
from voxpress.tenancy import tenant_scope
from voxpress.runtime_settings import load_dashscope_runtime_settings

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.getenv("VOXPRESS_TEST_DATABASE"), reason="Requires disposable VOXPRESS_TEST_DATABASE"
    ),
]


async def test_legacy_adoption_and_future_migrations(tmp_path):
    assert "voxpress_auth_test_" in settings.db_url
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT to_regclass('public.creators')")) is None
        assert await conn.scalar(text("SELECT to_regclass('public.app_users')")) is None
    env = {
        **os.environ,
        "VOXPRESS_DASHSCOPE_API_KEY": "LEGACY-ENV-SECRET",
        "VOXPRESS_AUDIO_DIR": str(tmp_path / "audio"),
        "VOXPRESS_VIDEO_DIR": str(tmp_path / "video"),
    }
    for key in ["REGION", "ENDPOINT", "BUCKET", "ACCESS_KEY_ID", "ACCESS_KEY_SECRET"]:
        env[f"VOXPRESS_OSS_{key}"] = ""

    async def command(*args, password=None):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            *args,
            cwd=Path(__file__).resolve().parents[1],
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await process.communicate(password)
        assert process.returncode == 0, err.decode()
        return out.decode()

    try:
        await command("alembic", "upgrade", "f1a2b3c4d5e6")
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO public.creators (platform,external_id,handle,name,verified,followers,total_likes,video_count) VALUES ('douyin','original','original','original creator',false,7,8,9)"
                )
            )
            before = await conn.scalar(text("SELECT to_jsonb(c) FROM public.creators c"))
            await conn.execute(
                text(
                    "INSERT INTO public.settings(key,value) VALUES ('cookie', '{\"text\":\"PRIVATE-COOKIE\"}'::jsonb)"
                )
            )
        (tmp_path / "audio").mkdir()
        (tmp_path / "audio" / "original.m4a").write_bytes(b"unchanged-media")
        await command("alembic", "upgrade", "head")
        result = json.loads(
            await command(
                "voxpress.accounts",
                "bootstrap",
                "--username",
                "owner",
                "--password-stdin",
                password=b"Owner-Initial-Password!\n",
            )
        )
        schema = result["schema"]
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT to_regclass('public.creators')")) is None
            after = await conn.scalar(text(f'SELECT to_jsonb(c) FROM "{schema}".creators c'))
            assert {k: after[k] for k in before} == before
            assert after["imported_by_user_id"] is None
            assert after["import_method"] == "legacy_unknown"
            assert (
                await conn.scalar(
                    text(f"SELECT value->>'text' FROM \"{schema}\".settings WHERE key='cookie'")
                )
                == "PRIVATE-COOKIE"
            )
            assert (
                await conn.scalar(
                    text(
                        f"SELECT value->>'api_key' FROM \"{schema}\".settings WHERE key='dashscope'"
                    )
                )
                == "LEGACY-ENV-SECRET"
            )
        assert (
            tmp_path / "tenants" / result["user"]["id"].replace("-", "") / "audio" / "original.m4a"
        ).read_bytes() == b"unchanged-media"
        assert not (tmp_path / "audio" / "original.m4a").exists()
        newcomer = await auth.provision_user("newcomer", "Newcomer", "New-Private-Password!")
        with tenant_scope(newcomer):
            assert (await load_dashscope_runtime_settings()).api_key == ""
        await command("alembic", "downgrade", "f1a2b3c4d5e6")
        await command("alembic", "upgrade", "head")
        async with engine.connect() as conn:
            for current in [schema, newcomer.schema]:
                assert (
                    await conn.scalar(text(f'SELECT version_num FROM "{current}".alembic_version'))
                    == "g2a4c6e8f0b1"
                )
                assert (
                    await conn.scalar(
                        text(
                            "SELECT count(*) FROM information_schema.columns WHERE table_schema=:schema AND table_name='tasks' AND column_name='origin_request_id'"
                        ),
                        {"schema": current},
                    )
                    == 1
                )
            assert await conn.scalar(text(f'SELECT count(*) FROM "{schema}".creators')) == 1
            assert (
                await conn.scalar(text(f'SELECT count(*) FROM "{newcomer.schema}".creators')) == 0
            )
    finally:
        async with engine.begin() as conn:
            if await conn.scalar(text("SELECT to_regclass('public.app_users')")):
                for uid in (await conn.execute(select(auth.users.c.id))).scalars():
                    await conn.execute(text(f'DROP SCHEMA "tenant_{uid.hex}" CASCADE'))
                await conn.run_sync(auth.control_metadata.drop_all)
            for name in (
                await conn.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname='public'")
                )
            ).scalars():
                await conn.execute(text(f'DROP TABLE public."{name}" CASCADE'))
        await engine.dispose()
