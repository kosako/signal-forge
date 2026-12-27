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
    DEGRADED_LINE,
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
    _unsure_weeks,
    find_targets,
    mixed_rows,
    render_withdraw,
)
from app.withdraw_mixed import (
    ERASED,
    Unreadable,
    erase_events,
    erase_markdown,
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


def erased_body(markdown: str, **ledger) -> str | None:
    """文を除いた本文。読めなければ None。"""
    try:
        return erase_markdown(markdown, **ledger)
    except Unreadable:
        return None


def bookmark(item_id: int) -> dict[str, str | None]:
    return {
        "title_ja": f"保存 記事{item_id}。",
        "title": None,
        "canonical_url": URLS[item_id],
    }


FOCUS = [FocusEntry(1, "話題1。", 2), FocusEntry(2, "話題2。", 1)]


def focus_json(entries: list[FocusEntry] | None) -> str | None:
    return entries and json.dumps({"topics": [entry._asdict() for entry in entries]})


@pytest.mark.parametrize("news", [None, news_of((1, 5), (6,), (7, 2, 1))])
@pytest.mark.parametrize("focus", [None, FOCUS])
@pytest.mark.parametrize("saved", [0, 3, BOOKMARK_SECTION_MAX, BOOKMARK_SECTION_MAX + 2])
@pytest.mark.parametrize("cards", [0, 1, 4])
@pytest.mark.parametrize("degraded", [False, True])
def test_only_the_lines_of_the_target_leave_the_digest(news, focus, saved, cards, degraded) -> None:
    listed, bookmarks = list(range(1, cards + 1)), [2, *range(20, 19 + saved)][:saved]
    markdown = _render_markdown(
        "2026-12-20",
        [card(i) for i in listed],
        degraded=degraded,
        news=news,
        bookmarks=[bookmark(i) for i in bookmarks],
        focus=focus,
    )

    def erase(text: str, items: set[int], topics: set[int]) -> str | None:
        return erased_body(
            text,
            listed=listed,
            bookmarks=bookmarks,
            urls=URLS,
            news=news and news.to_json(),
            trend=news and news.plain_text(),
            focus=focus_json(focus),
            items=items,
            topics=topics,
        )

    def names(text: str) -> set[str]:
        return {f"記事{i}。" for i in range(1, 40) if f"記事{i}。" in text} | {
            f"話題{i}。" for i in (1, 2) if f"話題{i}。" in text
        }

    assert erase(markdown, {99}, {99}) == markdown
    for items, topics in (({1}, set()), ({2}, {1}), ({1, 2, 20}, {2}), ({4, 6}, {1, 2})):
        left = erase(markdown, items, topics)
        gone = {f"記事{i}。" for i in items} | {f"話題{i}。" for i in topics}
        assert not names(left) & gone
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
        if focus:
            [line] = [line for line in left.split("\n") if line.startswith("🎯")]
            shown = [entry.name for entry in FOCUS if entry.topic_id not in topics]
            assert line == "🎯 今の重点: " + ("・".join(shown) or ERASED)
        # 見出しの番号は、記事を外しても詰めない(ボタンと外のアプリが番号で指す)
        assert [line.split()[1] for line in left.split("\n") if line.startswith("## ")] == [
            line.split()[1] for line in markdown.split("\n") if line.startswith("## ")
        ]
        # もう一度かけても変わらず、後から別の記事を足しても、まとめてかけた形になる
        assert erase(left, items, topics) == left
        assert erase(left, items | {3}, topics | {1}) == erase(markdown, items | {3}, topics | {1})


@pytest.mark.parametrize(
    "broken",
    [
        {"cards": [card(1, summary="前\n## 2. 偽の見出し"), card(2)]},
        {"cards": [card(1)]},  # item_ids より少ない
        {"news": news_of((1,), (3,), summary="前\n後")},
        {"news": news_of((1,), summary="前\n\n  後")},
        # 行の数は合うが、出来事の境目がずれている
        {"news": NewsSection(news_of((1,)).events + news_of((3,), summary="前\n後\n\n末").events)},
        # 行の数も頭も合うが、続きが次の節ではない
        {
            "news": NewsSection(
                news_of((1,)).events + news_of((3,), summary="前\n  続き\n\n後").events
            )
        },
        {"news": news_of((1,))},  # trend_json より少ない
        {"news": news_of((1,), (3,), (4,))},
        {"news": None},
        {"bookmarks": [bookmark(1) | {"title_ja": "前\n後"}, bookmark(8)]},
        {"bookmarks": [bookmark(1) | {"title_ja": "前\n- 続き\n\n後"}, bookmark(8)]},
        {"bookmarks": [bookmark(1) | {"title_ja": "前\n- 続き\n\n## 1. 偽"}, bookmark(8)]},
        {"bookmarks": [bookmark(1)]},
        {"focus": None},
    ],
)
def test_a_digest_that_does_not_match_its_ledger_is_not_touched(broken) -> None:
    parts = {
        "cards": [card(1), card(2)],
        "news": news_of((1,), (3,)),
        "bookmarks": [bookmark(1), bookmark(8)],
        "focus": FOCUS,
    } | broken
    markdown = _render_markdown("2026-12-20", parts.pop("cards"), degraded=False, **parts)
    assert (
        erased_body(
            markdown,
            listed=[1, 2],
            bookmarks=[1, 8],
            urls=URLS,
            news=news_of((1,), (3,)).to_json(),
            trend=None,
            focus=focus_json(FOCUS),
            items={1},
            topics={1},
        )
        is None
    )


# 本文の決まった行と同じ形の行。外部の文に改行が入っていれば、どれも本文に現れうる
HOSTILE = [
    "続き",
    "",
    "- 続き",
    "  続き",
    "🎯 今の重点: 偽",
    "## 📰 今日の IT ニュース",
    "## 🔖 保存(2件)",
    "## 🔖 保存(9件)",
    "- [偽](https://a.example/1)",
    "- URL: https://a.example/1",
    "## 1. 偽",
    "## 2. 偽",
    "## 3. 偽",
    f"## 1. {ERASED}",
    DEGRADED_LINE,
    NO_ITEMS_LINE,
]


def _tangled(field: str, text: str, cards: int) -> tuple[str, dict]:
    """field の文に text を続けた本文と、その台帳。記事 1 が対象。"""
    more = {name: f"{name} 記事2。{text if name == field else ''}" for name in FIELDS}
    events = news_of((1,), (2,)).events
    events = (events[0], NewsEvent(more["label"], more["summary"], events[1].links, (2,)))
    saved = [bookmark(2) | {"title_ja": more["saved"]}, bookmark(1)]
    listed = [2, 1][:cards]
    items = [card(2, title=more["title"], summary=more["body"]), card(1)][:cards]
    news = NewsSection(events)
    markdown = _render_markdown(
        "2026-12-20", items, degraded=False, news=news, bookmarks=saved, focus=FOCUS
    )
    ledger = {
        "listed": listed,
        "bookmarks": [2, 1],
        "urls": URLS,
        "news": news.to_json(),
        "trend": news.plain_text(),
        "focus": focus_json(FOCUS),
        "items": {1},
        "topics": {1},
    }
    return markdown, ledger


FIELDS = ("label", "summary", "saved", "title", "body")


@pytest.mark.parametrize(
    ("field", "cards"),
    [(field, cards) for field in FIELDS for cards in (0, 2) if cards or field in FIELDS[:3]],
)
def test_line_breaks_in_the_text_of_others_never_move_the_cut(field, cards) -> None:
    read = 0
    for size in (1, 2, 3):
        for lines in itertools.product(HOSTILE, repeat=size):
            markdown, ledger = _tangled(field, "\n" + "\n".join(lines), cards)
            left = erased_body(markdown, **ledger)
            if left is None:
                continue
            read += 1
            # 記事 2 の文は、改行の後も含めて 1 行も変わらない。対象の文は残らない
            assert [line for line in markdown.split("\n") if "記事1。" in line or "話題1。" in line]
            assert "記事1。" not in left and "話題1。" not in left
            clean, _ = _tangled(field, "", cards)
            expected = erased_body(clean, **_tangled(field, "", cards)[1])
            tail = "\n" + "\n".join(lines)
            mark = f"{field} 記事2。"
            assert left == expected.replace(mark, mark + tail)
    # 行の数が決まっている節に改行が入れば、どれも読めない。カードの中は、見出しと紛れなければ読める
    assert (read > 0) == (field in ("title", "body"))


@pytest.mark.parametrize("cards", [0, 2])
def test_a_line_more_or_less_never_moves_the_cut(cards) -> None:
    markdown, ledger = _tangled("", "", cards)
    lines = markdown.split("\n")
    assert erased_body(markdown, **ledger) is not None
    broken = [lines[:i] + lines[i + 1 :] for i in range(len(lines))]
    broken += [[*lines[:i], more, *lines[i:]] for i in range(len(lines) + 1) for more in HOSTILE]
    for changed in broken:
        left = erased_body("\n".join(changed), **ledger)
        if left is not None:
            others = [line for line in changed if "記事2。" in line or "話題2。" in line]
            kept = [line.replace("話題1。・", "") for line in others]
            assert [line for line in left.split("\n") if line in kept] == kept
            assert "記事1。" not in left
    # カードより前は、値の入る行のほかが 1 行でも違えば読まない。途中で切れた本文も読まない
    end = lines.index("## 1. title 記事2。") if cards else len(lines)
    free = {i for i, line in enumerate(lines) if line.startswith(("# ", "🎯", "- ", "  "))}
    broken = [lines[:i] for i in range(end)]
    broken += [lines[:i] + lines[i + 1 :] for i in range(end)]
    broken += [[*lines[:i], more, *lines[i:]] for i in range(end) for more in HOSTILE]
    broken += [
        [*lines[:i], more, *lines[i + 1 :]]
        for i in range(end)
        for more in ("別の行", *HOSTILE)
        if i not in free - {0} and more != lines[i]
    ]
    assert [b for b in broken if erased_body("\n".join(b), **ledger) is not None] == []
    # 台帳に無い節がある本文も読まない
    for missing in ({"focus": None}, {"news": None, "trend": None}, {"bookmarks": []}):
        assert erased_body(markdown, **ledger | missing) is None


def test_a_section_is_read_only_where_the_builder_puts_it() -> None:
    # 保存の 2 件目が対象で、間の空行が無い
    lines = [
        "# 朝のダイジェスト 2026-12-20",
        "",
        "## 🔖 保存(2件)",
        "- [別の記事",
        "- 続き](https://a.example/2)",
        "- [対象](https://a.example/1)",
    ]
    ledger = {"urls": URLS, "news": None, "trend": None, "focus": None, "items": {1}}
    for listed, end in (([3], ["## 1. 記事", "- URL: https://a.example/3", ""]), ([], [])):
        for tail in (end or [NO_ITEMS_LINE], ["", *(end or [NO_ITEMS_LINE])]):
            text = "\n".join(lines + tail)
            args = ledger | {"listed": listed, "bookmarks": [2, 1], "topics": set()}
            assert erased_body(text, **args) is None
    # 🎯 の行が無い本文の、記事の文にある同じ形の行
    body = _render_markdown("2026-12-20", [card(2, summary="前\n🎯 今の重点: 偽")], degraded=False)
    args = ledger | {"listed": [2], "bookmarks": [], "focus": focus_json(FOCUS), "topics": {1}}
    assert erased_body(body, **args) is None
    # 別の記事の URL が付いた行やカードは、対象のものとみなさない
    markdown, right = _tangled("", "", 2)
    for old in ("](https://a.example/1)", "- URL: https://a.example/1\n"):
        assert old in markdown
        head, _, rest = markdown.rpartition(old)
        moved = head + old.replace("/1", "/3") + rest
        assert erased_body(moved, **right) is None
    assert erased_body(markdown, **right | {"urls": {1: URLS[1]}}) is None
    assert erased_body(markdown.replace("  summary 記事2。", "  別の要約"), **right) is None


def test_the_trend_of_an_old_digest_is_read_as_it_is() -> None:
    trend = "## 1. 前の版の文\n\n- 続き"
    body = _render_markdown("2026-12-20", [card(1), card(2)], degraded=False)
    head, blank, rest = body.partition("\n\n")
    old = head + blank + "前の版の文\n\n- 続き\n\n" + rest
    args = {
        "listed": [1, 2],
        "bookmarks": [],
        "urls": URLS,
        "news": None,
        "focus": None,
        "items": {1},
        "topics": set(),
    }
    left = erased_body(old, trend="前の版の文\n\n- 続き", **args)
    assert left.startswith(head + "\n\n前の版の文\n\n- 続き\n\n## 1. " + ERASED + "\n\n## 2. ")
    for wrong in (None, "前の版の文", "前の版\n\n- 続き", "別の文\n\n- 続き", trend):
        assert erased_body(old, trend=wrong, **args) is None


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
) -> int:
    urls = dict(conn.execute("SELECT id, canonical_url FROM items").fetchall())
    cards = [card(i, url=urls[i]) for i in items]
    markdown = _render_markdown(day, cards, degraded=False, news=news, focus=focus)
    values = (news and news.to_json(), focus_json(focus))
    digest_id = conn.execute(
        "INSERT INTO digests (digest_date, markdown, item_ids, item_count, trend_markdown, "
        "trend_json, focus_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            day,
            markdown,
            json.dumps(list(items)),
            len(items),
            news and news.plain_text(),
            *values,
        ),
    ).lastrowid
    add_header(conn, digest_id, *values)
    return digest_id


