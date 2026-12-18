from __future__ import annotations

import asyncio
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import httpx

from voxpress.config import settings
from voxpress.db import session_scope
from voxpress.models import SettingEntry
from voxpress.pipeline.protocols import Extractor, ExtractorResult, TranscriptResult
from voxpress.pipeline.youtube_oembed import fetch_oembed_video
from voxpress.pipeline.youtube_url import (
    ResolvedYouTubeUrl,
    UnknownYouTubeLink,
    channel_reference,
    is_channel_id,
    resolve_youtube_url,
    strip_youtube_video_pk,
    youtube_video_pk,
)


class YouTubeExtractError(RuntimeError):
    pass


class YouTubeTranscriptError(YouTubeExtractError):
    pass


UNKNOWN_YOUTUBE_PUBLISHED_AT = datetime(1970, 1, 1, tzinfo=timezone.utc)
_BUNDLED_DENO = Path("/usr/local/lib/voxpress-youtube/deno")


@dataclass(frozen=True)
class YouTubeChannelInfo:
    channel_id: str
    handle: str
    name: str
    bio: str | None = None
    region: str | None = None
    avatar_url: str | None = None
    followers: int = 0
    video_count: int = 0


@dataclass(frozen=True)
class YouTubeVideoInfo:
    id: str
    external_id: str
    title: str
    duration_sec: int
    plays: int
    likes: int
    comments: int
    cover_url: str | None
    source_url: str
    published_at: datetime
    channel: YouTubeChannelInfo


class YouTubeExtractor(Extractor):
    async def extract(self, url: str) -> ExtractorResult:
        video = await probe_video(url)
        audio_path = settings.tenant_audio_dir / f"{video.id}.m4a"
        return _extractor_result_from_video(video, audio_path=audio_path)


async def probe_video(url: str) -> YouTubeVideoInfo:
    cookie_text = await load_youtube_cookie_text()
    proxy_url = await load_youtube_proxy_url()
    return await asyncio.to_thread(_probe_video_sync, url, cookie_text, proxy_url=proxy_url)


async def resolve_channel(url: str) -> YouTubeChannelInfo:
    ref = channel_reference(url)
    if not ref:
        raise YouTubeExtractError("无法识别 YouTube 频道，请检查频道主页链接。")
    cookie_text = await load_youtube_cookie_text()
    proxy_url = await load_youtube_proxy_url()
    return await asyncio.to_thread(_resolve_channel_sync, ref.canonical_url, cookie_text, proxy_url)


async def fetch_channel_videos(url: str, *, max_videos: int | None) -> tuple[YouTubeChannelInfo, list[YouTubeVideoInfo]]:
    cookie_text = await load_youtube_cookie_text()
    proxy_url = await load_youtube_proxy_url()
    return await asyncio.to_thread(_fetch_channel_videos_sync, url, max_videos, cookie_text, proxy_url)


async def fetch_transcript(url: str) -> TranscriptResult | None:
    cookie_text = await load_youtube_cookie_text()
    proxy_url = await load_youtube_proxy_url()
    return await asyncio.to_thread(_fetch_transcript_sync, url, cookie_text, proxy_url)


async def probe_video_transcript_for_cookie_test(url: str, cookie_text: str) -> TranscriptResult | None:
    proxy_url = await load_youtube_proxy_url()
    return await asyncio.to_thread(_fetch_transcript_sync, url, cookie_text, proxy_url)


async def extract_audio(url: str) -> ExtractorResult:
    cookie_text = await load_youtube_cookie_text()
    proxy_url = await load_youtube_proxy_url()
    return await asyncio.to_thread(_extract_audio_sync, url, cookie_text, proxy_url)


async def load_youtube_proxy_url() -> str | None:
    async with session_scope() as s:
        row = await s.get(SettingEntry, "youtube_proxy")
    if row is None:
        return None
    proxy_url = str((row.value or {}).get("url") or "").strip()
    return proxy_url or None


async def load_youtube_cookie_text() -> str | None:
    async with session_scope() as s:
        row = await s.get(SettingEntry, "youtube_cookie")
    if row is None:
        return None
    text = str((row.value or {}).get("text") or "").strip()
    return text or None


