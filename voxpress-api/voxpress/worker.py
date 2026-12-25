from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from dataclasses import dataclass
from uuid import UUID

import httpx

from voxpress.config import settings
from voxpress.douyin_access import ScrapeError
from voxpress.failures import TRANSIENT_DOWNLOAD, douyin_category
from voxpress.creator_refresh import CreatorRefreshScheduler
from voxpress.auth import active_tenants, prune_auth_history
from voxpress.tenancy import attempt_media_scope, tenant_scope, require_tenant
from voxpress.db import session_scope
from voxpress.local_sources import is_local, local_stage
from voxpress.models import Creator, SettingEntry, TaskArtifact
from voxpress.pipeline import runner
from voxpress.pipeline.dashscope import AsrJobFailed, ResumeAsr
from voxpress.task_store import (
    cancel_task as cancel_task_record,
    claim_next_task,
    heartbeat,
    LeaseLost,
    mark_task_failed,
    record_usage,
    require_lease,
    stage_result,
    update_task_progress,
)
from voxpress.task_metrics import asr_usage, report_model_usage, usage_bundle

logger = logging.getLogger(__name__)
_DYNAMIC_LLM_CONCURRENCY_MAX = 20


class CreatorStoppedDuringRun(RuntimeError):
    pass


@dataclass(slots=True)
class StageSpec:
    name: str
    concurrency: int


class StageConcurrencyResolver:
    def __init__(self) -> None:
        self._cached_llm_override: int | None = None
        self._checked_at = 0.0

    async def get(self, stage: str, fallback: int) -> int:
        if stage not in {"organize", "correct"}:
            return fallback
        now = time.monotonic()
        if now - self._checked_at < 2.0:
            return self._resolve_limit(fallback)
        async with session_scope() as s:
            row = await s.get(SettingEntry, "llm")
        value = (row.value or {}).get("concurrency") if row else None
        if isinstance(value, int):
            self._cached_llm_override = max(1, min(_DYNAMIC_LLM_CONCURRENCY_MAX, value))
        else:
            self._cached_llm_override = None
        self._checked_at = now
        return self._resolve_limit(fallback)

    def _resolve_limit(self, fallback: int) -> int:
        if isinstance(self._cached_llm_override, int):
            return self._cached_llm_override
        return fallback


class LeaseHeartbeater:
    def __init__(self, task_id: UUID, lease_owner: str) -> None:
        self.task_id = task_id
        self.lease_owner = lease_owner
        self._task: asyncio.Task | None = None
        self.lost = asyncio.Event()

    async def __aenter__(self) -> LeaseHeartbeater:
        self._task = asyncio.create_task(self._run(), name=f"lease-heartbeat:{self.task_id}")
        return self

    async def __aexit__(self, *_exc_info) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(min(settings.task_heartbeat_seconds, settings.task_lease_seconds / 3))
            alive = await heartbeat(self.task_id, lease_owner=self.lease_owner)
            if not alive:
                self.lost.set()
                return


async def _check_claim(task_id: UUID, lease_owner: str, stage: str) -> None:
    async with session_scope() as s:
        task = await require_lease(s, task_id, lease_owner, stage)
        if is_local(task.video_id, task.source_url):
            await local_stage(s, task.video_id, stage, enqueue=False)
        if task.creator_id is None:
            return
        creator = await s.get(Creator, task.creator_id)
        if creator is None or creator.processing_stopped_at is None:
            return
        detail = f"来源已暂停同步 · {creator.name}"
    await cancel_task_record(task_id, detail=detail, lease_owner=lease_owner)
    raise CreatorStoppedDuringRun(detail)


def _download_stage_labels(platform: str) -> tuple[str, str, str]:
    if platform == "youtube":
        return ("youtube", "yt-dlp metadata", "yt-dlp 读取 YouTube 元信息")
    return ("douyin", "douyin-web", "Douyin Web API 读取视频并抽取音频")


