"""🔖 の追い掛け(深掘りした?)に付けるボタン(GH#720。設計 04 §3〜4)。"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import item_translation_ledger
from app.config import Config, DigConfig
from app.db import apply_migrations, connect
from app.delivery.poller import poll_once
from app.delivery.surveys import followup_keyboard, pending_dig_items, send_evening_survey
from app.delivery.telegram import DeliveryError, deliver_digest
from app.jst import JST
from tests.test_delivery import add_digest, add_item
from tests.test_poller import (
    CHAT_ID,
    NOW_UNSENT,
    FakeApi,
    FakeWorker,
    make_callback_update,
    make_config,
)

logger = logging.getLogger("test-followup-buttons")

NOW = datetime(2026, 12, 22, 21, 30, tzinfo=JST)
MESSAGE_ID = 55
ENGLISH = "The company said that sales rose in the quarter. " * 10
JAPANESE = "この会社の売上は、四半期で大きく伸びた。" * 20
X_URL = "https://x.com/i/web/status/9"


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")  # id=2
    yield conn
    conn.close()


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return make_config(tmp_path)


def add_marked_item(
    conn, url: str = "https://a.example/1", *, body: str | None = ENGLISH, queue: str | None = None
) -> int:
    """前の日に 🔖 を押した記事。queue は深掘りのキューの状態(None = キューに無い)。"""
    item = add_item(conn, url)
    pressed = (NOW - timedelta(days=1)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date, created_at) "
        "VALUES ('reaction', ?, 'dig', '2026-12-21', ?)",
        (item, pressed),
    )
    if body is not None:
        conn.execute(
            "INSERT INTO documents (item_id, extracted_text, extraction_status, expires_at) "
            "VALUES (?, ?, 'ok', '2099-01-01T00:00:00Z')",
            (item, body),
        )
    if queue is not None:
        conn.execute(
            "INSERT INTO dig_queue (item_id, status, source) VALUES (?, ?, 'bookmark')",
            (item, queue),
        )
    return item


def send_followups(conn, config: Config) -> list[dict]:
    """夜の送信をして、追い掛けの盤面を送った順に返す。"""
    api = FakeApi()
    send_evening_survey(conn, config, api, logger, NOW)
    return [
        markup
        for (_, text), markup in zip(api.sent, api.markups, strict=True)
        if "深掘りした?" in text
    ]


def press(
    item: int,
    code: str,
    *,
    update_id: int = 1,
    callback_id: str = "cb1",
    message_id: object = MESSAGE_ID,
    chat_id: object = CHAT_ID,
    markup: dict | None = None,
) -> dict:
    """追い掛けのボタンの callback。Telegram は押されたメッセージの盤面も渡す。"""
    update = make_callback_update(item, update_id=update_id, data=f"f:{item}:{code}")
    update["callback_query"]["id"] = callback_id
    update["callback_query"]["message"] = {
        "message_id": message_id,
        "chat": {"id": chat_id},
        "reply_markup": markup
        or followup_keyboard(item, with_now=True, with_translation=True, with_detail=True),
    }
    return update


def poll(conn, config: Config, *updates: dict) -> tuple[FakeApi, FakeWorker, FakeWorker]:
    api, now_worker, translate_worker = FakeApi([list(updates)]), FakeWorker(), FakeWorker()
    poll_once(
        conn,
        config,
        api,
        logger,
        now_fn=lambda: NOW,
        dig_now_worker=now_worker,
        translate_worker=translate_worker,
    )
    assert conn.execute("SELECT count(*) FROM failed_updates").fetchone()[0] == 0
    return api, now_worker, translate_worker


def followup_answers(conn) -> list[str]:
    rows = conn.execute("SELECT value FROM signals WHERE kind = 'followup_dig' ORDER BY id")
    return [row["value"] for row in rows]


def translation_rows(conn) -> list[tuple]:
    rows = conn.execute(
        "SELECT item_id, reply_to_message_id, status FROM item_translations ORDER BY id"
    )
    return [tuple(row) for row in rows]


# --- 盤面 ---


KEEP_BUTTON = {"text": "⭐ 保存版", "callback_data": "f:7:k"}


def test_keyboard_without_extra_buttons_has_answers_and_keep() -> None:
    assert followup_keyboard(7, selected="n") == {
        "inline_keyboard": [
            [
                {"text": "はい", "callback_data": "f:7:y"},
                {"text": "いいえ ✓", "callback_data": "f:7:n"},
            ],
            [KEEP_BUTTON],
        ]
    }


NOW_BUTTON = {"text": "⚡ 今すぐ深掘り ✓", "callback_data": "f:7:w"}
TRANSLATION_BUTTON = {"text": "🇯🇵 和訳", "callback_data": "f:7:j"}
DETAIL_BUTTON = {"text": "📖 詳しく", "callback_data": "f:7:m"}


@pytest.mark.parametrize(
    ("with_now", "with_translation", "rows"),
    [
        (True, True, [[NOW_BUTTON, TRANSLATION_BUTTON], [DETAIL_BUTTON, KEEP_BUTTON]]),
        (True, False, [[NOW_BUTTON, DETAIL_BUTTON], [KEEP_BUTTON]]),
        (False, True, [[TRANSLATION_BUTTON, DETAIL_BUTTON], [KEEP_BUTTON]]),
        (False, False, [[DETAIL_BUTTON, KEEP_BUTTON]]),
    ],
)
def test_keyboard_puts_two_buttons_per_row(with_now, with_translation, rows) -> None:
    board = followup_keyboard(
        7,
        with_now=with_now,
        now_marked=True,
        with_translation=with_translation,
        with_detail=True,
    )

    assert board["inline_keyboard"][1:] == rows


# --- 送るときに付けるボタン ---


@pytest.mark.parametrize(
    ("item", "with_now", "with_translation"),
    [
        ({}, True, True),
        ({"queue": "queued"}, True, True),
        ({"body": JAPANESE}, True, False),
        # 本文が無くても、リンク先から取り直せる記事は掘れる。和訳は手元の本文が要る
        ({"body": None}, True, False),
        ({"body": None, "url": X_URL}, False, False),
        ({"body": ENGLISH, "url": X_URL}, True, False),  # X の投稿は和訳しない
        ({"queue": "done"}, False, True),  # 掘り終えた記事は掘り直さない
        ({"queue": "passed"}, False, True),  # 本人がパスにした記事(夜の一覧と同じ)
    ],
)
def test_buttons_are_attached_only_where_they_work(
    conn, config, item, with_now, with_translation
) -> None:
    item_id = add_marked_item(conn, **item)

    assert send_followups(conn, config) == [
        followup_keyboard(
            item_id, with_now=with_now, with_translation=with_translation, with_detail=True
        )
    ]


def test_each_followup_gets_its_own_buttons(conn, config) -> None:
    english = add_marked_item(conn, "https://a.example/1")
    japanese = add_marked_item(conn, "https://a.example/2", body=JAPANESE)

    assert send_followups(conn, config) == [
        followup_keyboard(english, with_now=True, with_translation=True, with_detail=True),
        followup_keyboard(japanese, with_now=True, with_detail=True),
    ]


@pytest.mark.parametrize(
    ("dig", "board"),
    [
        (DigConfig(daily_cap=0), {"with_translation": True}),
        (DigConfig(translation_daily_cap=0), {"with_now": True}),
    ],
)
def test_buttons_are_not_attached_when_turned_off(conn, config, dig, board) -> None:
    item = add_marked_item(conn)

    assert send_followups(conn, replace(config, dig=dig)) == [
        followup_keyboard(item, with_detail=True, **board)
    ]


def test_now_button_is_not_attached_to_item_dug_today(conn, config) -> None:
    item = add_marked_item(conn, queue="queued")  # 今日掘った後に、調べ直しでキューへ戻った
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, dig_date) "
        "VALUES (?, 'note', 'カード', '2026-12-22')",
        (item,),
    )

    assert send_followups(conn, config) == [
        followup_keyboard(item, with_translation=True, with_detail=True)
    ]


def test_now_button_is_sent_marked_when_already_requested(conn, config) -> None:
    item = add_marked_item(conn, queue="queued")
    conn.execute("UPDATE dig_queue SET now_requested_at = '2026-12-22T12:00:00Z'")

    assert send_followups(conn, config) == [
        followup_keyboard(
            item, with_now=True, now_marked=True, with_translation=True, with_detail=True
        )
    ]


def test_followups_are_sent_without_now_and_translation_when_they_cannot_be_decided(
    conn, config, monkeypatch
) -> None:
    # 2 件目の判定だけが失敗しても、どの追い掛けも 1 通ずつ届き、失敗は送った後に投げ直す
    first = add_marked_item(conn, "https://a.example/1")
    second = add_marked_item(conn, "https://a.example/2")
    real = item_translation_ledger.translation_source

    def fail_on_second(conn, config, item_id):
        if item_id == second:
            raise sqlite3.OperationalError("disk I/O error")
        return real(conn, config, item_id)

    monkeypatch.setattr(item_translation_ledger, "translation_source", fail_on_second)
    api = FakeApi()

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        send_evening_survey(conn, config, api, logger, NOW)

    boards = [m for (_, t), m in zip(api.sent, api.markups, strict=True) if "深掘りした?" in t]
    assert boards == [followup_keyboard(item, with_detail=True) for item in (first, second)]


# --- 押したとき ---


def test_now_button_requests_dig_without_answering_the_followup(conn, config) -> None:
    item = add_marked_item(conn)

    api, now_worker, translate_worker = poll(conn, config, press(item, "w"))

    row = conn.execute("SELECT * FROM dig_queue WHERE item_id = ?", (item,)).fetchone()
    assert (row["status"], row["source"], row["now_callback_id"]) == ("queued", "request", "cb1")
    assert row["now_requested_at"] is not None
    assert row["backlog_op_question_id"] is None  # 夜の一覧への操作ではない
    assert api.answered == [("cb1", f"⚡ {item} を今すぐ掘ります。数分でカードが届きます")]
    assert (now_worker.kicks, translate_worker.kicks) == (1, 0)
    board = followup_keyboard(
        item, with_now=True, now_marked=True, with_translation=True, with_detail=True
    )
    assert api.edited == [(CHAT_ID, MESSAGE_ID, board)]
    # 読んだことにはしない。まだ読んでいない記事の一覧に残る
    assert followup_answers(conn) == []
    assert [row["item_id"] for row in pending_dig_items(conn)] == [item]


def test_now_button_on_unsent_dig_starts_dig_now(conn, config) -> None:
    item = add_marked_item(conn, queue="done")
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text) VALUES (?, 'note', 'カード')",
        (item,),
    )

    api, now_worker, _ = poll(conn, config, press(item, "w"))

    assert api.answered == [("cb1", NOW_UNSENT.format(id=item))]
    assert now_worker.kicks == 1
    board = followup_keyboard(
        item, with_now=True, now_marked=True, with_translation=True, with_detail=True
    )
    assert api.edited == [(CHAT_ID, MESSAGE_ID, board)]


def test_now_button_starts_dig_now_even_if_answer_expired(conn, config) -> None:
    # 答えが期限切れで失敗しても、子の起動は試みる(次の見回りまで最大 10 分待たせない。GH#730)
    item = add_marked_item(conn, queue="done")
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text) VALUES (?, 'note', 'カード')",
        (item,),
    )
    now_worker = FakeWorker()

    poll_once(conn, config, ExpiredApi([[press(item, "w")]]), logger, dig_now_worker=now_worker)

    assert now_worker.kicks == 1


def test_translation_button_requests_reply_to_the_followup(conn, config) -> None:
    item = add_marked_item(conn)

    api, now_worker, translate_worker = poll(conn, config, press(item, "j"))

    assert translation_rows(conn) == [(item, MESSAGE_ID, "requested")]
    assert api.answered == [("cb1", "🇯🇵 和訳します。数分で届きます")]
    assert (now_worker.kicks, translate_worker.kicks) == (0, 1)
    board = followup_keyboard(
        item, with_now=True, with_translation=True, translation_marked=True, with_detail=True
    )
    assert api.edited == [(CHAT_ID, MESSAGE_ID, board)]
    assert followup_answers(conn) == []
    assert conn.execute("SELECT count(*) FROM dig_queue").fetchone()[0] == 0


def test_translation_button_redelivery_does_not_request_again(conn, config) -> None:
    # 答えた後、offset を保存する前に止まり、その間に依頼が失敗して閉じた
    item = add_marked_item(conn)
    poll(conn, config, press(item, "j"))
    conn.execute("UPDATE item_translations SET status = 'failed'")

    api, _, translate_worker = poll(conn, config, press(item, "j", update_id=2))

    assert translation_rows(conn) == [(item, MESSAGE_ID, "failed")]
    assert api.answered == [("cb1", "🇯🇵 受け付け済みです")]
    assert translate_worker.kicks == 0


def test_board_keeps_every_mark(conn, config) -> None:
    # どの順に押しても、前に押したボタンの ✓ は残り、ボタンも消えない
    item = add_marked_item(conn)
    codes = ("w", "n", "j", "y")
    presses = [
        press(item, code, update_id=n, callback_id=f"cb{n}") for n, code in enumerate(codes, 1)
    ]

    api, _, _ = poll(conn, config, *presses)

    shown = {"with_now": True, "with_translation": True, "with_detail": True, "now_marked": True}
    assert [markup for _, _, markup in api.edited] == [
        followup_keyboard(item, **shown),
        followup_keyboard(item, selected="n", **shown),
        followup_keyboard(item, selected="n", translation_marked=True, **shown),
        followup_keyboard(item, selected="y", translation_marked=True, **shown),
    ]
    assert followup_answers(conn) == ["no", "yes"]


def test_answer_does_not_add_buttons_to_older_followup(conn, config) -> None:
    item = add_marked_item(conn)

    api, _, _ = poll(conn, config, press(item, "y", markup=followup_keyboard(item)))

    assert api.edited == [(CHAT_ID, MESSAGE_ID, followup_keyboard(item, selected="y"))]


@pytest.mark.parametrize("code", ["w", "j", "m"])
@pytest.mark.parametrize(
    "change",
    [
        {"chat_id": CHAT_ID + 1},
        {"message_id": "55"},
        {"message_id": 0},
        {"message_id": -55},
        {"markup": followup_keyboard(1)},  # 押したボタンの無い盤面(前の追い掛け)
        {  # 別の記事
            "markup": followup_keyboard(999, with_now=True, with_translation=True, with_detail=True)
        },
        {"markup": {"inline_keyboard": "壊れた値"}},
    ],
)
def test_buttons_are_rejected_unless_shown_on_the_pressed_message(
    conn, config, code, change
) -> None:
    item = add_marked_item(conn)

    api, now_worker, translate_worker = poll(conn, config, press(item, code, **change))

    assert api.answered == [("cb1", "⚠️ この記事には対応できません")]
    assert (api.edited, api.sent) == ([], [])
    assert (now_worker.kicks, translate_worker.kicks) == (0, 0)
    assert conn.execute("SELECT count(*) FROM dig_queue").fetchone()[0] == 0
    assert translation_rows(conn) == []


def test_press_after_the_body_is_purged_tells_the_reason(conn, config) -> None:
    item = add_marked_item(conn, X_URL)
    article = add_marked_item(conn, "https://a.example/2")
    conn.execute("DELETE FROM documents")

    api, now_worker, translate_worker = poll(
        conn,
        config,
        press(item, "w"),
        press(article, "j", update_id=2, callback_id="cb2"),
    )

    assert api.answered == [
        ("cb1", f"⚠️ {item} は本文が無いため掘れません"),
        ("cb2", "⚠️ この記事は和訳できません(本文の保存の期間が過ぎました)"),
    ]
    assert (now_worker.kicks, translate_worker.kicks) == (0, 0)


@pytest.mark.parametrize(
    ("code", "dig", "answer"),
    [
        ("w", DigConfig(daily_cap=0), "深掘りをしない設定です"),
        ("j", DigConfig(translation_daily_cap=0), "和訳をしない設定です"),
    ],
)
def test_press_after_turned_off_is_refused(conn, config, code, dig, answer) -> None:
    item = add_marked_item(conn)

    api, now_worker, translate_worker = poll(conn, replace(config, dig=dig), press(item, code))

    assert api.answered == [("cb1", answer)]
    assert (api.edited, now_worker.kicks, translate_worker.kicks) == ([], 0, 0)


# --- 📖 詳しく ---


class ExpiredApi(FakeApi):
    """answer がどれも期限切れになる Telegram。"""

    def answer_callback_query(self, callback_query_id, *, text=None):
        raise DeliveryError("query is too old")


def failed_updates(conn) -> int:
    return conn.execute("SELECT count(*) FROM failed_updates").fetchone()[0]


@pytest.mark.parametrize("position", [1, 10])
@pytest.mark.parametrize("summary", ["要約テキスト。", "長い要約。" * 300])
def test_detail_button_replies_with_the_digest_text(conn, config, position, summary) -> None:
    # 長い要約は、番号の桁が違っても朝と同じ所で切れる。記事が載った後に digest を作り直して選外に
    # なっても変わらない
    others = [add_item(conn, f"https://o.example/{n}") for n in range(position - 1)]
    item = add_marked_item(conn)
    conn.execute("UPDATE analyses SET summary = ? WHERE item_id = ?", (summary, item))
    digest = FakeApi()
    digest_id = add_digest(conn, [*others, item])
    deliver_digest(conn, config, digest, digest_id, logger, sleep=lambda _: None)
    card = next(text for _, text in digest.sent if text.startswith(f"{position}. <b>"))
    assert ("…" in card) == (len(summary) > 1000)
    conn.execute("UPDATE digests SET item_ids = '[]' WHERE id = ?", (digest_id,))

    api, now_worker, translate_worker = poll(conn, config, press(item, "m"))

    assert api.sent == [(CHAT_ID, card.removeprefix(f"{position}. "))]
    assert api.replies_to == [MESSAGE_ID]
    assert summary[:7] in api.sent[0][1] and "💡 示唆テキスト。" in api.sent[0][1]
    assert api.answered == [("cb1", "📖 返信で送りました")]
    assert (api.edited, now_worker.kicks, translate_worker.kicks) == ([], 0, 0)
    assert followup_answers(conn) == []


def test_detail_button_sends_again_only_for_another_press(conn, config) -> None:
    item = add_marked_item(conn)

    api, _, _ = poll(
        conn,
        config,
        press(item, "m"),
        press(item, "m", update_id=2),  # 同じ callback の再配達
        press(item, "m", update_id=3, callback_id="cb3"),  # 押し直し
    )

    assert len(api.sent) == 2
    assert api.answered == [
        ("cb1", "📖 返信で送りました"),
        ("cb1", "📖 返信で送ってあります"),
        ("cb3", "📖 返信で送りました"),
    ]


def test_detail_send_failure_is_answered_and_can_be_pressed_again(conn, config) -> None:
    item = add_marked_item(conn)
    failing = FakeApi([[press(item, "m")]])
    failing.fail_after = 0
    poll_once(conn, config, failing, logger)
    assert failing.answered == [
        ("cb1", "⚠️ 送信を確認できませんでした。届いていなければ、もう一度押してください")
    ]

    # 送れたと分からなかった callback は記録しない。再配達でも送る
    api, _, _ = poll(conn, config, press(item, "m", update_id=2))

    assert len(api.sent) == 1
    assert api.answered == [("cb1", "📖 返信で送りました")]


@pytest.mark.parametrize("fail_after", [None, 0])
def test_detail_answer_failure_is_not_a_failed_update(conn, config, fail_after) -> None:
    # 送れたとき・送れなかったとき・再配達のどれでも、answer の失敗を処理の失敗にしない
    item = add_marked_item(conn)
    api = ExpiredApi([[press(item, "m"), press(item, "m", update_id=2)]])
    if fail_after is not None:
        api.fail_after = fail_after

    poll_once(conn, config, api, logger)

    assert len(api.sent) == (1 if fail_after is None else 0)
    assert failed_updates(conn) == 0


def test_detail_redelivery_is_answered_as_sent_without_reading_the_text(conn, config) -> None:
    item = add_marked_item(conn)
    poll(conn, config, press(item, "m"))
    conn.execute("DROP TABLE analyses")

    api, _, _ = poll(conn, config, press(item, "m", update_id=2))

    assert (api.sent, api.answered) == ([], [("cb1", "📖 返信で送ってあります")])


@pytest.mark.parametrize(
    ("setup", "answer"),
    [
        ("DELETE FROM analyses", "⚠️ この記事の要約が見つかりません"),
        ("DROP TABLE processed_callbacks", "⚠️ 読み込みに失敗、もう一度押してください"),
    ],
)
def test_detail_without_readable_text_is_answered(conn, config, setup, answer) -> None:
    item = add_marked_item(conn)
    conn.execute(setup)

    api, _, _ = poll(conn, config, press(item, "m"))

    assert (api.sent, api.answered) == ([], [("cb1", answer)])


def test_detail_is_answered_as_sent_when_the_mark_cannot_be_written(conn, config) -> None:
    item = add_marked_item(conn)
    conn.execute(
        "CREATE TRIGGER broken BEFORE INSERT ON processed_callbacks "
        "BEGIN SELECT RAISE(ABORT, 'disk'); END"
    )

    api, _, _ = poll(conn, config, press(item, "m"))

    assert len(api.sent) == 1
    assert api.answered == [("cb1", "📖 返信で送りました")]
