from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
from pathlib import Path

import oss2

from voxpress.remote_image import fetch_image, image_url
from voxpress.tenancy import current_user_id, object_key_prefix

from voxpress.runtime_settings import (
    OssRuntimeSettings,
    build_oss_runtime_settings,
    load_oss_runtime_settings,
)

logger = logging.getLogger(__name__)


class MediaStoreError(RuntimeError):
    pass


def _guess_content_type(path: Path) -> str:
    content_type, _ = mimetypes.guess_type(path.name)
    return content_type or "application/octet-stream"


class OssMediaStore:
    def __init__(self) -> None:
        self._config = build_oss_runtime_settings(None)
        self._config_signature = self._signature_for(self._config)
        self._bucket: oss2.Bucket | None = None

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    @staticmethod
    def _signature_for(config: OssRuntimeSettings) -> tuple[str, str, str, str]:
        return (
            config.endpoint,
            config.bucket,
            config.access_key_id,
            config.access_key_secret,
        )

    def _apply_config(self, config: OssRuntimeSettings) -> None:
        signature = self._signature_for(config)
        if signature != self._config_signature:
            self._bucket = None
            self._config_signature = signature
        self._config = config

    async def refresh(self) -> OssRuntimeSettings:
        config = await load_oss_runtime_settings()
        self._apply_config(config)
        return config

    async def is_enabled(self) -> bool:
        return (await self.refresh()).enabled

    def _client(self) -> oss2.Bucket:
        if not self.enabled:
            raise MediaStoreError("OSS 未配置")
        if self._bucket is None:
            auth = oss2.Auth(self._config.access_key_id, self._config.access_key_secret)
            self._bucket = oss2.Bucket(auth, self._config.endpoint, self._config.bucket)
        return self._bucket

    async def sign_url(self, object_key: str) -> str:
        await self.refresh()
        bucket = self._client()
        return await asyncio.to_thread(
            bucket.sign_url,
            "GET",
            object_key,
            self._config.sign_expires_sec,
            slash_safe=True,
        )

    async def upload_file(self, path: Path, *, object_key: str) -> str | None:
        await self.refresh()
        if not self.enabled or not path.exists():
            return None
        bucket = self._client()
        exists = await asyncio.to_thread(bucket.object_exists, object_key)
        if not exists:
            headers = {
                "Content-Type": _guess_content_type(path),
                "Cache-Control": "private, max-age=31536000, immutable",
            }
            # An expired attempt can finish uploading after its replacement.
            # Make creation conditional at OSS as well as checking the cache.
            headers["x-oss-forbid-overwrite"] = "true"
            try:
                await asyncio.to_thread(
                    bucket.put_object_from_file,
                    object_key,
                    str(path),
                    headers=headers,
                )
            except oss2.exceptions.ServerError as exc:
                if exc.status != 409 or exc.code != "FileAlreadyExists":
                    raise
        return object_key

    async def has_object(self, object_key: str) -> bool:
        if not await self.is_enabled():
            return False
        try:
            return await asyncio.to_thread(self._client().object_exists, object_key)
        except oss2.exceptions.OssError as exc:
            raise MediaStoreError("无法检查归档媒体") from exc

    async def download_file(self, object_key: str, *, path: Path) -> Path:
        await self.refresh()
        bucket = self._client()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.unlink()
        try:
            await asyncio.to_thread(bucket.get_object_to_file, object_key, str(path))
        except Exception as e:  # noqa: BLE001
            raise MediaStoreError(f"下载 OSS 文件失败: {object_key}") from e
        return path

    async def cache_remote_image(self, source_url: str) -> str | None:
        host = image_url(source_url).host
        await self.refresh()
        if not self.enabled:
            return None
        bucket = self._client()
        digest = hashlib.sha256(source_url.encode("utf-8")).hexdigest()
        # Keep unchecked legacy cache entries out of the new path.
        object_key = f"{object_key_prefix()}douyin/images/v2/{host}/{digest}"
        if await asyncio.to_thread(bucket.object_exists, object_key):
            return object_key

        body, content_type = await fetch_image(source_url)
        headers = {
            "Content-Type": content_type,
            "Cache-Control": "private, max-age=31536000, immutable",
        }
        await asyncio.to_thread(bucket.put_object, object_key, body, headers=headers)
        return object_key


def video_object_key(video_id: str, path: Path, *, platform: str = "douyin") -> str:
    suffix = path.suffix.lower() or ".mp4"
    return f"{object_key_prefix()}{platform}/videos/{video_id}{suffix}"


def audio_object_key(video_id: str, path: Path, *, platform: str = "douyin") -> str:
    suffix = path.suffix.lower() or ".m4a"
    return f"{object_key_prefix()}{platform}/audio/{video_id}{suffix}"


class TenantMediaStore:
    def __init__(self):
        self._stores = {}

    def __getattr__(self, name):
        owner = current_user_id()
        if owner not in self._stores:
            self._stores[owner] = OssMediaStore()
        return getattr(self._stores[owner], name)


media_store = TenantMediaStore()
