from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, File, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from voxpress.config import AUDIO_31, settings as config
from voxpress.db import get_session
from voxpress.douyin_access import DouyinIssue, ScrapeError
from voxpress.errors import ApiError, CookieInvalid, CookieMissing, InvalidCookieFile
from voxpress.creator_sync import fetch_creator_page
from voxpress.models import Creator, SettingEntry, Video
from voxpress.pipeline.douyin_video import probe_creator_access, probe_video_access
from voxpress.pipeline.douyin_web import browser_cookies
from voxpress.pipeline.youtube_ytdlp import (
    looks_like_youtube_auth_error as _looks_like_youtube_auth_error,
    probe_video_metadata_for_cookie_test,
    probe_video_transcript_for_cookie_test,
)
from voxpress.prompts import DEFAULT_CORRECTOR_TEMPLATE
from voxpress.runtime_settings import (
    asr_oss_region,
    build_dashscope_runtime_settings,
    build_oss_runtime_settings,
    build_prompt_runtime_settings,
    build_topic_taxonomy_runtime_settings,
)
from voxpress.schemas import (
    ArticleSettings,
    CorrectorSettings,
    DashScopeSettingsOut,
    DouyinCookieSettings,
    LlmSettings,
    OssSettingsOut,
    PromptSettings,
    SettingsOut,
    SettingsPatch,
    StorageSettings,
    TopicTaxonomySettings,
    WhisperSettings,
    YouTubeCookieSettings,
    YouTubeProxySettings,
)

router = APIRouter(prefix="/api", tags=["settings"])
_COOKIE_TEST_FALLBACK_SEC_UID = "MS4wLjABAAAAT4iFvoTOtlJCDuUMyovtft5NLQOnQZ-HECl7EGe-rT0"
_YOUTUBE_COOKIE_TEST_FALLBACK_VIDEO = "https://www.youtube.com/watch?v=KJ-efTR7WxM"
_RECOMMENDED_LLM_MODELS = (
    "qwen3.6-plus",
    "qwen3.6-plus-2026-04-02",
    "qwen-plus",
    "qwen-plus-latest",
    "qwen-turbo",
    "qwen-flash",
    "qwen-max",
    "qwen-max-latest",
)
_RECOMMENDED_CORRECTOR_MODELS = (
    "qwen-turbo-latest",
    "qwen-turbo",
    "qwen-flash",
    "qwen3.6-plus",
    "qwen3.6-plus-2026-04-02",
    "qwen-plus",
)
_RECOMMENDED_ASR_MODELS = (
    AUDIO_31,
    "qwen3-asr-flash-filetrans",
)


_DEFAULTS: SettingsOut = SettingsOut(
    llm=LlmSettings(),
    whisper=WhisperSettings(),
    corrector=CorrectorSettings(template=DEFAULT_CORRECTOR_TEMPLATE),
    article=ArticleSettings(),
    prompt=PromptSettings(),
    topic_taxonomy=TopicTaxonomySettings(),
    cookie=DouyinCookieSettings(),
    youtube_cookie=YouTubeCookieSettings(),
    youtube_proxy=YouTubeProxySettings(),
    dashscope=DashScopeSettingsOut(),
    oss=OssSettingsOut(),
    storage=StorageSettings(),
)


async def _load(s: AsyncSession) -> SettingsOut:
    rows = (await s.scalars(select(SettingEntry))).all()
    data: dict = _DEFAULTS.model_dump()
    for row in rows:
        if row.key in data:
            data[row.key] = {**data[row.key], **dict(row.value)}
    return SettingsOut.model_validate(_normalize_settings_dict(data))


async def _save(s: AsyncSession, key: str, value: dict) -> None:
    value = _prepare_settings_value_for_storage(key, value)
    row = await s.get(SettingEntry, key)
    if row:
        row.value = value
    else:
        s.add(SettingEntry(key=key, value=value))


