"""ほかの記事の文と混ざった所から、取り下げの対象の文だけを選ぶ(GH#768・設計 01 §6)。"""

from __future__ import annotations

import itertools
import json
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import weekly
from app.db import apply_migrations, connect
from app.digest.builder import (
    BOOKMARK_SECTION_MAX,
    NO_ITEMS_LINE,
    _render_markdown,
)
from app.focus import clean_name
from app.models import (
    FocusEntry,
    NewsEvent,
    NewsLink,
    NewsSection,
    parse_focus_json,
    parse_news_json,
)
from app.ranking.ranker import RankedItem
from app.withdraw import (
    MIXED_COLUMNS,
    Mixed,
    find_targets,
    mixed_rows,
    question_weeks,
    render_withdraw,
)
from app.withdraw_mixed import (
    ERASED,
    Unreadable,
    erase_digest,
    erase_events,
    erase_topics,
    unsure_events,
)

# --- 配信の本文 ---

URLS = {i: f"https://a.example/{i}" for i in range(40)} | {21: "https://a.example/(21)"}


def card(
    item_id: int, *, summary: str = "要約", title: str | None = None, url: str | None = None
) -> RankedItem:
    name = f"記事{item_id}。"
    return RankedItem(
        item_id=item_id,
        analysis_id=item_id,
        source_id=1,
        source_label=f"ソース {name}",
        title=None,
        canonical_url=url or URLS[item_id],
        score=80,
        summary=f"{summary} {name}",
        category="課題直結",
        recommendation_reason=f"理由 {name}",
        implication=f"示唆 {name}",
        degraded=False,
        title_ja=title or f"題 {name}",
    )


def news_of(*sources: tuple[int, ...], summary: str = "要約") -> NewsSection:
    """材料の記事ごとの出来事。文は、どの記事の出来事かが分かるようにする。"""
    return NewsSection(
        tuple(
            NewsEvent(
                label="出来事 " + "".join(f"記事{i}。" for i in ids),
                summary=f"{summary} " + "".join(f"記事{i}。" for i in ids),
                links=(NewsLink(ids[0], URLS[ids[0]]),),
                sources=ids,
            )
            for ids in sources
        )
    )


def bookmark(item_id: int) -> dict[str, str | None]:
    return {
        "title_ja": f"保存 記事{item_id}。",
        "title": None,
        "canonical_url": URLS[item_id],
    }


FOCUS = [FocusEntry(1, "話題1。", 2), FocusEntry(2, "話題2。", 1)]
TEXTS = ("markdown", "trend_markdown", "trend_json", "focus_json")


def focus_json(entries: list[FocusEntry] | None) -> str | None:
    return entries and json.dumps({"topics": [entry._asdict() for entry in entries]})


def digest(
    cards: list[RankedItem],
    *,
    news: NewsSection | None = None,
    saved: list[dict[str, str | None]] = (),
    bookmarks: list[int] = (),
    focus: list[FocusEntry] | None = None,
    degraded: bool = False,
) -> dict[str, str | None]:
    """builder が 1 回で書く、digests の 1 行。"""
    return {
        "digest_date": "2026-12-20",
        "status": "degraded" if degraded else "ok",
        "item_ids": json.dumps([item.item_id for item in cards]),
        "bookmark_item_ids": json.dumps(list(bookmarks)),
        "markdown": _render_markdown(
            "2026-12-20", cards, degraded=degraded, news=news, bookmarks=saved, focus=focus
        ),
        "trend_markdown": news and news.plain_text(),
        "trend_json": news and news.to_json(),
        "focus_json": focus_json(focus),
    }


def erase(row: dict, items: set[int], topics: set[int] = frozenset()) -> dict | None:
    """文を除いた後の行。本文がほかの列と合わなければ None。"""
    try:
        return row | erase_digest(row, urls=URLS, items=items, topics=topics)
    except Unreadable:
        return None


@pytest.mark.parametrize("news", [None, news_of((1, 5), (6,), (7, 2, 1))])
@pytest.mark.parametrize("focus", [None, FOCUS])
@pytest.mark.parametrize("saved", [0, 3, BOOKMARK_SECTION_MAX, BOOKMARK_SECTION_MAX + 2])
@pytest.mark.parametrize("cards", [0, 1, 4])
@pytest.mark.parametrize("degraded", [False, True])
def test_only_the_lines_of_the_target_leave_the_digest(news, focus, saved, cards, degraded) -> None:
    listed, bookmarks = list(range(1, cards + 1)), [2, *range(20, 19 + saved)][:saved]
    row = digest(
        [card(i) for i in listed],
        news=news,
        saved=[bookmark(i) for i in bookmarks],
        bookmarks=bookmarks,
        focus=focus,
        degraded=degraded,
    )
    markdown = row["markdown"]

    def names(text: str) -> set[str]:
        return {f"記事{i}。" for i in range(1, 40) if f"記事{i}。" in text} | {
            f"話題{i}。" for i in (1, 2) if f"話題{i}。" in text
        }

    assert erase(row, {99}, {99}) == row
    for items, topics in (({1}, set()), ({2}, {1}), ({1, 2, 20}, {2}), ({4, 6}, {1, 2})):
        after = erase(row, items, topics)
        left = after["markdown"]
        gone = {f"記事{i}。" for i in items} | {f"話題{i}。" for i in topics}
        for column in TEXTS:
            text = after[column] or ""
            assert not names(text.encode().decode("unicode_escape", "ignore")) & gone
            assert not names(text) & gone
        # 同じ出来事の材料だったほかの記事は、出来事の文からだけ消える
        shared = {f"記事{i}。" for ids in ((1, 5), (6,), (7, 2, 1)) for i in ids if items & {*ids}}
        assert names(markdown) - names(left) <= gone | shared
        assert not any(f"https://a.example/{i})" in left for i in items)
        assert not any(f"- URL: https://a.example/{i}\n" in left for i in items)
        # ほかの行は、1 行も変えない(🎯 の行だけは、残る名前で書き直す)
        rest = [line for line in left.split("\n") if line.strip() and ERASED not in line]
        kept = [line for line in rest if not line.startswith("🎯")]
        source = iter(markdown.split("\n"))
        assert all(line in source for line in kept)
        for i in set(listed) - items:
            assert markdown.count(f"示唆 記事{i}。") == left.count(f"示唆 記事{i}。")
        shown = [entry.name for entry in focus or () if entry.topic_id not in topics]
        assert [line for line in left.split("\n") if line.startswith("🎯")] == (
            ["🎯 今の重点: " + "・".join(shown)] if shown else []
        )
        # 見出しの番号は、記事を外しても詰めない(ボタンと外のアプリが番号で指す)
        assert [line.split()[1] for line in left.split("\n") if line.startswith("## ")] == [
            line.split()[1] for line in markdown.split("\n") if line.startswith("## ")
        ]
        # もう一度かけても変わらず、後から別の記事を足しても、まとめてかけた形になる
        assert erase(after, items, topics) == after
        assert erase(after, items | {3}, topics | {1}) == erase(row, items | {3}, topics | {1})


