"""取り下げの対象の文を DB から消す(`intel withdraw --write`。GH#768・設計 01 §6)。"""

from __future__ import annotations

import fcntl
import json
import logging
import shutil
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from app import withdraw_write
from app.cli import app
from app.config import Config, FocusConfig, TelegramConfig, XSearchConfig
from app.db import apply_migrations, connect
from app.db_lock import db_in_use
from app.delivery.poller_version import poller_lock_path
from app.delivery.surveys import WEEKLY_INTRO, send_weekly_questions
from app.delivery.telegram import deliver_digest
from app.focus import (
    active_focus,
    clean_name,
    dismiss_topic,
    prompt_topics,
    refresh_status,
    restore_topic,
)
from app.focus_x import effective_slots, revert_stale
from app.models import FocusEntry, NewsEvent, NewsLink, NewsSection
from app.reader_list import reader_list
from app.weekly import build_prompt, collect_stats, previous_questions
from app.withdraw import render_withdraw
from app.withdraw_write import ReportChanged, UnsentDigest, Written, write_withdraw
from app.withdrawals import ERASED, is_withdrawn_post
from tests import test_withdraw as plain
from tests import test_withdraw_mixed as mixed

TARGET, CONTROL = "甲", "乙"
DAY = mixed.LATER  # seed_texts が別の日の配信を作るので、ずらす
NOW = datetime(2026, 12, 20, 3, 0, tzinfo=UTC)
FOCUS = Config(config_dir=Path(), focus=FocusConfig(enabled=True, enter_score=0.5, exit_score=0.1))
logger = logging.getLogger("intel.test")

Rows = dict[tuple[str, int], dict[str, object]]


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute(
        "INSERT INTO sources (type, name) VALUES "
        "('rss', 'feed'), ('x', 'x:bookmark'), ('x', 'x:home')"
    )
    yield conn
    conn.close()


def rows(conn) -> Rows:
    """DB のすべての行。"""
    return {
        (table["name"], row["_row"]): dict(row)
        for table in conn.execute("SELECT name FROM pragma_table_list WHERE schema = 'main'")
        if not table["name"].startswith("sqlite_")
        for row in conn.execute(f"SELECT rowid AS _row, * FROM {table['name']}")
    }


def seed(conn, name: str, tweet_id: str, day: str, *others: int) -> tuple[int, Rows]:
    """文が入るすべての列に、name の文を入れる。(記事, 入れた行)を返す。others は同じ配信の記事。"""
    before = rows(conn)
    item, _ = plain.seed_texts(conn, name, tweet_id)
    # seed_texts は hash の列にも name を入れる
    conn.execute("UPDATE analyses SET input_hash = '' WHERE item_id = ?", (item,))
    conn.execute("UPDATE focus_topics SET name = 'id ' || id WHERE name = ?", (name,))
    topic = mixed.add_topic(conn, f"{name}の話題", f"item:{item}")
    conn.execute(
        "INSERT INTO focus_x_slots (topic_id, activated_at, query, status) "
        "VALUES (?, 'x', ?, 'declined')",
        (topic, f"{name}の検索"),
    )
    mixed.add_digest(
        conn,
        [*others, item],
        day=day,
        news=NewsSection((NewsEvent(f"{name}の出来事", f"{name}の要約", (), (item,)),)),
        focus=[FocusEntry(topic, f"{name}の話題", 1)],
    )
    mixed.add_question(conn, f"{name}の続き", day=day, topic=topic, status="applied")
    mixed.add_question(conn, f"{name}の問い", day=day, status="proposed")
    added = {key: row for key, row in rows(conn).items() if key not in before}
    # まだ文を入れていない列を、列の分類から探して埋める(実装の表は使わない)
    for table, row_id in added:
        other = {
            *" ".join(g.get(table, "") for g in (plain.HUMAN, plain.KEYS, plain.NO_TEXT)).split(),
            *mixed.MIXED_COLUMNS.get(table, ()),
        }
        for column, kind in conn.execute("SELECT name, type FROM pragma_table_info(?)", (table,)):
            time = column.endswith(("_at", "_date"))
            if kind == "TEXT" and column not in other and not time:
                conn.execute(
                    f"UPDATE {table} SET {column} = ? WHERE rowid = ?",
                    (json.dumps(f"{name} {column}", ensure_ascii=False), row_id),
                )
    return item, {key: row for key, row in rows(conn).items() if key in added}


def write(conn, refs=(), items=(), investigations=(), weeks=()) -> Written:
    """報告を見てから書く。"""
    selected = (list(refs), list(items), list(investigations), list(weeks))
    return write_withdraw(conn, render_withdraw(conn, *selected), NOW, *selected)


