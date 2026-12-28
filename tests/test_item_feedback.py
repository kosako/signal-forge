"""頼む側に依存しない受け付け(GH#823)。Telegram からの動きは test_poller.py が確かめる。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.config import Config
from app.db import apply_migrations, connect
from app.dig_answer import receive_question, receive_request, start_discussion
from app.item_feedback import record_item_note, record_reaction
from tests.test_poller import add_dig_card, add_digest, answer_config

NOW = datetime(2026, 12, 29, 3, 0, tzinfo=UTC)
CARD_MESSAGE_ID = 500


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")  # id=2
    yield conn
    conn.close()


def count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def withdraw(conn: sqlite3.Connection, item_id: int) -> None:
    conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', ?)", (item_id,))


def ask(conn: sqlite3.Connection, config: Config, card: tuple[int, int], message_id: int | None):
    item_id, dig_id = card
    return receive_question(
        conn,
        config,
        dig_id,
        item_id,
        "まとめて" if message_id == 999 else "質問",
        now=NOW,
        chat_id=10,
        message_id=message_id,
        replied_message_id=CARD_MESSAGE_ID,
    )


def test_reaction_needs_a_delivered_item(conn) -> None:
    item_id, _dig_id = add_dig_card(conn)
    assert record_reaction(conn, item_id, "useful") == ("undelivered", None)
    assert count(conn, "signals") == 0

    add_digest(conn, [item_id])
    day = conn.execute("SELECT digest_date FROM digests").fetchone()[0]
    assert record_reaction(conn, item_id, "useful") == ("recorded", day)
    row = conn.execute("SELECT kind, item_id, value, signal_date, callback_id FROM signals")
    assert tuple(row.fetchone()) == ("reaction", item_id, "useful", day, None)


def test_reaction_is_repeated_only_for_the_same_callback(conn) -> None:
    item_id, _dig_id = add_dig_card(conn)
    add_digest(conn, [item_id])
    outcomes = [
        record_reaction(conn, item_id, "useful", callback).outcome
        for callback in ("a", "a", "b", None, None)
    ]
    assert outcomes == ["recorded", "repeated", "recorded", "recorded", "recorded"]
    assert count(conn, "signals") == 4


def test_repeated_callback_after_the_item_left_the_digest(conn) -> None:
    # 配信の作り直しで記事が外れた後の再配達も、断らずに再配達として扱う
    item_id, _dig_id = add_dig_card(conn)
    add_digest(conn, [item_id])
    record_reaction(conn, item_id, "useful", "a")
    conn.execute("UPDATE digests SET item_ids = '[]'")
    assert record_reaction(conn, item_id, "useful", "a").outcome == "repeated"
    assert record_reaction(conn, item_id, "useful", "b").outcome == "undelivered"


def test_reaction_to_a_withdrawn_item_is_recorded(conn) -> None:
    # 取り下げた記事でも、反応は受け付ける(設計 07 §7)
    item_id, _dig_id = add_dig_card(conn)
    add_digest(conn, [item_id])
    withdraw(conn, item_id)
    assert record_reaction(conn, item_id, "noise").outcome == "recorded"


def test_note_without_a_message(conn) -> None:
    item_id, _dig_id = add_dig_card(conn)
    assert record_item_note(conn, item_id, "感想") == "recorded"
    assert record_item_note(conn, item_id, "感想") == "recorded"  # 再配達を見分ける id が無い
    withdraw(conn, item_id)
    assert record_item_note(conn, item_id, "感想") == "withdrawn"
    assert count(conn, "item_notes") == 2


def test_note_recorded_before_withdrawal_is_repeated(conn) -> None:
    item_id, _dig_id = add_dig_card(conn)
    assert record_item_note(conn, item_id, "感想", chat_id=10, message_id=1) == "recorded"
    withdraw(conn, item_id)
    assert record_item_note(conn, item_id, "感想", chat_id=10, message_id=1) == "repeated"
    assert record_item_note(conn, item_id, "感想", chat_id=10, message_id=2) == "withdrawn"
    assert count(conn, "item_notes") == 1


def test_question_stops_at_the_daily_cap(conn, tmp_path) -> None:
    card, config = add_dig_card(conn), answer_config(tmp_path, cap=1)
    conn.execute("BEGIN IMMEDIATE")
    assert ask(conn, config, card, 1).outcome == "accepted"
    conn.execute("UPDATE dig_questions SET created_at = '2026-12-29T03:00:00Z'")
    assert ask(conn, config, card, 1).outcome == "repeated"
    assert ask(conn, config, card, 2).outcome == "capped"
    conn.execute("COMMIT")
    assert (count(conn, "item_notes"), count(conn, "dig_questions")) == (2, 1)


@pytest.mark.parametrize(("cap", "message_id"), [(0, 1), (5, None)])
def test_question_that_cannot_be_answered_is_a_note(conn, tmp_path, cap, message_id) -> None:
    card, config = add_dig_card(conn), answer_config(tmp_path, cap=cap)
    assert ask(conn, config, card, message_id).outcome == "noted"
    assert (count(conn, "item_notes"), count(conn, "dig_questions")) == (1, 0)


def test_question_on_a_withdrawn_item_leaves_nothing(conn, tmp_path) -> None:
    card, config = add_dig_card(conn), answer_config(tmp_path)
    withdraw(conn, card[0])
    assert ask(conn, config, card, 1).outcome == "withdrawn"
    assert (count(conn, "item_notes"), count(conn, "dig_questions")) == (0, 0)


def test_wrap_is_accepted_over_the_cap(conn, tmp_path) -> None:
    card, config = add_dig_card(conn), answer_config(tmp_path, cap=1)
    assert start_discussion(conn, card[1])
    assert ask(conn, config, card, 1) == ("accepted", True, False)
    conn.execute("UPDATE dig_questions SET created_at = '2026-12-29T03:00:00Z'")
    assert ask(conn, config, card, 2) == ("capped", True, False)
    assert ask(conn, config, card, 999) == ("accepted", True, True)


def test_request_outcomes(conn, tmp_path) -> None:
    (item_id, dig_id), config = add_dig_card(conn), answer_config(tmp_path, cap=1)

    def request(kind: str, cap: int = 1) -> str:
        settings = answer_config(tmp_path, cap=cap) if cap != 1 else config
        return receive_request(conn, settings, dig_id, item_id, kind, now=NOW)

    assert request("summary", cap=0) == "disabled"
    assert request("summary") == "accepted"
    conn.execute("UPDATE dig_questions SET created_at = '2026-12-29T03:00:00Z'")
    assert request("summary") == "repeated"  # 上限に達していても、受け付け済みを先に返す
    assert request("more") == "capped"
    withdraw(conn, item_id)
    assert request("summary") == "repeated"
    assert request("more", cap=5) == "withdrawn"
    assert count(conn, "dig_questions") == 1


@pytest.mark.parametrize(
    ("created_at", "outcome"),
    [("2026-12-28T14:59:59Z", "accepted"), ("2026-12-28T15:00:00Z", "capped")],
)
def test_daily_cap_is_counted_by_the_day_in_japan(conn, tmp_path, created_at, outcome) -> None:
    (item_id, dig_id), config = add_dig_card(conn), answer_config(tmp_path, cap=1)
    just_after_midnight = datetime(2026, 12, 28, 15, 30, tzinfo=UTC)  # 日本では 29 日の 0 時 30 分
    receive_request(conn, config, dig_id, item_id, "summary", now=just_after_midnight)
    conn.execute("UPDATE dig_questions SET created_at = ?", (created_at,))
    got = receive_request(conn, config, dig_id, item_id, "more", now=just_after_midnight)
    assert got == outcome