def test_a_row_erased_only_in_part_is_not_touched() -> None:
    """文を除いた値は、全部の列を一緒に書く。一部だけを書いた行は、どの組み合わせでも読まない。"""
    row = digest(
        [card(2), card(1)],
        news=news_of((1,), (2,)),
        saved=[bookmark(2), bookmark(1)],
        bookmarks=[2, 1],
        focus=[*FOCUS, FocusEntry(3, "話題3。", 1)],
    )
    done = erase(row, {1}, {1})
    columns = [column for column in TEXTS if done[column] != row[column]]
    assert columns == list(TEXTS)
    for size in range(1, len(columns)):
        for written in itertools.combinations(columns, size):
            part = row | {column: done[column] for column in written}
            # trend_markdown は、trend_json のある配信では、どこも読まないコピー
            if set(written) - {"trend_markdown"} in (set(), {*TEXTS} - {"trend_markdown"}):
                assert erase(part, {2}, {2}) == erase(row | part, {2}, {2}) is not None
                continue
            for items, topics in (({1}, {1}), ({2}, {2}), ({1}, set()), (set(), {3})):
                assert erase(part, items, topics) is None
    # 出来事の id と本文のリンクが違う配信も読まない。文だけを除いた後でも、別の出来事を消さない
    other = digest([card(3)], news=news_of((2,)))["markdown"]
    wrong = digest([card(3)], news=news_of((1,))) | {"markdown": other}
    assert erase(wrong, {1}) is None
    assert erase(wrong | {"trend_json": erase_events(wrong["trend_json"], {1})}, {1}) is None


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("digest_date", "2026-12-21"),
        ("status", "degraded"),
        ("item_ids", "[1]"),
        ("item_ids", "[1, 2, 3]"),
        ("item_ids", "[2, 1]"),
        ("item_ids", "[]"),
        ("bookmark_item_ids", None),
        ("bookmark_item_ids", "[1]"),
        ("bookmark_item_ids", "[8, 1]"),
        ("trend_json", None),
        ("trend_json", "{"),
        ("trend_json", news_of((1,)).to_json()),
        ("trend_json", news_of((1,), (3,), (4,)).to_json()),
        ("trend_json", news_of((1,), (3,), summary="別").to_json()),
        ("focus_json", None),
        ("focus_json", focus_json(FOCUS[1:])),
        ("focus_json", focus_json(FOCUS[::-1])),
    ],
)
def test_a_body_that_differs_from_the_other_columns_is_not_touched(column, value) -> None:
    row = digest(
        [card(1), card(2)],
        news=news_of((1,), (3,)),
        saved=[bookmark(1), bookmark(8)],
        bookmarks=[1, 8],
        focus=FOCUS,
    )
    assert erase(row, {1}, {1}) is not None
    assert erase(row | {column: value}, {1}, {1}) is None


# 本文の決まった行と同じ形の行。外部の文に改行が入っていれば、どれも本文に現れうる
HOSTILE = [
    "続き",
    "",
    "- 続き",
    "  続き",
    "🎯 今の重点: 偽",
    "## 📰 今日の IT ニュース",
    "## 🔖 保存(2件)",
    "- [偽](https://a.example/1)",
    "続き](https://a.example/2)",
    "- ソース: 偽",
    "- URL: https://a.example/1",
    "- URL: https://a.example/2",
    "## 1. 偽",
    "## 2. 偽",
    "## 3. 偽",
    f"- {ERASED}",
    f"## 1. {ERASED}",
    NO_ITEMS_LINE,
]
FIELDS = ("label", "summary", "saved", "title", "body")


def _tangled(field: str, text: str, cards: int, *, first: bool = True) -> dict:
    """記事 2 の field の文に text を続けた配信。記事 1 が対象で、first なら記事 2 が先に並ぶ。"""
    more = {name: f"{name} 記事2。{text if name == field else ''}" for name in FIELDS}
    order = 1 if first else -1
    events = news_of((1,), (2,)).events
    events = (NewsEvent(more["label"], more["summary"], events[1].links, (2,)), events[0])
    return digest(
        [card(2, title=more["title"], summary=more["body"]), card(1)][::order][:cards],
        news=NewsSection(events[::order]),
        saved=[bookmark(2) | {"title_ja": more["saved"]}, bookmark(1)][::order],
        bookmarks=[2, 1][::order],
        focus=FOCUS,
    )


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize(
    ("field", "cards"),
    [(field, cards) for field in FIELDS for cards in (0, 2) if cards or field in FIELDS[:3]],
)
def test_line_breaks_in_the_text_of_others_never_move_the_cut(field, cards, first) -> None:
    read = 0
    clean = erase(_tangled(field, "", cards, first=first), {1}, {1})["markdown"]
    for size in (1, 2, 3) if first else (1, 2):  # 3 行は、対象が後ろに並ぶ形だけで見る
        for lines in itertools.product(HOSTILE, repeat=size):
            tail = "\n" + "\n".join(lines)
            left = erase(_tangled(field, tail, cards, first=first), {1}, {1})
            if left is None:
                continue
            read += 1
            # 記事 2 の文は、改行の後も含めて 1 行も変わらない。対象の文は残らない
            assert "記事1。" not in left["markdown"] and "話題1。" not in left["markdown"]
            mark = f"{field} 記事2。"
            assert left["markdown"] == clean.replace(mark, mark + tail)
    # 🔖 の題はほかの列に残っていないので、改行が入れば読めない。ほかは、紛れなければ読める
    assert (read > 0) == (field != "saved")


