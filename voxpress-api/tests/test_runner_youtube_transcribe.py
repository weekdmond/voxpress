from datetime import datetime, timezone
import importlib
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from voxpress.models import Creator, Task, Video
from voxpress.pipeline.protocols import TranscriptResult
from voxpress.pipeline.runner import TaskRunner, VideoContext
from voxpress.pipeline.youtube_ytdlp import YouTubeExtractError, YouTubeTranscriptError

runner_module = importlib.import_module("voxpress.pipeline.runner")


def _youtube_context(source_url: str) -> VideoContext:
    creator = Creator(
        id=1,
        platform="youtube",
        external_id="UC9cfcOuTT9rYkyUimMjLxuw",
        handle="@Money_or_Life",
        name="Money or Life 美股频道",
        followers=76800,
    )
    video = Video(
        id="youtube:KJ-efTR7WxM",
        creator_id=1,
        title="Test video",
        duration_sec=123,
        published_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
        source_url=source_url,
    )
    task = Task(id=uuid4(), source_url=source_url, creator_id=1, video_id=video.id)
    return VideoContext(task=task, video=video, creator=creator)


async def test_youtube_transcribe_prefers_subtitles_without_preparing_audio(monkeypatch) -> None:
    runner = TaskRunner()
    source_url = "https://www.youtube.com/watch?v=KJ-efTR7WxM"
    transcript = TranscriptResult(segments=[(0, "字幕优先")])

    async def fake_load_video_context(_task_id):
        return _youtube_context(source_url)

    async def fake_fetch_transcript(url: str):
        assert url == source_url
        return transcript

    async def fail_prepare_audio(_task_id, _owner):
        raise AssertionError("prepare_audio should not run when YouTube subtitles are available")

    monkeypatch.setattr(runner, "_load_video_context", fake_load_video_context)
    monkeypatch.setattr("voxpress.pipeline.youtube_ytdlp.fetch_transcript", fake_fetch_transcript)
    monkeypatch.setattr(runner, "prepare_audio", fail_prepare_audio)

    assert await runner.transcribe_inline(uuid4(), "test-owner") is transcript


@pytest.mark.parametrize("limited", [False, True])
async def test_youtube_transcribe_falls_back_to_audio(monkeypatch, tmp_path, limited) -> None:
    runner = TaskRunner()
    source_url = "https://www.youtube.com/watch?v=KJ-efTR7WxM"
    calls: list[str] = []

    async def fake_load_video_context(_task_id):
        ctx = _youtube_context(source_url)
        ctx.video.audio_object_key = "existing-audio"
        return ctx

    async def fake_fetch_transcript(_url: str):
        if limited:
            raise YouTubeTranscriptError("YouTube 字幕读取失败，请求被限流（HTTP 429）")
        return None

    async def fake_prepare_audio(_task_id, _owner):
        calls.append("prepare_audio")
        return tmp_path / "youtube.m4a"

    async def fake_set_task_detail(_task_id, _owner, detail: str):
        calls.append(detail)

    class FakeTranscriber:
        async def transcribe(self, _audio_path, *, language: str = "zh", initial_prompt: str | None = None):
            calls.append(f"transcribe:{language}:{initial_prompt}")
            return TranscriptResult(segments=[(0, "音频兜底")])

    async def fake_transcriber_backend(_task_id, _owner, archive_key):
        assert archive_key == "existing-audio"
        return FakeTranscriber()

    async def fake_current_whisper_language():
        return "zh"

    async def fake_build_initial_prompt(_task_id):
        return None

    async def fake_media_store_disabled():
        return False

    monkeypatch.setattr(runner, "_load_video_context", fake_load_video_context)
    monkeypatch.setattr("voxpress.pipeline.youtube_ytdlp.fetch_transcript", fake_fetch_transcript)
    monkeypatch.setattr(runner, "prepare_audio", fake_prepare_audio)
    monkeypatch.setattr(runner, "_set_task_detail", fake_set_task_detail)
    monkeypatch.setattr(runner, "_transcriber_backend", fake_transcriber_backend)
    monkeypatch.setattr(runner, "current_whisper_language", fake_current_whisper_language)
    monkeypatch.setattr(runner, "build_initial_prompt", fake_build_initial_prompt)
    monkeypatch.setattr(runner_module.media_store, "is_enabled", fake_media_store_disabled)

    transcript = await runner.transcribe_inline(uuid4(), "test-owner")

    assert transcript.raw_text == "音频兜底"
    assert transcript.source == "youtube_audio_fallback"
    reason = "YouTube 字幕读取失败，请求被限流（HTTP 429）" if limited else "YouTube 未检测到可用字幕"
    assert calls == [
        f"{reason}，切换音频下载与 ASR 转写",
        "prepare_audio",
        "transcribe:zh:None",
    ]


