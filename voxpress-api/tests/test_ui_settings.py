"""Regression coverage for settings disclosure, probe failures and concurrent uploads."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from voxpress.pipeline.youtube_ytdlp import (
    YouTubeExtractError,
    YouTubeTranscriptError,
    _failure,
    load_youtube_proxy_url,
)
from voxpress.routers import settings as router
from voxpress.schemas import YouTubeProxySettings
from voxpress.tenancy import tenant_scope


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("socks5h://user:secret@[::1]:8192/path?secret#token", "socks5h://[::1]:8192"),
        ("https://user:secret@examPle.org", "https://example.org"),
        ("http://user:secret@example.org:bad", ""),
        ("user:secret@example.org", ""),
        ("file:///secret", ""),
    ],
)
def test_proxy_endpoint_only(url, expected):
    assert YouTubeProxySettings(url=url).url == expected


async def test_proxy_credentials_survive_redacted_roundtrip(accounts):
    client = accounts["a"]
    secret = "http://alice:p%40ss@proxy.example:9876/secret?token=abc#frag"
    endpoint = "http://proxy.example:9876"
    for patch in ({"url": secret}, {"url": endpoint}, {}, {"url": None}):
        saved = await client.patch("/api/settings", json={"youtube_proxy": patch})
        for response in (saved, await client.get("/api/settings")):
            assert response.status_code == 200
            assert response.json()["youtube_proxy"] == {"url": endpoint}
            assert "p%40ss" not in response.text and "token=abc" not in response.text
        with tenant_scope(accounts["alice"]):
            assert await load_youtube_proxy_url() == secret
        with tenant_scope(accounts["bob"]):
            assert await load_youtube_proxy_url() is None
    cleared = await client.patch("/api/settings", json={"youtube_proxy": {"url": ""}})
    assert cleared.json()["youtube_proxy"]["url"] == ""
    with tenant_scope(accounts["alice"]):
        assert await load_youtube_proxy_url() is None


async def upload(client):
    contents = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tui-only-placeholder\n"
    response = await client.post(
        "/api/youtube-cookie", files={"file": ("sample.txt", contents, "text/plain")}
    )
    assert response.status_code == 200


async def cookie_state(client):
    response = await client.get("/api/settings")
    assert response.status_code == 200
    assert "ui-only-placeholder" not in response.text
    assert "upload_id" not in response.text
    return response.json()["youtube_cookie"]


@pytest.mark.parametrize(
    ("stage", "message", "status", "hint"),
    [
        ("metadata", "HTTP 429 please check Cookie authentication", "unverified", "429"),
        ("metadata", "HTTP 403 blocked", "unverified", "403"),
        ("metadata", "connection timed out", "unverified", "超时"),
        ("metadata", "需要登录验证，请检查 YouTube Cookie", "expired", "重新登录"),
        ("transcript", "HTTP 429", "partial", "429"),
        ("transcript", "字幕请求失败", "partial", "字幕"),
        ("transcript", "Cookie expired", "expired", "重新登录"),
    ],
)
async def test_probe_failure_is_safe_and_persistent(
    accounts, monkeypatch, stage, message, status, hint
):
    client = accounts["a"]
    await upload(client)
    assert (await cookie_state(client))["status"] == "untested"
    metadata = AsyncMock(return_value=SimpleNamespace(title="示例"))
    transcript = AsyncMock()
    cause = message + " https://user:ui-only-placeholder@example.org"
    if stage == "metadata":
        metadata.side_effect = YouTubeExtractError(cause)
    else:
        transcript.side_effect = YouTubeTranscriptError(cause)
    monkeypatch.setattr(router, "probe_video_metadata_for_cookie_test", metadata)
    monkeypatch.setattr(router, "probe_video_transcript_for_cookie_test", transcript)
    response = await client.post("/api/youtube-cookie/test")
    assert response.status_code == (403 if status == "expired" else 200)
    assert "ui-only-placeholder" not in response.text
    if status != "expired":
        assert response.json()["status"] == status
    if stage == "metadata":
        transcript.assert_not_awaited()
    state = await cookie_state(client)
    assert state["status"] == status and hint in state["detail"] and state["last_tested_at"]
    assert (await cookie_state(accounts["b"]))["status"] == "missing"
    await client.patch("/api/settings", json={"youtube_cookie": {"status": "ok"}})
    assert await cookie_state(client) == state


@pytest.mark.parametrize("has_subtitles", [True, False])
async def test_probe_success_and_reset_on_reupload(accounts, monkeypatch, has_subtitles):
    client = accounts["a"]
    await upload(client)
    monkeypatch.setattr(
        router,
        "probe_video_metadata_for_cookie_test",
        AsyncMock(return_value=SimpleNamespace(title="示例")),
    )
    transcript = SimpleNamespace(segments=[1, 2]) if has_subtitles else None
    monkeypatch.setattr(
        router, "probe_video_transcript_for_cookie_test", AsyncMock(return_value=transcript)
    )
    result = await client.post("/api/youtube-cookie/test")
    assert result.status_code == 200
    state = await cookie_state(client)
    assert state["status"] == "ok"
    assert ("字幕 2 段" if has_subtitles else "未检测到可用字幕") in state["detail"]
    await upload(client)
    state = await cookie_state(client)
    assert state["status"] == "untested" and not state["detail"] and not state["last_tested_at"]


async def test_old_probe_cannot_overwrite_identical_new_upload(accounts, monkeypatch):
    client = accounts["a"]
    await upload(client)

    async def replace(*args, **kwargs):
        await upload(client)
        return SimpleNamespace(title="旧检测")

    monkeypatch.setattr(router, "probe_video_metadata_for_cookie_test", replace)
    monkeypatch.setattr(
        router, "probe_video_transcript_for_cookie_test", AsyncMock(return_value=None)
    )
    result = await client.post("/api/youtube-cookie/test")
    assert result.status_code == 409
    state = await cookie_state(client)
    assert state["status"] == "untested" and not state["last_tested_at"]


async def test_autosave_only_writes_submitted_settings_fields(accounts):
    client = accounts["a"]
    first = await client.patch(
        "/api/settings",
        json={
            "corrector": {"model": "custom", "template": "已保存的纠错模板"},
            "llm": {"model": "custom-organizer"},
        },
    )
    assert first.status_code == 200
    saved = await client.patch(
        "/api/settings", json={"corrector": {"enabled": False}, "llm": {"concurrency": 2}}
    )
    assert saved.status_code == 200
    assert saved.json()["corrector"] == {
        "enabled": False,
        "model": "custom",
        "template": "已保存的纠错模板",
    }
    assert saved.json()["llm"]["model"] == "custom-organizer"
    assert saved.json()["llm"]["concurrency"] == 2


@pytest.mark.parametrize(
    ("message", "status"),
    [
        ("HTTP Error 407: Proxy Authentication Required", "unverified"),
        ("cookies.txt read timed out", "unverified"),
        ("HTTP Error 429: Sign in to confirm you are not a bot", "unverified"),
        ("The provided YouTube account cookies are no longer valid", "expired"),
    ],
)
def test_provider_error_mapping_does_not_confuse_proxy_with_login(message, status):
    safe_message = _failure("视频元数据读取", RuntimeError(message))
    outcome, _ = router._youtube_probe_failure(
        YouTubeExtractError(safe_message), metadata_read=False
    )
    assert outcome == status
