"""受け取ったフィードを feedparser で読む(RSS コネクタと Google ニュースで共用)。

feedparser は、1 件の記事の壊れた文字参照や日時でも例外を出し、フィードを 1 件も読めなくする。
例外が出るのは、数値文字参照を文字に直す関数と、日時の書式を 1 つずつ試す関数なので、そこで受けて、
その参照や日時だけを読めないものとして扱う(GH#852)。例外にならない文書の読み方は変えない。
"""

from __future__ import annotations

from calendar import timegm
from collections.abc import Callable
from datetime import UTC, datetime
from functools import wraps
from io import BytesIO
from time import struct_time

import feedparser
from feedparser.datetimes import _date_handlers
from feedparser.html import _BaseHTMLProcessor
from feedparser.mixin import _FeedParserMixin
from feedparser.util import FeedParserDict

_REPLACEMENT = "\ufffd"


class _HighSurrogate(str):
    """上位サロゲートの参照の代わりに置く置換文字。すぐ後ろに下位の参照が続けば、1 文字に直す。"""

    surrogate: str


def _tolerate_charref(cls: type) -> None:
    """文字を表さない数値文字参照(サロゲート・範囲の外・長すぎる桁)を、例外でなく置換文字にする。"""
    original = cls.handle_charref

    @wraps(original)
    def handle_charref(self, ref: str) -> None:
        try:
            original(self, ref)
        except UnicodeEncodeError as e:  # サロゲート(絵文字を 2 つの参照に分けて書いたもの)
            pieces, surrogate = self.elementstack[-1][2], e.object
            if surrogate < "\udc00":
                pieces.append(_HighSurrogate(_REPLACEMENT))
                pieces[-1].surrogate = surrogate
            elif pieces and isinstance(pieces[-1], _HighSurrogate):
                pair = pieces[-1].surrogate + surrogate
                pieces[-1] = pair.encode("utf-16", "surrogatepass").decode("utf-16")
            else:
                pieces.append(_REPLACEMENT)
        except (ValueError, OverflowError):
            original(self, f"x{ord(_REPLACEMENT):x}")

    cls.handle_charref = handle_charref


def _tolerate_date(
    handler: Callable[[str], struct_time | None],
) -> Callable[[str], struct_time | None]:
    """日時の書式を試す関数の例外を、その書式では読めないこと(None)にする。

    feedparser も同じ扱いをするが、受ける例外の型が足りない(月が 13 の日時の IndexError など)。
    """

    @wraps(handler)
    def read(date: str) -> struct_time | None:
        try:
            return handler(date)
        except Exception:
            return None

    return read


_tolerate_charref(_FeedParserMixin)
_tolerate_charref(_BaseHTMLProcessor)  # 記事の本文の HTML を読み直すところ
_date_handlers[:] = [_tolerate_date(handler) for handler in _date_handlers]


def parse_feed(content: bytes, *, base_url: str | None = None) -> FeedParserDict:
    """本文をフィードとして読む。相対リンクは base_url を基準に絶対 URL へ解決する。

    - 本文はストリームで渡す(feedparser は str / bytes を URL やファイル名としても解釈する)
    - 基準 URI を渡す口は response_headers の content-location だけ。headers を渡すと content-type
      の無い応答は既定の文字コードが iso-8859-1 になり、XML 宣言の無い UTF-8 の属性(href 等)が
      化ける。headers なしの推定(BOM・XML 宣言・既定 utf-8)と同じになる application/xml を添える
    """
    headers = {"content-type": "application/xml"}
    if base_url is not None:
        headers["content-location"] = base_url
    return feedparser.parse(BytesIO(content), response_headers=headers)


def entry_time(parsed: struct_time | None) -> datetime | None:
    """feedparser が読んだ日時(UTC)。無いか、datetime で表せない(年が 10000 など)なら None。"""
    if not parsed:
        return None
    try:
        return datetime.fromtimestamp(timegm(parsed), tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None
