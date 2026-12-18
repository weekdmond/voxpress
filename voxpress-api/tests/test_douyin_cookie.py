"""Exercise the cookie checks without sending credentials to any provider."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from voxpress import creator_sync
from voxpress.db import session_scope
from voxpress.douyin_access import DouyinIssue
from voxpress.models import SettingEntry
from voxpress.pipeline import douyin_scraper, douyin_video
from voxpress.routers import settings
from voxpress.tenancy import tenant_scope

FILE = b"# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\tSAMPLE-PRIVATE\n"


def upload(client, name="cookies.txt", data=FILE):
    return client.post("/api/cookie", files={"file": (name, data, "text/plain")})


async def state(client):
    response = await client.get("/api/settings")
    assert response.status_code == 200
    assert "SAMPLE-PRIVATE" not in response.text
    assert "upload_id" not in response.text
    return response.json()["cookie"]


@pytest.mark.parametrize(
    ("stage", "exc", "reason"),
    [
        ("profile", TimeoutError(), "timeout"),
        ("posts", httpx.ConnectError("DNS resolution failed"), "network"),
        (
            "detail",
            RuntimeError("拉取视频详情失败:APIResponseError HTTP状态码错误： Status Code: 403"),
            "access_denied",
        ),
        ("posts", RuntimeError("HTTP 429"), "rate_limited"),
        ("profile", RuntimeError("请求失败，请更换cookie或稍后再试"), "unknown"),
        ("detail", RuntimeError("HTTP 500"), "unavailable"),
        ("profile", RuntimeError("HTTP 401"), "auth_required"),
        ("media", RuntimeError("HTTP 401"), "unavailable"),
        ("media", RuntimeError("HTTP 403"), "access_denied"),
    ],
)
def test_classification(stage, exc, reason):
    issue = DouyinIssue.from_error(stage, exc)
    assert issue.reason == reason
    assert ("重新登录" in issue.message) == (reason == "auth_required")


def test_f2_protocol_error_is_not_login_failure():
    class APIUnauthorizedError(Exception):
        pass

    exc = APIUnauthorizedError("请求协议错误")
    exc.__context__ = httpx.RemoteProtocolError("Connection closed")
    assert DouyinIssue.from_error("profile", exc).reason == "network"


def wrapped_denial():
    response = httpx.Response(
        403,
        request=httpx.Request("GET", "https://example.invalid/?token=SAMPLE-PRIVATE"),
        text="Blocked by SAMPLE-PRIVATE. Uifid not found",
    )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError:
        error = RuntimeError("HTTP状态码错误： Status Code: 403")
        error.status_code = 403
        raise error


@pytest.mark.parametrize("stage", ["posts", "detail"])
def test_wrapped_client_denial_only_exposes_known_signal(stage):
    with pytest.raises(RuntimeError) as exc:
        wrapped_denial()
    issue = DouyinIssue.from_error(stage, exc.value)
    assert issue.reason == "client_unrecognized"
    assert issue.http_status == 403
    assert "uifid" in issue.message and "无需重复上传" in issue.message
    assert "SAMPLE-PRIVATE" not in issue.model_dump_json()


def test_netscape_douyin_domain_and_http_only():
    header = "# Netscape HTTP Cookie File\n"
    file = header + "#HttpOnly_.douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\tvalue\n"
    other = "#HttpOnly_.douyin.com.example.org\tTRUE\t/\tTRUE\t0\tsessionid\tother\n"
    filtered = settings._sanitize_cookie_payload(file + other)
    assert "other" not in filtered
    assert douyin_scraper._normalize_cookie(filtered) == "sessionid=value"
    assert douyin_scraper._normalize_cookie(file + other) == "sessionid=value"
    with pytest.raises(settings.InvalidCookieFile):
        settings._sanitize_cookie_payload(header + other)


def fake_handler(monkeypatch, handler):
    monkeypatch.setattr(douyin_scraper.settings, "douyin_client", "f2")
    monkeypatch.setitem(
        sys.modules, "f2.apps.douyin.handler", SimpleNamespace(DouyinHandler=lambda conf: handler)
    )


def sample_page():
    return SimpleNamespace(creator=SimpleNamespace(name="sample"), videos=[], complete=True)


async def test_list_403_stops_before_stale_video_and_clears_on_retry(accounts, monkeypatch):
    a, b = accounts["a"], accounts["b"]
    assert (await a.post("/api/cookie/test")).json()["error"]["code"] == "cookie_missing"
    assert (await upload(a)).status_code == 200
    assert (await state(a))["status"] == "untested"
    assert (await state(b))["status"] == "missing"

    async def blocked_posts(**kwargs):
        wrapped_denial()
        yield  # This f2 method is an async generator.

    handler = SimpleNamespace(
        fetch_user_profile=AsyncMock(return_value={"nickname": "sample"}),
        fetch_user_post_videos=blocked_posts,
    )
    fake_handler(monkeypatch, handler)
    probe = AsyncMock(return_value={"title": "sample video"})
    monkeypatch.setattr(settings, "probe_video_access", probe)
    response = await a.post("/api/cookie/test")
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "douyin_client_unrecognized"
    assert error["detail"]["stage"] == "posts" and error["detail"]["http_status"] == 403
    assert "已保存" in error["message"] and "作品列表" in error["message"]
    assert "SAMPLE-PRIVATE" not in response.text and "已过期" not in response.text
    probe.assert_not_awaited()
    saved = await state(a)
    assert saved["status"] == "unverified" and saved["issue"] == error["detail"]
    assert saved["last_tested_at"]
    assert (await state(b))["issue"] is None
    with tenant_scope(accounts["alice"]):
        summary = await creator_sync.refresh_all_creators(max_videos=1)
        assert summary.failed == 1 and summary.refreshed == 0
        assert "403" in summary.failures[0]["error"]
        async with session_scope() as s:
            assert (await s.get(SettingEntry, "cookie")).value["text"] == FILE.decode().strip()

    # An unrelated settings edit cannot turn this into a successful check.
    assert (await a.patch("/api/settings", json={"cookie": {"status": "ok"}})).status_code == 200
    assert await state(a) == saved
    monkeypatch.setattr(settings, "fetch_creator_page", AsyncMock(return_value=sample_page()))
    assert (await a.post("/api/cookie/test")).status_code == 200
    assert (await state(a))["status"] == "ok"
    assert (await state(a))["issue"] is None
    assert (await upload(a, "new.txt")).status_code == 200
    fresh = await state(a)
    assert fresh["status"] == "untested" and fresh["last_tested_at"] is None
    assert (await upload(a, "bad.txt", b"invalid")).status_code == 400
    assert await state(a) == fresh


async def test_check_distinguishes_auth_detail_media_and_no_sample(accounts, monkeypatch):
    a = accounts["a"]
    await upload(a)
    page = AsyncMock(return_value=sample_page())
    monkeypatch.setattr(settings, "fetch_creator_page", page)
    handler = SimpleNamespace(
        fetch_one_video=AsyncMock(side_effect=RuntimeError("Status Code: 403"))
    )
    fake_handler(monkeypatch, handler)

    async def check(status_code, status, stage, reason):
        response = await a.post("/api/cookie/test")
        assert response.status_code == status_code
        saved = await state(a)
        assert saved["status"] == status
        assert (saved["issue"]["stage"], saved["issue"]["reason"]) == (stage, reason)
        assert response.json()["error"]["detail"] == saved["issue"]
        assert "SAMPLE-PRIVATE" not in response.text

    await check(502, "unverified", "detail", "access_denied")
    handler.fetch_one_video.side_effect = RuntimeError("HTTP 401")
    await check(403, "expired", "detail", "auth_required")
    handler.fetch_one_video.side_effect = None
    handler.fetch_one_video.return_value = SimpleNamespace(
        _to_raw=lambda: {"aweme_detail": {"desc": "sample"}},
        video_play_addr=["https://cdn.invalid/demo"],
    )
    req = httpx.Request("GET", "https://cdn.invalid/demo?signature=SAMPLE-PRIVATE")
    exc = httpx.HTTPStatusError(
        "SAMPLE-PRIVATE", request=req, response=httpx.Response(401, request=req)
    )
    monkeypatch.setattr(douyin_video, "_probe_media_url", AsyncMock(side_effect=exc))
    await check(502, "unverified", "media", "unavailable")
    page.side_effect = TimeoutError("SAMPLE-PRIVATE")
    await check(504, "unverified", "profile", "timeout")
    page.side_effect = None
    monkeypatch.setattr(settings, "_pick_cookie_test_video", AsyncMock(return_value=None))
    await check(502, "unverified", "posts", "no_sample")


async def test_old_expired_record_and_racing_same_file_import(accounts, monkeypatch):
    a = accounts["a"]
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            s.add(
                SettingEntry(
                    key="cookie",
                    value={
                        "status": "expired",
                        "source_name": "cookies.txt",
                        "text": FILE.decode(),
                    },
                )
            )
    old = await state(a)
    assert old["status"] == "unverified" and old["issue"] is None
    await upload(a)
    started = asyncio.Event()
    release = asyncio.Event()

    async def check_later(*args, **kwargs):
        started.set()
        await release.wait()
        raise RuntimeError("Status Code: 401")

    monkeypatch.setattr(settings, "probe_creator_access", check_later)
    task = asyncio.create_task(a.post("/api/cookie/test"))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        assert (await asyncio.wait_for(upload(a), timeout=3)).status_code == 200
    finally:
        release.set()
    assert (await task).status_code == 409
    assert (await state(a))["status"] == "untested"