@pytest.mark.parametrize("cards", [0, 2])
def test_a_line_more_or_less_never_moves_the_cut(cards) -> None:
    row = _tangled("", "", cards)
    lines = row["markdown"].split("\n")
    end = lines.index("## 1. title 記事2。") if cards else len(lines)

    def cut(changed: list[str]) -> str | None:
        left = erase(row | {"markdown": "\n".join(changed)}, {1}, {1})
        return left and left["markdown"]

    assert cut(lines) is not None
    # カードより前は、🔖 の題のほかが 1 行でも違えば読まない。途中で切れた本文も読まない
    broken = [lines[:i] for i in range(end)]
    broken += [lines[:i] + lines[i + 1 :] for i in range(end)]
    broken += [[*lines[:i], more, *lines[i:]] for i in range(end) for more in HOSTILE]
    broken += [
        [*lines[:i], more, *lines[i + 1 :]]
        for i in range(end)
        for more in ("別の行", *HOSTILE)
        if more != lines[i]
    ]
    read = [changed for changed in broken if cut(changed) is not None]
    row_of_target = lines.index("- [保存 記事1。](https://a.example/1)")
    assert read == [
        [*lines[:i], more, *lines[i + 1 :]]
        for i, more in (
            (row_of_target - 1, f"- {ERASED}"),
            (row_of_target, "- [偽](https://a.example/1)"),
            (row_of_target, f"- {ERASED}"),
        )
    ]
    # カードの中で行が増えても減っても、ほかの記事の行は変えない
    for i in range(end, len(lines)):
        for changed in (
            lines[:i] + lines[i + 1 :],
            *([*lines[:i], more, *lines[i:]] for more in HOSTILE),
        ):
            left = cut(changed)
            if left is not None:
                assert "記事1。" not in left
                others = [line for line in changed[end:] if "記事2。" in line]
                assert [line for line in left.split("\n")[end - 2 :] if "記事2。" in line] == others


def test_the_url_of_a_card_is_read_only_on_its_own_line() -> None:
    # 別の記事のカードの文に、対象の URL の行がある
    row = digest([card(2, summary="前\n- URL: https://a.example/1\n後")])
    assert erase(row, {2})["markdown"].endswith(f"\n## 1. {ERASED}\n")
    assert erase(row | {"item_ids": "[1]"}, {1}) is None


def test_the_link_of_a_saved_article_is_read_as_the_builder_writes_it() -> None:
    for url in ("https://a.example/a b", "https://a.example/(a) b", "https://a.example/%20"):
        row = digest(
            [card(3)],
            saved=[bookmark(1) | {"canonical_url": url}, bookmark(2)],
            bookmarks=[1, 2],
        )
        new = erase_digest(row, urls=URLS | {1: url}, items={1}, topics=set())
        assert f"\n- {ERASED}\n- [保存 記事2。](" in new["markdown"]


def test_the_trend_of_an_old_digest_is_read_as_it_is() -> None:
    row = digest([card(1), card(2)], focus=FOCUS)
    head, focus, rest = row["markdown"].split("\n\n", 2)
    trend = "前の版の文\n\n- 続き"
    old = row | {"markdown": "\n\n".join((head, focus, trend, rest)), "trend_markdown": trend}
    left = erase(old, {1}, {1, 2})
    assert left["markdown"].startswith(f"{head}\n\n{trend}\n\n## 1. {ERASED}\n\n## 2. ")
    assert left["trend_markdown"] == trend
    for wrong in (None, "前の版の文", "前の版\n\n- 続き", "別の文\n\n- 続き"):
        assert erase(old | {"trend_markdown": wrong}, {1}) is None


def test_erased_copies_keep_their_shape() -> None:
    news = news_of((1, 5), (6,)).to_json()
    erased = erase_events(news, {5})
    before, after = parse_news_json(news), parse_news_json(erased)
    assert [(e.label, e.summary) for e in after] == [(ERASED, ""), before[1][:2]]
    assert [e[2:] for e in after] == [e[2:] for e in before]
    # source_ids の無い前の配信は、リンクの記事を材料とみなす
    old = json.loads(news)
    del old["events"][0]["source_ids"]
    assert parse_news_json(erase_events(json.dumps(old), {1}))[0].label == ERASED
    topics = parse_focus_json(erase_topics(focus_json(FOCUS), {2}))
    assert topics == [FOCUS[0], FOCUS[1]._replace(name="")]
    for text in (None, "", "{", "[]", '{"events": 1, "topics": 1}'):
        assert (erase_events(text, {1}), erase_topics(text, {1})) == (text, text)


# --- 台帳 ---

DAY = "2026-12-20"  # 日曜
AT = "2026-12-18T02:00:00Z"
MADE = datetime(2026, 12, 19, 21, 40, tzinfo=UTC)  # 週の問いを作った時刻
POST = "https://x.com/i/web/status/"


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed'), ('x', 'x:bookmark')")
    yield conn
    conn.close()


def iso(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def add_item(conn, name: str, url: str | None = None, *, at: str = AT) -> int:
    url = url or f"https://a.example/{name}"
    item_id = conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, title, content_hash, status, "
        "fetched_at) VALUES (1, ?, ?, ?, ?, 'analyzed', ?)",
        (url, url, name, f"sha256:{name}", at),
    ).lastrowid
    conn.execute(
        "INSERT INTO analyses (item_id, title_ja, summary, category, topic, relevance_score, "
        "novelty, recommendation_reason, implication, degraded, engine, model, prompt_version, "
        "input_hash, analyzed_at) VALUES (?, ?, 's', '課題直結', 't', 80, 'new', 'r', 'i', 0, "
        "'codex-cli', 'm', 'v', ?, ?)",
        (item_id, name, name, at),
    )
    return item_id


def add_digest(
    conn,
    items: list[int] = (),
    *,
    bookmarks: list[int] = (),
    day: str = DAY,
    news: NewsSection | None = None,
    focus: list[FocusEntry] | None = None,
    at: str = AT,
) -> int:
    urls = dict(conn.execute("SELECT id, canonical_url FROM items").fetchall())
    cards = [card(i, url=urls[i]) for i in items]
    news = news and NewsSection(
        tuple(
            replace(e, links=tuple(NewsLink(link.item_id, urls[link.item_id]) for link in e.links))
            for e in news.events
        )
    )
    saved = [bookmark(i) | {"canonical_url": urls[i]} for i in bookmarks]
    markdown = _render_markdown(day, cards, degraded=False, news=news, bookmarks=saved, focus=focus)
    values = (news and news.to_json(), focus_json(focus))
    digest_id = conn.execute(
        "INSERT INTO digests (digest_date, generated_at, markdown, item_ids, item_count, "
        "bookmark_item_ids, trend_markdown, trend_json, focus_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            day,
            at,
            markdown,
            json.dumps(list(items)),
            len(items),
            json.dumps(list(bookmarks)),
            news and news.plain_text(),
            *values,
        ),
    ).lastrowid
    add_header(conn, digest_id, *values, at=at)
    return digest_id


def add_header(conn, digest_id: int, news: str | None, focus: str | None, *, at: str = AT) -> int:
    message = conn.execute("SELECT count(*) + 1 FROM digest_messages").fetchone()[0]
    return conn.execute(
        "INSERT INTO digest_messages (digest_id, message_id, news_json, focus_json, sent_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (digest_id, message, news, focus, at),
    ).lastrowid


