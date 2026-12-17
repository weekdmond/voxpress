"""Exercise actual Worker transactions in isolated PostgreSQL schemas."""

import asyncio
import csv
import io
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select

from voxpress import task_store as store, worker
from voxpress.config import settings
from voxpress.db import session_scope
from voxpress.models import Article, Task, TaskArtifact, TaskStageRun, Transcript, Video
from voxpress.pipeline.protocols import TranscriptResult
from voxpress.task_metrics import report_usage, usage_bundle
from voxpress.tenancy import attempt_media_scope, tenant_scope


async def enqueue(accounts, stage):
    task_id = accounts["ids"]["alice"][1]
    async with session_scope() as s:
        task = await s.get(Task, task_id)
        task.status = "queued"
        task.stage = stage
        task.article_id = None
    return task_id


async def expire(task_id):
    async with session_scope() as s:
        task = await s.get(Task, task_id)
        task.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)


async def claim(stage):
    claimed = await store.claim_next_task(stage, worker_name="same-worker")
    assert claimed
    return claimed


def organized(title):
    return {"title": title, "summary": "summary", "tags": [], "content_md": "article body"}


async def test_five_stages_have_separate_budgets_and_model_calls_are_counted_once(
    accounts, monkeypatch
):
    monkeypatch.setattr(settings, "task_max_stage_attempts", 1)
    monkeypatch.setattr(settings, "pipeline", "real")
    runner = worker.runner

    async def metadata(task_id):
        ctx = await runner._load_video_context(task_id)
        return runner._meta_from_cached_video(
            video=ctx.video,
            creator=ctx.creator,
            audio_path=settings.tenant_audio_dir / "same-video-id.m4a",
        )

    async def organize(_task_id):
        await report_usage(usage_bundle(input_tokens=10, cost_cny=0.1))
        await report_usage(usage_bundle(output_tokens=5, cost_pending=True))
        return dict(
            organized("finished"),
            _usage=usage_bundle(input_tokens=10, output_tokens=5, cost_cny=0.1),
        )

    monkeypatch.setattr(runner, "download_stage", metadata)
    monkeypatch.setattr(
        runner,
        "transcribe_inline",
        AsyncMock(
            return_value=TranscriptResult(
                segments=[(0, "字幕")],
                source="youtube_subtitle",
            )
        ),
    )
    monkeypatch.setattr(
        runner,
        "correct_stage",
        AsyncMock(
            return_value={
                "corrected_text": "校正",
                "correction_status": "ok",
                "_usage": usage_bundle(input_tokens=3, cost_cny=0.2),
            }
        ),
    )
    monkeypatch.setattr(runner, "organize_stage", organize)
    with tenant_scope(accounts["alice"]):
        task_id = await enqueue(accounts, "download")
        for stage in store.STAGE_SEQUENCE:
            claimed = await claim(stage)
            await worker._run_with_origin(stage, claimed)
            async with session_scope() as s:
                task = await s.get(Task, task_id)
                assert task.status == ("done" if stage == "save" else "queued"), task.error
                assert task.attempt_count == (1 if stage == "save" else 0)
        async with session_scope() as s:
            assert (await s.get(Article, task.article_id)).title == "finished"
            assert (await s.get(Transcript, task.video_id)).corrected_text == "校正"
            assert await s.get(TaskArtifact, task_id) is None

    client = accounts["a"]
    detail = (await client.get(f"/api/tasks/{task_id}/detail")).json()
    runs = detail["stage_runs"]
    assert [r["attempt"] for r in runs] == [1] * 5
    assert (
        runs[1]["provider"] == "youtube"
        and runs[1]["cost_cny"] == 0
        and not runs[1]["cost_pending"]
    )
    assert detail["cost_cny"] == 0.3 and detail["cost_pending"] and detail["total_tokens"] == 18
    summary = (await client.get("/api/tasks/summary")).json()
    assert summary["today_cost_pending"] and summary["today_cost_cny"] == 0.3
    assert (await client.get("/api/articles")).json()["items"][0]["cost_pending"]
    row = next(csv.DictReader(io.StringIO((await client.get("/api/tasks/export")).text)))
    assert row["费用状态"] == "待核" and row["成本(¥)"] == "0.3"


