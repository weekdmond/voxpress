"""Read a Douyin page in a fresh browser. Also runnable as a socket-activated worker."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Error, TimeoutError as BrowserTimeout, async_playwright

BASE = "https://www.douyin.com"
WEB_HOSTS = {"www.douyin.com", "www-hj.douyin.com"}
SELF = "/aweme/v1/web/user/profile/self/"
PROFILE = "/aweme/v1/web/user/profile/other/"
POSTS = "/aweme/v1/web/aweme/post/"
DETAIL = "/aweme/v1/web/aweme/detail/"
MEDIA_FIELDS = "play_addr play_addr_h264 play_addr_265 download_addr"
MAX_OUTPUT = 24 * 1024 * 1024
READER_READY = b"ready\n"


def browser_cookies(raw: str) -> list[dict]:
    """Preserve export scope. Header-format imports only belong to www.douyin.com."""
    result = {}
    netscape = "\t" in raw or raw.startswith("# Netscape")
    for line in raw.splitlines() if netscape else raw.removeprefix("Cookie:").split(";"):
        if netscape:
            cols = line.removeprefix("#HttpOnly_").split("\t")
            if len(cols) != 7 or not re.fullmatch("[0-9]{1,12}", cols[4]):
                continue
            host, subdomains, path, secure, expiry, name, value = cols
            host = host.lstrip(".").lower()
            if host not in WEB_HOSTS | {"douyin.com"} or not path.startswith("/"):
                continue
            if host == "douyin.com" and subdomains.upper() != "TRUE":
                continue
            if int(expiry) and int(expiry) <= time.time():
                continue
            domain = "." + host if subdomains.upper() == "TRUE" else host
            cookie = dict(
                domain=domain,
                path=path,
                secure=secure.upper() == "TRUE",
                httpOnly=line.startswith("#HttpOnly_"),
            )
            if int(expiry):
                cookie["expires"] = int(expiry)
        else:
            name, sep, value = line.strip().partition("=")
            if not sep:
                continue
            domain, path = "www.douyin.com", "/"
            cookie = dict(domain=domain, path=path, secure=True)
        if (
            not name
            or not value
            or re.search(r"[\x00-\x20;=]", name)
            or re.search(r"[\x00-\x1f;]", value)
        ):
            continue
        result[(domain, path, name)] = dict(cookie, name=name, value=value)
    return list(result.values())


def _endpoint(url: str, mode: str, target: str) -> str | None:
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in WEB_HOSTS:
        return None
    params = parse_qs(parts.query, keep_blank_values=True)
    path = parts.path.rstrip("/") + "/"
    if mode == "check" and path == SELF:
        return "login"
    if mode == "video":
        if path == DETAIL and params.get("aweme_id") == [target]:
            return "detail"
    elif params.get("sec_user_id") == [target]:
        if path == PROFILE:
            return "profile"
        if path == POSTS:
            return "posts"
    return None


def _select(row: dict, fields: str) -> dict:
    return {k: row[k] for k in fields.split() if k in row}


def _item(row: dict, *, detail: bool) -> dict:
    item = _select(
        row,
        "aweme_id desc caption item_title preview_title create_time duration statistics recommend_chapter_info suggest_words",
    )
    video = row.get("video") or {}
    item["video"] = _select(video, "duration origin_cover cover dynamic_cover")
    if detail:
        item["author"] = _select(
            row.get("author") or {},
            "uid sec_uid unique_id short_id nickname ip_location custom_verify enterprise_verify_reason follower_count total_favorited",
        )
        item["video"].update(_select(video, MEDIA_FIELDS))
    return item


def _posts(payload: dict, owner: str, detail_target: str | None = None) -> dict:
    out = {}
    for row in payload.get("aweme_list") or []:
        if not isinstance(row, dict) or (row.get("author") or {}).get("sec_uid") != owner:
            continue
        key = str(row.get("aweme_id") or "")
        if (
            not key.isdigit()
            or not row.get("video")
            or row.get("images")
            or row.get("image_post_info") is not None
        ):
            continue
        # Never export playback URLs in a creator sync or for unrelated posts.
        out[key] = _item(row, detail=key == detail_target)
    return out


def _issue(stage, reason, status=None):
    return dict(stage=stage, reason=reason, http_status=status)


def _denied(stage, status):
    reason = {
        401: "auth_required",
        403: "access_denied",
        408: "timeout",
        429: "rate_limited",
        504: "timeout",
    }.get(status, "unavailable")
    return _issue(stage, reason, status)


_DETAIL_SETTLE_SECONDS = 3.0


async def _detail_denial(response) -> dict:
    # Error bodies may include request parameters. Only return known signals.
    issue = _denied("detail", 403)
    headers = response.headers
    if headers.get("content-type", "").split(";")[0].strip().lower() != "text/plain":
        return issue
    try:
        if int(headers.get("content-length", "0")) > 1024:
            return issue
        body = (await asyncio.wait_for(response.body(), timeout=0.5))[:512].lower()
    except (Error, TimeoutError, ValueError):
        return issue
    if b"sign invalid" in body:
        issue["denial"] = "signature"
    elif b"uifid not found" in body:
        issue["reason"] = "client_unrecognized"
    return issue


def _usable_detail(item, target: str) -> dict | None:
    if not isinstance(item, dict) or str(item.get("aweme_id")) != target:
        return None
    video = item.get("video")
    if not isinstance(video, dict) or not isinstance(item.get("author", {}), dict):
        return None
    for key in MEDIA_FIELDS.split():
        block = video.get(key)
        urls = block.get("url_list") if isinstance(block, dict) else None
        if isinstance(urls, list) and any(isinstance(url, str) and url for url in urls):
            return _item(item, detail=True)
    return None


async def _detail_item(response, target: str) -> dict | None:
    if response.status != 200:
        return None
    try:
        payload = await response.json()
    except (Error, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("status_code") != 0:
        return None
    return _usable_detail(payload.get("aweme_detail"), target)


async def _read_detail(page, target: str) -> dict:
    """Accept only the site's own matching GETs already in flight on rejection."""
    pending = {}
    replies = asyncio.Queue(maxsize=20)
    sealed = False
    refusal = None

    def started(request):
        if sealed or len(pending) + replies.qsize() >= replies.maxsize or request.method != "GET":
            return
        if _endpoint(request.url, "video", target) == "detail":
            pending[id(request)] = request

    def received(response):
        nonlocal sealed, refusal
        if pending.pop(id(response.request), None) is None:
            return
        # Close admission here, even if goto() hasn't returned to the caller.
        if response.status >= 400:
            sealed = True
        # A slow JSON body must not hide a login, throttle or access refusal.
        if response.status in (401, 429) or (response.status == 403 and refusal is None):
            refusal = response
        replies.put_nowait(response)

    def failed(request):
        if pending.pop(id(request), None) is not None:
            replies.put_nowait(None)

    page.on("request", started)
    page.on("response", received)
    page.on("requestfailed", failed)
    try:
        document = await page.goto(f"{BASE}/video/{target}", wait_until="commit", timeout=15000)
        if document and document.status >= 400:
            issue = _denied("detail", document.status)
            if document.status == 403:
                issue["denial"] = "page"
            return {"issue": issue}

        clock = asyncio.get_running_loop().time
        deadline = clock() + 20
        issue = None
        try:
            while issue is None or pending or not replies.empty():
                async with asyncio.timeout_at(deadline):
                    response = await replies.get()
                    if refusal and refusal.status in (401, 429):
                        break
                    if response is None:
                        issue = issue or _issue("detail", "network")
                    elif response.status >= 400:
                        issue = issue or _denied("detail", response.status)
                    else:
                        item = await _detail_item(response, target)
                        if refusal and refusal.status in (401, 429):
                            break
                        if item:
                            return {"aweme_detail": item}
                        issue = issue or _issue("detail", "incomplete")
                sealed = True
                deadline = min(deadline, clock() + _DETAIL_SETTLE_SECONDS)
        except TimeoutError:
            if not refusal and not issue:
                raise
        if refusal:
            if refusal.status == 403:
                issue = await _detail_denial(refusal)
            else:
                issue = _denied("detail", refusal.status)
        return {"issue": issue}
    finally:
        page.remove_listener("request", started)
        page.remove_listener("response", received)
        page.remove_listener("requestfailed", failed)


