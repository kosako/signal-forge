"""1 つの記事を扱うメッセージに付ける「⭐ 保存版」(GH#757。設計 04 §3・06 §11)。"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from app.config import Config, DigConfig
from app.db import apply_migrations, connect
from app.delivery import poller_dig_cards, surveys
from app.delivery.poller import poll_once
from app.delivery.surveys import followup_keyboard, send_evening_survey
from app.delivery.telegram import (
    DeliveryError,
    dig_card_keyboard,
    keep_keyboard,
    reaction_keyboard,
)
from tests.test_followup_buttons import (
    ENGLISH,
    MESSAGE_ID,
    NOW,
    X_URL,
    ExpiredApi,
    add_marked_item,
    followup_answers,
    send_followups,
)
from tests.test_followup_buttons import press as followup_press
from tests.test_poller import (
    CHAT_ID,
    FakeApi,
    FakeWorker,
    add_dig_card,
    add_digest_item_messages,
    add_translated_card,
    answer_config,
    dig_button,
    make_callback_update,
    reaction_press,
)

logger = logging.getLogger("test-item-keep")

KEPT = "⭐ 保存版にしました。良かった点は、このメッセージへのリプライで残せます"
REJECTED = "⚠️ この記事には対応できません"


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
    return answer_config(tmp_path)


def digest_press(item: int, code: str, *, update_id: int = 1, markup: dict | None = None) -> dict:
    update = make_callback_update(item, update_id=update_id, data=f"g:{item}:{code}")
    update["callback_query"]["message"]["reply_markup"] = markup or reaction_keyboard(item)
    return update


def card_press(dig_id: int, code: str, markup: dict, *, update_id: int = 1) -> dict:
    """深掘りカードのボタン(押されたメッセージの盤面つき)。"""
    update = dig_button(dig_id, code, update_id=update_id)
    update["callback_query"]["message"]["reply_markup"] = markup
    return update


def poll(conn, config: Config, *updates: dict, api: FakeApi | None = None) -> FakeApi:
    api = api or FakeApi()
    api._batches = [list(updates)]
    poll_once(conn, config, api, logger, now_fn=lambda: NOW, dig_now_worker=FakeWorker())
    assert conn.execute("SELECT count(*) FROM failed_updates").fetchone()[0] == 0
    return api


def kept(conn) -> list[int]:
    return [row["item_id"] for row in conn.execute("SELECT item_id FROM item_keeps ORDER BY 1")]


def add_dig_card_for(conn, item: int, *, message_id: int = 700) -> int:
    dig_id = conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, message_id) "
        "VALUES (?, 'note', 'カード', ?)",
        (item, message_id),
    ).lastrowid
    conn.commit()
    return dig_id


# --- 付ける・外す ---


def test_keep_and_undo_from_digest_item(conn, config) -> None:
    [item] = add_digest_item_messages(conn)
    api = poll(conn, config, digest_press(item, "k"))

    assert kept(conn) == [item]
    assert api.answered == [("cb1", KEPT)]
    assert api.edited == [(CHAT_ID, 55, reaction_keyboard(item, kept=True))]

    api = poll(conn, config, digest_press(item, "o", update_id=2))

    assert kept(conn) == []
    assert api.answered == [("cb2", "保存版から外しました")]
    assert api.edited == [(CHAT_ID, 55, reaction_keyboard(item))]
    # 反応・読んだの台帳(KPI・今の重点・週の仮説の問いの材料)には書かない
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 0


@pytest.mark.parametrize("answer_daily_cap", [20, 0])
def test_keep_and_undo_from_dig_card(conn, tmp_path, answer_daily_cap) -> None:
    config = answer_config(tmp_path, cap=answer_daily_cap)
    _item, dig_id = add_dig_card(conn)
    api = poll(conn, config, dig_button(dig_id, "k"), dig_button(dig_id, "o", update_id=2))

    def board(*, kept: bool) -> dict:
        with_requests = answer_daily_cap > 0
        return dig_card_keyboard(
            dig_id, "https://a/dig/700", with_requests=with_requests, kept=kept
        )

    assert api.answered == [("cb1", KEPT), ("cb2", "保存版から外しました")]
    assert api.edited == [(CHAT_ID, 700, board(kept=True)), (CHAT_ID, 700, board(kept=False))]
    assert kept(conn) == []


def test_keep_from_dig_card_records_the_item_not_the_card(conn, config) -> None:
    add_digest_item_messages(conn)  # 記事の id と深掘りの id をずらす
    item, dig_id = add_dig_card(conn)
    assert item != dig_id

    poll(conn, config, dig_button(dig_id, "k"))

    assert kept(conn) == [item]


def test_keep_and_undo_from_followup(conn, config) -> None:
    item = add_marked_item(conn)
    [sent] = send_followups(conn, config)
    api = poll(conn, config, followup_press(item, "k", markup=sent))

    assert kept(conn) == [item]
    assert api.answered == [("cb1", KEPT)]
    board = followup_keyboard(
        item, with_now=True, with_translation=True, with_detail=True, kept=True
    )
    assert api.edited == [(CHAT_ID, MESSAGE_ID, board)]

    api = poll(
        conn, config, followup_press(item, "o", update_id=2, callback_id="cb2", markup=board)
    )

    assert kept(conn) == []
    assert api.edited == [(CHAT_ID, MESSAGE_ID, sent)]
    assert [row["kind"] for row in conn.execute("SELECT kind FROM signals")] == ["reaction"]


def test_messages_of_the_same_item_share_one_record(conn, config) -> None:
    # 朝の記事で付けた ⭐ を、深掘りカードから外せる
    [item] = add_digest_item_messages(conn)
    dig_id = add_dig_card_for(conn, item)

    api = poll(
        conn,
        config,
        digest_press(item, "k"),
        dig_button(dig_id, "k", update_id=2),  # カードの盤面はまだ ⭐ の無い表示
        dig_button(dig_id, "o", update_id=3),
    )

    assert [text for _, text in api.answered] == [
        KEPT,
        "⭐ 保存版にしてあります",
        "保存版から外しました",
    ]
    assert kept(conn) == []


# --- ほかのボタンとの組み合わせ ---


def test_other_buttons_keep_the_star(conn, config) -> None:
    [item] = add_digest_item_messages(conn)
    board = reaction_keyboard(item, with_now=True)
    api = poll(
        conn,
        config,
        digest_press(item, "k", markup=board),
        reaction_press(item, "up", update_id=2, markup=board),
        digest_press(item, "n", update_id=3, markup=board),
    )

    [queued] = conn.execute("SELECT item_id, now_callback_id FROM dig_queue").fetchall()
    assert tuple(queued) == (item, "cb3")
    assert [markup for _, _, markup in api.edited] == [
        reaction_keyboard(item, with_now=True, kept=True),
        reaction_keyboard(item, selected="up", with_now=True, kept=True),
        reaction_keyboard(item, selected="up", with_now=True, now_marked=True, kept=True),
    ]

    dig_id = add_dig_card_for(conn, item)
    api = poll(
        conn, config, dig_button(dig_id, "r", update_id=4), dig_button(dig_id, "x", update_id=5)
    )

    def card(**state: bool) -> dict:
        return dig_card_keyboard(
            dig_id, "https://a/now/55", with_requests=True, read=True, kept=True, **state
        )

    assert [markup for _, _, markup in api.edited] == [card(), card(dismissed=True)]
    assert kept(conn) == [item]


def test_star_keeps_the_other_marks(conn, config) -> None:
    [item] = add_digest_item_messages(conn)
    dig_id = add_dig_card_for(conn, item)
    api = poll(
        conn,
        config,
        reaction_press(item, "dig", update_id=1, markup=reaction_keyboard(item)),
        digest_press(item, "k", update_id=2),
        dig_button(dig_id, "r", update_id=3),
        dig_button(dig_id, "x", update_id=4),
        dig_button(dig_id, "o", update_id=5),
    )

    assert api.edited[1][2] == reaction_keyboard(item, selected="dig", kept=True)
    assert api.edited[4][2] == dig_card_keyboard(
        dig_id, "https://a/now/55", with_requests=True, read=True, dismissed=True
    )
    values = conn.execute("SELECT kind, value FROM signals ORDER BY id").fetchall()
    assert [tuple(row) for row in values] == [("reaction", "dig"), ("followup_dig", "yes")]
    assert conn.execute("SELECT count(*) FROM dig_dismissals").fetchone()[0] == 1


def test_followup_answer_keeps_the_star(conn, config) -> None:
    item = add_marked_item(conn)
    board = followup_keyboard(item, with_detail=True)
    api = poll(
        conn,
        config,
        followup_press(item, "k", markup=board),
        followup_press(item, "y", update_id=2, callback_id="cb2", markup=board),
    )

    assert api.edited[-1][2] == followup_keyboard(item, selected="y", with_detail=True, kept=True)


def test_message_sent_before_the_button_gets_it_when_another_is_pressed(conn, config) -> None:
    [item] = add_digest_item_messages(conn)
    old = {"inline_keyboard": reaction_keyboard(item)["inline_keyboard"][:1]}
    api = poll(conn, config, reaction_press(item, "up", update_id=1, markup=old))

    assert api.edited == [(CHAT_ID, 55, reaction_keyboard(item, selected="up"))]
    assert {"text": "⭐ 保存版", "callback_data": f"g:{item}:k"} in api.edited[0][2][
        "inline_keyboard"
    ][1]


def test_followup_is_sent_with_the_current_star(conn, config) -> None:
    item = add_marked_item(conn)
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (item,))

    [board] = send_followups(conn, config)

    assert board["inline_keyboard"][-1][-1] == {
        "text": "⭐ 保存版 ✓",
        "callback_data": f"f:{item}:o",
    }


@pytest.mark.parametrize("unread", ["now_and_translation", "keep"])
def test_followup_marks_are_decided_independently(conn, config, monkeypatch, unread) -> None:
    # 片方を読めない夜も、もう片方は記録どおりに付けて、どの追い掛けも送る
    plain = add_marked_item(conn, "https://a.example/1")
    starred = add_marked_item(conn, "https://a.example/2")
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (starred,))

    def fail(*_args):
        raise sqlite3.OperationalError("disk I/O error")

    target = {"now_and_translation": "translatable_items", "keep": "kept_items"}[unread]
    monkeypatch.setattr(surveys, target, fail)
    api = FakeApi()

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        send_evening_survey(conn, config, api, logger, NOW)

    boards = [m for (_, t), m in zip(api.sent, api.markups, strict=True) if "深掘りした?" in t]
    assert boards == (
        [
            followup_keyboard(plain, with_detail=True),
            followup_keyboard(starred, with_detail=True, kept=True),
        ]
        if unread == "now_and_translation"
        else [
            followup_keyboard(item, with_now=True, with_translation=True, with_detail=True)
            for item in (plain, starred)
        ]
    )


# --- 和訳・詳しく・返事(GH#847)---


def reply_board(item: int, *, kept: bool = False) -> dict:
    text, code = ("⭐ 保存版 ✓", "o") if kept else ("⭐ 保存版", "k")
    return {"inline_keyboard": [[{"text": text, "callback_data": f"a:{item}:{code}"}]]}


def reply_press(item: int, code: str, *, update_id: int = 1, markup: dict | None = None) -> dict:
    update = make_callback_update(item, update_id=update_id, data=f"a:{item}:{code}")
    update["callback_query"]["message"]["reply_markup"] = markup or reply_board(item)
    return update


def test_keep_and_undo_from_a_reply(conn, config) -> None:
    # 送った通の台帳(reply_targets)に行が無くても、盤面のボタンで受け付ける
    [item] = add_digest_item_messages(conn)
    dig_id = add_dig_card_for(conn, item)
    assert keep_keyboard(conn, item) == reply_board(item)
    api = poll(conn, config, reply_press(item, "k"))

    assert kept(conn) == [item]
    assert api.answered == [("cb1", KEPT)]
    assert api.edited == [(CHAT_ID, 55, reply_board(item, kept=True))]

    board = keep_keyboard(conn, item)
    assert board == reply_board(item, kept=True)
    api = poll(
        conn,
        config,
        # 続けて押すと、2 回目が届いたときに盤面はもう ✓ の付いた形に替わっていることがある
        reply_press(item, "k", update_id=2, markup=board),
        reply_press(item, "o", update_id=3, markup=board),
        dig_button(dig_id, "o", update_id=4),  # 記録は、ほかのメッセージと同じ 1 つ
    )

    assert kept(conn) == []
    assert [text for _, text in api.answered] == [
        "⭐ 保存版にしてあります",
        "保存版から外しました",
        "保存版にはしていません",
    ]
    assert [markup for _, _, markup in api.edited][:2] == [board, reply_board(item)]


@pytest.mark.parametrize("now_kept", [False, True])
def test_only_the_last_part_of_a_translated_card_has_the_star(conn, config, now_kept) -> None:
    add_digest_item_messages(conn)  # 記事の id と深掘りの id をずらす
    item, dig_id = add_translated_card(conn, "\n\n".join("あ" * 3000 for _ in range(3)))
    if now_kept:
        conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (item,))

    api = poll(conn, config, dig_button(dig_id, "j"))

    assert api.markups == [None, None, reply_board(item, kept=now_kept)]


def test_star_of_a_translated_card_is_read_just_before_the_last_part(
    conn, config, tmp_path
) -> None:
    # 1 通目を送った後に、外のアプリ(別の接続)が保存版にした
    class KeptMeanwhile(FakeApi):
        def send_message(self, chat_id, text, **options) -> int:
            other = connect(tmp_path / "intel.db")
            other.execute("INSERT OR IGNORE INTO item_keeps (item_id) VALUES (?)", (item,))
            other.close()
            return super().send_message(chat_id, text, **options)

    item, dig_id = add_translated_card(conn, "\n\n".join("あ" * 3000 for _ in range(2)))
    api = poll(conn, config, dig_button(dig_id, "j"), api=KeptMeanwhile())

    assert api.markups == [None, reply_board(item, kept=True)]


def test_translated_card_is_sent_once_even_if_the_star_cannot_be_read(
    conn, config, monkeypatch
) -> None:
    def fail(*_args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(poller_dig_cards, "keep_keyboard", fail)
    _item, dig_id = add_translated_card(conn, "\n\n".join("あ" * 3000 for _ in range(2)))
    api = poll(conn, config, dig_button(dig_id, "j"), dig_button(dig_id, "j", update_id=2))

    assert ["和訳 1/2" in text or "和訳 2/2" in text for _, text in api.sent] == [True, True]
    assert api.markups == [None, None]


def test_unfinished_translation_of_a_card_has_no_star(conn, config) -> None:
    class FailsOnce(FakeApi):
        def send_message(self, chat_id, text, **options) -> int:
            self.fail_after = 1 if len(self.sent) == 1 and "和訳 2/" in text else None
            return super().send_message(chat_id, text, **options)

    _item, dig_id = add_translated_card(conn, "\n\n".join("あ" * 3000 for _ in range(2)))
    api = poll(conn, config, dig_button(dig_id, "j"), api=FailsOnce())

    assert ["送りきれませんでした" in text for _, text in api.sent] == [False, True]
    assert api.markups == [None, None]


@pytest.mark.parametrize("now_kept", [False, True])
def test_followup_detail_has_the_star(conn, config, now_kept) -> None:
    item = add_marked_item(conn)
    if now_kept:
        conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (item,))
    board = followup_keyboard(item, with_detail=True, kept=now_kept)

    api = poll(conn, config, followup_press(item, "m", markup=board))

    assert api.markups == [reply_board(item, kept=now_kept)]


# --- 別のメッセージで付け外しした後の表示 ---


def surface(conn, name: str, *, kept: bool) -> tuple[int, dict, list[dict]]:
    """盤面を変えないボタンのあるメッセージの、記事の id・kept の盤面・そのボタンの callback。"""
    if name == "f":
        item = add_marked_item(conn)
        board = followup_keyboard(item, with_detail=True, kept=kept)
        return item, board, [followup_press(item, "m", markup=board)]
    item, dig_id = add_dig_card(conn)
    conn.execute("UPDATE dig_results SET translation_ja = '訳した文。'")
    board = dig_card_keyboard(
        dig_id, "https://a/dig/700", with_requests=True, translation=True, kept=kept
    )
    presses = [card_press(dig_id, c, board, update_id=n) for n, c in enumerate("mj", start=1)]
    return item, board, presses


@pytest.mark.parametrize("name", ["d", "f"])
@pytest.mark.parametrize("now_kept", [True, False])
def test_buttons_without_a_mark_update_a_stale_star(conn, config, name, now_kept) -> None:
    # 盤面を作った後に別のメッセージで付け外しした。詳しく・和訳を押すと ⭐ が今の状態になる
    item, stale, presses = surface(conn, name, kept=not now_kept)
    if now_kept:
        conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (item,))

    api = poll(conn, config, *presses)

    fresh = json.loads(json.dumps(stale))
    [star] = [b for row in fresh["inline_keyboard"] for b in row if "⭐" in b["text"]]
    star["text"] = "⭐ 保存版 ✓" if now_kept else "⭐ 保存版"
    star["callback_data"] = star["callback_data"][:-1] + ("o" if now_kept else "k")
    assert fresh != stale
    assert [markup for _, _, markup in api.edited] == [fresh] * len(presses)
    assert kept(conn) == ([item] if now_kept else [])


@pytest.mark.parametrize("name", ["d", "f"])
def test_buttons_without_a_mark_leave_a_current_board(conn, config, name) -> None:
    _item, _board, presses = surface(conn, name, kept=False)
    assert poll(conn, config, *presses).edited == []


def test_card_sent_before_the_star_keeps_its_old_buttons(conn, config) -> None:
    # 作り直すと消える 💬 話す と 👎 不要 を、⭐ のために消さない
    item, dig_id = add_dig_card(conn)
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (item,))
    old = {
        "inline_keyboard": [
            [{"text": label, "callback_data": f"d:{dig_id}:{code}"}]
            for label, code in (("📖 詳しく", "m"), ("💬 話す", "t"), ("👎 不要", "x"))
        ]
    }

    api = poll(
        conn,
        config,
        card_press(dig_id, "m", old),
        card_press(dig_id, "t", old, update_id=2),
    )

    assert api.edited == []


def test_star_refresh_failure_is_not_a_failed_update(conn, config) -> None:
    class NoEditApi(FakeApi):
        def edit_message_reply_markup(self, chat_id, message_id, reply_markup):
            raise DeliveryError("message can't be edited")

    _item, _stale, presses = surface(conn, "f", kept=True)
    api = poll(conn, config, *presses, api=NoEditApi())  # poll が failed_updates の 0 件を見る

    assert len(api.sent) == 1
    assert kept(conn) == []


# --- どのボタンにも共通の決まり(送った後に条件が変わったメッセージで確かめる) ---

BUTTONS = [
    *(("g", code) for code in ("up", "dig", "knw", "no", "n", "j", "k")),
    *(("d", code) for code in "mjrk"),
    *(("f", code) for code in "ynwjmk"),
]
LATER = {
    "そのまま": (DigConfig(), None),
    "本文が消えた": (DigConfig(), "DELETE FROM documents"),
    "分析が消えた": (DigConfig(), "DELETE FROM analyses"),
    "台帳を読めない": (DigConfig(), "DROP TABLE processed_callbacks"),
    "和訳の文が消えた": (DigConfig(), "UPDATE dig_results SET translation_ja = NULL"),
    "返事をしない": (DigConfig(answer_daily_cap=0), None),
    "深掘りをしない": (DigConfig(daily_cap=0), None),
    "和訳をしない": (DigConfig(translation_daily_cap=0), None),
}


def press_after(conn, name: str, code: str, later: str | None) -> tuple[dict, dict]:
    """全部のボタンが付いた盤面と、別のメッセージで保存版にして条件が変わった後に押す callback。"""
    if name == "d":
        item, dig_id = add_dig_card(conn)
        conn.execute("UPDATE dig_results SET translation_ja = '訳した文。'")
        board = dig_card_keyboard(dig_id, "https://a/dig/700", with_requests=True, translation=True)
        press = card_press(dig_id, code, board)
    elif name == "f":
        # X の投稿は、本文が残っていても和訳を断る。和訳は Web の記事で押す
        item = add_marked_item(conn) if code == "j" else add_marked_item(conn, X_URL)
        board = followup_keyboard(item, with_now=True, with_translation=True, with_detail=True)
        press = followup_press(item, code, markup=board)
    else:
        [item] = add_digest_item_messages(conn, body=ENGLISH)
        board = reaction_keyboard(item, with_now=True, with_translation=True)
        press = (
            digest_press(item, code, markup=board)
            if len(code) == 1
            else reaction_press(item, code, update_id=1, markup=board)
        )
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (item,))
    if later:
        conn.execute(later)
    return board, press


def buttons(board: dict) -> set[str]:
    """盤面にあるボタンの種類。押すと入れ替わるボタン(する・外す、読んだ・取り消す)は同じ種類。"""
    return {
        button["callback_data"].removesuffix(":o").removesuffix(":k")
        if button["callback_data"].endswith((":o", ":k"))
        else button["callback_data"].replace(":u", ":r")
        for row in board["inline_keyboard"]
        for button in row
        if "callback_data" in button
    }


@pytest.mark.parametrize("later", LATER)
@pytest.mark.parametrize(("name", "code"), BUTTONS)
def test_no_press_removes_a_button_from_the_message(conn, config, name, code, later) -> None:
    dig, change = LATER[later]
    board, press = press_after(conn, name, code, change)

    api = poll(conn, replace(config, dig=dig), press)

    for _, _, edited in api.edited:
        assert buttons(edited) >= buttons(board)


def records(conn) -> list[list[tuple]]:
    """押された操作の記録(poller の受信位置と失敗の台帳は除く)。"""
    names = [
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY 1")
        if row["name"] not in ("failed_updates", "telegram_state", "sqlite_sequence")
    ]
    return [[tuple(row) for row in conn.execute(f"SELECT * FROM {name}")] for name in names]


@pytest.mark.parametrize("later", LATER)
@pytest.mark.parametrize(("name", "code"), BUTTONS)
def test_press_with_an_expired_answer_is_recorded_or_reported(
    conn, config, name, code, later
) -> None:
    # 応答が届かないときは、操作が記録されるか返信が届くか、処理できなかった操作に数えるかのどれか。
    # どれでもないと、押したことが消えても気付けない
    dig, change = LATER[later]
    _board, press = press_after(conn, name, code, change)
    before = records(conn)
    api = ExpiredApi([[press]])

    poll_once(conn, replace(config, dig=dig), api, logger, now_fn=lambda: NOW)

    done = records(conn) != before or bool(api.sent)
    failed = conn.execute("SELECT count(*) FROM failed_updates").fetchone()[0]
    assert failed == (0 if done else 1)
    if failed:
        assert api.edited == []


# --- 再配達・二重押し・古い盤面 ---


@pytest.mark.parametrize(
    ("name", "code"),
    [
        *(("g", code) for code in ("up", "n", "j", "k")),
        *(("d", code) for code in "srxmjk"),
        *(("f", code) for code in "ynwjmk"),
    ],
)
def test_star_is_updated_even_if_the_answer_expired(conn, config, name, code) -> None:
    # 朝に別のメッセージで保存版にした記事。応答の期限が切れても、初回と再配達のどちらでも
    # 盤面の ⭐ が今の状態になり、処理できなかった操作(poll が 0 件を見る)にも数えない
    if name == "g":
        [item] = add_digest_item_messages(conn, body=ENGLISH)
        board = reaction_keyboard(item, with_now=True, with_translation=True)
        press = (
            reaction_press(item, code, update_id=1, markup=board)
            if code == "up"
            else digest_press(item, code, markup=board)
        )
    elif name == "d":
        item, dig_id = add_dig_card(conn)
        conn.execute("UPDATE dig_results SET translation_ja = '訳した文。'")
        board = dig_card_keyboard(dig_id, "https://a/dig/700", with_requests=True, translation=True)
        # 📝 要約と 👎 不要は、前に送ったカードにだけ残るボタン
        board["inline_keyboard"].append(
            [{"text": "前のボタン", "callback_data": f"d:{dig_id}:{c}"} for c in "sx"]
        )
        press = card_press(dig_id, code, board)
    else:
        item = add_marked_item(conn)
        board = followup_keyboard(item, with_now=True, with_translation=True, with_detail=True)
        press = followup_press(item, code, markup=board)
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (item,))

    api = poll(conn, config, press, {**press, "update_id": 2}, api=ExpiredApi())

    stars = [
        button["text"]
        for _, _, markup in api.edited
        for row in markup["inline_keyboard"]
        for button in row
        if "⭐" in button["text"]
    ]
    assert stars == ["⭐ 保存版 ✓"] * 2
    assert kept(conn) == [item]


@pytest.mark.parametrize(
    ("press_name", "dig", "setup"),
    [
        ("w", DigConfig(), "DELETE FROM documents"),  # 本文が無く掘れない
        ("j", DigConfig(), "DELETE FROM documents"),  # 本文が無く和訳できない
        ("j", DigConfig(translation_daily_cap=1), "today"),  # 今日の和訳の上限
        ("card", DigConfig(), "UPDATE dig_results SET translation_ja = ''"),  # 和訳の文が消えた
    ],
)
def test_expired_refusal_is_a_failed_update(conn, config, press_name, dig, setup) -> None:
    # 断った操作は依頼が残らない。応答も届かないと気付けないので、処理できなかった操作に数える
    item = add_marked_item(conn, X_URL if press_name == "w" else "https://a.example/1")
    board = followup_keyboard(item, with_now=True, with_translation=True, with_detail=True)
    press = followup_press(item, press_name, markup=board)
    if press_name == "card":
        _item, dig_id = add_dig_card(conn)
        press = dig_button(dig_id, "j")
    if setup == "today":
        other = add_marked_item(conn, "https://a.example/2")
        setup = (
            "INSERT INTO item_translations (item_id, reply_to_message_id, status) "
            f"VALUES ({other}, 1, 'requested')"
        )
    conn.execute(setup)
    api = ExpiredApi([[press]])

    poll_once(conn, replace(config, dig=dig), api, logger, now_fn=lambda: NOW)

    assert (api.sent, api.edited) == ([], [])
    assert conn.execute("SELECT count(*) FROM failed_updates").fetchone()[0] == 1


def test_discuss_on_an_old_card_survives_an_expired_answer(conn, config) -> None:
    _item, dig_id = add_dig_card(conn)
    poll(conn, config, dig_button(dig_id, "t"), api=ExpiredApi())
    assert conn.execute("SELECT count(*) FROM dig_discussions").fetchone()[0] == 1


def test_redelivery_after_undo_does_not_keep_again(conn, config) -> None:
    [item] = add_digest_item_messages(conn)
    api = poll(
        conn,
        config,
        digest_press(item, "k", update_id=1),
        digest_press(item, "o", update_id=2),
        digest_press(item, "k", update_id=1),  # 1 回目の再配達
    )

    assert kept(conn) == []
    assert api.answered[-1] == ("cb1", "保存版にはしていません")
    assert api.edited[-1][2] == reaction_keyboard(item)
    kinds = conn.execute("SELECT callback_id, kind FROM processed_callbacks ORDER BY 1").fetchall()
    assert [tuple(row) for row in kinds] == [("cb1", "item_keep"), ("cb2", "item_keep")]


def test_pressing_the_same_button_twice_writes_once(conn, config) -> None:
    [item] = add_digest_item_messages(conn)
    poll(conn, config, digest_press(item, "k"))
    conn.execute("UPDATE item_keeps SET kept_at = '2026-12-01T00:00:00Z'")
    api = poll(conn, config, digest_press(item, "k", update_id=2))

    row = conn.execute("SELECT item_id, kept_at FROM item_keeps").fetchall()
    assert [tuple(r) for r in row] == [(item, "2026-12-01T00:00:00Z")]
    assert api.answered == [("cb2", "⭐ 保存版にしてあります")]

    api = poll(
        conn,
        config,
        digest_press(item, "o", update_id=3),
        digest_press(item, "o", update_id=4),
    )
    assert [text for _, text in api.answered] == ["保存版から外しました", "保存版にはしていません"]


def test_followup_second_press_is_accepted_after_the_board_was_replaced(conn, config) -> None:
    # 続けて押すと、2 回目が届いたときに盤面はもう ✓ の付いた形に替わっていることがある
    item = add_marked_item(conn)
    board = followup_keyboard(item, with_detail=True, kept=True)
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (item,))

    api = poll(conn, config, followup_press(item, "k", markup=board))

    assert api.answered == [("cb1", "⭐ 保存版にしてあります")]


# --- 結び付かないボタン・失敗 ---


def other_message(update: dict, **message: object) -> dict:
    update["callback_query"]["message"].update(message)
    return update


@pytest.mark.parametrize("surface", ["g", "d", "f"])
@pytest.mark.parametrize("change", [{"message_id": 9999}, {"chat": {"id": CHAT_ID + 1}}])
def test_button_on_another_message_is_rejected(conn, config, surface, change) -> None:
    if surface == "g":
        [item] = add_digest_item_messages(conn)
        update = digest_press(item, "k")
    elif surface == "d":
        _item, dig_id = add_dig_card(conn)
        update = dig_button(dig_id, "k")
    else:
        item = add_marked_item(conn)
        board = followup_keyboard(item, with_detail=True)
        if "message_id" in change:  # 追い掛けの台帳は無い。盤面に ⭐ の無いメッセージを断る
            board = {"inline_keyboard": board["inline_keyboard"][:1]}
        update = followup_press(item, "k", markup=board)
    api = poll(conn, config, other_message(update, **change))

    assert kept(conn) == []
    assert api.answered == [("cb1", REJECTED)]
    assert api.edited == []


@pytest.mark.parametrize("code", ["k", "o"])
@pytest.mark.parametrize("change", ["no_board", "another_item", "chat"])
def test_reply_button_that_was_not_shown_is_rejected(conn, config, code, change) -> None:
    item, other = add_digest_item_messages(conn, (54, 55))
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (other,))
    update = reply_press(item, code)
    if change == "no_board":
        del update["callback_query"]["message"]["reply_markup"]
    elif change == "another_item":
        update = reply_press(item, code, markup=reply_board(other, kept=True))
    else:
        other_message(update, chat={"id": CHAT_ID + 1})
    api = poll(conn, config, update)

    assert kept(conn) == [other]
    assert api.answered == [("cb1", REJECTED)]
    assert api.edited == []


@pytest.mark.parametrize("code", ["y", "n"])
@pytest.mark.parametrize("change", ["board", "chat"])
def test_followup_answer_for_another_item_is_rejected(conn, config, code, change) -> None:
    # 記事 8 の追い掛けに記事 7 の答えが来ても、記事 7 の盤面(⭐ を含む)に差し替えない
    other = add_marked_item(conn, "https://a.example/7")
    shown = add_marked_item(conn, "https://a.example/8")
    item = other if change == "board" else shown
    update = followup_press(item, code, markup=followup_keyboard(shown, with_detail=True))
    if change == "chat":
        other_message(update, chat={"id": CHAT_ID + 1})

    api = poll(conn, config, update)

    assert followup_answers(conn) == []
    assert api.answered == [("cb1", REJECTED)]
    assert api.edited == []


@pytest.mark.parametrize("evidence", ["board", "ledger"])
def test_reaction_for_another_item_is_rejected(conn, config, evidence) -> None:
    # 記事 8 のメッセージに記事 7 の反応が来ても、記録せず、記事 7 の盤面(⭐ を含む)に差し替えない
    other, shown = add_digest_item_messages(conn, (54, 55))
    if evidence == "board":  # 台帳に無い前のメッセージ
        conn.execute("DELETE FROM digest_messages")
        markup = reaction_keyboard(shown)
    else:
        markup = {"inline_keyboard": []}
    api = poll(conn, config, reaction_press(other, "up", update_id=1, markup=markup))

    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 0
    assert api.answered == [("cb1", REJECTED)]
    assert api.edited == []


def test_reaction_is_recorded_when_the_message_cannot_be_checked(conn, config) -> None:
    # 盤面も台帳も手がかりにならないだけでは、反応を捨てない
    [item] = add_digest_item_messages(conn)
    conn.execute("DELETE FROM digest_messages")
    markup = {"inline_keyboard": []}
    poll(conn, config, reaction_press(item, "up", update_id=1, markup=markup))

    assert [row["value"] for row in conn.execute("SELECT value FROM signals")] == ["useful"]


def test_rejected_detail_does_not_touch_the_board(conn, config) -> None:
    # 詳しくの無い前の追い掛けに「詳しく」が来た。⭐ の表示が古くても、断った操作では盤面を変えない
    item = add_marked_item(conn)
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (item,))
    api = poll(conn, config, followup_press(item, "m", markup=followup_keyboard(item)))

    assert api.answered == [("cb1", REJECTED)]
    assert (api.sent, api.edited) == ([], [])


def test_detail_without_a_summary_does_not_touch_the_board(conn, config) -> None:
    _board, press = press_after(conn, "f", "m", "DELETE FROM analyses")
    api = poll(conn, config, press)

    assert api.answered == [("cb1", "⚠️ この記事の要約が見つかりません")]
    assert (api.sent, api.edited) == ([], [])


@pytest.mark.parametrize(
    ("code", "cap", "setup", "answer"),
    [
        ("m", 0, None, "返事をしない設定です"),
        (
            "j",
            20,
            "UPDATE dig_results SET translation_ja = NULL",
            "和訳がありません(保存の期間を過ぎました。対訳ノートは PC の Obsidian にあります)",
        ),
    ],
)
def test_refused_card_button_does_not_rebuild_the_card(
    conn, tmp_path, code, cap, setup, answer
) -> None:
    # 送った後に設定を変えた・文が消えたカード。作り直すと、断ったボタンがカードから消える
    item, _board, presses = surface(conn, "d", kept=False)
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (item,))
    if setup:
        conn.execute(setup)
    press = presses["mj".index(code)]

    api = poll(conn, answer_config(tmp_path, cap=cap), press)

    assert [text for _, text in api.answered] == [answer]
    assert api.edited == []


@pytest.mark.parametrize("data", ["b:{item}:k", "s:{item}:k", "g:0:k", "g:x:k", "g:{item}:kk"])
def test_malformed_keep_callback_writes_nothing(conn, config, data) -> None:
    [item] = add_digest_item_messages(conn)
    api = poll(conn, config, make_callback_update(item, data=data.format(item=item)))

    assert kept(conn) == []
    assert api.edited == []


def test_write_failure_is_answered_and_can_be_pressed_again(conn, config) -> None:
    [item] = add_digest_item_messages(conn)
    conn.execute(
        "CREATE TRIGGER fail_keep BEFORE INSERT ON item_keeps "
        "BEGIN SELECT RAISE(ABORT, 'disk'); END"
    )
    api = poll(conn, config, digest_press(item, "k"))

    assert api.answered == [("cb1", "⚠️ 記録失敗、もう一度")]
    assert api.edited == []
    assert conn.execute("SELECT count(*) FROM processed_callbacks").fetchone()[0] == 0

    conn.execute("DROP TRIGGER fail_keep")
    poll(conn, config, digest_press(item, "k", update_id=2))
    assert kept(conn) == [item]