def test_every_text_of_the_target_is_erased_and_nothing_else_changes(conn) -> None:
    control, _ = seed(conn, CONTROL, "12345", "2026-12-06")
    target, own = seed(conn, TARGET, "1234", DAY, control)
    before = rows(conn)
    assert sum(TARGET in str(value) for row in own.values() for value in row.values()) > 40

    written = write(conn, ["1234"], weeks=[DAY])
    after = rows(conn)
    [digest] = [key for key in own if key[0] == "digests"]
    assert f"示唆 記事{control}。" in after[digest]["markdown"]  # 同じ配信の、ほかの記事のカード
    for key, row in after.items():
        assert not [c for c, v in row.items() if TARGET in str(v) or f"記事{target}。" in str(v)]
        if key not in own and key[0] != "withdrawals":
            assert row == before[key]
    assert before.keys() <= after.keys()  # 行は消さない
    assert written.unreadable == []
    assert written.rows["dig_questions"] == 2
    kept = ("source_id", "external_id", "url", "canonical_url", "content_hash", "fetched_at")
    assert all(after["items", target][c] == before["items", target][c] for c in kept)

    # もう一度かけても、消す文と閉じる行は無く、何も変わらない
    report = render_withdraw(conn, ["1234"], weeks=[DAY])
    assert [report.count(f"{head}\n  なし\n") for head in ("残っている行", "切り離す)")] == [1, 1]
    assert write(conn, ["1234"], weeks=[DAY]) == Written({}, [], [])
    assert rows(conn) == after


@pytest.mark.parametrize(
    "change",
    [
        "INSERT INTO item_notes (item_id, note) VALUES (1, '見せた後の感想')",
        "UPDATE dig_queue SET status = 'queued'",
        "INSERT INTO items (source_id, url, canonical_url, content_hash, dup_of_item_id)"
        " VALUES (1, 'u', 'u', 'h', 1)",
        "INSERT INTO focus_evidence (subject, signal_kind, signal_ref, observed_at, topic_id)"
        " SELECT subject, 'x_like', 9999, observed_at, topic_id FROM focus_evidence"
        " WHERE topic_id IS NOT NULL LIMIT 1",
    ],
)
def test_nothing_is_written_when_the_report_is_out_of_date(conn, change) -> None:
    seed(conn, TARGET, "1234", DAY)
    shown = render_withdraw(conn, ["1234"])
    conn.execute(change)
    before = rows(conn)
    with pytest.raises(ReportChanged):
        write_withdraw(conn, shown, NOW, ["1234"])
    assert (rows(conn), conn.in_transaction) == (before, False)


def test_nothing_is_written_when_some_text_is_left(conn, monkeypatch) -> None:
    seed(conn, TARGET, "1234", DAY)
    before = rows(conn)
    monkeypatch.setattr(withdraw_write, "_clear", lambda *args: None)
    with pytest.raises(RuntimeError, match="文が残った"):
        write(conn, ["1234"])
    assert (rows(conn), conn.in_transaction) == (before, False)


def test_the_erased_text_does_not_stay_in_the_free_space_of_the_file(conn, tmp_path) -> None:
    item = mixed.add_item(conn, TARGET)
    body = "erased body "
    conn.execute(
        "INSERT INTO documents (item_id, extracted_text, extraction_status, expires_at) "
        "VALUES (?, ?, 'ok', 'x')",
        (item, body * 3000),  # 何ページにもわたる長さ
    )

    def on_disk() -> bool:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return body.encode() in (tmp_path / "intel.db").read_bytes()

    assert on_disk()
    write(conn, items=[item])
    assert not on_disk()


# --- 記録と、終わっていない仕事 ---


@pytest.mark.parametrize("status", ["pending", "failed"])
def test_an_unreadable_digest_must_be_sent_first(conn, status) -> None:
    """残した文が、後でヘッダに載って届く。"""
    seed(conn, TARGET, "1234", DAY)
    conn.execute("UPDATE digests SET markdown = '形の違う本文' WHERE digest_date = ?", (DAY,))
    conn.execute(
        "UPDATE digests SET delivery_status = iif(digest_date = ?, ?, 'sent')", (DAY, status)
    )
    before = rows(conn)
    with pytest.raises(UnsentDigest, match=f"^{DAY}$"):
        write(conn, ["1234"])
    assert (rows(conn), conn.in_transaction) == (before, False)
    conn.execute("UPDATE digests SET delivery_status = 'sent'")
    assert write(conn, ["1234"]).unreadable == [DAY]


