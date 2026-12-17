"""End-to-end local file lifecycle under the real PostgreSQL tenant middleware."""

import asyncio
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from voxpress import worker
from voxpress.auto_tasks import create_auto_tasks_for_videos
from voxpress.config import settings
from voxpress.db import session_scope
from voxpress.models import LocalSource, SettingEntry, Task, TaskStageRun, Transcript, Video
from voxpress.task_store import claim_next_task
from voxpress.tenancy import tenant_scope

TEXT = "第一段\r\n\r\n原话🎙️".encode("utf-8-sig")
SRT = "3\n00:00:01,234 --> 00:00:03,009\n这一句".encode()
VTT = "WEBVTT\n\nabc\n00:00.021 --> 00:03.456\n字幕".encode()


def upload(
    client,
    name="稿件.txt",
    body=TEXT,
    *,
    key=None,
    stage="organize",
    authorized=True,
    preview=False,
):
    return client.post(
        "/api/imports/preview" if preview else "/api/imports",
        params={"request_id": str(key or uuid4()), "stage": stage, "authorized": authorized},
        files={"file": (name, body, "text/plain")},
    )


async def run_task(task_id):
    path = []
    for _ in range(3):
        async with session_scope() as s:
            task = await s.get(Task, UUID(str(task_id)))
            if task.status == "done":
                break
            assert task.status == "queued", task.error
            assert task.stage in {"correct", "organize", "save"}
            path.append(task.stage)
        claimed = await claim_next_task(task.stage, worker_name="local")
        assert claimed.id == task.id
        await worker._run_with_origin(task.stage, claimed)
    async with session_scope() as s:
        result = await s.get(Task, task.id)
        assert result.status == "done", result.error
        runs = (await s.scalars(select(TaskStageRun).where(TaskStageRun.task_id == task.id))).all()
        assert sorted(r.stage for r in runs) == sorted(path)
        assert result.cost_cny == 0 and not result.cost_pending
        return path, str(result.article_id)


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(settings, "pipeline", "stub")
    for method in [
        "download_stage",
        "transcribe_inline",
        "_transcriber_backend",
        "_corrector_backend",
    ]:
        monkeypatch.setattr(worker.runner, method, AsyncMock(side_effect=AssertionError(method)))

    async def organize(**kwargs):
        return {"title": "样稿", "tags": [], "summary": "摘要", "content_md": kwargs["transcript"]}

    monkeypatch.setattr("voxpress.pipeline.stub.StubLLM.organize", AsyncMock(side_effect=organize))
    monkeypatch.setattr(
        "voxpress.pipeline.stub.StubLLM.annotate_background", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        "voxpress.pipeline.stub.StubLLM.classify_article", AsyncMock(return_value={})
    )
    yield
    for method in [
        "download_stage",
        "transcribe_inline",
        "_transcriber_backend",
        "_corrector_backend",
    ]:
        getattr(worker.runner, method).assert_not_awaited()


@pytest.mark.parametrize(
    "name,data,initial",
    [
        ("稿件.txt", TEXT, "organize"),
        ("字幕.srt", SRT, "correct"),
        ("字幕.vtt", VTT, "organize"),
    ],
)
async def test_import_reprocess_rebuild_and_original(accounts, offline, name, data, initial):
    a, b = accounts["a"], accounts["b"]
    preview = await upload(a, name, data, preview=True)
    assert preview.status_code == 200, preview.text
    assert preview.json()["duplicate"] is None
    assert (await a.get("/api/imports")).json()["total"] == 0
    response = await upload(a, name, data, stage=initial)
    assert response.status_code == 200, response.text
    item = response.json()["item"]
    video_id = item["video_id"]
    original = f"/api/imports/{video_id}/original"
    assert (await a.get(original)).content == data
    assert (await b.get(original)).status_code == 404
    assert (await b.get("/api/imports")).json()["total"] == 0
    assert (await a.get("/api/imports")).json()["items"][0] == item
    assert (await upload(a, name, data, preview=True)).json()["duplicate"] == item
    with tenant_scope(accounts["alice"]):
        path, article_id = await run_task(item["task_id"])
    expected = (["correct"] if initial == "correct" else []) + ["organize", "save"]
    assert path == expected
    article_url = f"/api/articles/{article_id}"
    detail = (await a.get(article_url)).json()
    assert detail["source"]["local"]["sha256"] == item["sha256"]
    assert detail["source"]["platform"] == "local" and detail["published_at"] is None
    assert detail["whisper_model"] is None
    first = detail["segments"][0]
    if name.endswith("txt"):
        assert first["number"] == 1 and first["char_start"] == 0 and first["ts_sec"] is None
    elif name.endswith("srt"):
        assert (first["cue"], first["start_ms"], first["end_ms"]) == ("3", 1234, 3009)
    else:
        assert (first["cue"], first["start_ms"], first["end_ms"]) == ("abc", 21, 3456)
    assert (await a.patch(article_url, json={"content_md": "编辑后的文章"})).status_code == 200
    for mode, stages in [("full", expected), ("organize", ["organize", "save"])]:
        rerun = await a.post("/api/tasks/rerun", json={"task_ids": [item["task_id"]], "mode": mode})
        (new_id,) = rerun.json()["task_ids"]
        with tenant_scope(accounts["alice"]):
            assert await run_task(new_id) == (stages, article_id)
    for stage in ["download", "transcribe", "organize", "correct", None]:
        response = await a.post(article_url + "/rebuild", json={"from_stage": stage})
        with tenant_scope(accounts["alice"]):
            stages, same_id = await run_task(response.json()["task_id"])
        assert same_id == article_id and stages[0] == (
            stage if stage in ("correct", "organize") else initial
        )
    rebuilt = await a.post("/api/articles/batch/rebuild", json={"article_ids": [article_id]})
    with tenant_scope(accounts["alice"]):
        assert await run_task(rebuilt.json()["task_ids"][0]) == (expected, article_id)
        async with session_scope() as s:
            video = await s.get(Video, video_id)
            assert await create_auto_tasks_for_videos(s, [video], limit=1) == []
    assert (await a.get(article_url)).json()["segments"] == detail["segments"]
    assert (await a.post("/api/tasks/batch", json={"video_ids": [video_id]})).json()["tasks"] == []
    assert (await a.post("/api/articles/batch", json={"video_ids": [video_id]})).json()[
        "processed"
    ] == 0
    assert (await a.delete(article_url)).status_code == 204
    assert (await a.get(original)).content == data


