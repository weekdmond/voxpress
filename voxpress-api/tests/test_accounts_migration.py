"""Rehearse production upgrade and owner adoption on a disposable database."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from voxpress import auth
from voxpress.config import settings
from voxpress.db import engine, session_scope
from voxpress.local_sources import submit_import
from voxpress.text_import import parse_text
from voxpress.tenancy import Tenant, tenant_scope
from voxpress.runtime_settings import load_dashscope_runtime_settings

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.getenv("VOXPRESS_TEST_DATABASE"), reason="Requires disposable VOXPRESS_TEST_DATABASE"
    ),
]


async def test_legacy_adoption_and_future_migrations(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "pipeline", "stub")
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

    async def command(*args, password=None, expected_error=None):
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
        if expected_error:
            assert process.returncode != 0 and expected_error in err.decode(), err.decode()
            return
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
            # Older workers counted all stages together. Preserve their usage while
            # granting a fresh budget to a task waiting for its next stage.
            await conn.execute(text("""
                INSERT INTO public.tasks
                    (id, source_url, title_guess, stage, status, progress, attempt_count, run_after,
                     trigger_kind, input_tokens, output_tokens, total_tokens, cost_cny)
                VALUES (gen_random_uuid(), 'queued', '', 'save', 'queued', 92, 5, now(),
                        'manual', 50, 10, 60, 0),
                       (gen_random_uuid(), 'running', '', 'save', 'running', 92, 6, now(),
                        'manual', 50, 10, 60, 0.3)
            """))
            await conn.execute(text("""
                INSERT INTO public.task_stage_runs
                    (id, task_id, stage, status, provider, input_tokens, output_tokens, total_tokens, cost_cny)
                SELECT gen_random_uuid(), id, 'organize', 'done', 'dashscope', 50, 10, 60, cost_cny
                FROM public.tasks
            """))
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
            tasks = (await conn.execute(text(f"""
                SELECT t.status, t.attempt_count, t.cost_pending, r.attempt,
                       r.total_tokens, r.cost_cny, r.cost_pending
                FROM "{schema}".tasks t JOIN "{schema}".task_stage_runs r ON r.task_id = t.id
                ORDER BY t.status
            """))).all()
            assert tasks[0] == ("queued", 0, True, 1, 60, 0, True)
            assert tasks[1][:5] == ("running", 1, False, 1, 60)
            assert float(tasks[1].cost_cny) == 0.3 and not tasks[1][-1]
            assert after["asr_terms"] == []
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
                assert await conn.scalar(
                    text("""
                        SELECT count(*) FROM information_schema.columns WHERE table_schema=:schema
                        AND (table_name, column_name) IN (
                          ('creators', 'asr_terms'), ('transcripts', 'asr_timeline'),
                          ('tasks', 'failure_code'), ('tasks', 'asr_job'), ('task_stage_runs', 'asr_provider_id')
                        )
                    """),
                    {"schema": current},
                ) == 5
                assert (
                    await conn.scalar(text(f'SELECT version_num FROM "{current}".alembic_version'))
                    == "e471cf264b38"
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
        owner = Tenant(UUID(result["user"]["id"]), "owner")
        version = parse_text("source.txt", b"identical")
        request_id = uuid4()
        for tenant in (owner, newcomer):
            with tenant_scope(tenant):
                async with session_scope() as session:
                    source, task = await submit_import(session, version, request_id, "organize")
                    assert task.video_id == source.video_id and task.stage == "organize"
                    assert source.authorized_by == tenant.id
        await command(
            "alembic", "downgrade", "b7d6e5f4a321",
            expected_error="Local imports or undated sources exist",
        )
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT to_regclass('public.local_sources')")) is None
            for current in (owner.schema, newcomer.schema):
                assert await conn.scalar(text(f'SELECT original FROM "{current}".local_sources')) == b"identical"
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