def test_a_topic_left_in_an_unreadable_digest_is_reported_every_time(conn) -> None:
    """話題を証拠から切り離すと、次からは対象に入らない。"""
    item = mixed.add_item(conn, TARGET)
    topic = mixed.add_topic(conn, TARGET, f"item:{item}")
    mixed.add_digest(conn, day=DAY, focus=[FocusEntry(topic, TARGET, 1)])
    conn.execute("UPDATE digests SET markdown = '形の違う本文', delivery_status = 'sent'")
    assert [write(conn, items=[item]).unreadable for _ in range(2)] == [[DAY], [DAY]]


@pytest.mark.parametrize("unreadable", [False, True])
def test_the_name_of_an_erased_topic_is_not_given_to_the_reader(conn, unreadable) -> None:
    """本文を読めない配信には名前が残る。前に渡した相手にも、名前の無い配信を渡し直す。"""
    target, control = mixed.add_item(conn, TARGET), mixed.add_item(conn, CONTROL)
    topics = [
        FocusEntry(mixed.add_topic(conn, name, f"item:{item}"), name, 1)
        for name, item in ((TARGET, target), (CONTROL, control))
    ]
    digest = f"digest:{mixed.add_digest(conn, day=DAY, focus=topics)}"
    if unreadable:
        conn.execute("UPDATE digests SET markdown = '形の違う本文', delivery_status = 'sent'")
    known = {entry["id"]: entry["rev"] for entry in reader_list(conn, FOCUS)["entries"]}

    write(conn, items=[target])

    [names] = [
        entry["focus"]
        for entry in reader_list(conn, FOCUS, known)["entries"]
        if entry["id"] == digest
    ]
    assert names == [CONTROL]


def test_a_topic_whose_own_name_starts_with_the_mark_is_kept(conn) -> None:
    """「(取り下げ)」で始まる話題を、前に消した話題と取り違えない。"""
    name = f"{ERASED} 法案の再提出"
    assert clean_name(name) == name
    topic = mixed.add_topic(conn, name)
    mixed.add_digest(conn, day=DAY, focus=[FocusEntry(topic, name, 1)])
    write(conn, items=[mixed.add_item(conn, TARGET)])
    conn.execute("UPDATE focus_topics SET status = 'active'")
    assert name in build_prompt(FOCUS, collect_stats(conn, FOCUS, NOW), [], "0")
    [text] = conn.execute("SELECT markdown FROM digests").fetchone()
    [header] = conn.execute("SELECT focus_json FROM digest_messages").fetchone()
    assert name in text and json.loads(header)["topics"][0]["name"] == name


def test_the_day_of_an_unreadable_digest_stays_in_the_vault_list(conn) -> None:
    """文を消した後の報告でも、読めない配信の Daily を探すように案内する。"""
    item = mixed.add_item(conn, TARGET)
    topic = mixed.add_topic(conn, TARGET, f"item:{item}")
    mixed.add_digest(conn, day=DAY, focus=[FocusEntry(topic, TARGET, 1)])
    conn.execute("UPDATE digests SET markdown = '形の違う本文', delivery_status = 'sent'")
    write(conn, items=[item])
    assert plain.candidate(render_withdraw(conn, [], [item]), "Daily の") == DAY


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("url", ["https://b.example/q", "https://a.example/p\x1b"])
def test_nothing_is_written_when_an_id_points_at_another_article(conn, linked, url) -> None:
    """id と件数が同じでも、記事が違えば、見せた報告とは別のものになる。"""
    item = plain.add_item(conn, "https://a.example/p ", source="x:bookmark", external_id="1234")
    plain.add_signal(conn, "bookmark", "1234", item)
    selected = (["1234"], []) if linked else ([], [item])
    shown = render_withdraw(conn, *selected)
    conn.execute("UPDATE items SET canonical_url = ?", (url,))
    before = rows(conn)
    with pytest.raises(ReportChanged):
        write_withdraw(conn, shown, NOW, *selected)
    assert rows(conn) == before


LOOK_ALIKES = ["A B", "A\tB", "A\\tB", "A\xa0B", "A B\n", "A\u200b B", "A\ue0001", "A\U000e0001"]