async def probe_video_metadata_for_cookie_test(url: str, cookie_text: str) -> YouTubeVideoInfo:
    proxy_url = await load_youtube_proxy_url()
    return await asyncio.to_thread(
        _probe_video_sync,
        url,
        cookie_text,
        allow_oembed_fallback=False,
        process=False,
        proxy_url=proxy_url,
    )


class _QuietLogger:
    """yt-dlp prints signed URLs to stderr even in quiet mode."""

    def debug(self, message: str) -> None:
        pass

    warning = error = debug


def _rate_limited(exc: Exception) -> bool:
    return bool(re.search(r"\b429\b|too many requests", str(exc), re.I))


def looks_like_youtube_auth_error(message: str) -> bool:
    text = message.lower()
    if "proxy authentication" in text or "http 407" in text:
        return False
    return any(
        marker in text
        for marker in (
            "sign in", "not a bot", "需要登录验证", "cookies have expired",
            "cookies are no longer valid", "cookie expired", "login required",
            "please log in", "authentication required", "use --cookies for authentication",
        )
    )


def _failure(operation: str, exc: Exception) -> str:
    # Never return provider messages, cookies, proxy URLs or signed media links.
    text = str(exc).lower()
    if _rate_limited(exc):
        reason = "请求被限流（HTTP 429），请稍后再试"
    elif "403" in text:
        reason = "访问被拒绝（HTTP 403）"
    elif "requested format" in text or "no video formats" in text:
        reason = "没有可用的媒体格式，请检查 yt-dlp 和 JavaScript 运行时"
    elif "private video" in text or "members-only" in text or "age-restricted" in text:
        reason = "当前账号无权访问此视频"
    elif looks_like_youtube_auth_error(text):
        reason = "需要登录验证，请检查 YouTube Cookie"
    elif "ffmpeg" in text or "ffprobe" in text:
        reason = "音频处理失败，请检查 FFmpeg 和 ffprobe"
    elif "timeout" in text or "timed out" in text:
        reason = "网络连接超时，请稍后再试"
    else:
        reason = "请检查视频是否可访问及网络设置"
    return f"YouTube {operation}失败，{reason}"


def _base_ytdlp_opts(proxy_url: str | None = None) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "logger": _QuietLogger(),
        "cachedir": False,
        "socket_timeout": 15,
        "retries": 0,
        "extractor_retries": 0,
        "fragment_retries": 0,
        # Use yt-dlp's cookie-aware client defaults and the locally pinned EJS package.
        "js_runtimes": _youtube_js_runtimes(),
    }
    if proxy_url:
        opts["proxy"] = proxy_url
    return opts


def _youtube_js_runtimes() -> dict[str, dict[str, str]]:
    deno_path = str(_BUNDLED_DENO) if os.access(_BUNDLED_DENO, os.X_OK) else shutil.which("deno")
    if deno_path:
        return {"deno": {"path": deno_path}}
    node_path = shutil.which("node")
    return {"node": {"path": node_path}} if node_path else {"deno": {}}


def _write_youtube_cookie_file(cookie_text: str) -> Path:
    fd, raw_path = tempfile.mkstemp(prefix="vp_youtube_cookies_", suffix=".txt")
    path = Path(raw_path)
    cookie_text = cookie_text.strip()
    try:
        if cookie_text.startswith("# Netscape") or "\t" in cookie_text:
            payload = cookie_text
        else:
            lines = ["# Netscape HTTP Cookie File"]
            for pair in cookie_text.split(";"):
                pair = pair.strip()
                if not pair or "=" not in pair:
                    continue
                key, value = pair.split("=", 1)
                lines.append(f".youtube.com\tTRUE\t/\tTRUE\t0\t{key.strip()}\t{value.strip()}")
            payload = "\n".join(lines)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return path


@contextmanager
def _youtube_cookie_opts(cookie_text: str | None) -> Iterator[dict[str, str]]:
    cookie_path: Path | None = None
    try:
        if cookie_text:
            cookie_path = _write_youtube_cookie_file(cookie_text)
            yield {"cookiefile": str(cookie_path)}
        else:
            yield {}
    finally:
        if cookie_path and cookie_path.exists():
            try:
                cookie_path.unlink()
            except OSError:
                pass


