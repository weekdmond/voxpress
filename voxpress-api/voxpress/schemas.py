from __future__ import annotations

from datetime import datetime
from typing import Any, Generic, Literal, TypeVar
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from voxpress.config import settings as app_settings
from voxpress.douyin_access import DouyinIssue
from voxpress.prompts import (
    DEFAULT_BACKGROUND_NOTES_TEMPLATE,
    DEFAULT_ORGANIZER_TEMPLATE,
    DEFAULT_PROMPT_VERSION,
)
from voxpress.topic_taxonomy import DEFAULT_TOPIC_SYNONYMS, DEFAULT_TOPIC_TAXONOMY

# ─── Shared ─────────────────────────────────────────

T = TypeVar("T")

Platform = Literal["douyin", "youtube", "local"]


class Page(BaseModel, Generic[T]):
    items: list[T]
    cursor: str | None = None
    total: int | None = None


class ErrorEnvelope(BaseModel):
    error: dict[str, Any]


# ─── Creator ────────────────────────────────────────


def first_grapheme(s: str) -> str:
    if not s:
        return "?"
    s = s.lstrip("@")
    return s[0] if s else "?"


class CreatorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    platform: Platform
    external_id: str
    handle: str
    name: str
    initial: str = ""
    asr_terms: list[str] = Field(default_factory=list)
    bio: str | None = None
    region: str | None = None
    avatar_url: str | None = None
    verified: bool
    followers: int
    total_likes: int
    article_count: int = 0
    video_count: int
    recent_update_at: datetime | None = None
    processing_stopped_at: datetime | None = None
    processing_stop_reason: str | None = None
    is_stopped: bool = False
    imported_at: datetime
    imported_by_user_id: UUID | None = None
    import_request_id: UUID | None = None
    import_method: str = 'unknown'

    @classmethod
    def from_model(cls, c, article_count: int = 0) -> CreatorOut:
        processing_stopped_at = getattr(c, "processing_stopped_at", None)
        return cls(
            id=c.id,
            platform=c.platform,  # type: ignore[arg-type]
            external_id=c.external_id,
            handle=c.handle,
            name=c.name,
            initial=first_grapheme(c.name),
            bio=c.bio,
            asr_terms=c.asr_terms or [],
            region=c.region,
            avatar_url=c.avatar_url,
            verified=c.verified,
            followers=c.followers,
            total_likes=c.total_likes,
            article_count=article_count,
            video_count=c.video_count,
            recent_update_at=c.recent_update_at,
            processing_stopped_at=processing_stopped_at,
            processing_stop_reason=getattr(c, "processing_stop_reason", None),
            is_stopped=processing_stopped_at is not None,
            imported_at=c.imported_at,
            imported_by_user_id=getattr(c,'imported_by_user_id',None),
            import_request_id=getattr(c,'import_request_id',None),
            import_method=getattr(c,'import_method','unknown'),
        )


class ResolveCreatorIn(BaseModel):
    url: str = Field(min_length=1)


class CreatorTermsIn(BaseModel):
    asr_terms: list[str] = Field(max_length=40)

    @field_validator("asr_terms")
    @classmethod
    def validate_terms(cls, values: list[str]) -> list[str]:
        unique: dict[str, str] = {}
        for value in values:
            term = " ".join(value.split())
            if not term or len(term) > 60 or "\x00" in term:
                raise ValueError("请填写 1 到 60 个字符的术语")
            unique.setdefault(term.casefold(), term)
        if len("、".join(unique.values())) > 260:
            raise ValueError("术语合计最多 260 个字符，含分隔符")
        return list(unique.values())


class CreatorStopIn(BaseModel):
    reason: str | None = Field(default=None, max_length=240)


# ─── Video ──────────────────────────────────────────


class VideoOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    creator_id: int
    title: str
    duration_sec: int
    likes: int
    plays: int
    comments: int
    shares: int
    collects: int
    published_at: datetime | None
    updated_at: datetime
    cover_url: str | None
    source_url: str
    article_id: str | None = None
    media_url: str | None = None

    @classmethod
    def from_model(cls, v, *, article_id: str | None = None) -> VideoOut:
        media_url = f"/api/videos/{v.id}/media" if getattr(v, "media_object_key", None) else None
        return cls(
            id=v.id,
            creator_id=v.creator_id,
            title=v.title,
            duration_sec=v.duration_sec,
            likes=v.likes,
            plays=v.plays,
            comments=v.comments,
            shares=v.shares,
            collects=v.collects,
            published_at=v.published_at,
            updated_at=v.updated_at,
            cover_url=v.cover_url,
            source_url=v.source_url,
            article_id=article_id,
            media_url=media_url,
        )