async def _process_download(task_id: UUID, lease_owner: str) -> None:
    platform = await runner.task_platform(task_id)
    provider, model, start_detail = _download_stage_labels(platform)
    await update_task_progress(
        task_id,
        lease_owner=lease_owner,
        stage="download",
        provider=provider,
        model=model,
        progress=5,
        detail=start_detail,
    )
    meta = await runner.download_stage(task_id)
    await _check_claim(task_id, lease_owner, "download")
    detail = "元信息读取完成" if meta.platform == "youtube" else "下载完成 · 已抽取音频"
    if meta.audio_object_key:
        detail = f"{detail} · 已归档音频"
    async with stage_result(
        task_id,
        lease_owner,
        "download",
        next_stage="transcribe",
        progress=40,
        detail=detail,
    ) as (s, task):
        await runner.save_extraction(s, task, meta)


async def _process_transcribe(task_id: UUID, lease_owner: str, hb: LeaseHeartbeater) -> None:
    model = await runner.current_whisper_model()
    language = await runner.current_whisper_language()
    provider = "stub" if settings.pipeline == "stub" else "dashscope"
    await update_task_progress(
        task_id,
        lease_owner=lease_owner,
        stage="transcribe",
        provider=provider,
        model=model,
        progress=45,
        detail=await runner.current_whisper_label(),
    )
    transcript = await runner.transcribe_inline(task_id, lease_owner)
    if hb.lost.is_set():
        raise LeaseLost(f"task {task_id} lost lease while transcribing")
    if transcript.source == "youtube_subtitle":
        provider, model = "youtube", "youtube_subtitle"
    elif transcript.asr_model:
        # The original submission already owns the provider usage checkpoint.
        model, language = transcript.asr_model, transcript.asr_language
    elif provider == "dashscope":
        usage = asr_usage(model, duration_sec=await runner.task_duration_sec(task_id))
        await record_usage(task_id, lease_owner, "transcribe", usage)
    prompt = transcript.asr_prompt
    if provider != "youtube" and not transcript.asr_model:
        prompt = await runner.build_initial_prompt(task_id)
    correct = await runner.auto_correct_enabled()
    detail = _transcribe_done_detail(transcript)
    async with stage_result(
        task_id,
        lease_owner,
        "transcribe",
        next_stage="correct" if correct else "organize",
        progress=58 if correct else 68,
        provider=provider,
        model=model,
        detail=detail if correct else f"{detail} · 跳过纠错",
    ) as (s, task):
        await runner.save_transcript_stage(
            s,
            task,
            transcript,
            initial_prompt_used=prompt,
            whisper_model=model,
            whisper_language=language,
            skip_correction=not correct,
        )


def _transcribe_done_detail(transcript) -> str:
    source = getattr(transcript, "source", "audio")
    if source == "youtube_subtitle":
        return f"YouTube 字幕转写完成 · {len(transcript.segments)} 段"
    if source == "youtube_audio_fallback":
        return f"YouTube 音频转写完成 · {len(transcript.segments)} 段"
    return f"转写完成 · {len(transcript.segments)} 段"


async def _model_stage(task_id: UUID, lease_owner: str, stage: str, process) -> dict:
    recorded = False

    async def checkpoint(usage: dict) -> None:
        nonlocal recorded
        await record_usage(task_id, lease_owner, stage, usage)
        recorded = True

    with report_model_usage(checkpoint):
        result = await process(task_id)
    # Backends without per-call reporting may return an aggregate instead.
    if not recorded and result.get("_usage"):
        await checkpoint(result["_usage"])
    elif not recorded and settings.pipeline == "real":
        await checkpoint(usage_bundle(cost_pending=True))
    return result


