from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from dataclasses import dataclass
from uuid import UUID

from voxpress.config import settings
from voxpress.creator_refresh import CreatorRefreshScheduler
from voxpress.auth import active_tenants, prune_auth_history
from voxpress.tenancy import tenant_scope, require_tenant
from voxpress.db import session_scope
from voxpress.models import Creator, SettingEntry, Task
from voxpress.pipeline import runner
from voxpress.task_store import (
    cancel_task as cancel_task_record,
    claim_next_task,
    clear_artifact,
    finish_stage_run,
    heartbeat,
    load_artifact,
    mark_task_done,
    mark_task_failed,
    queue_next_stage,
    save_organized_artifact,
    start_stage_run,
    update_task_progress,
)
from voxpress.task_metrics import asr_usage

logger = logging.getLogger(__name__)
_DYNAMIC_LLM_CONCURRENCY_MAX = 20


class LeaseLost(RuntimeError):
    pass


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
            await asyncio.sleep(settings.task_heartbeat_seconds)
            alive = await heartbeat(self.task_id, lease_owner=self.lease_owner)
            if not alive:
                self.lost.set()
                return


async def _ensure_progress(task_id: UUID, lease_owner: str, **kwargs) -> None:
    ok = await update_task_progress(task_id, lease_owner=lease_owner, **kwargs)
    if not ok:
        raise LeaseLost(f"task {task_id} lost lease before progress update")


async def _cancel_if_creator_stopped(task_id: UUID) -> None:
    async with session_scope() as s:
        task = await s.get(Task, task_id)
        if task is None or task.creator_id is None:
            return
        creator = await s.get(Creator, task.creator_id)
        if creator is None or creator.processing_stopped_at is None:
            return
        detail = f"来源已暂停同步 · {creator.name}"
    await cancel_task_record(task_id, detail=detail)
    raise CreatorStoppedDuringRun(detail)


async def _advance(
    task_id: UUID, lease_owner: str, *, stage: str, progress: int, detail: str
) -> None:
    ok = await queue_next_stage(
        task_id,
        lease_owner=lease_owner,
        next_stage=stage,
        progress=progress,
        detail=detail,
    )
    if not ok:
        raise LeaseLost(f"task {task_id} lost lease before stage transition")


async def _complete(task_id: UUID, lease_owner: str, article_id) -> None:
    ok = await mark_task_done(task_id, lease_owner=lease_owner, article_id=article_id)
    if not ok:
        raise LeaseLost(f"task {task_id} lost lease before completion")


def _download_stage_labels(platform: str) -> tuple[str, str, str]:
    if platform == "youtube":
        return ("youtube", "yt-dlp metadata", "yt-dlp 读取 YouTube 元信息")
    return ("douyin", "douyin-web", "Douyin Web API 读取视频并抽取音频")


async def _process_download(task_id: UUID, lease_owner: str) -> None:
    platform = await runner.task_platform(task_id)
    provider, model, start_detail = _download_stage_labels(platform)
    await start_stage_run(
        task_id,
        lease_owner=lease_owner,
        stage="download",
        provider=provider,
        model=model,
        detail=start_detail,
    )
    await _ensure_progress(task_id, lease_owner, progress=5, detail=start_detail, eta_sec=None)
    meta = await runner.download_stage(task_id)
    await _cancel_if_creator_stopped(task_id)
    detail = "元信息读取完成" if meta.platform == "youtube" else "下载完成 · 已抽取音频"
    if meta.audio_object_key:
        detail = f"{detail} · 已归档音频"
    await finish_stage_run(
        task_id,
        lease_owner=lease_owner,
        stage="download",
        status="done",
        provider=provider,
        model=model,
        detail=detail,
    )
    await _advance(task_id, lease_owner, stage="transcribe", progress=40, detail=detail)


async def _process_transcribe(task_id: UUID, lease_owner: str, hb: LeaseHeartbeater) -> None:
    whisper_model = await runner.current_whisper_model()
    whisper_language = await runner.current_whisper_language()
    await start_stage_run(
        task_id,
        lease_owner=lease_owner,
        stage="transcribe",
        provider="dashscope",
        model=whisper_model,
        detail=await runner.current_whisper_label(),
    )
    await _ensure_progress(
        task_id,
        lease_owner,
        progress=45,
        detail=await runner.current_whisper_label(),
        eta_sec=None,
    )
    transcript = await runner.transcribe_inline(task_id)
    if hb.lost.is_set():
        raise LeaseLost(f"task {task_id} lost lease while transcribing")
    initial_prompt_used = await runner.build_initial_prompt(task_id)
    await runner.save_transcript_stage(
        task_id,
        transcript,
        initial_prompt_used=initial_prompt_used,
        whisper_model=whisper_model,
        whisper_language=whisper_language,
    )
    usage = asr_usage(whisper_model, duration_sec=await runner.task_duration_sec(task_id))
    done_detail = _transcribe_done_detail(transcript)
    await finish_stage_run(
        task_id,
        lease_owner=lease_owner,
        stage="transcribe",
        status="done",
        provider="dashscope",
        model=whisper_model,
        detail=done_detail,
        input_tokens=int(usage["input_tokens"]),
        output_tokens=int(usage["output_tokens"]),
        total_tokens=int(usage["total_tokens"]),
        cost_cny=float(usage["cost_cny"]),
    )
    if not await runner.auto_correct_enabled():
        await runner.mark_correct_skipped(task_id)
        await _advance(
            task_id,
            lease_owner,
            stage="organize",
            progress=68,
            detail=f"{done_detail} · 跳过纠错",
        )
        return
    await _advance(
        task_id,
        lease_owner,
        stage="correct",
        progress=58,
        detail=done_detail,
    )