async def _scroll(page):
    await page.locator('[data-e2e="user-post-list"] li').last.evaluate(
        """
        el => {
          for (let p=el.parentElement; p; p=p.parentElement) {
            if (p.scrollHeight>p.clientHeight+200 && ['auto','scroll'].includes(getComputedStyle(p).overflowY)) {
              p.scrollTop=p.scrollHeight;
              return;
            }
          }
          el.scrollIntoView({block:'end'});
        }""",
        timeout=6500,
    )


async def _read(
    page, mode: str, target: str, limit: int | None, *, detail_target: str | None = None
) -> dict:
    responses = asyncio.Queue(maxsize=20)

    def receive(response):
        stage = _endpoint(response.url, mode, target)
        if stage and response.request.method == "GET" and not responses.full():
            responses.put_nowait((stage, response))

    failed_requests = set()

    def failed(request):
        stage = _endpoint(request.url, mode, target)
        if stage and request.method == "GET" and request.failure != "net::ERR_ABORTED":
            failed_requests.add(stage)

    logged_in = mode != "check"
    user = None
    videos = {}
    more = None
    cursors = set()
    awaiting_scroll = False
    scrolls = 0
    stage = "detail" if mode == "video" else "profile"
    issue = None
    try:
        if mode == "video":
            return await _read_detail(page, target)
        page.on("requestfailed", failed)
        page.on("response", receive)
        response = await page.goto(f"{BASE}/user/{target}", wait_until="commit", timeout=15000)
        if response and response.status >= 400:
            return {"issue": _denied(stage, response.status)}
        deadline = time.monotonic() + 20
        stop_at = time.monotonic() + (435 if limit is None else 24)
        while True:
            remaining = min(stop_at, deadline) - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            # Hydration and lazy-loaded covers can change the height of the list
            # after the response. Wait for rendered rows and scroll again on reflow.
            if awaiting_scroll and responses.empty() and scrolls < 4:
                stage = "posts"
                await _scroll(page)
                scrolls += 1
                try:
                    current, response = await asyncio.wait_for(responses.get(), min(2.5, remaining))
                except TimeoutError:
                    continue
            else:
                current, response = await asyncio.wait_for(responses.get(), remaining)
            if current == "profile" and user:
                continue
            stage = current
            status = response.status
            if status >= 400:
                issue = _denied(stage, status)
                break
            payload = await asyncio.wait_for(response.json(), remaining)
            if not isinstance(payload, dict) or payload.get("status_code") != 0:
                issue = _issue(stage, "incomplete")
                break
            if stage == "login":
                # Public posts alone do not prove a valid login. Never return
                # the identity or any other data from the current account.
                account = payload.get("user") or {}
                if (
                    not account.get("uid")
                    or str(account["uid"]) == "0"
                    or not account.get("nickname")
                ):
                    issue = _issue("login", "login_unconfirmed")
                    break
                logged_in = True
            elif stage == "profile":
                profile = payload.get("user") or {}
                if profile.get("sec_uid") != target or not profile.get("nickname"):
                    issue = _issue(stage, "incomplete")
                    break
                user = _select(
                    profile,
                    "sec_uid unique_id short_id nickname signature ip_location country avatar_larger avatar_medium avatar_thumb custom_verify enterprise_verify_reason follower_count mplatform_followers_count total_favorited aweme_count",
                )
            else:
                if payload.get("has_more") not in (0, 1) or not isinstance(
                    payload.get("aweme_list"), list
                ):
                    issue = _issue(stage, "incomplete")
                    break
                awaiting_scroll = False
                batch = _posts(payload, target, detail_target)
                videos.update(batch)
                more = bool(payload["has_more"])
                if more and (limit is None or len(videos) < limit):
                    cursor = payload.get("max_cursor")
                    if cursor in cursors:
                        issue = _issue(stage, "incomplete")
                        break
                    cursors.add(cursor)
                    awaiting_scroll = True
                    scrolls = 0
                    deadline = time.monotonic() + 15
            if (
                user
                and more is not None
                and (not more or (limit is not None and len(videos) >= limit))
            ):
                if logged_in:
                    break
                deadline = min(deadline, time.monotonic() + 6)
                stage = "login"
                continue
            stage = "profile" if not user else "posts"
    except (TimeoutError, BrowserTimeout):
        reason = "login_unconfirmed" if stage == "login" else "timeout"
        issue = _issue(stage, "network" if stage in failed_requests else reason)
        try:
            if await page.get_by_text(
                re.compile("请完成安全验证|请完成验证|请验证后继续")
            ).first.is_visible():
                issue = _issue(stage, "verification_required")
        except Error:
            pass
    except Error as exc:
        issue = _issue(stage, "network" if "net::ERR_" in str(exc) else "incomplete")
    except (ValueError, KeyError, TypeError, AttributeError):
        issue = _issue(stage, "incomplete")
    finally:
        if mode != "video":
            page.remove_listener("requestfailed", failed)
            page.remove_listener("response", receive)
    return {"user": user, "aweme_list": list(videos.values()), "has_more": more, "issue": issue}


