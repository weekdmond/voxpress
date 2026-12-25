"""Safe diagnostics for Douyin requests. Provider errors may contain signed URLs."""

from __future__ import annotations

import re
from typing import Literal

import httpx
from pydantic import BaseModel, computed_field

Stage = Literal["login", "profile", "posts", "detail", "media"]
_STAGE = {
    "login": "登录状态",
    "profile": "博主资料",
    "posts": "作品列表",
    "detail": "视频详情",
    "media": "视频播放地址",
}
_HTTP_STATUS = re.compile(r"(?:status code|HTTP(?:状态码)?)[\s:：]+([45]\d{2})\b", re.I)


class DouyinIssue(BaseModel):
    stage: Stage
    reason: Literal[
        "auth_required",
        "login_unconfirmed",
        "access_denied",
        "client_unrecognized",
        "browser_unavailable",
        "browser_busy",
        "cookie_format",
        "verification_required",
        "rate_limited",
        "timeout",
        "network",
        "no_sample",
        "unavailable",
        "incomplete",
        "unknown",
    ]
    http_status: int | None = None
    denial: Literal["signature", "page"] | None = None

    @computed_field
    @property
    def message(self) -> str:
        target = _STAGE[self.stage]
        code = f"（HTTP {self.http_status}）" if self.http_status else ""
        if self.reason == "auth_required":
            return f"读取{target}时，抖音要求重新登录{code}。请登录抖音后重新导出并上传 Cookie。"
        if self.reason == "login_unconfirmed":
            return "抖音网页没有确认当前账号的登录状态。请检查浏览器是否已登录后再试。"
        if self.reason == "cookie_format":
            return "文件中没有适用于抖音网页的有效条目，请重新导出当前站点的 cookies.txt。"
        if self.reason == "browser_unavailable":
            return "服务器暂时无法启动抖音网页读取服务，请联系管理员检查浏览器配置。"
        if self.reason == "browser_busy":
            return "抖音网页读取服务正忙，请稍后重试，无需重新上传 Cookie。"
        if self.reason == "verification_required":
            return "抖音要求安全验证，请在抖音网页完成验证后再试。"
        if self.reason == "client_unrecognized":
            return f"抖音拒绝访问{target}{code}，未识别客户端标识 uifid。请保留当前文件，无需重复上传。"
        if self.reason == "access_denied":
            if self.denial == "signature":
                return f"抖音拒绝访问{target}{code}，网页请求未通过签名校验。请稍后重试，无需重复上传 Cookie。"
            if self.denial == "page":
                return f"抖音拒绝打开视频页面{code}，尚未请求视频详情。请稍后重试。"
            return f"抖音拒绝访问{target}{code}。请稍后重试，若持续出现，请检查服务器到抖音的访问情况。"
        if self.reason == "rate_limited":
            return f"读取{target}时触发抖音限流{code}。请稍后再试，避免连续测试。"
        if self.reason == "timeout":
            return f"读取{target}超时{code}。请稍后重试。"
        if self.reason == "network":
            return f"读取{target}时网络连接失败。请检查服务器网络后重试。"
        if self.reason == "no_sample":
            return "当前没有可供验证的视频。请在有可用作品后重新测试。"
        if self.reason == "incomplete":
            return f"抖音返回的{target}不完整。请稍后重试。"
        return f"暂时无法读取{target}{code}。请稍后重试。"

    @classmethod
    def from_error(cls, stage: Stage, exc: Exception) -> DouyinIssue:
        if isinstance(exc, ScrapeError) and exc.issue is not None:
            return exc.issue
        status = getattr(exc, "status_code", None)
        # f2 wraps HTTPStatusError but leaves the actual response on the cause.
        cause = exc.__cause__ or exc.__context__
        http_error = exc if isinstance(exc, httpx.HTTPStatusError) else cause
        if isinstance(http_error, httpx.HTTPStatusError):
            response = http_error.response
            status = response.status_code
            if status == 403 and stage != "media":
                try:
                    # Only retain this known signal. Bodies can contain private values.
                    if b"uifid not found" in response.content[:512].lower():
                        return cls(stage=stage, reason="client_unrecognized", http_status=status)
                except httpx.ResponseNotRead:
                    pass
        if not isinstance(status, int) or not 400 <= status <= 599:
            # Some f2 wrappers only preserve the formatted status.
            match = _HTTP_STATUS.search(str(exc))
            status = int(match[1]) if match else None
        kind = type(exc).__name__
        # f2 also raises APIUnauthorizedError for HTTP protocol errors. Only
        # an actual auth rejection on a Douyin API (not a media link) counts.
        if stage != "media" and status == 401:
            reason = "auth_required"
        elif status == 403:
            reason = "access_denied"
        elif status == 429 or kind == "APIRateLimitError":
            reason = "rate_limited"
        elif (
            status in (408, 504)
            or isinstance(exc, (TimeoutError, httpx.TimeoutException))
            or kind == "APITimeoutError"
        ):
            reason = "timeout"
        elif (
            isinstance(exc, (ConnectionError, httpx.TransportError))
            or isinstance(cause, httpx.TransportError)
            or kind == "APIConnectionError"
        ):
            reason = "network"
        elif status is not None:
            reason = "unavailable"
        else:
            reason = "unknown"
        return cls(stage=stage, reason=reason, http_status=status)


class ScrapeError(RuntimeError):
    def __init__(self, issue: DouyinIssue | str):
        self.issue = issue if isinstance(issue, DouyinIssue) else None
        super().__init__(issue.message if self.issue else issue)
