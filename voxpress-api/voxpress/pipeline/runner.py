from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from voxpress.config import AUDIO_31, settings as app_settings
from voxpress.db import session_scope
from voxpress.local_sources import is_local
from voxpress.markdown import md_to_html, strip_background_notes_md, word_count_cn
from voxpress.media_store import MediaStoreError, audio_object_key, media_store, video_object_key
from voxpress.models import Article, Creator, SettingEntry, Task, Transcript, TranscriptSegment, Video
from voxpress.pipeline.dashscope import DashScopeCorrector
from voxpress.pipeline.protocols import Extractor, ExtractorResult, LLMBackend, Transcriber, TranscriptResult
from voxpress.pipeline.stub import StubExtractor, StubLLM, StubTranscriber
from voxpress.pipeline.youtube_ytdlp import (
    UNKNOWN_YOUTUBE_PUBLISHED_AT,
    YouTubeExtractError,
    validate_youtube_audio,
)
from voxpress.runtime_settings import (
    load_prompt_runtime_settings,
    load_topic_taxonomy_runtime_settings,
)
from voxpress.task_metrics import merge_usage
from voxpress.task_store import LeaseLost, require_lease
from voxpress.tenancy import tenant_media_root
from voxpress.topic_taxonomy import clean_keyword_tags

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _normalize_runtime_settings(key: str, value: dict | None) -> dict:
    raw = dict(value or {})
    if key == "llm":
        model = str(raw.get("model") or "").strip()
        raw["backend"] = "dashscope"
        if not model:
            raw["model"] = app_settings.dashscope_default_llm_model
        else:
            raw["model"] = model
        return raw
    if key == "whisper":
        model = str(raw.get("model") or "").strip()
        if not model:
            raw["model"] = app_settings.dashscope_default_asr_model
        else:
            raw["model"] = model
        language = str(raw.get("language") or "zh")
        raw["language"] = language if language in {"zh", "auto"} else "zh"
        raw["enable_initial_prompt"] = bool(raw.get("enable_initial_prompt", True))
        return raw
    if key == "corrector":
        model = str(raw.get("model") or "").strip()
        if not model:
            raw["model"] = app_settings.dashscope_default_corrector_model
        else:
            raw["model"] = model
        return raw
    return raw


@dataclass(slots=True)
class VideoContext:
    task: Task
    video: Video
    creator: Creator


@dataclass(slots=True)
class TranscriptContext:
    video_id: str
    raw_text: str
    corrected_text: str | None
    segments: list[tuple[int, str]]
    corrections: list[dict[str, str]]
    correction_status: str
    initial_prompt_used: str | None


