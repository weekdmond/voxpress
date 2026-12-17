import codecs

import pytest

from voxpress.text_import import MAX_BYTES, InvalidTextFile, parse_text


def test_txt_unicode_offsets_preserve_crlf_and_bom():
    text = "  第一行🎧  \r\n\r\n\t有空格 的段落\n"
    for data in [text.encode("utf-8-sig"), text.encode("utf-16")]:
        item = parse_text("原稿.TXT", data)
        assert item.original == data and item.text == "第一行🎧\n有空格 的段落"
        assert [row["number"] for row in item.segments] == [1, 2]
        for row in item.segments:
            assert text[row["char_start"] : row["char_end"]] == row["text"]
            assert "start_ms" not in row


def test_srt_preserves_numbers_overlap_and_milliseconds():
    item = parse_text(
        "a.srt",
        (
            "7\r\n01:02:03,045 --> 01:02:05,180\r\n<i>原话</i>\r\n第二行\r\n\r\n"
            "9\r\n01:02:05,100 --> 01:02:08,016\r\n下一条"
        ).encode(),
    )
    assert item.segments[0] == {
        "number": 1,
        "cue": "7",
        "text": "原话\n第二行",
        "start_ms": 3723045,
        "end_ms": 3725180,
    }
    assert item.segments[1]["cue"] == "9"


def test_vtt_notes_cue_ids_settings_entities_and_multiple_lines():
    item = parse_text(
        "a.vtt",
        codecs.BOM_UTF8
        + (
            "WEBVTT example\nKind: captions\n\nNOTE example\nignore\n\n"
            "STYLE\n::cue {color:blue}\n\nfirst\n00:00.009 --> 00:01.001 align:start\n"
            "<v Jane>Hello &amp;\n<c.green>goodbye</c>\n\n01:02:04.567 --> 01:02:08.890\n再见"
        ).encode(),
    )
    assert item.segments[0]["cue"] == "first"
    assert item.text == "Hello &\ngoodbye\n再见"
    assert item.segments[1]["end_ms"] == 3728890


@pytest.mark.parametrize(
    "name,body",
    [
        ("../a.txt", b"text"),
        ("a.mp3", b"mp3"),
        ("a.txt", b" \n\t"),
        ("a.txt", b"\x00abc"),
        ("a.txt", b"\xff"),
        ("a.txt", b"x" * (MAX_BYTES + 1)),
        ("a.txt", b"x" * 50001),
        ("a.txt", b"x\n" * 5001),
        ("a.srt", b"1\n00:00:01,000 --> 00:00:00,000\nbad"),
        ("a.srt", b"1\n00:00:00,000 --> 00:60:00,000\nbad"),
        ("a.srt", b"1\n00:00:00,000 --> 00:00:02,000\n"),
        ("a.vtt", b"WEBVTT\n\nNOTE nothing"),
        ("a.vtt", b"00:00.001 --> 00:01.000\nmissing header"),
        ("a.vtt", b"WEBVTT\n\n00:00.001 --> 00:01.000\nx\n00:02.001 --> 00:03.000\ny"),
    ],
    ids=lambda value: str(value) if isinstance(value, str) else "invalid",
)
def test_invalid_inputs(name, body):
    with pytest.raises(InvalidTextFile):
        parse_text(name, body)