@router.get("/settings", response_model=SettingsOut)
async def get_settings(s: AsyncSession = Depends(get_session)) -> SettingsOut:
    return await _load(s)


@router.patch("/settings", response_model=SettingsOut)
async def patch_settings(
    payload: SettingsPatch, s: AsyncSession = Depends(get_session)
) -> SettingsOut:
    current = await _load(s)
    merged = current.model_dump(mode="json")  # datetimes -> ISO strings for JSONB
    updates = payload.model_dump(exclude_none=True, exclude_unset=True, mode="json")
    # A settings snapshot contains only the public endpoint. Posting it back must
    # never replace the working proxy configuration with a credential-free URL.
    if "youtube_proxy" in updates:
        url = updates["youtube_proxy"].get("url")
        if url is None or (url.strip() and url.strip() == current.youtube_proxy.url):
            del updates["youtube_proxy"]
    for key, value in updates.items():
        merged[key] = {**merged[key], **value}
    merged = _normalize_settings_dict(merged)
    oss = merged["oss"]
    if merged["whisper"]["diarization_enabled"] and not oss["asr_bucket"]:
        raise ApiError("请先配置转写临时桶，清空前请先关闭说话人分离", status_code=400)
    if oss["asr_bucket"] and (
        {"bucket", "asr_bucket"}.intersection(updates.get("oss", {}))
        or "base_url" in updates.get("dashscope", {})
    ):
        if not oss["asr_region"]:
            raise ApiError("转写临时桶仅支持百炼北京或新加坡 HTTPS 地址", status_code=400)
        if oss["asr_bucket"] == oss["bucket"]:
            raise ApiError("转写临时桶需要与归档桶分开", status_code=400)
    for k in updates:
        v = dict(merged[k])
        # Preserve secret fields that SettingsOut intentionally omits.
        existing = await s.get(SettingEntry, k)
        if existing:
            preserved = {pk: pv for pk, pv in existing.value.items() if pk not in v}
            v = {**v, **preserved}
        merged[k] = v
        await _save(s, k, v)
    await s.commit()
    return await _load(s)


@router.post("/cookie")
async def post_cookie(
    file: UploadFile = File(...), s: AsyncSession = Depends(get_session)
) -> dict:
    filename = (file.filename or "").strip()
    if not filename:
        raise InvalidCookieFile("请选择要导入的 cookies.txt 文件")
    if not filename.lower().endswith(".txt"):
        raise InvalidCookieFile("仅支持导入 cookies.txt / .txt 文件")

    text = _sanitize_cookie_payload(
        _decode_cookie_file(await file.read()),
        domains=("douyin.com",),
        missing_message="上传的 cookies.txt 里没有检测到 douyin.com 的 Cookie。",
    ).strip()
    if not text:
        raise InvalidCookieFile("cookies.txt 文件为空")
    if not _looks_like_cookie_payload(text):
        raise InvalidCookieFile("请上传浏览器导出的 cookies.txt 文件")
    if len(text.encode()) > 256 * 1024:
        raise InvalidCookieFile("抖音 Cookie 超过 256 KB，原配置未更改。请只导出当前站点。")
    if not browser_cookies(text):
        raise InvalidCookieFile("文件中没有适用于抖音网页的有效条目，原配置未更改。")

    await _save(
        s,
        "cookie",
        {
            "text": text,
            "source_name": filename,
            "upload_id": str(uuid4()),
        },
    )
    await s.commit()
    return {"status": "ok", "source_name": filename}