class VideoSummaryOut(BaseModel):
    total: int
    organized: int
    pending: int


# ─── Article ────────────────────────────────────────


class ArticleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    video_id: str
    creator_id: int
    latest_task_id: UUID | None = None
    cover_url: str | None = None
    title: str
    summary: str
    content_md: str
    content_html: str
    word_count: int
    tags: list[str]
    topics: list[str] = Field(default_factory=list)
    entities: dict[str, list[str]] = Field(default_factory=dict)
    background_notes: dict[str, Any] | None = None
    likes_snapshot: int
    duration_sec: int = 0
    cost_cny: float = 0
    cost_pending: bool = False
    published_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ArticleFacetItemOut(BaseModel):
    value: str
    count: int


class ArticleFacetsOut(BaseModel):
    topics: list[ArticleFacetItemOut] = Field(default_factory=list)
    tags: list[ArticleFacetItemOut] = Field(default_factory=list)


class TranscriptWordOut(BaseModel):
    text: str
    start_ms: int
    end_ms: int
    punctuation: str = ""


class TranscriptSegmentOut(BaseModel):
    words: list[TranscriptWordOut] | None = None
    speaker_id: int | None = None
    ts_sec: int | None = None
    text: str
    number: int | None = None
    cue: str | None = None
    start_ms: int | None = None
    end_ms: int | None = None
    char_start: int | None = None
    char_end: int | None = None


class LocalSourceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    video_id: str
    filename: str
    kind: Literal["txt", "srt", "vtt"]
    sha256: str
    parser_version: int
    segment_count: int
    character_count: int
    imported_at: datetime
    initial_stage: Literal["correct", "organize"]
    authorization: str


class ArticleSource(BaseModel):
    local: LocalSourceOut | None = None
    platform: Platform
    source_url: str
    media_url: str | None = None
    duration_sec: int
    metrics: dict[str, int]
    topics: list[str]
    creator_snapshot: dict[str, Any]


class ArticleDetailOut(ArticleOut):
    source: ArticleSource
    segments: list[TranscriptSegmentOut]
    raw_text: str | None = None
    corrected_text: str | None = None
    correction_status: Literal["pending", "ok", "skipped", "failed"] | None = None
    corrections: list[dict[str, Any]] = Field(default_factory=list)
    whisper_model: str | None = None
    whisper_language: str | None = None
    corrector_model: str | None = None
    initial_prompt_used: str | None = None


class ArticlePatch(BaseModel):
    title: str | None = None
    tags: list[str] | None = None
    topics: list[str] | None = None
    entities: dict[str, list[str]] | None = None
    content_md: str | None = None


RebuildStage = Literal["download", "transcribe", "correct", "organize"]


class ArticleBatchIn(BaseModel):
    article_ids: list[UUID] = Field(min_length=1, max_length=200)
    from_stage: RebuildStage | None = None


class ArticleRebuildIn(BaseModel):
    from_stage: RebuildStage | None = None


class ArticleBatchOut(BaseModel):
    requested: int
    matched: int
    processed: int
    task_ids: list[UUID] = Field(default_factory=list)
    missing_ids: list[UUID] = Field(default_factory=list)


class ArticleShareIn(BaseModel):
    article_ids: list[UUID] = Field(min_length=1, max_length=1000)


class ArticleShareItemOut(BaseModel):
    id: UUID
    title: str
    creator_name: str


class ArticleClaudeShareOut(BaseModel):
    share_id: str
    file_name: str
    article_count: int
    download_url: str
    writeback_url: str
    local_file_path: str
    created_at: datetime
    articles: list[ArticleShareItemOut]
    missing_ids: list[UUID] = Field(default_factory=list)


class ArticleClaudeWritebackItemIn(BaseModel):
    id: UUID
    content_md: str = Field(min_length=1)
    title: str | None = None
    summary: str | None = None
    tags: list[str] | None = None


class ArticleClaudeWritebackIn(BaseModel):
    articles: list[ArticleClaudeWritebackItemIn] = Field(min_length=1, max_length=200)


class ArticleClaudeWritebackOut(BaseModel):
    share_id: str
    requested: int
    updated: int
    updated_ids: list[UUID] = Field(default_factory=list)
    missing_ids: list[UUID] = Field(default_factory=list)


