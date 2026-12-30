"""外のアプリから届いた感想と質問(GH#829・設計 07 §11)。受け付けから、返事と記録まで。"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.config import Config, DigConfig
from app.delivery.surveys import read_confirm_items
from app.dig_answer import (
    REDIG_NOTICE,
    REDIG_OUTSIDE_NOTICE,
    answer_pending,
    enqueue_request,
    has_pending,
    has_unsent,
    open_discussion,
    receive_question,
    receive_request,
    start_discussion,
)
from app.dig_take import has_unrecorded_take, record_takes
from app.reader_apply import TEXT_MAX_CHARS, reader_apply
from app.reader_list import reader_get, reader_list
from tests import test_dig_answer as answers
from tests.test_reader_apply import OK, body, op, parse_operations

conn, config = answers.conn, answers.config
logger = logging.getLogger("test-outside-comments")


@pytest.fixture
def dig(conn, config) -> int:
    """Telegram に届いた深掘り 1 枚(記事 1・dig 1)。"""
    assert answers.add_dig(conn, config) == 1
    return 1


def say(conn, config, text: object, *, target: str = "dig:1", now: datetime | None = None):
    number = conn.execute("SELECT count(*) FROM reader_operations").fetchone()[0]
    operations = parse_operations(body(op(f"op-{number}", "comment", target, text=text)))
    [result] = reader_apply(conn, config, operations, now=now)["results"]
    return result["status"], result["reason"]


def reply(conn, config, text: str, message_id: int, *, now: datetime | None = None) -> str:
    return receive_question(
        conn,
        config,
        1,
        1,
        text,
        now=now or datetime.now(UTC),
        chat_id=10,
        message_id=message_id,
        replied_message_id=501,
    ).outcome


def work(conn, config, engine: answers.Engine | None = None) -> list[tuple[int, str]]:
    """intel answer の 1 回分。Telegram に送ったものを返す。"""
    sent: list[tuple[int, str]] = []

    def send(reply_to: int, text: str, _item_id: int | None) -> int:
        sent.append((reply_to, text))
        return (
            9000 + conn.execute("SELECT count(answer_message_id) FROM dig_questions").fetchone()[0]
        )

    answer_pending(conn, config, (engine or answers.Engine()).factory, send, logger)
    record_takes(conn, config, logger)
    return sent


def shown(conn, config) -> tuple[list[str], list[tuple]]:
    """記事の感想と、深掘りの質問(文・状態・返事)。"""
    article, dig = reader_get(conn, config, ["article:1", "dig:1"])["entries"]
    return [note["text"] for note in article["notes"]], [
        (question["question"], question["state"], question["answer"])
        for question in dig["questions"]
    ]


def notes(conn) -> list[str]:
    return [row[0] for row in conn.execute("SELECT note FROM item_notes ORDER BY id")]


def explainer(config: Config) -> str:
    folder = Path(config.obsidian.vault_path) / "SignalForge" / "DeepDive"
    return next(folder.glob("*-title.md")).read_text(encoding="utf-8")


def withdraw(conn) -> None:
    conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', 1)")


def at_rest(conn) -> bool:
    return not (has_pending(conn) or has_unsent(conn) or has_unrecorded_take(conn))


def test_comment_on_an_article_is_its_note(conn, config, dig) -> None:
    assert say(conn, config, " 良かった。\r\n次も\r読む\r", target="article:1") == OK
    assert shown(conn, config) == (["良かった。\n次も\n読む"], [])
    assert at_rest(conn)
    # 感想なので、日曜の「読んだ」のまとめ確認の対象になる
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date)"
        " VALUES ('reaction', 1, 'dig', '2026-12-20')"
    )
    assert [row["item_id"] for row in read_confirm_items(conn)] == [1]


def test_answer_to_a_question_is_not_sent_to_telegram(conn, config, dig) -> None:
    assert say(conn, config, "これは何?") == OK
    assert shown(conn, config) == ([], [("これは何?", "waiting", None)])
    assert has_pending(conn)

    assert work(conn, config) == []
    assert shown(conn, config)[1] == [("これは何?", "answered", "返事1")]
    assert at_rest(conn)
    row = conn.execute("SELECT answer_message_id, sent_at FROM dig_questions").fetchone()
    assert tuple(row) == (None, None)
    # 質問は、感想としても残るが、読んだ印には数えない(Telegram のリプライと同じ)
    assert notes(conn) == ["これは何?"]
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date)"
        " VALUES ('reaction', 1, 'dig', '2026-12-20')"
    )
    assert read_confirm_items(conn) == []


def test_telegram_answers_are_sent_as_before(conn, config, dig) -> None:
    assert reply(conn, config, "Telegram の質問", 700) == "accepted"
    assert say(conn, config, "外の質問") == OK
    assert enqueue_request(conn, 1, "summary")
    engine = answers.Engine()
    sent = work(conn, config, engine)
    assert [reply_to for reply_to, _ in sent] == [700, 501]
    # 前のやり取りとしては、どちらから書いたものも渡す
    assert "Telegram の質問" in engine.prompts[1] and "外の質問" in engine.prompts[2]
    assert at_rest(conn)


@pytest.mark.parametrize("kind", ["take", "both"])
def test_take_is_added_to_the_note_once(conn, config, dig, kind) -> None:
    before = explainer(config)
    assert say(conn, config, "判定軸が良い。\n使ってみる") == OK
    assert work(conn, config, answers.Engine(kind=kind)) == []
    added = explainer(config).removeprefix(before)
    assert "・外のアプリ・記録番号 1)\n\n判定軸が良い。\n使ってみる\n" in added
    assert conn.execute("SELECT value FROM signals WHERE kind = 'followup_dig'").fetchone()[0]
    assert at_rest(conn)
    assert work(conn, config) == []
    assert explainer(config).count("使ってみる") == 1


def test_take_waits_until_the_note_is_published(conn, config, dig) -> None:
    # 書き出す前の深掘りも一覧に出る。ノートが無いまま記録すると、追記を諦めて印だけが付く
    conn.execute("UPDATE dig_results SET published_at = NULL")
    assert say(conn, config, "良い") == OK
    work(conn, config, answers.Engine(kind="take"))
    assert at_rest(conn) and "外のアプリ" not in explainer(config)
    assert conn.execute("SELECT take_recorded_at FROM dig_questions").fetchone()[0] is None

    conn.execute("UPDATE dig_results SET published_at = '2026-12-26T00:00:00Z'")
    assert has_unrecorded_take(conn)
    assert record_takes(conn, config, logger) == 1
    assert "外のアプリ" in explainer(config)


def test_failed_question_can_be_sent_again(conn, config, dig) -> None:
    assert say(conn, config, "これは何?") == OK
    assert work(conn, config, answers.Engine(fail_on={1, 2})) == []  # 失敗の知らせも送らない
    assert at_rest(conn)
    assert shown(conn, config)[1] == [("これは何?", "failed", None)]

    assert say(conn, config, "これは何?") == OK
    assert work(conn, config, answers.Engine(fail_on={1, 2}, kind="take")) == []
    assert say(conn, config, "これは何?") == OK
    assert work(conn, config, answers.Engine(kind="take")) == []
    listed, questions = shown(conn, config)
    assert [state for _, state, _ in questions] == ["failed", "failed", "answered"]
    # 感想は 1 つのまま。記事の感想にも出さない
    assert notes(conn) == ["これは何?"] and listed == []
    assert explainer(config).count("これは何?") == 1

    # 作れた後は、同じ文でも新しく書いたものとして残す
    assert say(conn, config, "これは何?") == OK
    work(conn, config, answers.Engine(kind="take"))
    assert notes(conn) == ["これは何?"] * 2 and explainer(config).count("これは何?") == 2


@pytest.mark.parametrize("failed", [False, True])
def test_same_text_is_not_added_while_it_waits(conn, config, dig, failed) -> None:
    config = replace(config, dig=DigConfig(answer_daily_cap=2 if failed else 1))
    assert say(conn, config, "良い") == OK
    if failed:
        work(conn, config, answers.Engine(fail_on={1, 2}))
        assert say(conn, config, "良い") == OK
    assert say(conn, config, "良い") == OK  # 足さないので、上限にも当たらない
    assert say(conn, config, "別の文") == ("refused", "capped")
    work(conn, config, answers.Engine(kind="take"))
    assert notes(conn) == ["良い"] and explainer(config).count("良い") == 1


def test_text_in_a_discussion_is_separate(conn, config, dig) -> None:
    start_discussion(conn, 1)
    assert reply(conn, config, "面白い", 700) == "accepted"
    assert say(conn, config, "面白い") == OK  # 議論の返事を待っていても、別に受け付ける
    assert notes(conn) == ["面白い"] * 2
    work(conn, config, answers.Engine(fail_on={1, 2}))
    states = [state for _, state, _ in shown(conn, config)[1]]
    assert states == ["failed", "answered"]


def test_question_failed_in_telegram_can_be_sent_again(conn, config, dig) -> None:
    assert reply(conn, config, "これは何?", 700) == "accepted"
    [(reply_to, _)] = work(conn, config, answers.Engine(fail_on={1, 2}))
    assert reply_to == 700
    assert say(conn, config, "これは何?") == OK
    assert work(conn, config) == []
    assert notes(conn) == ["これは何?"] and shown(conn, config)[0] == []


def test_same_text_is_a_new_note_unless_it_failed(conn, config, dig) -> None:
    assert say(conn, config, "続きは?") == OK
    work(conn, config)
    assert say(conn, config, "続きは?") == OK
    assert notes(conn) == ["続きは?"] * 2
    # ボタンの依頼は本人の文ではなく、感想として残っていない
    assert enqueue_request(conn, 1, "summary")
    conn.execute("UPDATE dig_questions SET status = 'failed' WHERE request = 'summary'")
    assert say(conn, config, answers.REQUESTS["summary"]) == OK
    assert notes(conn)[2:] == [answers.REQUESTS["summary"]]


def test_later_no_is_not_replaced_by_a_late_take(conn, config, dig) -> None:
    from app.dig_take import mark_read

    mark_read(conn, 1, True, "2026-12-20")
    mark_read(conn, 1, False, "2026-12-20")
    assert say(conn, config, "良い") == OK
    work(conn, config, answers.Engine(kind="take"))
    values = "SELECT value FROM signals WHERE kind = 'followup_dig' ORDER BY id"
    assert [row[0] for row in conn.execute(values)] == ["yes", "no", "yes"]

    assert say(conn, config, "もっと良い") == OK
    mark_read(conn, 1, False, "2026-12-20")  # 書いた後に取り消した
    work(conn, config, answers.Engine(kind="take"))
    assert [row[0] for row in conn.execute(values)] == ["yes", "no", "yes", "no"]


def test_same_text_on_another_dig_is_a_new_note(conn, config, dig) -> None:
    assert answers.add_dig(conn, config, url="https://a.example/2") == 2
    assert say(conn, config, "これは何?") == OK
    work(conn, config, answers.Engine(fail_on={1, 2}))
    assert say(conn, config, "これは何?", target="dig:2") == OK
    rows = conn.execute("SELECT item_id FROM item_notes ORDER BY id")
    assert [row[0] for row in rows] == [1, 2]


def test_daily_cap_counts_both_and_a_refusal_leaves_nothing(conn, config, dig) -> None:
    config = replace(config, dig=DigConfig(answer_daily_cap=2))
    assert reply(conn, config, "1 件目", 700) == "accepted"
    assert say(conn, config, "2 件目") == OK
    assert say(conn, config, "3 件目") == ("refused", "capped")
    assert notes(conn) == ["1 件目", "2 件目"]
    assert reply(conn, config, "4 件目", 701) == "capped"
    # 記事への感想は返事を作らないので、上限に関わらない
    assert say(conn, config, "感想", target="article:1") == OK
    # 日本の日付が変わったら受け付ける
    conn.execute("UPDATE dig_questions SET created_at = '2026-12-26T14:59:59Z'")
    assert say(conn, config, "3 件目", now=datetime(2026, 12, 26, 14, tzinfo=UTC)) == (
        "refused",
        "capped",
    )
    assert say(conn, config, "3 件目", now=datetime(2026, 12, 26, 15, tzinfo=UTC)) == OK


def test_daily_cap_holds_when_the_day_changes_in_the_middle(conn, config, dig) -> None:
    config = replace(config, dig=DigConfig(answer_daily_cap=1))
    operations = [op(str(n), "comment", "dig:1", text=f"質問 {n}") for n in range(2)]
    started = datetime(2026, 12, 26, 14, 59, 59, tzinfo=UTC)
    results = reader_apply(conn, config, parse_operations(body(*operations)), now=started)
    assert [row["reason"] for row in results["results"]] == [None, "capped"]
    created = conn.execute("SELECT created_at FROM dig_questions").fetchall()
    assert [row[0] for row in created] == ["2026-12-26T14:59:59Z"]


@pytest.mark.parametrize("first", ["reply", "button"])
def test_daily_cap_counts_telegram_on_the_day_it_was_received(conn, config, dig, first) -> None:
    # Telegram の受付も、上限を見た時刻の日で数える(書いた時刻だと、日付が変わる間際に漏れる)
    config = replace(config, dig=DigConfig(answer_daily_cap=1))
    started = datetime(2026, 12, 26, 14, 59, 59, tzinfo=UTC)
    if first == "reply":
        assert reply(conn, config, "1 件目", 700, now=started) == "accepted"
    else:
        assert receive_request(conn, config, 1, 1, "summary", now=started) == "accepted"
    assert say(conn, config, "2 件目", now=started) == ("refused", "capped")
    assert reply(conn, config, "3 件目", 701, now=started) == "capped"
    next_day = datetime(2026, 12, 26, 15, tzinfo=UTC)
    assert say(conn, config, "2 件目", now=next_day) == OK


def test_no_answers_by_the_settings(conn, config, dig) -> None:
    config = replace(config, dig=DigConfig(answer_daily_cap=0))
    assert say(conn, config, "質問") == ("refused", "disabled")
    assert notes(conn) == []
    assert say(conn, config, "感想", target="article:1") == OK


def test_open_discussion_is_left_alone(conn, config, dig) -> None:
    start_discussion(conn, 1)
    assert say(conn, config, "まとめて") == OK
    assert open_discussion(conn, 1) is not None
    row = conn.execute("SELECT discussion_id, discussion_wrap FROM dig_questions").fetchone()
    assert tuple(row) == (None, 0)


def test_digging_again_is_refused_even_if_digging_is_off(conn, config, dig) -> None:
    config = replace(config, dig=DigConfig(daily_cap=0))
    assert say(conn, config, "調べ直して") == OK
    work(conn, config, answers.Engine(redig_on={1}))
    assert shown(conn, config)[1][0][2] == "返事1" + REDIG_OUTSIDE_NOTICE


def test_digging_again_is_not_queued(conn, config, dig) -> None:
    # 朝の深掘りのカードは Telegram に届くので、外のアプリからの調べ直しは積まずに伝える
    answers.add_document(conn, 1, "The article body. " * 200)
    assert say(conn, config, "別の観点で調べ直して") == OK
    assert work(conn, config, answers.Engine(redig_on={1})) == []
    [(_, state, answer)] = shown(conn, config)[1]
    assert state == "answered" and answer.endswith(REDIG_OUTSIDE_NOTICE.strip())
    assert conn.execute("SELECT count(*) FROM dig_queue").fetchone()[0] == 0
    assert conn.execute("SELECT redig FROM dig_questions").fetchone()[0] == 0

    assert reply(conn, config, "別の観点で調べ直して", 700) == "accepted"
    [(_, text)] = work(conn, config, answers.Engine(redig_on={1}))
    assert text.endswith(REDIG_NOTICE)
    assert conn.execute("SELECT count(*) FROM dig_queue").fetchone()[0] == 1


def test_withdrawn_article_takes_no_comment(conn, config, dig) -> None:
    assert say(conn, config, "質問") == OK
    withdraw(conn)
    assert at_rest(conn)  # 書いてあった質問にも、返事を作らない
    for target in ("article:1", "dig:1"):
        assert say(conn, config, "後から", target=target) == ("refused", "withdrawn")
    assert notes(conn) == ["質問"]


@pytest.mark.parametrize("target", ["article:1", "dig:1"])
def test_withdrawal_between_the_list_and_the_write(conn, config, dig, monkeypatch, target) -> None:
    from app import reader_apply as module

    def then_withdrawn(*args, **kwargs):
        withdraw(conn)
        return {}

    monkeypatch.setattr(module, "not_listed", then_withdrawn)
    assert say(conn, config, "質問", target=target) == ("refused", "withdrawn")
    assert notes(conn) == []


@pytest.mark.parametrize("target", ["article:1", "dig:1"])
def test_length_limit(conn, config, dig, target) -> None:
    assert say(conn, config, "あ" * (TEXT_MAX_CHARS + 1), target=target) == ("refused", "too_long")
    assert notes(conn) == []
    assert conn.execute("SELECT count(*) FROM reader_operations").fetchone()[0] == 0
    # 前後の空白は数えない。上限ちょうどの文は、返事を作るときに切らずに渡す
    text = "あ" * (TEXT_MAX_CHARS - 1) + "終"
    assert say(conn, config, f"  {text}\n", target=target) == OK
    assert notes(conn) == [text]
    engine = answers.Engine()
    work(conn, config, engine)
    assert all(text in prompt for prompt in engine.prompts)


@pytest.mark.parametrize(
    "text",
    [
        "",
        " \n",
        chr(0x200B),
        chr(0x3164),
        "a" + chr(0xD800),
        "a" + chr(0),
        "a" + chr(0x1F),
        chr(0x85) + "a",
        5,
        None,
        ["a"],
    ],
)
def test_unusable_text_is_refused_and_the_rest_goes_on(conn, config, dig, text) -> None:
    operations = [
        op("1", "comment", "dig:1", text=text),
        op("2", "comment", "article:1", text="感想"),
    ]
    results = reader_apply(conn, config, parse_operations(body(*operations)))["results"]
    assert [row["reason"] for row in results] == ["invalid", None]
    assert notes(conn) == ["感想"]


@pytest.mark.parametrize(
    "operation",
    [
        op("1", "comment", "dig:1"),
        op("1", "comment", "news:1:1", text="a"),
        op("1", "comment", "news:1:1", text="a", event="e"),
        op("1", "comment", "dig:1:1", text="a"),
        op("1", "comment", "investigation:1", text="a"),
        op("1", "comment", "dig:1", text="a", more=1),
        op("1", "useful", "article:1", text="a"),
        op("1", "keep", "dig:1"),
    ],
)
def test_wrong_shapes(conn, config, dig, operation) -> None:
    results = reader_apply(conn, config, parse_operations(body(operation)))["results"]
    assert results[0]["reason"] == "invalid"


def test_unknown_dig_is_refused(conn, config, dig) -> None:
    assert say(conn, config, "質問", target="dig:2") == ("refused", "gone")


def test_the_same_operation_is_written_once(conn, config, dig) -> None:
    operation = op("1", "comment", "dig:1", text="質問")
    operations = parse_operations(body(operation, operation))
    for _ in range(2):
        results = reader_apply(conn, config, operations)["results"]
        assert [row["status"] for row in results] == ["accepted"] * 2
    assert notes(conn) == ["質問"]
    assert conn.execute("SELECT count(*) FROM dig_questions").fetchone()[0] == 1


def test_every_step_changes_the_rev(conn: sqlite3.Connection, config, dig) -> None:
    def rev() -> str:
        return next(e["rev"] for e in reader_list(conn, config)["entries"] if e["id"] == "dig:1")

    seen = [rev()]
    for step in (
        lambda: say(conn, config, "質問"),
        lambda: work(conn, config, answers.Engine(fail_on={1, 2})),
        lambda: say(conn, config, "質問"),
        lambda: work(conn, config),
    ):
        step()
        seen.append(rev())
    assert len(set(seen)) == 5