async def _process_correct(task_id: UUID, lease_owner: str) -> None:
    model = await runner.current_corrector_model()
    await update_task_progress(
        task_id,
        lease_owner=lease_owner,
        stage="correct",
        provider="stub" if settings.pipeline == "stub" else "dashscope",
        model=model,
        progress=62,
        detail=await runner.current_corrector_label(),
    )
    result = await _model_stage(task_id, lease_owner, "correct", runner.correct_stage)
    corrections = result.get("corrections") or []
    status = str(result.get("correction_status") or "ok")
    async with stage_result(
        task_id,
        lease_owner,
        "correct",
        next_stage="organize",
        progress=72,
        model=str(result.get("corrector_model") or model),
        detail=f"纠错完成 · {len(corrections)} 处修正"
        if status == "ok"
        else "纠错跳过 · 已降级原稿",
        error=None if status in {"ok", "skipped"} else "已降级使用原始逐字稿",
    ) as (s, task):
        await runner.save_correction(s, task, result)


async def _process_organize(task_id: UUID, lease_owner: str) -> None:
    model = await runner.current_llm_model()
    await update_task_progress(
        task_id,
        lease_owner=lease_owner,
        stage="organize",
        provider="stub" if settings.pipeline == "stub" else "dashscope",
        model=model,
        progress=78,
        detail=await runner.current_llm_label(),
    )
    organized = await _model_stage(task_id, lease_owner, "organize", runner.organize_stage)
    async with stage_result(
        task_id,
        lease_owner,
        "organize",
        next_stage="save",
        progress=92,
        model=str(organized.get("_primary_model") or model),
        detail="整理完成",
    ) as (s, task):
        artifact = await s.get(TaskArtifact, task.id)
        if artifact is None:
            artifact = TaskArtifact(task_id=task.id)
            s.add(artifact)
        artifact.organized = organized


async def _process_save(task_id: UUID, lease_owner: str) -> None:
    await update_task_progress(
        task_id,
        lease_owner=lease_owner,
        stage="save",
        provider="database",
        model=None,
        progress=92,
        detail="写入数据库",
    )
    async with stage_result(
        task_id,
        lease_owner,
        "save",
        next_stage=None,
        progress=100,
        detail="完成",
    ) as (s, task):
        artifact = await s.get(TaskArtifact, task.id)
        if not artifact or not artifact.organized:
            raise RuntimeError("任务中间产物缺失，无法保存文章")
        task.article_id = await runner.save_stage(s, task, organized=artifact.organized)
        await s.delete(artifact)


async def _run_claimed_task(stage: str, task_id: UUID, lease_owner: str) -> None:
    try:
        async with LeaseHeartbeater(task_id, lease_owner) as hb:
            await _check_claim(task_id, lease_owner, stage)
            if stage == "download":
                with attempt_media_scope(settings.tenant_audio_dir, settings.tenant_video_dir):
                    await _process_download(task_id, lease_owner)
            elif stage == "transcribe":
                with attempt_media_scope(settings.tenant_audio_dir, settings.tenant_video_dir):
                    await _process_transcribe(task_id, lease_owner, hb)
            elif stage == "correct":
                await _process_correct(task_id, lease_owner)
            elif stage == "organize":
                await _process_organize(task_id, lease_owner)
            elif stage == "save":
                await _process_save(task_id, lease_owner)
            else:
                raise RuntimeError(f"unknown stage {stage}")
    except LeaseLost:
        logger.info("task %s lease lost at stage %s", task_id, stage)
    except CreatorStoppedDuringRun:
        logger.info("task %s canceled because creator is stopped", task_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception("task %s failed at stage %s", task_id, stage)
        code, retryable = _failure_policy(stage, exc)
        await mark_task_failed(
            task_id, lease_owner=lease_owner, error=str(exc) or type(exc).__name__,
            retryable=retryable, failure_code=code,
        )


def _failure_policy(stage: str, exc: Exception) -> tuple[str | None, bool]:
    # Unstructured messages are for display only. Never replay an ambiguous POST.
    if isinstance(exc, ScrapeError) and exc.issue:
        code = douyin_category(exc.issue)
        return code, stage == "download" and code in TRANSIENT_DOWNLOAD
    if stage == "download":
        if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            return "timeout", True
        if isinstance(exc, httpx.NetworkError):
            return "network", True
    if stage == "transcribe":
        if isinstance(exc, ResumeAsr):
            return ("model_timeout" if "超时" in str(exc) else "poll"), True
        if isinstance(exc, AsrJobFailed):
            return exc.category, exc.retryable
    return None, False


async def _run_with_origin(stage, claimed):
    with tenant_scope(require_tenant(), claimed.origin_request_id):
        await _run_claimed_task(stage, claimed.id, claimed.lease_owner)


async def _stage_loop(
    spec: StageSpec,
    *,
    worker_name: str,
    stop: asyncio.Event,
    capacity: asyncio.Semaphore | None = None,
) -> None:
    active: set[asyncio.Task] = set()
    resolver = StageConcurrencyResolver()
    while not stop.is_set():
        limit = await resolver.get(spec.name, spec.concurrency)
        while not stop.is_set() and len(active) < limit:
            if capacity is not None:
                if capacity.locked():
                    break
                await capacity.acquire()
            try:
                claimed = await claim_next_task(spec.name, worker_name=worker_name)
            except BaseException:
                if capacity is not None:
                    capacity.release()
                raise
            if claimed is None:
                if capacity is not None:
                    capacity.release()
                break
            task = asyncio.create_task(
                _run_with_origin(spec.name, claimed),
                name=f"{spec.name}:{claimed.id}",
            )
            active.add(task)

            def _done(t: asyncio.Task) -> None:
                active.discard(t)
                if capacity is not None:
                    capacity.release()

            task.add_done_callback(_done)
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.worker_poll_interval_ms / 1000)
        except asyncio.TimeoutError:
            pass
    if active:
        await asyncio.gather(*active, return_exceptions=True)


