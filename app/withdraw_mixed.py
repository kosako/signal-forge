"""ほかの記事の文と混ざった値から、取り下げの対象の文だけを除く(GH#768・設計 01 §6)。

DB は触らない。除いた値にもう一度かけても変わらないので、「かけると値が変わる行」が、対象の文の
残っている行になる(app/withdraw.py)。出来事・記事・🔖 の行の番号と並びは変えない(受信デーモンの
ボタンと、外のアプリの id が番号で指すため)。
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from typing import Any

from app.digest.builder import (
    BOOKMARK_SECTION_MAX,
    NO_ITEMS_LINE,
    md_link,
    render_bookmarks,
    render_head,
)
from app.models import (
    NEWS_MAX_SOURCES,
    NewsEvent,
    NewsLink,
    NewsSection,
    parse_focus_json,
    parse_news_json,
)
from app.withdrawals import ERASED

_CARD = re.compile(r"## ([0-9]+)\. ")


def event_hits(news: str | None, items: Collection[int]) -> list[int]:
    """trend_json・news_json の出来事のうち、items のどれかを材料にしたものの位置(0 から)。"""
    return [
        index
        for index, event in enumerate(parse_news_json(news) or [])
        if not set(items).isdisjoint(event.item_ids + event.source_ids)
    ]


def unsure_events(news: str | None, items: Collection[int]) -> bool:
    """items が材料だったかを、残っている id から決められない出来事があるか。

    材料が全部分かるのは、source_ids が 1 件以上あり、残す上限より少ない出来事だけ。
    """
    if not news:
        return False
    events = parse_news_json(news)
    if events is None:
        return True
    hits = event_hits(news, items)
    return any(
        index not in hits
        and not ("source_ids" in raw and 0 < len(event.source_ids) < NEWS_MAX_SOURCES)
        for index, (event, raw) in enumerate(zip(events, json.loads(news)["events"], strict=True))
    )


def topic_hits(focus: str | None, topics: Collection[int]) -> list[int]:
    """focus_json の話題のうち、topics にあるものの位置(0 から)。"""
    entries = parse_focus_json(focus) or []
    return [index for index, entry in enumerate(entries) if entry.topic_id in topics]


def erase_events(news: str | None, items: Collection[int]) -> str | None:
    """対象の記事を材料にした出来事の、見出しと要約を除く。記事の id は残す。"""
    return _erase(news, "events", event_hits(news, items), {"label": ERASED, "summary": ""})


def erase_topics(focus: str | None, topics: Collection[int]) -> str | None:
    """対象の話題の名前を空にする(空の名前は、どの画面にも出ない。app/models.py の focus_names)。"""
    return _erase(focus, "topics", topic_hits(focus, topics), {"name": ""})


def _erase(text: str | None, key: str, hits: list[int], values: dict[str, str]) -> str | None:
    if not hits:
        return text
    data = json.loads(text)
    for index in hits:
        data[key][index] |= values
    return json.dumps(data, ensure_ascii=False)


class Unreadable(Exception):
    """本文が台帳と合わず、どこが対象の文かを決められない。"""


def erase_digest(
    row: Mapping[str, Any],
    *,
    urls: Mapping[int, str],
    items: Collection[int],
    topics: Collection[int],
) -> dict[str, str | None]:
    """digests の 1 行から対象の文を除いた、本文と、本文と同じ文の入る列の値。

    読むのは、app/digest/builder.py が 1 回で書いた行と、その行をここで作った値に書き換えた行。
    どちらも、カードより前の行は、ほかの列から組み立て直した行と全部同じになる。違えば Unreadable
    にして、本文もほかの列も変えない。🔖 の題とカードの文は、ほかの列に残っていないので、リンクの
    宛先、見出しの番号、URL の行だけを比べる。
    """
    listed, saved = json.loads(row["item_ids"]), json.loads(row["bookmark_item_ids"] or "[]")
    new = {
        "trend_json": erase_events(row["trend_json"], items),
        "trend_markdown": row["trend_markdown"],
        "focus_json": erase_topics(row["focus_json"], topics),
    }
    if new["trend_json"] != row["trend_json"]:
        new["trend_markdown"] = None  # 同じ出来事のコピー。読むのは、trend_json の無い前の配信だけ
    lines = row["markdown"].split("\n")
    head = _head(row, urls)
    if lines[: len(head)] != head:
        raise Unreadable

    marks = render_bookmarks(
        [{"title_ja": None, "title": None, "canonical_url": urls[i]} for i in saved]
    )
    found = lines[len(head) : len(head) + len(marks)]
    shown = list(enumerate(saved[:BOOKMARK_SECTION_MAX], start=1))
    for (index, item), line in zip(shown, found[1:], strict=False):
        link = md_link("", urls[item])[1:]
        if line == f"- {ERASED}" or (line.startswith("- [") and line.endswith(link)):
            marks[index] = line
    if found != marks:
        raise Unreadable
    for index, item in shown:
        if item in items:
            marks[index] = f"- {ERASED}"

    cards = lines[len(head) + len(marks) :]
    heads = [(index, match[0]) for index, line in enumerate(cards) if (match := _CARD.match(line))]
    starts = [index for index, _ in heads]
    numbers = [f"## {number}. " for number in range(1, len(listed) + 1)]
    # 記事の文に見出しと同じ形の行があれば、番号が余る
    if [number for _, number in heads] != numbers:
        raise Unreadable
    if (starts[0] != 0) if listed else (cards != [NO_ITEMS_LINE]):
        raise Unreadable
    for index in reversed(range(len(listed))):  # 後ろから替えれば、前の位置がずれない
        place = slice(starts[index], [*starts, len(cards)][index + 1])
        erased = [numbers[index] + ERASED, ""]
        url = f"- URL: {urls[listed[index]]}"
        if cards[place] != erased and cards[place][2:3] != [url]:
            raise Unreadable
        if listed[index] in items:
            cards[place] = erased
    return new | {"markdown": "\n".join([*_head(dict(row) | new, urls), *marks, *cards])}


def _head(row: Mapping[str, Any], urls: Mapping[int, str]) -> list[str]:
    """🔖 の節より前の行。builder と同じ関数で、同じ行のほかの列から組み立てる。"""
    events = [
        # 文を除いた出来事には、リンクも出さない
        NewsEvent(label, summary, ())
        if (label, summary) == (ERASED, "")
        else NewsEvent(label, summary, tuple(NewsLink(i, urls[i]) for i in linked))
        for label, summary, linked, _ in parse_news_json(row["trend_json"]) or []
    ]
    lines = render_head(
        row["digest_date"],
        degraded=row["status"] == "degraded",
        news=NewsSection(tuple(events)) if events else None,
        focus=parse_focus_json(row["focus_json"]),
    )
    if not events and row["trend_markdown"]:  # 出来事に分けていない前の配信は、文がそのまま入る
        lines += [row["trend_markdown"], ""]
    return "\n".join(lines).split("\n")  # 値に改行があっても、本文と同じ数の行にする
