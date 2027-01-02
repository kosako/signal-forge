"""受け取ったフィードを feedparser で読む(RSS コネクタと Google ニュースで共用)。

feedparser は、1 件の記事の壊れた文字参照や日時でもフィード全体の例外にする。1 件のために
同じフィードのほかの記事を失わないよう、例外になったときは記事を 1 件ずつ読む(GH#852)。
"""

from __future__ import annotations

import codecs
import logging
import re
import time
from calendar import timegm
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from io import BytesIO

import feedparser
from feedparser.util import FeedParserDict

# 記事の要素の始まりと終わり(RSS の item と Atom の entry)
_ENTRY_TAG = re.compile(rb"<(/?)(?:[\w.-]+:)?(?:item|entry)(?:\s[^<>]*)?>")
_XML_DECLARATION = re.compile(r"\A\ufeff?\s*<\?xml[^<>]*\?>")
_UTF16_BOMS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)
# 1 件ずつ読むときに読む量の上限。記事ごとに前後の部分も読むので、両方が大きいと終わらなくなる
MAX_REREAD_BYTES = 20 * 1024 * 1024
# 続けて書かれた数値文字参照(絵文字をサロゲート 2 つの参照で書いた文を、組として直すため)
_CHARREFS = re.compile(rb"(?:&#(?:[xX][0-9a-fA-F]+|[0-9]+);?)+")
_CHARREF = re.compile(rb"&#(?:[xX]([0-9a-fA-F]+)|([0-9]+));?")
_LAST_CODE_POINT = 0x10FFFF
_REPLACEMENT = b"&#xFFFD;"


def parse_feed(content: bytes, *, base_url: str | None = None) -> FeedParserDict:
    """本文をフィードとして読む。相対リンクは base_url を基準に絶対 URL へ解決する。

    - 本文はストリームで渡す(feedparser は str / bytes を URL やファイル名としても解釈する)
    - 基準 URI を渡す口は response_headers の content-location だけ。headers を渡すと content-type
      の無い応答は既定の文字コードが iso-8859-1 になり、XML 宣言の無い UTF-8 の属性(href 等)が
      化ける。headers なしの推定(BOM・XML 宣言・既定 utf-8)と同じになる application/xml を添える
    - 読めない記事があれば飛ばして、ほかの記事を返す。1 件も読めなければ元の例外のまま
    """
    headers = {"content-type": "application/xml"}
    if base_url is not None:
        headers["content-location"] = base_url
    parse = partial(_parse, headers=headers)
    try:
        return parse(content)
    except Exception as e:  # feedparser が壊れた記事で出す例外の型は、場所によって違う
        entries, unread = _parse_each_entry(content, parse)
        if not entries:
            raise
        logging.getLogger("intel").warning(
            f"フィードの読めない記事 {unread} 件を飛ばした({type(e).__name__})",
            extra={"extra": {"entries": len(entries), "url": base_url}},
        )
        return FeedParserDict(bozo=True, bozo_exception=e, entries=entries)


def _parse(content: bytes, *, headers: dict[str, str]) -> FeedParserDict:
    return feedparser.parse(BytesIO(content), response_headers=headers)


def _parse_each_entry(
    content: bytes, parse: Callable[[bytes], FeedParserDict]
) -> tuple[list[FeedParserDict], int]:
    """記事を 1 件ずつ、フィードの前後の部分に挟んで読む(読めた記事, 読めなかった件数)。

    読めない記事は、数値文字参照を直してもう一度だけ読む。
    """
    if content.startswith(_UTF16_BOMS):  # 下の正規表現はバイト列の ASCII の文字を探す
        content = _XML_DECLARATION.sub("", content.decode("utf-16", "replace")).encode()
    spans: list[tuple[int, int]] = []
    start = None
    for tag in _ENTRY_TAG.finditer(content):
        if not tag[1]:
            start = tag.start() if start is None else start
        elif start is not None:
            spans.append((start, tag.end()))
            start = None
    if not spans:
        return [], 0
    head, tail = content[: spans[0][0]], content[spans[-1][1] :]
    if len(content) + len(spans) * (len(head) + len(tail)) > MAX_REREAD_BYTES:
        return [], len(spans)
    entries: list[FeedParserDict] = []
    unread = 0
    for begin, end in spans:
        entry = content[begin:end]
        for written in (entry, _CHARREFS.sub(_readable_charrefs, entry)):
            try:
                entries += parse(head + written + tail).entries
                break
            except Exception:  # noqa: S112(数えて呼び出し元が WARN に出す)
                continue
        else:
            unread += 1
    return entries, unread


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
