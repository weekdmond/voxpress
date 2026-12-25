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
    params = parse_qs(parts.query)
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
        item["video"].update(_select(video, "play_addr play_addr_h264 play_addr_265 download_addr"))
    return item


def _posts(payload: dict, owner: str) -> dict:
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
        out[key] = _item(row, detail=False)
    return out


def _issue(stage, reason, status=None):
    return dict(stage=stage, reason=reason, http_status=status)


def _denied(stage, status):
    reason = {401: "auth_required", 403: "access_denied", 408: "timeout", 429: "rate_limited", 504: "timeout"}.get(
        status, "unavailable"
    )
    return _issue(stage, reason, status)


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


async def _read(page, mode: str, target: str, limit: int | None) -> dict:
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

    page.on("requestfailed", failed)
    page.on("response", receive)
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
        route = "video" if mode == "video" else "user"
        response = await page.goto(f"{BASE}/{route}/{target}", wait_until="commit", timeout=15000)
        if response and response.status >= 400:
            responses.put_nowait((stage, response))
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
            if stage == "detail":
                detail = payload.get("aweme_detail") or {}
                if str(detail.get("aweme_id")) == target and detail.get("video"):
                    return {"aweme_detail": _item(detail, detail=True)}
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
                batch = _posts(payload, target)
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
    return {"user": user, "aweme_list": list(videos.values()), "has_more": more, "issue": issue}


async def _check(context, target: str) -> dict:
    # Keep the site's first-party browser state for the entire check. No
    # fallback to a stale database URL or to a different creator's feed.
    page = await context.new_page()
    listing = await _read(page, "check", target, 1)
    if listing.get("issue"):
        return {"issue": listing["issue"]}
    if not listing["aweme_list"]:
        return {"issue": _issue("posts", "no_sample")}
    sample = max(listing["aweme_list"], key=lambda v: int(v.get("create_time") or 0))
    await page.close()
    detail = await _read(await context.new_page(), "video", sample["aweme_id"], 1)
    if detail.get("issue"):
        return detail
    author = detail["aweme_detail"].get("author") or {}
    if author.get("sec_uid") != target:
        return {"issue": _issue("detail", "incomplete")}
    return {"user": listing["user"], **detail}


async def browse(request: dict, *, isolated: bool = False) -> dict:
    mode, target = request["mode"], request["target"]
    stage = "detail" if mode == "video" else "profile"
    if mode not in ("user", "check", "video") or not re.fullmatch(
        r"[0-9]{1,30}" if mode == "video" else r"[a-zA-Z0-9_-]{1,160}", target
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
                # Start a first-party session before navigating to a deep link.
                home = await context.new_page()
                stage = "login"
                response = await home.goto(BASE + "/", wait_until="domcontentloaded", timeout=12000)
                if response and response.status >= 400:
                    return {"issue": _denied("login", response.status)}
                await home.close()
                if mode == "check":
                    return await _check(context, target)
                page = await context.new_page()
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