@pytest.mark.parametrize("angle", LOOK_ALIKES)
def test_nothing_is_written_when_a_text_changed_only_in_invisible_characters(conn, angle) -> None:
    """再依頼は、深掘りの観点だけを書き換える。件数は変わらない。"""
    item, _ = seed(conn, TARGET, "1234", DAY)
    for shown in set(LOOK_ALIKES) - {angle}:
        conn.execute("UPDATE dig_queue SET angle = ? WHERE item_id = ?", (shown, item))
        report = render_withdraw(conn, [], [item])
        assert report.replace("\n", "").isprintable()
        conn.execute("UPDATE dig_queue SET angle = ? WHERE item_id = ?", (angle, item))
        before = rows(conn)
        with pytest.raises(ReportChanged):
            write_withdraw(conn, report, NOW, [], [item])
        assert rows(conn) == before


def test_the_note_names_in_the_report_have_no_control_characters(conn) -> None:
    item, _ = seed(conn, TARGET, "1234", DAY)
    conn.execute("UPDATE dig_results SET note_name = 'A' || char(27) || 'B', source_note_name = ''")
    report = render_withdraw(conn, [], [item])
    assert "A\\u001bB" in plain.candidate(report, "DeepDive のノート")


def test_the_url_in_the_report_shows_every_character_outside_ascii(conn) -> None:
    """読めなかった URL は、もとの文字列のまま DB にある。"""
    item = mixed.add_item(conn, TARGET)
    conn.execute("UPDATE items SET canonical_url = 'https://a.example/' || char(27, 1072) || 'b'")
    report = render_withdraw(conn, ["https://a.example/\n\u0430"], [item])
    assert f"    {item}: https://a.example/\\u001b\\u0430b\n" in report
    assert "  DB に行が無い: https://a.example/\\n\\u0430\n" in report


def test_nothing_is_written_when_a_digest_became_unreadable(conn, monkeypatch) -> None:
    seed(conn, TARGET, "1234", DAY)
    before = rows(conn)
    monkeypatch.setattr(
        withdraw_write,
        "_close",
        lambda conn, *_: conn.execute("UPDATE digests SET markdown = '形の違う本文'"),
    )
    with pytest.raises(RuntimeError, match=DAY):
        write(conn, ["1234"])
    assert (rows(conn), conn.in_transaction) == (before, False)


def test_a_post_no_row_points_to_is_reported_as_unrecorded(conn) -> None:
    """記事の行の指し方ごとに、記録した後の取り込みの判定と比べる。"""
    plain.add_item(conn, "https://x.com/i/web/status/1")
    plain.add_item(conn, "https://a.example/2", source="x:bookmark", external_id="2")
    plain.add_item(conn, "https://a.example/3", external_id="3")  # 投稿の ID ではない
    article = plain.add_item(conn, "https://a.example/4", external_id="5")  # 同じ
    for post in "2345":
        plain.add_signal(conn, "like", post)
    plain.add_signal(conn, "bookmark", "4", article)  # 前からある記事に合流した
    posts = list("12345")
    line = "記録できない投稿"
    assert plain.candidate(render_withdraw(conn, posts), line) == "3, 4, 5"
    assert write(conn, posts).unrecorded == ["3", "4", "5"]
    assert [p for p in posts if not is_withdrawn_post(conn, p)] == ["3", "4", "5"]
    assert plain.candidate(render_withdraw(conn, posts, [article]), line) == "3, 5"
    assert line not in render_withdraw(conn, ["1", "2"])
    # 合流した記事を先に取り下げてあれば、投稿だけを渡しても、もう入らない
    write(conn, items=[article])
    assert plain.candidate(render_withdraw(conn, posts), line) == "3, 5"


def recorded(conn) -> list[tuple[str, int]]:
    return [tuple(r) for r in conn.execute("SELECT kind, ref_id FROM withdrawals ORDER BY 1, 2")]


