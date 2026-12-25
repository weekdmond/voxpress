"""Run the OSS SDK and ASR request code with offline storage and HTTP transports."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

import httpx
import oss2
import pytest
from sqlalchemy import select

from voxpress import task_store, worker
from voxpress.config import settings
from voxpress.db import session_scope
from voxpress.media_store import MediaStoreError, OssMediaStore
from voxpress.models import Task, TaskStageRun, Video
from voxpress.pipeline import asr_audio, dashscope
from voxpress.runtime_settings import build_oss_runtime_settings, load_oss_runtime_settings
from voxpress.tenancy import Tenant, object_key_prefix, tenant_scope

CONFIG = {
    "region": "ap-southeast-1",
    "bucket": "archive",
    "asr_bucket": "asr-staging",
    "access_key_id": "test-access-id",
    "access_key_secret": "test-secret",
}
BEIJING = "https://dashscope.aliyuncs.com/api/v1"
AUDIO = b"offline audio sample"


@pytest.fixture
def storage(monkeypatch):
    state = SimpleNamespace(
        acl="private",
        location="oss-cn-beijing",
        versioning="",
        expiry="Enabled",
        prefix="tenants/",
        expected=AUDIO,
        size=len(AUDIO),
        etag="uploaded",
        uploads=[],
        deletes=[],
        fail_delete=False,
    )

    def request(_session, req, timeout):
        url = urlsplit(req.url)
        assert url.hostname == f"asr-staging.oss-{req.region}.aliyuncs.com"
        assert url.scheme == "https"
        headers = {"etag": '"uploaded"'}
        body = b""
        if req.method == "GET" and "bucketInfo" in req.params:
            body = f"""<BucketInfo><Bucket><Name>asr-staging</Name>
            <CreationDate>2026-12-01</CreationDate><StorageClass>Standard</StorageClass>
            <ExtranetEndpoint>public</ExtranetEndpoint><IntranetEndpoint>internal</IntranetEndpoint>
            <Location>{state.location}</Location><Owner><DisplayName>test</DisplayName><ID>1</ID></Owner>
            <AccessControlList><Grant>{state.acl}</Grant></AccessControlList>
            <Versioning>{state.versioning}</Versioning>
            </Bucket></BucketInfo>""".encode()
        elif req.method == "GET" and "lifecycle" in req.params:
            body = f"""<LifecycleConfiguration><Rule><ID>asr</ID><Prefix>{state.prefix}</Prefix>
            <Status>{state.expiry}</Status><Expiration><Days>1</Days></Expiration>
            </Rule></LifecycleConfiguration>""".encode()
        elif req.method == "PUT":
            assert req.headers["x-oss-forbid-overwrite"] == "true"
            assert req.data.read() == state.expected
            state.uploads.append(unquote(url.path))
        elif req.method == "HEAD":
            headers.update({"content-length": str(state.size), "etag": state.etag})
        elif req.method == "DELETE":
            state.deletes.append(unquote(url.path))
            if state.fail_delete:
                raise RuntimeError("do-not-log-secret")
        else:
            pytest.fail("Unexpected OSS operation")
        return SimpleNamespace(status=200, headers=headers, request_id="test", read=lambda: body)

    monkeypatch.setattr(oss2.http.Session, "do_request", request)
    return state


@pytest.fixture
def audio(tmp_path, monkeypatch):
    path = tmp_path / "video.m4a"
    path.write_bytes(AUDIO)
    monkeypatch.setattr(
        asr_audio,
        "load_oss_runtime_settings",
        AsyncMock(return_value=build_oss_runtime_settings(CONFIG)),
    )
    return path


@pytest.mark.parametrize(
    "host,region",
    [
        ("dashscope.aliyuncs.com", "cn-beijing"),
        ("dashscope-intl.aliyuncs.com", "ap-southeast-1"),
    ],
)
async def test_same_region_and_isolated_attempts(audio, storage, host, region, monkeypatch):
    storage.location = "oss-" + region
    monkeypatch.setattr(settings, "oss_sign_expires_sec", 60)
    monkeypatch.setattr(settings, "dashscope_asr_timeout_sec", 7200)
    for name in ("alice", "bob"):
        with tenant_scope(Tenant(uuid4(), name)):
            for _ in range(2):
                item = await asr_audio.prepare_asr_audio(audio, "archive", f"https://{host}/api/v1")
                url = urlsplit(item.url)
                assert url.netloc == f"asr-staging.oss-{region}.aliyuncs.com"
                assert url.path.startswith(f"/{object_key_prefix()}asr-temp/")
                assert url.path.endswith(".m4a") and audio.stem not in url.path
                assert int(parse_qs(url.query)["x-oss-expires"][0]) > 7200
                assert "test-access-id" not in repr(item)
                await item.discard()
    assert len(set(storage.uploads)) == 4
    assert storage.deletes == storage.uploads


@pytest.mark.parametrize(
    "attribute,bad",
    [
        ("location", "oss-ap-southeast-1"),
        ("acl", "public-read"),
        ("versioning", "Enabled"),
        ("expiry", "Disabled"),
        ("prefix", "archive/"),
        ("size", 0),
        ("etag", "wrong"),
    ],
)
async def test_invalid_upload_never_submitted(audio, storage, attribute, bad):
    setattr(storage, attribute, bad)
    with tenant_scope(Tenant(uuid4(), "alice")), pytest.raises(MediaStoreError):
        await asr_audio.prepare_asr_audio(audio, "archive", BEIJING)
    assert len(storage.uploads) == int(attribute in ("size", "etag"))
    assert storage.deletes == storage.uploads


async def test_missing_or_custom_endpoint_does_not_send_audio(audio, storage):
    with pytest.raises(RuntimeError, match="authenticated workspace"):
        await asr_audio.prepare_asr_audio(audio, "archive", BEIJING)
    with tenant_scope(Tenant(uuid4(), "alice")), pytest.raises(MediaStoreError):
        await asr_audio.prepare_asr_audio(audio, "archive", "https://custom.example/api/v1")
    assert not storage.uploads


async def test_legacy_config_uses_existing_youtube_object_without_deleting_it(audio, monkeypatch):
    asr_audio.load_oss_runtime_settings.return_value.asr_bucket = ""
    sign = AsyncMock(return_value="fixture")
    monkeypatch.setattr(asr_audio, "media_store", SimpleNamespace(sign_url=sign))
    with tenant_scope(Tenant(uuid4(), "alice")):
        key = object_key_prefix() + "youtube/audio/youtube:abc.m4a"
        item = await asr_audio.prepare_asr_audio(audio, key, BEIJING)
        await item.discard()
        with pytest.raises(MediaStoreError):
            await asr_audio.prepare_asr_audio(audio, "tenants/other/audio.m4a", BEIJING)
    sign.assert_awaited_once_with(key)


async def test_config_is_per_workspace_and_preserves_credentials(accounts):
    client = accounts["a"]
    saved = await client.patch("/api/settings", json={"oss": CONFIG})
    assert saved.is_success and "test-secret" not in saved.text
    assert saved.json()["oss"]["asr_region"] == "cn-beijing"
    assert saved.json()["oss"]["asr_bucket"] == "asr-staging"
    assert (await accounts["b"].get("/api/settings")).json()["oss"]["asr_bucket"] is None
    for bad in ("archive", "https://example.com", "bad/bucket", "a" * 64):
        response = await client.patch("/api/settings", json={"oss": {"asr_bucket": bad}})
        assert response.status_code in (400, 422)
    response = await client.patch(
        "/api/settings", json={"dashscope": {"base_url": "https://custom.example"}}
    )
    assert response.status_code == 400
    with tenant_scope(accounts["alice"]):
        assert (await load_oss_runtime_settings()).asr_bucket == "asr-staging"
    cleared = await client.patch("/api/settings", json={"oss": {"asr_bucket": ""}})
    assert cleared.json()["oss"]["asr_bucket"] is None
    with tenant_scope(accounts["alice"]):
        cfg = await load_oss_runtime_settings()
        assert not cfg.asr_bucket and cfg.access_key_secret == "test-secret"


def mock_dashscope(monkeypatch, outcomes):
    submissions = []
    client = httpx.AsyncClient

    def respond(req):
        if req.method == "POST":
            assert req.url.path == "/api/v1/services/audio/asr/transcription"
            submissions.append(json.loads(req.content)["input"]["file_url"])
            return httpx.Response(200, json={"output": {"task_id": str(len(submissions))}})
        if req.url.host == "fixture.oss-cn-beijing.aliyuncs.com":
            return httpx.Response(200, json={"transcripts": [{"text": "识别完成"}]})
        assert req.url.path == f"/api/v1/tasks/{len(submissions)}"
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == "success":
            outcome = {
                "task_status": "SUCCEEDED",
                "result": {"transcription_url": "https://fixture.oss-cn-beijing.aliyuncs.com/"},
            }
        return httpx.Response(200, json={"output": outcome})

    monkeypatch.setattr(
        dashscope.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
    )
    return submissions


@pytest.fixture
async def staged_task(accounts, monkeypatch):
    # Use the production worker and archive reader, replacing only the transport.
    assert (await accounts["a"].patch("/api/settings", json={"oss": CONFIG})).is_success
    monkeypatch.setattr(settings, "task_max_stage_attempts", 3)
    monkeypatch.setattr(settings, "pipeline", "real")
    with tenant_scope(accounts["alice"]):
        task_id = accounts["ids"]["alice"][1]
        key = object_key_prefix() + "douyin/audio/sample.m4a"
        async with session_scope() as s:
            task = await s.get(Task, task_id)
            task.status, task.stage = "queued", "transcribe"
            task.article_id = None
            (await s.get(Video, task.video_id)).audio_object_key = key

    async def download(self, object_key, *, path):
        assert object_key == key
        path.write_bytes(AUDIO)
        return path

    monkeypatch.setattr(OssMediaStore, "download_file", download)
    return task_id, key


@pytest.mark.parametrize("last_attempt", ["success", "failure"])
async def test_worker_retries_only_transcribe_and_stops_at_budget(
    accounts,
    staged_task,
    storage,
    monkeypatch,
    last_attempt,
):
    task_id, key = staged_task
    failed = {"task_status": "FAILED", "code": "FILE_DOWNLOAD_FAILED"}
    length = {"task_status": "FAILED", "code": "CONTENT_LENGTH_CHECK_FAILED"}
    submissions = mock_dashscope(
        monkeypatch, [failed, length, "success" if last_attempt == "success" else failed]
    )

    with tenant_scope(accounts["alice"]):
        for attempt in range(1, 4):
            claim = await task_store.claim_next_task("transcribe", worker_name="asr-worker")
            assert claim and claim.id == task_id
            await worker._run_with_origin("transcribe", claim)
            async with session_scope() as s:
                task = await s.get(Task, task_id)
                assert len(submissions) == attempt, task.error
                assert not task.lease_owner
                assert (await s.get(Video, task.video_id)).audio_object_key == key
                if attempt < 3:
                    assert task.stage == "transcribe" and task.status == "queued"
                    assert f"{2**attempt} 秒后重试转写" in task.detail
                    assert task.run_after > task.updated_at
                    assert (
                        await task_store.claim_next_task("transcribe", worker_name="early") is None
                    )
                    task.run_after = task.started_at
                elif last_attempt == "success":
                    assert task.stage in ("correct", "organize") and task.status == "queued"
                    assert float(task.cost_cny) > 0
                else:
                    assert task.status == "failed" and "FILE_DOWNLOAD_FAILED" in task.error
        assert await task_store.claim_next_task("transcribe", worker_name="extra") is None
        async with session_scope() as s:
            runs = list(
                await s.scalars(
                    select(TaskStageRun)
                    .where(TaskStageRun.task_id == task_id)
                    .order_by(TaskStageRun.attempt)
                )
            )
            assert [run.stage for run in runs] == ["transcribe"] * 3
            assert "FILE_DOWNLOAD_FAILED" in runs[0].error
            assert "CONTENT_LENGTH_CHECK_FAILED" in runs[1].error
            assert runs[2].status == ("done" if last_attempt == "success" else "failed")
        assert len(set(submissions)) == 3
        assert [urlsplit(url).path for url in submissions] == storage.uploads == storage.deletes


@pytest.mark.parametrize(
    "outcome,clean",
    [
        (
            {"task_status": "FAILED", "code": "ACCESS_DENIED", "message": "FILE_DOWNLOAD_FAILED"},
            True,
        ),
        ({"task_status": "FAILED", "message": "FILE_DOWNLOAD_FAILED"}, True),
        ({"task_status": "CANCELED", "code": "FILE_DOWNLOAD_FAILED"}, True),
        ({"task_status": "SUCCEEDED", "result": {}}, True),
        ({"task_status": "RUNNING", "code": "FILE_DOWNLOAD_FAILED"}, False),
        ({"task_status": "FAILED", "task_id": "other", "code": "FILE_DOWNLOAD_FAILED"}, False),
        (httpx.ReadTimeout("poll timed out"), False),
    ],
)
async def test_unrelated_or_unconfirmed_failure_is_not_replayed(
    accounts, staged_task, storage, monkeypatch, outcome, clean
):
    tid, _ = staged_task
    monkeypatch.setattr(settings, "dashscope_asr_timeout_sec", 0)
    submissions = mock_dashscope(monkeypatch, [outcome])
    with tenant_scope(accounts["alice"]):
        claim = await task_store.claim_next_task("transcribe", worker_name="worker")
        await worker._run_with_origin("transcribe", claim)
        async with session_scope() as s:
            task = await s.get(Task, tid)
            # Poll timeouts can now resume by ID, but must never submit a second job.
            transient = (
                isinstance(outcome, httpx.ReadTimeout) or outcome.get("task_status") == "RUNNING"
            )
            assert task.status == ("queued" if transient else "failed") and len(submissions) == 1, (
                task.error
            )
            if transient:
                assert task.asr_job["id"] == "1"
        assert bool(storage.deletes) is clean


async def test_canceled_during_upload_prevents_submission(
    accounts, staged_task, storage, monkeypatch
):
    tid, _ = staged_task
    original = dashscope.prepare_asr_audio

    async def cancel_after_upload(*args):
        item = await original(*args)
        await task_store.cancel_task(tid)
        return item

    monkeypatch.setattr(dashscope, "prepare_asr_audio", cancel_after_upload)
    submissions = mock_dashscope(monkeypatch, [])
    with tenant_scope(accounts["alice"]):
        claim = await task_store.claim_next_task("transcribe", worker_name="worker")
        await worker._run_with_origin("transcribe", claim)
        async with session_scope() as s:
            assert (await s.get(Task, tid)).status == "canceled"
        assert not submissions and len(storage.uploads) == 1
        assert storage.uploads == storage.deletes


async def test_cleanup_failure_does_not_repeat_success(
    accounts, staged_task, storage, monkeypatch, caplog
):
    storage.fail_delete = True
    submissions = mock_dashscope(monkeypatch, ["success"])
    with tenant_scope(accounts["alice"]):
        claim = await task_store.claim_next_task("transcribe", worker_name="worker")
        await worker._run_with_origin("transcribe", claim)
        async with session_scope() as s:
            assert (await s.get(Task, staged_task[0])).stage in ("correct", "organize")
        assert len(submissions) == 1
        assert "清理失败" in caplog.text and "do-not-log-secret" not in caplog.text


MODEL = "qwen-audio-3.1-asr-flash-filetrans"
RESULT = "http://fixture.oss-cn-beijing.aliyuncs.com/result?signature=private"
USAGE = {"input_tokens": 714, "output_tokens": 199, "total_tokens": 913, "duration": 57}
SUCCESS = {
    "task_status": "SUCCEEDED",
    "results": [{"subtask_status": "SUCCEEDED", "transcription_url": RESULT}],
}


@pytest.fixture
async def modern(accounts, staged_task, monkeypatch):
    client = accounts["a"]
    assert MODEL in (await client.get("/api/models")).json()["transcribe"]
    response = await client.patch("/api/settings", json={"whisper": {"model": MODEL}})
    assert response.json()["whisper"]["model"] == MODEL
    state = SimpleNamespace(
        posts=[], polls=[], reads=0, fail_post=False, fail_read=False, usage=USAGE
    )
    original = httpx.AsyncClient

    def respond(req):
        if req.method == "POST":
            assert req.headers["X-DashScope-Async"] == "enable"
            state.posts.append(json.loads(req.content))
            if state.fail_post:
                raise httpx.ReadTimeout("submission unknown")
            return httpx.Response(200, json={"output": {"task_id": "known-id"}})
        if req.url.host == "fixture.oss-cn-beijing.aliyuncs.com":
            assert req.url.scheme == "https" and "authorization" not in req.headers
            assert req.url.query == b"signature=private"
            state.reads += 1
            if state.fail_read:
                return httpx.Response(502)
            sentence = {
                "text": "星链。",
                "begin_time": 1876,
                "end_time": 2421,
                "speaker_id": 0,
                "words": [
                    {"begin_time": 1876, "end_time": 2312, "text": "星链", "punctuation": "。"}
                ],
            }
            return httpx.Response(200, json={"transcripts": [{"sentences": [sentence]}]})
        assert req.url.path == "/api/v1/tasks/known-id"
        outcome = state.polls.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return httpx.Response(
            200, json={"output": {"task_id": "known-id", **outcome}, "usage": state.usage}
        )

    monkeypatch.setattr(
        dashscope.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(respond), **kw),
    )
    return state


async def claim_and_run():
    claim = await task_store.claim_next_task("transcribe", worker_name="worker")
    assert claim
    await worker._run_with_origin("transcribe", claim)
    async with session_scope() as s:
        return await s.get(Task, claim.id)


async def allow_retry(task):
    async with session_scope() as s:
        (await s.get(Task, task.id)).run_after = task.started_at


async def test_audio_31_context_timeline_and_tenant_isolation(accounts, modern, storage):
    client = accounts["a"]
    path = "/api/creators/1/asr-terms"
    for terms in ([" "], ["x" * 61], ["a"] * 41, [str(i) * 60 for i in range(5)]):
        assert (await client.patch(path, json={"asr_terms": terms})).status_code == 422
    saved = await client.patch(path, json={"asr_terms": ["Planet   Labs", "planet labs", "星链"]})
    assert saved.json()["asr_terms"] == ["Planet Labs", "星链"]
    assert not (await accounts["b"].get("/api/creators/1")).json()["asr_terms"]
    modern.polls.append(SUCCESS)
    with tenant_scope(accounts["alice"]):
        task = await claim_and_run()
        assert task.stage == "correct", task.error
        assert task.asr_job is None and task.total_tokens == 913
        assert not task.cost_pending and float(task.cost_cny) == 0.0011085
    (body,) = modern.posts
    assert body["model"] == MODEL and "file_url" not in body["input"]
    assert len(body["input"]["file_urls"]) == 1
    assert body["parameters"] == {"channel_id": [0], "language_hints": ["zh"]}
    prompt = body["input"]["context"][0]["content"][0]
    assert prompt == {"type": "input_text", "text": "Planet Labs、星链。alice。alice private video"}
    article = (await client.get(f"/api/articles/{accounts['ids']['alice'][0]}")).json()
    assert article["initial_prompt_used"] == prompt["text"]
    (segment,) = article["segments"]
    assert segment["speaker_id"] == 0 and segment["ts_sec"] == 1
    assert (segment["start_ms"], segment["end_ms"]) == (1876, 2421)
    assert segment["words"] == [
        {"text": "星链", "start_ms": 1876, "end_ms": 2312, "punctuation": "。"}
    ]
    assert storage.uploads == storage.deletes


async def test_resume_poll_then_download_once_even_if_model_changes(accounts, modern, storage):
    modern.polls.extend([httpx.ReadTimeout("lost"), SUCCESS, SUCCESS])
    with tenant_scope(accounts["alice"]):
        task = await claim_and_run()
        assert task.status == "queued" and task.asr_job["id"] == "known-id"
        assert task.cost_pending and "private" not in str(task.asr_job.get("temp_key"))
        assert not storage.deletes
        await allow_retry(task)
        await accounts["a"].patch(
            "/api/settings",
            json={
                "whisper": {
                    "model": "qwen3-asr-flash-filetrans",
                    "enable_initial_prompt": False,
                    "language": "auto",
                }
            },
        )
        modern.fail_read = True
        task = await claim_and_run()
        assert task.status == "queued" and task.asr_job["settled"]
        assert task.total_tokens == 913 and not task.cost_pending
        assert "signature" not in str(task.asr_job) and "signature" not in task.detail
        await allow_retry(task)
        modern.fail_read = False
        task = await claim_and_run()
        assert task.stage == "correct" and not task.cost_pending
        assert float(task.cost_cny) == 0.0011085 and task.total_tokens == 913
        assert len(modern.posts) == len(storage.uploads) == len(storage.deletes) == 1
        async with session_scope() as s:
            from voxpress.models import Transcript

            transcript = await s.get(Transcript, task.video_id)
            assert transcript.whisper_model == MODEL and transcript.whisper_language == "zh"
            assert transcript.initial_prompt_used == "alice。alice private video"
            runs = list(
                await s.scalars(
                    select(TaskStageRun)
                    .where(TaskStageRun.task_id == task.id)
                    .order_by(TaskStageRun.attempt)
                )
            )
            assert [run.total_tokens for run in runs] == [913, 0, 0]
            assert [run.asr_provider_id for run in runs] == ["known-id", None, None]
            assert all(run.model == MODEL for run in runs)
        detail = await task_store.build_task_detail_payload(task.id)
        assert "known-id" not in str(detail) and "temp_key" not in str(detail)


async def test_resume_after_worker_crash_uses_existing_job(accounts, modern, storage, monkeypatch):
    import asyncio
    from datetime import datetime, timedelta, timezone

    modern.polls.extend([asyncio.CancelledError(), SUCCESS])
    with tenant_scope(accounts["alice"]):
        with pytest.raises(asyncio.CancelledError):
            await claim_and_run()
        async with session_scope() as s:
            task = await s.get(Task, accounts["ids"]["alice"][1])
            assert task.asr_job["id"] == "known-id"
            task.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        monkeypatch.setattr(worker.runner, "prepare_audio", AsyncMock(side_effect=AssertionError))
        task = await claim_and_run()
        assert task.stage == "correct" and task.total_tokens == 913 and not task.cost_pending
        assert len(modern.posts) == 1 and storage.uploads == storage.deletes


async def test_explicit_resume_transfers_once(accounts, modern, storage, monkeypatch):
    monkeypatch.setattr(settings, "task_max_stage_attempts", 1)
    client = accounts["a"]
    modern.polls.extend([httpx.ConnectTimeout("lost"), SUCCESS])
    with tenant_scope(accounts["alice"]):
        old = await claim_and_run()
        assert old.status == "failed" and old.cost_pending
        data = {"task_ids": [str(old.id)], "mode": "resume"}
        result = await client.post("/api/tasks/rerun", json=data)
        assert result.json()["processed"] == 1
        assert (await client.post("/api/tasks/rerun", json=data)).json()["processed"] == 0
        new = await claim_and_run()
        assert new.stage == "correct" and new.total_tokens == 0 and new.id != old.id
        async with session_scope() as s:
            old = await s.get(Task, old.id)
            assert old.total_tokens == 913 and not old.cost_pending
        assert len(modern.posts) == 1 and storage.deletes == storage.uploads


async def test_post_timeout_blocks_resume(accounts, modern, storage):
    modern.fail_post = True
    with tenant_scope(accounts["alice"]):
        task = await claim_and_run()
        assert task.status == "failed" and task.cost_pending and "停止重发" in task.error
        assert not (await task_store.available_rerun_modes(task.id))["resume"]
        data = {"task_ids": [str(task.id)], "mode": "resume"}
        assert (await accounts["a"].post("/api/tasks/rerun", json=data)).json()["processed"] == 0
    assert len(modern.posts) == 1 and not storage.deletes


@pytest.mark.parametrize(
    "files,retry",
    [
        ([], False),
        ([{"transcription_url": RESULT}], False),
        ([{"subtask_status": "FAILED", "code": "FILE_DOWNLOAD_FAILED"}], True),
        ([{"subtask_status": "SUCCEEDED", "transcription_url": "https://127.0.0.1/"}], False),
        (SUCCESS["results"] * 2, False),
    ],
)
async def test_audio_31_validates_subtask_before_downloading(
    accounts, modern, storage, files, retry
):
    modern.polls.append({"task_status": "SUCCEEDED", "results": files})
    with tenant_scope(accounts["alice"]):
        task = await claim_and_run()
        assert task.status == ("queued" if retry else "failed")
        assert not modern.reads and storage.deletes == storage.uploads
        if retry:
            assert task.asr_job is None
            await allow_retry(task)
            modern.polls.append(SUCCESS)
            task = await claim_and_run()
            assert task.stage == "correct" and task.total_tokens == 913
            assert len(modern.posts) == 2 and not task.cost_pending


async def test_diarization_converts_only_private_copy(accounts, modern, storage, monkeypatch):
    import wave

    client = accounts["a"]
    options = {
        "whisper": {"diarization_enabled": True, "language": "auto", "enable_initial_prompt": False}
    }
    saved = await client.patch("/api/settings", json=options)
    assert saved.json()["whisper"]["diarization_enabled"]
    clear = await client.patch("/api/settings", json={"oss": {"asr_bucket": ""}})
    assert clear.status_code == 400
    original = asr_audio.prepare_asr_audio
    copies = []

    async def stereo(self, object_key, *, path):
        with wave.open(str(path), "wb") as out:
            out.setnchannels(2)
            out.setsampwidth(2)
            out.setframerate(44100)
            out.writeframes(b"\x10\x00\x20\x00" * 4410)
        return path

    async def inspect(path, *args):
        with wave.open(str(path), "rb") as audio:
            assert audio.getnchannels() == 1 and audio.getframerate() == 16000
            assert audio.getnframes() == 1600
        copies.append(path)
        monkeypatch.setattr(storage, "size", path.stat().st_size)
        storage.expected = path.read_bytes()
        return await original(path, *args)

    monkeypatch.setattr(OssMediaStore, "download_file", stereo)
    monkeypatch.setattr(asr_audio, "prepare_asr_audio", inspect)
    modern.polls.append(SUCCESS)
    with tenant_scope(accounts["alice"]):
        task = await claim_and_run()
        assert task.stage == "correct", task.error
        assert len(copies) == 1 and not copies[0].exists()
        assert storage.uploads == storage.deletes
        assert modern.posts[0]["parameters"] == {"channel_id": [0], "diarization_enabled": True}
        assert "context" not in modern.posts[0]["input"]
        assert storage.uploads[0].endswith(".wav")


async def test_asr_31_cannot_enable_diarization_without_staging(accounts):
    response = await accounts["a"].patch(
        "/api/settings", json={"whisper": {"model": MODEL, "diarization_enabled": True}}
    )
    assert response.status_code == 400


def test_filetrans_request_formats_and_link_safety():
    from voxpress.pipeline.filetrans import request_body, result_url

    assert request_body("legacy", "archive", "zh", "x" * 201, False) == {
        "model": "legacy",
        "input": {"file_url": "archive"},
        "parameters": {
            "language": "zh",
            "channel_id": [0],
            "enable_words": False,
            "enable_itn": False,
            "corpus": {"text": "x" * 200},
        },
    }
    current = request_body(MODEL, "archive", "auto", None, False)
    assert current["parameters"] == {"channel_id": [0]}
    assert current["input"] == {"file_urls": ["archive"]}
    for link in (
        "http://127.0.0.1",
        "https://test.oss-cn-beijing.aliyuncs.com.fake.net/",
        "https://user@fixture.oss-cn-beijing.aliyuncs.com",
        "file:///result",
    ):
        with pytest.raises(ValueError):
            result_url(link)


async def test_token_usage_missing_marks_pending_without_estimate(accounts, modern, storage):
    modern.usage = {"duration": 57}
    modern.polls.append(SUCCESS)
    with tenant_scope(accounts["alice"]):
        task = await claim_and_run()
        assert task.stage == "correct" and task.cost_pending and not task.cost_cny
        assert len(modern.posts) == 1
        async with session_scope() as s:
            run = await s.scalar(select(TaskStageRun).where(TaskStageRun.task_id == task.id))
            assert run.cost_pending and run.asr_provider_id == "known-id"


async def test_resume_uses_original_region_only(accounts, modern, storage):
    modern.polls.append(httpx.ReadTimeout("lost"))
    with tenant_scope(accounts["alice"]):
        task = await claim_and_run()
        await allow_retry(task)
        response = await accounts["a"].patch(
            "/api/settings",
            json={
                "dashscope": {"base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"}
            },
        )
        assert response.status_code == 200
        task = await claim_and_run()
        assert task.status == "failed" and "地址已变更" in task.error
        assert task.asr_job["id"] == "known-id" and len(modern.posts) == 1
        assert not storage.deletes


async def test_resumed_cleanup_refuses_foreign_temporary_keys(audio, storage):
    with tenant_scope(Tenant(uuid4(), "alice")):
        job = {"temp_key": object_key_prefix() + "asr-temp/one.wav", "temp_bucket": "asr-staging"}
    with tenant_scope(Tenant(uuid4(), "bob")):
        await asr_audio.discard_staged_audio(job, BEIJING)
        job["temp_key"] = object_key_prefix() + "youtube/audio/archive.wav"
        await asr_audio.discard_staged_audio(job, BEIJING)
    assert not storage.deletes


@pytest.mark.parametrize("poll_failed", [True, False])
async def test_auto_recovery_reuses_job_or_archive(
    accounts, modern, storage, monkeypatch, poll_failed
):
    """End-to-end accounting through the real worker and a simulated provider."""
    from datetime import datetime, timedelta, timezone

    from voxpress.task_recovery import compensate_failures

    monkeypatch.setattr(settings, "task_max_stage_attempts", 1)
    monkeypatch.setattr(settings, "creator_auto_task_enabled", True)
    modern.polls.extend(
        [
            httpx.ReadTimeout("lost")
            if poll_failed
            else {"task_status": "FAILED", "code": "FILE_DOWNLOAD_FAILED"},
            SUCCESS,
        ]
    )
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            task = await s.get(Task, accounts["ids"]["alice"][1])
            original = await s.get(Video, task.video_id)
            task.video_id = "archive-test"
            task.trigger_kind = "auto"
            s.add(
                Video(
                    id=task.video_id,
                    creator_id=1,
                    title="archive",
                    source_url=original.source_url,
                    duration_sec=80,
                    audio_object_key=original.audio_object_key,
                )
            )
        old = await claim_and_run()
        assert old.status == "failed"
        async with session_scope() as s:
            (await s.get(Task, old.id)).finished_at = datetime.now(timezone.utc) - timedelta(
                hours=1
            )
        if poll_failed:
            assert await compensate_failures([1]) == 1
            monkeypatch.setattr(
                worker.runner, "prepare_audio", AsyncMock(side_effect=AssertionError)
            )
        else:
            assert await compensate_failures([1]) == 0
            response = await accounts["a"].post(
                "/api/system-jobs/recover",
                json={
                    "task_ids": [str(old.id)],
                    "confirm_cost": True,
                },
            )
            assert response.json()["processed"] == 1
        new = await claim_and_run()
        assert new.stage == "correct" and new.rerun_of_task_id == old.id
        async with session_scope() as s:
            old = await s.get(Task, old.id)
            assert not old.cost_pending and not new.cost_pending
            assert old.total_tokens + new.total_tokens == 913
        assert len(modern.posts) == (1 if poll_failed else 2)
        assert storage.deletes == storage.uploads
