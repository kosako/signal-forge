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

from app import focus as focus_stage
from app import weekly
from app.config import Config, FocusConfig
from app.db import apply_migrations, connect
from app.digest.builder import (
    BOOKMARK_SECTION_MAX,
    NO_ITEMS_LINE,
    _render_markdown,
)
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
    _weeks,
    find_targets,
    mixed_rows,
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
        "INSERT INTO items (source_id, url, canonical_url, title, content_hash, status) "
        "VALUES (1, ?, ?, ?, ?, 'analyzed')",
        (url, url, name, f"sha256:{name}"),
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
    markdown = _render_markdown(day, cards, degraded=False, news=news, focus=focus)
    values = (news and news.to_json(), focus_json(focus))
    digest_id = conn.execute(
        "INSERT INTO digests (digest_date, generated_at, markdown, item_ids, item_count, "
        "trend_markdown, trend_json, focus_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            day,
            at,
            markdown,
            json.dumps(list(items)),
            len(items),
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
        "INSERT INTO focus_topics (name, terms) VALUES (?, ?)",
        (name, json.dumps([name], ensure_ascii=False)),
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
        (day, text, json.dumps([{"title": text}]), made, topic, text, day),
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


def select(conn, *items: int) -> Mixed:
    """対象の行。取り下げの記録を先に入れても変わらず、除いた値を書くと 0 行になる。"""
    targets = find_targets(conn, [], list(items))
    mixed = mixed_rows(conn, targets)
    conn.execute("BEGIN")
    withdraw(conn, targets.items)
    assert mixed_rows(conn, targets) == mixed
    for change in mixed.changes:
        columns = ", ".join(f"{column} = ?" for column in change.values)
        conn.execute(
            f"UPDATE {change.table} SET {columns} WHERE id = ?",
            (*change.values.values(), change.id),
        )
    assert mixed_rows(conn, targets).changes == []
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
    conn.execute(
        "INSERT INTO item_notes (item_id, note, created_at) VALUES (?, '感想', ?)",
        (ids["対象"], AT),
    )
    mixed = select(conn, ids["対象"])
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
    report = render_withdraw(conn, [], [ids["対象"]])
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


def test_headers_from_before_a_forced_rebuild_are_read_one_by_one(conn) -> None:
    item, other = add_item(conn, "対象"), add_item(conn, "ほか")
    digest = add_digest(conn, [other], news=news_of((other,)))
    erasable = news_of((item,)).to_json()
    conn.execute("UPDATE digest_messages SET superseded_at = ?, news_json = ?", (AT, erasable))
    [old] = conn.execute("SELECT id FROM digest_messages").fetchone()
    add_header(conn, digest, news_of((other,)).to_json(), None)
    mixed = select(conn, item)
    assert rows(mixed) == [("digest_messages", old)]
    assert f"出来事 記事{item}。" in render_withdraw(conn, [], [item])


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
        assert candidate(render_withdraw(conn, [], [item]), "本文がほかの列と合わず") == DAY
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
            (day, matched, topic, f"話題 {topic} の理由"),
        )
    assert [i for table, i in rows(select(conn, item)) if table == "focus_matches"] == [1, 3]
    report = render_withdraw(conn, [], [item])
    assert candidate(report, "対象のほかにも証拠がある") == f"{shared}(半分 続き)"
    assert f"    記事 {other} を当てた理由({DAY}): 話題 {alone[0]} の理由\n" in report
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