def test_the_article_a_post_links_to_is_recorded_but_keeps_its_own_text(conn) -> None:
    linked = plain.add_item(conn, "https://a.example/p", source="x:bookmark", external_id="1234")
    conn.execute(
        "UPDATE items SET title = '記事の題', author = '投稿者', raw_payload = '\"投稿の文\"'"
    )
    plain.add_signal(conn, "bookmark", "1234", linked)
    conn.execute("INSERT INTO dig_queue (item_id, source) VALUES (?, 'bookmark')", (linked,))
    waiting = plain.add_investigation(conn, [linked], status="requested")
    report = render_withdraw(conn, ["1234"])
    assert plain.candidate(report, "対象の投稿がリンクした先の記事") == str(linked)
    assert "\n文が残っている行\n  items: 1\n  x_signals: 1\n\n" in report
    closed = (
        "  items: 1\n  dig_queue: 1\n  news_investigations: 1\n"
        f"  作り終えずに止める調査(news_investigations.id): {waiting}\n\n"
    )
    assert plain.candidate(report, "作っている途中の調査") == "なし"
    assert (
        "\n閉じる行(記事は選抜の対象から外し、キューと調査は終わらせ、話題は外して証拠から切り離す)"
        f"\n{closed}" in report
    )

    assert write(conn, ["1234"]).rows == {"items": 1, "x_signals": 1}
    item = conn.execute("SELECT * FROM items").fetchone()
    assert (item["title"], item["author"], item["raw_payload"]) == ("記事の題", None, None)
    assert (item["status"], item["skip_reason"]) == ("skipped", "withdrawn")
    assert conn.execute("SELECT status FROM dig_queue").fetchone()[0] == "passed"
    assert conn.execute("SELECT id, status, label FROM news_investigations").fetchone()[:] == (
        waiting,
        "failed",
        "見出し",
    )
    assert recorded(conn) == [("item", linked)]
    assert is_withdrawn_post(conn, "1234")


def test_what_is_already_recorded_is_kept(conn) -> None:
    item, investigation = plain.seed_texts(conn, TARGET, "1234")
    conn.execute("INSERT INTO withdrawals VALUES ('item', ?, '前の時刻')", (item,))
    write(conn, ["1234"])
    assert recorded(conn) == [("investigation", investigation), ("item", item)]
    kept = "SELECT withdrawn_at FROM withdrawals WHERE kind = 'item'"
    assert conn.execute(kept).fetchone()[0] == "前の時刻"


@pytest.mark.parametrize(
    ("status", "reason", "after"),
    [
        ("new", None, ("skipped", "withdrawn")),
        ("analyzed", None, ("skipped", "withdrawn")),
        ("digested", None, ("skipped", "withdrawn")),
        ("error", None, ("skipped", "withdrawn")),
        ("skipped", "stale", ("skipped", "withdrawn")),  # ブックマークすると戻る理由を残さない
        ("duplicate", None, ("duplicate", None)),
    ],
)
def test_the_item_is_no_longer_selected(conn, status, reason, after) -> None:
    item, other = mixed.add_item(conn, TARGET), mixed.add_item(conn, CONTROL)
    conn.execute("UPDATE items SET status = ?, skip_reason = ?", (status, reason))
    write(conn, items=[item])
    found = conn.execute("SELECT id, status, skip_reason FROM items").fetchall()
    assert [tuple(row) for row in found] == [(item, *after), (other, status, reason)]


@pytest.mark.parametrize(
    ("queue", "after"),
    [
        (("queued", None, None), "passed"),
        (("queued", "x", "x"), "passed"),
        (("done", "x", None), "done"),
        (("passed", None, "x"), "passed"),
    ],
)
def test_the_request_to_dig_is_closed(conn, queue, after) -> None:
    items = [mixed.add_item(conn, TARGET), mixed.add_item(conn, CONTROL)]
    conn.executemany(
        "INSERT INTO dig_queue (item_id, source, status, now_requested_at, now_started_at, "
        "now_callback_id) VALUES (?, 'request', ?, ?, ?, 'cb')",
        [(item, *queue) for item in items],
    )
    write(conn, items=items[:1])
    found = conn.execute(
        "SELECT status, now_requested_at, now_started_at, now_callback_id FROM dig_queue"
    )
    # 押した操作の id は、再配達を見分けるので残す
    assert [tuple(row) for row in found] == [(after, None, None, "cb"), (*queue, "cb")]


@pytest.mark.parametrize("status", ["requested", "running", "done", "failed"])
def test_an_unfinished_dig_for_the_outside_app_is_closed(conn, status) -> None:
    items = [mixed.add_item(conn, TARGET), mixed.add_item(conn, CONTROL)]
    conn.executemany(
        "INSERT INTO dig_outside_requests (item_id, status) VALUES (?, ?)",
        [(item, status) for item in items],
    )
    write(conn, items=items[:1])
    found = conn.execute("SELECT status, failure FROM dig_outside_requests ORDER BY item_id")
    closed = ("failed", "withdrawn") if status in ("requested", "running") else (status, None)
    assert [tuple(row) for row in found] == [closed, (status, None)]


@pytest.mark.parametrize("status", ["requested", "running", "done", "failed"])
def test_an_unfinished_investigation_is_closed(conn, status) -> None:
    item, other = mixed.add_item(conn, TARGET), mixed.add_item(conn, CONTROL)
    for used in (item, other):
        plain.add_investigation(conn, [used], status=status)
    write(conn, items=[item])
    found = conn.execute("SELECT status, failure FROM news_investigations").fetchall()
    closed = status in ("requested", "running")
    assert tuple(found[0]) == (("failed", "withdrawn") if closed else (status, None))
    assert tuple(found[1]) == (status, None)


