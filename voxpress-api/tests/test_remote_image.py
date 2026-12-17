import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from voxpress import remote_image
from voxpress.errors import InvalidUrl
from voxpress.media_store import OssMediaStore
from voxpress.remote_image import MediaFetchFailed
from voxpress.routers import media
from voxpress.tenancy import Tenant, tenant_scope

URL = "https://p3.douyinpic.com/a.jpg?signature=abc"
JPEG = b"\xff\xd8\xff\xdb1234"


@pytest.fixture
async def routes(monkeypatch):
    bucket = Mock()
    bucket.object_exists.return_value = False
    store = OssMediaStore()
    store._config.bucket = "test"
    store._config.endpoint = "test"
    store._config.access_key_id = "test"
    store._config.access_key_secret = "test"
    monkeypatch.setattr(store, "refresh", AsyncMock(return_value=store._config))
    monkeypatch.setattr(store, "_client", lambda: bucket)
    monkeypatch.setattr(media.media_store, "is_enabled", AsyncMock(return_value=False))
    resolver = AsyncMock(return_value=[(0, 0, 0, "", ("1.1.1.1", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    calls = []
    responses = []

    def send(request):
        calls.append(request)
        return responses.pop(0)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(send), **kw)
    )
    with tenant_scope(Tenant(uuid4(), "alice")):
        yield store, bucket, resolver, calls, responses


@pytest.mark.parametrize(
    "url",
    [
        "https://douyinpic.com.example.org/a",
        "https://notdouyinpic.com/a",
        "file://douyinpic.com/a",
        "https://user:secret@douyinpic.com/a",
        "https://douyinpic.com:8000/a",
        "https://douyinpic.com@127.0.0.1/a",
        "http://[::1]/a",
        "http://p3.douyinpic.com:bad/a",
    ],
)
async def test_invalid_targets_rejected_before_dns_or_cache(routes, url):
    store, bucket, resolver, calls, _ = routes
    for fetch in (media.proxy_media, store.cache_remote_image):
        with pytest.raises(InvalidUrl):
            await fetch(url)
    resolver.assert_not_called()
    bucket.object_exists.assert_not_called()
    assert not calls


@pytest.mark.parametrize("ip", ["127.0.0.1", "169.254.169.254", "10.0.0.2", "::1", "ff02::1"])
async def test_reject_even_one_nonpublic_dns_answer(routes, ip):
    store, bucket, resolver, calls, _ = routes
    resolver.return_value.append((0, 0, 0, "", (ip, 443)))
    for fetch in (media.proxy_media, store.cache_remote_image):
        with pytest.raises(InvalidUrl):
            await fetch(URL)
    bucket.put_object.assert_not_called()
    assert not calls


class Chunks(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield JPEG
        yield JPEG
        raise AssertionError("reader should stop immediately after exceeding the limit")


@pytest.mark.parametrize(
    "status,headers,body",
    [
        (302, {"location": "http://127.0.0.1/private"}, JPEG),
        (200, {"content-length": "99"}, JPEG),
        (200, {"content-length": "NaN"}, JPEG),
        (200, {"content-type": "image/svg+xml"}, b"<svg/>"),
        (200, {}, b"<html>"),
        (200, {"content-encoding": "gzip"}, None),
        (200, {}, None),
    ],
)
async def test_both_paths_reject_redirects_and_unsafe_content(
    routes, monkeypatch, status, headers, body
):
    store, bucket, _, calls, responses = routes
    monkeypatch.setattr(remote_image, "MAX_IMAGE_BYTES", len(JPEG))
    for fetch in (media.proxy_media, store.cache_remote_image):
        responses.append(
            httpx.Response(
                status,
                headers={"content-type": "image/jpeg", **headers},
                **({"stream": Chunks()} if body is None else {"content": body}),
            )
        )
        with pytest.raises(MediaFetchFailed):
            await fetch(URL)
    assert len(calls) == 2
    bucket.put_object.assert_not_called()


async def test_pin_address_retain_tls_name_and_cache_only_checked_images(routes, monkeypatch):
    store, bucket, resolver, calls, responses = routes
    monkeypatch.setattr(remote_image, "MAX_IMAGE_BYTES", len(JPEG))
    responses.extend(
        httpx.Response(200, headers={"content-type": "image/jpeg"}, content=JPEG) for _ in range(2)
    )
    result = await media.proxy_media(URL)
    assert result.body == JPEG and result.media_type == "image/jpeg"
    key = await store.cache_remote_image(URL)
    assert key.startswith("tenants/") and "/images/v2/p3.douyinpic.com/" in key
    assert bucket.put_object.call_args.args == (key, JPEG)
    bucket.object_exists.return_value = True
    assert await store.cache_remote_image(URL) == key
    assert resolver.await_count == len(calls) == 2
    for request in calls:
        assert request.url.host == "1.1.1.1"
        assert request.headers["host"] == request.extensions["sni_hostname"] == "p3.douyinpic.com"
        assert request.url.query == b"signature=abc"


async def test_concurrent_upload_does_not_replace_existing_archive(routes, tmp_path):
    import oss2

    store, bucket, _, _, _ = routes
    path = tmp_path / "audio.m4a"
    path.write_bytes(b"old")
    bucket.put_object_from_file.side_effect = oss2.exceptions.ServerError(
        409,
        {},
        b"",
        {"Code": "FileAlreadyExists"},
    )
    from voxpress.media_store import audio_object_key

    key = audio_object_key("same-video", path)
    assert await store.upload_file(path, object_key=key) == key
    assert (
        bucket.put_object_from_file.call_args.kwargs["headers"]["x-oss-forbid-overwrite"] == "true"
    )
