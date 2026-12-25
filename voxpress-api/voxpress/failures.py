"""Safe user-facing categories. Only typed exceptions authorize unattended retries."""

from __future__ import annotations

from voxpress.douyin_access import DouyinIssue
from voxpress.models import Task

LABELS = {
    "login": "需要重新登录",
    "cookie": "缺少有效的 Cookie 文件",
    "verification": "平台要求验证",
    "denied": "平台拒绝访问",
    "limited": "平台限流",
    "network": "网络连接异常",
    "timeout": "平台请求超时",
    "busy": "浏览器排队超时",
    "browser": "浏览器服务不可用",
    "platform": "平台服务暂不可用",
    "incomplete": "平台返回信息不完整",
    "no_speech": "未识别到有效语音",
    "invalid_audio": "音频损坏或格式不支持",
    "download": "媒体下载失败",
    "format": "没有可用的音频下载格式",
    "asr_download": "转写服务下载音频失败",
    "model_timeout": "模型调用超时",
    "poll": "转写结果查询中断",
    "uncertain": "模型提交结果不明",
    "other": "其他异常",
}

TRANSIENT_DOWNLOAD = {"network", "timeout", "busy", "platform"}
ASR_DOWNLOAD_ERRORS = {"FILE_DOWNLOAD_FAILED", "CONTENT_LENGTH_CHECK_FAILED"}
NO_SPEECH = {"SUCCESS_WITH_NO_VALID_FRAGMENT", "ASR_RESPONSE_HAVE_NO_WORDS"}
INVALID_AUDIO = {
    "AUDIO_DECODE_FAILED",
    "FILE_DECODE_FAILED",
    "INVALID_AUDIO_FORMAT",
    "UNSUPPORTED_AUDIO_FORMAT",
    "FILE_FORMAT_ERROR",
    "FILE_CORRUPTED",
    "AUDIO_FORMAT_ERROR",
}
MODEL_TIMEOUT = {"TASK_TIMEOUT", "MODEL_TIMEOUT", "REQUEST_TIMEOUT", "TIMEOUT"}


def asr_category(code: str) -> str:
    if code in ASR_DOWNLOAD_ERRORS:
        return "asr_download"
    if code in NO_SPEECH:
        return "no_speech"
    if code in INVALID_AUDIO:
        return "invalid_audio"
    if code in MODEL_TIMEOUT:
        return "model_timeout"
    return "other"


def douyin_category(issue: DouyinIssue) -> str:
    if issue.reason == "unavailable" and (issue.http_status or 0) >= 500:
        return "platform"
    return {
        "auth_required": "login",
        "cookie_format": "cookie",
        "access_denied": "denied",
        "client_unrecognized": "denied",
        "verification_required": "verification",
        "rate_limited": "limited",
        "browser_busy": "busy",
        "browser_unavailable": "browser",
        "network": "network",
        "timeout": "timeout",
        "incomplete": "incomplete",
    }.get(issue.reason, "other")


def classify_message(stage: str, error: str | None) -> str:
    """Read historical and untyped errors without returning provider text or URLs."""
    message = (error or "").upper()
    for category, markers in (
        ("no_speech", (*NO_SPEECH, "未识别到语音", "未识别到有效语音")),
        ("asr_download", tuple(ASR_DOWNLOAD_ERRORS)),
        (
            "invalid_audio",
            (
                *INVALID_AUDIO,
                "FFMPEG 抽取音频失败",
                "音频损坏",
                "音频校验失败",
                "INVALID DATA FOUND",
            ),
        ),
        ("uncertain", ("提交结果不明",)),
        ("format", ("REQUESTED FORMAT IS NOT AVAILABLE", "无可用音频格式", "没有可用的媒体格式")),
        ("verification", ("安全验证",)),
        ("denied", ("HTTP 403", "STATUS CODE: 403", "拒绝访问")),
        ("login", ("重新登录", "HTTP 401")),
        ("cookie", ("缺少抖音 COOKIE", "尚未导入抖音 COOKIE", "没有适用于抖音网页")),
        ("limited", ("HTTP 429", "限流")),
        ("busy", ("读取服务正忙",)),
        ("browser", ("网页读取服务",)),
        ("network", ("网络连接失败", "网络连接超时", "CONNECTERROR", "CONNECTION RESET")),
        (
            "download",
            ("音频下载失败", "视频下载失败", "下载失败", "下载音频失败", "音频下载未生成"),
        ),
        ("incomplete", ("不完整",)),
    ):
        if any(marker in message for marker in markers):
            return category
    if any(term in message for term in ("超时", "TIMEOUT", "TIMED OUT", "TIMED_OUT")):
        return "model_timeout" if stage in {"transcribe", "correct", "organize"} else "timeout"
    return "other"


def needs_asr_review(task: Task) -> bool:
    if task.stage != "transcribe":
        return False
    code = task.failure_code or classify_message(task.stage, task.error)
    if code in {"no_speech", "invalid_audio"}:
        return True
    if task.asr_job:
        return not task.asr_job.get("id")
    return task.cost_pending or code in {"model_timeout", "uncertain", "poll"}