async def _creator_video(page, owner: str, video_id: str | None = None) -> dict:
    """Read a known work or probe the latest work for a Cookie check."""
    listing = await _read(page, "check", owner, 1, detail_target=video_id)
    if listing.get("issue"):
        return {"issue": listing["issue"]}
    if video_id is None:
        # The settings check must still exercise the real detail page.
        if not listing["aweme_list"]:
            return {"issue": _issue("posts", "no_sample")}
        sample = max(listing["aweme_list"], key=lambda v: int(v.get("create_time") or 0))
        video_id = sample["aweme_id"]
    else:
        for row in listing["aweme_list"]:
            # Do not overwrite a synced work with a partial preview card.
            if (
                str(row.get("aweme_id")) == video_id
                and (row.get("author") or {}).get("sec_uid") == owner
                and row.get("create_time")
                and (row.get("duration") or row["video"].get("duration"))
                and isinstance(row.get("statistics"), dict)
            ):
                row["author"] = {**row["author"], **listing["user"]}
                if item := _usable_detail(row, video_id):
                    return {"aweme_detail": item}
    # Older works may no longer be on the first page. A failed lookup above
    # always stops the read. Never make a second navigation after a refusal.
    detail = await _read(page, "video", video_id, 1)
    if detail.get("issue"):
        return detail
    author = detail["aweme_detail"].get("author") or {}
    if author.get("sec_uid") != owner:
        return {"issue": _issue("detail", "incomplete")}
    return {"user": listing["user"], **detail}