@router.post("/youtube-cookie")
async def post_youtube_cookie(
    file: UploadFile = File(...), s: AsyncSession = Depends(get_session)
) -> dict:
    filename = (file.filename or "").strip()
    if not filename:
        raise InvalidCookieFile("请选择要导入的 YouTube cookies.txt 文件")
    if not filename.lower().endswith(".txt"):
        raise InvalidCookieFile("仅支持导入 cookies.txt / .txt 文件")

    text = _sanitize_cookie_payload(
        _decode_cookie_file(await file.read()),
        domains=("youtube.com", "google.com"),
        missing_message="上传的 cookies.txt 里没有检测到 youtube.com / google.com 的 Cookie。",
    ).strip()
    if not text:
        raise InvalidCookieFile("cookies.txt 文件为空")
    if not _looks_like_cookie_payload(text):
        raise InvalidCookieFile("请上传浏览器导出的 cookies.txt 文件")

    await _save(
        s,
        "youtube_cookie",
        {"text": text, "source_name": filename, "upload_id": str(uuid4())},
    )
    await s.commit()
    return {"status": "ok", "source_name": filename}


def _youtube_probe_failure(exc: Exception, *, metadata_read: bool) -> tuple[str, str]:
    # Provider exceptions may include signed media URLs and proxy credentials.
    message = str(exc).lower()
    status = "partial" if metadata_read else "unverified"
    subject = "元数据可读取，字幕" if metadata_read else "元数据"
    if "429" in message or "too many requests" in message or "限流" in message:
        return status, f"{subject}请求被限流（HTTP 429），请稍后重新测试"
    if "403" in message:
        return status, f"{subject}请求被拒绝（HTTP 403），请检查访问权限后重试"
    if _looks_like_youtube_auth_error(message):
        return "expired", "YouTube 要求重新登录，请更新 Cookie 后重试"
    if "timeout" in message or "timed out" in message or "超时" in message:
        return status, f"{subject}读取超时，请稍后重新测试"
    return status, f"{subject}读取失败，请检查样本访问权限和网络后重试"


@router.post("/youtube-cookie/test")
async def test_youtube_cookie(s: AsyncSession = Depends(get_session)) -> dict:
    row = await s.get(SettingEntry, "youtube_cookie")
    current = dict(row.value) if row else {}
    cookie_text = str(current.get("text") or "").strip()
    if not cookie_text:
        raise CookieMissing("未导入 YouTube Cookie")

    sample = await _pick_youtube_cookie_test_video(s) or _YOUTUBE_COOKIE_TEST_FALLBACK_VIDEO
    await s.rollback()
    video = None
    try:
        video = await probe_video_metadata_for_cookie_test(sample, cookie_text=cookie_text)
        transcript = await probe_video_transcript_for_cookie_test(sample, cookie_text=cookie_text)
    except Exception as exc:
        status, detail = _youtube_probe_failure(exc, metadata_read=video is not None)
    else:
        status = "ok"
        if transcript is None:
            fallback = "转写任务将尝试使用音频" if config.youtube_audio_enabled else "当前未启用音频转写"
            detail = f"YouTube 可读取元数据，样本未检测到可用字幕，{fallback}"
        else:
            detail = f"YouTube Cookie 可读取元数据和字幕 · 样本字幕 {len(transcript.segments)} 段"

    row = await s.get(SettingEntry, "youtube_cookie", with_for_update=True, populate_existing=True)
    if not row or row.value != current:
        raise ApiError("Cookie 或测试结果已更新，请以最新状态为准。", code="cookie_changed", status_code=409)
    row.value = {
        **current,
        # Older releases only accept missing, ok and expired.
        "status": status if status in {"ok", "expired"} else "missing",
        "probe_status": status,
        "detail": detail,
        "last_tested_at": datetime.now(tz=timezone.utc).isoformat(),
    }
    await s.commit()
    if status == "expired":
        raise CookieInvalid(detail)
    result = {"status": status, "detail": detail}
    if video is not None:
        result["video_sample"] = video.title
    return result


