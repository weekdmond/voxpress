"""Wire formats for the two generations of Qwen file transcription."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from voxpress.config import AUDIO_31


def request_body(
    model: str, file_url: str, language: str, prompt: str | None, diarization: bool
) -> dict:
    parameters = {"channel_id": [0]}
    if model == AUDIO_31:
        data = {"file_urls": [file_url]}
        if language and language != "auto":
            parameters["language_hints"] = [language]
        if diarization:
            parameters["diarization_enabled"] = True
        if prompt:
            data["context"] = [
                {"role": "user", "content": [{"type": "input_text", "text": prompt[:400]}]}
            ]
    else:
        data = {"file_url": file_url}
        parameters.update(enable_itn=False, enable_words=False)
        if language and language != "auto":
            parameters["language"] = language
        if prompt:
            parameters["corpus"] = {"text": prompt[:200]}
    return {"model": model, "input": data, "parameters": parameters}


def result_url(value: str) -> str:
    # Earlier jobs return an HTTP OSS signature. Only upgrade the scheme on
    # known public OSS endpoints. Do not send credentials or follow redirects.
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not re.fullmatch(
        r"[a-z0-9-]+\.oss-[a-z0-9-]+\.aliyuncs\.com", url.netloc
    ):
        raise ValueError("不支持的转写结果地址")
    return url._replace(scheme="https").geturl()


def _millis(item: dict, key: str) -> int | None:
    value = item.get(key)
    return value if type(value) is int and value >= 0 else None


def sentence_detail(item: dict, text: str) -> dict:
    start = _millis(item, "begin_time")
    end = _millis(item, "end_time")
    speaker = item.get("speaker_id")
    words = []
    for word in item.get("words") or []:
        if not isinstance(word, dict):
            continue
        begin, stop = _millis(word, "begin_time"), _millis(word, "end_time")
        if begin is None or stop is None or begin > stop or not word.get("text"):
            continue
        words.append(
            {
                "start_ms": begin,
                "end_ms": stop,
                "text": str(word["text"]),
                "punctuation": str(word.get("punctuation") or ""),
            }
        )
    return {
        "ts_sec": (start or 0) // 1000,
        "text": text,
        "start_ms": start,
        "end_ms": end if end is not None and end >= (start or 0) else None,
        "speaker_id": speaker if type(speaker) is int and speaker >= 0 else None,
        "words": words or None,
    }