def test_the_topic_never_returns_to_the_focus(conn) -> None:
    config = replace(FOCUS, x_search=XSearchConfig(slots=("元の枠",)))
    item, other = mixed.add_item(conn, TARGET), mixed.add_item(conn, CONTROL)
    topics = [
        mixed.add_topic(conn, name, f"item:{ref}")
        for name, ref in ((TARGET, item), (CONTROL, other))
    ]
    refresh_status(conn, FOCUS, NOW)
    assert {entry.topic_id for entry in active_focus(conn, FOCUS, now=NOW)} == {*topics}
    # 話題の語で X を検索する枠を、承認してある
    conn.execute(
        "INSERT INTO focus_x_slots (topic_id, activated_at, query, status, slot, replaced_query) "
        "SELECT id, activated_at, '\"甲\"', 'approved', 1, '元の枠' FROM focus_topics WHERE id = ?",
        topics[:1],
    )
    assert effective_slots(conn, config) == ('"甲"',)
    write(conn, items=[item])
    status = "SELECT status, dismissed_at IS NULL FROM focus_topics ORDER BY id"
    assert [tuple(row) for row in conn.execute(status)] == [("dismissed", 0), ("active", 1)]
    assert effective_slots(conn, config) == ("元の枠",)
    # 前のヘッダの「↩️ 戻す」を押しても、重点に入らず、LLM にも名前を渡さない
    assert restore_topic(conn, topics[0]) == "restored"
    refresh_status(conn, FOCUS, NOW)
    assert [entry.topic_id for entry in active_focus(conn, FOCUS, now=NOW)] == topics[1:]
    assert effective_slots(conn, config) == ("元の枠",)
    assert revert_stale(conn, NOW)[0]  # 朝の focus の段が、枠を閉じる
    assert [topic.topic_id for topic in prompt_topics(conn, FOCUS, NOW)] == topics[1:]


def test_the_weekly_llm_is_not_told_that_the_topic_was_dismissed(conn) -> None:
    item, other = mixed.add_item(conn, TARGET), mixed.add_item(conn, CONTROL)
    mixed.add_topic(conn, TARGET, f"item:{item}")
    kept = mixed.add_topic(conn, CONTROL, f"item:{other}")
    refresh_status(conn, FOCUS, NOW)
    write(conn, items=[item])
    dismiss_topic(conn, kept, NOW)

    prompt = build_prompt(FOCUS, collect_stats(conn, FOCUS, NOW), [], "0")
    assert f"🎯 外すを押した: {CONTROL})" in prompt
    assert ERASED not in prompt


# --- 消した後の配信 ---


class Api:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send_message(self, chat_id, text, *, reply_markup=None, reply_to_message_id=None) -> int:
        self.sent.append(text)
        return 9000 + len(self.sent)


TELEGRAM = Config(config_dir=Path(), telegram=TelegramConfig(owner_user_id=1, owner_chat_id=10))


def test_an_unsent_digest_is_sent_without_the_target(conn) -> None:
    item, other = mixed.add_item(conn, TARGET), mixed.add_item(conn, CONTROL)
    links = tuple(NewsLink(i, "") for i in (item, other))
    news = NewsSection((NewsEvent("二つの出来事", "要約", links, (item, other)),))
    digest = mixed.add_digest(conn, [item, other], news=news)
    conn.execute("DELETE FROM digest_messages")  # まだ送っていない
    write(conn, items=[item])
    conn.execute("UPDATE digests SET bookmark_item_ids = ?", (json.dumps([item, other]),))
    api = Api()
    assert deliver_digest(conn, TELEGRAM, api, digest, logger, sleep=lambda seconds: None) == 2
    header, card = api.sent
    assert card.startswith("2. ") and CONTROL in card  # 番号は変えない
    assert ERASED in header and "二つの出来事" not in header
    assert f"a.example/{CONTROL}" in header and f"a.example/{TARGET}" not in header
    # 飛ばしたカードがあっても、送り終えた配信になる(送り直さず、未配信とも知らせない)
    assert conn.execute("SELECT delivery_status FROM digests").fetchone()[0] == "sent"
    assert deliver_digest(conn, TELEGRAM, api, digest, logger, sleep=lambda seconds: None) == 0


