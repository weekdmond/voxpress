from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
from sqlalchemy import select, update

from voxpress import auth
from voxpress.article_reading import READ_PATH, _manuscript
from voxpress.db import engine, session_scope
from voxpress.markdown import BACKGROUND_NOTES_BLOCK
from voxpress.models import Article, Video
from voxpress.tenancy import current_tenant, tenant_scope

BASE = "/api/articles/share"


def test_manuscript_content_only():
    assert _manuscript("标题", f"正文\n\n{BACKGROUND_NOTES_BLOCK}\n\n注释") == "# 标题\n\n正文"
    assert _manuscript("标题", "# 标题\n\n正文") == "# 标题\n\n正文"


def anonymous(accounts):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=accounts["app"]), base_url="https://testserver"
    )


async def issue(accounts, owner="alice"):
    client = accounts["a" if owner == "alice" else "b"]
    payload = {"article_ids": [str(accounts["ids"][owner][0])]}
    preview = (await client.post(f"{BASE}/preview", json=payload)).json()
    assert preview["markdown"] == f"# {owner} article\n\nprivate text"
    payload["fingerprint"] = preview["fingerprint"]
    res = await client.post(f"{BASE}/link", json=payload)
    assert res.status_code == 200, res.text
    return res.json(), payload


async def test_article_responses_exclude_search_results_even_with_a_valid_session(accounts):
    article_id = accounts["ids"]["alice"][0]
    async with anonymous(accounts) as visitor:
        for path in (
            "/api/articles",
            f"/api/articles/{article_id}",
            f"/api/articles/{article_id}/export.md",
        ):
            for client, expected in [(visitor, 401), (accounts["a"], 200)]:
                result = await client.get(path)
                assert result.status_code == expected
                assert "no-store" in result.headers["cache-control"]
                rules = {rule.strip() for rule in result.headers["x-robots-tag"].split(",")}
                assert {"noindex", "nosnippet"} <= rules


async def test_scoped_read_does_not_grant_session_or_writeback(accounts):
    a, b = accounts["a"], accounts["b"]
    share, payload = await issue(accounts)
    assert set(share) == {"url", "id", "expires_at"}
    url = share["url"]
    key = parse_qs(urlsplit(url).query)["key"][0]
    assert auth.token_digest(key) == share["id"]
    async with anonymous(accounts) as visitor:
        result = await visitor.get(url)
        assert result.status_code == 200
        assert result.text == "# alice article\n\nprivate text"
        assert result.headers["content-type"].startswith("text/plain")
        assert "no-store" in result.headers["cache-control"]
        assert "noindex" in result.headers["x-robots-tag"]
        assert "set-cookie" not in result.headers
        assert (await visitor.head(url)).status_code == 200
        for bad in (READ_PATH, url + "S", url + "&key=other", READ_PATH + "?key=" + "A" * 43):
            assert (await visitor.get(bad)).status_code == 404
        assert (await visitor.post(url)).status_code == 401
        assert (await visitor.delete(url)).status_code == 401
        for path in (
            f"{BASE}/preview",
            f"{BASE}/link",
            f"{BASE}/s/aaaaaaaaaaaa/writeback",
        ):
            assert (await visitor.post(path, json=payload)).status_code == 401
            assert (
                await a.post(path, json=payload, headers={"x-csrf-token": ""})
            ).status_code == 403
        for path in ("/api/articles", "/api/settings", f"{BASE}/s/aaaaaaaaaaaa", READ_PATH + "/"):
            assert (await visitor.get(path, params={"key": key})).status_code == 401
        visitor.cookies.set(auth.cookie_name(), key)
        assert (await visitor.get("/api/articles")).status_code == 401
        assert (await b.post(f"{BASE}/link", json=payload)).status_code == 404
        revoke = f"{BASE}/link/{share['id']}"
        assert (await b.delete(revoke)).status_code == 204
        assert (await a.delete(revoke, headers={"origin": "https://other.test"})).status_code == 403
        assert (await visitor.get(url)).status_code == 200
        assert (await a.delete(revoke)).status_code == 204
        assert (await visitor.get(url)).status_code == 404
    assert current_tenant() is None