# ─── Task ───────────────────────────────────────────

TaskStage = Literal["download", "transcribe", "correct", "organize", "save"]
TaskStatus = Literal["queued", "running", "done", "failed", "canceled"]
TaskTriggerKind = Literal["manual", "batch", "rerun", "auto"]
SystemJobStatus = Literal["running", "done", "failed", "skipped"]


class TaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    source_url: str
    title_guess: str
    creator_id: int | None = None
    creator_name: str | None = None
    creator_initial: str | None = None
    stage: TaskStage
    status: TaskStatus
    progress: int
    eta_sec: int | None = None
    detail: str | None = None
    article_id: UUID | None = None
    article_title: str | None = None
    duration_sec: int = 0
    cover_url: str | None = None
    error: str | None = None
    trigger_kind: TaskTriggerKind = "manual"
    rerun_of_task_id: UUID | None = None
    resume_from_stage: TaskStage | None = None
    primary_model: str | None = None
    elapsed_ms: int | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_cny: float = 0
    cost_pending: bool = False
    started_at: datetime
    updated_at: datetime
    finished_at: datetime | None = None


class TaskStageRunOut(BaseModel):
    attempt: int = 1
    stage: TaskStage
    status: Literal["queued", "running", "done", "failed", "canceled", "skipped"]
    provider: str | None = None
    model: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_cny: float = 0
    cost_pending: bool = False
    detail: str | None = None
    error: str | None = None


class TaskFacetItemOut(BaseModel):
    value: str
    count: int


class TaskSummaryOut(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    today_tasks: int
    today_success_rate: float
    today_cost_cny: float
    today_cost_pending: bool = False
    today_total_tokens: int
    avg_elapsed_ms: int
    status_counts: dict[str, int]
    model_facets: list[TaskFacetItemOut] = Field(default_factory=list)


class TaskDetailOut(TaskOut):
    stage_runs: list[TaskStageRunOut] = Field(default_factory=list)
    available_rerun_modes: dict[str, bool] = Field(default_factory=dict)


class TaskRerunIn(BaseModel):
    task_ids: list[UUID] = Field(min_length=1, max_length=200)
    mode: Literal["resume", "organize", "full"]


class TaskRerunOut(BaseModel):
    requested: int
    processed: int
    task_ids: list[UUID] = Field(default_factory=list)
    skipped_ids: list[UUID] = Field(default_factory=list)


class TaskCancelBatchIn(BaseModel):
    task_ids: list[UUID] = Field(min_length=1, max_length=200)


class TaskCancelBatchOut(BaseModel):
    requested: int
    processed: int
    skipped_ids: list[UUID] = Field(default_factory=list)


class TaskCreateIn(BaseModel):
    url: str = Field(min_length=1)


class SystemJobRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    job_key: str
    job_name: str
    trigger_kind: Literal["scheduled", "manual", "auto"] = "scheduled"
    status: SystemJobStatus
    scope: str | None = None
    detail: str | None = None
    error: str | None = None
    result: dict[str, Any] = Field(default_factory=dict)
    total_items: int = 0
    processed_items: int = 0
    failed_items: int = 0
    skipped_items: int = 0
    duration_ms: int | None = None
    started_at: datetime
    updated_at: datetime
    finished_at: datetime | None = None


class SystemJobSummaryOut(BaseModel):
    today_runs: int
    today_success_rate: float
    today_processed_items: int
    today_failed_items: int
    avg_duration_ms: int
    status_counts: dict[str, int]


class ResolveIn(BaseModel):
    url: str = Field(min_length=1)


class TaskBatchIn(BaseModel):
    video_ids: list[str] | None = None
    creator_id: int | None = None
    filter: dict[str, Any] | None = None


# ─── Settings ───────────────────────────────────────


class LlmSettings(BaseModel):
    backend: Literal["dashscope"] = "dashscope"
    model: str = Field(default_factory=lambda: app_settings.dashscope_default_llm_model)
    concurrency: int = Field(default=4, ge=1, le=20)


class WhisperSettings(BaseModel):
    model: str = Field(default_factory=lambda: app_settings.dashscope_default_asr_model)
    language: Literal["zh", "auto"] = "zh"
    enable_initial_prompt: bool = True
    diarization_enabled: bool = False


class CorrectorSettings(BaseModel):
    enabled: bool = True
    model: str = Field(default_factory=lambda: app_settings.dashscope_default_corrector_model)
    template: str = ""


class ArticleSettings(BaseModel):
    generate_background_notes: bool = True


class PromptSettings(BaseModel):
    version: str = DEFAULT_PROMPT_VERSION
    template: str = DEFAULT_ORGANIZER_TEMPLATE
    background_notes_template: str = DEFAULT_BACKGROUND_NOTES_TEMPLATE


class PromptSettingsPatch(BaseModel):
    version: str | None = None
    template: str | None = None
    background_notes_template: str | None = None


class TopicTaxonomyNode(BaseModel):
    topic: str
    subtopics: list[str] = Field(default_factory=list)


class TopicTaxonomySettings(BaseModel):
    version: str = "v1"
    taxonomy: list[TopicTaxonomyNode] = Field(
        default_factory=lambda: [TopicTaxonomyNode.model_validate(node) for node in DEFAULT_TOPIC_TAXONOMY]
    )
    synonyms: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_TOPIC_SYNONYMS))


