from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx

from voxpress.config import AUDIO_31, settings
from voxpress.pipeline.asr_audio import (
    AsrAudio,
    discard_staged_audio,
    prepare_asr_audio,
    prepare_speaker_audio,
)
from voxpress.pipeline.corrector import (
    split_correction_chunks,
    validate_correction_result,
)
from voxpress.pipeline.filetrans import request_body, result_url, sentence_detail
from voxpress.pipeline.protocols import LLMBackend, Transcriber, TranscriptResult
from voxpress.prompts import (
    DEFAULT_BACKGROUND_NOTES_TEMPLATE,
    DEFAULT_CORRECTOR_TEMPLATE,
    DEFAULT_ORGANIZER_TEMPLATE,
)
from voxpress.runtime_settings import asr_oss_region, load_dashscope_runtime_settings
from voxpress.task_metrics import asr_usage, llm_usage_from_dashscope, merge_usage, report_usage
from voxpress.failures import ASR_DOWNLOAD_ERRORS, asr_category
from voxpress.task_store import accept_asr_job, begin_asr_job, settle_asr_job
from voxpress.topic_taxonomy import (
    clean_article_keywords,
    clean_keyword_tags,
    normalize_article_entities,
    normalize_topic_selection,
)

logger = logging.getLogger(__name__)


class DashScopeError(RuntimeError):
    pass


@dataclass(slots=True)
class DashScopeChatResult:
    data: dict[str, Any]
    usage: dict[str, int | float]


