from __future__ import annotations

import logging
import secrets
from uuid import uuid4

from starlette.datastructures import QueryParams
from starlette.requests import Request
from starlette.responses import JSONResponse

from voxpress.auth import cookie_name, identify, start_audit, finish_audit
from voxpress.article_reading import READ_PATH, read_with_grant
from voxpress.config import settings
from voxpress.tenancy import tenant_scope

logger = logging.getLogger(__name__)
LOGIN = ("POST", "/api/auth/login")
PUBLIC = {("GET", "/api/health"), LOGIN, ("GET", "/api/auth/session")}
SAFE = {"GET", "HEAD", "OPTIONS"}
PASSWORD_PATHS = {"/api/auth/session", "/api/auth/password", "/api/auth/logout", "/api/health"}


def failure(status, code, message):
    return JSONResponse(
        {"error": {"code": code, "message": message}},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


class ReadLinkQueryMiddleware:
    """Remove the link credential before CORS, audit and ASGI access logging."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].rstrip("/") == READ_PATH:
            query = scope.get("query_string", b"")
            scope["query_string"] = b""
            if scope["path"] == READ_PATH and scope["method"] in {"GET", "HEAD"}:
                keys = QueryParams(query).getlist("key")
                if len(keys) == 1:
                    scope.setdefault("state", {})["read_key"] = keys[0]
        return await self.app(scope, receive, send)


class AuthenticationMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope, receive=receive)
        request_id = uuid4()
        scope.setdefault("state", {})["request_id"] = request_id
        identity = None
        event_id = None
        status = 500
        try:
            # This credential can only render one document. Never dispatch it to
            # the application as a workspace session, even if a cookie is present.
            if request.method in {"GET", "HEAD"} and scope["path"] == READ_PATH:
                response = await read_with_grant(scope["state"].pop("read_key", None))
                response.headers["x-request-id"] = str(request_id)
                return await response(scope, receive, send)
            # A public health probe must not depend on a configured account/session table.
            if request.cookies.get(cookie_name()):
                identity = await identify(request.cookies.get(cookie_name()))
            scope["state"]["identity"] = identity
            if request.method not in SAFE:
                event_id = await start_audit(
                    request, request_id, identity.tenant.id if identity else None
                )
        except Exception:
            logger.exception("Authentication storage unavailable")
            return await failure(503, "auth_unavailable", "登录服务暂不可用，请稍后重试")(
                scope, receive, send
            )

        async def secured_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() not in {b"cache-control", b"x-request-id"}
                ]
                headers.extend(
                    [(b"cache-control", b"no-store"), (b"x-request-id", str(request_id).encode())]
                )
                if scope["path"] == "/api/articles" or scope["path"].startswith("/api/articles/"):
                    headers.append((b"x-robots-tag", b"noindex, nofollow, nosnippet, noarchive"))
                message = {**message, "headers": headers}
            await send(message)

        try:
            route = (request.method, request.url.path)
            if route not in PUBLIC and not identity:
                return await failure(401, "authentication_required", "请先登录")(
                    scope, receive, secured_send
                )
            if request.method not in SAFE:
                origins = request.headers.getlist("origin")
                if origins:
                    origin_allowed = len(origins) == 1 and origins[0] in settings.cors_origins_list
                else:
                    origin_allowed = route == LOGIN
                if not origin_allowed:
                    return await failure(403, "origin_rejected", "请求来源不受信任")(
                        scope, receive, secured_send
                    )
                if route != LOGIN:
                    supplied = request.headers.get("x-csrf-token", "")
                    if not identity or not secrets.compare_digest(supplied, identity.csrf_token):
                        return await failure(403, "csrf_rejected", "页面凭证已失效，请刷新后重试")(
                            scope, receive, secured_send
                        )
            if (
                identity
                and identity.tenant.must_change_password
                and request.url.path not in PASSWORD_PATHS
            ):
                return await failure(403, "password_change_required", "首次登录请先修改密码")(
                    scope, receive, secured_send
                )
            if identity:
                with tenant_scope(identity.tenant, request_id):
                    return await self.app(scope, receive, secured_send)
            return await self.app(scope, receive, secured_send)
        finally:
            if event_id:
                try:
                    await finish_audit(
                        event_id, status, scope["state"].get("authenticated_actor_id")
                    )
                except Exception:
                    # The durable pre-action record is retained even if outcome logging fails.
                    logger.exception("Could not record audit outcome request_id=%s", request_id)