async def test_expired_owner_cannot_publish_or_renew_and_cap_does_not_starve_queue(
    accounts, monkeypatch
):
    monkeypatch.setattr(settings, "task_max_stage_attempts", 2)
    with tenant_scope(accounts["alice"]):
        task_id = await enqueue(accounts, "organize")
        first = await claim("organize")
        await store.record_usage(
            task_id, first.lease_owner, "organize", usage_bundle(input_tokens=2, cost_cny=0.2)
        )
        await expire(task_id)
        assert not await store.heartbeat(task_id, lease_owner=first.lease_owner)
        with pytest.raises(store.LeaseLost):
            async with store.stage_result(
                task_id, first.lease_owner, "organize", next_stage="save", detail="old", progress=92
            ):
                pytest.fail("expired owner entered business write")
        second = await claim("organize")
        assert second.lease_owner != first.lease_owner
        assert not await store.mark_task_failed(
            task_id, lease_owner=first.lease_owner, error="late failure"
        )
        with pytest.raises(store.LeaseLost):
            await store.cancel_task(task_id, lease_owner=first.lease_owner)
        with pytest.raises(store.LeaseLost):
            await store.record_usage(
                task_id, first.lease_owner, "organize", usage_bundle(cost_cny=99)
            )
        await store.record_usage(
            task_id, second.lease_owner, "organize", usage_bundle(input_tokens=3, cost_cny=0.3)
        )
        await expire(task_id)
        async with session_scope() as s:
            other = Task(source_url="second", stage="organize")
            s.add(other)
        assert (await claim("organize")).id == other.id
        async with session_scope() as s:
            task = await s.get(Task, task_id)
            assert task.status == "failed" and "上限" in task.error and task.lease_owner is None
            assert task.input_tokens == 5 and float(task.cost_cny) == 0.5
            runs = (
                await s.scalars(
                    select(TaskStageRun)
                    .where(TaskStageRun.task_id == task_id)
                    .order_by(TaskStageRun.attempt)
                )
            ).all()
            assert [(run.attempt, run.status, run.input_tokens) for run in runs] == [
                (1, "failed", 2),
                (2, "failed", 3),
            ]


async def test_late_organizer_cannot_replace_newer_artifact_or_advance_again(accounts, monkeypatch):
    started, finish = asyncio.Event(), asyncio.Event()

    async def organize(_task_id):
        if not started.is_set():
            started.set()
            await finish.wait()
            return organized("old")
        return organized("new")

    monkeypatch.setattr(worker.runner, "organize_stage", organize)
    with tenant_scope(accounts["alice"]):
        task_id = await enqueue(accounts, "organize")
        old = await claim("organize")
        stale = asyncio.create_task(worker._run_with_origin("organize", old))
        try:
            await asyncio.wait_for(started.wait(), 3)
            await expire(task_id)
            await worker._run_with_origin("organize", await claim("organize"))
        finally:
            finish.set()
            await stale
        assert not await store.mark_task_failed(task_id, lease_owner=old.lease_owner, error="late")
        async with session_scope() as s:
            task = await s.get(Task, task_id)
            assert (task.status, task.stage, task.attempt_count) == ("queued", "save", 0)
            assert (await s.get(TaskArtifact, task_id)).organized["title"] == "new"


