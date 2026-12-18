"""Keep author URLs separate from stable IDs used by YouTube feeds and stored creators."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import sys

import httpx
import pytest
from sqlalchemy import select

from voxpress import youtube_sync as sync
from voxpress.db import session_scope
from voxpress.models import Creator, Video
from voxpress.pipeline import youtube_rss as rss, youtube_ytdlp as yt
from voxpress.pipeline.youtube_url import channel_reference, resolve_youtube_url, UnknownYouTubeLink
from voxpress.tenancy import tenant_scope

CID = "UCabcdefghijklmnopqrstuv"
OTHER = "UCzyxwvutsrqponmlkjihgfe"
HANDLE = "@test.demo-1"
URL = "https://www.youtube.com/" + HANDLE
CHANNEL_URL = "https://www.youtube.com/channel/" + CID
VIDEO = "https://www.youtube.com/watch?v=abcdefghijk"
PK = "youtube:abcdefghijk"
CHANNEL = yt.YouTubeChannelInfo(channel_id=CID, handle=HANDLE, name="Demo")
PROXY = "http://proxy.invalid:8080"


def oembed(url=URL):
    return SimpleNamespace(
        video_id=PK,
        author_name="Demo",
        author_url=url,
        source_url=VIDEO,
        title="test title",
        thumbnail_url=None,
    )


@pytest.mark.parametrize(
    "bad",
    [
        "Demo",
        "abcdefghijk",
        "UC123",
        "https://youtube.com.evil.test/@example",
        "https://www.youtube.com/channel/" + URL,
        "file:///tmp/test",
        "https://youtube.com/@one%2Ftwo",
        "https://youtube.com/watch?v=abcdefghijk",
    ],
)
def test_reference_rejects_non_channels(bad):
    assert channel_reference(bad) is None


def test_channel_link_normalization():
    assert channel_reference(CHANNEL_URL + "/shorts?view=0").external_id == CID
    assert channel_reference(CID).canonical_url == CHANNEL_URL
    assert channel_reference(HANDLE).canonical_url == URL
    assert channel_reference("https://youtube.com/@%E6%B5%8B%E8%AF%95/videos").handle == "@测试"
    with pytest.raises(UnknownYouTubeLink):
        resolve_youtube_url("https://www.youtube.com/channel/" + URL)


def test_extractor_prefers_channel_id_over_handle_or_video_id():
    info = {"id": "abcdefghijk", "uploader_id": HANDLE, "channel_url": CHANNEL_URL}
    channel = yt._channel_from_info(info)
    assert channel.channel_id == CID and channel.handle == HANDLE
    assert yt._merge_channel_about(channel, {"channel_id": OTHER}).channel_id == CID
    assert yt._channel_from_info({"id": "abcdefghijk", "title": "Not a channel"}).channel_id == ""
    with pytest.raises(yt.YouTubeExtractError, match="不匹配"):
        yt._checked_channel(channel, "https://www.youtube.com/channel/" + OTHER)


@pytest.mark.parametrize("author_url", [URL, CHANNEL_URL, None, "https://example.invalid/@other"])
def test_oembed_fallback_never_uses_author_url_as_channel_id(monkeypatch, author_url):
    ydl = MagicMock()
    ydl.return_value.__enter__.return_value.extract_info.side_effect = ValueError("no metadata")
    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=ydl))
    embed = AsyncMock(return_value=oembed(author_url))
    resolve = MagicMock(return_value=CHANNEL)
    monkeypatch.setattr(yt, "fetch_oembed_video", embed)
    monkeypatch.setattr(yt, "_resolve_channel_sync", resolve)
    if author_url in (URL, CHANNEL_URL):
        video = yt._probe_video_sync(VIDEO, proxy_url=PROXY)
        assert video.id == PK and video.channel.channel_id == CID
    else:
        with pytest.raises(yt.YouTubeExtractError, match="频道"):
            yt._probe_video_sync(VIDEO, proxy_url=PROXY)
    embed.assert_awaited_once_with(VIDEO, proxy_url=PROXY)
    if author_url == URL:
        resolve.assert_called_once_with(URL, None, PROXY)
    else:
        resolve.assert_not_called()


@pytest.mark.parametrize(
    "feed_id,entry_id,ok",
    [(CID[2:], CID, True), (CID, CID, True), (OTHER, CID, False), (CID, OTHER, False)],
)
async def test_rss_checks_channel_ownership(monkeypatch, feed_id, entry_id, ok):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(
            200,
            text=f"""<feed xmlns="http://www.w3.org/2005/Atom"
        xmlns:yt="http://www.youtube.com/xml/schemas/2015">
        <yt:channelId>{feed_id}</yt:channelId><entry><yt:channelId>{entry_id}</yt:channelId>
        <yt:videoId>abcdefghijk</yt:videoId></entry></feed>""",
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **opts: client(transport=httpx.MockTransport(handle), **opts)
    )
    with pytest.raises(rss.YouTubeRssError):
        await rss.fetch_channel_feed(URL)
    assert not requests
    if ok:
        assert (await rss.fetch_channel_feed(CID))[0].id == PK
    else:
        with pytest.raises(rss.YouTubeRssError, match="不匹配"):
            await rss.fetch_channel_feed(CID)
    assert len(requests) == 1 and requests[0].url.params["channel_id"] == CID


async def insert_legacy(tenant, value=URL):
    with tenant_scope(tenant):
        async with session_scope() as s:
            c = Creator(platform="youtube", external_id=value, name="Demo", handle=HANDLE)
            s.add(c)
            await s.flush()
            s.add(Video(id=PK, creator_id=c.id, title="Sample", source_url=VIDEO, duration_sec=11))
            return c.id


def mock_resolution(monkeypatch, author_url=URL):
    monkeypatch.setattr(sync, "fetch_oembed_video", AsyncMock(return_value=oembed(author_url)))
    monkeypatch.setattr(sync, "load_youtube_proxy_url", AsyncMock(return_value=PROXY))
    monkeypatch.setattr(sync, "resolve_channel", AsyncMock(return_value=CHANNEL))


async def test_refresh_repairs_legacy_id_in_place_for_only_one_tenant(accounts, monkeypatch):
    alice, bob = accounts["alice"], accounts["bob"]
    aid = await insert_legacy(alice)
    bid = await insert_legacy(bob)
    mock_resolution(monkeypatch)
    feed = AsyncMock(
        return_value=[
            rss.YouTubeRssVideo(PK, "abcdefghijk", "title", VIDEO, datetime.now(timezone.utc))
        ]
    )
    monkeypatch.setattr(sync, "fetch_channel_feed", feed)
    with tenant_scope(alice):
        creator, count, tasks = await sync.refresh_youtube_channel_by_id(URL, max_videos=5)
        assert creator.id == aid and creator.external_id == CID and count == 1 and not tasks
        feed.assert_awaited_once_with(CID, max_videos=5, proxy_url=PROXY)
        sync.resolve_channel.assert_awaited_once_with(URL)
        sync.fetch_oembed_video.assert_awaited_once_with(VIDEO, proxy_url=PROXY)
        async with session_scope() as s:
            assert (await s.get(Video, PK)).creator_id == aid
            assert (
                await s.scalars(select(Creator.id).where(Creator.platform == "youtube"))
            ).all() == [aid]
        await sync.refresh_youtube_channel_by_id(CID, max_videos=5)
        sync.resolve_channel.assert_awaited_once()
    with tenant_scope(bob):
        async with session_scope() as s:
            assert (await s.get(Creator, bid)).external_id == URL


async def test_backfill_and_rss_fallback_use_only_canonical_url(accounts, monkeypatch):
    await insert_legacy(accounts["alice"], CHANNEL_URL)
    fallback = AsyncMock(return_value=(object(), 5, []))
    mock_resolution(monkeypatch)
    monkeypatch.setattr(
        sync, "fetch_channel_feed", AsyncMock(side_effect=rss.YouTubeRssError("404"))
    )
    monkeypatch.setattr(sync, "sync_youtube_channel", fallback)
    with tenant_scope(accounts["alice"]):
        await sync.refresh_youtube_channel_by_id(CHANNEL_URL, max_videos=5)
        fallback.assert_awaited_once_with(CHANNEL_URL, max_videos=5, prune_missing=False)
        sync.resolve_channel.assert_not_awaited()


@pytest.mark.parametrize("reason", ["conflict", "changed_owner", "invalid_id"])
async def test_cannot_merge_or_reassign_unverified_channel(accounts, monkeypatch, reason):
    aid = await insert_legacy(accounts["alice"])
    mock_resolution(
        monkeypatch, URL if reason != "changed_owner" else "https://www.youtube.com/@other"
    )
    if reason == "invalid_id":
        sync.resolve_channel.return_value = yt.YouTubeChannelInfo(
            channel_id=URL, handle=HANDLE, name="Demo"
        )
    feed = AsyncMock()
    monkeypatch.setattr(sync, "fetch_channel_feed", feed)
    with tenant_scope(accounts["alice"]):
        if reason == "conflict":
            async with session_scope() as s:
                s.add(Creator(platform="youtube", external_id=CID, name="Other", handle="@other"))
        with pytest.raises(yt.YouTubeExtractError):
            await sync.refresh_youtube_channel_by_id(URL, max_videos=5)
        feed.assert_not_awaited()
        async with session_scope() as s:
            assert (await s.get(Creator, aid)).external_id == URL
            assert (await s.get(Video, PK)).creator_id == aid


async def test_video_import_rejects_unresolved_owner_before_writing(accounts, monkeypatch):
    from voxpress.routers import resolve as router

    unresolved = yt.YouTubeChannelInfo(channel_id=URL, handle=HANDLE, name="Demo")
    monkeypatch.setattr(
        router, "probe_video", AsyncMock(return_value=SimpleNamespace(channel=unresolved))
    )
    result = await accounts["a"].post("/api/resolve", json={"url": VIDEO})
    assert result.status_code == 502
    assert result.json()["error"]["detail"]["stage"] == "youtube_video_probe"
    assert URL not in result.text
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            assert await s.scalar(select(Creator.id).where(Creator.platform == "youtube")) is None
            assert await s.get(Video, PK) is None