@router.post("/cookie/test")
async def test_cookie(s: AsyncSession = Depends(get_session)) -> dict:
    row = await s.get(SettingEntry, "cookie")
    current = dict(row.value) if row else {}
    cookie_text = str(current.get("text") or "").strip()
    if not cookie_text:
        raise CookieMissing("未导入 Cookie")

    checked_at = datetime.now(tz=timezone.utc)
    sample_sec_uid = await _pick_cookie_test_creator(s)
    sample_video_url = await _pick_cookie_test_video(s) if config.douyin_client == "f2" else None
    # Do not hold the connection or a row lock during outbound requests.
    await s.rollback()

    issue = None
    stage = "profile"
    try:
        if config.douyin_client == "browser":
            creator_name, video_title = await probe_creator_access(sample_sec_uid, cookie_text)
        else:
            page = await fetch_creator_page(sample_sec_uid, cookie_text=cookie_text, max_videos=1)
            if not page.complete:
                raise ScrapeError(page.issue or DouyinIssue(stage="posts", reason="incomplete"))
            if page.videos:
                sample_video_url = page.videos[0].source_url
            if not sample_video_url:
                raise ScrapeError(DouyinIssue(stage="posts", reason="no_sample"))
            stage = "detail"
            video_probe = await probe_video_access(sample_video_url, cookie_text=cookie_text)
            creator_name, video_title = page.creator.name, video_probe["title"]
    except Exception as exc:
        issue = DouyinIssue.from_error(stage, exc)

    # A newer upload (even of the same file) or completed test wins.
    row = await s.get(SettingEntry, "cookie", with_for_update=True, populate_existing=True)
    if not row or row.value != current:
        raise ApiError("Cookie 或测试结果已更新，请以最新状态为准。", code="cookie_changed", status_code=409)
    expired = issue is not None and issue.reason == "auth_required"
    row.value = {
        **current,
        "last_tested_at": checked_at.isoformat(),
        # Keep the stored enum readable by older deployments.
        "status": "expired" if expired else "missing" if issue else "ok",
        "issue": issue.model_dump(exclude={"message"}) if issue else None,
    }
    await s.commit()
    if issue:
        detail = issue.model_dump()
        if expired:
            raise CookieInvalid(issue.message, detail=detail)
        raise ApiError(
            f"Cookie 已保存，暂时无法验证。{issue.message}",
            code=f"douyin_{issue.reason}",
            status_code=504 if issue.reason == "timeout" else 502,
            detail=detail,
        )
    return {
        "status": "ok",
        "detail": "博主资料、作品列表和样本视频均可访问",
        "creator_sample": creator_name,
        "video_sample": video_title,
    }


@router.get("/models")
async def list_models() -> dict:
    return {
        "llm": list(_RECOMMENDED_LLM_MODELS),
        "corrector": list(_RECOMMENDED_CORRECTOR_MODELS),
        "transcribe": list(_RECOMMENDED_ASR_MODELS),
    }