async def test_atomic_save_rolls_back_and_manual_resume_owns_separate_artifact(
    accounts, monkeypatch
):
    real_save = worker.runner.save_stage

    async def fail_after_write(*args, **kwargs):
        await real_save(*args, **kwargs)
        raise RuntimeError("simulated save failure")

    with tenant_scope(accounts["alice"]):
        task_id = await enqueue(accounts, "save")
        async with session_scope() as s:
            s.add(Transcript(video_id="same-video-id", raw_text="原文", segments=[[0, "原文"]]))
            s.add(TaskArtifact(task_id=task_id, organized=organized("new article")))
            s.add(TaskStageRun(task_id=task_id, stage="organize", status="done", cost_cny=0.4))
        old = await claim("save")
        await expire(task_id)
        current = await claim("save")
        await worker._run_with_origin("save", old)
        async with session_scope() as s:
            assert (await s.get(TaskArtifact, task_id)).organized["title"] == "new article"
            assert (await s.get(Task, task_id)).lease_owner == current.lease_owner
        monkeypatch.setattr(worker.runner, "save_stage", fail_after_write)
        await worker._run_with_origin("save", current)
        async with session_scope() as s:
            assert (await s.get(Article, accounts["ids"]["alice"][0])).title == "alice article"
            assert (await s.get(Task, task_id)).status == "failed"
            assert await s.get(TaskArtifact, task_id)
        monkeypatch.setattr(worker.runner, "save_stage", real_save)
    response = await accounts["a"].post(
        "/api/tasks/rerun", json={"mode": "resume", "task_ids": [str(task_id)]}
    )
    new_id = UUID(response.json()["task_ids"][0])
    with tenant_scope(accounts["alice"]):
        await worker._run_with_origin("save", await claim("save"))
        async with session_scope() as s:
            rerun = await s.get(Task, new_id)
            assert rerun.rerun_of_task_id == task_id and rerun.status == "done"
            assert (await s.get(Article, rerun.article_id)).title == "new article"
            assert rerun.cost_cny == 0 and float((await s.get(Task, task_id)).cost_cny) == 0.4
            assert await s.get(TaskArtifact, new_id) is None
            assert await s.get(TaskArtifact, task_id)


async def test_retry_delay_and_permanent_error(accounts, monkeypatch):
    monkeypatch.setattr(
        worker.runner,
        "download_stage",
        AsyncMock(
            side_effect=[
                httpx.ConnectTimeout("offline"),
                ValueError("invalid"),
            ]
        ),
    )
    with tenant_scope(accounts["alice"]):
        task_id = await enqueue(accounts, "download")
        await worker._run_with_origin("download", await claim("download"))
        assert not await store.claim_next_task("download", worker_name="too soon")
        async with session_scope() as s:
            task = await s.get(Task, task_id)
            assert task.status == "queued" and task.attempt_count == 1
            task.run_after = datetime.now(timezone.utc) - timedelta(seconds=1)
        await worker._run_with_origin("download", await claim("download"))
        async with session_scope() as s:
            task = await s.get(Task, task_id)
            assert task.status == "failed" and task.attempt_count == 2


async def test_stale_transcriber_cannot_save_or_clear_replacement_files(accounts, monkeypatch):
    with tenant_scope(accounts["alice"]):
        task_id = await enqueue(accounts, "transcribe")
        old = await claim("transcribe")
        roots = (settings.tenant_audio_dir, settings.tenant_video_dir)

        async def transcribe(_id, _owner):
            await expire(task_id)
            await claim("transcribe")
            return TranscriptResult([(0, "stale")])

        monkeypatch.setattr(worker.runner, "transcribe_inline", transcribe)
        with attempt_media_scope(*roots):
            path = settings.tenant_audio_dir / "same-video-id.m4a"
            path.write_bytes(b"replacement")
            with attempt_media_scope(*roots):
                old_path = settings.tenant_audio_dir / "same-video-id.m4a"
                old_path.write_bytes(b"old")
                await worker._run_with_origin("transcribe", old)
            assert not old_path.exists() and path.read_bytes() == b"replacement"
        async with session_scope() as s:
            assert await s.get(Transcript, "same-video-id") is None
            assert (await s.get(Video, "same-video-id")).title == "alice private video"


