from __future__ import annotations

import logging

from fastapi import APIRouter, Query
from fastapi.responses import RedirectResponse, Response

from voxpress.media_store import MediaStoreError, media_store
from voxpress.remote_image import fetch_image, image_url

router = APIRouter(prefix="/api/media", tags=["media"])
logger = logging.getLogger(__name__)


@router.get("")
async def proxy_media(url: str = Query(min_length=1)) -> Response:
    image_url(url)
    if await media_store.is_enabled():
        try:
            object_key = await media_store.cache_remote_image(url)
            if object_key:
                signed = await media_store.sign_url(object_key)
                return RedirectResponse(signed, status_code=307)
        except MediaStoreError:
            logger.warning("media cache to oss failed", exc_info=True)

    body, mime = await fetch_image(url)
    return Response(
        content=body,
        media_type=mime,
        headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
    )
