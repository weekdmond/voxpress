from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from voxpress.config import settings as app_settings
from voxpress.db import session_scope
from voxpress.models import SettingEntry
from voxpress.tenancy import current_tenant
from voxpress.prompts import (
    DEFAULT_BACKGROUND_NOTES_TEMPLATE,
    DEFAULT_ORGANIZER_TEMPLATE,
    DEFAULT_PROMPT_VERSION,
)
from voxpress.topic_taxonomy import (
    normalize_synonyms,
    normalize_taxonomy_nodes,
    topic_paths,
)


def _legacy_default(name: str):
    # Environment credentials are only used by the one-time legacy adoption CLI.
    # An authenticated account must explicitly configure its own credentials.
    return getattr(app_settings, name) if current_tenant() is None else None


def _clean_str(value: Any) -> str:
    return str(value or "").strip()


def _coalesce_str(primary: Any, fallback: Any) -> str:
    return _clean_str(primary) or _clean_str(fallback)


def _normalize_oss_endpoint(*, endpoint: str, region: str) -> str:
    if not endpoint and region:
        endpoint = f"oss-{region}.aliyuncs.com"
    if not endpoint:
        return ""
    if endpoint.startswith(("http://", "https://")):
        return endpoint.rstrip("/")
    return f"https://{endpoint.rstrip('/')}"


def asr_oss_region(api_base_url: str) -> str | None:
    """Only known DashScope endpoints can select a staging region."""
    try:
        url = urlsplit(api_base_url)
    except ValueError:
        return None
    if url.scheme != "https":
        return None
    return {
        "dashscope.aliyuncs.com": "cn-beijing",
        "dashscope-intl.aliyuncs.com": "ap-southeast-1",
    }.get(url.netloc.lower())


@dataclass(slots=True)
class DashScopeRuntimeSettings:
    api_key: str
    base_url: str

    @property
    def enabled(self) -> bool:
        return bool(self.api_key and self.base_url)

    @property
    def chat_base_url(self) -> str:
        return self.base_url.rstrip("/")

    @property
    def api_base_url(self) -> str:
        base = self.chat_base_url
        if base.endswith("/compatible-mode/v1"):
            return f"{base[:-len('/compatible-mode/v1')]}/api/v1"
        if "/compatible-mode/" in base:
            return base.replace("/compatible-mode/", "/api/", 1)
        return f"{base}/api/v1"


@dataclass(slots=True)
class OssRuntimeSettings:
    region: str
    endpoint: str
    bucket: str
    access_key_id: str
    access_key_secret: str
    sign_expires_sec: int
    asr_bucket: str = ""

    @property
    def enabled(self) -> bool:
        return bool(
            self.bucket and self.endpoint and self.access_key_id and self.access_key_secret
        )


@dataclass(slots=True)
class PromptRuntimeSettings:
    version: str
    organizer_template: str
    background_notes_template: str


@dataclass(slots=True)
class TopicTaxonomyRuntimeSettings:
    version: str
    taxonomy: list[dict[str, Any]]
    synonyms: dict[str, str]

    @property
    def paths(self) -> list[str]:
        return topic_paths(self.taxonomy)


def build_dashscope_runtime_settings(
    value: Mapping[str, Any] | None,
) -> DashScopeRuntimeSettings:
    raw = dict(value or {})
    return DashScopeRuntimeSettings(
        api_key=_coalesce_str(raw.get("api_key"), _legacy_default('dashscope_api_key')),
        base_url=_coalesce_str(raw.get("base_url"), app_settings.dashscope_compatible_base_url),
    )


def build_oss_runtime_settings(
    value: Mapping[str, Any] | None,
) -> OssRuntimeSettings:
    raw = dict(value or {})
    region = _coalesce_str(raw.get("region"), _legacy_default('oss_region'))
    raw_endpoint = _coalesce_str(raw.get("endpoint"), _legacy_default('oss_endpoint'))
    return OssRuntimeSettings(
        region=region,
        endpoint=_normalize_oss_endpoint(endpoint=raw_endpoint, region=region),
        bucket=_coalesce_str(raw.get("bucket"), _legacy_default('oss_bucket')),
        access_key_id=_coalesce_str(raw.get("access_key_id"), _legacy_default('oss_access_key_id')),
        access_key_secret=_coalesce_str(
            raw.get("access_key_secret"), _legacy_default('oss_access_key_secret')
        ),
        sign_expires_sec=app_settings.oss_sign_expires_sec,
        asr_bucket=_clean_str(raw.get("asr_bucket")),
    )


def build_prompt_runtime_settings(
    value: Mapping[str, Any] | None,
) -> PromptRuntimeSettings:
    raw = dict(value or {})
    return PromptRuntimeSettings(
        version=_coalesce_str(raw.get("version"), DEFAULT_PROMPT_VERSION),
        organizer_template=_coalesce_str(raw.get("template"), DEFAULT_ORGANIZER_TEMPLATE),
        background_notes_template=_coalesce_str(
            raw.get("background_notes_template"),
            DEFAULT_BACKGROUND_NOTES_TEMPLATE,
        ),
    )


def build_topic_taxonomy_runtime_settings(
    value: Mapping[str, Any] | None,
) -> TopicTaxonomyRuntimeSettings:
    raw = dict(value or {})
    taxonomy = normalize_taxonomy_nodes(raw.get("taxonomy"))
    paths = topic_paths(taxonomy)
    return TopicTaxonomyRuntimeSettings(
        version=_coalesce_str(raw.get("version"), "v1"),
        taxonomy=taxonomy,
        synonyms=normalize_synonyms(raw.get("synonyms"), allowed_paths=paths),
    )


async def load_setting_value(
    key: str,
    *,
    session: AsyncSession | None = None,
) -> dict[str, Any] | None:
    if session is not None:
        row = await session.get(SettingEntry, key)
        return dict(row.value) if row else None

    async with session_scope() as s:
        row = await s.get(SettingEntry, key)
        return dict(row.value) if row else None


async def load_dashscope_runtime_settings(
    *,
    session: AsyncSession | None = None,
) -> DashScopeRuntimeSettings:
    return build_dashscope_runtime_settings(await load_setting_value("dashscope", session=session))


async def load_oss_runtime_settings(
    *,
    session: AsyncSession | None = None,
) -> OssRuntimeSettings:
    return build_oss_runtime_settings(await load_setting_value("oss", session=session))


async def load_prompt_runtime_settings(
    *,
    session: AsyncSession | None = None,
) -> PromptRuntimeSettings:
    return build_prompt_runtime_settings(await load_setting_value("prompt", session=session))


async def load_topic_taxonomy_runtime_settings(
    *,
    session: AsyncSession | None = None,
) -> TopicTaxonomyRuntimeSettings:
    return build_topic_taxonomy_runtime_settings(
        await load_setting_value("topic_taxonomy", session=session)
    )