def add_topic(conn, name: str, *subjects: str) -> int:
    topic = conn.execute(
        "INSERT INTO focus_topics (name, terms, created_at) VALUES (?, ?, ?)",
        (name, json.dumps([name], ensure_ascii=False), AT),
    ).lastrowid
    for subject in subjects:
        conn.execute(
            "INSERT INTO focus_evidence (signal_kind, signal_ref, topic_id, subject, observed_at) "
            "SELECT 'x_self_rt', count(*) + 1, ?, ?, ? FROM focus_evidence",
            (topic, subject, AT),
        )
    return topic


def add_question(
    conn, text: str, *, day: str = DAY, topic: int | None = None, status: str | None = None
) -> int:
    made = iso(MADE + (datetime.fromisoformat(day) - datetime.fromisoformat(DAY)))
    question = conn.execute(
        "INSERT INTO weekly_questions (week_date, position, kind, question, evidence_json, "
        "prompt_version, created_at, focus_topic_id, profile_line) SELECT ?, count(*) + 1, "
        "'other', ?, ?, 'v', ?, ?, ? FROM weekly_questions WHERE week_date = ?",
        (day, text, json.dumps([{"kind": "note", "title": text}]), made, topic, text, day),
    ).lastrowid
    if status:
        conn.execute(
            "INSERT INTO weekly_profile_proposals (question_id, section, line, status, "
            "decided_at) VALUES (?, 'up', ?, ?, ?)",
            (question, text, status, None if status == "proposed" else AT),
        )
    return question


def add_investigation(conn, item_ids: list[int], *, at: str = AT) -> int:
    conn.execute(
        "INSERT OR IGNORE INTO digests (id, digest_date, markdown, item_ids, item_count) "
        "VALUES (900, '2026-01-01', '', '[]', 0)"
    )
    return conn.execute(
        "INSERT INTO news_investigations (digest_id, event_index, label, summary, item_ids, "
        "requested_at) SELECT 900, count(*) + 1, '見出し', '要約', ?, ? FROM news_investigations",
        (json.dumps(item_ids), at),
    ).lastrowid


def withdraw(conn, items: list[int]) -> None:
    """外のアプリへの取り下げの記録。手順では、文を消す前に入れる。"""
    conn.executemany(
        "INSERT INTO withdrawals (kind, ref_id) VALUES ('item', ?)", [(i,) for i in items]
    )


def select(conn, *items: int, weeks: tuple[str, ...] = ()) -> Mixed:
    """対象の行。取り下げの記録を先に入れても変わらず、除いた値を書くと 0 行になる。

    候補の週は、どちらでも変わらない。
    """
    targets = find_targets(conn, [], list(items), weeks=weeks)
    mixed, candidates = mixed_rows(conn, targets), question_weeks(conn, targets)
    conn.execute("BEGIN")
    withdraw(conn, targets.items)
    assert (mixed_rows(conn, targets), question_weeks(conn, targets)) == (mixed, candidates)
    for change in mixed.changes:
        columns = ", ".join(f"{column} = ?" for column in change.values)
        conn.execute(
            f"UPDATE {change.table} SET {columns} WHERE id = ?",
            (*change.values.values(), change.id),
        )
    assert mixed_rows(conn, targets).changes == []
    assert question_weeks(conn, targets) == candidates
    # 文を消した週は、--week を付けなくても、もう候補に出ない
    assert question_weeks(conn, replace(targets, weeks=[])) == candidates
    conn.execute("ROLLBACK")
    return mixed


def rows(mixed: Mixed) -> list[tuple[str, int]]:
    return [(change.table, change.id) for change in mixed.changes]


def candidate(report: str, label: str) -> str:
    [line] = [line for line in report.splitlines() if line.startswith(f"  {label}")]
    return line.rpartition(": ")[2]


def test_every_mixed_column_loses_only_the_text_of_the_target(conn) -> None:
    ids = {name: add_item(conn, name) for name in ("対象", "対照", "ほか")}
    found = {}
    for name, day in (("対象", DAY), ("対照", "2026-12-06")):
        item = ids[name]
        topic = add_topic(conn, f"{name}の話題", f"item:{item}")
        # 入れ替え中の枠は、同時に 1 本だけ
        slot = ("approved", 1, "元の枠") if name == "対象" else ("declined", None, None)
        conn.execute(
            "INSERT INTO focus_x_slots (topic_id, activated_at, query, status, slot, "
            "replaced_query) VALUES (?, ?, ?, ?, ?, ?)",
            (topic, AT, f"{name}の検索", *slot),
        )
        match = conn.execute(
            "INSERT INTO focus_matches (digest_date, item_id, topic_id, reason, prompt_version) "
            "VALUES (?, ?, ?, ?, 'v')",
            (day, ids["ほか"], topic, f"{name}の話題に当たる"),
        ).lastrowid
        event = NewsEvent(f"{name}の出来事", f"{name}の要約", (), (item,))
        digest = add_digest(
            conn,
            [ids["ほか"], item],
            day=day,
            news=NewsSection((event, *news_of((ids["ほか"],)).events)),
            focus=[FocusEntry(topic, f"{name}の話題", 1), FocusEntry(99, "残る話題", 1)],
        )
        question = add_question(conn, f"{name}の問い", day=day, status="applied")
        found[name] = {
            "digests": digest,
            "digest_messages": digest,
            "focus_topics": topic,
            "focus_matches": match,
            "focus_x_slots": topic,
            "weekly_questions": question,
            "weekly_profile_proposals": question,
        }
    mixed = select(conn, ids["対象"], weeks=(DAY,))
    assert dict(rows(mixed)) == found["対象"]
    assert {c.table: set(c.values) for c in mixed.changes} == {
        table: set(columns) for table, columns in MIXED_COLUMNS.items()
    }
    erased = {c.table: json.dumps(c.values, ensure_ascii=False) for c in mixed.changes}
    assert all("対象" not in text for text in erased.values())
    assert "残る話題" in erased["digest_messages"]
    assert f"示唆 記事{ids['ほか']}。" in erased["digests"]

    # 丸ごと消える文は、消す前に人が見られるように出す
    written = conn.total_changes
    report = render_withdraw(conn, [], [ids["対象"]], (), [DAY])
    assert (conn.total_changes, conn.in_transaction) == (written, False)
    assert "対照" not in report
    start = report.index("ほかの記事の文と混ざっている所")
    texts = report[start : report.index("自分で書いた文", start)].splitlines()[1:-1]
    assert texts == [
        f"  配信 {DAY}",
        "    出来事「対象の出来事」: 対象の要約",
        f"  話題 {found['対象']['focus_topics']}",
        '    名前と検索の語: 対象の話題 ["対象の話題"]',
        f"    記事 {ids['ほか']} を当てた理由({DAY}): 対象の話題に当たる",
        "    X の検索の枠(approved): 対象の検索",
        f"  週の問い {DAY} の 1 問目",
        "    対象の問い",
        "    根拠の題: 対象の問い",
        "    関心プロファイルに足す 1 行: 対象の問い"
        "(承認済み。関心プロファイルの file からも、人が消す)",
    ]
    assert candidate(report, "本文がほかの列と合わず") == "なし"
    assert candidate(report, "Daily の") == DAY