def test_the_bookmarks_keep_their_numbers(conn) -> None:
    items = [mixed.add_item(conn, f"{n}番") for n in range(1, 13)]
    digest = mixed.add_digest(conn, items[:1], bookmarks=items)
    conn.execute("DELETE FROM digest_messages")  # まだ送っていない
    write(conn, items=[items[1]])
    api = Api()
    deliver_digest(conn, TELEGRAM, api, digest, logger, sleep=lambda seconds: None)
    section = api.sent[0].partition("🔖 保存(12件)\n")[2].splitlines()
    assert [line.partition(". ")[0] for line in section[:10]] == [str(n) for n in range(1, 11)]
    assert (section[1], section[10]) == (f"2. {ERASED}", "(他 2 件は Items ノートへ)")
    assert "3番" in section[2]


def test_erased_questions_are_neither_sent_nor_given_to_the_llm(conn) -> None:
    for name in (TARGET, CONTROL):
        mixed.add_question(conn, f"{name}の問い")
    conn.execute("UPDATE weekly_questions SET question = ? WHERE position = 1", (ERASED,))
    api = Api()
    assert send_weekly_questions(conn, TELEGRAM, api, logger, mixed.DAY)
    [sent] = api.sent
    assert f"{CONTROL}の問い" in sent and sent.startswith(WEEKLY_INTRO)  # 案内は、最初に送る問いに
    [previous] = previous_questions(conn, mixed.LATER)
    assert f"{CONTROL}の問い" in previous.text
    # すべて消した週も、その日の分を送り終えたことになる(次の周期に試し直さない)
    conn.execute("UPDATE weekly_questions SET question = ?, message_id = NULL", (ERASED,))
    assert send_weekly_questions(conn, TELEGRAM, api, logger, mixed.DAY)
    assert api.sent == [sent]


# --- command ---


def run(tmp_path: Path, *args: str, answer: str = "y\n") -> Result:
    conf = tmp_path / "conf"
    conf.mkdir(exist_ok=True)
    # db_path を書かないと、既定の本番の DB を読む
    (conf / "config.toml").write_text(f'[storage]\ndb_path = "{tmp_path / "intel.db"}"\n')
    args = ["withdraw", "1234", "--write", *args, "--config-dir", str(conf)]
    return CliRunner().invoke(app, args, input=answer)


def test_command_shows_the_report_and_writes_after_the_confirmation(conn, tmp_path) -> None:
    target, _ = seed(conn, TARGET, "1234", DAY)
    before, report = rows(conn), render_withdraw(conn, ["1234"], weeks=[DAY])
    refused = run(tmp_path, "--week", DAY, answer="n\n")
    assert refused.exit_code == 1 and refused.output.startswith(report)
    assert rows(conn) == before

    result = run(tmp_path, "--week", DAY)
    assert result.exit_code == 0, result.output
    assert result.output.startswith(report)
    # 書いた後は、件数だけを出す
    done = result.output.removeprefix(report)
    assert "取り下げを記録し、文を消した(" in done and "dig_questions 2 行" in done
    assert TARGET not in done and "記録できず" not in done
    assert ("item", target) in recorded(conn)
    assert conn.execute("SELECT title FROM items").fetchone()[0] is None

    assert "残っていた文は無い" in run(tmp_path, "--week", DAY).output


def test_command_writes_nothing_while_other_work_is_running(conn, tmp_path) -> None:
    seed(conn, TARGET, "1234", DAY)
    before = rows(conn)
    with db_in_use(conn):
        result = run(tmp_path)
    assert result.exit_code == 1
    assert "別の処理が DB を使っている" in result.output
    assert rows(conn) == before


def test_command_writes_nothing_while_an_older_poller_is_running(conn, tmp_path) -> None:
    """ロックを取らない前の版は、動いていても分からない。"""
    seed(conn, TARGET, "1234", DAY)
    before = rows(conn)
    with poller_lock_path(tmp_path / "intel.db").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = run(tmp_path)
        assert (result.exit_code, rows(conn)) == (1, before)
        assert "今と違うコードで動いている" in result.output
    assert run(tmp_path).exit_code == 0  # 止まっている


def test_command_stops_before_the_question_while_an_older_poller_is_running(
    conn, tmp_path, monkeypatch
) -> None:
    seed(conn, TARGET, "1234", DAY)
    asked = []
    monkeypatch.setattr("typer.confirm", lambda *_, **__: asked.append(1))
    with poller_lock_path(tmp_path / "intel.db").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = run(tmp_path)
    assert result.exit_code == 1 and "今と違うコードで動いている" in result.output
    assert not asked