@pytest.mark.parametrize("kind", weekly.SIGNAL_LABELS)
def test_a_week_that_used_the_target_loses_its_questions(conn, kind) -> None:
    """週の材料の種類を足したら、その種類の行も、週を選ぶ条件に入れる。"""
    item = add_item(conn, "対象", f"{POST}1234")
    other = add_item(conn, "ほか")
    MATERIALS[kind](conn, item, AT)
    _note(conn, other, "2026-12-11T02:00:00Z")
    used = add_question(conn, "使った週")
    add_question(conn, "使っていない週", day="2026-12-13")
    # 対象を選ぶ条件は、週の問いの材料を集める所と別に書いてある。種類ごとに、同じ行を見ている
    assert [material.kind for material in weekly.collect_signals(conn, MADE)] == [kind]
    assert rows(select(conn, item)) == [("weekly_questions", used)]
    # 取り下げてから作った週は、対象を材料にしていない
    withdraw(conn, [item])
    assert weekly.collect_signals(conn, MADE) == []
    conn.execute("UPDATE withdrawals SET withdrawn_at = ?", (iso(MADE - timedelta(hours=2)),))
    assert mixed_rows(conn, find_targets(conn, [], [item])).changes == []
    # 集めている間に取り下げた週は、使ったかを決められない
    conn.execute("UPDATE withdrawals SET withdrawn_at = ?", (iso(MADE - timedelta(minutes=5)),))
    mixed = mixed_rows(conn, find_targets(conn, [], [item]))
    assert (mixed.changes, mixed.weeks, mixed.unsure) == ([], [], [DAY])


@pytest.mark.parametrize(
    ("before", "used"),
    [
        (timedelta(days=7, hours=1, seconds=1), "no"),
        (timedelta(days=7, hours=1), "unsure"),  # 集めた時刻は、作った時刻より 1 時間前まで
        (timedelta(days=7, seconds=1), "unsure"),
        (timedelta(days=7), "sure"),
        (timedelta(hours=1, seconds=1), "sure"),
        (timedelta(hours=1), "unsure"),
        (timedelta(seconds=1), "unsure"),
        (timedelta(0), "no"),
    ],
)
def test_the_week_is_the_time_the_materials_were_read(conn, before, used) -> None:
    item = add_item(conn, "対象")
    question = add_question(conn, "問い")
    _note(conn, item, iso(MADE - before))
    mixed = select(conn, item)
    assert (mixed.weeks, mixed.unsure) == ([DAY] * (used == "sure"), [DAY] * (used == "unsure"))
    assert rows(mixed) == [("weekly_questions", question)] * (used == "sure")
    # 作った時刻から 1 時間前までの、いつ集めたとしても、同じ答えになる週だけを決めている
    collected = {
        bool(weekly.collect_signals(conn, MADE - timedelta(minutes=minutes))) for minutes in (0, 60)
    }
    assert collected == {"no": {False}, "sure": {True}, "unsure": {False, True}}[used]


def test_questions_written_by_the_code_stay(conn) -> None:
    item, other = add_item(conn, "対象"), add_item(conn, "ほか")
    _note(conn, item, AT)
    topics = [
        add_topic(conn, name, f"item:{i}") for name, i in (("対象の話題", item), ("別", other))
    ]
    mine = [
        add_question(conn, "LLM の問い", status="proposed"),
        add_question(conn, "対象の話題を来週も", topic=topics[0]),
    ]
    add_question(conn, "別の話題を来週も", topic=topics[1])
    fixed = add_question(conn, weekly.PATROL_FALLBACK)
    conn.execute(
        "UPDATE weekly_questions SET kind = 'patrol', evidence_json = '[]' WHERE id = ?", (fixed,)
    )
    # 話題の名前は、材料が期間に無い週の問いにも入る
    mine.append(add_question(conn, "対象の話題を来週も", day="2026-11-01", topic=topics[0]))
    mixed = select(conn, item)
    assert sorted(i for table, i in rows(mixed) if table == "weekly_questions") == mine
    assert "(承認済み" not in render_withdraw(conn, [], [item])


def test_a_question_that_repeats_the_fixed_text_with_evidence_is_a_target(conn) -> None:
    item = add_item(conn, "対象")
    _note(conn, item, AT)
    question = add_question(conn, weekly.PATROL_FALLBACK)
    conn.execute("UPDATE weekly_questions SET kind = 'patrol', profile_line = NULL")
    assert rows(select(conn, item)) == [("weekly_questions", question)]
    conn.execute("UPDATE weekly_questions SET evidence_json = '[]'")
    assert rows(select(conn, item)) == []