def _video_link(url: str) -> ResolvedYouTubeUrl:
    try:
        link = resolve_youtube_url(url)
    except (UnknownYouTubeLink, ValueError):
        raise YouTubeExtractError("无法识别 YouTube 视频链接。") from None
    if link.kind != "video" or not link.external_id:
        raise YouTubeExtractError("请提供 YouTube 单条视频链接。")
    return link


def _check_video(info: Any, link: ResolvedYouTubeUrl) -> None:
    if not isinstance(info, dict) or info.get("id") != link.external_id:
        raise YouTubeExtractError("YouTube 返回的视频与目标视频不匹配。")


def _probe_video_sync(
    url: str,
    cookie_text: str | None = None,
    *,
    allow_oembed_fallback: bool = True,
    process: bool = False,
    proxy_url: str | None = None,
) -> YouTubeVideoInfo:
    import yt_dlp

    link = _video_link(url)
    with _youtube_cookie_opts(cookie_text) as cookie_opts:
        opts = {
            **_base_ytdlp_opts(proxy_url),
            **cookie_opts,
            "skip_download": True,
            "noplaylist": True,
            "ignore_no_formats_error": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            try:
                # Format selection can fail even when all video fields are available.
                info = ydl.extract_info(link.canonical_url, download=False, process=process)
            except Exception as exc:
                error = YouTubeExtractError(_failure("视频元数据读取", exc))
                if not allow_oembed_fallback or _rate_limited(exc):
                    raise error from None
                try:
                    oembed = asyncio.run(fetch_oembed_video(link.canonical_url, proxy_url=proxy_url))
                except Exception:
                    raise error from None
                return YouTubeVideoInfo(
                    id=oembed.video_id,
                    external_id=strip_youtube_video_pk(oembed.video_id),
                    title=oembed.title,
                    duration_sec=0,
                    plays=0,
                    likes=0,
                    comments=0,
                    cover_url=oembed.thumbnail_url,
                    source_url=oembed.source_url,
                    published_at=UNKNOWN_YOUTUBE_PUBLISHED_AT,
                    channel=_video_channel(oembed.author_url, oembed.author_name, cookie_text, proxy_url),
                )
    _check_video(info, link)
    video = _video_from_info(info)
    if is_channel_id(video.channel.channel_id) or not allow_oembed_fallback:
        return video
    channel = _video_channel(video.channel.channel_id, video.channel.name, cookie_text, proxy_url)
    return replace(video, channel=channel)


def _video_channel(
    reference: str | None, name: str, cookie_text: str | None, proxy_url: str | None
) -> YouTubeChannelInfo:
    """oEmbed exposes an author URL. Only persist the stable channel ID."""
    ref = channel_reference(reference or "")
    if not ref:
        raise YouTubeExtractError("视频没有可核验的 YouTube 频道，请导入频道主页。")
    if ref.external_id:
        return YouTubeChannelInfo(
            channel_id=ref.external_id, handle=_derive_handle(reference, name), name=name
        )
    return _resolve_channel_sync(ref.canonical_url, cookie_text, proxy_url)


def _checked_channel(channel: YouTubeChannelInfo, url: str) -> YouTubeChannelInfo:
    ref = channel_reference(url)
    if not ref or not is_channel_id(channel.channel_id):
        raise YouTubeExtractError("未能解析 YouTube 频道 ID，请检查频道主页。")
    if ref.external_id and ref.external_id != channel.channel_id:
        raise YouTubeExtractError("YouTube 返回的频道与目标频道不匹配。")
    return channel


def _resolve_channel_sync(
    url: str,
    cookie_text: str | None = None,
    proxy_url: str | None = None,
) -> YouTubeChannelInfo:
    import yt_dlp

    with _youtube_cookie_opts(cookie_text) as cookie_opts:
        opts = {
            **_base_ytdlp_opts(proxy_url),
            **cookie_opts,
            "skip_download": True,
            "extract_flat": "in_playlist",
            "playlistend": 1,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            try:
                info = ydl.extract_info(url, download=False, process=False)
            except Exception as exc:  # noqa: BLE001
                raise YouTubeExtractError(_failure("频道解析", exc)) from None
    if not isinstance(info, dict):
        raise YouTubeExtractError("YouTube 频道返回空元数据")
    channel = _channel_from_info(info)
    channel = _merge_channel_about(channel, _scrape_channel_about_metadata(url, cookie_text, proxy_url))
    return _checked_channel(channel, url)


def _fetch_channel_videos_sync(
    url: str,
    max_videos: int | None,
    cookie_text: str | None = None,
    proxy_url: str | None = None,
) -> tuple[YouTubeChannelInfo, list[YouTubeVideoInfo]]:
    with _youtube_cookie_opts(cookie_text) as cookie_opts:
        opts = {
            **_base_ytdlp_opts(proxy_url),
            **cookie_opts,
            "skip_download": True,
            "extract_flat": "in_playlist",
            "playlistend": max_videos,
        }
        return _fetch_channel_videos_with_opts(url, max_videos, opts, cookie_text, proxy_url)


def _fetch_channel_videos_with_opts(
    url: str,
    max_videos: int | None,
    opts: dict[str, Any],
    cookie_text: str | None,
    proxy_url: str | None,
) -> tuple[YouTubeChannelInfo, list[YouTubeVideoInfo]]:
    import yt_dlp

    tab_urls = _channel_tab_urls(url)
    videos_by_id: dict[str, YouTubeVideoInfo] = {}
    channel: YouTubeChannelInfo | None = None
    with yt_dlp.YoutubeDL(opts) as ydl:
        for tab_url in tab_urls:
            try:
                info = ydl.extract_info(tab_url, download=False, process=False)
            except Exception as exc:  # noqa: BLE001
                if tab_url == tab_urls[0]:
                    raise YouTubeExtractError(_failure("频道作品读取", exc)) from None
                continue
            if not isinstance(info, dict):
                continue
            channel = channel or _channel_from_info(info)
            entries = info.get("entries") or []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                video_id = str(entry.get("id") or "").strip()
                if not _looks_like_video_id(video_id) or video_id in videos_by_id:
                    continue
                active_channel = channel or _channel_from_info(info)
                flat_video = _video_from_info(entry, channel=active_channel)
                videos_by_id[video_id] = _enrich_video_info(
                    flat_video,
                    channel=active_channel,
                    cookie_text=cookie_text,
                    proxy_url=proxy_url,
                )
                if max_videos is not None and len(videos_by_id) >= max_videos:
                    break
            if max_videos is not None and len(videos_by_id) >= max_videos:
                break
    if channel is None:
        raise YouTubeExtractError("YouTube 频道返回空元数据")
    channel = _merge_channel_about(channel, _scrape_channel_about_metadata(url, cookie_text, proxy_url))
    declared_total = _scrape_channel_video_count(url)
    channel = YouTubeChannelInfo(
        channel_id=channel.channel_id,
        handle=channel.handle,
        name=channel.name,
        bio=channel.bio,
        region=channel.region,
        avatar_url=channel.avatar_url,
        followers=channel.followers,
        video_count=max(declared_total or 0, len(videos_by_id), channel.video_count),
    )
    videos = sorted(videos_by_id.values(), key=lambda item: item.published_at, reverse=True)
    if max_videos is not None:
        videos = videos[:max_videos]
    return _checked_channel(channel, url), videos


def _subtitle_track(info: dict[str, Any]) -> tuple[str, str] | None:
    """Choose one track before making any subtitle request, avoiding translation fan-out."""
    preferred = ("zh-hans", "zh-cn", "zh", "zh-hant", "zh-tw", "en")
    language = str(info.get("language") or "").lower()
    choices = []
    for kind in ("subtitles", "automatic_captions"):
        for code, formats in (info.get(kind) or {}).items():
            if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]+)*", code) or code == "all":
                continue
            if not any(f.get("ext") in {"json3", "vtt"} for f in formats or []):
                continue
            tag = code.lower().removesuffix("-orig")
            base = tag.split("-", 1)[0]
            rank = preferred.index(tag) if tag in preferred else len(preferred)
            if kind == "subtitles" and (base in {"zh", "en"} or tag == language):
                group = 0
            elif code.endswith("-orig") or tag == language:
                group = 1
            elif kind == "subtitles":
                group = 2
            elif base in {"zh", "en"}:
                group = 3
            else:
                continue
            choices.append((group, not code.endswith("-orig"), rank, kind, code))
    return min(choices)[-2:] if choices else None