class DashScopeChatClient:
    def __init__(self, *, api_key: str | None = None, base_url: str | None = None) -> None:
        self.api_key = (api_key or "").strip()
        self.base_url = (base_url or "").rstrip("/")

    async def _resolve_credentials(self) -> tuple[str, str]:
        runtime = await load_dashscope_runtime_settings()
        api_key = self.api_key or runtime.api_key
        base_url = (self.base_url or runtime.chat_base_url).rstrip("/")
        if not api_key:
            raise DashScopeError("DashScope API Key 未配置")
        return api_key, base_url

    async def chat_json_result(
        self,
        *,
        model: str,
        system: str,
        user: str,
        temperature: float,
        timeout_sec: float,
    ) -> DashScopeChatResult:
        api_key, base_url = await self._resolve_credentials()
        async with httpx.AsyncClient(timeout=timeout_sec, trust_env=False) as client:
            response = await client.post(
                f"{base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    "response_format": {"type": "json_object"},
                    "enable_thinking": False,
                    "temperature": temperature,
                    "stream": False,
                },
            )
            _raise_dashscope_http_error(response, prefix="DashScope 对话请求失败")
            payload = response.json()
        usage = llm_usage_from_dashscope(model, payload.get("usage"))
        await report_usage(usage)
        raw = str(((payload.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        data = _loose_json(raw)
        if not data:
            logger.warning("DashScope returned empty/non-JSON payload (first 200 chars): %s", raw[:200])
        return DashScopeChatResult(data=data, usage=usage)

    async def chat_json(
        self,
        *,
        model: str,
        system: str,
        user: str,
        temperature: float,
        timeout_sec: float,
    ) -> dict[str, Any]:
        result = await self.chat_json_result(
            model=model,
            system=system,
            user=user,
            temperature=temperature,
            timeout_sec=timeout_sec,
        )
        return result.data


class DashScopeLLM(LLMBackend):
    def __init__(self, *, model: str | None = None) -> None:
        self.model = model or settings.dashscope_default_llm_model
        self.client = DashScopeChatClient()

    async def organize(
        self,
        *,
        transcript: str,
        title_hint: str,
        creator_hint: str,
        prompt_template: str,
        duration_sec: int | None = None,
    ) -> dict[str, Any]:
        system = prompt_template or DEFAULT_ORGANIZER_TEMPLATE
        min_output_chars = _min_organized_chars(transcript, duration_sec=duration_sec)
        result = await self.client.chat_json_result(
            model=self.model,
            system=system,
            user=_organize_user_prompt(
                transcript=transcript,
                title_hint=title_hint,
                creator_hint=creator_hint,
                min_output_chars=min_output_chars,
                duration_sec=duration_sec,
            ),
            temperature=0.3,
            timeout_sec=600.0,
        )
        organized = _normalize_organized_payload(result.data, title_hint=title_hint)
        usage = result.usage
        if _is_overcompressed_article(
            transcript=transcript,
            content_md=organized["content_md"],
            duration_sec=duration_sec,
        ):
            retry = await self.client.chat_json_result(
                model=self.model,
                system=system,
                user=_organize_user_prompt(
                    transcript=transcript,
                    title_hint=title_hint,
                    creator_hint=creator_hint,
                    min_output_chars=min_output_chars,
                    duration_sec=duration_sec,
                    retry=True,
                ),
                temperature=0.2,
                timeout_sec=600.0,
            )
            usage = merge_usage(usage, retry.usage)
            retry_organized = _normalize_organized_payload(retry.data, title_hint=title_hint)
            if _organized_score(retry_organized["content_md"]) >= _organized_score(organized["content_md"]):
                organized = retry_organized
        organized["_usage"] = usage
        organized["_primary_model"] = self.model
        return organized

    async def annotate_background(
        self,
        *,
        transcript: str,
        title_hint: str,
        creator_hint: str,
        article_title: str,
        article_summary: str,
        prompt_template: str,
    ) -> dict[str, Any] | None:
        user = (
            f"视频平台标题:{title_hint}\n"
            f"作者:{creator_hint}\n"
            f"整理后文章标题:{article_title}\n"
            f"整理后文章摘要:{article_summary}\n\n"
            "【原始逐字稿】\n"
            f"{transcript}\n\n"
            "请只输出背景注 JSON。若没有高把握内容，可输出 {\"aliases\": []}。"
        )
        result = await self.client.chat_json_result(
            model=self.model,
            system=prompt_template or DEFAULT_BACKGROUND_NOTES_TEMPLATE,
            user=user,
            temperature=0.1,
            timeout_sec=180.0,
        )
        notes = _normalize_background_notes(result.data)
        if notes is not None:
            notes["_usage"] = result.usage
            notes["_primary_model"] = self.model
        return notes

    async def classify_article(
        self,
        *,
        title: str,
        summary: str,
        content_md: str,
        source_title: str,
        creator_hint: str,
        taxonomy_paths: list[str],
        synonyms: dict[str, str],
    ) -> dict[str, Any]:
        result = await self.client.chat_json_result(
            model=self.model,
            system=_CLASSIFY_SYSTEM_PROMPT,
            user=_classify_user_prompt(
                title=title,
                summary=summary,
                content_md=content_md,
                source_title=source_title,
                creator_hint=creator_hint,
                taxonomy_paths=taxonomy_paths,
            ),
            temperature=0.1,
            timeout_sec=180.0,
        )
        topics = normalize_topic_selection(
            result.data.get("topics"),
            allowed_paths=taxonomy_paths,
            synonyms=synonyms,
        )
        entities = normalize_article_entities(result.data.get("entities"), creator_hint=creator_hint)
        tags = clean_article_keywords(
            result.data.get("tags") or result.data.get("keywords"),
            entities=entities,
            creator_hint=creator_hint,
        )
        return {
            "topics": topics,
            "tags": tags,
            "entities": entities,
            "_usage": result.usage,
            "_primary_model": self.model,
        }


class DashScopeCorrector:
    def __init__(
        self,
        *,
        model: str,
        template: str = "",
        max_attempts: int = 3,
        retry_base_delay_sec: float = 1.0,
    ) -> None:
        self.model = model
        self.template = template or DEFAULT_CORRECTOR_TEMPLATE
        self.client = DashScopeChatClient()
        self.max_attempts = max(1, max_attempts)
        self.retry_base_delay_sec = max(0.0, retry_base_delay_sec)

    async def correct(
        self,
        *,
        text: str,
        title_hint: str,
        creator_hint: str,
    ) -> dict[str, Any]:
        chunks = split_correction_chunks(text)
        corrected_parts: list[str] = []
        merged_changes: list[dict[str, str]] = []
        usages: list[dict[str, int | float]] = []
        for chunk in chunks:
            payload = await self._correct_chunk(chunk, title_hint=title_hint, creator_hint=creator_hint)
            corrected, changes = validate_correction_result(
                chunk,
                str(payload.get("corrected") or chunk),
                payload.get("changes") or [],
            )
            corrected_parts.append(corrected)
            merged_changes.extend(changes)
            if payload.get("_usage"):
                usages.append(payload["_usage"])
        usage = merge_usage(*usages)
        return {
            "corrected_text": "\n".join(part for part in corrected_parts if part).strip(),
            "corrections": merged_changes,
            "correction_status": "ok",
            "corrector_model": self.model,
            "_usage": usage,
        }

    async def _correct_chunk(self, chunk: str, *, title_hint: str, creator_hint: str) -> dict[str, Any]:
        user = (
            "视频上下文（仅供理解语境，不要抄进输出）：\n"
            f"标题：{title_hint}\n"
            f"博主：{creator_hint}\n\n"
            "需要校对的转写文本：\n"
            f"{chunk}\n\n"
            "只输出 JSON，不要任何解释。"
        )
        for attempt in range(1, self.max_attempts + 1):
            try:
                result = await self.client.chat_json_result(
                    model=self.model,
                    system=self.template,
                    user=user,
                    temperature=0.1,
                    timeout_sec=300.0,
                )
            except Exception as exc:
                if attempt >= self.max_attempts or not _is_retryable_corrector_error(exc):
                    raise
                delay = self.retry_base_delay_sec * (2 ** (attempt - 1))
                logger.warning(
                    "corrector request failed (attempt %s/%s), retrying in %.1fs: %s",
                    attempt,
                    self.max_attempts,
                    delay,
                    exc,
                )
                await asyncio.sleep(delay)
                continue
            payload = dict(result.data)
            payload["_usage"] = result.usage
            return payload
        raise AssertionError("unreachable")


class AsrJobFailed(DashScopeError):
    """A confirmed terminal failure, never a submission or polling error."""

    def __init__(self, code: str) -> None:
        reasons = {
            "FILE_DOWNLOAD_FAILED": "百炼未能下载转写音频",
            "CONTENT_LENGTH_CHECK_FAILED": "百炼未能完整读取转写音频",
        }
        self.category = asr_category(code)
        self.retryable = code in ASR_DOWNLOAD_ERRORS
        message = reasons.get(code) or {
            "no_speech": "百炼未识别到有效语音，请试听原音频并检查语言设置",
            "invalid_audio": "音频损坏或格式不支持，请检查文件并重新获取音频",
            "model_timeout": "百炼转写任务超时，请核对原任务状态后再试",
        }.get(self.category, "百炼转写失败")
        label = code if re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", code) else "UNKNOWN"
        super().__init__(f"{message}（{label}）")


class ResumeAsr(DashScopeError):
    """The next attempt must query the existing job, never submit another one."""


class DashScopeFileTranscriber(Transcriber):
    def __init__(
        self,
        *,
        task_id: UUID,
        owner: str,
        model: str,
        archive_key: str = "",
        duration_sec: int = 0,
        diarization: bool = False,
    ) -> None:
        self.task_id = task_id
        self.owner = owner
        self.model = model
        self.archive_key = archive_key
        self.duration_sec = duration_sec
        self.diarization = diarization and model == AUDIO_31

    async def _resolve_credentials(self) -> tuple[str, str]:
        runtime = await load_dashscope_runtime_settings()
        if not runtime.api_key:
            raise DashScopeError("DashScope API Key 未配置")
        return runtime.api_key, runtime.api_base_url

    async def transcribe(
        self,
        audio_path: Path,
        language: str = "zh",
        initial_prompt: str | None = None,
    ) -> TranscriptResult:
        if not audio_path.exists():
            raise DashScopeError("转写音频文件不存在")
        api_key, base = await self._resolve_credentials()
        prepare = prepare_speaker_audio if self.diarization else prepare_asr_audio
        audio = await prepare(audio_path, self.archive_key, base)
        if initial_prompt:
            initial_prompt = initial_prompt[: 400 if self.model == AUDIO_31 else 200]
        body = request_body(self.model, audio.url, language, initial_prompt, self.diarization)
        job = {
            "model": self.model,
            "language": language,
            "duration": self.duration_sec,
            "prompt": initial_prompt,
            "endpoint": sha256(base.encode()).hexdigest(),
        }
        if audio.temporary:
            bucket, key = audio.temporary
            job.update(temp_bucket=bucket.bucket_name, temp_key=key)
        try:
            await begin_asr_job(self.task_id, self.owner, job)
        except (Exception, asyncio.CancelledError):
            await audio.discard()
            raise
        try:
            async with httpx.AsyncClient(timeout=60.0, trust_env=False) as client:
                response = await client.post(
                    f"{base}/services/audio/asr/transcription",
                    headers={"Authorization": f"Bearer {api_key}", "X-DashScope-Async": "enable"},
                    json=body,
                )
            if response.status_code in (400, 401, 403, 404, 413, 422, 429):
                await settle_asr_job(self.task_id, self.owner, None, None)
                await audio.discard()
                raise DashScopeError(f"百炼拒绝转写请求，HTTP {response.status_code}")
            if not response.is_success:
                raise ValueError
            provider_id = response.json()["output"]["task_id"]
            if not isinstance(provider_id, str) or not re.fullmatch(r"[\w-]{1,128}", provider_id):
                raise ValueError
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise DashScopeError(
                "百炼提交结果不明，已停止重发，请核对百炼记录后再全链路重跑"
            ) from None
        await accept_asr_job(self.task_id, self.owner, provider_id)
        job["id"] = provider_id
        return await self._finish(job, base, api_key, audio)

    async def resume(self, job: dict) -> TranscriptResult:
        if not job.get("id"):
            raise DashScopeError("百炼提交结果不明，已停止重发，请核对百炼记录后再全链路重跑")
        api_key, base = await self._resolve_credentials()
        if job["endpoint"] != sha256(base.encode()).hexdigest():
            raise DashScopeError("百炼地址已变更，恢复原地址后可续查转写任务")
        return await self._finish(job, base, api_key)

    async def _finish(
        self, job: dict, base: str, api_key: str, audio: AsrAudio | None = None
    ) -> TranscriptResult:
        provider_id = job["id"]
        async with httpx.AsyncClient(timeout=60.0, trust_env=False) as client:
            payload = await self._poll(client, provider_id, base, api_key)
            # Only a confirmed terminal status allows input deletion. On cancellation
            # or loss of the POST response the verified OSS lifecycle takes over.
            if audio:
                await audio.discard()
            elif not job.get("settled"):
                await discard_staged_audio(job, base)
            output = payload["output"]
            files = output.get("results")
            current = job["model"] == AUDIO_31
            if current:
                item = files[0] if isinstance(files, list) and len(files) == 1 else None
            else:
                item = output.get("result")
            item = item if isinstance(item, dict) else {}
            status = output["task_status"]
            child = item.get("subtask_status")
            if status != "SUCCEEDED" or child in {"FAILED", "CANCELED", "CANCELLED"}:
                code = str(item.get("code") or output.get("code") or "UNKNOWN")
                if status in {"CANCELED", "CANCELLED"} or child in {"CANCELED", "CANCELLED"}:
                    code = "CANCELED"
                await settle_asr_job(self.task_id, self.owner, provider_id, None)
                raise AsrJobFailed(code)
            usage = asr_usage(
                job["model"],
                duration_sec=job["duration"],
                usage=payload.get("usage"),
                region=asr_oss_region(base),
            )
            await settle_asr_job(self.task_id, self.owner, provider_id, usage)
            if current and child != "SUCCEEDED":
                raise DashScopeError("百炼未返回唯一且成功的转写文件，请核对百炼记录")
            try:
                url = result_url(str(item.get("transcription_url") or ""))
            except ValueError:
                raise DashScopeError("百炼转写已完成，但未返回可信的 OSS 结果链接") from None
            result = await self._read(client, url, "下载转写结果")
        transcript = _parse_asr_result(result)
        transcript.asr_model = job["model"]
        transcript.asr_language = job["language"]
        transcript.asr_prompt = job["prompt"]
        return transcript

    @staticmethod
    async def _read(client: httpx.AsyncClient, url: str, label: str, **kwargs) -> dict:
        try:
            response = await client.get(url, **kwargs)
            if response.status_code in (408, 429) or response.is_server_error:
                raise ResumeAsr(f"{label}暂时失败，HTTP {response.status_code}")
            if not response.is_success:
                raise DashScopeError(
                    f"{label}失败，HTTP {response.status_code}，请核对任务及链接有效期"
                )
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError
            return data
        except (httpx.HTTPError, ValueError):
            # Do not put signed download links into task.error or exception logs.
            raise ResumeAsr(f"{label}中断，已保留原百炼任务") from None

    async def _poll(
        self, client: httpx.AsyncClient, provider_id: str, base: str, api_key: str
    ) -> dict:
        deadline = asyncio.get_running_loop().time() + settings.dashscope_asr_timeout_sec
        while True:
            payload = await self._read(
                client,
                f"{base}/tasks/{provider_id}",
                "查询转写任务",
                headers={"Authorization": f"Bearer {api_key}", "X-DashScope-Async": "enable"},
            )
            output = payload.get("output")
            if not isinstance(output, dict):
                raise DashScopeError("百炼查询缺少任务状态")
            if (self.model == AUDIO_31 or output.get("task_id")) and output.get(
                "task_id"
            ) != provider_id:
                raise DashScopeError("百炼返回的转写任务编号不匹配")
            status = output.get("task_status")
            if status in ("SUCCEEDED", "FAILED", "CANCELED", "CANCELLED"):
                return payload
            if status not in ("RUNNING", "PENDING"):
                raise DashScopeError("百炼任务状态未知，请核对原任务是否已过期")
            if asyncio.get_running_loop().time() >= deadline:
                raise ResumeAsr("查询转写任务超时，已保留原百炼任务")
            await asyncio.sleep(settings.dashscope_asr_poll_interval_sec)


def _loose_json(raw: str) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        pass
    start = raw.find("{")
    if start == -1:
        return {}
    depth = 0
    for index in range(start, len(raw)):
        char = raw[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(raw[start : index + 1])
                except json.JSONDecodeError:
                    return {}
                return parsed if isinstance(parsed, dict) else {}
    return {}


def _normalize_background_notes(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    aliases_raw = raw.get("aliases") or []
    aliases: list[dict[str, str]] = []
    seen_terms: set[str] = set()
    if isinstance(aliases_raw, list):
        for item in aliases_raw:
            if not isinstance(item, dict):
                continue
            term = str(item.get("term") or "").strip()
            refers_to = str(item.get("refers_to") or "").strip()
            confidence = str(item.get("confidence") or "").strip().lower()
            if not term or not refers_to:
                continue
            normalized_confidence = confidence if confidence in {"high", "medium", "low"} else "medium"
            if normalized_confidence == "low":
                continue
            term_key = term.casefold()
            if term_key in seen_terms:
                continue
            seen_terms.add(term_key)
            aliases.append(
                {
                    "term": term,
                    "refers_to": refers_to,
                    "confidence": normalized_confidence,
                }
            )
    context = str(raw.get("context") or "").strip()
    if _looks_like_meta_context(context):
        context = ""
    if not aliases and not context:
        return None
    result: dict[str, Any] = {"aliases": aliases}
    if context:
        result["context"] = context
    return result


def _looks_like_meta_context(text: str) -> bool:
    if not text:
        return False
    lowered = text.strip()
    if len(lowered) > 90:
        return True
    if any(sep in lowered for sep in ("；", ";", "\n")):
        return True
    markers = (
        "全文",
        "通篇",
        "本文",
        "实则",
        "聚焦",
        "方法论",
        "引子",
        "类比",
        "服务于",
        "并非",
        "不是在",
        "作者借",
        "借此",
    )
    score = sum(1 for marker in markers if marker in lowered)
    return score >= 2


def _visible_text_len(text: str) -> int:
    if not text:
        return 0
    normalized = re.sub(r"[#>*`_\-\n\r\t ]+", "", text)
    return len(normalized)


def _min_organized_chars(transcript: str, *, duration_sec: int | None = None) -> int:
    transcript_len = _visible_text_len(transcript)
    if duration_sec and duration_sec >= 3600:
        ratio = 0.18
        floor = 3200
    elif duration_sec and duration_sec >= 1800:
        ratio = 0.16
        floor = 2400
    elif duration_sec and duration_sec >= 600:
        ratio = 0.14
        floor = 1600
    else:
        ratio = 0.12
        floor = 900
    return max(floor, int(transcript_len * ratio))


def _is_overcompressed_article(
    *,
    transcript: str,
    content_md: str,
    duration_sec: int | None = None,
) -> bool:
    content_len = _visible_text_len(content_md)
    min_required = _min_organized_chars(transcript, duration_sec=duration_sec)
    return content_len < min_required


def _organized_score(content_md: str) -> tuple[int, int]:
    content_len = _visible_text_len(content_md)
    section_count = content_md.count("\n## ")
    return (content_len, section_count)


_CLASSIFY_SYSTEM_PROMPT = """你是 SpeechFolio 的文章主题分类器。

任务:
1. 从给定 taxonomy 中选择 1-3 个 topic/subtopic 路径作为文章主题
2. 抽取命名实体 entities
3. 给 0-4 个非实体关键词作为 tags

严格规则:
- topics 必须从候选路径中原样选择,不要发明新路径
- entities 用来放创作者、人名、机构、品牌、产品、地点和事件
- tags 用来放概念、方法、行业词、问题类型、内容关键词
- tags 不要包含创作者名、人名、公司/机构名、品牌名、产品名、地点名
- tags 不要输出"思考"、"分享"、"干货"、"认知"、"观点"这类泛词
- tags 不带 #,不带空格,每个 2-8 个中文字符为宜
- entities 中每类最多 5 个,不要为了凑数输出低相关实体
- 只输出 JSON,不要任何解释

JSON:
{
  "topics": ["金融投资/股票市场"],
  "tags": ["渠道库存", "价格倒挂"],
  "entities": {
    "creators": ["金枪大叔"],
    "people": ["雷军"],
    "organizations": ["美联储"],
    "brands": ["小米"],
    "products": ["SU7"],
    "places": ["纽约"],
    "events": ["俄乌冲突"]
  }
}
"""


def _classify_user_prompt(
    *,
    title: str,
    summary: str,
    content_md: str,
    source_title: str,
    creator_hint: str,
    taxonomy_paths: list[str],
) -> str:
    head, tail = _article_head_tail(content_md)
    taxonomy = "\n".join(f"- {path}" for path in taxonomy_paths)
    return (
        "【候选 taxonomy】\n"
        f"{taxonomy}\n\n"
        "【文章】\n"
        f"来源标题:{source_title}\n"
        f"整理标题:{title}\n"
        f"作者:{creator_hint}\n"
        f"摘要:{summary}\n\n"
        "【正文开头】\n"
        f"{head}\n\n"
        "【正文结尾】\n"
        f"{tail}\n\n"
        "请输出这篇文章的 topics、tags 和 entities。"
    )


def _article_head_tail(content_md: str, *, max_chars: int = 240) -> tuple[str, str]:
    text = re.sub(r"\s+", " ", content_md).strip()
    if len(text) <= max_chars * 2:
        return text, text
    return text[:max_chars], text[-max_chars:]


def _organize_user_prompt(
    *,
    transcript: str,
    title_hint: str,
    creator_hint: str,
    min_output_chars: int,
    duration_sec: int | None,
    retry: bool = False,
) -> str:
    duration_line = ""
    if duration_sec:
        minutes = max(1, round(duration_sec / 60))
        duration_line = f"视频时长约:{minutes} 分钟\n"
    retry_line = ""
    if retry:
        retry_line = (
            "上一次输出被判定为压缩过头: 只保留了主干,丢失了不少论据、例子和推导。\n"
            "这一次请显著写长,补回关键例证、展开过程和作者的重要原话,不要再输出摘要稿。\n"
        )
    return (
        f"视频平台标题(参考用,不是最终标题):{title_hint}\n"
        f"作者:{creator_hint}\n"
        f"{duration_line}"
        f"逐字稿长度(去空白后):约 {_visible_text_len(transcript)} 字\n"
        f"正文目标:至少写到 {min_output_chars} 字,这不是摘要任务,而是保留原观点和原内容的整理稿。\n"
        "必须保留作者的重要论点、论据、案例、反问、结论;允许适度润色,但不要改变作者原意。\n"
        "如果原文是长直播/长表达,请写成完整长文,不要只保留观点骨架。\n"
        f"{retry_line}\n"
        "【原始逐字稿】\n"
        f"{transcript}\n\n"
        "━━━━━━━━\n"
        "请按系统指令整理成文章,严格以 JSON 返回下面字段:\n"
        "{\n"
        '  "title": "≤30 字。忠于作者实际讨论的内容,陈述式标题。不要问句、不要营销式。",\n'
        '  "summary": "≤60 字,一句话概括作者的核心立场,保留作者语气强度与锋芒,不是中性摘要。",\n'
        '  "content_md": "Markdown 正文。遵循系统指令里的原则、禁止项、结构规范。"\n'
        "}\n\n"
        "只输出 JSON,不要任何解释或代码围栏。"
    )


def _normalize_organized_payload(data: dict[str, Any], *, title_hint: str) -> dict[str, Any]:
    title = (data.get("title") or title_hint).strip()
    summary = (data.get("summary") or "").strip()
    content_md = _normalize_markdown_output((data.get("content_md") or "").strip())
    tags = data.get("tags") or []
    if not isinstance(tags, list):
        tags = []
    return {
        "title": title,
        "summary": summary,
        "content_md": content_md or f"# {title}\n\n> {summary}",
        "tags": clean_keyword_tags(tags),
    }


def _normalize_markdown_output(content: str) -> str:
    if not content:
        return ""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    # Some models return markdown content with literal escape sequences like "\\n"
    # inside JSON strings. Restore them before markdown rendering.
    normalized = (
        normalized.replace("\\\\n", "\n")
        .replace("\\\\t", "    ")
        .replace("\\n", "\n")
        .replace("\\t", "    ")
    )
    normalized = (
        normalized.replace("\\(", "(")
        .replace("\\)", ")")
        .replace("\\[", "[")
        .replace("\\]", "]")
    )
    normalized = re.sub(r"(?m)^\\>\s*", "> ", normalized)
    normalized = re.sub(r"(?m)(^> .+)\n(?!\n|> )", r"\1\n\n", normalized)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()


def _raise_dashscope_http_error(response: httpx.Response, *, prefix: str) -> None:
    if response.is_error:
        detail = response.text.strip().replace("\n", " ")
        raise DashScopeError(f"{prefix}: HTTP {response.status_code} {detail[:400]}")


def _is_retryable_corrector_error(exc: Exception) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.TransportError)):
        return True
    if isinstance(exc, DashScopeError):
        message = str(exc)
        return any(
            code in message
            for code in (
                "HTTP 408",
                "HTTP 429",
                "HTTP 500",
                "HTTP 502",
                "HTTP 503",
                "HTTP 504",
            )
        )
    return False


def _parse_asr_result(payload: dict[str, Any]) -> TranscriptResult:
    transcripts = payload.get("transcripts") or []
    if not isinstance(transcripts, list) or not transcripts:
        raise DashScopeError("ASR 返回结果缺少 transcripts")
    primary = transcripts[0] if isinstance(transcripts[0], dict) else {}
    raw_text = str(primary.get("text") or "").strip()
    sentences = primary.get("sentences") or []
    segments: list[tuple[int, str]] = []
    timeline = []
    if isinstance(sentences, list):
        for item in sentences:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            detail = sentence_detail(item, text)
            timeline.append(detail)
            segments.append((detail["ts_sec"], text))
    if not raw_text:
        raw_text = "\n".join(text for _ts, text in segments).strip()
    if raw_text and not segments:
        segments = [(0, raw_text)]
    if not raw_text:
        raise DashScopeError("百炼未识别到语音内容，请检查音频和语言")
    return TranscriptResult(segments=segments, raw_text=raw_text, timeline=timeline or None)