def test_a_profile_line_is_shown_before_it_becomes_a_proposal(conn) -> None:
    item = add_item(conn, "対象")
    _note(conn, item, AT)
    for status in (None, "proposed"):
        add_question(conn, f"問い {status}", status=status)
    evidence = [
        {"kind": "stat"},
        {"kind": "note", "title": "題1"},
        {"kind": "read", "title": "題2"},
    ]
    conn.execute(
        "UPDATE weekly_questions SET question = '問い', "
        "evidence_json = CASE id WHEN 1 THEN ? ELSE ? END",
        (json.dumps(evidence), json.dumps(evidence[:1])),
    )
    report = render_withdraw(conn, [], [item])
    # 問いと一緒に消える根拠の題も出す。集計だけを根拠にした問いには、題が無い
    assert report.count("    根拠の題: ") == report.count("    根拠の題: 題1 / 題2\n") == 1
    # 読めない根拠は、そのまま出す
    for broken in ("null", "{", '"題1"'):
        conn.execute("UPDATE weekly_questions SET evidence_json = ? WHERE id = 1", (broken,))
        assert f"    根拠(題に分けられない): {broken}\n" in render_withdraw(conn, [], [item])
        assert len(rows(select(conn, item))) == 3
    # 案になった後は、同じ文を 1 回だけ出す
    for status in (None, "proposed"):
        assert report.count(f"    関心プロファイルに足す 1 行: 問い {status}\n") == 1


@pytest.mark.parametrize(
    ("answers", "used"),
    [
        ([("yes", 5), ("no", 4)], []),  # 作るより前に、読んだを取り消した
        ([("no", 5), ("yes", 4)], [True]),
        ([("yes", 5), ("no", 4), ("yes", 3)], [True]),
        ([("yes", 5), ("no", 0.01)], [False]),  # 集めている間に取り消したかは、決められない
        ([("yes", 9), ("no", 4)], []),
        ([("no", 4)], []),
    ],
)
def test_only_the_last_answer_makes_an_article_read(conn, answers, used) -> None:
    item = add_item(conn, "対象")
    add_question(conn, "問い")
    for value, days in answers:
        _signal("followup_dig", value)(conn, item, iso(MADE - timedelta(days=days)))
    _signal("followup_dig", "no")(conn, add_item(conn, "ほか"), iso(MADE - timedelta(days=1)))
    collected = weekly.collect_signals(conn, MADE - timedelta(minutes=30))
    assert [material.kind for material in collected] == ["read"] * len(used)
    mixed = mixed_rows(conn, find_targets(conn, [], [item]))
    assert (mixed.weeks, mixed.unsure) == ([DAY] * (used == [True]), [DAY] * (used == [False]))


@pytest.mark.parametrize(
    ("status", "activated", "deactivated", "dismissed", "used"),
    [
        ("active", 30, None, None, "sure"),
        ("active", 30, 40, None, "sure"),  # 外れた後に入り直した
        ("active", -1, None, None, "no"),
        ("active", -1, 40, None, "no"),
        ("active", -1, 3, None, "sure"),
        ("active", -1, -0.5, None, "unsure"),  # 前にいつ重点だったかは、残っていない
        ("active", 0.02, None, None, "unsure"),
        ("active", 0, None, None, "unsure"),
        ("candidate", 30, 3, None, "sure"),
        ("candidate", 30, 7, None, "sure"),
        ("candidate", 30, 7.02, None, "unsure"),
        ("candidate", 30, 9, None, "no"),
        ("candidate", None, None, None, "no"),
        ("dismissed", 30, 3, 3, "sure"),
        ("dismissed", None, None, 3, "sure"),
        ("dismissed", None, None, 0, "unsure"),  # 同じ秒の前後は、決められない
        ("dismissed", None, None, 7.02, "unsure"),
        ("dismissed", 30, 9, 9, "no"),
        ("dismissed", None, None, -1, "no"),
    ],
)
def test_the_name_of_a_topic_reaches_the_week_without_a_digest(
    conn, status, activated, deactivated, dismissed, used
) -> None:
    """週の集計は、配信に出なかった話題の名前も、台帳から直接読む。"""
    item = add_item(conn, "対象")
    topic = add_topic(conn, "対象の話題", f"item:{item}")
    times = [
        None if days is None else iso(MADE - timedelta(days=days))
        for days in (activated, deactivated, dismissed)
    ]
    conn.execute(
        "UPDATE focus_topics SET status = ?, activated_at = ?, deactivated_at = ?, "
        "dismissed_at = ?, created_at = '2026-11-01T00:00:00Z'",
        (status, *times),
    )
    question = add_question(conn, "問い")
    found = select(conn, item)
    assert (found.weeks, found.unsure) == ([DAY] * (used == "sure"), [DAY] * (used == "unsure"))
    assert (("weekly_questions", question) in rows(found)) == (used == "sure")
    # 名前を消した後に作った週は、この話題では選ばない
    conn.execute("UPDATE focus_topics SET name = ?", (f"{ERASED} {topic}",))
    assert mixed_rows(conn, find_targets(conn, [], [item])).weeks == []