def _fetch_transcript_sync(
    url: str,
    cookie_text: str | None = None,
    proxy_url: str | None = None,
) -> TranscriptResult | None:
    import yt_dlp

    link = _video_link(url)
    root = settings.tenant_audio_dir
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=".yt-sub-") as tmp, _youtube_cookie_opts(cookie_text) as auth:
        opts = {
            **_base_ytdlp_opts(proxy_url),
            **auth,
            "skip_download": True,
            "noplaylist": True,
            "ignore_no_formats_error": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitlesformat": "json3/vtt",
            "outtmpl": str(Path(tmp) / "sub.%(ext)s"),
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(link.canonical_url, download=False, process=False)
                _check_video(info, link)
                track = _subtitle_track(info)
                if track is None:
                    return None
                kind, code = track
                ydl.params["subtitleslangs"] = [code]
                ydl.params["writesubtitles"] = kind == "subtitles"
                ydl.params["writeautomaticsub"] = kind == "automatic_captions"
                ydl.process_ie_result(info, download=True)
        except YouTubeExtractError:
            raise
        except Exception as exc:
            raise YouTubeTranscriptError(_failure("字幕读取", exc)) from None

        for path in Path(tmp).iterdir():
            if path.suffix in {".json3", ".vtt"}:
                result = _parse_json3(path) if path.suffix == ".json3" else _parse_vtt(path)
                if result:
                    return result
        raise YouTubeTranscriptError("YouTube 字幕下载结果为空或无法解析")


def validate_youtube_audio(path: Path) -> None:
    if not path.is_file() or not path.stat().st_size:
        raise YouTubeExtractError("YouTube 音频下载未生成完整的 M4A 文件")
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
             "stream=codec_type:format=format_name,duration", "-of", "json", str(path)],
            check=True, capture_output=True, timeout=15,
        )
        data = json.loads(probe.stdout)
        if (
            "m4a" in data["format"]["format_name"].split(",")
            and float(data["format"]["duration"]) > 0
            and any(stream["codec_type"] == "audio" for stream in data["streams"])
        ):
            return
    except FileNotFoundError:
        raise YouTubeExtractError("无法校验 YouTube 音频，请安装 ffprobe") from None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        pass
    raise YouTubeExtractError("YouTube 音频校验失败，请检查文件格式、时长和音轨")


