"""Parse uploaded source files without creating tasks or contacting a provider."""

from __future__ import annotations

import codecs
import hashlib
import html
import re
from dataclasses import dataclass
from pathlib import PurePath

from voxpress.errors import ApiError

MAX_BYTES = 1024 * 1024
MAX_CHARS = 50_000
MAX_SEGMENTS = 5000
PARSER_VERSION = 1


class InvalidTextFile(ApiError):
    status_code = 422
    code = "invalid_text_file"


@dataclass(frozen=True)
class ParsedText:
    name: str
    kind: str
    sha256: str
    original: bytes
    segments: list[dict]
    text: str


def _paragraphs(source: str):
    offset = 0
    for line in source.splitlines(keepends=True):
        text = line.strip()
        if text:
            start = offset + len(line) - len(line.lstrip())
            yield {"text": text, "char_start": start, "char_end": start + len(text)}
        offset += len(line)


def _milliseconds(timestamp: str, vtt: bool, block: int) -> int:
    pattern = (
        r"(?:([0-9]{2,6}):)?([0-5][0-9]):([0-5][0-9])\.([0-9]{3})"
        if vtt
        else r"([0-9]{1,6}):([0-5][0-9]):([0-5][0-9])[,.]([0-9]{3})"
    )
    match = re.fullmatch(pattern, timestamp)
    if not match:
        raise InvalidTextFile(f"第 {block} 个字幕块时间格式错误，请检查时分秒及三位毫秒")
    h, m, s, ms = (int(n or 0) for n in match.groups())
    return ((h * 60 + m) * 60 + s) * 1000 + ms


def _subtitles(source: str, vtt: bool):
    source = source.replace("\r\n", "\n").replace("\r", "\n").strip()
    blocks = re.split(r"\n[ \t]*\n", source)
    if vtt:
        header = blocks.pop(0)
        if not re.match(r"^WEBVTT(?:[ \t\n]|$)", header) or "-->" in header:
            raise InvalidTextFile("VTT 首行应为 WEBVTT，并用空行分隔文件头和字幕")
    previous = -1
    for index, block in enumerate(blocks, 1):
        if not block.strip():
            continue
        lines = block.strip().split("\n")
        if vtt and re.match(r"^(?:NOTE(?:[ \t]|$)|STYLE$|REGION$)", lines[0]):
            continue
        cue = None if "-->" in lines[0] else lines.pop(0).strip()
        if cue and not vtt and not re.fullmatch(r"[0-9]+", cue):
            raise InvalidTextFile(f"第 {index} 个 SRT 字幕块序号无效")
        timing = (
            re.fullmatch(r"(\S+)\s+-->\s+(\S+)(?:[ \t]+.*)?", lines.pop(0).strip())
            if lines
            else None
        )
        if not timing or any("-->" in line for line in lines):
            raise InvalidTextFile(f"第 {index} 个字幕块缺少有效时间轴或分隔空行")
        start = _milliseconds(timing[1], vtt, index)
        end = _milliseconds(timing[2], vtt, index)
        if end <= start or start < previous:
            raise InvalidTextFile(f"第 {index} 个字幕块的时间区间或顺序无效")
        previous = start
        # Preserve the actual bytes separately. Only the working transcript drops cue markup.
        text = html.unescape(
            re.sub(
                r"</?(?:b|i|u|c|v|lang|ruby|rt|font)(?:[ .][^<>\n]*)?>|<[0-9:.]+>",
                "",
                "\n".join(lines),
                flags=re.I,
            )
        ).strip()
        if not text:
            raise InvalidTextFile(f"第 {index} 个字幕块没有正文")
        yield {"text": text, "cue": cue, "start_ms": start, "end_ms": end}


def parse_text(name: str, data: bytes) -> ParsedText:
    if not name or len(name) > 200 or re.search(r"[/\\\x00-\x1f\x7f]", name):
        raise InvalidTextFile("请使用不含路径的有效文件名，最长 200 个字符")
    kind = PurePath(name).suffix.lower().lstrip(".")
    if kind not in {"txt", "srt", "vtt"}:
        raise InvalidTextFile("仅支持 TXT、SRT 和 VTT")
    if len(data) > MAX_BYTES:
        raise InvalidTextFile("单个文件不能超过 1 MiB", status_code=413)
    encoding = (
        "utf-16" if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    )
    try:
        source = data.decode(encoding)
    except UnicodeError as exc:
        raise InvalidTextFile("无法解码，请将文件另存为 UTF-8") from exc
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", source):
        raise InvalidTextFile("文件含二进制或不支持的控制字符")
    rows = _paragraphs(source) if kind == "txt" else _subtitles(source, kind == "vtt")
    segments = []
    size = 0
    for number, row in enumerate(rows, 1):
        size += len(row["text"]) + (number > 1)
        if size > MAX_CHARS or number > MAX_SEGMENTS:
            raise InvalidTextFile("单份正文最多 50000 字符、5000 段，请拆分文件后重试")
        segments.append({"number": number, **row})
    if not segments:
        raise InvalidTextFile("文件没有可用正文")
    return ParsedText(
        name,
        kind,
        hashlib.sha256(data).hexdigest(),
        data,
        segments,
        "\n".join(row["text"] for row in segments),
    )
