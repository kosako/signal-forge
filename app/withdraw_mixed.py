"""ほかの記事の文と混ざった値から、取り下げの対象の文だけを除く(GH#768・設計 01 §6)。

DB は触らない。除いた値にもう一度かけても変わらないので、「かけると値が変わる行」が、対象の文の
残っている行になる(app/withdraw.py)。出来事・記事・🔖 の行の番号と並びは変えない(受信デーモンの
ボタンと、外のアプリの id が番号で指すため)。
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence

from app.digest.builder import BOOKMARK_SECTION_MAX, DEGRADED_LINE, NO_ITEMS_LINE
from app.models import (
    FOCUS_HEADING,
    NEWS_HEADING,
    NEWS_MAX_SOURCES,
    focus_names,
    parse_focus_json,
    parse_news_json,
)
from app.note_body import md_url

ERASED = "(取り下げ)"
_CARD = re.compile(r"## ([0-9]+)\. ")
_ERASED_EVENT = [f"- {ERASED}", "  ", "  "]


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


def erase_markdown(
    markdown: str,
    *,
    listed: Sequence[int],
    bookmarks: Sequence[int],
    urls: Mapping[int, str],
    news: str | None,
    trend: str | None,
    focus: str | None,
    items: Collection[int],
    topics: Collection[int],
) -> str:
    """digests.markdown から、対象の話題の名前・出来事・🔖 の行・記事のカードを除く。

    app/digest/builder.py の _render_markdown が並べた順に、先頭から全部の行を読む。台帳(同じ行の
    ほかの列と、記事の URL)と 1 か所でも合わなければ Unreadable。カードの点数は DB に残っていない
    ので、組み立て直さずに切り取る。本文と台帳は、片方だけ対象の文を除いた後でもよい。
    """
    lines = markdown.split("\n")
    if not urls.keys() >= {*listed, *bookmarks}:
        raise Unreadable
    at = 0  # 次に読む行

    def block(*heads: str) -> int:
        """heads で始まる行が 1 行ずつ続き、空行で終わる部分を読む。返すのは始まりの行。

        改行で終わる head は、行の全体と比べる。値に改行が入っていると、行の数が合わなくなる。
        """
        nonlocal at
        start, at = at, at + len(heads) + 1
        found = [f"{line}\n" for line in lines[start:at]]
        if len(found) != len(heads) + 1 or not all(map(str.startswith, found, (*heads, "\n"))):
            raise Unreadable
        return start

    block("# 朝のダイジェスト ")
    if lines[at : at + 1] == [DEGRADED_LINE]:
        block(DEGRADED_LINE)
    entries = parse_focus_json(focus) or []
    if entries and "".join(lines[at : at + 1]).startswith(f"{FOCUS_HEADING}: "):
        start = block(f"{FOCUS_HEADING}: ")
        if topic_hits(focus, topics):
            names = focus_names(parse_focus_json(erase_topics(focus, topics)) or [])
            lines[start] = f"{FOCUS_HEADING}: " + ("・".join(names) or ERASED)
    elif focus_names(entries):
        raise Unreadable
    if events := parse_news_json(news):
        # 出来事 1 つは、見出し・要約・リンクの 3 行
        start = block(f"## {NEWS_HEADING}\n", *["- ", "  ", "  "] * len(events)) + 1
        hits = event_hits(news, items)
        for index, event in enumerate(events):
            row = slice(start + 3 * index, start + 3 * index + 3)
            known = [f"- {event.label}", f"  {event.summary}"]
            if event.label != ERASED and lines[row] != _ERASED_EVENT and lines[row][:2] != known:
                raise Unreadable
            if index in hits:
                lines[row] = _ERASED_EVENT
    elif trend:  # 出来事に分けていない前の配信は、文がそのまま入っている
        block(*(f"{line}\n" for line in trend.split("\n")))
    if bookmarks:
        shown = bookmarks[:BOOKMARK_SECTION_MAX]
        size = len(shown) + (len(bookmarks) > len(shown))  # 上限を超えた分は「他 N 件」の 1 行
        start = block(f"## 🔖 保存({len(bookmarks)}件)\n", *["- "] * size) + 1
        for row, item in enumerate(shown, start):
            if lines[row] == f"- {ERASED}":
                continue
            if not lines[row].endswith(f"]({md_url(urls[item])})"):
                raise Unreadable
            if item in items:
                lines[row] = f"- {ERASED}"
    if not listed:
        if lines[at:] != [NO_ITEMS_LINE]:
            raise Unreadable
        return "\n".join(lines)
    cards = [(i, m[1]) for i, line in enumerate(lines) if (m := _CARD.match(line))]
    if [number for _, number in cards] != [str(n) for n in range(1, len(listed) + 1)]:
        raise Unreadable
    starts = [start for start, _ in cards] + [len(lines)]
    if starts[0] != at:
        raise Unreadable
    for index in reversed(range(len(listed))):  # 後ろから切れば、前の位置がずれない
        row, erased = slice(*starts[index : index + 2]), [f"## {index + 1}. {ERASED}", ""]
        if lines[row] != erased and f"- URL: {urls[listed[index]]}" not in lines[row]:
            raise Unreadable
        if listed[index] in items:
            lines[row] = erased
    return "\n".join(lines)
