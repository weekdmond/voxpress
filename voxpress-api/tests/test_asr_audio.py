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
            assert req.data.read() == AUDIO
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
        if req.url.host == "result.invalid":
            return httpx.Response(200, json={"transcripts": [{"text": "识别完成"}]})
        assert req.url.path == f"/api/v1/tasks/{len(submissions)}"
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == "success":
            outcome = {
                "task_status": "SUCCEEDED",
                "result": {"transcription_url": "https://result.invalid/"},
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
            assert task.status == "failed" and len(submissions) == 1, task.error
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
