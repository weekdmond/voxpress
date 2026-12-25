"""Offline coverage of the browser contract. No remote services or real cookies."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from voxpress import creator_sync
from voxpress.config import settings
from voxpress.douyin_access import DouyinIssue, ScrapeError
from voxpress.failures import TRANSIENT_DOWNLOAD, douyin_category
from voxpress.pipeline import douyin_client, douyin_scraper, douyin_video
from voxpress.pipeline import douyin_web as web
from voxpress.tenancy import Tenant, tenant_scope

USER = {"sec_uid": "alice", "nickname": "Alice", "aweme_count": 42}
MEDIA = "https://cdn.zjcdn.com/v.mp4"
MP4 = b"\x00\x00\x00\x18ftypisom" + b"0" * 1012
COOKIE = ".douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\tPRIVATE"


def test_export_scope_expiry_http_only_and_raw_headers():
    file = "\n".join(
        [
            "# Netscape HTTP Cookie File",
            "#HttpOnly_" + COOKIE,
            "www.douyin.com\tFALSE\t/user\tFALSE\t4102444800\tUIFID\tvalue",
            COOKIE.replace("sessionid", ""),
            COOKIE.replace("sessionid", "old").replace("\t0\t", "\t1\t"),
            COOKIE.replace("sessionid", "bad").replace("\t0\t", "\t" + "1" * 5000 + "\t"),
            COOKIE.replace(".douyin.com", "douyin.com.evil.test"),
            COOKIE.replace(".douyin.com", "unrelated.douyin.com"),
        ]
    )
    cookies = web.browser_cookies(file)
    assert len(cookies) == 2
    assert cookies[0]["domain"] == ".douyin.com" and cookies[0]["httpOnly"]
    assert "expires" not in cookies[0]
    assert cookies[1]["path"] == "/user" and cookies[1]["expires"] == 4102444800
    header = web.browser_cookies("Cookie: sessionid=one; ttwid=two==")
    assert [item["value"] for item in header] == ["one", "two=="]
    assert all(item["domain"] == "www.douyin.com" for item in header)


def work(number, **fields):
    return {
        "aweme_id": str(number),
        "author": USER,
        "desc": f"video {number}",
        "create_time": int(number),
        "video": {"duration": 2100, "play_addr": {"url_list": [MEDIA]}},
        **fields,
    }


def reply(path, *, host="www.douyin.com", status=200, query="sec_user_id=alice", **payload):
    url = f"https://{host}{path}?{query}"
    return SimpleNamespace(
        url=url,
        request=SimpleNamespace(method="GET", url=url),
        status=status,
        headers={},
        json=AsyncMock(return_value={"status_code": 0, **payload}),
    )


class Page:
    def __init__(self, *responses):
        self.responses = responses
        self.detail_responses = ()
        self.visits = []

    events = {"request": "requested", "requestfailed": "failed", "response": "respond"}

    def on(self, event, handler):
        key = self.events[event]
        assert not hasattr(self, key)
        setattr(self, key, handler)

    def remove_listener(self, event, handler):
        key = self.events[event]
        assert getattr(self, key) is handler
        delattr(self, key)

    async def goto(self, url, **kwargs):
        self.visits.append((url, kwargs["wait_until"]))
        if url == web.BASE + "/":
            return SimpleNamespace(status=200)
        responses = (
            self.detail_responses if "/video/" in url and self.detail_responses else self.responses
        )
        for item in responses:
            if hasattr(self, "requested"):
                self.requested(item.request)
        for item in responses:
            self.respond(item)


def listing(*extra):
    return Page(
        reply(web.PROFILE, host="www.douyin.com.evil.test", status=403),
        reply(web.POSTS, query="sec_user_id=bob", status=401),
        reply(web.PROFILE, user=USER),
        reply(web.SELF, user={"uid": "123", "nickname": "private account"}),
        *extra,
    )


async def test_scroll_host_switch_ownership_and_duplicates(monkeypatch):
    page = listing(
        reply(
            web.POSTS,
            has_more=1,
            max_cursor=10,
            aweme_list=[work(1), work(2, images=[{}]), work(3, author={"sec_uid": "bob"})],
        )
    )

    async def next_page(p):
        p.respond(
            reply(web.POSTS, host="www-hj.douyin.com", has_more=0, aweme_list=[work(1), work(4)])
        )

    monkeypatch.setattr(web, "_scroll", next_page)
    result = await web._read(page, "user", "alice", None)
    assert result["user"] == USER and result["issue"] is None
    assert [item["aweme_id"] for item in result["aweme_list"]] == ["1", "4"]
    assert MEDIA not in json.dumps(result)
    assert not result["has_more"]


@pytest.mark.parametrize(
    ("status", "reason"), [(401, "auth_required"), (403, "access_denied"), (429, "rate_limited")]
)
async def test_native_denials_stop_and_keep_partial_page(status, reason):
    result = await web._read(
        listing(
            reply(web.POSTS, has_more=1, max_cursor=10, aweme_list=[work(1)]),
            reply(web.POSTS, host="www-hj.douyin.com", status=status),
        ),
        "user",
        "alice",
        None,
    )
    assert result["issue"] == {"reason": reason, "stage": "posts", "http_status": status}
    assert len(result["aweme_list"]) == 1 and result["has_more"]


async def test_check_same_session_uses_latest_and_requires_exact_author_and_id():
    for item, ok in [
        (work(2), True),
        (work(2, author={"sec_uid": "bob"}), False),
        (work(1), False),
    ]:
        first = listing(reply(web.POSTS, has_more=1, aweme_list=[work(1), work(2)]))
        first.detail_responses = (reply(web.DETAIL, query="aweme_id=2", aweme_detail=item),)
        result = await web._creator_video(first, "alice")
        if ok:
            assert result["aweme_detail"]["aweme_id"] == "2"
        else:
            assert result["issue"]["stage"] == "detail"
    empty = listing(reply(web.POSTS, has_more=0, aweme_list=[]))
    assert (await web._creator_video(empty, "alice"))["issue"]["reason"] == "no_sample"
    assert len(empty.visits) == 1


async def test_check_loads_home_and_keeps_one_tab(monkeypatch):
    page = listing(reply(web.POSTS, has_more=0, aweme_list=[work(2)]))
    page.detail_responses = (detail_reply(),)
    context = AsyncMock()
    context.new_page.return_value = page
    browser = AsyncMock()
    browser.new_context.return_value = context
    playwright = MagicMock()
    playwright.return_value.__aenter__.return_value.chromium.launch = AsyncMock(
        return_value=browser
    )
    monkeypatch.setattr(web, "async_playwright", playwright)
    result = await web.browse(dict(mode="check", target="alice", limit=1, cookie=COOKIE))
    assert result["aweme_detail"]["aweme_id"] == "2"
    assert page.visits == [
        (web.BASE + "/", "load"),
        (web.BASE + "/user/alice", "commit"),
        (web.BASE + "/video/2", "commit"),
    ]
    context.new_page.assert_awaited_once()
    browser.close.assert_awaited_once()


async def test_reader_requires_tenant_and_bounds_socket_failure(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError, match="workspace"):
        await douyin_client.read_page("user", "alice", COOKIE)
    monkeypatch.chdir(tmp_path)
    socket = Path("dy.sock")
    monkeypatch.setattr(settings, "douyin_browser_socket", socket)
    calls = []
    connections = 0

    async def worker(reader, writer):
        nonlocal connections
        connections += 1
        if connections == 1:
            writer.close()
            await writer.wait_closed()
            return
        writer.write(web.READER_READY)
        await writer.drain()
        calls.append(json.loads(await reader.readline()))
        writer.write(
            json.dumps({"user": USER, "aweme_list": [work(1), work(2)], "has_more": False}).encode()
            + b"\n"
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    with tenant_scope(Tenant(uuid4(), "alice")):
        async with await asyncio.start_unix_server(worker, socket):
            page = await douyin_scraper.scrape_user_page("alice", cookie=COOKIE, max_videos=1)
            assert page.complete and page.has_more and page.videos[0].id == "2"
            assert connections == 2
            assert calls == [dict(mode="user", target="alice", limit=1, cookie=COOKIE)]
        with pytest.raises(ScrapeError) as exc:
            await douyin_client.read_page("video", "2", COOKIE)
        assert exc.value.issue.reason == "browser_unavailable"
        assert COOKIE not in str(exc.value)


@pytest.mark.parametrize(
    "ready,attempts,reason", [(False, 3, "browser_busy"), (True, 1, "browser_unavailable")]
)
async def test_socket_only_waits_before_sending_cookie(
    monkeypatch, tmp_path, ready, attempts, reason
):
    monkeypatch.chdir(tmp_path)
    socket = Path("dy.sock")
    monkeypatch.setattr(settings, "douyin_browser_socket", socket)
    monkeypatch.setattr(douyin_client, "_SLOT_DELAYS", (0, 0, 0))
    requests = []

    async def worker(reader, writer):
        if ready:
            writer.write(web.READER_READY)
            await writer.drain()
            requests.append(await reader.readline())
        else:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(reader.read(1), 0.02)
            requests.append(None)
        writer.close()
        await writer.wait_closed()

    with tenant_scope(Tenant(uuid4(), "alice")):
        async with await asyncio.start_unix_server(worker, socket):
            with pytest.raises(ScrapeError) as exc:
                await douyin_client.read_page("video", "2", COOKIE)
            assert exc.value.issue.reason == reason
    assert len(requests) == attempts
    assert sum(bool(req) for req in requests) == int(ready)


def mock_media(monkeypatch, responder):
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(responder), **kw)
    )


async def test_browser_cookie_upload_and_media_access(accounts, monkeypatch):
    client = accounts["a"]

    async def upload(content):
        return await client.post("/api/cookie", files={"file": ("test.txt", content, "text/plain")})

    assert (await upload(COOKIE)).status_code == 200
    for bad in (
        COOKIE.replace("\t0\t", "\t1\t"),
        COOKIE.replace("sessionid", ""),
        COOKIE.replace(".douyin.com", "unrelated.douyin.com"),
        "sessionid=",
    ):
        assert (await upload(bad)).status_code == 400

    async def reader(payload):
        assert payload["mode"] == "check" and payload["cookie"] == COOKIE
        user = {**USER, "sec_uid": payload["target"]}
        return {"user": user, "aweme_detail": work(3, author=user)}

    monkeypatch.setattr(douyin_client, "_request", reader)
    seen = []

    def respond(request):
        seen.append(request)
        assert "cookie" not in request.headers
        assert request.headers["Range"] == "bytes=0-1023"
        if len(seen) == 1:
            return httpx.Response(302, headers={"location": MEDIA + "?2", "set-cookie": "secret=x"})
        return httpx.Response(206, content=MP4)

    mock_media(monkeypatch, respond)
    response = await client.post("/api/cookie/test")
    assert response.status_code == 200 and response.json()["video_sample"] == "video 3"
    assert len(seen) == 2 and "PRIVATE" not in response.text
    assert (await client.get("/api/settings")).json()["cookie"]["status"] == "ok"
    assert (await accounts["b"].get("/api/settings")).json()["cookie"]["status"] == "missing"
    for reason in ["browser_unavailable", "verification_required", "access_denied"]:
        monkeypatch.setattr(
            douyin_client,
            "_request",
            AsyncMock(return_value={"issue": {"stage": "posts", "reason": reason}}),
        )
        response = await client.post("/api/cookie/test")
        assert response.status_code == 502 and "PRIVATE" not in response.text
        assert response.json()["error"]["code"] == "douyin_" + reason
        assert (await client.get("/api/settings")).json()["cookie"]["status"] == "unverified"


async def test_validate_media_content_and_redirects(monkeypatch, tmp_path):
    calls = []

    def respond(request):
        calls.append(str(request.url))
        assert "cookie" not in request.headers
        if request.url.path == "/redir":
            return httpx.Response(302, headers={"Location": "https://zjcdn.com.evil.test/bad"})
        if request.url.path == "/html":
            return httpx.Response(200, text="login")
        return httpx.Response(200, content=MP4)

    mock_media(monkeypatch, respond)
    with pytest.raises(ValueError):
        await douyin_video._probe_media_url(["https://cdn.zjcdn.com/redir"])
    with pytest.raises(ScrapeError, match="不完整"):
        await douyin_video._probe_media_url(["https://cdn.zjcdn.com/html"])
    target = tmp_path / "video.mp4"
    await douyin_video._download_video(["http://cdn.zjcdn.com/plain", MEDIA], target)
    assert target.read_bytes() == MP4
    assert calls == ["https://cdn.zjcdn.com/redir", "https://cdn.zjcdn.com/html", MEDIA]
    with pytest.raises(ScrapeError, match="不完整"):
        await douyin_video._download_video(["https://cdn.zjcdn.com/html"], target)
    assert target.read_bytes() == MP4
    assert not target.with_suffix(".mp4.part").exists()


@pytest.mark.parametrize(
    "complete,has_more,empty", [(True, True, False), (True, False, True), (False, False, False)]
)
async def test_never_prune_when_results_are_limited_empty_or_partial(
    monkeypatch, complete, has_more, empty
):
    session = SimpleNamespace(flush=AsyncMock())
    prune = AsyncMock()
    monkeypatch.setattr(creator_sync, "_prune_stale_videos", prune)
    monkeypatch.setattr(
        creator_sync, "_upsert_creator", AsyncMock(return_value=SimpleNamespace(id=1))
    )
    monkeypatch.setattr(creator_sync, "_upsert_video", AsyncMock(return_value=None))
    page = douyin_scraper.ScrapedUserPage(
        creator=douyin_scraper._creator(USER, "alice"),
        videos=[] if empty else douyin_scraper._iter_awemes({"aweme_list": [work(1)]}),
        complete=complete,
        has_more=has_more,
    )
    with tenant_scope(Tenant(uuid4(), "alice")):
        await creator_sync.upsert_scraped_page(session, page, prune_missing=True)
    prune.assert_not_awaited()


async def test_public_content_does_not_prove_login():
    page = Page(
        reply(web.PROFILE, user=USER),
        reply(web.POSTS, has_more=0, aweme_list=[work(1)]),
        reply(web.SELF, user={"uid": "0", "nickname": "guest"}),
    )
    result = await web._creator_video(page, "alice")
    assert result["issue"]["reason"] == "login_unconfirmed"
    assert result["issue"]["stage"] == "login"
    assert "guest" not in json.dumps(result)


async def test_repeated_cursor_stops_without_claiming_complete():
    batch = reply(web.POSTS, has_more=1, max_cursor=1, aweme_list=[work(1)])
    result = await web._read(listing(batch, batch), "user", "alice", None)
    assert len(result["aweme_list"]) == 1
    assert result["issue"]["reason"] == "incomplete"
    assert result["has_more"]


def detail_reply(status=200, *, target=2, **fields):
    return reply(
        web.DETAIL, status=status, query=f"aweme_id={target}", aweme_detail=work(target), **fields
    )


async def test_video_accepts_valid_parallel_detail_without_another_navigation():
    # The website can start several matching GETs in one document.
    denied = detail_reply(403, host="www-hj.douyin.com")
    success = detail_reply()
    page = Page(denied, detail_reply(403), success)
    page.goto = AsyncMock(wraps=page.goto)
    result = await web._read(page, "video", "2", 1)
    assert result.get("aweme_detail", {}).get("aweme_id") == "2"
    page.goto.assert_awaited_once()
    denied.json.assert_not_awaited()


@pytest.mark.parametrize("terminal", [401, 429])
async def test_video_does_not_ignore_auth_or_throttle(terminal):
    success = detail_reply()
    page = Page(detail_reply(403), detail_reply(terminal), success)
    result = await web._read(page, "video", "2", 1)
    assert result["issue"]["http_status"] == terminal
    success.json.assert_not_awaited()


async def test_video_unrelated_success_cannot_clear_denial():
    foreign = detail_reply(host="www.douyin.com.example.test")
    different = detail_reply(target=3)
    page = Page(foreign, different, detail_reply(403), detail_reply(403))
    result = await web._read(page, "video", "2", 1)
    assert result["issue"] == web._denied("detail", 403)
    foreign.json.assert_not_awaited()
    different.json.assert_not_awaited()


def signed_denial():
    denied = detail_reply(403)
    denied.headers = {"content-type": "text/plain; charset=utf-8"}
    denied.body = AsyncMock(return_value=b"PRIVATE token, Sign Invalid")
    return denied


async def test_signature_failure_is_safe_and_not_retryable():
    result = await web._read(
        Page(signed_denial(), signed_denial(), signed_denial()), "video", "2", 1
    )
    issue = DouyinIssue.model_validate(result["issue"])
    assert issue.reason == "access_denied" and issue.denial == "signature"
    assert issue.http_status == 403 and "签名校验" in issue.message
    assert "PRIVATE" not in json.dumps(result) and "PRIVATE" not in issue.model_dump_json()
    assert douyin_category(issue) == "denied" and "denied" not in TRANSIENT_DOWNLOAD


async def test_signature_failure_in_cookie_test_is_not_expiry(accounts, monkeypatch):
    client = accounts["a"]
    response = await client.post("/api/cookie", files={"file": ("c.txt", COOKIE, "text/plain")})
    assert response.status_code == 200
    output = await web._read(Page(signed_denial()), "video", "2", 1)
    monkeypatch.setattr(douyin_client, "_request", AsyncMock(return_value=output))
    response = await client.post("/api/cookie/test")
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "douyin_access_denied"
    saved = (await client.get("/api/settings")).json()["cookie"]
    assert saved["status"] == "unverified" and saved["issue"]["denial"] == "signature"
    assert "签名校验" in saved["issue"]["message"]
    assert "PRIVATE" not in str(saved) and "PRIVATE" not in response.text


async def test_rejected_document_stops_even_with_matching_response():
    page = Page()
    success = detail_reply()

    async def goto(*args, **kwargs):
        page.requested(success.request)
        page.respond(success)
        return SimpleNamespace(status=403)

    page.goto = goto
    result = await web._read(page, "video", "2", 1)
    assert result["issue"]["denial"] == "page"
    assert result["issue"]["http_status"] == 403
    success.json.assert_not_awaited()


async def test_late_new_request_is_ignored_and_hung_sibling_cannot_hide_403(monkeypatch):
    page = Page()
    denied, hung, late = signed_denial(), detail_reply(), detail_reply()

    async def goto(*args, **kwargs):
        page.requested(denied.request)
        page.requested(hung.request)
        page.respond(denied)
        page.requested(late.request)
        page.respond(late)

    page.goto = goto
    monkeypatch.setattr(web, "_DETAIL_SETTLE_SECONDS", 0.01)
    result = await asyncio.wait_for(web._read(page, "video", "2", 1), 1)
    assert result["issue"]["denial"] == "signature"
    late.json.assert_not_awaited()


async def test_incomplete_parallel_success_does_not_clear_denial():
    missing = reply(web.DETAIL, query="aweme_id=2", aweme_detail=work(2, video={"duration": 12}))
    wrong = reply(web.DETAIL, query="aweme_id=2", aweme_detail=work(3))
    duplicate = reply(web.DETAIL, query="aweme_id=2&aweme_id=", aweme_detail=work(2))
    page = Page(signed_denial(), missing, wrong, duplicate)
    result = await web._read(page, "video", "2", 1)
    assert result["issue"]["denial"] == "signature"
    duplicate.json.assert_not_awaited()


@pytest.mark.parametrize("bad_body", [web.Error("private"), TimeoutError()])
async def test_unreadable_denial_body_keeps_the_original_status(bad_body):
    denied = signed_denial()
    denied.body.side_effect = bad_body
    result = await web._read(Page(denied), "video", "2", 1)
    assert result["issue"] == web._denied("detail", 403)


async def test_known_video_uses_only_fresh_matching_work_without_extra_navigation():
    posts = [work(3), work(2, statistics={"digg_count": 12}), work(1)]
    page = listing(reply(web.POSTS, has_more=1, aweme_list=posts))
    result = await web._creator_video(page, "alice", "2")
    assert page.visits == [(web.BASE + "/user/alice", "commit")]
    assert result == {
        "aweme_detail": {**posts[1], "author": {"sec_uid": "alice", "nickname": "Alice"}}
    }
    assert "private account" not in json.dumps(result)
    assert MEDIA not in json.dumps(web._posts({"aweme_list": posts}, "alice"))


@pytest.mark.parametrize("rejection", [401, 403, 429])
async def test_creator_denial_never_navigates_to_video(rejection):
    page = listing(reply(web.POSTS, status=rejection))
    page.detail_responses = (detail_reply(),)
    result = await web._creator_video(page, "alice", "2")
    assert result["issue"]["http_status"] == rejection
    assert len(page.visits) == 1


async def test_creator_work_requires_confirmed_login_even_with_playback():
    page = Page(
        reply(web.PROFILE, user=USER),
        reply(web.POSTS, has_more=1, aweme_list=[work(2, statistics={})]),
        reply(web.SELF, user={"uid": "0", "nickname": "guest"}),
    )
    result = await web._creator_video(page, "alice", "2")
    assert result["issue"]["reason"] == "login_unconfirmed"
    assert "aweme_detail" not in result and MEDIA not in json.dumps(result)
    assert len(page.visits) == 1


@pytest.mark.parametrize(
    "row",
    [
        work(3, statistics={}),
        work(2, video={"duration": 100}, statistics={}),
        work(2, author={"sec_uid": "bob"}, statistics={}),
        work(2, create_time=None, statistics={}),
    ],
)
async def test_older_or_partial_work_reads_only_its_own_detail_once(row):
    page = listing(reply(web.POSTS, has_more=0, aweme_list=[work(1), row]))
    page.detail_responses = (signed_denial(),)
    result = await web._creator_video(page, "alice", "2")
    assert result["issue"]["denial"] == "signature"
    assert [url for url, _ in page.visits] == [web.BASE + "/user/alice", web.BASE + "/video/2"]


async def test_video_request_checks_owner_outside_the_browser(monkeypatch):
    reader = AsyncMock(return_value={"aweme_detail": work(2, author={"sec_uid": "bob"})})
    monkeypatch.setattr(douyin_client, "_request", reader)
    with tenant_scope(Tenant(uuid4(), "alice")), pytest.raises(ScrapeError) as exc:
        await douyin_video._fetch_video_detail("2", COOKIE, owner="alice")
    assert exc.value.issue.reason == "incomplete"
    reader.assert_awaited_once_with(
        dict(mode="video", target="2", cookie=COOKIE, limit=1, owner="alice")
    )


async def test_malformed_creator_is_rejected_before_launch():
    result = await web.browse(
        dict(mode="video", target="2", owner="alice/../bob", limit=1, cookie=COOKIE)
    )
    assert result["issue"]["reason"] == "incomplete"