def test_a_daily_note_links_to_bookmarks_the_text_does_not_show(conn) -> None:
    items = [add_item(conn, f"{n}番") for n in range(1, 13)]
    add_digest(conn, bookmarks=items)
    add_digest(conn, bookmarks=items[:1], day="2026-12-21")
    report = render_withdraw(conn, [], items[-1:])
    assert candidate(report, "本文がほかの列と合わず") == "なし"
    assert (candidate(report, "Daily の"), rows(select(conn, items[-1]))) == (DAY, [])


def test_headers_from_before_a_forced_rebuild_are_read_one_by_one(conn) -> None:
    item, other = add_item(conn, "対象"), add_item(conn, "ほか")
    digest = add_digest(conn, [other], news=news_of((other,)))
    erasable = news_of((item,)).to_json()
    conn.execute("UPDATE digest_messages SET superseded_at = ?, news_json = ?", (AT, erasable))
    [old] = conn.execute("SELECT id FROM digest_messages").fetchone()
    add_header(conn, digest, news_of((other,)).to_json(), None)
    mixed = select(conn, item)
    assert rows(mixed) == [("digest_messages", old)]
    report = render_withdraw(conn, [], [item])
    assert f"出来事 記事{item}。" in report
    assert candidate(report, "Daily の") == DAY


def test_a_digest_that_was_never_sent_can_have_a_daily_note(conn) -> None:
    item = add_item(conn, "対象")
    add_digest(conn, [item])
    conn.execute("DELETE FROM digest_messages")
    assert candidate(render_withdraw(conn, [], [item]), "Daily の") == DAY


def test_the_report_asks_to_search_the_vault_as_well(conn) -> None:
    """送る前に作り直した配信の Daily は、DB から日付が分からない。"""
    report = render_withdraw(conn, [], [add_item(conn, "対象")])
    assert "記事の id、URL、話題の名前でも vault を探す\n" in report


def test_a_card_from_before_a_forced_rebuild_is_still_in_the_daily_note(conn) -> None:
    item, other = add_item(conn, "対象"), add_item(conn, "ほか")
    later = add_digest(conn, [other], day="2026-12-21")
    digest = add_digest(conn, [other])
    conn.executemany(
        "INSERT INTO digest_messages (digest_id, item_id, message_id, sent_at, superseded_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [(digest, item, 98, AT, AT), (later, other, 99, AT, None)],
    )
    assert rows(select(conn, item)) == []
    assert candidate(render_withdraw(conn, [], [item]), "Daily の") == DAY


def test_a_digest_that_cannot_be_split_is_listed(conn) -> None:
    item = add_item(conn, "対象")
    header = add_digest(conn, [item], news=news_of((item,)))
    before = conn.execute("SELECT * FROM digests").fetchone()
    # 本文と記録のどちらが違っても、digests の行は変えない。ヘッダのコピーは、それだけで読める
    for column, value in (
        ("markdown", "形の違う本文"),
        ("trend_json", news_of((39, item)).to_json()),
    ):
        conn.execute(f"UPDATE digests SET {column} = ?", (value,))
        mixed = select(conn, item)
        assert (rows(mixed), mixed.unreadable) == ([("digest_messages", header)], [DAY])
        report = render_withdraw(conn, [], [item])
        assert candidate(report, "本文がほかの列と合わず") == DAY
        assert candidate(report, "Daily の") == DAY
        conn.execute(f"UPDATE digests SET {column} = ?", (before[column],))
    assert len(rows(select(conn, item))) == 2


def test_news_without_its_sources_is_a_candidate_on_the_day_of_the_analysis(conn) -> None:
    # 分析は JST の 12-18。材料の id が無い配信、読めない配信、上限まで埋まった配信
    item = add_item(conn, "対象", at="2026-12-17T15:00:00Z")
    others = [add_item(conn, f"ほか{n}") for n in range(8)]
    label = "今日のニュースの、材料の記事が分からない配信"

    def shown() -> str:
        return candidate(render_withdraw(conn, [], [item]), label)

    for day in ("2026-12-17", "2026-12-18", "2026-12-19"):
        add_digest(conn, day=day, news=news_of(tuple(others[:7])))
    assert shown() == "なし"
    conn.execute("UPDATE digests SET trend_json = NULL")
    assert shown() == "2026-12-18"
    conn.execute("UPDATE digests SET trend_json = '{}'")
    assert shown() == "2026-12-18"
    conn.execute("UPDATE digests SET trend_json = ?", (news_of(tuple(others)).to_json(),))
    assert shown() == "2026-12-18"
    conn.execute("UPDATE digests SET trend_json = ?", (news_of((item, *others[:7])).to_json(),))
    assert shown() == "なし"
    # 別の出来事を消して trend_markdown が空でも、--force の前のヘッダだけに残っていても見る
    full = news_of(tuple(others)).to_json()
    conn.execute("UPDATE digests SET trend_json = ?, trend_markdown = NULL", (full,))
    assert shown() == "2026-12-18"
    conn.execute("UPDATE digests SET trend_json = NULL")
    assert shown() == "なし"
    conn.execute("UPDATE digest_messages SET superseded_at = ?, news_json = ?", (AT, full))
    assert shown() == "2026-12-18"
    conn.execute("UPDATE digest_messages SET news_json = NULL")
    conn.execute("UPDATE digests SET trend_markdown = '文'")
    conn.execute("UPDATE analyses SET degraded = 1")
    assert shown() == "なし"


@pytest.mark.parametrize(
    ("change", "unsure"),
    [
        ({}, False),
        ({"source_ids": [1], "item_ids": []}, False),  # 対象が材料だと分かっている
        ({"source_ids": [], "item_ids": [1]}, False),
        ({"source_ids": [], "item_ids": []}, True),
        ({"source_ids": [], "item_ids": [2]}, True),
        ({"source_ids": list(range(2, 9))}, False),  # 残す上限は 8 件
        ({"source_ids": list(range(2, 10))}, True),
        ({"source_ids": list(range(1, 9))}, False),
        ({"source_ids": None}, True),  # 形が違う
    ],
)
def test_the_materials_of_an_event_are_known_only_from_all_its_ids(change, unsure) -> None:
    event = {"label": "見出し", "summary": "要約", "item_ids": [2], "source_ids": [2, 3]}
    known = event | {"label": "別"}
    news = json.dumps({"events": [known, event | change]})
    assert unsure_events(news, {1}) == unsure
    # source_ids の無い前の配信には、リンクにした記事しか残っていない
    del event["source_ids"]
    assert unsure_events(json.dumps({"events": [event, known]}), {1})
    assert not unsure_events(json.dumps({"events": [event, known]}), {2})
    assert (unsure_events(None, {1}), unsure_events("{", {1})) == (False, True)