def _normalize_settings_dict(data: dict) -> dict:
    normalized = dict(data)

    llm = {**_DEFAULTS.llm.model_dump(), **dict(normalized.get("llm") or {})}
    llm["backend"] = "dashscope"
    llm_model = str(llm.get("model") or "").strip()
    if not llm_model:
        llm["model"] = _DEFAULTS.llm.model
    else:
        llm["model"] = llm_model
    normalized["llm"] = llm

    whisper = {**_DEFAULTS.whisper.model_dump(), **dict(normalized.get("whisper") or {})}
    whisper_model = str(whisper.get("model") or "").strip()
    if not whisper_model:
        whisper["model"] = _DEFAULTS.whisper.model
    else:
        whisper["model"] = whisper_model
    if whisper.get("language") not in {"zh", "auto"}:
        whisper["language"] = _DEFAULTS.whisper.language
    whisper["enable_initial_prompt"] = bool(whisper.get("enable_initial_prompt", True))
    if whisper["model"] != AUDIO_31:
        whisper["diarization_enabled"] = False
    normalized["whisper"] = whisper

    corrector = {**_DEFAULTS.corrector.model_dump(), **dict(normalized.get("corrector") or {})}
    corrector_model = str(corrector.get("model") or "").strip()
    if not corrector_model:
        corrector["model"] = _DEFAULTS.corrector.model
    else:
        corrector["model"] = corrector_model
    normalized["corrector"] = corrector

    article = {**_DEFAULTS.article.model_dump(), **dict(normalized.get("article") or {})}
    normalized["article"] = article

    prompt = {**_DEFAULTS.prompt.model_dump(), **dict(normalized.get("prompt") or {})}
    prompt_runtime = build_prompt_runtime_settings(prompt)
    prompt["version"] = prompt_runtime.version
    prompt["template"] = prompt_runtime.organizer_template
    prompt["background_notes_template"] = prompt_runtime.background_notes_template
    normalized["prompt"] = prompt

    topic_taxonomy = {
        **_DEFAULTS.topic_taxonomy.model_dump(),
        **dict(normalized.get("topic_taxonomy") or {}),
    }
    topic_taxonomy_runtime = build_topic_taxonomy_runtime_settings(topic_taxonomy)
    topic_taxonomy["version"] = topic_taxonomy_runtime.version
    topic_taxonomy["taxonomy"] = topic_taxonomy_runtime.taxonomy
    topic_taxonomy["synonyms"] = topic_taxonomy_runtime.synonyms
    normalized["topic_taxonomy"] = topic_taxonomy

    cookie = _normalize_cookie_settings(
        {**_DEFAULTS.cookie.model_dump(mode="json"), **dict(normalized.get("cookie") or {})}
    )
    if cookie.get("issue"):
        cookie["status"] = "expired" if cookie["issue"]["reason"] == "auth_required" else "unverified"
    elif cookie["status"] == "expired":
        # Before stage-specific checks even a network timeout was recorded as expired.
        cookie["status"] = "unverified"
    elif cookie["status"] == "missing" and (cookie.get("source_name") or cookie.get("text")):
        cookie["status"] = "untested"
    normalized["cookie"] = cookie

    youtube_cookie = _normalize_cookie_settings(
        {
            **_DEFAULTS.youtube_cookie.model_dump(mode="json"),
            **dict(normalized.get("youtube_cookie") or {}),
        }
    )
    if youtube_cookie.get("probe_status"):
        youtube_cookie["status"] = youtube_cookie["probe_status"]
    elif youtube_cookie["status"] == "missing" and (
        youtube_cookie.get("source_name") or youtube_cookie.get("text")
    ):
        youtube_cookie["status"] = "untested"
    normalized["youtube_cookie"] = youtube_cookie

    youtube_proxy = {
        **_DEFAULTS.youtube_proxy.model_dump(mode="json"),
        **dict(normalized.get("youtube_proxy") or {}),
    }
    youtube_proxy["url"] = str(youtube_proxy.get("url") or "").strip()
    normalized["youtube_proxy"] = youtube_proxy

    dashscope = {**_DEFAULTS.dashscope.model_dump(), **dict(normalized.get("dashscope") or {})}
    dashscope_runtime = build_dashscope_runtime_settings(dashscope)
    dashscope["base_url"] = dashscope_runtime.chat_base_url
    dashscope["configured"] = dashscope_runtime.enabled
    normalized["dashscope"] = dashscope

    oss = {**_DEFAULTS.oss.model_dump(), **dict(normalized.get("oss") or {})}
    oss_runtime = build_oss_runtime_settings(oss)
    oss["configured"] = oss_runtime.enabled
    oss["region"] = oss_runtime.region or None
    oss["endpoint"] = oss_runtime.endpoint or None
    oss["bucket"] = oss_runtime.bucket or None
    oss["asr_bucket"] = oss_runtime.asr_bucket or None
    oss["asr_region"] = asr_oss_region(dashscope_runtime.api_base_url)
    normalized["oss"] = oss

    storage = {**_DEFAULTS.storage.model_dump(), **dict(normalized.get("storage") or {})}
    normalized["storage"] = storage
    return normalized