async def test_expiration_during_final_write_rolls_back_cleanup_and_article(accounts, monkeypatch):
    with tenant_scope(accounts["alice"]):
        task_id = await enqueue(accounts, "save")
        async with session_scope() as s:
            s.add(TaskArtifact(task_id=task_id, organized=organized("keep")))
        claimed = await claim("save")
        with pytest.raises(store.LeaseLost):
            async with store.stage_result(
                task_id,
                claimed.lease_owner,
                "save",
                next_stage=None,
                progress=100,
                detail="done",
            ) as (s, task):
                article = await s.get(Article, accounts["ids"]["alice"][0])
                article.title = "must roll back"
                task.article_id = article.id
                await s.delete(await s.get(TaskArtifact, task_id))
                monkeypatch.setattr(store, "_db_now", AsyncMock(return_value=task.lease_expires_at))
        async with session_scope() as s:
            assert (await s.get(Article, accounts["ids"]["alice"][0])).title == "alice article"
            assert (await s.get(TaskArtifact, task_id)).organized["title"] == "keep"
            assert (await s.get(Task, task_id)).status == "running"


async def test_audio_fallback_is_billable_but_skipped_correction_is_not(accounts, monkeypatch):
    monkeypatch.setattr(settings, "pipeline", "real")
    monkeypatch.setattr(
        worker.runner, "current_whisper_model", AsyncMock(return_value="qwen3-asr-flash-filetrans")
    )
    monkeypatch.setattr(worker.runner, "auto_correct_enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(
        worker.runner,
        "transcribe_inline",
        AsyncMock(
            return_value=TranscriptResult(
                [(0, "audio")],
                source="youtube_audio_fallback",
            )
        ),
    )
    with tenant_scope(accounts["alice"]):
        task_id = await enqueue(accounts, "transcribe")
        await worker._run_with_origin("transcribe", await claim("transcribe"))
        async with session_scope() as s:
            task = await s.get(Task, task_id)
            assert task.stage == "organize" and not task.cost_pending
            assert float(task.cost_cny) == 0.0132
            assert (await s.get(Transcript, task.video_id)).correction_status == "skipped"


async def test_paid_model_response_survives_later_failure(accounts, monkeypatch):
    from voxpress.pipeline.dashscope import DashScopeChatClient

    async def post(*args, **kwargs):
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"title":"ok"}'}}],
                "usage": {"prompt_tokens": 3500, "completion_tokens": 1500},
            },
        )

    async def organize(_task_id):
        await DashScopeChatClient().chat_json_result(
            model="qwen3.6-plus",
            system="",
            user="",
            temperature=0.1,
            timeout_sec=1,
        )
        raise RuntimeError("next step failed")

    monkeypatch.setattr(settings, "pipeline", "real")
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(worker.runner, "organize_stage", organize)
    with tenant_scope(accounts["alice"]):
        task_id = await enqueue(accounts, "organize")
        await worker._run_with_origin("organize", await claim("organize"))
        async with session_scope() as s:
            task = await s.get(Task, task_id)
            assert task.status == "failed" and task.cost_pending
            assert task.total_tokens == 5000 and float(task.cost_cny) == 0.025


async def test_cached_download_has_one_owner_and_fetches_audio_only_in_transcription(
    accounts, monkeypatch
):
    from voxpress.media_store import media_store
    from voxpress.tenancy import object_key_prefix

    with tenant_scope(accounts["alice"]):
        task_id = await enqueue(accounts, "download")
        key = object_key_prefix() + "douyin/audio/same-video-id.m4a"
        async with session_scope() as s:
            video = await s.get(Video, "same-video-id")
            video.audio_object_key = key
        has_object = AsyncMock(return_value=True)
        download = AsyncMock()
        monkeypatch.setattr(media_store, "has_object", has_object)
        monkeypatch.setattr(media_store, "is_enabled", AsyncMock(return_value=True))
        monkeypatch.setattr(media_store, "download_file", download)
        claims = await asyncio.gather(
            *(store.claim_next_task("download", worker_name=name) for name in ["one", "two"])
        )
        (claimed,) = [item for item in claims if item is not None]
        await worker._run_with_origin("download", claimed)
        has_object.assert_awaited_once_with(key)
        download.assert_not_awaited()
        transcribe = await claim("transcribe")
        with attempt_media_scope(settings.tenant_audio_dir, settings.tenant_video_dir):
            path = await worker.runner.prepare_audio(task_id, transcribe.lease_owner)
            assert path.parent == settings.tenant_audio_dir
            download.assert_awaited_once_with(key, path=path)