def test_a_topic_is_a_target_only_when_all_its_evidence_is(conn) -> None:
    item, other = add_item(conn, "対象", f"{POST}1234"), add_item(conn, "ほか")
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, observed_at, item_id) "
        "VALUES ('bookmark', '77', '2026-01-01T00:00:00Z', ?)",
        (item,),
    )
    investigation = add_investigation(conn, [item], at="2026-01-01T00:00:00Z")
    own = (f"item:{item}", "tweet:1234", "tweet:77", f"investigation:{investigation}")
    alone = [add_topic(conn, f"話題 {subject}", subject) for subject in own]
    alone.append(add_topic(conn, "全部", *own))
    shared = add_topic(conn, "半分\n続き", *own, f"item:{other}")
    for name, subject in (("別", f"item:{other}"), ("別の投稿", "tweet:12345")):
        add_topic(conn, name, subject)
    add_topic(conn, "証拠なし")
    targets = find_targets(conn, [], [item])
    assert (targets.topics, targets.shared_topics) == (alone, [shared])
    assert rows(select(conn, item)) == [("focus_topics", topic) for topic in alone]
    # ほかの記事を話題に当てた理由の文にも、話題の名前が入る
    for day, matched, topic in (
        (DAY, other, alone[0]),
        ("2026-12-19", other, shared),
        (DAY, item, shared),
    ):
        conn.execute(
            "INSERT INTO focus_matches (digest_date, item_id, topic_id, reason, prompt_version) "
            "VALUES (?, ?, ?, ?, 'v')",
            (day, matched, topic, f"話題 {topic} の理由\x1b"),
        )
    assert [i for table, i in rows(select(conn, item)) if table == "focus_matches"] == [1, 3]
    report = render_withdraw(conn, [], [item])
    assert candidate(report, "対象のほかにも証拠がある") == f"{shared}(半分\\n続き)"
    assert f"    記事 {other} を当てた理由({DAY}): 話題 {alone[0]} の理由\\u001b\n" in report
    assert f"記事 {item} を当てた理由({DAY}): 話題 {shared} の理由" in report
    assert f"記事 {other} を当てた理由(2026-12-19)" not in report


def test_articles_found_with_the_words_of_the_topic_are_candidates(conn) -> None:
    item = add_item(conn, "対象")
    found = [add_item(conn, f"ほか{n}") for n in range(5)]
    topic = add_topic(conn, "対象の語", f"item:{item}")
    conn.execute(
        "INSERT INTO focus_x_slots (topic_id, activated_at, query) VALUES (?, ?, '\"対象の語\"')",
        (topic, AT),
    )
    metas = ({"query": '"対象の語"'}, {"focus_query": "対象の語"}, {"query": "枠"}, {}, None)
    for i, meta in zip((*found, item), (*metas, metas[0]), strict=True):
        payload = None if meta is None else json.dumps({"meta": meta}, ensure_ascii=False)
        conn.execute("UPDATE items SET raw_payload = ? WHERE id = ?", (payload, i))
    report = render_withdraw(conn, [], [item])
    label = "対象の話題の検索の語で集めた記事"
    assert candidate(report, label) == ", ".join(map(str, found[:2]))


# --- 週の問い ---


def _signal(kind: str, value: str) -> Callable[[sqlite3.Connection, int, str], None]:
    def add(conn: sqlite3.Connection, item: int, at: str) -> None:
        conn.execute(
            "INSERT INTO signals (kind, item_id, value, signal_date, created_at) "
            "VALUES (?, ?, ?, '2026-12-20', ?)",
            (kind, item, value, at),
        )

    return add


def _x_signal(kind: str) -> Callable[[sqlite3.Connection, int, str], None]:
    def add(conn: sqlite3.Connection, item: int, at: str) -> None:
        # いいねとリポストの行は記事を指さず、投稿の ID だけで分かる
        conn.execute(
            "INSERT INTO x_signals (kind, tweet_id, text_excerpt, observed_at, item_id) "
            "VALUES (?, '1234', '抜粋', ?, ?)",
            (kind, at, item if kind == "bookmark" else None),
        )

    return add


def _note(conn: sqlite3.Connection, item: int, at: str) -> None:
    conn.execute(
        "INSERT INTO item_notes (item_id, note, created_at) VALUES (?, '感想', ?)", (item, at)
    )


def _dismissal(conn: sqlite3.Connection, item: int, at: str) -> None:
    conn.execute("INSERT INTO dig_dismissals (item_id, dismissed_at) VALUES (?, ?)", (item, at))


MATERIALS = {
    **{label: _signal("reaction", value) for value, label in weekly._REACTION_KINDS.items()},
    "note": _note,
    "read": _signal("followup_dig", "yes"),
    "dismissed": _dismissal,
    **{f"x_{kind}": _x_signal(kind) for kind in ("bookmark", "like", "self_rt")},
    "investigation": lambda conn, item, at: add_investigation(conn, [item], at=at),
}


LATER = "2026-12-27"  # DAY の次の週


def add_weeks(conn, *days: str) -> None:
    for day in days:
        add_question(conn, f"{day} の問い", day=day)


@pytest.mark.parametrize("kind", weekly.SIGNAL_LABELS)
def test_the_week_that_used_the_target_is_listed_first(conn, kind) -> None:
    """週の材料の種類を足したら、その種類の行も、先に見る週の条件に入れる。"""
    item = add_item(conn, "対象", f"{POST}1234", at="2026-12-12T00:00:00Z")
    MATERIALS[kind](conn, item, AT)
    # 対象の条件は、週の問いの材料を集める所と別に書いてある。種類ごとに、同じ行を見ている
    assert [material.kind for material in weekly.collect_signals(conn, MADE)] == [kind]
    add_weeks(conn, "2026-12-13", DAY, LATER, "2027-01-03")
    # 記録があっても、LLM が読んだとは限らないので、自動では選ばない
    assert rows(select(conn, item)) == []
    assert question_weeks(conn, find_targets(conn, [], [item])) == (
        [DAY],
        ["2026-12-13", LATER, "2027-01-03"],
    )
    report = render_withdraw(conn, [], [item])
    assert candidate(report, "週の問いのうち、作る前に") == DAY
    assert candidate(report, "ほかの、対象が DB に") == f"2026-12-13, {LATER}, 2027-01-03"