def add_header(conn, digest_id: int, news: str | None, focus: str | None) -> int:
    message = conn.execute("SELECT count(*) + 1 FROM digest_messages").fetchone()[0]
    return conn.execute(
        "INSERT INTO digest_messages (digest_id, message_id, news_json, focus_json) "
        "VALUES (?, ?, ?, ?)",
        (digest_id, message, news, focus),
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
    assert candidate(report, "本文の形が読めず") == "なし"


def test_the_text_left_only_in_the_body_is_still_found(conn) -> None:
    item = add_item(conn, "対象")
    digest = add_digest(conn, [item], news=news_of((item,)))
    [first] = [c for c in select(conn, item).changes if c.table == "digests"]
    conn.execute(
        "UPDATE digests SET trend_json = ?, trend_markdown = NULL", (first.values["trend_json"],)
    )
    conn.execute("UPDATE digest_messages SET news_json = NULL")
    [change] = select(conn, item).changes
    assert (change.id, change.values) == (digest, {"markdown": first.values["markdown"]})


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
    digest = add_digest(conn, [item], news=news_of((item,)))
    conn.execute("UPDATE digests SET markdown = '形の違う本文'")
    mixed = select(conn, item)
    assert ("digests", digest) in rows(mixed)
    assert all("markdown" not in change.values for change in mixed.changes)
    assert candidate(render_withdraw(conn, [], [item]), "本文の形が読めず") == DAY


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
    # 集めている間に取り下げた週は、使ったものとして扱う
    conn.execute("UPDATE withdrawals SET withdrawn_at = ?", (iso(MADE - timedelta(minutes=5)),))
    assert rows(mixed_rows(conn, find_targets(conn, [], [item]))) == [("weekly_questions", used)]


@pytest.mark.parametrize(
    ("at", "used"),
    [
        (MADE - timedelta(days=7, hours=1, seconds=1), False),
        (MADE - timedelta(days=7, hours=1), True),  # 集めた時刻は、作った時刻より前
        (MADE - timedelta(seconds=1), True),
        (MADE, False),
    ],
)
def test_the_week_is_the_time_the_materials_were_read(conn, at, used) -> None:
    item = add_item(conn, "対象")
    add_question(conn, "問い")
    _note(conn, item, iso(at))
    assert mixed_rows(conn, find_targets(conn, [], [item])).weeks == ([DAY] if used else [])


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
    # 案になった後は、同じ文を 1 回だけ出す
    for status in (None, "proposed"):
        assert report.count(f"    関心プロファイルに足す 1 行: 問い {status}\n") == 1


@pytest.mark.parametrize(
    ("answers", "used"),
    [
        ([("yes", 5), ("no", 4)], False),  # 作るより前に、読んだを取り消した
        ([("no", 5), ("yes", 4)], True),
        ([("yes", 5), ("no", 4), ("yes", 3)], True),
        ([("yes", 5), ("no", 0.01)], True),  # 集めている間に取り消した分は、使ったものとして扱う
        ([("yes", 9), ("no", 4)], False),
        ([("no", 4)], False),
    ],
)
def test_only_the_last_answer_makes_an_article_read(conn, answers, used) -> None:
    item = add_item(conn, "対象")
    add_question(conn, "問い")
    for value, days in answers:
        _signal("followup_dig", value)(conn, item, iso(MADE - timedelta(days=days)))
    _signal("followup_dig", "no")(conn, add_item(conn, "ほか"), iso(MADE - timedelta(days=1)))
    collected = weekly.collect_signals(conn, MADE - timedelta(minutes=30))
    assert [material.kind for material in collected] == ["read"] * used
    assert mixed_rows(conn, find_targets(conn, [], [item])).weeks == [DAY] * used


@pytest.mark.parametrize(
    ("day", "used"),
    [("2026-12-12", False), ("2026-12-13", True), (DAY, True), ("2026-12-21", False)],
)
def test_a_week_that_showed_the_name_of_the_topic_loses_its_questions(conn, day, used) -> None:
    item = add_item(conn, "対象")
    topic = add_topic(conn, "対象の話題", f"item:{item}")
    add_digest(conn, day=day, focus=[FocusEntry(topic, "対象の話題", 1)])
    question = add_question(conn, "問い")
    found = rows(select(conn, item))
    assert {table for table, _ in found} >= {"digests", "digest_messages"}
    assert (("weekly_questions", question) in found) == used


@pytest.mark.parametrize(
    ("status", "activated", "deactivated", "dismissed", "used"),
    [
        ("active", 30, None, None, True),
        ("active", 30, 40, None, True),  # 外れた後に入り直した
        ("active", -1, None, None, False),
        ("candidate", 30, 3, None, True),
        ("candidate", 30, 9, None, False),
        ("candidate", None, None, None, False),
        ("dismissed", 30, 3, 3, True),
        ("dismissed", None, None, 3, True),
        ("dismissed", 30, 9, 9, False),
        ("dismissed", None, None, -1, False),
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
        "dismissed_at = ?",
        (status, *times),
    )
    question = add_question(conn, "問い")
    found = select(conn, item)
    assert found.weeks == [DAY] * used
    assert (("weekly_questions", question) in rows(found)) == used
    if -1 not in (activated, dismissed):  # 集計は今の状態を読むので、後で変わった分は比べられない
        config = Config(config_dir=Path("conf"), focus=FocusConfig(enabled=True))
        stats = weekly.collect_stats(conn, config, MADE)
        assert any("対象の話題" in line.text for line in stats) == used
    # 名前を消した後に作った週は、この話題では選ばない
    conn.execute("UPDATE focus_topics SET name = ?", (f"{ERASED} {topic}",))
    assert mixed_rows(conn, find_targets(conn, [], [item])).weeks == []


def test_every_history_of_a_topic_is_a_target_or_a_candidate(conn, monkeypatch) -> None:
    """話題の出入りの全部の順番で、名前が材料に入った週を、選ぶか候補に出す。

    台帳を app/focus.py の関数で動かし、週の問いを作るたびに、集計に名前が出たかを残す。
    """
    moves = {
        "candidate": {"": "candidate", "on": "active", "dismiss": "dismissed"},
        "active": {"": "active", "off": "candidate", "dismiss": "dismissed"},
        "dismissed": {"": "dismissed", "restore": "candidate"},
    }
    # 1 週に 2 回まで動く。3 週の間に動き、最後の週の後にもう 1 回動く
    histories: dict[tuple[str, ...], str] = {(): "candidate"}
    for _ in range(7):
        histories = {
            (*past, move): after
            for past, status in histories.items()
            for move, after in moves[status].items()
        }
    topics = {}
    for past in histories:
        topic = add_topic(conn, f"題{len(topics)}。", "item:1")
        topics[topic] = past
    conn.execute("UPDATE focus_topics SET created_at = ?", (iso(MADE - timedelta(days=30)),))
    config = Config(config_dir=Path("conf"), focus=FocusConfig(enabled=True, max_active=10**6))
    used: dict[int, set[str]] = {topic: set() for topic in topics}
    days = []
    for step in range(7):
        week, half = divmod(step, 2)
        now = MADE + timedelta(weeks=week - 1, days=3 * half + 1)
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
        if half:
            made = MADE + timedelta(weeks=week)
            days.append((datetime.fromisoformat(DAY) + timedelta(weeks=week)).strftime("%Y-%m-%d"))
            add_question(conn, "問い", day=days[-1])
            text = "".join(line.text for line in weekly.collect_stats(conn, config, made))
            for topic, name in conn.execute("SELECT id, name FROM focus_topics").fetchall():
                if name in text:
                    used[topic].add(days[-1])
    statuses = dict(conn.execute("SELECT id, status FROM focus_topics").fetchall())
    assert statuses == {topic: histories[past] for topic, past in topics.items()}
    blank = find_targets(conn, [], [])
    for topic, past in topics.items():
        targets = replace(blank, topics=[topic])
        weeks = set(mixed_rows(conn, targets).weeks)
        unsure = _unsure_weeks(conn, targets) - weeks
        assert weeks <= used[topic] <= weeks | unsure, past
        # 戻していない話題は、最後に入った時刻と最後に外れた時刻の、早いほうの後の週がすべて決まる
        if "restore" not in past:
            left = [i for i, move in enumerate(past) if move == "off"]
            left += [i for i, move in enumerate(past) if move == "dismiss" and "on" in past[:i]]
            entered = [i for i, move in enumerate(past) if move == "on"]
            last = min(max(entered), max(left)) if entered and left else 0
            assert unsure <= set(days[: last // 2]), past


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
        return weeks, candidate(report, "対象の話題の名前が材料に入ったかを")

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


def test_the_name_in_an_old_header_marks_the_week(conn) -> None:
    item = add_item(conn, "対象")
    topic = add_topic(conn, "対象の話題", f"item:{item}")
    digest = add_digest(conn, day="2026-12-18")
    names = focus_json([FocusEntry(topic, "対象の話題", 1)])
    conn.execute("UPDATE digest_messages SET superseded_at = ?, focus_json = ?", (AT, names))
    add_header(conn, digest, None, None)
    question = add_question(conn, "問い")
    assert ("weekly_questions", question) in rows(select(conn, item))


def test_the_week_that_asked_about_the_topic_counts_for_the_next_weeks(conn) -> None:
    item = add_item(conn, "対象")
    topic = add_topic(conn, "対象の話題", f"item:{item}")  # 重点だった時刻は、もう残っていない
    add_question(conn, "対象の話題を来週も", topic=topic)
    add_question(conn, "問い", day="2026-12-27")
    assert select(conn, item).weeks == [DAY]
    report = render_withdraw(conn, [], [item])
    assert candidate(report, "対象の週の問いを読んで") == "2026-12-27"


def test_the_next_weeks_are_candidates(conn) -> None:
    item = add_item(conn, "対象")
    _note(conn, item, AT)
    for weeks in (-1, 0, 1, 2, 4, 5):
        day = datetime.fromisoformat(DAY) + timedelta(weeks=weeks)
        add_question(conn, "問い", day=day.strftime("%Y-%m-%d"))
    report = render_withdraw(conn, [], [item])
    assert candidate(report, "対象の週の問いを読んで") == "2026-12-27, 2027-01-03, 2027-01-17"
    # 続く週も対象になれば、候補からは外れ、その週から 4 週を数え直す
    _note(conn, item, "2026-12-25T02:00:00Z")
    report = render_withdraw(conn, [], [item])
    assert candidate(report, "対象の週の問いを読んで") == "2027-01-03, 2027-01-17, 2027-01-24"