async def _run_tenant_worker(tenant, stop, specs, capacities):
    with tenant_scope(tenant):
        scheduler = CreatorRefreshScheduler()
        await scheduler.start()
        try:
            async with asyncio.TaskGroup() as group:
                for spec in specs:
                    group.create_task(
                        _stage_loop(
                            spec,
                            worker_name=f"worker:{tenant.id.hex}:{spec.name}",
                            stop=stop,
                            capacity=capacities[spec.name],
                        )
                    )
                await stop.wait()
        finally:
            await scheduler.stop()


async def run_worker() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    specs = [
        StageSpec(name="download", concurrency=settings.download_concurrency),
        StageSpec(name="transcribe", concurrency=settings.transcribe_concurrency),
        StageSpec(name="correct", concurrency=settings.correct_concurrency),
        StageSpec(name="organize", concurrency=settings.organize_concurrency),
        StageSpec(name="save", concurrency=settings.save_concurrency),
    ]
    capacities = {spec.name: asyncio.Semaphore(spec.concurrency) for spec in specs}
    running = {}
    last_prune = 0.0
    try:
        while not stop.is_set():
            tenants = {tenant.id: tenant for tenant in await active_tenants()}
            for user_id, (event, task) in list(running.items()):
                if user_id not in tenants:
                    event.set()
                if task.done():
                    if not task.cancelled() and task.exception():
                        logger.error("Workspace worker exited: %s: %s", user_id, task.exception())
                    del running[user_id]
            for user_id, tenant in tenants.items():
                if user_id not in running:
                    event = asyncio.Event()
                    task = asyncio.create_task(
                        _run_tenant_worker(tenant, event, specs, capacities),
                        name=f"workspace:{user_id}",
                    )
                    running[user_id] = (event, task)
            if time.monotonic() - last_prune > 3600:
                await prune_auth_history()
                last_prune = time.monotonic()
            try:
                await asyncio.wait_for(stop.wait(), timeout=10)
            except asyncio.TimeoutError:
                pass
    finally:
        for event, _ in running.values():
            event.set()
        await asyncio.gather(*(task for _, task in running.values()), return_exceptions=True)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s :: %(message)s"
    )
    # HTTPX logs the complete URL, including temporary OSS signatures, at INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
