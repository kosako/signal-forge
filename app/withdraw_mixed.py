"""ほかの記事の文と混ざった値から、取り下げの対象の文だけを除く(GH#768・設計 01 §6)。

DB は触らない。除いた値にもう一度かけても変わらないので、「かけると値が変わる行」が、対象の文の
残っている行になる(app/withdraw.py)。出来事・記事・🔖 の行の番号と並びは変えない(受信デーモンの
ボタンと、外のアプリの id が番号で指すため)。
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Sequence

from app.digest.builder import BOOKMARK_SECTION_MAX
from app.models import (
    FOCUS_HEADING,
    NEWS_HEADING,
    focus_names,
    parse_focus_json,
    parse_news_json,
)

ERASED = "(取り下げ)"
_CARD = re.compile(r"## ([0-9]+)\. ")


def event_hits(news: str | None, items: Collection[int]) -> list[int]:
    """trend_json・news_json の出来事のうち、items のどれかを材料にしたものの位置(0 から)。"""
    return [
        index
        for index, event in enumerate(parse_news_json(news) or [])
        if not set(items).isdisjoint(event.item_ids + event.source_ids)
    ]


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


def erase_markdown(
    markdown: str,
    *,
    listed: Sequence[int],
    bookmarks: Sequence[int],
    news: str | None,
    focus: str | None,
    items: Collection[int],
    topics: Collection[int],
) -> str | None:
    """digests.markdown から、対象の話題の名前・出来事・🔖 の行・記事のカードを除く。

    app/digest/builder.py の _render_markdown が並べた順に、上から行を数えて読む。行の数、行の頭、
    次の節の始まる位置のどれかが合わなければ、どこが対象の文かを決められないので None にする。
    カードの点数は DB に残っていないので、組み立て直さずに切り取る。news と focus は、同じ配信の
    trend_json と focus_json で、対象の文を除く前の値でも、除いた後の値でもよい。
    """
    lines = markdown.split("\n")
    at = None  # 読み終えた節の次の行。次の節は、必ずここから始まる

    def section(heading: str, heads: list[str]) -> int | None:
        """heading の次の行の位置。heads で始まる行が 1 行ずつ続かなければ None。"""
        nonlocal at
        if lines.count(heading) != 1 or (at is not None and lines[at : at + 1] != [heading]):
            return None
        start = lines.index(heading) + 1
        at = start + len(heads) + 1  # 節の後は、空行が 1 行
        found = lines[start : at - 1]
        same = len(found) == len(heads) and all(map(str.startswith, found, heads))
        return start if same else None

    if topic_hits(focus, topics):
        names = focus_names(parse_focus_json(erase_topics(focus, topics)) or [])
        found = [i for i, line in enumerate(lines) if line.startswith(f"{FOCUS_HEADING}: ")]
        if not found:
            return None
        lines[found[0]] = f"{FOCUS_HEADING}: " + ("・".join(names) or ERASED)
    if events := parse_news_json(news):
        # 出来事 1 つは、見出し・要約・リンクの 3 行
        start = section(f"## {NEWS_HEADING}", ["- ", "  ", "  "] * len(events))
        if start is None:
            return None
        for index in event_hits(news, items):
            lines[start + 3 * index : start + 3 * index + 3] = [f"- {ERASED}", "  ", "  "]
    if bookmarks:
        shown = bookmarks[:BOOKMARK_SECTION_MAX]
        size = len(shown) + (len(bookmarks) > len(shown))  # 上限を超えた分は「他 N 件」の 1 行
        start = section(f"## 🔖 保存({len(bookmarks)}件)", ["- "] * size)
        if start is None:
            return None
        for index, item in enumerate(shown):
            if item in items:
                lines[start + index] = f"- {ERASED}"
    cards = [(i, m[1]) for i, line in enumerate(lines) if (m := _CARD.match(line))]
    if [number for _, number in cards] != [str(n) for n in range(1, len(listed) + 1)]:
        return None
    starts = [start for start, _ in cards] + [len(lines)]
    # 記事が無い配信は、カードの代わりに決まった 1 行で終わる
    if at is not None and at != (starts[0] if listed else len(lines) - 1):
        return None
    for index in reversed(range(len(listed))):  # 後ろから切れば、前の位置がずれない
        if listed[index] in items:
            lines[starts[index] : starts[index + 1]] = [f"## {index + 1}. {ERASED}", ""]
    return "\n".join(lines)