@pytest.mark.parametrize(
    ("kind", "later"),
    [
        # 外のアプリへの取り下げを記録した
        ("note", "INSERT INTO withdrawals (kind, ref_id, withdrawn_at) VALUES ('item', 1, :at)"),
        # 同じ種類の新しい材料が、上限より多く入った
        (
            "note",
            "INSERT INTO item_notes (item_id, note, created_at) WITH RECURSIVE n(i) AS"
            f" (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < {weekly.MAX_PER_KIND})"
            " SELECT 2, '感想', '2026-12-19T00:00:00Z' FROM n",
        ),
        # 読んだを取り消した
        (
            "read",
            "INSERT INTO signals (kind, item_id, value, signal_date, created_at)"
            " VALUES ('followup_dig', 1, 'no', '2026-12-19', '2026-12-19T00:00:00Z')",
        ),
        # 「不要」を戻した
        ("dismissed", "DELETE FROM dig_dismissals"),
        # 抜粋の期限が切れた
        ("x_like", "UPDATE x_signals SET text_excerpt = NULL"),
        # 失敗した調査を頼み直した
        ("investigation", "UPDATE news_investigations SET requested_at = '2026-12-25T00:00:00Z'"),
    ],
)
def test_a_week_that_used_the_target_never_leaves_the_candidates(conn, kind, later) -> None:
    """材料に入ったかを後から決められなくなる動きがあっても、その週は候補に残る。"""
    item, _ = add_item(conn, "対象", f"{POST}1234"), add_item(conn, "ほか")
    MATERIALS[kind](conn, item, AT)
    [used] = weekly.collect_signals(conn, MADE)
    add_weeks(conn, DAY)
    conn.execute(later, {"at": iso(MADE - timedelta(days=2))} if ":at" in later else {})
    # 今の DB から材料を集め直しても、対象は出てこない
    assert used.at not in [material.at for material in weekly.collect_signals(conn, MADE)]
    near, others = question_weeks(conn, find_targets(conn, [], [item]))
    assert near + others == [DAY]


def test_a_like_stays_with_the_week_after_its_bookmark_is_linked_to_a_withdrawn_article(
    conn,
) -> None:
    item = add_item(conn, "対象")
    conn.execute(
        "INSERT INTO withdrawals (kind, ref_id, withdrawn_at) VALUES ('item', ?, ?)", (item, AT)
    )
    _x_signal("like")(conn, item, AT)
    assert [material.kind for material in weekly.collect_signals(conn, MADE)] == ["x_like"]
    add_weeks(conn, DAY)
    _x_signal("bookmark")(conn, item, "2026-12-25T00:00:00Z")  # 記事との対応が、後から分かった
    assert weekly.collect_signals(conn, MADE) == []
    assert question_weeks(conn, find_targets(conn, [], [item])) == ([DAY], [])


@pytest.mark.parametrize("entered", ["item", "x_signal", "investigation", "topic"])
def test_only_the_weeks_before_the_target_entered_are_left_out(conn, entered) -> None:
    """対象が DB に入った時刻は、一番早い行で決まる。同じ秒に作った週は、候補に残す。"""
    late = "2027-06-01T00:00:00Z"
    item = add_item(conn, "対象", at=late)
    days = ["2026-12-06", "2026-12-13", DAY, LATER]
    add_weeks(conn, *days)

    def weeks(at: datetime) -> list[str]:
        if entered == "item":
            conn.execute("UPDATE items SET fetched_at = ?", (iso(at),))
        elif entered == "x_signal":  # いいねの後に、同じ投稿のブックマークが記事を指した
            _x_signal("like")(conn, item, iso(at))
            _x_signal("bookmark")(conn, item, late)
        elif entered == "investigation":
            add_investigation(conn, [item], at=late)
            day = (at + timedelta(hours=9)).strftime("%Y-%m-%d")
            conn.execute("UPDATE digests SET digest_date = ?", (day,))
        else:  # 証拠の一部が消えて、話題が記事より古く見える
            add_topic(conn, "対象の話題", f"item:{item}")
            conn.execute("UPDATE focus_topics SET created_at = ?", (iso(at),))
        near, others = question_weeks(conn, find_targets(conn, [], [item]))
        conn.execute("DELETE FROM x_signals")
        conn.execute("DELETE FROM news_investigations")
        conn.execute("DELETE FROM focus_evidence")
        conn.execute("DELETE FROM focus_topics")
        return sorted(near + others)

    made = MADE - timedelta(weeks=1)  # 2026-12-13 の問いを作った時刻
    if entered == "investigation":  # 日付しか見ないので、その日の始まりから
        assert weeks(made) == days[1:]
        assert weeks(made + timedelta(days=1)) == days[2:]
    else:
        assert weeks(made) == days[1:]
        assert weeks(made + timedelta(seconds=1)) == days[2:]
    assert weeks(MADE + timedelta(weeks=8)) == []


@pytest.mark.parametrize(
    ("before", "near"),
    [
        (timedelta(days=8, seconds=1), False),
        (timedelta(days=8), True),
        (timedelta(0), True),
        (timedelta(seconds=-1), False),
    ],
)
def test_the_weeks_to_read_first_are_wider_than_the_materials(conn, before, near) -> None:
    item = add_item(conn, "対象", at="2026-12-01T00:00:00Z")
    add_weeks(conn, DAY)
    _note(conn, item, iso(MADE - before))
    expected = ([DAY], []) if near else ([], [DAY])
    assert question_weeks(conn, find_targets(conn, [], [item])) == expected
    # 集めた時刻は、作った時刻より長くて 1 時間前
    for minutes in (0, 60):
        assert near or not weekly.collect_signals(conn, MADE - timedelta(minutes=minutes))


def test_the_question_about_the_topic_is_the_only_one_selected_by_itself(conn) -> None:
    item, other = add_item(conn, "対象"), add_item(conn, "ほか")
    topics = [
        add_topic(conn, name, f"item:{i}") for name, i in (("対象の話題", item), ("別", other))
    ]
    add_question(conn, "LLM の問い", status="proposed")
    mine = add_question(conn, "対象の話題を来週も", topic=topics[0])
    add_question(conn, "別の話題を来週も", topic=topics[1])
    fixed = add_question(conn, weekly.PATROL_FALLBACK)
    conn.execute(
        "UPDATE weekly_questions SET kind = 'patrol', evidence_json = '[]' WHERE id = ?", (fixed,)
    )
    add_question(conn, "LLM の問い", day=LATER)
    # LLM の問いの無い週
    add_question(conn, "別の話題を来週も", day="2027-01-03", topic=topics[1])

    def questions(*weeks: str) -> list[int]:
        changes = rows(select(conn, item, weeks=weeks))
        return [row for table, row in changes if table == "weekly_questions"]

    assert questions() == [mine]
    assert question_weeks(conn, find_targets(conn, [], [item])) == ([DAY], [LATER])
    # 週を選んでも、コードが書いた、ほかの話題の問いと決まった問いは残る
    assert questions(DAY) == [1, mine]
    report = render_withdraw(conn, [], [item], (), [DAY])
    assert f"LLM の問いを消す週(--week で足したもの): {DAY}\n" in report
    assert candidate(report, "週の問いのうち、作る前に") == "なし"
    assert "(承認済み" not in report