def _extract_audio_sync(
    url: str,
    cookie_text: str | None = None,
    proxy_url: str | None = None,
) -> ExtractorResult:
    import yt_dlp

    link = _video_link(url)
    root = settings.tenant_audio_dir
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=".yt-audio-") as tmp, _youtube_cookie_opts(cookie_text) as auth:
        opts = {
            **_base_ytdlp_opts(proxy_url),
            **auth,
            "format": "bestaudio[ext=m4a]/bestaudio/best[acodec!=none]",
            "outtmpl": str(Path(tmp) / "audio.%(ext)s"),
            "noplaylist": True,
            "skip_unavailable_fragments": False,
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}],
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                raw = ydl.extract_info(link.canonical_url, download=True)
        except Exception as exc:
            raise YouTubeExtractError(_failure("音频下载", exc)) from None
        _check_video(raw, link)
        video = _video_from_info(raw)
        downloaded = Path(tmp) / "audio.m4a"
        validate_youtube_audio(downloaded)
        audio_path = root / f"{video.id}.m4a"
        downloaded.replace(audio_path)
    return _extractor_result_from_video(video, audio_path=audio_path)


def _extractor_result_from_video(video: YouTubeVideoInfo, *, audio_path: Path) -> ExtractorResult:
    return ExtractorResult(
        video_id=video.id,
        creator_external_id=video.channel.channel_id,
        creator_handle=video.channel.handle,
        creator_name=video.channel.name,
        creator_region=None,
        creator_verified=False,
        creator_followers=video.channel.followers,
        creator_total_likes=0,
        title=video.title,
        duration_sec=video.duration_sec,
        likes=video.likes,
        plays=video.plays,
        comments=video.comments,
        shares=0,
        collects=0,
        published_at_iso=video.published_at.isoformat(),
        cover_url=video.cover_url,
        source_url=video.source_url,
        audio_path=audio_path,
        platform="youtube",
    )


