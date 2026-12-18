"""Offline YouTube media regressions. Provider traffic is stubbed at the yt-dlp boundary."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import yt_dlp

from voxpress import youtube_sync
from voxpress.pipeline import youtube_ytdlp as yt
from voxpress.pipeline.runner import TaskRunner
from voxpress.routers.settings import _looks_like_youtube_auth_error
from voxpress.tenancy import Tenant, attempt_media_scope, tenant_scope

VIDEO = "abcdefghijk"
URL = f"https://www.youtube.com/watch?v={VIDEO}"
CID = "UCabcdefghijklmnopqrstuv"
INFO = {
    "id": VIDEO,
    "title": "Sample",
    "channel_id": CID,
    "duration": 44,
    "view_count": 420,
    "like_count": 12,
    "upload_date": "20261216",
    "formats": [],
}
JSON3 = json.dumps({"events": [{"tStartMs": 2300, "segs": [{"utf8": "Hello"}]}]})
CAPTION = [{"ext": "json3", "data": JSON3}]


@pytest.fixture
def media(monkeypatch, tmp_path):
    monkeypatch.setattr(yt.settings, "audio_dir", tmp_path / "audio")
    with tenant_scope(Tenant(uuid4(), "sample")):
        with attempt_media_scope(yt.settings.tenant_audio_dir):
            yield yt.settings.tenant_audio_dir


def test_unprocessed_video_retains_counts_without_download_formats(monkeypatch):
    extract = Mock(return_value={**INFO, "url": "https://example.invalid/?signature=secret"})
    embed = AsyncMock()
    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    monkeypatch.setattr(yt, "fetch_oembed_video", embed)
    video = yt._probe_video_sync(f"https://youtu.be/{VIDEO}?list=123")
    extract.assert_called_once_with(URL, download=False, process=False)
    embed.assert_not_awaited()
    assert video.source_url == URL and video.channel.channel_id == CID
    assert (video.duration_sec, video.plays, video.likes, video.published_at.year) == (
        44,
        420,
        12,
        2026,
    )


def test_reject_mismatched_identity_and_rate_limit_without_oembed(monkeypatch):
    extract = Mock(side_effect=[{**INFO, "id": "wrong"}, RuntimeError("HTTP Error 429: secret")])
    embed = AsyncMock()
    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    monkeypatch.setattr(yt, "fetch_oembed_video", embed)
    with pytest.raises(yt.YouTubeExtractError, match="不匹配"):
        yt._probe_video_sync(URL)
    with pytest.raises(yt.YouTubeExtractError, match="限流") as error:
        yt._probe_video_sync(URL)
    assert "secret" not in str(error.value)
    embed.assert_not_awaited()


async def test_feed_never_accepts_other_channel_metadata(monkeypatch):
    feed = yt._video_from_info({"id": VIDEO, "channel_id": CID})
    other = yt._video_from_info({**INFO, "channel_id": "UCzyxwvutsrqponmlkjihgfe"})
    monkeypatch.setattr(youtube_sync, "probe_video", AsyncMock(return_value=other))
    assert await youtube_sync._enrich_lightweight_youtube_videos([feed]) == [feed]


async def test_partial_metadata_keeps_previous_stats_and_date(media):
    existing = SimpleNamespace(
        duration_sec=44,
        likes=12,
        plays=420,
        comments=3,
        cover_url="image",
        published_at="previous",
    )
    session = SimpleNamespace(get=AsyncMock(return_value=existing), flush=AsyncMock())
    partial = yt._video_from_info({"id": VIDEO, "channel_id": CID})
    meta = yt._extractor_result_from_video(partial, audio_path=media / "audio.m4a")
    await TaskRunner()._upsert_video(session, meta, 1)
    assert (existing.duration_sec, existing.likes, existing.plays, existing.comments) == (
        44,
        12,
        420,
        3,
    )
    assert existing.published_at == "previous" and existing.cover_url == "image"


def test_subtitle_download_uses_single_original_track_even_without_formats(monkeypatch, media):
    # Exercise real yt-dlp selection and file writing with inline subtitles, offline.
    stale = media / f"youtube_{VIDEO}.en.json3"
    stale.write_text("unrelated")
    metadata = {
        **INFO,
        "language": "en",
        "webpage_url": URL,
        "extractor": "youtube",
        "subtitles": {"live_chat": CAPTION},
        "automatic_captions": {
            "zh-Hans": [{"ext": "json3", "data": "invalid"}],
            "en": [{"ext": "json3", "data": "invalid"}],
            "en-orig": CAPTION,
        },
    }
    extract = Mock(return_value=metadata)
    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    result = yt._fetch_transcript_sync(URL)
    extract.assert_called_once_with(URL, download=False, process=False)
    assert result.source == "youtube_subtitle" and result.segments == [(2, "Hello")]
    assert list(metadata["requested_subtitles"]) == ["en-orig"]
    assert list(media.iterdir()) == [stale] and stale.read_text() == "unrelated"


def test_track_priority_and_unsupported_formats():
    info = {"automatic_captions": {"en-orig": CAPTION, "zh": CAPTION}}
    info["subtitles"] = {"zh-TW": [{"ext": "vtt"}], "en": CAPTION}
    assert yt._subtitle_track(info) == ("subtitles", "zh-TW")
    info["subtitles"] = {"zh": [{"ext": "ttml"}], "live_chat": CAPTION, "../en": CAPTION}
    assert yt._subtitle_track(info) == ("automatic_captions", "en-orig")
    assert yt._subtitle_track({"subtitles": info["subtitles"]}) is None


def test_subtitle_429_stops_after_one_track_and_hides_urls(monkeypatch, media, capsys):
    meta = {**INFO, "automatic_captions": {"zh-Hans": CAPTION, "en-orig": CAPTION}}
    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", Mock(return_value=meta))
    attempts = []

    def limited(ydl, info, download):
        attempts.append(ydl.params["subtitleslangs"])
        assert ydl.params["retries"] == 0
        ydl.report_error("HTTP Error 429: https://example.invalid/?signature=secret")

    monkeypatch.setattr(yt_dlp.YoutubeDL, "process_ie_result", limited)
    with pytest.raises(yt.YouTubeTranscriptError, match="限流.*429") as error:
        yt._fetch_transcript_sync(URL, cookie_text="SID=test")
    assert attempts == [["en-orig"]] and not list(media.iterdir())
    assert "secret" not in str(error.value) + capsys.readouterr().err
    assert not _looks_like_youtube_auth_error(str(error.value))


def test_no_track_is_distinct_from_unreadable_track(monkeypatch, media):
    extract = Mock(side_effect=[INFO, {**INFO, "subtitles": {"en": CAPTION}}])
    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    process = Mock()
    monkeypatch.setattr(yt_dlp.YoutubeDL, "process_ie_result", process)
    assert yt._fetch_transcript_sync(URL) is None
    process.assert_not_called()
    with pytest.raises(yt.YouTubeTranscriptError, match="无法解析"):
        yt._fetch_transcript_sync(URL)
    assert not list(media.iterdir())


def test_parser_skips_invalid_data_and_rolling_vtt(media):
    path = media / "sample"
    for malformed in ("<html>error</html>", "[]", '{"events":[{"tStartMs":"oops","segs":[]}]}'):
        path.write_text(malformed)
        assert yt._parse_json3(path) is None
        assert yt._parse_vtt(path) is None
    path.write_text(
        "WEBVTT\nLanguage: en\n\n1\n00:00:02.300 --> 00:00:03.900\n<c>A &amp; B</c>\n\n"
        "00:04.000 --> 00:06.000\nA &amp; B\n<00:04.350>2026"
    )
    assert yt._parse_vtt(path).segments == [(2, "A & B"), (4, "2026")]


def test_invalid_local_audio_never_short_circuits_a_retry(media, monkeypatch):
    video_id = f"youtube:{VIDEO}"
    part = media / f"{video_id}.m4a.part"
    part.write_bytes(b"partial")
    assert TaskRunner._existing_audio(media, video_id) is None
    cached = media / f"{video_id}.m4a"
    cached.write_bytes(b"not audio")
    monkeypatch.setattr(yt.subprocess, "run", Mock(return_value=SimpleNamespace(stdout=b"{}")))
    assert TaskRunner._existing_audio(media, video_id) is None
    assert cached.exists() and part.exists()


@pytest.mark.parametrize(
    "outcome", ["part", "wrong_id", "empty", "bad_stream", "format", "success"]
)
def test_audio_only_promotes_verified_m4a(monkeypatch, media, outcome):
    target = media / f"youtube:{VIDEO}.m4a"
    target.write_bytes(b"old")
    paths = []

    def download(ydl, url, download):
        assert url == URL and download
        assert ydl.params["format"].startswith("bestaudio[ext=m4a]/bestaudio/")
        assert ydl.params["postprocessors"][0]["preferredcodec"] == "m4a"
        assert ydl.params["skip_unavailable_fragments"] is False
        if outcome == "format":
            raise RuntimeError("Requested format is not available: secret")
        template = ydl.params["outtmpl"]["default"]
        path = Path(template % {"ext": "m4a"})
        assert path.parent.parent == media
        paths.append(path)
        path.with_suffix(".m4a.part").write_bytes(b"incomplete")
        if outcome != "part":
            path.write_bytes(b"" if outcome == "empty" else b"new")
        return {**INFO, "id": "other" if outcome == "wrong_id" else VIDEO}

    def probe(cmd, **kwargs):
        assert cmd[0] == "ffprobe" and cmd[-1] == str(paths[0])
        return SimpleNamespace(
            stdout=json.dumps(
                {
                    "streams": [] if outcome == "bad_stream" else [{"codec_type": "audio"}],
                    "format": {"format_name": "mov,mp4,m4a", "duration": "44.1"},
                }
            )
        )

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", download)
    monkeypatch.setattr(yt.subprocess, "run", probe)
    if outcome == "success":
        result = yt._extract_audio_sync(URL)
        assert result.audio_path == target and target.read_bytes() == b"new"
    else:
        with pytest.raises(yt.YouTubeExtractError) as error:
            yt._extract_audio_sync(URL)
        assert "secret" not in str(error.value)
        assert target.read_bytes() == b"old"
    assert list(media.iterdir()) == [target]