async def test_concurrent_deduplication_and_new_version(accounts, offline):
    a = accounts["a"]
    key = uuid4()
    results = await asyncio.gather(
        upload(a, key=key),
        upload(a, key=key),
        upload(a, "别名.txt"),
    )
    assert all(r.status_code == 200 for r in results)
    assert sum(not r.json()["duplicate"] for r in results) == 1
    first = results[0].json()["item"]
    assert {r.json()["item"]["task_id"] for r in results} == {first["task_id"]}
    assert (await upload(a, key=key, body=b"changed")).status_code == 409
    alias = uuid4()
    assert (await upload(a, key=alias)).json()["duplicate"]
    assert (await upload(a, key=alias, body=b"changed")).status_code == 409
    second = (await upload(a, body=b"changed")).json()["item"]
    assert first["video_id"] != second["video_id"]
    assert (await a.get(f"/api/imports/{first['video_id']}/original")).content == TEXT
    assert (await a.get(f"/api/imports/{second['video_id']}/original")).content == b"changed"
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            assert await s.scalar(select(func.count()).select_from(LocalSource)) == 2
            assert (
                await s.scalar(select(func.count()).where(Task.video_id == first["video_id"])) == 1
            )
            source = await s.get(LocalSource, first["video_id"])
            assert source.authorized_by == accounts["alice"].id


async def test_missing_account_credentials_bad_file_and_consent_are_isolated(accounts, monkeypatch):
    a, b = accounts["a"], accounts["b"]
    monkeypatch.setattr(settings, "pipeline", "real")
    assert (await upload(a, authorized=False)).status_code == 403
    assert (await upload(a, "bad.srt", b"hello")).status_code == 422
    assert (await upload(a, body=b"a" * 1100000)).status_code == 413
    assert (await a.get("/api/imports")).json()["total"] == 0
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            await s.delete(await s.get(SettingEntry, "dashscope"))
    for preview in (True, False):
        response = await upload(a, preview=preview)
        assert response.status_code == 409 and response.json()["error"]["code"] == "model_missing"
    assert (await upload(b)).status_code == 200
    assert (await a.get("/api/imports")).json()["total"] == 0
    token = b.headers.pop("x-csrf-token")
    assert (await upload(b)).status_code == 403
    b.headers["x-csrf-token"] = token
    b.headers["origin"] = "https://wrong.test"
    assert (await upload(b, preview=True)).status_code == 403