def test_every_history_of_a_topic_is_a_target_or_a_candidate(conn, monkeypatch) -> None:
    """話題の出入りの全部の順番で、名前が材料に入った週を選び、決められない週を候補に出す。

    台帳を app/focus.py の関数で動かし、そのつど配信を作る。週の問いは、材料を集めた時刻が、書いた
    時刻の 1 時間前から同じ秒までのどこでもありうるので、その間のいつでも名前が出た週だけを選び、
    いつかなら出た週は候補に出す。
    """
    moves = {
        "candidate": {"": "candidate", "on": "active", "dismiss": "dismissed"},
        "active": {"": "active", "off": "candidate", "dismiss": "dismissed"},
        "dismissed": {"": "dismissed", "restore": "candidate"},
    }
    hour, second = MADE - timedelta(minutes=30), MADE
    # 2 つの週の、週の途中・集めている間・書いたのと同じ秒と、最後の週の後に動く
    times = [
        MADE - timedelta(days=3),
        hour,
        second,
        MADE + timedelta(days=3),
        hour + timedelta(weeks=1),
        second + timedelta(weeks=1),
        MADE + timedelta(days=9),
    ]
    days = [DAY, "2026-12-27"]
    histories: dict[tuple[str, ...], str] = {(): "candidate"}
    for _ in times:
        histories = {
            (*past, move): after
            for past, status in histories.items()
            for move, after in moves[status].items()
        }
    topics = {add_topic(conn, f"題{n}。", "item:1"): past for n, past in enumerate(histories)}
    conn.execute("UPDATE focus_topics SET created_at = ?", (iso(MADE - timedelta(days=30)),))
    config = Config(config_dir=Path("conf"), focus=FocusConfig(enabled=True, max_active=10**6))
    always = {day: set(topics) for day in days}
    ever: dict[str, set[int]] = {day: set() for day in days}

    def collect(day: str, at: datetime) -> None:
        text = "".join(line.text for line in weekly.collect_stats(conn, config, at))
        names = conn.execute("SELECT id, name FROM focus_topics").fetchall()
        used = {topic for topic, name in names if name in text}
        always[day] &= used
        ever[day] |= used

    shown = []
    for step, now in enumerate(times):
        day, part = days[min(step // 3, 1)], step % 3
        if part == 1:
            collect(day, now - timedelta(minutes=30))
        elif part == 2:
            collect(day, now - timedelta(minutes=1))
            collect(day, now)
        scores = [
            replace(score, score=0 if topics[score.topic_id][step] == "off" else 99)
            for score in focus_stage.topic_scores(conn, config, now)
            if topics[score.topic_id][step] == "on" or score.status == "active"
        ]
        monkeypatch.setattr(focus_stage, "topic_scores", lambda *_, found=scores: found)
        focus_stage.refresh_status(conn, config, now)
        monkeypatch.undo()
        conn.execute("BEGIN")
        for topic, past in topics.items():
            if past[step] == "dismiss":
                assert focus_stage.dismiss_topic(conn, topic, now) == "dismissed"
            elif past[step] == "restore":
                assert focus_stage.restore_topic(conn, topic) == "restored"
        conn.execute("COMMIT")
        active = conn.execute("SELECT id FROM focus_topics WHERE status = 'active'").fetchall()
        shown.append((iso(now), {row["id"] for row in active}))
        if part == 2:
            collect(day, now)
            add_question(conn, "問い", day=day)
    statuses = dict(conn.execute("SELECT id, status FROM focus_topics").fetchall())
    assert statuses == {topic: histories[past] for topic, past in topics.items()}

    blank = find_targets(conn, [], [])
    ends = {day: MADE + timedelta(weeks=n) for n, day in enumerate(days)}
    rescued = 0
    for topic, past in topics.items():
        targets = replace(blank, topics=[topic])
        conn.execute("BEGIN")
        plain = _weeks(conn, targets)
        for n, (at, names) in enumerate(shown):
            if topic in names:
                conn.execute(
                    "INSERT INTO digests (digest_date, generated_at, markdown, item_ids, "
                    "item_count, focus_json) VALUES (?, ?, '', '[]', 0, ?)",
                    (f"2026-01-0{n + 1}", at, focus_json([FocusEntry(topic, "題", 1)])),
                )
        sure, unsure = _weeks(conn, targets)
        conn.execute("ROLLBACK")
        # 配信に残る名前は、候補の週を確かな週にするだけ
        assert set(plain[0]) <= set(sure) and {*plain[0], *plain[1]} == {*sure, *unsure}
        rescued += plain != (sure, unsure)
        for day in days:
            assert (day in sure) <= (topic in always[day]), past
            assert (topic in ever[day]) <= (day in sure + unsure), past
            # 候補にするのは、期間の端で動いたか、最後の出入りがどちらも週より後か、戻した話題だけ
            moved = [at for at, move in zip(times, past, strict=True) if move]
            edges = (ends[day], ends[day] - timedelta(weeks=1))
            at_edge = any(end - timedelta(hours=1) <= at <= end for at in moved for end in edges)
            lost = sum(at > ends[day] for at in moved) >= 2
            assert day not in unsure or at_edge or lost or "restore" in past, past
    assert rescued


def test_the_weeks_the_ledger_cannot_decide_are_listed(conn) -> None:
    item = add_item(conn, "対象")
    topic = add_topic(conn, "対象の話題", f"item:{item}")
    days = ["2026-12-06", "2026-12-13", DAY, "2026-12-27"]
    for day in days:
        add_question(conn, "問い", day=day)

    def shown(**values: str | int | None) -> tuple[list[str], str]:
        columns = ", ".join(f"{name} = :{name}" for name in values)
        conn.execute(f"UPDATE focus_topics SET {columns}", values)
        report = render_withdraw(conn, [], [item])
        weeks = mixed_rows(conn, find_targets(conn, [], [item])).weeks
        return weeks, candidate(report, "対象が材料に入ったかを")

    # 最後に入ったのも外れたのも、2 週目の後。その前の出入りは分からない
    later = {"activated_at": "2026-12-14T00:00:00Z", "deactivated_at": "2026-12-15T00:00:00Z"}
    first = {"created_at": "2026-12-01T00:00:00Z"}
    assert shown(**first, **later) == ([DAY], "2026-12-06, 2026-12-13")
    # 作る前の週に、話題の名前は無い
    assert shown(created_at="2026-12-10T00:00:00Z") == ([DAY], "2026-12-13")
    # 外したあと戻すと、外した時刻が消える。確かな週は、候補には出さない
    assert shown(**first, dismiss_seq=1) == ([DAY], "2026-12-06, 2026-12-13, 2026-12-27")
    # 名前を消した後は、確かな週も、これから作る週も出さない。決められないままの週だけが残る
    erased = {"name": f"{ERASED} {topic}"}
    assert shown(**erased) == ([], "2026-12-06, 2026-12-13")
    assert shown(activated_at="2026-12-01T00:00:00Z") == ([], "なし")


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize(
    ("before", "used"),
    [
        (timedelta(days=7, seconds=1), False),
        (timedelta(days=6, hours=23, seconds=1), False),  # 重点を読んだのは、作るより前
        (timedelta(days=6, hours=23), True),
        (timedelta(days=3), True),
        (timedelta(hours=1), True),
        (timedelta(minutes=59), False),
    ],
)
def test_the_name_in_a_digest_decides_the_week(conn, before, used, old) -> None:
    """配信に名前を出したころに重点だったので、台帳で決められない週も確かになる。"""
    item = add_item(conn, "対象")
    topic = add_topic(conn, "対象の話題", f"item:{item}")
    conn.execute(
        "UPDATE focus_topics SET created_at = '2026-11-01T00:00:00Z', "
        "activated_at = '2026-12-22T00:00:00Z', deactivated_at = '2026-12-23T00:00:00Z'"
    )
    at, shown = MADE - before, [FocusEntry(topic, "対象の話題", 1)]
    day = (at + timedelta(hours=9)).strftime("%Y-%m-%d")
    if old:
        # --force で作り直す前のヘッダには、送った時刻しか残っていない。作ったのは、その日のどこか
        add_digest(conn, day=day, at="2026-12-26T00:00:00Z")
        conn.execute(
            "UPDATE digest_messages SET superseded_at = :at, sent_at = :at, focus_json = :names",
            {"at": iso(at), "names": focus_json(shown)},
        )
        used = used and before < timedelta(days=6)
    else:
        add_digest(conn, day=day, focus=shown, at=iso(at))
    question = add_question(conn, "問い")
    mixed = select(conn, item)
    assert (mixed.weeks, mixed.unsure) == ([DAY] * used, [DAY] * (not used))
    assert (("weekly_questions", question) in rows(mixed)) == used
    # 期間より前に外れたと分かっていれば、選ばず、候補にも出さない
    # (その後の配信に名前があるなら、台帳のほうが古い)
    left = iso(MADE - timedelta(days=7, hours=1, seconds=1))
    conn.execute("UPDATE focus_topics SET activated_at = ?, deactivated_at = ?", (left, left))
    assert mixed_rows(conn, find_targets(conn, [], [item]))[1:3] == ([DAY] * used, [])


def test_the_week_that_asked_about_the_topic_counts_for_the_next_weeks(conn) -> None:
    item = add_item(conn, "対象")
    topic = add_topic(conn, "対象の話題", f"item:{item}")  # 重点だった時刻は、もう残っていない
    add_question(conn, "対象の話題を来週も", topic=topic)
    add_question(conn, "問い", day="2026-12-27")
    assert select(conn, item).weeks == [DAY]
    report = render_withdraw(conn, [], [item])
    assert candidate(report, "対象の週(") == "2026-12-27"


def test_the_weeks_after_an_undecided_week_are_candidates(conn) -> None:
    item = add_item(conn, "対象")
    add_topic(conn, "対象の話題", f"item:{item}")
    conn.execute(
        "UPDATE focus_topics SET created_at = '2026-12-14T00:00:00Z', "
        "activated_at = '2026-12-21T00:00:00Z', deactivated_at = '2026-12-22T00:00:00Z'"
    )
    for day in (DAY, "2027-01-03"):  # 間の週の問いは無い
        add_question(conn, "問い", day=day)
    mixed = select(conn, item)
    assert (mixed.weeks, mixed.unsure) == ([], [DAY])
    assert candidate(render_withdraw(conn, [], [item]), "対象の週(") == "2027-01-03"


def test_the_next_weeks_are_candidates(conn) -> None:
    item = add_item(conn, "対象")
    _note(conn, item, AT)
    for weeks in (-1, 0, 1, 2, 4, 5):
        day = datetime.fromisoformat(DAY) + timedelta(weeks=weeks)
        add_question(conn, "問い", day=day.strftime("%Y-%m-%d"))
    report = render_withdraw(conn, [], [item])
    assert candidate(report, "対象の週(") == "2026-12-27, 2027-01-03, 2027-01-17"
    # 続く週も対象になれば、候補からは外れ、その週から 4 週を数え直す
    _note(conn, item, "2026-12-25T02:00:00Z")
    report = render_withdraw(conn, [], [item])
    assert candidate(report, "対象の週(") == "2027-01-03, 2027-01-17, 2027-01-24"
