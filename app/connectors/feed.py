"""受け取ったフィードを feedparser で読む(RSS コネクタと Google ニュースで共用)。

feedparser は、1 件の記事の壊れた文字参照や日時でもフィード全体の例外にする。1 件のために
同じフィードのほかの記事を失わないよう、読む前と読んだ後に直す(GH#852)。
"""

from __future__ import annotations

import re
import time
from calendar import timegm
from datetime import UTC, datetime
from io import BytesIO

import feedparser

# 続けて書かれた数値文字参照(絵文字をサロゲート 2 つの参照で書いた文を、組として直すため)
_CHARREFS = re.compile(rb"(?:&#(?:[xX][0-9a-fA-F]+|[0-9]+);?)+")
_CHARREF = re.compile(rb"&#(?:[xX]([0-9a-fA-F]+)|([0-9]+));?")
_LAST_CODE_POINT = 0x10FFFF
_REPLACEMENT = b"&#xFFFD;"


def parse_feed(content: bytes, *, base_url: str | None = None) -> feedparser.util.FeedParserDict:
    """本文をフィードとして読む。相対リンクは base_url を基準に絶対 URL へ解決する。

    - 本文はストリームで渡す(feedparser は str / bytes を URL やファイル名としても解釈する)
    - 基準 URI を渡す口は response_headers の content-location だけ。headers を渡すと content-type
      の無い応答は既定の文字コードが iso-8859-1 になり、XML 宣言の無い UTF-8 の属性(href 等)が
      化ける。headers なしの推定(BOM・XML 宣言・既定 utf-8)と同じになる application/xml を添える
    - 文字を表さない数値文字参照は、読む前に直す。UTF-16 などの本文には当たらない
    """
    headers = {"content-type": "application/xml"}
    if base_url is not None:
        headers["content-location"] = base_url
    return feedparser.parse(
        BytesIO(_CHARREFS.sub(_readable_charrefs, content)), response_headers=headers
    )


def entry_time(parsed: time.struct_time | None) -> datetime | None:
    """feedparser が読んだ日時(UTC)。無いか、datetime で表せない(年が 10000 など)なら None。"""
    if not parsed:
        return None
    try:
        return datetime.fromtimestamp(timegm(parsed), tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _readable_charrefs(run: re.Match[bytes]) -> bytes:
    """サロゲートの組は 1 文字の参照に、文字を表さない参照は置換文字に直す。ほかは変えない。"""
    fixed: list[bytes] = []
    high: int | None = None  # 直前の参照が上位サロゲートなら、その値
    for ref in _CHARREF.finditer(run[0]):
        code = _code_point(ref)
        if high is not None and 0xDC00 <= code <= 0xDFFF:
            fixed[-1] = b"&#x%X;" % (0x10000 + ((high - 0xD800) << 10) + (code - 0xDC00))
            high = None
            continue
        high = code if 0xD800 <= code <= 0xDBFF else None
        readable = code <= _LAST_CODE_POINT and not 0xD800 <= code <= 0xDFFF
        fixed.append(ref[0] if readable else _REPLACEMENT)
    return b"".join(fixed)


def _code_point(ref: re.Match[bytes]) -> int:
    digits, base = (ref[1], 16) if ref[1] else (ref[2], 10)
    digits = digits.lstrip(b"0") or b"0"
    # 7 桁を超えれば必ず範囲の外(int() は 10 進の長い桁数を受け付けない)
    return int(digits, base) if len(digits) <= 7 else _LAST_CODE_POINT + 1
