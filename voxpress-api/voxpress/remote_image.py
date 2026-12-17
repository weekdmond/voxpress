"""Single download policy for the image proxy and its OSS cache."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket

import httpx

from voxpress.errors import ApiError, InvalidUrl

MAX_IMAGE_BYTES = 8 * 1024 * 1024
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_0) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.douyin.com/",
    "Accept-Encoding": "identity",
}


class MediaFetchFailed(ApiError):
    status_code = 502
    code = "media_fetch_failed"


def image_url(source: str) -> httpx.URL:
    try:
        url = httpx.URL(source)
        host = url.host
    except (httpx.InvalidURL, ValueError) as exc:
        raise InvalidUrl("无效图片地址") from exc
    if (
        url.scheme not in {"http", "https"}
        or url.userinfo
        or url.port is not None
        or url.fragment
        or not re.fullmatch(r"(?:[a-z0-9-]{1,63}\.)*douyinpic\.com", host)
    ):
        raise InvalidUrl("仅支持抖音图片地址")
    return url


async def _public_address(url: httpx.URL) -> str:
    records = await asyncio.get_running_loop().getaddrinfo(
        url.host,
        443 if url.scheme == "https" else 80,
        type=socket.SOCK_STREAM,
    )
    addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
        raise InvalidUrl("不支持的图片主机地址")
    # Connect to the address we checked, retaining the original Host and TLS identity.
    return str(min(addresses, key=lambda ip: ip.version))


def _matches_image(data: bytes, mime: str) -> bool:
    return {
        "image/jpeg": data.startswith(b"\xff\xd8\xff"),
        "image/png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/gif": data.startswith((b"GIF87a", b"GIF89a")),
        "image/webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP",
        "image/avif": data[4:12] in (b"ftypavif", b"ftypavis"),
    }.get(mime, False)


async def fetch_image(source: str) -> tuple[bytes, str]:
    url = image_url(source)
    try:
        async with (
            asyncio.timeout(12),
            httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                timeout=12,
            ) as client,
        ):
            address = await _public_address(url)
            async with client.stream(
                "GET",
                url.copy_with(host=address),
                headers={**_HEADERS, "Host": url.host},
                extensions={"sni_hostname": url.host},
            ) as response:
                if response.status_code != 200:
                    raise MediaFetchFailed("图片请求失败或发生重定向")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise MediaFetchFailed("不支持的图片编码")
                length = int(response.headers.get("content-length", "0"))
                if not 0 <= length <= MAX_IMAGE_BYTES:
                    raise MediaFetchFailed("图片大小超限")
                mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > MAX_IMAGE_BYTES:
                        raise MediaFetchFailed("图片大小超限")
                    body.extend(chunk)
                if not _matches_image(body, mime):
                    raise MediaFetchFailed("不支持的图片格式")
                return bytes(body), mime
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
        raise MediaFetchFailed("拉取远程图片失败") from exc