def _video_from_info(info: dict[str, Any], *, channel: YouTubeChannelInfo | None = None) -> YouTubeVideoInfo:
    external_id = str(info.get("id") or info.get("display_id") or "").strip()
    if external_id.startswith("youtube:"):
        external_id = strip_youtube_video_pk(external_id)
    if not external_id:
        external_id = str(info.get("url") or "").rsplit("v=", 1)[-1][:32] or "unknown"
    channel_info = channel or _channel_from_info(info)
    return YouTubeVideoInfo(
        id=youtube_video_pk(external_id),
        external_id=external_id,
        title=str(info.get("title") or f"YouTube 视频 {external_id}"),
        duration_sec=int(info.get("duration") or 0),
        plays=int(info.get("view_count") or 0),
        likes=int(info.get("like_count") or 0),
        comments=int(info.get("comment_count") or 0),
        cover_url=info.get("thumbnail"),
        source_url=f"https://www.youtube.com/watch?v={external_id}",
        published_at=_coerce_published_at(info),
        channel=channel_info,
    )


def _looks_like_video_id(value: str) -> bool:
    if value.startswith("UC"):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{11}", value))


def _channel_tab_urls(url: str) -> list[str]:
    stripped = url.rstrip("/")
    if re.search(r"/(videos|streams|shorts)$", stripped):
        base = stripped.rsplit("/", 1)[0]
    else:
        base = stripped
    return [f"{base}/videos", f"{base}/shorts", f"{base}/streams"]


def _channel_videos_url(url: str) -> str:
    return _channel_tab_urls(url)[0]


def _scrape_channel_video_count(url: str) -> int:
    stripped = url.rstrip("/")
    base = stripped.rsplit("/", 1)[0] if re.search(r"/(videos|streams|shorts)$", stripped) else stripped
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    try:
        with httpx.Client(timeout=15, follow_redirects=True, headers=headers, trust_env=False) as client:
            html = client.get(base).text
    except Exception:
        return 0
    patterns = [
        r'"content":"([\d,.]+\s*万?)\s*个视频","styleRuns"',
        r'"content":"([\d,.]+\s*[KMB]?)\s+videos","styleRuns"',
        r"([\d,.]+\s*万?)\s*个视频",
        r"([\d,.]+\s*[KMB]?)\s+videos",
    ]
    for pattern in patterns:
        match = re.search(pattern, html, re.IGNORECASE)
        if match:
            return _parse_compact_count(match.group(1))
    return 0


def _parse_compact_count(raw: str) -> int:
    text = raw.strip().replace(",", "")
    multiplier = 1
    if text.endswith("万"):
        multiplier = 10_000
        text = text[:-1]
    elif text[-1:].upper() == "K":
        multiplier = 1_000
        text = text[:-1]
    elif text[-1:].upper() == "M":
        multiplier = 1_000_000
        text = text[:-1]
    elif text[-1:].upper() == "B":
        multiplier = 1_000_000_000
        text = text[:-1]
    try:
        return int(float(text) * multiplier)
    except ValueError:
        return 0


def _enrich_video_info(
    video: YouTubeVideoInfo,
    *,
    channel: YouTubeChannelInfo,
    cookie_text: str | None = None,
    proxy_url: str | None = None,
) -> YouTubeVideoInfo:
    try:
        enriched = _probe_video_sync(
            video.source_url,
            cookie_text=cookie_text,
            allow_oembed_fallback=False,
            proxy_url=proxy_url,
        )
    except Exception:
        scraped_published_at = _scrape_video_published_at(
            video.source_url,
            cookie_text=cookie_text,
            proxy_url=proxy_url,
        )
        if scraped_published_at is None:
            return video
        return replace(video, published_at=scraped_published_at, channel=channel)
    return merge_video_metadata(replace(video, channel=channel), enriched)


def merge_video_metadata(video: YouTubeVideoInfo, details: YouTubeVideoInfo) -> YouTubeVideoInfo:
    """Keep the feed identity and publication time when filling in missing details."""
    if video.id != details.id or (
        is_channel_id(details.channel.channel_id)
        and is_channel_id(video.channel.channel_id)
        and details.channel.channel_id != video.channel.channel_id
    ):
        return video
    published_at = video.published_at
    if published_at == UNKNOWN_YOUTUBE_PUBLISHED_AT:
        published_at = details.published_at
    return replace(
        video,
        title=details.title or video.title,
        duration_sec=details.duration_sec or video.duration_sec,
        plays=details.plays or video.plays,
        likes=details.likes or video.likes,
        comments=details.comments or video.comments,
        cover_url=details.cover_url or video.cover_url,
        source_url=details.source_url or video.source_url,
        published_at=published_at,
    )