def test_command_writes_nothing_when_an_older_poller_starts_before_the_answer(
    conn, tmp_path, monkeypatch
) -> None:
    seed(conn, TARGET, "1234", DAY)
    before = rows(conn)
    with poller_lock_path(tmp_path / "intel.db").open("w") as lock:
        monkeypatch.setattr("typer.confirm", lambda *_, **__: fcntl.flock(lock, fcntl.LOCK_EX))
        result = run(tmp_path)
    assert result.exit_code == 1 and "今と違うコードで動いている" in result.output
    assert rows(conn) == before


@pytest.mark.parametrize("replaced", [False, True])
def test_command_stops_when_the_db_is_gone(conn, tmp_path, monkeypatch, replaced) -> None:
    seed(conn, TARGET, "1234", DAY)
    db_path = tmp_path / "intel.db"

    def confirm(*_, **__) -> None:
        for suffix in ("", "-wal", "-shm"):
            Path(f"{db_path}{suffix}").rename(tmp_path / f"moved.db{suffix}")
        if replaced:
            db_path.write_text("DB でないファイル\n" * 100, encoding="utf-8")

    monkeypatch.setattr("typer.confirm", confirm)
    result = run(tmp_path)
    assert result.exit_code == 1 and "DB を開けない" in result.output
    assert db_path.exists() == replaced


def test_command_stops_when_the_db_is_replaced_by_its_copy(conn, tmp_path, monkeypatch) -> None:
    """報告が同じになる DB でも、見せたものと別の file には書かない。"""
    seed(conn, TARGET, "1234", DAY)
    db_path, other = tmp_path / "intel.db", tmp_path / "other.db"
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    shutil.copyfile(db_path, other)
    before = rows(conn)

    def confirm(*_, **__) -> None:
        for suffix in ("", "-wal", "-shm"):
            Path(f"{db_path}{suffix}").rename(tmp_path / f"moved.db{suffix}")
        other.rename(db_path)

    monkeypatch.setattr("typer.confirm", confirm)
    result = run(tmp_path)
    assert result.exit_code == 1 and "DB が別のものに替わった" in result.output
    assert rows(conn) == before
    replaced = connect(db_path)
    assert rows(replaced) == before
    replaced.close()


def test_command_writes_nothing_when_a_migration_is_pending(conn, tmp_path) -> None:
    seed(conn, TARGET, "1234", DAY)
    conn.execute(
        "DELETE FROM schema_migrations WHERE version = (SELECT max(version) FROM schema_migrations)"
    )
    before = rows(conn)
    (tmp_path / "intel.db.bak").unlink()  # fixture の migration が作った
    result = run(tmp_path)
    assert result.exit_code == 1 and "未適用の migration がある" in result.output
    assert rows(conn) == before
    assert not (tmp_path / "intel.db.bak").exists()


def test_command_writes_nothing_when_the_db_changed_after_the_report(
    conn, tmp_path, monkeypatch
) -> None:
    seed(conn, TARGET, "1234", DAY)
    before = rows(conn)

    def changed(*args) -> None:
        raise ReportChanged

    monkeypatch.setattr(withdraw_write, "write_withdraw", changed)
    result = run(tmp_path)
    assert result.exit_code == 1 and "もう一度、報告から見る" in result.output
    assert rows(conn) == before


def test_command_fails_when_a_digest_keeps_the_text(conn, tmp_path) -> None:
    """本文を読めない配信だけを残し、ほかの文は消す。"""
    item, _ = seed(conn, TARGET, "1234", DAY)
    conn.execute("UPDATE digests SET delivery_status = 'sent'")
    conn.execute("UPDATE digests SET markdown = '形の違う本文' WHERE digest_date = ?", (DAY,))
    result = run(tmp_path)
    assert result.exit_code == 1
    assert f"次の日の配信には、対象の文が残っている: {DAY}" in result.output
    assert conn.execute("SELECT title FROM items").fetchone()[0] is None
    assert ("item", item) in recorded(conn)


def test_command_tells_what_it_could_not_do(conn, tmp_path) -> None:
    plain.add_signal(conn, "like", "1234")
    result = run(tmp_path)
    assert result.exit_code == 0
    assert "次の投稿は記録できず、また入ることがある: 1234\n" in result.output

    seed(conn, TARGET, "1234", DAY)
    conn.execute("UPDATE digests SET markdown = '形の違う本文', delivery_status = 'failed'")
    before = rows(conn)
    result = run(tmp_path)
    assert result.exit_code == 1 and f"本文を読めない({DAY})" in result.output
    assert rows(conn) == before