async def test_youtube_audio_failure_preserves_subtitle_error(monkeypatch) -> None:
    runner = TaskRunner()
    ctx = _youtube_context("https://www.youtube.com/watch?v=KJ-efTR7WxM")
    monkeypatch.setattr(runner, "_load_video_context", AsyncMock(return_value=ctx))
    monkeypatch.setattr(runner, "_set_task_detail", AsyncMock())
    monkeypatch.setattr(runner_module.app_settings, "youtube_audio_enabled", True)
    monkeypatch.setattr(
        "voxpress.pipeline.youtube_ytdlp.fetch_transcript",
        AsyncMock(side_effect=YouTubeTranscriptError("字幕限流 HTTP 429")),
    )
    monkeypatch.setattr(runner, "prepare_audio", AsyncMock(side_effect=YouTubeExtractError("音频不可用")))
    with pytest.raises(YouTubeExtractError, match="字幕限流 HTTP 429。音频不可用"):
        await runner.transcribe_inline(uuid4(), "test-owner")


async def test_youtube_audio_fallback_archives_audio_without_shadowing_key_builder(
    monkeypatch,
    tmp_path,
) -> None:
    runner = TaskRunner()
    source_url = "https://www.youtube.com/watch?v=KJ-efTR7WxM"
    calls: list[str] = []

    async def fake_load_video_context(_task_id):
        return _youtube_context(source_url)

    async def fake_fetch_transcript(_url: str):
        return None

    async def fake_prepare_audio(_task_id, _owner):
        path = tmp_path / "youtube.m4a"
        path.write_bytes(b"audio")
        return path

    async def fake_set_task_detail(_task_id, _owner, detail: str):
        calls.append(detail)

    class FakeSession:
        async def get(self, *_args):
            return None

    class FakeSessionScope:
        async def __aenter__(self):
            return FakeSession()

        async def __aexit__(self, *_args):
            return None

    class FakeMediaStore:
        async def is_enabled(self) -> bool:
            return True

        async def upload_file(self, _path, *, object_key: str) -> str:
            calls.append(f"upload:{object_key}")
            return object_key

    class FakeTranscriber:
        async def transcribe(self, _audio_path, *, language: str = "zh", initial_prompt: str | None = None):
            return TranscriptResult(segments=[(0, "音频兜底")])

    async def fake_transcriber_backend(_task_id, _owner, archive_key):
        assert archive_key == "youtube/audio/youtube:KJ-efTR7WxM.m4a"
        return FakeTranscriber()

    async def fake_current_whisper_language():
        return "zh"

    async def fake_build_initial_prompt(_task_id):
        return None

    monkeypatch.setattr(runner, "_load_video_context", fake_load_video_context)
    monkeypatch.setattr("voxpress.pipeline.youtube_ytdlp.fetch_transcript", fake_fetch_transcript)
    monkeypatch.setattr(runner, "prepare_audio", fake_prepare_audio)
    monkeypatch.setattr(runner, "_set_task_detail", fake_set_task_detail)
    monkeypatch.setattr(runner, "_transcriber_backend", fake_transcriber_backend)
    monkeypatch.setattr(runner, "current_whisper_language", fake_current_whisper_language)
    monkeypatch.setattr(runner, "build_initial_prompt", fake_build_initial_prompt)
    monkeypatch.setattr(runner_module, "media_store", FakeMediaStore())
    async def fake_require_lease(_session, _task_id, owner, stage):
        assert owner == "test-owner" and stage == "transcribe"

    monkeypatch.setattr(runner_module, "require_lease", fake_require_lease)
    monkeypatch.setattr(runner_module, "session_scope", lambda: FakeSessionScope())

    transcript = await runner.transcribe_inline(uuid4(), "test-owner")

    assert transcript.raw_text == "音频兜底"
    assert calls == [
        "YouTube 未检测到可用字幕，切换音频下载与 ASR 转写",
        "upload:youtube/audio/youtube:KJ-efTR7WxM.m4a",
    ]


async def test_youtube_transcribe_surfaces_subtitle_fetch_error_when_audio_disabled(monkeypatch) -> None:
    runner = TaskRunner()
    source_url = "https://www.youtube.com/watch?v=KJ-efTR7WxM"

    async def fake_load_video_context(_task_id):
        return _youtube_context(source_url)

    async def fake_fetch_transcript(_url: str):
        raise YouTubeTranscriptError("YouTube 字幕读取失败: Requested format is not available")

    async def fail_prepare_audio(_task_id, _owner):
        raise AssertionError("prepare_audio should not run when subtitle fetch fails by default")

    monkeypatch.setattr(runner, "_load_video_context", fake_load_video_context)
    monkeypatch.setattr("voxpress.pipeline.youtube_ytdlp.fetch_transcript", fake_fetch_transcript)
    monkeypatch.setattr(runner, "prepare_audio", fail_prepare_audio)
    monkeypatch.setattr(runner_module.app_settings, "youtube_audio_enabled", False)

    with pytest.raises(YouTubeTranscriptError, match="字幕读取失败"):
        await runner.transcribe_inline(uuid4(), "test-owner")
