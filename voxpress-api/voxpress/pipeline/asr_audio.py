"""Give DashScope a private, per-attempt input without modifying the archive."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import oss2

from voxpress.config import settings
from voxpress.media_store import MediaStoreError, media_store
from voxpress.runtime_settings import OssRuntimeSettings, asr_oss_region, load_oss_runtime_settings
from voxpress.tenancy import object_key_prefix, require_tenant

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AsrAudio:
    url: str = field(repr=False)
    temporary: tuple[oss2.Bucket, str] | None = field(default=None, repr=False)

    async def discard(self) -> None:
        if self.temporary:
            await asyncio.to_thread(_discard, *self.temporary)


def _discard(bucket: oss2.Bucket, key: str) -> None:
    try:
        bucket.delete_object(key)
    except Exception as exc:
        # The bucket lifecycle is the safety net. Cleanup must not invalidate a
        # successful transcript or cause another paid submission.
        logger.warning("ASR 临时音频清理失败，请检查桶生命周期 (%s)", type(exc).__name__)


def _check_expiry(bucket: oss2.Bucket, key: str, *, versioned: bool) -> None:
    # A signed URL expiring does not remove the object. Confirm cleanup also
    # covers a worker crash, a lost HTTP response and (if enabled) old versions.
    try:
        rules = bucket.get_bucket_lifecycle().rules
    except oss2.exceptions.NoSuchLifecycle:
        rules = []
    expires = False
    versions_expire = not versioned
    for rule in rules:
        if rule.status != "Enabled" or not key.startswith(rule.prefix or "") or rule.tagging:
            continue
        filters = rule.filter
        if filters and (
            filters.filter_not
            or filters.object_size_greater_than is not None
            or filters.object_size_less_than is not None
        ):
            continue
        if rule.expiration and rule.expiration.days:
            expires = True
        if (
            rule.noncurrent_version_expiration
            and rule.noncurrent_version_expiration.noncurrent_days
        ):
            versions_expire = True
    if not (expires and versions_expire):
        raise MediaStoreError("请为转写临时桶设置覆盖临时文件及其历史版本的按天过期规则")


def _stage(config: OssRuntimeSettings, region: str, path: Path, key: str) -> AsrAudio:
    size = path.stat().st_size
    if not size:
        raise MediaStoreError("转写音频为空")
    bucket = oss2.Bucket(
        oss2.AuthV4(config.access_key_id, config.access_key_secret),
        f"https://oss-{region}.aliyuncs.com",
        config.asr_bucket,
        region=region,
    )
    info = bucket.get_bucket_info()
    if info.location != f"oss-{region}" or info.acl.grant != oss2.BUCKET_ACL_PRIVATE:
        raise MediaStoreError(f"请使用 {region} 地域的私有转写临时桶")
    _check_expiry(bucket, key, versioned=info.versioning_status == "Enabled")
    uploaded = bucket.put_object_from_file(
        key,
        str(path),
        headers={
            "Content-Type": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            "Cache-Control": "private, no-store",
            "x-oss-forbid-overwrite": "true",
        },
    )
    # Only delete an object we know we created, never a conflicting key.
    try:
        head = bucket.head_object(key)
        if head.content_length != size or not uploaded.etag or head.etag != uploaded.etag:
            raise MediaStoreError("转写临时音频长度或 ETag 不一致，未提交百炼")
        ttl = max(config.sign_expires_sec, settings.dashscope_asr_timeout_sec + 300)
        url = bucket.sign_url("GET", key, ttl, slash_safe=True)
        return AsrAudio(url, (bucket, key))
    except Exception:
        _discard(bucket, key)
        raise


async def prepare_asr_audio(path: Path, archive_key: str, api_base_url: str) -> AsrAudio:
    require_tenant()
    if archive_key.startswith("tenants/") and not archive_key.startswith(object_key_prefix()):
        raise MediaStoreError("转写音频不属于当前工作区")
    config = await load_oss_runtime_settings()
    if not config.enabled:
        raise MediaStoreError("请先配置当前工作区的 OSS 凭证")
    if not config.asr_bucket:
        # Legacy archives can predate tenant prefixes. The key comes from the
        # workspace's own video record, never from the incoming request.
        return AsrAudio(await media_store.sign_url(archive_key))

    region = asr_oss_region(api_base_url)
    if not region or config.asr_bucket == config.bucket:
        raise MediaStoreError("请为百炼北京或新加坡接口配置独立的同地域转写临时桶")
    key = f"{object_key_prefix()}asr-temp/{uuid4().hex}{path.suffix.lower()}"
    try:
        return await asyncio.to_thread(_stage, config, region, path, key)
    except oss2.exceptions.OssError as exc:
        # SDK exceptions can contain signed requests or service response bodies.
        raise MediaStoreError(
            f"转写暂存失败，请检查 {region} 临时桶及读写权限（{type(exc).__name__}）"
        ) from None


async def discard_staged_audio(job: dict, api_base_url: str) -> None:
    """After lease recovery, only remove our own temporary object in its original bucket."""
    require_tenant()
    key = job.get("temp_key")
    if not key or not key.startswith(f"{object_key_prefix()}asr-temp/"):
        return
    try:
        config = await load_oss_runtime_settings()
        region = asr_oss_region(api_base_url)
        if (
            not region
            or not config.enabled
            or config.asr_bucket != job.get("temp_bucket")
            or not config.asr_bucket
            or config.asr_bucket == config.bucket
        ):
            return
        bucket = oss2.Bucket(
            oss2.AuthV4(config.access_key_id, config.access_key_secret),
            f"https://oss-{region}.aliyuncs.com",
            config.asr_bucket,
            region=region,
        )
        await asyncio.to_thread(_discard, bucket, key)
    except Exception:
        logger.warning("恢复转写后无法清理临时副本，等待桶生命周期清理")


async def prepare_speaker_audio(path: Path, archive_key: str, api_base_url: str) -> AsrAudio:
    """Diarization needs mono. Never upload the derived file over a video archive."""
    require_tenant()
    if not (await load_oss_runtime_settings()).asr_bucket:
        raise MediaStoreError("说话人分离需要配置独立的转写临时桶")
    mono = path.with_name(f"{uuid4().hex}.wav")
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-n",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(mono),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            if await asyncio.wait_for(proc.wait(), timeout=600):
                raise MediaStoreError("说话人分离的单声道音频转换失败")
        except (asyncio.CancelledError, TimeoutError) as exc:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            if isinstance(exc, TimeoutError):
                raise MediaStoreError("单声道音频转换超时，未提交百炼") from None
            raise
        audio = await prepare_asr_audio(mono, archive_key, api_base_url)
        if not audio.temporary:
            raise MediaStoreError("转写临时桶设置已变更，未提交说话人分离")
        return audio
    finally:
        mono.unlink(missing_ok=True)