async def test_link_expires_and_never_follows_edits(accounts):
    a = accounts["a"]
    async with anonymous(accounts) as visitor:
        expired, _ = await issue(accounts)
        async with engine.begin() as conn:
            await conn.execute(
                update(auth.read_grants).values(expires_at=auth.now() - timedelta(seconds=1))
            )
        assert (await visitor.get(expired["url"])).status_code == 404
        await auth.prune_auth_history()
        async with engine.connect() as conn:
            assert not await conn.scalar(select(auth.read_grants.c.token_hash))
        original, payload = await issue(accounts)
        with tenant_scope(accounts["alice"]):
            async with session_scope() as s:
                article = await s.get(Article, accounts["ids"]["alice"][0])
                article.content_md = "private revision"
        assert (await a.post(f"{BASE}/link", json=payload)).status_code == 409
        assert (await visitor.get(original["url"])).status_code == 404
        other, _ = await issue(accounts, "bob")
        assert (await accounts["b"].post("/api/auth/logout")).is_success
        assert (await visitor.get(other["url"])).status_code == 404


async def test_preview_selection_order_and_no_partial_or_cross_tenant_reads(accounts):
    a = accounts["a"]
    first = accounts["ids"]["alice"][0]
    second = uuid4()
    with tenant_scope(accounts["alice"]):
        async with session_scope() as s:
            s.add(
                Video(
                    id="other",
                    creator_id=1,
                    duration_sec=20,
                    title="secret metadata",
                    source_url="private/url",
                )
            )
            await s.flush()
            s.add(
                Article(
                    id=second,
                    video_id="other",
                    creator_id=1,
                    title="第二篇",
                    content_md="第二段",
                    content_html="not shared",
                    summary="not shared",
                )
            )
    ids = [str(second), str(first), str(second)]
    payload = {"article_ids": ids}
    result = (await a.post(f"{BASE}/preview", json=payload)).json()
    assert result["markdown"] == "# 第二篇\n\n第二段\n\n---\n\n# alice article\n\nprivate text"
    assert not list(accounts["tmp_path"].rglob("*.json"))
    payload["fingerprint"] = result["fingerprint"]
    link = (await a.post(f"{BASE}/link", json=payload)).json()
    async with anonymous(accounts) as visitor:
        assert (await visitor.get(link["url"])).text == result["markdown"]
        with tenant_scope(accounts["alice"]):
            async with session_scope() as s:
                await s.delete(await s.get(Article, second))
        assert (await visitor.get(link["url"])).status_code == 404
    payload.pop("fingerprint")
    ids[:] = [str(first), str(accounts["ids"]["bob"][0])]
    assert (await a.post(f"{BASE}/preview", json=payload)).status_code == 404


async def test_read_link_hidden_from_access_logs_even_on_denial_and_preflight(accounts):
    link, _ = await issue(accounts)
    seen = []

    async def observed(scope, receive, send):
        async def check_start(message):
            if message["type"] == "http.response.start":
                seen.append((scope["method"], scope["query_string"]))
                assert "read_key" not in scope.get("state", {})
            await send(message)

        await accounts["app"](scope, receive, check_start)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=observed), base_url="https://testserver"
    ) as client:
        for method in ("GET", "HEAD", "POST", "DELETE", "OPTIONS"):
            response = await client.request(
                method,
                link["url"],
                headers={"origin": "https://testserver", "access-control-request-method": "GET"},
            )
            assert response.status_code == (401 if method in {"POST", "DELETE"} else 200)
            assert seen[-1] == (method, b"")
        await client.get(READ_PATH + "/?key=invalid")
        assert seen[-1] == ("GET", b"")
        await client.get("/api/health?test=1")
        assert seen[-1] == ("GET", b"test=1")
