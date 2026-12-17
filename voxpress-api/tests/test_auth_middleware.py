from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from starlette.responses import Response

from voxpress import auth, auth_middleware
from voxpress.config import settings
from voxpress.tenancy import Tenant

TRUSTED = "https://testserver"


@pytest.mark.parametrize(
    "method, path, origins, expected",
    [
        ("POST", "/api/tasks", [], 403),
        ("PATCH", "/api/settings", [], 403),
        ("PUT", "/api/settings", [], 403),
        ("DELETE", "/api/articles/1", [], 403),
        ("POST", "/api/tasks", [""], 403),
        ("POST", "/api/tasks", ["null"], 403),
        ("POST", "/api/tasks", [TRUSTED, "https://evil.invalid"], 403),
        ("POST", "/api/tasks", [TRUSTED], 204),
        ("GET", "/api/tasks", [], 204),
        ("POST", "/api/auth/login", [], 204),
        ("POST", "/api/auth/login", ["https://evil.invalid"], 403),
    ],
)
async def test_origin_policy(monkeypatch, method, path, origins, expected):
    monkeypatch.setattr(settings, "cors_origins", TRUSTED)
    identity = auth.Identity(Tenant(uuid4(), "alice"), "digest", "csrf")
    monkeypatch.setattr(auth_middleware, "identify", AsyncMock(return_value=identity))
    monkeypatch.setattr(auth_middleware, "start_audit", AsyncMock(return_value=None))
    app = auth_middleware.AuthenticationMiddleware(Response(status_code=204))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=TRUSTED
    ) as client:
        if path != "/api/auth/login":
            client.cookies.set(auth.cookie_name(), "session")
            client.headers["x-csrf-token"] = identity.csrf_token
        response = await client.request(method, path, headers=[("origin", o) for o in origins])
    assert response.status_code == expected
    if expected == 403:
        assert response.json()["error"]["code"] == "origin_rejected"