def _scrape_video_published_at(
    url: str,
    cookie_text: str | None = None,
    proxy_url: str | None = None,
) -> datetime | None:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if cookie_text:
        headers["Cookie"] = cookie_text.strip()
    try:
        with httpx.Client(
            timeout=15,
            follow_redirects=True,
            headers=headers,
            trust_env=False,
            proxy=proxy_url,
        ) as client:
            html = client.get(url).text
    except Exception:
        return None
    return _parse_video_published_at_html(html)


def _parse_video_published_at_html(html: str) -> datetime | None:
    for pattern in [
        r'"publishDate":"([^"]+)"',
        r'"uploadDate":"([^"]+)"',
        r'<meta itemprop="datePublished" content="([^"]+)"',
    ]:
        match = re.search(pattern, html)
        if not match:
            continue
        try:
            return datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
        except ValueError:
            continue
    return None


def _channel_from_info(info: dict[str, Any]) -> YouTubeChannelInfo:
    # A video ID and an uploader handle are not channel IDs. Prefer explicit
    # provider IDs even when an earlier field contains only a handle.
    refs = [
        ref
        for key in ("channel_id", "channel_url", "uploader_id", "uploader_url", "id")
        if (ref := channel_reference(str(info.get(key) or "")))
    ]
    channel_id = next((ref.external_id for ref in refs if ref.external_id), None)
    handle_ref = next((ref.handle for ref in refs if ref.handle), None)
    name = str(info.get("channel") or info.get("uploader") or info.get("title") or "YouTube")
    handle = _derive_handle(
        str(info.get("uploader_url") or handle_ref or info.get("channel_url") or channel_id or ""),
        str(info.get("channel") or info.get("uploader") or name),
    )
    return YouTubeChannelInfo(
        channel_id=channel_id or handle_ref or "",
        handle=handle,
        name=name,
        bio=_clean_channel_description(info.get("description")),
        region=_clean_channel_region(info),
        avatar_url=_best_channel_avatar(info),
        followers=int(info.get("channel_follower_count") or 0),
        video_count=int(info.get("playlist_count") or info.get("n_entries") or 0),
    )


def _merge_channel_about(channel: YouTubeChannelInfo, about: dict[str, str | None]) -> YouTubeChannelInfo:
    if is_channel_id(channel.channel_id) and about.get("channel_id") not in (None, channel.channel_id):
        return channel
    handle = about.get("handle") or channel.handle
    return YouTubeChannelInfo(
        channel_id=about.get("channel_id") or channel.channel_id,
        handle=handle,
        name=channel.name,
        bio=about.get("bio") or channel.bio,
        region=about.get("region") or channel.region,
        avatar_url=channel.avatar_url,
        followers=channel.followers,
        video_count=channel.video_count,
    )


def _scrape_channel_about_metadata(
    url: str,
    cookie_text: str | None = None,
    proxy_url: str | None = None,
) -> dict[str, str | None]:
    about_url = _channel_about_url(url)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if cookie_text:
        headers["Cookie"] = cookie_text.strip()
    try:
        with httpx.Client(
            timeout=15,
            follow_redirects=True,
            headers=headers,
            trust_env=False,
            proxy=proxy_url,
        ) as client:
            html = client.get(about_url).text
    except Exception:
        return {}
    canonical_url = _parse_json_string_field(html, "canonicalChannelUrl")
    return {
        "bio": _parse_channel_about_description(html) or _parse_json_string_field(html, "description"),
        "region": _parse_json_string_field(html, "country"),
        "handle": _derive_handle(canonical_url, "") if canonical_url else None,
        "channel_id": _parse_json_string_field(html, "externalId"),
    }


def _channel_about_url(url: str) -> str:
    stripped = url.rstrip("/")
    base = stripped.rsplit("/", 1)[0] if re.search(r"/(videos|streams|shorts|about)$", stripped) else stripped
    return f"{base}/about"