class TaskRunner:
    async def _extractor_backend(self) -> Extractor:
        if app_settings.pipeline == "stub":
            return StubExtractor()
        from voxpress.pipeline.douyin_video import DouyinWebExtractor

        cookie_row = await self._load_settings_entry("cookie")
        cookie_text = (cookie_row or {}).get("text") if cookie_row else None
        return DouyinWebExtractor(cookie_text=cookie_text)

    async def _extractor_for_task(self, task: Task) -> Extractor:
        if app_settings.pipeline == "stub":
            return StubExtractor()
        platform = await self._task_platform(task)
        if platform == "youtube":
            from voxpress.pipeline.youtube_ytdlp import YouTubeExtractor

            return YouTubeExtractor()
        from voxpress.pipeline.douyin_video import DouyinWebExtractor

        cookie_row = await self._load_settings_entry("cookie")
        cookie_text = (cookie_row or {}).get("text") if cookie_row else None
        owner = await self._douyin_owner(task) if app_settings.douyin_client == "browser" else None
        return DouyinWebExtractor(cookie_text=cookie_text, owner=owner)

    async def _douyin_owner(self, task: Task) -> str | None:
        # A pasted link can also be a known work. Trust only an exact match
        # against the current tenant's catalog and any IDs on the task.
        match = re.fullmatch(r"https://www\.douyin\.com/video/([0-9]{1,30})", task.source_url)
        if not match or (task.video_id and task.video_id != match[1]):
            return None
        query = (
            select(Creator.external_id)
            .join(Video, Video.creator_id == Creator.id)
            .where(
                Creator.platform == "douyin",
                Creator.processing_stopped_at.is_(None),
                Video.id == match[1],
                Video.source_url == task.source_url,
            )
        )
        if task.creator_id is not None:
            query = query.where(Creator.id == task.creator_id)
        async with session_scope() as s:
            return await s.scalar(query)

    async def _task_platform(self, task: Task) -> str:
        if task.creator_id:
            async with session_scope() as s:
                creator = await s.get(Creator, task.creator_id)
                if creator is not None:
                    return creator.platform
        if "youtu.be/" in task.source_url or "youtube.com/" in task.source_url:
            return "youtube"
        return "douyin"

    async def task_platform(self, task_id: UUID) -> str:
        async with session_scope() as s:
            task = await s.get(Task, task_id)
            if task is None:
                raise RuntimeError(f"task {task_id} missing")
        return await self._task_platform(task)

    async def _transcriber_backend(
        self, task_id: UUID, lease_owner: str, archive_key: str | None
    ) -> Transcriber:
        if app_settings.pipeline == "stub":
            return StubTranscriber()
        from voxpress.pipeline.dashscope import DashScopeFileTranscriber

        if not archive_key:
            raise MediaStoreError("转写音频未归档，未提交百炼")

        whisper = await self._load_settings_entry("whisper") or {}
        return DashScopeFileTranscriber(
            task_id=task_id,
            owner=lease_owner,
            archive_key=archive_key,
            model=whisper.get("model", app_settings.dashscope_default_asr_model),
            duration_sec=await self.task_duration_sec(task_id),
            diarization=whisper.get("diarization_enabled", False),
        )

    async def _llm_backend(self) -> LLMBackend:
        if app_settings.pipeline == "stub":
            return StubLLM()
        from voxpress.pipeline.dashscope import DashScopeLLM

        llm_row = await self._load_settings_entry("llm")
        llm_model = (llm_row or {}).get("model", app_settings.dashscope_default_llm_model)
        return DashScopeLLM(model=llm_model)

    async def _corrector_backend(self) -> DashScopeCorrector:
        llm_row = await self._load_settings_entry("llm")
        corrector_row = await self._load_settings_entry("corrector")
        model = str(
            (corrector_row or {}).get("model")
            or (llm_row or {}).get("model", app_settings.dashscope_default_corrector_model)
        )
        template = str((corrector_row or {}).get("template") or "")
        return DashScopeCorrector(model=model, template=template)

    async def current_whisper_label(self) -> str:
        whisper_row = await self._load_settings_entry("whisper")
        return f"DashScope {(whisper_row or {}).get('model', app_settings.dashscope_default_asr_model)}"

    async def current_whisper_model(self) -> str:
        whisper_row = await self._load_settings_entry("whisper")
        return str((whisper_row or {}).get("model", app_settings.dashscope_default_asr_model))

    async def current_whisper_language(self) -> str:
        whisper_row = await self._load_settings_entry("whisper")
        return str((whisper_row or {}).get("language", "zh"))

    async def enable_initial_prompt(self) -> bool:
        whisper_row = await self._load_settings_entry("whisper")
        return bool((whisper_row or {}).get("enable_initial_prompt", True))

    async def current_llm_label(self) -> str:
        llm_row = await self._load_settings_entry("llm")
        return f"DashScope {(llm_row or {}).get('model', app_settings.dashscope_default_llm_model)}"

    async def current_llm_model(self) -> str:
        llm_row = await self._load_settings_entry("llm")
        return str((llm_row or {}).get("model", app_settings.dashscope_default_llm_model))

    async def current_corrector_label(self) -> str:
        corrector_row = await self._load_settings_entry("corrector")
        llm_row = await self._load_settings_entry("llm")
        model = (corrector_row or {}).get("model") or (
            llm_row or {}
        ).get("model", app_settings.dashscope_default_corrector_model)
        return f"DashScope {model} · 纠错"

    async def current_corrector_model(self) -> str:
        corrector_row = await self._load_settings_entry("corrector")
        llm_row = await self._load_settings_entry("llm")
        return str(
            (corrector_row or {}).get("model")
            or (llm_row or {}).get("model", app_settings.dashscope_default_corrector_model)
        )

    async def auto_correct_enabled(self) -> bool:
        corrector_row = await self._load_settings_entry("corrector")
        return bool((corrector_row or {}).get("enabled", True))

    async def background_notes_enabled(self) -> bool:
        article_row = await self._load_settings_entry("article")
        return bool((article_row or {}).get("generate_background_notes", True))

    async def download_stage(self, task_id: UUID) -> ExtractorResult:
        async with session_scope() as s:
            task = await s.get(Task, task_id)
            if task is None:
                raise RuntimeError(f"task {task_id} missing")
            if is_local(task.video_id, task.source_url):
                raise RuntimeError("本地文本不支持平台下载")
            url = task.source_url

        meta = await self._restore_cached_extract(task_id)
        if meta is None:
            extractor = await self._extractor_for_task(task)
            meta = await extractor.extract(url)
            await self._archive_media(meta)

        return meta

    async def save_extraction(self, s: AsyncSession, task: Task, meta: ExtractorResult) -> None:
        meta = await self._pin_creator_context(s, task, meta)
        creator = await self._upsert_creator(s, meta)
        video = await self._upsert_video(s, meta, creator.id)
        task.creator_id = creator.id
        task.video_id = video.id
        task.title_guess = meta.title

    async def prepare_audio(self, task_id: UUID, lease_owner: str) -> Path:
        ctx = await self._load_video_context(task_id)
        local_audio = await asyncio.to_thread(self._find_local_audio, ctx.video.id)
        if local_audio is not None:
            return local_audio

        app_settings.tenant_audio_dir.mkdir(parents=True, exist_ok=True)
        audio_path = app_settings.tenant_audio_dir / f"{ctx.video.id}.m4a"
        if ctx.video.audio_object_key and await media_store.is_enabled():
            await media_store.download_file(ctx.video.audio_object_key, path=audio_path)
            return audio_path

        if ctx.video.media_object_key and await media_store.is_enabled():
            app_settings.tenant_video_dir.mkdir(parents=True, exist_ok=True)
            video_path = app_settings.tenant_video_dir / f"{ctx.video.id}.mp4"
            await media_store.download_file(ctx.video.media_object_key, path=video_path)
            from voxpress.pipeline.douyin_video import _extract_audio

            await _extract_audio(video_path, audio_path)
            with contextlib.suppress(OSError):
                video_path.unlink()
            return audio_path

        if ctx.creator.platform == "youtube":
            from voxpress.pipeline.youtube_ytdlp import extract_audio as extract_youtube_audio

            meta = await extract_youtube_audio(ctx.video.source_url)
            if meta.video_id != ctx.video.id:
                raise YouTubeExtractError("YouTube 音频与任务视频不匹配。")
        else:
            extractor = await self._extractor_for_task(ctx.task)
            meta = await extractor.extract(ctx.task.source_url)
        await self._archive_media(meta, keep_audio=True)
        async with session_scope() as s:
            task = await require_lease(s, task_id, lease_owner, "transcribe")
            await self.save_extraction(s, task, meta)
        return meta.audio_path

    async def transcribe_inline(self, task_id: UUID, lease_owner: str) -> TranscriptResult:
        ctx = await self._load_video_context(task_id)
        if is_local(ctx.task.video_id, ctx.task.source_url):
            raise RuntimeError("本地文本不支持音频转写")
        if ctx.task.asr_job:
            from voxpress.pipeline.dashscope import DashScopeFileTranscriber

            job = ctx.task.asr_job
            backend = DashScopeFileTranscriber(task_id=task_id, owner=lease_owner, model=job["model"])
            result = await backend.resume(job)
            if ctx.creator.platform == "youtube":
                result.source = "youtube_audio_fallback"
            return result
        fallback_reason = None
        if ctx.creator.platform == "youtube":
            from voxpress.pipeline.youtube_ytdlp import YouTubeTranscriptError, fetch_transcript

            try:
                transcript = await fetch_transcript(ctx.video.source_url)
            except YouTubeTranscriptError as exc:
                if not app_settings.youtube_audio_enabled:
                    raise
                logger.warning("youtube transcript fetch failed for %s; falling back to audio", ctx.video.id)
                fallback_reason = str(exc)
                transcript = None
            if transcript is not None:
                return transcript
            if not app_settings.youtube_audio_enabled:
                raise RuntimeError("YouTube 视频没有可用字幕；当前仅使用 YouTube 字幕转写，不会自动下载音频")
            fallback_reason = fallback_reason or "YouTube 未检测到可用字幕"
            await self._set_task_detail(task_id, lease_owner, f"{fallback_reason}，切换音频下载与 ASR 转写")

        try:
            audio_path = await self.prepare_audio(task_id, lease_owner)
        except YouTubeExtractError as exc:
            if fallback_reason:
                raise YouTubeExtractError(f"{fallback_reason}。{exc}") from None
            raise
        stored_audio_object_key = ctx.video.audio_object_key
        if not stored_audio_object_key:
            async with session_scope() as s:
                current_video = await s.get(Video, ctx.video.id)
                stored_audio_object_key = (
                    current_video.audio_object_key if current_video is not None else None
                )
        if not stored_audio_object_key and audio_path.exists():
            if not await media_store.is_enabled():
                raise MediaStoreError("OSS 未配置，无法保存转写音频")
            try:
                object_key = await media_store.upload_file(
                    audio_path,
                    object_key=audio_object_key(ctx.video.id, audio_path, platform=ctx.creator.platform),
                )
            except MediaStoreError as exc:
                logger.warning("archive audio before transcribe failed for %s: %s", ctx.video.id, exc)
                raise
            else:
                if object_key:
                    stored_audio_object_key = object_key
                    async with session_scope() as s:
                        await require_lease(s, task_id, lease_owner, "transcribe")
                        video = await s.get(Video, ctx.video.id)
                        if video is not None:
                            video.audio_object_key = object_key
        try:
            transcriber = await self._transcriber_backend(
                task_id, lease_owner, stored_audio_object_key
            )
            language = await self.current_whisper_language()
            initial_prompt = await self.build_initial_prompt(task_id)
            transcript = await transcriber.transcribe(
                audio_path,
                language=language,
                initial_prompt=initial_prompt,
            )
            if fallback_reason:
                transcript.source = "youtube_audio_fallback"
            return transcript
        finally:
            if await media_store.is_enabled() and audio_path.exists():
                with contextlib.suppress(OSError):
                    audio_path.unlink()

    async def _set_task_detail(self, task_id: UUID, lease_owner: str, detail: str) -> None:
        async with session_scope() as s:
            task = await require_lease(s, task_id, lease_owner, "transcribe")
            task.detail = detail

    async def build_initial_prompt(self, task_id: UUID) -> str | None:
        if not await self.enable_initial_prompt():
            return None
        ctx = await self._load_video_context(task_id)
        limit = 400 if await self.current_whisper_model() == AUDIO_31 else 200
        if limit == 200 and not ctx.creator.asr_terms:
            parts = [ctx.video.title.strip(), ctx.creator.name.strip()]
            return "。".join(part for part in parts if part)[:limit] or None
        terms = []
        for term in ctx.creator.asr_terms or []:
            if len("、".join([*terms, term])) > limit - 65:
                break
            terms.append(term)
        parts = [
            "、".join(terms),
            ctx.creator.name.strip()[:48],
            ctx.video.title.split("#", 1)[0].strip() or ctx.video.title.strip(),
        ]
        return "。".join(part for part in parts if part)[:limit] or None

    async def save_transcript_stage(
        self,
        s: AsyncSession,
        task: Task,
        transcript: TranscriptResult,
        *,
        initial_prompt_used: str | None,
        whisper_model: str,
        whisper_language: str,
        skip_correction: bool,
    ) -> None:
        row = await s.get(Transcript, task.video_id)
        if row is None:
            row = Transcript(video_id=task.video_id)
            s.add(row)
        row.raw_text = transcript.raw_text
        row.asr_timeline = transcript.timeline
        task.asr_job = None
        row.segments = [[ts, text] for ts, text in transcript.segments]
        row.initial_prompt_used = initial_prompt_used
        row.whisper_model = whisper_model
        row.whisper_language = whisper_language
        row.corrected_text = row.raw_text if skip_correction else None
        row.corrections = [] if skip_correction else None
        row.correction_status = "skipped" if skip_correction else "pending"
        row.corrector_model = None

    async def correct_stage(self, task_id: UUID) -> dict[str, Any]:
        ctx = await self._load_video_context(task_id)
        transcript = await self._load_transcript(ctx.video.id)
        if not transcript.raw_text:
            raise RuntimeError("逐字稿为空，无法纠错")
        if app_settings.pipeline == "stub":
            return {
                "corrected_text": transcript.raw_text, "corrections": [],
                "correction_status": "skipped", "corrector_model": "stub",
            }
        corrector = await self._corrector_backend()
        try:
            corrected = await corrector.correct(
                text=transcript.raw_text,
                title_hint=ctx.video.title,
                creator_hint=ctx.creator.name,
            )
        except LeaseLost:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("correct stage failed for %s: %s", ctx.video.id, exc)
            corrected = {
                "corrected_text": transcript.raw_text,
                "corrections": [],
                "correction_status": "skipped",
                "corrector_model": corrector.model,
            }
        return corrected

    async def save_correction(self, s: AsyncSession, task: Task, corrected: dict) -> None:
        row = await s.get(Transcript, task.video_id)
        if row is None:
            raise RuntimeError(f"transcript for video {task.video_id} missing")
        row.corrected_text = str(corrected.get("corrected_text") or row.raw_text)
        row.corrections = corrected.get("corrections") or []
        row.correction_status = str(corrected.get("correction_status") or "ok")
        row.corrector_model = str(corrected.get("corrector_model") or "")

    async def organize_stage(self, task_id: UUID) -> dict[str, Any]:
        llm = await self._llm_backend()
        prompt_settings = await load_prompt_runtime_settings()
        ctx = await self._load_video_context(task_id)
        transcript = await self._load_transcript(ctx.video.id)
        transcript_text = (transcript.corrected_text or transcript.raw_text).strip()
        if not transcript_text:
            raise RuntimeError("逐字稿为空，无法进入整理阶段")
        organized = await llm.organize(
            transcript=transcript_text,
            title_hint=ctx.video.title,
            creator_hint=ctx.creator.name,
            prompt_template=prompt_settings.organizer_template,
            duration_sec=ctx.video.duration_sec,
        )
        usage = organized.get("_usage")
        if await self.background_notes_enabled():
            try:
                background_notes = await llm.annotate_background(
                    transcript=transcript_text,
                    title_hint=ctx.video.title,
                    creator_hint=ctx.creator.name,
                    article_title=str(organized.get("title") or ctx.video.title),
                    article_summary=str(organized.get("summary") or ""),
                    prompt_template=prompt_settings.background_notes_template,
                )
                if isinstance(background_notes, dict) and background_notes.get("_usage") and usage:
                    usage = merge_usage(usage, background_notes.get("_usage"))
                elif isinstance(background_notes, dict) and background_notes.get("_usage"):
                    usage = background_notes.get("_usage")
                if isinstance(background_notes, dict):
                    background_notes.pop("_usage", None)
                    background_notes.pop("_primary_model", None)
                organized["background_notes"] = background_notes
            except LeaseLost:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("background notes generation failed for %s: %s", ctx.video.id, exc)
                organized["background_notes"] = None
        else:
            organized["background_notes"] = None
        taxonomy = await load_topic_taxonomy_runtime_settings()
        try:
            classification = await llm.classify_article(
                title=str(organized.get("title") or ctx.video.title),
                summary=str(organized.get("summary") or ""),
                content_md=str(organized.get("content_md") or ""),
                source_title=ctx.video.title,
                creator_hint=ctx.creator.name,
                taxonomy_paths=taxonomy.paths,
                synonyms=taxonomy.synonyms,
            )
            organized["topics"] = classification.get("topics") or []
            organized["tags"] = classification.get("tags") or []
            organized["entities"] = classification.get("entities") or {}
            if isinstance(classification, dict) and classification.get("_usage") and usage:
                usage = merge_usage(usage, classification.get("_usage"))
            elif isinstance(classification, dict) and classification.get("_usage"):
                usage = classification.get("_usage")
        except LeaseLost:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("article classification failed for %s: %s", ctx.video.id, exc)
            organized["topics"] = []
            organized["tags"] = clean_keyword_tags(organized.get("tags"))
            organized["entities"] = {}
        if isinstance(organized, dict):
            organized["_usage"] = usage
        return organized

    async def _archive_media(self, meta: ExtractorResult, *, keep_audio: bool = False) -> None:
        media_paths = [path for path in [meta.video_path, meta.audio_path] if path and path.exists()]
        if not media_paths:
            return
        if not await media_store.is_enabled():
            raise MediaStoreError("OSS 未配置，无法保存下载媒体")
        if meta.video_path and meta.video_path.exists():
            try:
                meta.media_object_key = await media_store.upload_file(
                    meta.video_path,
                    object_key=video_object_key(meta.video_id, meta.video_path, platform=meta.platform),
                )
                if meta.media_object_key and meta.video_path.exists():
                    meta.video_path.unlink()
            except MediaStoreError as e:
                logger.warning("archive video failed for %s: %s", meta.video_id, e)
                raise
            except OSError as e:
                logger.warning("cleanup local video failed for %s: %s", meta.video_id, e)
        if meta.audio_path and meta.audio_path.exists() and not meta.audio_object_key:
            try:
                meta.audio_object_key = await media_store.upload_file(
                    meta.audio_path,
                    object_key=audio_object_key(meta.video_id, meta.audio_path, platform=meta.platform),
                )
                if meta.audio_object_key and meta.audio_path.exists() and not keep_audio:
                    meta.audio_path.unlink()
            except MediaStoreError as e:
                logger.warning("archive audio failed for %s: %s", meta.video_id, e)
                raise
            except OSError as e:
                logger.warning("cleanup local audio failed for %s: %s", meta.video_id, e)

    async def _restore_cached_extract(self, task_id: UUID) -> ExtractorResult | None:
        async with session_scope() as s:
            task = await s.get(Task, task_id)
            if task is None:
                return None
            video = await self._find_existing_video(s, task)
            if video is None:
                return None
            creator = await s.get(Creator, video.creator_id)
            if creator is None:
                return None

        # The next stage gets its own directory. Only check availability here,
        # then download once when the transcriber actually needs audio.
        local_audio = await asyncio.to_thread(
            self._existing_audio, tenant_media_root(app_settings.audio_dir), video.id
        )
        if local_audio is not None:
            return self._meta_from_cached_video(video=video, creator=creator, audio_path=local_audio)
        if video.audio_object_key:
            try:
                if await media_store.has_object(video.audio_object_key):
                    return self._meta_from_cached_video(
                        video=video, creator=creator,
                        audio_path=app_settings.tenant_audio_dir / f"{video.id}.m4a",
                    )
            except MediaStoreError as e:
                logger.warning("check archived audio failed for %s: %s", video.id, e)
        return None

    async def _find_existing_video(self, s: AsyncSession, task: Task) -> Video | None:
        if task.video_id:
            video = await s.get(Video, task.video_id)
            if video is not None:
                return video
        return await s.scalar(
            select(Video).where(Video.source_url == task.source_url).order_by(Video.updated_at.desc()).limit(1)
        )

    @staticmethod
    def _existing_audio(root: Path, video_id: str) -> Path | None:
        if video_id.startswith("youtube:"):
            # Older downloads could leave .part files or promote a non-audio file.
            candidate = root / f"{video_id}.m4a"
            try:
                validate_youtube_audio(candidate)
            except (YouTubeExtractError, OSError):
                return None
            return candidate
        for candidate in sorted(root.glob(f"{video_id}.*")):
            if candidate.is_file():
                return candidate
        return None

    def _find_local_audio(self, video_id: str) -> Path | None:
        target = app_settings.tenant_audio_dir
        target.mkdir(parents=True, exist_ok=True)
        root = tenant_media_root(app_settings.audio_dir)
        candidate = self._existing_audio(root, video_id)
        if candidate is None or root == target:
            return candidate
        # Keep the existing tenant cache read-only. Only clean up the attempt's copy.
        return shutil.copyfile(candidate, target / candidate.name)

    def _meta_from_cached_video(
        self,
        *,
        video: Video,
        creator: Creator,
        audio_path: Path,
    ) -> ExtractorResult:
        return ExtractorResult(
            video_id=video.id,
            creator_external_id=creator.external_id,
            creator_handle=creator.handle,
            creator_name=creator.name,
            creator_region=creator.region,
            creator_verified=creator.verified,
            creator_followers=creator.followers,
            creator_total_likes=creator.total_likes,
            title=video.title,
            duration_sec=video.duration_sec,
            likes=video.likes,
            plays=video.plays,
            comments=video.comments,
            shares=video.shares,
            collects=video.collects,
            published_at_iso=video.published_at.isoformat(),
            cover_url=video.cover_url,
            source_url=video.source_url,
            audio_path=audio_path,
            video_path=None,
            media_object_key=video.media_object_key,
            audio_object_key=video.audio_object_key,
            platform=creator.platform,
        )

    async def _load_video_context(self, task_id: UUID) -> VideoContext:
        async with session_scope() as s:
            task = await s.get(Task, task_id)
            if task is None:
                raise RuntimeError(f"task {task_id} missing")
            if not task.video_id or not task.creator_id:
                raise RuntimeError(f"task {task_id} missing resolved video/creator")
            video = await s.get(Video, task.video_id)
            creator = await s.get(Creator, task.creator_id)
            if video is None:
                raise RuntimeError(f"video {task.video_id} missing")
            if creator is None:
                raise RuntimeError(f"creator {task.creator_id} missing")
            return VideoContext(task=task, video=video, creator=creator)

    async def task_duration_sec(self, task_id: UUID) -> int:
        ctx = await self._load_video_context(task_id)
        return int(ctx.video.duration_sec or 0)

    @staticmethod
    def _segments(row: Transcript) -> list[tuple[int, str]]:
        segments: list[tuple[int, str]] = []
        for item in list(row.segments or []):
            if isinstance(item, (list, tuple)) and len(item) == 2:
                segments.append((int(item[0]), str(item[1])))
        return segments

    async def _load_transcript(self, video_id: str) -> TranscriptContext:
        async with session_scope() as s:
            row = await s.get(Transcript, video_id)
        if row is None:
            raise RuntimeError(f"transcript for video {video_id} missing")
        return TranscriptContext(
            video_id=row.video_id,
            raw_text=row.raw_text,
            corrected_text=row.corrected_text,
            segments=self._segments(row),
            corrections=[
                {
                    "from": str(change.get("from") or ""),
                    "to": str(change.get("to") or ""),
                    "reason": str(change.get("reason") or ""),
                }
                for change in list(row.corrections or [])
                if isinstance(change, dict)
            ],
            correction_status=row.correction_status,
            initial_prompt_used=row.initial_prompt_used,
        )

    async def _pin_creator_context(
        self,
        s: AsyncSession,
        task: Task,
        meta: ExtractorResult,
    ) -> ExtractorResult:
        if task.creator_id is None:
            return meta
        creator = await s.get(Creator, task.creator_id)
        if creator is None:
            return meta
        existing_video = await self._find_existing_video(s, task)
        if existing_video is None or existing_video.creator_id != creator.id:
            return meta

        meta.creator_external_id = creator.external_id
        meta.creator_handle = creator.handle
        meta.creator_name = creator.name
        meta.creator_region = creator.region
        meta.creator_verified = creator.verified
        meta.creator_followers = creator.followers
        meta.creator_total_likes = creator.total_likes
        return meta

    async def _upsert_creator(self, s: AsyncSession, meta: ExtractorResult) -> Creator:
        existing = await s.scalar(
            select(Creator).where(
                Creator.platform == meta.platform, Creator.external_id == meta.creator_external_id
            )
        )
        if existing:
            existing.name = meta.creator_name
            existing.handle = meta.creator_handle
            existing.region = meta.creator_region
            existing.verified = meta.creator_verified
            existing.followers = max(existing.followers or 0, meta.creator_followers or 0)
            existing.total_likes = max(existing.total_likes or 0, meta.creator_total_likes or 0)
            existing.recent_update_at = _now()
            await s.flush()
            return existing
        c = Creator(
            import_method="video",
            platform=meta.platform,
            external_id=meta.creator_external_id,
            handle=meta.creator_handle,
            name=meta.creator_name,
            region=meta.creator_region,
            verified=meta.creator_verified,
            followers=meta.creator_followers,
            total_likes=meta.creator_total_likes,
            video_count=0,
            recent_update_at=_now(),
        )
        s.add(c)
        await s.flush()
        return c

    async def _upsert_video(self, s: AsyncSession, meta: ExtractorResult, creator_id: int) -> Video:
        now = _now()
        published_at = _parse_iso(meta.published_at_iso)
        existing = await s.get(Video, meta.video_id)
        if existing:
            existing.creator_id = creator_id
            existing.title = meta.title
            # Partial YouTube results (including oEmbed) omit counts and publish time.
            youtube = meta.platform == "youtube"
            existing.duration_sec = meta.duration_sec or (existing.duration_sec if youtube else 0)
            existing.likes = meta.likes or (existing.likes if youtube else 0)
            existing.plays = meta.plays or (existing.plays if youtube else 0)
            existing.comments = meta.comments or (existing.comments if youtube else 0)
            existing.shares = meta.shares
            existing.collects = meta.collects
            if meta.cover_url or not youtube:
                existing.cover_url = meta.cover_url
            if not youtube or published_at != UNKNOWN_YOUTUBE_PUBLISHED_AT:
                existing.published_at = published_at
            existing.source_url = meta.source_url
            existing.updated_at = now
            if meta.media_object_key:
                existing.media_object_key = meta.media_object_key
            if meta.audio_object_key:
                existing.audio_object_key = meta.audio_object_key
            await s.flush()
            return existing
        v = Video(
            id=meta.video_id,
            creator_id=creator_id,
            title=meta.title,
            duration_sec=meta.duration_sec,
            likes=meta.likes,
            plays=meta.plays,
            comments=meta.comments,
            shares=meta.shares,
            collects=meta.collects,
            published_at=published_at,
            cover_url=meta.cover_url,
            media_object_key=meta.media_object_key,
            audio_object_key=meta.audio_object_key,
            source_url=meta.source_url,
            updated_at=now,
        )
        s.add(v)
        await s.flush()
        return v

    async def save_stage(self, s: AsyncSession, task: Task, *, organized: dict[str, Any]) -> UUID:
        video = await s.get(Video, task.video_id)
        transcript = await s.get(Transcript, task.video_id)
        if video is None or transcript is None:
            raise RuntimeError("保存文章时缺少视频或逐字稿")
        background_notes = organized.get("background_notes")
        final_md = strip_background_notes_md(str(organized["content_md"]))
        final_html = md_to_html(final_md)
        final_word_count = word_count_cn(final_md)
        article = await s.scalar(select(Article).where(Article.video_id == video.id))
        if article is None:
            article = Article(video_id=video.id, creator_id=video.creator_id)
            s.add(article)
        else:
            await s.execute(
                delete(TranscriptSegment).where(TranscriptSegment.article_id == article.id)
            )

        article.creator_id = video.creator_id
        article.title = organized["title"]
        article.summary = organized["summary"]
        article.content_md = final_md
        article.content_html = final_html
        article.word_count = final_word_count
        article.tags = organized["tags"]
        article.topics = list(organized.get("topics") or [])
        article.entities = dict(organized.get("entities") or {})
        article.background_notes = background_notes
        article.likes_snapshot = video.likes
        article.published_at = video.published_at
        await s.flush()

        for i, (ts, text) in enumerate(self._segments(transcript)):
            s.add(TranscriptSegment(article_id=article.id, idx=i, ts_sec=ts, text=text))
        return article.id

    async def _load_settings_entry(self, key: str) -> dict | None:
        async with session_scope() as s:
            row = await s.get(SettingEntry, key)
            return _normalize_runtime_settings(key, row.value if row else None)


runner = TaskRunner()