async def test_same_file_two_tenants_failed_retry_and_share_boundaries(
    accounts, offline, monkeypatch
):
    from voxpress.tenancy import current_user_id, event_channel

    events = []

    async def record(kind, task_id):
        events.append((current_user_id(), event_channel(), str(task_id)))

    monkeypatch.setattr("voxpress.task_store.publish_task_event", record)
    key = uuid4()

    async def process(name, client):
        item = (await upload(client, key=key)).json()["item"]
        task_id = item["task_id"]
        with tenant_scope(accounts[name]):
            claimed = await claim_next_task("organize", worker_name="fail")
            assert str(claimed.id) == task_id
            await worker.mark_task_failed(
                claimed.id, lease_owner=claimed.lease_owner, error="interrupted"
            )
            async with session_scope() as s:
                await s.delete(await s.get(Transcript, item["video_id"]))
        response = await client.post(
            "/api/tasks/rerun", json={"task_ids": [task_id], "mode": "resume"}
        )
        (new_id,) = response.json()["task_ids"]
        with tenant_scope(accounts[name]):
            stages, article_id = await run_task(new_id)
            assert stages == ["organize", "save"]
            assert {entry[:2] for entry in events if entry[2] in (task_id, new_id)} == {
                (accounts[name].id, event_channel())
            }
        return item["video_id"], article_id

    a, b = accounts["a"], accounts["b"]
    (source_a, article_a), (source_b, article_b) = await asyncio.gather(
        process("alice", a), process("bob", b)
    )
    assert source_a != source_b
    assert (await a.get(f"/api/imports/{source_b}/original")).status_code == 404
    assert (await b.get(f"/api/articles/{article_a}")).status_code == 404
    share = (await a.post("/api/articles/share/claude", json={"article_ids": [article_a]})).json()
    assert (await b.get(share["download_url"])).status_code == 404
    assert "local://" not in (await a.get(share["download_url"])).text
    edit = {"articles": [{"id": article_a, "content_md": "edited"}]}
    assert (await b.post(share["writeback_url"], json=edit)).status_code == 404
    assert (await a.post(share["writeback_url"], json=edit)).json()["updated"] == 1
    assert (await b.get(f"/api/articles/{article_b}/export.md")).text != "edited"
    assert (await a.get(f"/api/imports/{source_a}/original")).content == TEXT


async def test_misqueued_local_task_never_uses_platform_or_asr(accounts, offline):
    item = (await upload(accounts["a"])).json()["item"]
    with tenant_scope(accounts["alice"]):
        for stage in ("download", "transcribe"):
            async with session_scope() as s:
                task = await s.get(Task, UUID(item["task_id"]))
                task.stage = stage
                task.status = "queued"
            claimed = await claim_next_task(stage, worker_name="bad-queue")
            await worker._run_with_origin(stage, claimed)
            async with session_scope() as s:
                task = await s.get(Task, claimed.id)
                assert task.status == "failed" and "禁止" in task.error


async def test_imported_text_bills_only_model_responses_and_explicit_reruns(accounts, monkeypatch):
    from voxpress.task_metrics import usage_bundle

    monkeypatch.setattr(settings, "pipeline", "real")
    organize = AsyncMock(
        return_value={
            "title": "sample",
            "summary": "",
            "content_md": "draft",
            "tags": [],
            "_usage": usage_bundle(input_tokens=100, output_tokens=10, cost_cny=0.0123),
        }
    )
    monkeypatch.setattr(worker.runner, "organize_stage", organize)
    client = accounts["a"]
    task_id = (await upload(client, "sample.srt", SRT)).json()["item"]["task_id"]
    for run in range(2):
        if run:
            rerun = await client.post(
                "/api/tasks/rerun", json={"task_ids": [task_id], "mode": "full"}
            )
            (task_id,) = rerun.json()["task_ids"]
        with tenant_scope(accounts["alice"]):
            for stage in ["organize", "save"]:
                claimed = await claim_next_task(stage, worker_name="billing")
                assert str(claimed.id) == task_id
                await worker._run_with_origin(stage, claimed)
        duplicate = (await upload(client, "renamed.srt", SRT)).json()
        assert duplicate["duplicate"] and duplicate["item"]["task_id"] == task_id
        detail = (await client.get(f"/api/tasks/{task_id}/detail")).json()
        assert detail["status"] == "done" and detail["cost_cny"] == 0.0123
        assert detail["total_tokens"] == 110 and not detail["cost_pending"]
        assert [r["stage"] for r in detail["stage_runs"]] == ["organize", "save"]
    assert organize.await_count == 2
    assert (await client.get("/api/tasks/summary")).json()["today_cost_cny"] == 0.0246


async def test_model_removed_after_submission_blocks_processing_without_fallback(
    accounts, monkeypatch
):
    monkeypatch.setattr(settings, "pipeline", "real")
    organize = AsyncMock(side_effect=AssertionError("must validate credentials before processing"))
    monkeypatch.setattr(worker.runner, "organize_stage", organize)
    client = accounts["a"]
    task_id = (await upload(client)).json()["item"]["task_id"]
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            await s.delete(await s.get(SettingEntry, "dashscope"))
        await worker._run_with_origin(
            "organize", await claim_next_task("organize", worker_name="test")
        )
    detail = (await client.get(f"/api/tasks/{task_id}/detail")).json()
    assert detail["status"] == "failed" and "当前账号" in detail["error"]
    organize.assert_not_awaited()
    rerun = await client.post("/api/tasks/rerun", json={"task_ids": [task_id], "mode": "full"})
    assert rerun.status_code == 409 and rerun.json()["error"]["code"] == "model_missing"
