"""Offline refresh, accounting and concurrency checks against disposable tenant schemas."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from voxpress import creator_sync, worker
from voxpress.config import settings
from voxpress.db import session_scope
from voxpress.douyin_access import DouyinIssue, ScrapeError
from voxpress.failures import classify_message
from voxpress.models import Creator, SystemJobRun, Task, TaskStageRun, Video
from voxpress.pipeline import douyin_client, douyin_web
from voxpress.pipeline.dashscope import AsrJobFailed
from voxpress.task_recovery import compensate_failures
from voxpress.tenancy import Tenant, tenant_scope

MONITOR = "/api/system-jobs/monitor"
RECOVER = "/api/system-jobs/recover"


async def failed(s, error="读取视频详情超时", *, age=60, archived=False, **kwargs):
    video_id = str(uuid4())
    url = f"https://www.douyin.com/video/{video_id}"
    s.add(
        Video(
            id=video_id,
            creator_id=1,
            title="example",
            duration_sec=42,
            source_url=url,
            audio_object_key="private/key" if archived else None,
        )
    )
    await s.flush()
    when = datetime.now(timezone.utc) - timedelta(minutes=age)
    task = Task(
        source_url=url,
        video_id=video_id,
        title_guess="example",
        creator_id=1,
        status="failed",
        trigger_kind="auto",
        started_at=when,
        finished_at=when,
        error=error,
        **kwargs,
    )
    s.add(task)
    await s.flush()
    return task


@pytest.mark.parametrize(
    "error,category",
    [
        ("ASR 任务失败: FILE_DOWNLOAD_FAILED", "asr_download"),
        ("ASR 任务超时: ... (RUNNING)", "model_timeout"),
        ("YouTube 音频下载失败: Requested format is not available", "format"),
        ("百炼转写失败（SUCCESS_WITH_NO_VALID_FRAGMENT）", "no_speech"),
        ("抖音拒绝访问视频详情（HTTP 403）", "denied"),
        ("ffmpeg 抽取音频失败。", "invalid_audio"),
    ],
)
def test_historical_reasons(error, category):
    assert classify_message("transcribe", error) == category


@pytest.mark.parametrize(
    "code,category,retry",
    [
        ("FILE_DOWNLOAD_FAILED", "asr_download", True),
        ("CONTENT_LENGTH_CHECK_FAILED", "asr_download", True),
        ("SUCCESS_WITH_NO_VALID_FRAGMENT", "no_speech", False),
        ("ASR_RESPONSE_HAVE_NO_WORDS", "no_speech", False),
        ("AUDIO_DECODE_FAILED", "invalid_audio", False),
        ("MODEL_TIMEOUT", "model_timeout", False),
        ("https://signed.example/secret", "other", False),
    ],
)
def test_asr_policy(code, category, retry):
    exc = AsrJobFailed(code)
    assert worker._failure_policy("transcribe", exc) == (category, retry)
    assert "secret" not in str(exc)
    assert not worker._failure_policy("transcribe", httpx.ReadTimeout("unknown"))[1]


async def test_browser_queue_and_network_are_distinct(monkeypatch):
    with tenant_scope(Tenant(uuid4(), "test", "test")):
        monkeypatch.setattr(douyin_client, "_slots", asyncio.Semaphore(0))
        monkeypatch.setattr(douyin_client, "_QUEUE_TIMEOUT", 0.001)
        with pytest.raises(ScrapeError) as caught:
            await douyin_client.read_page("user", "alice", "test")
        assert caught.value.issue.reason == "browser_busy"
    page = AsyncMock()
    page.on = lambda *args: None
    page.remove_listener = lambda *args: None
    page.goto.side_effect = douyin_web.Error("net::ERR_CONNECTION_RESET private")
    result = await douyin_web._read(page, "user", "alice", 1)
    assert result["issue"]["reason"] == "network" and "private" not in str(result)


@pytest.mark.parametrize(
    "reason,attempts",
    [
        ("auth_required", 1),
        ("access_denied", 1),
        ("verification_required", 1),
        ("rate_limited", 1),
        ("network", 2),
        ("timeout", 2),
    ],
)
async def test_profile_retry_is_bounded(reason, attempts, monkeypatch):
    error = ScrapeError(DouyinIssue(stage="profile", reason=reason))
    fetch = AsyncMock(side_effect=error)
    monkeypatch.setattr(creator_sync, "fetch_creator_page", fetch)
    monkeypatch.setattr(creator_sync.asyncio, "sleep", AsyncMock())
    with pytest.raises(ScrapeError):
        await creator_sync._fetch_for_refresh("alice", "test", 5)
    assert fetch.await_count == attempts
    assert worker._failure_policy("download", error)[1] == (attempts == 2)


async def test_legacy_review_and_mixed_batch(accounts):
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            tasks = [
                await failed(
                    s, "Requested format is not available", stage="transcribe", cost_pending=True
                ),
                await failed(
                    s,
                    "ASR 任务失败: FILE_DOWNLOAD_FAILED",
                    stage="transcribe",
                    cost_pending=True,
                    archived=True,
                ),
                await failed(
                    s, "ASR 任务超时: RUNNING", stage="transcribe", cost_pending=True, archived=True
                ),
                await failed(
                    s, "FILE_DOWNLOAD_FAILED", stage="transcribe", cost_pending=True, archived=True
                ),
                await failed(s, "抖音拒绝访问视频详情（HTTP 403）"),
                await failed(
                    s, "SUCCESS_WITH_NO_VALID_FRAGMENT", stage="transcribe", archived=True
                ),
            ]
            ids = [str(t.id) for t in tasks]
            s.add(
                TaskStageRun(
                    task_id=tasks[1].id,
                    stage="transcribe",
                    model="qwen",
                    status="failed",
                    cost_pending=True,
                    cost_cny=0.125,
                )
            )
            s.add(
                SystemJobRun(
                    job_key="creator_refresh",
                    job_name="test",
                    status="failed",
                    result={
                        "platforms": {
                            "douyin": {"total": 1, "failed": 1, "skipped": 0, "refreshed": 0}
                        },
                        "failures": [
                            {"platform": "douyin", "error": "读取博主资料超时 private-url"}
                        ],
                    },
                )
            )
        assert await compensate_failures([1]) == 0
    a, b = accounts["a"], accounts["b"]
    response = await a.get(MONITOR)
    assert response.status_code == 200
    data = response.json()
    assert "private" not in response.text and "超时" in response.text
    assert data["review"]["total"] == 6
    assert data["done"] == 1 and data["failed"] == 6 and data["success_rate"] == 14.3
    assert data["cost_cny"] == 0.125 and data["pending"] == 4
    assert data["sync"]["platforms"][0]["counts"]["failed"] == 1
    items = {item["id"]: item for item in data["review"]["items"]}
    assert [items[key]["can_resume"] for key in ids] == [True, True, False, True, True, False]
    assert "归档音频" in items[ids[1]]["action"] and items[ids[4]]["check_access"]
    assert (await b.get(MONITOR)).json()["review"]["total"] == 0
    assert (await a.post(RECOVER, json={"task_ids": ids})).status_code == 422
    payload = {"task_ids": ids, "confirm_cost": True}
    assert (await a.post(RECOVER, json=payload)).json()["processed"] == 0
    payload["reviewed_ids"] = ids
    assert (await b.post(RECOVER, json=payload)).json()["processed"] == 0
    result = (await a.post(RECOVER, json=payload)).json()
    assert result["processed"] == 4 and set(result["skipped_ids"]) == {ids[2], ids[5]}
    assert (await a.post(RECOVER, json=payload)).json()["processed"] == 0
    assert (await a.get(MONITOR)).json()["review"]["total"] == 2
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            children = (await s.scalars(select(Task).where(Task.trigger_kind == "rerun"))).all()
            assert sorted(t.stage for t in children) == ["download"] + ["transcribe"] * 3
            assert (await s.get(Task, tasks[1].id)).cost_pending


async def test_scheduled_recovery_only_once_per_original(accounts, monkeypatch):
    monkeypatch.setattr(settings, "creator_auto_task_enabled", True)
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            await failed(s, failure_code="timeout", age=2)
            await failed(s, failure_code="network", age=8 * 24 * 60)
            await failed(s, failure_code="denied")
            await failed(s, failure_code="network", cost_pending=True)
            await failed(s, failure_code="model_timeout", stage="transcribe")
            await failed(s, stage="transcribe", failure_code="poll", asr_job={"run": "pending"})
            source = await failed(s, failure_code="network")
            job = await failed(
                s,
                stage="transcribe",
                failure_code="poll",
                cost_pending=True,
                asr_job={"id": "original", "run": "kept", "model": "test"},
            )
        assert await compensate_failures([2]) == 0
        result = await asyncio.gather(compensate_failures([1]), compensate_failures([1]))
        assert sum(result) == 2
        async with session_scope() as s:
            children = (await s.scalars(select(Task).where(Task.trigger_kind == "rerun"))).all()
            assert {t.rerun_of_task_id for t in children} == {source.id, job.id}
            assert (await s.get(Task, job.id)).asr_job.get("continued_by")
            for child in children:
                if child.stage == "transcribe":
                    assert child.asr_job == job.asr_job
                child.status = "failed"
                child.finished_at = source.finished_at
                child.failure_code = "network"
        assert await compensate_failures([1]) == 0
    response = await accounts["a"].get(MONITOR)
    assert {str(t.id) for t in children} <= {t["id"] for t in response.json()["review"]["items"]}


async def test_concurrent_click_and_stale_review(accounts):
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            task = await failed(s, failure_code="timeout")
            paused = await failed(s)
            replaced = await failed(s)
            s.add(
                Task(video_id=replaced.video_id, source_url=replaced.source_url, status="running")
            )
            s.add(
                Task(
                    video_id="same-video-id",
                    source_url="example",
                    trigger_kind="auto",
                    creator_id=1,
                    status="failed",
                )
            )
    client = accounts["a"]
    assert (await client.get(MONITOR)).json()["review"]["total"] == 2
    payload = {"task_ids": [str(task.id)], "confirm_cost": True}
    results = await asyncio.gather(
        client.post(RECOVER, json=payload), client.post(RECOVER, json=payload)
    )
    assert sum(r.json()["processed"] for r in results) == 1
    assert (
        await client.post("/api/tasks/rerun", json={"task_ids": [str(task.id)], "mode": "resume"})
    ).json()["processed"] == 0
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            (await s.get(Creator, 1)).processing_stopped_at = datetime.now(timezone.utc)
    payload["task_ids"] = [str(paused.id), str(replaced.id)]
    assert (await client.post(RECOVER, json=payload)).json()["processed"] == 0


async def test_worker_delays_then_classifies_denial(accounts, monkeypatch):
    from voxpress import task_store

    errors = [
        ScrapeError(DouyinIssue(stage="detail", reason="timeout")),
        ScrapeError(DouyinIssue(stage="detail", reason="access_denied", http_status=403)),
    ]
    monkeypatch.setattr(worker.runner, "download_stage", AsyncMock(side_effect=errors))
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            task = await failed(s)
            task.status = "queued"
            task.finished_at = task.error = None
        claim = await task_store.claim_next_task("download", worker_name="test")
        await worker._run_with_origin("download", claim)
        assert not await task_store.claim_next_task("download", worker_name="test")
        assert (await accounts["a"].get(MONITOR)).json()["delayed"] == 1
        async with session_scope() as s:
            task = await s.get(Task, task.id)
            assert "30 秒后重试" in task.detail
            task.run_after = task.started_at
        claim = await task_store.claim_next_task("download", worker_name="test")
        await worker._run_with_origin("download", claim)
        async with session_scope() as s:
            task = await s.get(Task, task.id)
            assert task.status == "failed" and task.failure_code == "denied"
            assert "HTTP 403" in task.error and "登录" not in task.error


async def test_scheduled_refresh_cap_and_manual_exclusion(accounts, monkeypatch):
    from voxpress import creator_refresh

    monkeypatch.setattr(settings, "creator_auto_task_enabled", True)
    summary = creator_sync.CreatorRefreshSummary(
        total=1, refreshed=1, failed=0, refreshed_ids=[1], platform_totals={"douyin": 1}
    )
    monkeypatch.setattr(creator_refresh, "refresh_all_creators", AsyncMock(return_value=summary))
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            for _ in range(6):
                await failed(s, failure_code="network")
        manual = await creator_refresh.start_creator_refresh_run(trigger_kind="manual")
        scheduled = await creator_refresh.start_creator_refresh_run()
        async with session_scope() as s:
            assert (await s.get(SystemJobRun, manual)).result["compensated"] == 0
            assert (await s.get(SystemJobRun, scheduled)).result["compensated"] == 5
        monkeypatch.setattr(settings, "creator_auto_task_enabled", False)
        assert await compensate_failures([1]) == 0
        monkeypatch.setattr(settings, "creator_auto_task_enabled", True)
        assert await compensate_failures([1]) == 1


async def test_douyin_restriction_does_not_stop_youtube(accounts, monkeypatch):
    from voxpress import youtube_sync

    issue = DouyinIssue(stage="posts", reason="verification_required")
    monkeypatch.setattr(creator_sync, "load_cookie_text", AsyncMock(return_value="test"))
    fetch = AsyncMock(side_effect=ScrapeError(issue))
    monkeypatch.setattr(creator_sync, "fetch_creator_page", fetch)
    youtube = AsyncMock(return_value=(None, [], []))
    monkeypatch.setattr(youtube_sync, "refresh_youtube_channel_by_id", youtube)
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            for platform in ["douyin", "youtube"]:
                s.add(
                    Creator(platform=platform, external_id="other", handle="@other", name="other")
                )
        summary = await creator_sync.refresh_all_creators(max_videos=1)
    assert fetch.await_count == 1 and youtube.await_count == 1
    assert summary.failed == summary.skipped == summary.refreshed == 1
    assert summary.result()["platforms"]["douyin"] == {
        "total": 2,
        "failed": 1,
        "refreshed": 0,
        "skipped": 1,
    }
    assert summary.result()["platforms"]["youtube"]["refreshed"] == 1
    assert summary.result()["failures"][0]["category"] == "verification"


async def test_douyin_extraction_owner_requires_the_same_tenant_and_video(accounts, monkeypatch):
    monkeypatch.setattr(settings, "pipeline", "real")
    monkeypatch.setattr(settings, "douyin_client", "browser")
    url = "https://www.douyin.com/video/42"
    task = Task(source_url=url, video_id="42", creator_id=1)
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            s.add(Video(id="42", creator_id=1, title="Example", duration_sec=3, source_url=url))
        assert (await worker.runner._extractor_for_task(task)).owner == "same-platform-id"
        manual = Task(source_url=url)
        assert (await worker.runner._extractor_for_task(manual)).owner == "same-platform-id"
        mismatched = Task(source_url=url, video_id="42", creator_id=2)
        assert (await worker.runner._extractor_for_task(mismatched)).owner is None
        other = Task(source_url=url, video_id="41", creator_id=1)
        assert (await worker.runner._extractor_for_task(other)).owner is None
    with tenant_scope(accounts["bob"]):
        assert (await worker.runner._extractor_for_task(task)).owner is None