def _transcribe_done_detail(transcript) -> str:
    source = getattr(transcript, "source", "audio")
    if source == "youtube_subtitle":
        return f"YouTube 字幕转写完成 · {len(transcript.segments)} 段"
    if source == "youtube_audio_fallback":
        return f"YouTube 无字幕，音频转写完成 · {len(transcript.segments)} 段"
    return f"转写完成 · {len(transcript.segments)} 段"


async def _process_correct(task_id: UUID, lease_owner: str) -> None:
    corrector_model = await runner.current_corrector_model()
    await start_stage_run(
        task_id,
        lease_owner=lease_owner,
        stage="correct",
        provider="dashscope",
        model=corrector_model,
        detail=await runner.current_corrector_label(),
    )
    await _ensure_progress(
        task_id,
        lease_owner,
        progress=62,
        detail=await runner.current_corrector_label(),
        eta_sec=None,
    )
    result = await runner.correct_stage(task_id)
    corrections = result.get("corrections") or []
    status = str(result.get("correction_status") or "ok")
    usage = result.get("_usage") or {}
    await finish_stage_run(
        task_id,
        lease_owner=lease_owner,
        stage="correct",
        status="done" if status in {"ok", "skipped"} else "failed",
        provider="dashscope",
        model=str(result.get("corrector_model") or corrector_model),
        detail=(
            f"纠错完成 · {len(corrections)} 处修正" if status == "ok" else "纠错跳过 · 已降级原稿"
        ),
        error=None if status in {"ok", "skipped"} else "已降级使用原始逐字稿",
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        total_tokens=int(usage.get("total_tokens") or 0),
        cost_cny=float(usage.get("cost_cny") or 0.0),
    )
    await _advance(
        task_id,
        lease_owner,
        stage="organize",
        progress=72,
        detail=(
            f"纠错完成 · {len(corrections)} 处修正" if status == "ok" else "纠错跳过 · 已降级原稿"
        ),
    )


async def _process_organize(task_id: UUID, lease_owner: str) -> None:
    llm_model = await runner.current_llm_model()
    await start_stage_run(
        task_id,
        lease_owner=lease_owner,
        stage="organize",
        provider="dashscope",
        model=llm_model,
        detail=await runner.current_llm_label(),
    )
    await _ensure_progress(
        task_id,
        lease_owner,
        progress=78,
        detail=await runner.current_llm_label(),
        eta_sec=None,
    )
    organized = await runner.organize_stage(task_id)
    await save_organized_artifact(task_id, organized)
    usage = organized.get("_usage") or {}
    await finish_stage_run(
        task_id,
        lease_owner=lease_owner,
        stage="organize",
        status="done",
        provider="dashscope",
        model=str(organized.get("_primary_model") or llm_model),
        detail="整理完成",
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        total_tokens=int(usage.get("total_tokens") or 0),
        cost_cny=float(usage.get("cost_cny") or 0.0),
    )
    await _advance(task_id, lease_owner, stage="save", progress=92, detail="整理完成")


async def _process_save(task_id: UUID, lease_owner: str) -> None:
    await start_stage_run(
        task_id,
        lease_owner=lease_owner,
        stage="save",
        provider="database",
        model=None,
        detail="写入数据库",
    )
    artifact = await load_artifact(task_id)
    if not artifact.organized:
        raise RuntimeError("任务中间产物缺失，无法保存文章")
    await _ensure_progress(task_id, lease_owner, progress=92, detail="写入数据库", eta_sec=None)
    article_id = await runner.save_stage(task_id, organized=artifact.organized)
    await clear_artifact(task_id)
    await finish_stage_run(
        task_id,
        lease_owner=lease_owner,
        stage="save",
        status="done",
        provider="database",
        detail="写入数据库",
    )
    await _complete(task_id, lease_owner, article_id)


async def _run_claimed_task(stage: str, task_id: UUID, lease_owner: str) -> None:
    try:
        async with LeaseHeartbeater(task_id, lease_owner) as hb:
            await _cancel_if_creator_stopped(task_id)
            if stage == "download":
                await _process_download(task_id, lease_owner)
            elif stage == "transcribe":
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
        await mark_task_failed(task_id, lease_owner=lease_owner, error=str(exc))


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
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