async def browse(request: dict, *, isolated: bool = False) -> dict:
    mode, target = request["mode"], request["target"]
    owner = request.get("owner")
    stage = "detail" if mode == "video" else "profile"
    if mode not in ("user", "check", "video") or not re.fullmatch(
        r"[0-9]{1,30}" if mode == "video" else r"[a-zA-Z0-9_-]{1,160}", target
    ):
        return {"issue": _issue(stage, "incomplete")}
    if owner is not None and (
        mode != "video"
        or not isinstance(owner, str)
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", owner)
    ):
        return {"issue": _issue(stage, "incomplete")}
    cookies = browser_cookies(request["cookie"])
    if not cookies:
        return {"issue": _issue(stage, "cookie_format")}
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(chromium_sandbox=not isolated)
            try:
                context = await browser.new_context(accept_downloads=False)
                await context.add_cookies(cookies)
                # Let the site finish loading. Keep tab-scoped browser state
                # for subsequent navigations within this single read only.
                page = await context.new_page()
                stage = "login"
                response = await page.goto(BASE + "/", wait_until="load", timeout=20000)
                if response and response.status >= 400:
                    return {"issue": _denied("login", response.status)}
                if mode == "check":
                    return await _creator_video(page, target)
                if owner is not None:
                    return await _creator_video(page, owner, target)
                return await _read(page, mode, target, request["limit"])
            finally:
                await browser.close()
    except BrowserTimeout:
        return {"issue": _issue(stage, "timeout")}
    except (OSError, Error) as exc:
        reason = "network" if "net::ERR_" in str(exc) else "browser_unavailable"
        return {"issue": _issue(stage, reason)}
    except (ValueError, TypeError, KeyError):
        return {"issue": _issue(stage, "incomplete")}


if __name__ == "__main__":
    # Socket unit runs each connection in its own systemd sandbox without app access.
    try:
        sys.stdout.buffer.write(READER_READY)
        sys.stdout.buffer.flush()
        data = json.loads(sys.stdin.buffer.readline(1024 * 1024))
        output = json.dumps(asyncio.run(browse(data, isolated=True)), ensure_ascii=False).encode()
        if len(output) <= MAX_OUTPUT:
            sys.stdout.buffer.write(output + b"\n")
    except Exception:
        sys.exit(1)