class TopicTaxonomySettingsPatch(BaseModel):
    version: str | None = None
    taxonomy: list[TopicTaxonomyNode] | None = None
    synonyms: dict[str, str] | None = None


class CookieSettings(BaseModel):
    status: Literal["missing", "ok", "expired"] = "missing"
    last_tested_at: datetime | None = None
    source_name: str | None = None


class DouyinCookieSettings(CookieSettings):
    status: Literal["missing", "untested", "ok", "expired", "unverified"] = "missing"
    issue: DouyinIssue | None = None


class YouTubeCookieSettings(CookieSettings):
    status: Literal["missing", "untested", "unverified", "partial", "ok", "expired"] = "missing"
    detail: str | None = None


class YouTubeProxyPatch(BaseModel):
    url: str | None = None


class YouTubeProxySettings(BaseModel):
    url: str = ""

    @field_validator("url")
    @classmethod
    def endpoint_only(cls, value: str) -> str:
        if not value:
            return ""
        try:
            parts = urlsplit(value)
            if parts.scheme not in {"http", "https", "socks5", "socks5h"} or not parts.hostname:
                return ""
            host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
            port = f":{parts.port}" if parts.port is not None else ""
            return f"{parts.scheme}://{host}{port}"
        except ValueError:
            return ""


class DashScopeSettingsOut(BaseModel):
    configured: bool = False
    base_url: str = Field(default_factory=lambda: app_settings.dashscope_compatible_base_url)


class DashScopeSettingsPatch(BaseModel):
    api_key: str | None = None
    base_url: str | None = None


class StorageSettings(BaseModel):
    audio_retain_days: int = 7
    used_bytes: int = 0


class OssSettingsOut(BaseModel):
    configured: bool = False
    region: str | None = None
    endpoint: str | None = None
    bucket: str | None = None
    asr_bucket: str | None = None
    asr_region: str | None = None


class OssSettingsPatch(BaseModel):
    region: str | None = None
    endpoint: str | None = None
    bucket: str | None = None
    asr_bucket: str | None = Field(
        default=None, pattern=r"^(?:[a-z0-9][a-z0-9-]{1,61}[a-z0-9])?$"
    )
    access_key_id: str | None = None
    access_key_secret: str | None = None


class SettingsOut(BaseModel):
    llm: LlmSettings
    whisper: WhisperSettings
    corrector: CorrectorSettings
    article: ArticleSettings
    prompt: PromptSettings
    topic_taxonomy: TopicTaxonomySettings
    cookie: DouyinCookieSettings
    youtube_cookie: YouTubeCookieSettings
    youtube_proxy: YouTubeProxySettings
    dashscope: DashScopeSettingsOut
    oss: OssSettingsOut
    storage: StorageSettings


class SettingsPatch(BaseModel):
    llm: LlmSettings | None = None
    whisper: WhisperSettings | None = None
    corrector: CorrectorSettings | None = None
    article: ArticleSettings | None = None
    prompt: PromptSettingsPatch | None = None
    topic_taxonomy: TopicTaxonomySettingsPatch | None = None
    youtube_proxy: YouTubeProxyPatch | None = None
    dashscope: DashScopeSettingsPatch | None = None
    oss: OssSettingsPatch | None = None
    storage: StorageSettings | None = None


class HealthOut(BaseModel):
    ok: bool
    version: str
    ollama: bool
    whisper: bool
    db: bool
    deploy_commit: str | None = None
    deploy_branch: str | None = None
    deployed_at: datetime | None = None