def _prepare_settings_value_for_storage(key: str, value: dict) -> dict:
    raw = dict(value or {})
    if key == "dashscope":
        allowed = ("api_key", "base_url")
        return {field: raw[field] for field in allowed if field in raw}
    if key == "oss":
        allowed = ("region", "endpoint", "bucket", "asr_bucket", "access_key_id", "access_key_secret")
        return {field: raw[field] for field in allowed if field in raw}
    if key == "prompt":
        runtime = build_prompt_runtime_settings(raw)
        return {
            "version": runtime.version,
            "template": runtime.organizer_template,
            "background_notes_template": runtime.background_notes_template,
        }
    if key == "topic_taxonomy":
        runtime = build_topic_taxonomy_runtime_settings(raw)
        return {
            "version": runtime.version,
            "taxonomy": runtime.taxonomy,
            "synonyms": runtime.synonyms,
        }
    return raw


async def _pick_cookie_test_creator(s: AsyncSession) -> str:
    sec_uid = await s.scalar(
        select(Creator.external_id)
        .where(Creator.platform == "douyin")
        .order_by(Creator.followers.desc(), Creator.id.asc())
        .limit(1)
    )
    return str(sec_uid or _COOKIE_TEST_FALLBACK_SEC_UID)


async def _pick_cookie_test_video(s: AsyncSession) -> str | None:
    source_url = await s.scalar(
        select(Video.source_url)
        .join(Creator, Creator.id == Video.creator_id)
        .where(Creator.platform == "douyin")
        .order_by(Video.published_at.desc(), Video.id.asc())
        .limit(1)
    )
    if source_url is None:
        return None
    return str(source_url)


async def _pick_youtube_cookie_test_video(s: AsyncSession) -> str | None:
    source_url = await s.scalar(
        select(Video.source_url)
        .join(Creator, Creator.id == Video.creator_id)
        .where(Creator.platform == "youtube")
        .order_by(Video.published_at.desc(), Video.id.asc())
        .limit(1)
    )
    if source_url is None:
        return None
    return str(source_url)


def _decode_cookie_file(raw: bytes) -> str:
    if not raw:
        return ""
    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise InvalidCookieFile("cookies.txt 文件编码无法识别，请重新导出后再试。")


def _looks_like_cookie_payload(text: str) -> bool:
    normalized = text.strip()
    if not normalized:
        return False
    if normalized.startswith("# Netscape"):
        return True
    if "\t" in normalized:
        return True
    low = normalized.lower()
    return "=" in normalized and (";" in normalized or "sessionid" in low or "ttwid" in low)


def _normalize_cookie_settings(value: dict) -> dict:
    normalized = dict(value)
    tested_at = normalized.get("last_tested_at")
    normalized["last_tested_at"] = _normalize_datetime_for_settings(tested_at)
    return normalized


def _normalize_datetime_for_settings(value: object) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _sanitize_cookie_payload(
    text: str,
    *,
    domains: tuple[str, ...] = ("douyin.com",),
    missing_message: str = "上传的 cookies.txt 里没有检测到 douyin.com 的 Cookie。",
) -> str:
    normalized = text.strip()
    if not normalized:
        return ""
    if not (normalized.startswith("# Netscape") or "\t" in normalized):
        return normalized

    kept: list[str] = []
    saw_cookie_row = False
    for raw in normalized.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#") and not line.startswith("#HttpOnly_"):
            kept.append(raw)
            continue
        parts = raw.removeprefix("#HttpOnly_").split("\t")
        if len(parts) < 7 or not parts[5]:
            continue
        domain = parts[0].strip().lower().lstrip(".")
        if not any(domain == item or domain.endswith("." + item) for item in domains):
            continue
        kept.append(raw)
        saw_cookie_row = True

    if not saw_cookie_row:
        raise InvalidCookieFile(missing_message)
    return "\n".join(kept).strip() + "\n"