def test_a_question_that_repeats_the_fixed_text_with_evidence_is_by_the_llm(conn) -> None:
    item = add_item(conn, "対象")
    question = add_question(conn, weekly.PATROL_FALLBACK)
    conn.execute("UPDATE weekly_questions SET kind = 'patrol', profile_line = NULL")
    assert rows(select(conn, item, weeks=(DAY,))) == [("weekly_questions", question)]
    assert question_weeks(conn, find_targets(conn, [], [item])) == ([], [DAY])
    conn.execute("UPDATE weekly_questions SET evidence_json = '[]'")
    assert rows(select(conn, item, weeks=(DAY,))) == []
    assert question_weeks(conn, find_targets(conn, [], [item])) == ([], [])


def test_a_week_with_text_left_in_any_column_is_a_candidate(conn) -> None:
    item = add_item(conn, "対象")
    add_question(conn, "問い", status="proposed")
    # 消した後と同じ文を LLM が返しても、ほかの列に文が残っていれば、候補から外さない
    columns = {  # 残っている文と、消した後の値
        ("weekly_questions", "question"): ("問い", ERASED),
        ("weekly_questions", "evidence_json"): ('[{"kind": "note", "title": "題"}]', "[]"),
        ("weekly_questions", "profile_line"): ("1 行", None),
        ("weekly_profile_proposals", "line"): ("1 行", ERASED),
    }
    for left in (*columns, None):
        for place, values in columns.items():
            table, column = place
            conn.execute(f"UPDATE {table} SET {column} = ?", (values[place != left],))
        weeks = [DAY] if left else []
        assert question_weeks(conn, find_targets(conn, [], [item])) == ([], weeks)
        assert bool(rows(select(conn, item, weeks=(DAY,)))) == bool(left)


def test_a_profile_line_is_shown_before_it_becomes_a_proposal(conn) -> None:
    for status in (None, "proposed"):
        add_question(conn, f"問い {status}", status=status)
    evidence = [
        {"kind": "stat"},
        {"kind": "x_like", "title": None},  # 見出しの無い投稿
        {"kind": "previous"},  # 前の週までの答え
        {"kind": "note", "title": "題1"},
        {"kind": "read", "title": "題2"},
    ]
    conn.execute(
        "UPDATE weekly_questions SET question = '問い', "
        "evidence_json = CASE id WHEN 1 THEN ? ELSE ? END",
        (json.dumps(evidence), json.dumps(evidence[:3])),
    )
    report = render_withdraw(conn, [], weeks=[DAY])
    # 問いと一緒に消える根拠の題も出す。集計や投稿だけを根拠にした問いには、題が無い
    assert report.count("    根拠の題: ") == report.count("    根拠の題: 題1 / 題2\n") == 1
    # 読めない根拠は、そのまま出す
    for broken in (
        "null",
        "{",
        '"題1"',
        '["題1"]',
        '[{"title": "題1"}]',
        '[{"kind": "stat", "title": "題1"}]',
        '[{"kind": "previous", "title": "題1"}]',
        '[{"kind": {"title": "題1"}}]',
        '[{"kind": "題1", "title": null}]',
        '[{"kind": "note", "title": ["題1"]}]',
        '[{"kind": "note", "title": "題2", "note": "題1"}]',
        '[{"kind": "stat"}, 1]',
    ):
        conn.execute("UPDATE weekly_questions SET evidence_json = ? WHERE id = 1", (broken,))
        report_of_broken = render_withdraw(conn, [], weeks=[DAY])
        assert f"    根拠(題に分けられない): {broken}\n" in report_of_broken
        assert len(rows(select(conn, weeks=(DAY,)))) == 3
    # 案になった後は、同じ文を 1 回だけ出す
    for status in (None, "proposed"):
        assert report.count(f"    関心プロファイルに足す 1 行: 問い {status}\n") == 1
    # 案の文が問いの文と違えば、両方を出す
    conn.execute("UPDATE weekly_profile_proposals SET line = '直した 1 行'")
    both = render_withdraw(conn, [], weeks=[DAY])
    for line in ("問い proposed", "直した 1 行"):
        assert both.count(f"    関心プロファイルに足す 1 行: {line}\n") == 1
    # LLM が消した後と同じ文を返したときは、案の行が変わらないので、問いの行で出す
    conn.execute("UPDATE weekly_questions SET profile_line = ? WHERE id = 2", (ERASED,))
    conn.execute("UPDATE weekly_profile_proposals SET line = ?", (ERASED,))
    report = render_withdraw(conn, [], weeks=[DAY])
    assert f"    関心プロファイルに足す 1 行: {ERASED}\n" in report


def test_the_other_weeks_are_not_searched_without_the_target(conn) -> None:
    add_weeks(conn, DAY, LATER)
    report = render_withdraw(conn, [], weeks=[DAY])
    for label in ("週の問いのうち、作る前に", "ほかの、対象が DB に"):
        assert candidate(report, label).startswith("調べていない")
    # DB に行が無い投稿を渡したときは、調べたうえで、当たる週が無い
    assert candidate(render_withdraw(conn, ["99"]), "ほかの、対象が DB に") == "なし"
    # 記事を渡せば、選んだ週の後の週も出る
    item = add_item(conn, "対象")
    report = render_withdraw(conn, [], [item], (), [DAY])
    assert candidate(report, "ほかの、対象が DB に") == LATER


def test_the_name_left_in_an_erased_topic_never_belongs_to_another_topic(conn) -> None:
    """LLM が同じ名前の話題を作っても、名前の UNIQUE にも、文の残りの判定にも当たらない。"""
    item = add_item(conn, "対象")
    topic = add_topic(conn, "対象の話題", f"item:{item}")
    [name] = [c.values["name"] for c in select(conn, item).changes if c.table == "focus_topics"]
    assert ERASED in name and clean_name(name) != name
    add_topic(conn, clean_name(name))
    assert ("focus_topics", topic) in rows(select(conn, item))