def _parse_json_string_field(html: str, field: str) -> str | None:
    match = re.search(rf'"{re.escape(field)}":"((?:\\.|[^"])*)"', html)
    if not match:
        return None
    try:
        value = json.loads(f'"{match.group(1)}"')
    except json.JSONDecodeError:
        return None
    text = str(value or "").strip()
    return text or None


def _parse_channel_about_description(html: str) -> str | None:
    match = re.search(r'"description":"((?:\\.|[^"])*)","descriptionLabel"', html)
    if not match:
        return None
    try:
        value = json.loads(f'"{match.group(1)}"')
    except json.JSONDecodeError:
        return None
    text = str(value or "").strip()
    return text or None


def _clean_channel_description(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _clean_channel_region(info: dict[str, Any]) -> str | None:
    text = str(info.get("channel_location") or info.get("location") or "").strip()
    return text or None


def _best_channel_avatar(info: dict[str, Any]) -> str | None:
    candidates: list[dict[str, Any]] = []
    for item in info.get("thumbnails") or []:
        if isinstance(item, dict) and item.get("url"):
            candidates.append(item)
    if candidates:
        selected = max(candidates, key=lambda item: int(item.get("height") or item.get("width") or 0))
        return str(selected.get("url") or "") or None
    thumbnail = str(info.get("thumbnail") or "").strip()
    return thumbnail or None


def _derive_handle(url_or_id: str | None, name: str) -> str:
    raw = str(url_or_id or "")
    m = re.search(r"/(@[^/?#]+)", raw)
    if m:
        return m.group(1)
    if raw.startswith("@"):
        return raw
    if raw.startswith("UC"):
        return f"@{raw[:24]}"
    clean = re.sub(r"\s+", "", name.strip())[:24]
    return f"@{clean or 'youtube'}"


def _coerce_published_at(info: dict[str, Any]) -> datetime:
    ts = info.get("timestamp") or info.get("release_timestamp")
    if ts:
        try:
            return datetime.fromtimestamp(int(ts), tz=timezone.utc)
        except (TypeError, ValueError):
            pass
    upload_date = info.get("upload_date")
    if isinstance(upload_date, str) and len(upload_date) == 8:
        try:
            return datetime(int(upload_date[:4]), int(upload_date[4:6]), int(upload_date[6:8]), tzinfo=timezone.utc)
        except ValueError:
            pass
    return UNKNOWN_YOUTUBE_PUBLISHED_AT


def _parse_json3(path: Path) -> TranscriptResult | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        return None
    segments: list[tuple[int, str]] = []
    for event in data["events"]:
        if not isinstance(event, dict) or not isinstance(event.get("segs"), list):
            continue
        try:
            ts = max(0, int(event.get("tStartMs", 0)) // 1000)
        except (TypeError, ValueError, OverflowError):
            continue
        text = "".join(
            part["utf8"] for part in event["segs"]
            if isinstance(part, dict) and isinstance(part.get("utf8"), str)
        ).strip()
        if text:
            segments.append((ts, text))
    return TranscriptResult(segments=segments, source="youtube_subtitle") if segments else None


def _parse_vtt(path: Path) -> TranscriptResult | None:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return None
    if not lines or not lines[0].startswith("WEBVTT"):
        return None
    segments: list[tuple[int, str]] = []
    current_ts: int | None = None
    current_text: list[str] = []
    previous_line = ""
    for line in [*lines[1:], ""]:
        line = line.strip()
        if not line or "-->" in line:
            if current_ts is not None and current_text:
                # Rolling cues repeat the previous cue's last line before adding new text.
                if len(current_text) > 1 and current_text[0] == previous_line:
                    current_text.pop(0)
                segments.append((current_ts, " ".join(current_text)))
                previous_line = current_text[-1]
            current_text = []
            current_ts = None
            match = re.match(r"(?:(\d+):)?(\d{2}):(\d{2})[.,]\d+\s+-->\s+\d", line)
            if match:
                h, m, sec = match.groups(default="0")
                current_ts = int(h) * 3600 + int(m) * 60 + int(sec)
            continue
        if current_ts is not None:
            cleaned = html.unescape(re.sub(r"<[^>]+>", "", line)).strip()
            if cleaned:
                current_text.append(cleaned)
    return TranscriptResult(segments=segments, source="youtube_subtitle") if segments else None
