import contextlib
import json
import logging
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app import dig_answer, item_feedback
from app.config import Config, DigConfig, ObsidianConfig, TelegramConfig
from app.db import apply_migrations, connect
from app.delivery import poller, poller_dig_cards, poller_messages
from app.delivery.poller import (
    NO_URL_GUIDE,
    OFFSET_KEY,
    RECONNECT_BACKOFF_S,
    TRANSIENT_RETRIES,
    poll_once,
    run_poller,
)
from app.delivery.surveys import pending_dig_items
from app.delivery.telegram import (
    LONG_POLL_S,
    DeliveryError,
    TelegramApi,
    dig_card_keyboard,
    reaction_keyboard,
)
from app.dig import next_morning_plan
from app.export import export_pending_notes
from app.jst import JST
from tests.test_delivery import add_digest, add_item, telegram_text_error

logger = logging.getLogger("test-poller")

OWNER_ID = 10
CHAT_ID = 777


@pytest.fixture(autouse=True)
def _source_report_not_today(monkeypatch):
    """週 1 回のソースの健康診断(GH#150)を、どの日にも送らない曜日にする。ほかのタイマーの
    テストは実際の今日の日時か固定した日付で動くので、健康診断の曜日に当たると通数が 1 通
    増えて落ちるため。今日の曜日から決めると、日付を固定したテストが曜日によって落ちる
    (GH#684)。weekday() は 0〜6 なので 7 はどの日にも当たらない。健康診断のテストは日付を
    固定して曜日を戻す。"""
    from app import source_health

    monkeypatch.setattr(source_health, "REPORT_WEEKDAY", 7)


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'TechCrunch')")  # id=2
    yield conn
    conn.close()


def make_config(tmp_path: Path, *, owner_user_id: int | None = OWNER_ID) -> Config:
    return Config(
        config_dir=tmp_path,
        telegram=TelegramConfig(owner_user_id=owner_user_id, owner_chat_id=CHAT_ID),
    )


class FakeApi:
    """poller のロジックテスト用(HTTP なし)。呼び出しを記録する。

    本文が Telegram の長さの制約に反すれば、TelegramApi が 400 で送出するのと同じ
    DeliveryError を送出する(GH#343)。
    """

    def __init__(self, batches: list[list[dict]] | None = None):
        self._batches = list(batches or [])
        self.offsets: list[int | None] = []
        self.answered: list[tuple[str, str | None]] = []
        self.edited: list[tuple[int, int, dict]] = []
        self.sent: list[tuple[int, str]] = []
        self.markups: list[dict | None] = []  # sent と同じ順の reply_markup
        self.replies_to: list[int | None] = []  # sent と同じ順の reply_to_message_id
        self.fail_after: int | None = None  # この数を送った後の送信を失敗にする

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict | None = None,
        reply_to_message_id: int | None = None,
    ) -> int:
        error = telegram_text_error(text)
        if error is not None:
            raise DeliveryError(f"Telegram sendMessage が失敗: HTTP 400: {error}")
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise DeliveryError("Telegram sendMessage が失敗: HTTP 500")
        self.sent.append((chat_id, text))
        self.markups.append(reply_markup)
        self.replies_to.append(reply_to_message_id)
        return 900 + len(self.sent)

    def get_updates(self, offset: int | None) -> list[dict]:
        self.offsets.append(offset)
        return self._batches.pop(0) if self._batches else []

    def answer_callback_query(self, callback_query_id: str, *, text: str | None = None) -> None:
        self.answered.append((callback_query_id, text))

    def edit_message_reply_markup(self, chat_id: int, message_id: int, reply_markup: dict) -> None:
        self.edited.append((chat_id, message_id, reply_markup))


def test_fake_api_rejects_text_over_telegram_limit() -> None:
    # GH#343: 模型は Telegram の 4096 字を超える本文を送れたことにしない
    api = FakeApi()
    assert api.send_message(CHAT_ID, "あ" * 4096) == 901
    with pytest.raises(DeliveryError, match="HTTP 400"):
        api.send_message(CHAT_ID, "あ" * 4097)
    assert len(api.sent) == 1


class RedeliveringApi(FakeApi):
    """getUpdates の offset を Telegram と同じに扱う FakeApi(GH#181)。offset より前の update は
    確認済みとして捨て、残りを毎回返す(offset を保存しなければ、同じ update が再配達される)。"""

    def __init__(self, updates: list[dict]):
        super().__init__()
        self.pending = list(updates)

    def get_updates(self, offset: int | None) -> list[dict]:
        self.offsets.append(offset)
        if offset is not None:
            self.pending = [u for u in self.pending if u["update_id"] >= offset]
        return list(self.pending)


class _Stopped(BaseException):
    """プロセスが止まったことの代わり(poll_once の except Exception を素通りする)。"""


def stop_before_saving_offset(monkeypatch) -> None:
    """次の 1 回の offset の保存の前でプロセスが止まった状態を作る(再起動の後、同じ update が
    再配達される)。2 回目からは本物の保存に戻す。"""
    from app.delivery import poller

    real_save_offset = poller._save_offset

    def stop(conn, offset):
        monkeypatch.setattr(poller, "_save_offset", real_save_offset)
        raise _Stopped

    monkeypatch.setattr(poller, "_save_offset", stop)


def saved_offset(conn) -> str | None:
    row = conn.execute("SELECT value FROM telegram_state WHERE key = ?", (OFFSET_KEY,)).fetchone()
    return row["value"] if row else None


def make_callback_update(
    item_id: int,
    code: str = "up",
    *,
    update_id: int = 1,
    from_id: int = OWNER_ID,
    data: str | None = None,
    with_message: bool = True,
) -> dict:
    callback: dict = {
        "id": f"cb{update_id}",
        "from": {"id": from_id},
        "data": data if data is not None else f"s:{item_id}:{code}",
    }
    if with_message:
        # Telegram は押されたメッセージの盤面も渡す。押したボタンだけの盤面にする
        button = {"text": "押したボタン", "callback_data": callback["data"]}
        callback["message"] = {
            "message_id": 55,
            "chat": {"id": CHAT_ID},
            "reply_markup": {"inline_keyboard": [[button]]},
        }
    return {"update_id": update_id, "callback_query": callback}


def test_reaction_recorded_answered_and_checkmarked(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    add_digest(conn, [a])
    api = FakeApi([[make_callback_update(a, "up")]])

    assert poll_once(conn, make_config(tmp_path), api, logger) == 1

    row = conn.execute("SELECT * FROM signals").fetchone()
    assert (row["kind"], row["item_id"], row["value"]) == ("reaction", a, "useful")
    digest_date = conn.execute("SELECT digest_date FROM digests").fetchone()[0]
    assert row["signal_date"] == digest_date  # 配信 digest_date に帰属(設計 01 §7)
    assert api.answered == [("cb1", "👍 記録しました")]
    assert conn.execute("SELECT count(*) FROM failed_updates").fetchone()[0] == 0
    chat_id, message_id, markup = api.edited[0]
    assert (chat_id, message_id) == (CHAT_ID, 55)
    labels = [b["text"] for b in markup["inline_keyboard"][0]]
    assert "👍 価値あり ✓" in labels  # 選択ボタンに ✓


@pytest.mark.parametrize(
    ("data", "answer", "kind"),
    [
        ("s:{item}:up", "👍 記録しました", "reaction"),
        ("q1:20261120:y", "📝 記録しました", "survey_patrol"),
        ("f:{item}:y", "🔖 記録しました", "followup_dig"),
    ],
)
def test_signal_callback_redelivery_after_insert(
    conn, tmp_path, data, answer, kind, caplog
) -> None:
    item = add_item(conn, "https://a/1")
    add_digest(conn, [item])
    if kind == "followup_dig":
        conn.execute(
            "INSERT INTO signals (kind, item_id, value, signal_date) "
            "VALUES ('reaction', ?, 'dig', '2026-11-20')",
            (item,),
        )
    update = make_callback_update(item, data=data.format(item=item))

    class StopBeforeAnswer(RedeliveringApi):
        def answer_callback_query(self, callback_query_id, *, text=None):
            if not self.answered:
                self.answered.append((callback_query_id, text))
                raise _Stopped
            super().answer_callback_query(callback_query_id, text=text)

    api = StopBeforeAnswer([update])
    now = datetime(2026, 11, 20, 21, 0, tzinfo=JST)
    config = make_config(tmp_path)
    with pytest.raises(_Stopped):
        poll_once(conn, config, api, logger, now_fn=lambda: now)
    with caplog.at_level(logging.INFO):
        poll_once(conn, config, api, logger, now_fn=lambda: now)

    rows = conn.execute("SELECT callback_id FROM signals WHERE kind = ?", (kind,)).fetchall()
    assert [row["callback_id"] for row in rows] == ["cb1"]
    assert api.answered == [("cb1", answer), ("cb1", answer)]
    assert len(api.edited) == 1  # 最初は answer 前で止まった。再配達で盤面を更新する
    assert any("再送" in record.message for record in caplog.records)

    second = make_callback_update(item, data=data.format(item=item), update_id=2)
    api.pending.append(second)
    poll_once(conn, config, api, logger, now_fn=lambda: now)
    rows = conn.execute(
        "SELECT callback_id FROM signals WHERE kind = ? ORDER BY id", (kind,)
    ).fetchall()
    assert [row["callback_id"] for row in rows] == ["cb1", "cb2"]


@pytest.mark.parametrize(
    ("first", "second", "kind", "answer", "selected"),
    [
        ("s:{item}:up", "s:{item}:no", "reaction", "👍 記録しました", "👎 不要 ✓"),
        ("q1:20261120:y", "q1:20261120:n", "survey_patrol", "📝 記録しました", "いいえ ✓"),
        ("f:{item}:y", "f:{item}:n", "followup_dig", "🔖 記録しました", "いいえ ✓"),
    ],
)
def test_signal_callback_redelivery_uses_current_board(
    conn, tmp_path, first, second, kind, answer, selected
) -> None:
    item = add_item(conn, "https://a/1")
    add_digest(conn, [item])
    if kind == "followup_dig":
        conn.execute(
            "INSERT INTO signals (kind, item_id, value, signal_date) "
            "VALUES ('reaction', ?, 'dig', '2026-11-20')",
            (item,),
        )
    first_update = make_callback_update(item, data=first.format(item=item))
    second_update = make_callback_update(item, data=second.format(item=item), update_id=2)
    api = FakeApi([[first_update, second_update]])
    config = make_config(tmp_path)
    now = datetime(2026, 11, 20, 21, 0, tzinfo=JST)
    poll_once(conn, config, api, logger, now_fn=lambda: now)
    if kind == "followup_dig":
        conn.execute(
            "INSERT INTO signals (kind, item_id, value, signal_date) "
            "VALUES ('reaction', ?, 'noise', '2026-11-20')",
            (item,),
        )
    replay = make_callback_update(item, data=first.format(item=item), update_id=3)
    replay["callback_query"]["id"] = "cb1"
    api._batches = [[replay]]
    late = datetime(2026, 11, 22, 13, 0, tzinfo=JST)
    poll_once(conn, config, api, logger, now_fn=lambda: late)

    rows = conn.execute(
        "SELECT callback_id FROM signals WHERE kind = ? ORDER BY id", (kind,)
    ).fetchall()
    assert [row["callback_id"] for row in rows] == ["cb1", "cb2"]
    assert api.answered[-1] == ("cb1", answer)
    labels = [button["text"] for button in api.edited[-1][2]["inline_keyboard"][0]]
    assert selected in labels


def test_offset_persisted_and_used_on_next_poll(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    add_digest(conn, [a])
    api = FakeApi(
        [
            [make_callback_update(a, "up", update_id=7)],
            [],
        ]
    )
    config = make_config(tmp_path)

    poll_once(conn, config, api, logger)
    saved = conn.execute("SELECT value FROM telegram_state WHERE key = ?", (OFFSET_KEY,)).fetchone()
    assert saved["value"] == "8"  # update_id + 1

    poll_once(conn, config, api, logger)
    assert api.offsets == [None, 8]  # 再起動相当でも次回は永続化 offset から


def test_non_owner_callback_discarded_without_response(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    add_digest(conn, [a])
    api = FakeApi([[make_callback_update(a, "up", from_id=999)]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert api.answered == []  # 応答も返さない(設計 04 §6)
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 0
    # offset は進む(同じ update を再処理し続けない)
    assert (
        conn.execute("SELECT value FROM telegram_state WHERE key = ?", (OFFSET_KEY,)).fetchone()[
            "value"
        ]
        == "2"
    )


@pytest.mark.parametrize(
    "bad_data",
    [
        "x:1:up",  # 不明 prefix
        "s:abc:up",  # 非数値 item_id
        "s:1:hmm",  # 不明 code
        "s:1",  # 要素不足
        "z:1:up",  # 不明 prefix(q1/q2/f は test_surveys 側で検証)
        "s:" + "9" * 70 + ":up",  # 64バイト超
    ],
)
def test_malformed_or_unsupported_callback_data(conn, tmp_path, bad_data) -> None:
    a = add_item(conn, "https://a/1")
    add_digest(conn, [a])
    api = FakeApi([[make_callback_update(a, data=bad_data)]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert api.answered == [("cb1", None)]  # スピナーは止めるが記帳しない
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 0


@pytest.mark.parametrize(
    "bad_from",
    [None, "attacker", 123, {"id": "10"}, {"id": None}, {}],  # 非 dict / 非 int id
)
def test_malformed_from_treated_as_unauthorized(conn, tmp_path, bad_from) -> None:
    a = add_item(conn, "https://a/1")
    add_digest(conn, [a])
    update = make_callback_update(a, "up")
    update["callback_query"]["from"] = bad_from
    api = FakeApi([[update]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert api.answered == []  # 未認可扱いで無応答破棄
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 0
    assert (
        conn.execute("SELECT value FROM telegram_state WHERE key = ?", (OFFSET_KEY,)).fetchone()[
            "value"
        ]
        == "2"
    )  # offset は進む(poison update 化しない)


@pytest.mark.parametrize(
    "bad_message",
    [
        "not-a-dict",
        {"message_id": 55, "chat": "not-a-dict"},
        {"message_id": 55, "chat": {}},  # chat.id 欠落
        {"message_id": 55, "chat": {"id": "77"}},  # chat.id 非 int
        {"chat": {"id": 77}},  # message_id 欠落
    ],
)
def test_malformed_message_skips_edit_but_records(conn, tmp_path, bad_message) -> None:
    a = add_item(conn, "https://a/1")
    add_digest(conn, [a])
    update = make_callback_update(a, "up")
    update["callback_query"]["message"] = bad_message
    api = FakeApi([[update]])

    poll_once(conn, make_config(tmp_path), api, logger)

    # 記帳と answer は完了し、✓ 反映だけ skip(offset も進む)
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 1
    assert api.answered == [("cb1", "👍 記録しました")]
    assert api.edited == []
    assert (
        conn.execute("SELECT value FROM telegram_state WHERE key = ?", (OFFSET_KEY,)).fetchone()[
            "value"
        ]
        == "2"
    )


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("想定外"),
        # 待っても直らない DB の失敗(制約違反・スキーマ破損)も、ロック競合と違って進める(GH#181)
        sqlite3.IntegrityError("constraint failed"),
        sqlite3.OperationalError("no such table: x"),
    ],
)
def test_unexpected_exception_advances_offset(conn, tmp_path, error) -> None:
    a = add_item(conn, "https://a/1")
    add_digest(conn, [a])

    class ExplodingApi(FakeApi):
        def answer_callback_query(self, callback_query_id, *, text=None):
            raise error

    api = ExplodingApi([[make_callback_update(a, "up")]])
    poll_once(conn, make_config(tmp_path), api, logger)  # 例外が漏れない

    assert (
        conn.execute("SELECT value FROM telegram_state WHERE key = ?", (OFFSET_KEY,)).fetchone()[
            "value"
        ]
        == "2"
    )  # poison update を無限再処理しない


def test_item_without_digest_membership_not_recorded(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")  # digest に載っていない
    api = FakeApi([[make_callback_update(a, "dig")]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 0
    assert api.answered == [("cb1", "⚠️ 記録失敗、もう一度")]
    assert api.edited == []


def test_retap_appends_new_row(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    add_digest(conn, [a])
    api = FakeApi(
        [
            [
                make_callback_update(a, "up", update_id=1),
                make_callback_update(a, "no", update_id=2),
            ]
        ]
    )

    poll_once(conn, make_config(tmp_path), api, logger)

    values = [r["value"] for r in conn.execute("SELECT value FROM signals ORDER BY id")]
    assert values == ["useful", "noise"]  # 追記型(上書きしない。設計 01 §7)


def make_message_update(
    text: object, *, update_id: int = 1, from_id: int = OWNER_ID, entities: list | None = None
) -> dict:
    message = {"text": text, "from": {"id": from_id}, "chat": {"id": CHAT_ID}}
    if entities is not None:
        message["entities"] = entities  # Telegram の message.entities(GH#227)
    return {"update_id": update_id, "message": message}


def manual_items(conn) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT items.* FROM items JOIN sources ON sources.id = items.source_id "
        "WHERE sources.type = 'manual' ORDER BY items.id"
    ).fetchall()


def test_url_message_ingested_and_acked(conn, tmp_path) -> None:
    api = FakeApi([[make_message_update("これ読みたい https://example.com/article?utm_source=x")]])
    poll_once(conn, make_config(tmp_path), api, logger)

    rows = manual_items(conn)
    assert len(rows) == 1
    assert rows[0]["status"] == "new"
    assert rows[0]["canonical_url"] == "https://example.com/article"  # u1 正規化済み
    assert api.sent == [(CHAT_ID, "✅ 1件受け付けました。明朝のダイジェストで分析します")]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("（https://example.com/article）", "https://example.com/article"),  # 全角の括弧で囲んだ
        ("「https://example.com/article」を読む", "https://example.com/article"),  # 括弧の後に文
        ("あとで読む https://example.com/article。", "https://example.com/article"),  # 文末の句点
        ("https://example.com/article、あとで読む", "https://example.com/article"),  # 読点の後に文
        ("Read this (https://example.com/article).", "https://example.com/article"),
        ("Is it https://example.com/article?", "https://example.com/article"),
        # 平文では末尾の `!` を文の区切りとして外す(url entity の範囲なら残す)
        ("https://example.com/report!", "https://example.com/report"),
        # URL の中の対になった括弧は残し、対になっていない閉じ括弧と句点だけを外す
        ("https://en.wikipedia.org/wiki/Foo_(bar)", "https://en.wikipedia.org/wiki/Foo_(bar)"),
        ("(https://en.wikipedia.org/wiki/Foo_(bar)).", "https://en.wikipedia.org/wiki/Foo_(bar)"),
        # 全角の括弧も同じ
        ("https://example.com/記事（補足）/詳細", "https://example.com/記事（補足）/詳細"),
        ("（https://example.com/記事（補足））", "https://example.com/記事（補足）"),
    ],
)
def test_plain_text_url_excludes_trailing_punctuation_and_unpaired_brackets(
    conn, tmp_path, text, expected
) -> None:
    # entities の無いメッセージは平文を解析する。URL の直後の句読点・括弧を URL に含めない(GH#227)
    api = FakeApi([[make_message_update(text)]])
    poll_once(conn, make_config(tmp_path), api, logger)

    rows = manual_items(conn)
    assert [(r["url"], r["canonical_url"]) for r in rows] == [(expected, expected)]
    assert api.sent == [(CHAT_ID, "✅ 1件受け付けました。明朝のダイジェストで分析します")]


@pytest.mark.parametrize(
    ("text", "entities", "expected"),
    [
        # url entity の範囲を使う(平文の解析なら「あとで読む」まで URL に含める)。offset・length は
        # UTF-16 の code unit で数える(絵文字は 2)
        (
            "😀 https://example.com/articleあとで読む",
            [{"type": "url", "offset": 3, "length": 27}],
            ["https://example.com/article"],
        ),
        # Telegram の範囲が全角の閉じ括弧まで含んでも、平文と同じ規則で外す
        (
            "（https://example.com/article）",
            [{"type": "url", "offset": 1, "length": 28}],
            ["https://example.com/article"],
        ),
        # URL の中の対になった全角の括弧は残す
        (
            "https://example.com/記事（補足）/詳細",
            [{"type": "url", "offset": 0, "length": 29}],
            ["https://example.com/記事（補足）/詳細"],
        ),
        # Telegram が範囲に含めた末尾の ASCII の句読点は URL の一部として残す(平文の規則を当てない)
        (
            "https://example.com/report!",
            [{"type": "url", "offset": 0, "length": 27}],
            ["https://example.com/report!"],
        ),
        # 文字列に付けたリンク(text_link)は、その url を投入する
        (
            "この記事",
            [{"type": "text_link", "offset": 0, "length": 4, "url": "https://example.com/linked"}],
            ["https://example.com/linked"],
        ),
        # entities から http/https の URL を得られなければ平文を解析する
        (
            "太字 https://example.com/article。",
            [
                {"type": "bold", "offset": 0, "length": 2},
                {"type": "text_link", "offset": 0, "length": 2, "url": "tg://user?id=1"},
                {"type": "url", "offset": 99, "length": 5},  # 本文の外を指す
            ],
            ["https://example.com/article"],
        ),
        # 範囲が本文の外を指す text_link は使わない
        (
            "https://example.com/real",
            [{"type": "text_link", "offset": 999, "length": 4, "url": "https://example.com/other"}],
            ["https://example.com/real"],
        ),
        # offset・length が bool の text_link は使わない(bool は int の派生型だが不正な範囲)
        (
            "https://example.com/real",
            [
                {
                    "type": "text_link",
                    "offset": False,
                    "length": 4,
                    "url": "https://example.com/other",
                }
            ],
            ["https://example.com/real"],
        ),
        (
            "https://example.com/real",
            [
                {
                    "type": "text_link",
                    "offset": 0,
                    "length": True,
                    "url": "https://example.com/other",
                }
            ],
            ["https://example.com/real"],
        ),
    ],
)
def test_url_taken_from_message_entities(conn, tmp_path, text, entities, expected) -> None:
    api = FakeApi([[make_message_update(text, entities=entities)]])
    poll_once(conn, make_config(tmp_path), api, logger)

    assert [r["url"] for r in manual_items(conn)] == expected
    assert api.sent == [(CHAT_ID, "✅ 1件受け付けました。明朝のダイジェストで分析します")]


def test_two_different_urls_same_day_both_new(conn, tmp_path) -> None:
    # plan #18 完了条件: 空 content_hash による誤 duplicate 化がない(設計 01 §5〜6)
    api = FakeApi(
        [
            [
                make_message_update("https://example.com/a", update_id=1),
                make_message_update("https://example.org/b", update_id=2),
            ]
        ]
    )
    poll_once(conn, make_config(tmp_path), api, logger)

    rows = manual_items(conn)
    assert [r["status"] for r in rows] == ["new", "new"]
    assert all(r["dup_of_item_id"] is None for r in rows)


def test_existing_url_replies_already_ingested(conn, tmp_path) -> None:
    api = FakeApi(
        [
            [make_message_update("https://example.com/a", update_id=1)],
            [make_message_update("https://example.com/a?utm_source=tg", update_id=2)],  # 同一正規形
        ]
    )
    config = make_config(tmp_path)
    poll_once(conn, config, api, logger)
    poll_once(conn, config, api, logger)

    assert len(manual_items(conn)) == 1  # 冪等
    assert api.sent[1] == (CHAT_ID, "投入済みです(1件)")


def test_multiple_urls_in_one_message(conn, tmp_path) -> None:
    api = FakeApi(
        [
            [
                make_message_update(
                    "https://example.com/a と https://example.org/b と再掲 https://example.com/a"
                )
            ]
        ]
    )
    poll_once(conn, make_config(tmp_path), api, logger)

    assert len(manual_items(conn)) == 2  # メッセージ内重複は1件扱い
    assert api.sent == [(CHAT_ID, "✅ 2件受け付けました。明朝のダイジェストで分析します")]


def test_mixed_new_and_known_urls(conn, tmp_path) -> None:
    api = FakeApi(
        [
            [make_message_update("https://example.com/a", update_id=1)],
            [make_message_update("https://example.com/a https://example.org/b", update_id=2)],
        ]
    )
    config = make_config(tmp_path)
    poll_once(conn, config, api, logger)
    poll_once(conn, config, api, logger)

    assert len(manual_items(conn)) == 2
    assert api.sent[1] == (
        CHAT_ID,
        "✅ 1件受け付けました。明朝のダイジェストで分析します(ほか1件は投入済み)",
    )


@pytest.mark.parametrize("no_url_text", ["おはよう", None, 123])
def test_message_without_url_gets_guide(conn, tmp_path, no_url_text) -> None:
    api = FakeApi([[make_message_update(no_url_text)]])
    poll_once(conn, make_config(tmp_path), api, logger)
    assert manual_items(conn) == []
    assert api.sent == [(CHAT_ID, NO_URL_GUIDE)]


@pytest.mark.parametrize(
    "invalid_url",
    [
        "https://alice:secret@example.com/a",  # userinfo(credential 漏えい防止で reject)
        "https://example.com:99999/a",  # 不正ポート
        "https://?x=1",  # host なし
        "https://[v1.[x]/",  # 括弧の host が IPv6 でない(GH#687)
        # userinfo 付きは括弧で切らない(切ると資格情報の一部が host・port として通る。GH#227)
        "https://alice:123)@example.com/a",
    ],
)
def test_invalid_urls_rejected_with_reply(conn, tmp_path, invalid_url) -> None:
    api = FakeApi([[make_message_update(invalid_url)]])
    poll_once(conn, make_config(tmp_path), api, logger)
    assert manual_items(conn) == []
    assert api.sent == [(CHAT_ID, "有効な URL がありませんでした")]


def test_channel_post_is_ignored(conn, tmp_path) -> None:
    api = FakeApi(
        [
            [
                {
                    "update_id": 1,
                    "channel_post": {"text": "https://example.com/a", "chat": {"id": CHAT_ID}},
                }
            ]
        ]
    )
    poll_once(conn, make_config(tmp_path), api, logger)
    assert manual_items(conn) == []
    assert api.sent == []


def test_non_owner_message_discarded_without_reply(conn, tmp_path) -> None:
    api = FakeApi([[make_message_update("https://example.com/a", from_id=999)]])
    poll_once(conn, make_config(tmp_path), api, logger)
    assert manual_items(conn) == []
    assert api.sent == []  # 応答も返さない(設計 04 §6)
    assert (
        conn.execute("SELECT value FROM telegram_state WHERE key = ?", (OFFSET_KEY,)).fetchone()[
            "value"
        ]
        == "2"
    )


def test_update_failure_does_not_kill_batch(conn, tmp_path) -> None:
    a = add_item(conn, "https://a/1")
    b = add_item(conn, "https://a/2")
    add_digest(conn, [a, b])

    class EditFailsOnce(FakeApi):
        def edit_message_reply_markup(self, chat_id, message_id, reply_markup):
            if not self.edited:
                self.edited.append((chat_id, message_id, reply_markup))
                raise DeliveryError("edit 失敗")
            super().edit_message_reply_markup(chat_id, message_id, reply_markup)

    api = EditFailsOnce(
        [
            [
                make_callback_update(a, "up", update_id=1),
                make_callback_update(b, "dig", update_id=2),
            ]
        ]
    )
    poll_once(conn, make_config(tmp_path), api, logger)

    # 1件目の edit 失敗でも 2件目は処理され、offset も進む
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 2
    assert (
        conn.execute("SELECT value FROM telegram_state WHERE key = ?", (OFFSET_KEY,)).fetchone()[
            "value"
        ]
        == "3"
    )
    rows = conn.execute(
        "SELECT update_id, update_kind, error_class, failure_path, notified_at FROM failed_updates"
    ).fetchall()
    assert [tuple(row) for row in rows] == [
        (1, "callback_query", "DeliveryError", "permanent", None)
    ]


def test_repress_not_modified_is_tolerated_without_error(conn, tmp_path, caplog) -> None:
    # 同一ボタン再押下は markup 不変で Telegram が 400「message is not modified」を
    # 返す。冪等な再押下は成功扱いにし ERROR ログを出さない(GH#55)
    a = add_item(conn, "https://a/1")
    add_digest(conn, [a])

    class NotModifiedApi(FakeApi):
        def edit_message_reply_markup(self, chat_id, message_id, reply_markup):
            raise DeliveryError(
                "Telegram editMessageReplyMarkup が失敗: HTTP 400: Bad Request: "
                "message is not modified: specified new message content and reply "
                "markup are exactly the same as a current content and reply markup "
                "of the message"
            )

    api = NotModifiedApi([[make_callback_update(a, "up")]])
    with caplog.at_level(logging.INFO):
        poll_once(conn, make_config(tmp_path), api, logger)

    # 記帳と answer は完了扱いのまま、ERROR ログは出ない
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 1
    assert api.answered == [("cb1", "👍 記録しました")]
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert (
        conn.execute("SELECT value FROM telegram_state WHERE key = ?", (OFFSET_KEY,)).fetchone()[
            "value"
        ]
        == "2"
    )  # offset も進む


def test_insert_failure_answers_warning(conn, tmp_path) -> None:
    # signals INSERT 自体の失敗(DB 故障相当)は「⚠️ 記録失敗、もう一度」で伝える
    # (設計 04 §3 の「DB 書込失敗時のみ ⚠️」の実 INSERT 失敗経路)
    a = add_item(conn, "https://a/1")
    add_digest(conn, [a])
    conn.execute("DROP TABLE signals")
    api = FakeApi([[make_callback_update(a, "up")]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert api.answered == [("cb1", "⚠️ 記録失敗、もう一度")]
    assert api.edited == []  # 記帳できていないので ✓ も付けない
    assert (
        conn.execute("SELECT value FROM telegram_state WHERE key = ?", (OFFSET_KEY,)).fetchone()[
            "value"
        ]
        == "2"
    )  # offset は進む


def test_unreadable_delivery_date_answers_warning(conn, tmp_path, monkeypatch) -> None:
    a = add_item(conn, "https://a/1")
    add_digest(conn, [a])

    def unreadable(*_args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(item_feedback, "_digest_date_of_item", unreadable)
    api = FakeApi([[make_callback_update(a, "up")]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert api.answered == [("cb1", "⚠️ 記録失敗、もう一度")]
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 0


def test_survey_insert_failure_answers_warning(conn, tmp_path) -> None:
    from datetime import datetime

    from app.jst import JST

    conn.execute("DROP TABLE signals")
    date_compact = datetime.now(JST).strftime("%Y%m%d")
    api = FakeApi([[make_callback_update(0, data=f"q1:{date_compact}:y")]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert api.answered == [("cb1", "⚠️ 記録失敗、もう一度")]


def test_corrupt_offset_resets_instead_of_crashing(conn, tmp_path) -> None:
    conn.execute("INSERT INTO telegram_state (key, value) VALUES (?, 'garbage')", (OFFSET_KEY,))
    api = FakeApi([[]])
    poll_once(conn, make_config(tmp_path), api, logger)  # 落ちない
    assert api.offsets == [None]  # offset なしで再開(at-least-once の安全側)


def test_run_poller_requires_owner_user_id(conn, tmp_path) -> None:
    with pytest.raises(DeliveryError, match="owner_user_id"):
        run_poller(conn, make_config(tmp_path, owner_user_id=None), FakeApi(), logger)


def test_run_poller_backs_off_on_failure_and_stops(conn, tmp_path) -> None:
    class FailingApi(FakeApi):
        def get_updates(self, offset):
            raise DeliveryError("接続失敗")

    sleeps: list[float] = []
    calls = {"n": 0}

    def should_stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 2  # 2周で停止

    run_poller(
        conn,
        make_config(tmp_path),
        FailingApi(),
        logger,
        sleep=sleeps.append,
        should_stop=should_stop,
    )
    assert sleeps == [RECONNECT_BACKOFF_S, RECONNECT_BACKOFF_S]


def test_run_poller_records_success_at_most_every_five_minutes(conn, tmp_path, monkeypatch) -> None:
    from app.delivery import poller
    from app.delivery.state import get_state

    start = datetime(2026, 10, 20, 0, 0, tzinfo=UTC)
    times = [start, start + timedelta(minutes=4), start + timedelta(minutes=5)]
    api = FakeApi()
    real_get_updates = api.get_updates
    received = 0

    def get_updates(offset):
        nonlocal received
        result = real_get_updates(offset)
        received += 1
        return result

    api.get_updates = get_updates
    writes: list[str] = []
    real_set_state = poller.set_state

    def set_state(conn, key, value):
        if key == poller.POLLER_LAST_OK_KEY:
            writes.append(value)
        real_set_state(conn, key, value)

    monkeypatch.setattr(poller, "set_state", set_state)
    monkeypatch.setattr(poller, "_run_timers", lambda *args, **kwargs: True)
    run_poller(
        conn,
        make_config(tmp_path),
        api,
        logger,
        should_stop=lambda: received == 3,
        now_fn=lambda: times[max(0, received - 1)],
        answer_worker=FakeWorker(),
        dig_now_worker=FakeWorker(),
    )
    assert writes == [
        start.isoformat().replace("+00:00", "Z"),
        times[2].isoformat().replace("+00:00", "Z"),
    ]
    assert get_state(conn, poller.POLLER_LAST_OK_KEY) == writes[-1]


def test_run_poller_retries_transient_heartbeat_write_without_stopping_receive(
    conn, tmp_path, monkeypatch, caplog
) -> None:
    from app.delivery import poller
    from app.delivery.state import get_state

    api = FakeApi()
    real_get_updates = api.get_updates
    received = 0

    def get_updates(offset):
        nonlocal received
        result = real_get_updates(offset)
        received += 1
        return result

    api.get_updates = get_updates
    real_set_state = poller.set_state
    attempts = 0

    def set_state(conn, key, value):
        nonlocal attempts
        if key == poller.POLLER_LAST_OK_KEY:
            attempts += 1
            if attempts == 1:
                raise sqlite3.OperationalError("database is locked")
        real_set_state(conn, key, value)

    monkeypatch.setattr(poller, "set_state", set_state)
    monkeypatch.setattr(poller, "_run_timers", lambda *args, **kwargs: True)
    with caplog.at_level(logging.WARNING, logger=logger.name):
        run_poller(
            conn,
            make_config(tmp_path),
            api,
            logger,
            should_stop=lambda: received == 2,
            now_fn=lambda: datetime(2026, 10, 20, 0, 0, tzinfo=UTC),
            answer_worker=FakeWorker(),
            dig_now_worker=FakeWorker(),
        )
    assert received == attempts == 2
    assert get_state(conn, poller.POLLER_LAST_OK_KEY) is not None
    assert "受信成功時刻を記録できない" in caplog.text


def test_run_poller_heartbeat_permanent_db_error_still_crashes(conn, tmp_path, monkeypatch) -> None:
    from app.delivery import poller

    def set_state(conn, key, value):
        raise sqlite3.OperationalError("no such table: telegram_state")

    monkeypatch.setattr(poller, "set_state", set_state)
    monkeypatch.setattr(poller, "_run_timers", lambda *args, **kwargs: True)
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        run_poller(
            conn,
            make_config(tmp_path),
            FakeApi(),
            logger,
            answer_worker=FakeWorker(),
            dig_now_worker=FakeWorker(),
            now_fn=lambda: datetime(2026, 10, 20, 0, 0, tzinfo=UTC),
        )


def test_get_updates_api_payload_and_response() -> None:
    seen: list[dict] = []
    read_timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(httpx.QueryParams(request.content.decode())))
        read_timeouts.append(request.extensions["timeout"]["read"])
        return httpx.Response(
            200, json={"ok": True, "result": [{"update_id": 1}, {"update_id": 2}]}
        )

    api = TelegramApi("tok", transport=httpx.MockTransport(handler), sleep=lambda _s: None)
    updates = api.get_updates(42)
    assert seen[0]["timeout"] == str(LONG_POLL_S)
    assert seen[0]["offset"] == "42"
    assert updates == [{"update_id": 1}, {"update_id": 2}]
    # 受け取る種類は、処理する 2 つだけ
    kinds = '["message", "callback_query"]'
    assert seen[0]["allowed_updates"] == kinds
    assert "limit" not in seen[0]
    api.get_updates(43, timeout=5, limit=1)
    assert seen[1] == {"timeout": "5", "offset": "43", "limit": "1", "allowed_updates": kinds}
    assert read_timeouts == [LONG_POLL_S + 10, 15]


def test_invalid_get_updates_does_not_advance_offset_or_success_time(
    conn, tmp_path, monkeypatch, caplog
) -> None:
    from app.delivery import poller
    from app.delivery.state import get_state

    calls = 0
    sleeps: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"ok": True, "result": [{"update_id": True}]})

    api = TelegramApi("tok", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(poller, "_run_timers", lambda *args, **kwargs: True)

    with caplog.at_level(logging.ERROR, logger=logger.name):
        run_poller(
            conn,
            make_config(tmp_path),
            api,
            logger,
            sleep=sleeps.append,
            should_stop=lambda: calls == 2,
            answer_worker=FakeWorker(),
            dig_now_worker=FakeWorker(),
        )

    assert sleeps == [RECONNECT_BACKOFF_S, RECONNECT_BACKOFF_S]
    assert saved_offset(conn) is None
    assert get_state(conn, poller.POLLER_LAST_OK_KEY) is None
    assert "getUpdates の応答に不正な update がある" in caplog.text


def test_answer_and_edit_send_the_fields_telegram_reads() -> None:
    # 応答は result が true だけで、例外にならない。送る中身は poller の FakeApi を通らない(GH#858)
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = dict(httpx.QueryParams(request.content.decode()))
        sent.append((request.url.path.rsplit("/", 1)[-1], form))
        return httpx.Response(200, json={"ok": True, "result": True})

    api = TelegramApi("tok", transport=httpx.MockTransport(handler), sleep=lambda _s: None)
    api.answer_callback_query("cb1", text="記録しました")
    api.answer_callback_query("cb2")
    api.edit_message_reply_markup(1, 2, reaction_keyboard(3))

    answers, (method, edited) = sent[:2], sent[2]
    assert answers == [
        ("answerCallbackQuery", {"callback_query_id": "cb1", "text": "記録しました"}),
        ("answerCallbackQuery", {"callback_query_id": "cb2"}),
    ]
    assert method == "editMessageReplyMarkup"
    assert json.loads(edited.pop("reply_markup")) == reaction_keyboard(3)
    assert edited == {"chat_id": "1", "message_id": "2"}


def test_reaction_keyboard_selected_marks_only_one() -> None:
    markup = reaction_keyboard(9, selected="dig")
    buttons = markup["inline_keyboard"][0]
    assert [b["text"] for b in buttons] == ["👍 価値あり", "🔖 深掘り ✓", "✅ 既知", "👎 不要"]
    assert json.dumps(markup)  # シリアライズ可能


def test_run_poller_backs_off_on_db_lock_instead_of_crashing(conn, tmp_path) -> None:
    # VACUUM/backup 競合の "database is locked" は一過性 → プロセスを落とさず待って再開
    class LockedApi(FakeApi):
        def get_updates(self, offset):
            raise sqlite3.OperationalError("database is locked")

    sleeps: list[float] = []
    calls = {"n": 0}

    def should_stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 2

    run_poller(
        conn,
        make_config(tmp_path),
        LockedApi(),
        logger,
        sleep=sleeps.append,
        should_stop=should_stop,
    )
    assert sleeps == [RECONNECT_BACKOFF_S, RECONNECT_BACKOFF_S]


def test_locked_db_while_saving_note_redelivers_the_update(conn, tmp_path, monkeypatch) -> None:
    # GH#181: 受信した後の記帳がロック競合で失敗したら offset を進めず、待った後に Telegram から
    # 再配達された同じ update で記帳する(上の LockedApi と違い、受信した後の DB 書き込みの失敗)
    add_delivered_item(conn, "https://a/article", message_id=500)
    update = make_reply_update("あとで読み返す", 500, update_id=5)
    update["message"]["message_id"] = 31
    api = RedeliveringApi([update])
    conn.execute("PRAGMA busy_timeout=0")  # busy_timeout の超過を待たずに起こす
    holder = connect(tmp_path / "intel.db")
    holder.execute("BEGIN IMMEDIATE")  # 朝バッチが書き込みのロックを握っている状態

    # 受信成功時刻の書き込みはロックされる。後続の note の保存までロックを保つ。
    from app.delivery import poller

    real_set_state = poller.set_state

    def set_state(conn, key, value):
        if key == poller.POLLER_LAST_OK_KEY and holder.in_transaction:
            raise sqlite3.OperationalError("database is locked")
        real_set_state(conn, key, value)

    monkeypatch.setattr(poller, "set_state", set_state)

    def release_lock() -> None:
        if holder.in_transaction:
            holder.execute("ROLLBACK")

    # ロックは、記帳に失敗した後に offset を保存しようとした時点で解ける(Issue の狭い窓。
    # 以前はここで未保存の update の offset を進めていた)。保存しようとしなければ、待つ間に解ける
    conn.set_trace_callback(
        lambda sql: release_lock() if sql.startswith("INSERT INTO telegram_state") else None
    )
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        release_lock()

    calls = {"n": 0}

    def should_stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 2

    try:
        run_poller(
            conn,
            make_config(tmp_path),
            api,
            logger,
            sleep=sleep,
            should_stop=should_stop,
            answer_worker=FakeWorker(),
            # 内蔵タイマーが DB に書かない時刻(夜アンケート・watchdog の前)
            now_fn=lambda: datetime(2026, 10, 20, 6, 0, tzinfo=JST),
        )
    finally:
        conn.set_trace_callback(None)
        holder.close()

    assert sleeps == [RECONNECT_BACKOFF_S]
    assert api.offsets == [None, None]  # offset を進めずに取り直した
    assert conn.execute("SELECT note FROM item_notes").fetchall()[0]["note"] == "あとで読み返す"
    assert conn.execute("SELECT count(*) FROM item_notes").fetchone()[0] == 1
    assert api.sent == [
        (CHAT_ID, "📝 感想を記録しました。明朝の export で Obsidian ノートに反映します")
    ]
    assert saved_offset(conn) == "6"


def test_update_failing_transiently_too_often_is_quarantined(
    conn, tmp_path, monkeypatch, caplog
) -> None:
    # GH#181: 同じ update が続けて一時的に失敗するなら、やり直しの上限を超えたところで隔離して
    # offset を進める(無限に再処理しない)。ログは WARN で、本文は残さない。後ろの update は処理する
    from app.delivery import poller

    real_handle_update = poller.handle_update

    def handle_update(conn, config, api, update, logger, **kwargs):
        if update["update_id"] == 1:
            raise sqlite3.OperationalError("database is locked")
        real_handle_update(conn, config, api, update, logger, **kwargs)

    monkeypatch.setattr(poller, "handle_update", handle_update)
    api = RedeliveringApi(
        [
            make_message_update("隔離される本文", update_id=1),
            make_message_update("https://example.com/next", update_id=2),
        ]
    )
    sleeps: list[float] = []
    calls = {"n": 0}

    def should_stop() -> bool:
        calls["n"] += 1
        return calls["n"] > TRANSIENT_RETRIES + 1

    with caplog.at_level(logging.WARNING, logger=logger.name):
        run_poller(
            conn,
            make_config(tmp_path),
            api,
            logger,
            sleep=sleeps.append,
            should_stop=should_stop,
            answer_worker=FakeWorker(),
            now_fn=lambda: datetime(2026, 10, 20, 6, 0, tzinfo=JST),
        )

    # 初回 + やり直し TRANSIENT_RETRIES 回。最後の失敗の後は待たずに隔離して進める
    assert api.offsets == [None] * (TRANSIENT_RETRIES + 1)
    assert sleeps == [RECONNECT_BACKOFF_S] * TRANSIENT_RETRIES
    assert saved_offset(conn) == "3"
    row = conn.execute(
        "SELECT update_id, update_kind, error_class, failure_path FROM failed_updates"
    ).fetchone()
    assert tuple(row) == (1, "message", "OperationalError", "quarantined")
    assert "隔離される本文" not in repr(tuple(row))
    assert len(manual_items(conn)) == 1  # 後ろの update は隔離の後に処理した
    quarantined = [r for r in caplog.records if "隔離" in r.getMessage()]
    assert len(quarantined) == 1
    assert quarantined[0].levelno == logging.WARNING
    assert "update_id=1" in quarantined[0].getMessage()
    assert quarantined[0].extra == {"update_id": 1, "keys": ["message"]}
    assert "隔離される本文" not in caplog.text


def test_failed_update_recording_boundaries(conn, tmp_path, monkeypatch, caplog) -> None:
    from app.delivery import poller

    def fail(conn, config, api, update, logger, **kwargs):
        if update["update_id"] == 1:
            raise ValueError("秘密の本文")
        if update["update_id"] == 2:
            raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(poller, "handle_update", fail)
    api = FakeApi(
        [
            [
                {"update_id": 1, "edited_message": {"text": "秘密の本文"}},
                {"update_id": 2, "message": {"text": "秘密の本文"}},
            ]
        ]
    )
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        poll_once(conn, make_config(tmp_path), api, logger)
    assert saved_offset(conn) == "2"
    rows = conn.execute("SELECT * FROM failed_updates").fetchall()
    assert len(rows) == 1
    assert (rows[0]["update_id"], rows[0]["update_kind"], rows[0]["error_class"]) == (
        1,
        "message",
        "ValueError",
    )
    assert "秘密の本文" not in repr(dict(rows[0]))


def test_failed_update_insert_error_still_advances_offset(
    conn, tmp_path, monkeypatch, caplog
) -> None:
    from app.delivery import poller

    def fail(*args, **kwargs):
        raise ValueError("失敗")

    monkeypatch.setattr(poller, "handle_update", fail)
    conn.execute("DROP TABLE failed_updates")
    api = FakeApi([[{"update_id": 7, "message": {"text": "秘密の本文"}}]])
    with caplog.at_level(logging.WARNING, logger=logger.name):
        assert poll_once(conn, make_config(tmp_path), api, logger) == 1
    assert saved_offset(conn) == "8"
    assert any("記録に失敗" in record.getMessage() for record in caplog.records)


def test_run_poller_fails_fast_on_permanent_db_error(conn, tmp_path) -> None:
    # スキーマ破損等の恒久エラーは 30s ループせず落とす(KeepAlive → doctor #3 で検知)
    conn.execute("DROP TABLE telegram_state")
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        run_poller(conn, make_config(tmp_path), FakeApi([[]]), logger)


@pytest.mark.parametrize(
    ("error", "receives"),
    [
        (sqlite3.OperationalError("database is locked"), True),
        (sqlite3.OperationalError("no such table: telegram_state"), False),
        (sqlite3.IntegrityError("UNIQUE constraint failed: digests.digest_date"), True),
        (KeyError("title"), True),
    ],
    ids=["transient", "permanent", "constraint", "unexpected"],
)
def test_run_poller_timer_db_error_boundary(conn, tmp_path, monkeypatch, error, receives) -> None:
    # GH#224・GH#731: 内蔵タイマーのロック競合・制約違反・想定外の例外は受信を止めず、間隔を空けて
    # 試し直す。恒久的な DB エラーは握らずに落とす(受信へ進まない)
    from app.delivery import poller

    timer_calls: list[datetime] = []

    def run_due_timers(
        conn,
        config,
        api,
        logger,
        now,
        *,
        unrecorded_read_confirms=None,
        unrecorded_backlog_messages=None,
        now_fn=None,
    ):
        timer_calls.append(now)
        raise error

    monkeypatch.setattr(poller, "run_due_timers", run_due_timers)
    api = FakeApi([[make_message_update("https://example.com/a")]])
    sleeps: list[float] = []
    calls = {"n": 0}

    def should_stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 2

    def run() -> None:
        run_poller(
            conn,
            make_config(tmp_path),
            api,
            logger,
            sleep=sleeps.append,
            should_stop=should_stop,
            answer_worker=FakeWorker(),
            clock=lambda: 0.0,  # 再試行の間隔は過ぎない
        )

    if not receives:
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            run()
        assert api.offsets == []
        return
    run()
    assert len(timer_calls) == 1  # 2 周目は間隔が過ぎていないので試さない
    assert len(api.offsets) == 2  # 受信は毎周期
    assert len(manual_items(conn)) == 1
    assert sleeps == []


# --- 感想キャプチャ(digest 記事メッセージへのリプライ。GH#92)---


def make_reply_update(
    text: object, reply_message_id: object, *, update_id: int = 1, from_id: int = OWNER_ID
) -> dict:
    update = make_message_update(text, update_id=update_id, from_id=from_id)
    update["message"]["reply_to_message"] = {"message_id": reply_message_id}
    return update


def add_delivered_item(conn, url: str, *, message_id: int) -> int:
    """配信済み(digest_messages に記事メッセージが台帳登録済み)の item を作る。"""
    item_id = add_item(conn, url)
    digest_id = add_digest(conn, [item_id])
    conn.execute(
        "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (?, ?, ?)",
        (digest_id, item_id, message_id),
    )
    conn.commit()
    return item_id


def test_reply_to_item_message_records_note_not_urls(conn, tmp_path) -> None:
    item_id = add_delivered_item(conn, "https://a/article", message_id=500)
    api = FakeApi(
        [[make_reply_update("これ試したい。https://tool.example と組み合わせると良さそう", 500)]]
    )
    poll_once(conn, make_config(tmp_path), api, logger)

    rows = conn.execute("SELECT * FROM item_notes").fetchall()
    assert len(rows) == 1
    assert rows[0]["item_id"] == item_id
    assert rows[0]["note"].startswith("これ試したい。")
    assert rows[0]["exported_at"] is None  # 朝バッチ export が反映(差分管理)
    assert manual_items(conn) == []  # 感想内の URL は投入しない(感想の一部)
    assert api.sent == [
        (CHAT_ID, "📝 感想を記録しました。明朝の export で Obsidian ノートに反映します")
    ]


def test_reply_to_dig_card_records_note(conn, tmp_path) -> None:
    """深掘り概要カード(dig_results)へのリプライも感想として拾う(GH#105。
    take / 続き要求への分類・ノート還流は GH#106)。"""
    item_id = add_item(conn, "https://a/article")
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, message_id) "
        "VALUES (?, 'note', 'カード', 700)",
        (item_id,),
    )
    conn.commit()
    api = FakeApi([[make_reply_update("判定軸が面白い。もっと掘りたい", 700)]])
    poll_once(conn, make_config(tmp_path), api, logger)

    rows = conn.execute("SELECT * FROM item_notes").fetchall()
    assert len(rows) == 1
    assert rows[0]["item_id"] == item_id
    assert rows[0]["note"] == "判定軸が面白い。もっと掘りたい"
    # 記事メッセージとして送っていない item は Items ノートへの投影の対象外(GH#229)
    assert api.sent == [(CHAT_ID, "📝 感想を記録しました")]


class FakeWorker:
    """AnswerWorker・DigNowWorker・TranslateWorker の代わり(別プロセスを起動しない)。"""

    def __init__(self):
        self.kicks = 0
        self.sweeps = 0
        self.running = False
        self.pending = False

    def kick(self, logger) -> None:
        self.kicks += 1

    def sweep(self, conn, logger) -> None:
        self.sweeps += 1

    def has_pending_while_running(self, conn) -> bool:
        return self.running and self.pending


def add_dig_card(conn, *, message_id: int = 700) -> tuple[int, int]:
    item_id = add_item(conn, f"https://a/dig/{message_id}")
    dig_id = conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, message_id) "
        "VALUES (?, 'note', 'カード', ?)",
        (item_id, message_id),
    ).lastrowid
    conn.commit()
    return item_id, dig_id


def card_reply(text: str, reply_to: int, *, message_id: int = 81, update_id: int = 1) -> dict:
    update = make_reply_update(text, reply_to, update_id=update_id)
    update["message"]["message_id"] = message_id
    return update


def answer_config(tmp_path: Path, cap: int = 20) -> Config:
    return replace(make_config(tmp_path), dig=DigConfig(answer_daily_cap=cap))


def test_card_reply_is_recorded_and_queued_for_answer(conn, tmp_path) -> None:
    # GH#126: カードへのリプライは感想として記録し、質問として台帳に積んで返事を起動する
    item_id, dig_id = add_dig_card(conn)
    api, worker = FakeApi([[card_reply("ユースケースがいまいちわからん", 700)]]), FakeWorker()

    poll_once(conn, answer_config(tmp_path), api, logger, answer_worker=worker)

    note = conn.execute("SELECT item_id, note FROM item_notes").fetchone()
    assert (note["item_id"], note["note"]) == (item_id, "ユースケースがいまいちわからん")
    q = conn.execute("SELECT * FROM dig_questions").fetchone()
    assert (q["dig_result_id"], q["question"], q["question_message_id"], q["status"]) == (
        dig_id,
        "ユースケースがいまいちわからん",
        81,
        "pending",
    )
    assert api.sent == [(CHAT_ID, "📝 記録しました。返事を作っています(数分かかることがあります)")]
    assert worker.kicks == 1


def test_reply_to_answer_continues_the_same_card(conn, tmp_path) -> None:
    item_id, dig_id = add_dig_card(conn)
    conn.execute(
        "INSERT INTO dig_questions (dig_result_id, question, question_message_id, status, "
        "answer, answer_message_id) VALUES (?, '最初', 81, 'answered', '返事', 950)",
        (dig_id,),
    )
    conn.commit()
    api, worker = FakeApi([[card_reply("続けての質問", 950, message_id=82)]]), FakeWorker()

    poll_once(conn, answer_config(tmp_path), api, logger, answer_worker=worker)

    rows = conn.execute("SELECT dig_result_id, question FROM dig_questions ORDER BY id").fetchall()
    assert [(r["dig_result_id"], r["question"]) for r in rows] == [
        (dig_id, "最初"),
        (dig_id, "続けての質問"),
    ]
    assert conn.execute("SELECT item_id FROM item_notes").fetchone()[0] == item_id
    assert worker.kicks == 1


def test_reply_to_failure_notice_is_linked_to_the_failed_question(conn, tmp_path) -> None:
    # GH#236: 失敗の知らせへのリプライだけを、答えられなかった元の質問に結び付ける
    # (返事・カードへのリプライは結び付けない)
    _item_id, dig_id = add_dig_card(conn)
    conn.execute(
        "INSERT INTO dig_questions (dig_result_id, question, question_message_id, status, "
        "answer, answer_message_id) VALUES (?, '答えた質問', 80, 'answered', '返事', 950)",
        (dig_id,),
    )
    failed_id = conn.execute(
        "INSERT INTO dig_questions (dig_result_id, question, question_message_id, status, "
        "error, answer_message_id) VALUES (?, '元の質問', 81, 'failed', 'LLMError: x', 951)",
        (dig_id,),
    ).lastrowid
    conn.commit()
    api = FakeApi(
        [
            [
                card_reply("もう一度", 951, message_id=82, update_id=1),
                card_reply("返事への質問", 950, message_id=83, update_id=2),
                card_reply("カードへの質問", 700, message_id=84, update_id=3),
            ]
        ]
    )

    poll_once(conn, answer_config(tmp_path), api, logger, answer_worker=FakeWorker())

    rows = conn.execute(
        "SELECT question, retry_of FROM dig_questions WHERE question_message_id >= 82 ORDER BY id"
    ).fetchall()
    assert [(r["question"], r["retry_of"]) for r in rows] == [
        ("もう一度", failed_id),
        ("返事への質問", None),
        ("カードへの質問", None),
    ]


def test_card_reply_over_daily_cap_is_recorded_only(conn, tmp_path) -> None:
    _item_id, dig_id = add_dig_card(conn)
    conn.execute(
        "INSERT INTO dig_questions (dig_result_id, question, question_message_id) "
        "VALUES (?, '今日の 1 件目', 80)",
        (dig_id,),
    )
    conn.commit()
    api, worker = FakeApi([[card_reply("2 件目", 700)]]), FakeWorker()

    poll_once(conn, answer_config(tmp_path, cap=1), api, logger, answer_worker=worker)

    assert conn.execute("SELECT count(*) FROM dig_questions").fetchone()[0] == 1
    assert conn.execute("SELECT note FROM item_notes").fetchone()[0] == "2 件目"
    assert api.sent == [
        (CHAT_ID, "📝 記録しました。今日の返事の上限(1 件)に達したため、返事は作りません")
    ]
    assert worker.kicks == 0


@pytest.mark.parametrize(
    ("earlier_created_at", "accepted"),
    [
        ("2026-10-17T14:59:59Z", True),  # JST 10/17 23:59:59 = 前日分は数えない
        ("2026-10-17T15:00:00Z", False),  # JST 10/18 00:00:00 = 当日分
    ],
)
def test_daily_cap_counts_by_jst_day(conn, tmp_path, earlier_created_at, accepted) -> None:
    _item_id, dig_id = add_dig_card(conn)
    conn.execute(
        "INSERT INTO dig_questions (dig_result_id, question, question_message_id, created_at) "
        "VALUES (?, '先の質問', 80, ?)",
        (dig_id, earlier_created_at),
    )
    api, worker = FakeApi([[card_reply("次の質問", 700)]]), FakeWorker()
    now = datetime(2026, 10, 18, 0, 0, 30, tzinfo=JST)

    poll_once(
        conn,
        answer_config(tmp_path, cap=1),
        api,
        logger,
        now_fn=lambda: now,
        answer_worker=worker,
    )

    count = conn.execute("SELECT count(*) FROM dig_questions").fetchone()[0]
    assert count == (2 if accepted else 1)
    assert worker.kicks == (1 if accepted else 0)


def test_note_and_question_are_recorded_together(conn, tmp_path, monkeypatch) -> None:
    # 台帳に積めなかったら感想も残さない(再配達で感想だけ二重にならない)。積めなかったのが
    # ロック競合なら offset を進めず、Telegram が再配達した同じ update で両方を記帳する(GH#181)
    _item_id, _dig_id = add_dig_card(conn)
    api, worker = RedeliveringApi([card_reply("質問", 700)]), FakeWorker()
    config = answer_config(tmp_path)
    real_enqueue_question = dig_answer.enqueue_question

    def locked_once(*args, **kwargs):
        monkeypatch.setattr(dig_answer, "enqueue_question", real_enqueue_question)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(dig_answer, "enqueue_question", locked_once)

    with pytest.raises(sqlite3.OperationalError, match="locked"):  # run_poller が待って再開する
        poll_once(conn, config, api, logger, answer_worker=worker)
    assert conn.execute("SELECT count(*) FROM item_notes").fetchone()[0] == 0
    assert saved_offset(conn) is None  # offset を進めない
    assert api.sent == []

    poll_once(conn, config, api, logger, answer_worker=worker)
    assert api.offsets == [None, None]  # 同じ offset で取り直した = 再配達
    assert conn.execute("SELECT count(*) FROM item_notes").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM dig_questions").fetchone()[0] == 1
    assert api.sent == [(CHAT_ID, "📝 記録しました。返事を作っています(数分かかることがあります)")]
    assert worker.kicks == 1
    assert saved_offset(conn) == "2"


@pytest.mark.parametrize(
    ("delivered", "projected"),
    [
        ("article", True),  # 記事メッセージとして送った item = 追いパスが Items ノートへ投影する
        ("superseded", True),  # --force の置換で外れた記事も、前の世代の行で投影する(GH#190)
        ("bookmark_section", False),  # 🔖 保存節にだけ載った X ブックマーク = 投影の対象外
    ],
)
def test_card_reply_with_answers_disabled_is_note_only(
    conn, tmp_path, delivered, projected
) -> None:
    # GH#229: Obsidian への反映は、翌朝の export が実際に感想を投影する item のときだけ案内する
    item_id, _dig_id = add_dig_card(conn)
    if delivered == "bookmark_section":
        digest_id = add_digest(conn, [], bookmark_item_ids=[item_id])
        conn.execute(  # 保存節はヘッダメッセージに載る(記事の行は無い)
            "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (?, NULL, 500)",
            (digest_id,),
        )
    else:
        # 置換で外れた記事は今の台帳(item_ids)に無く、印を付けた前の世代の行だけが残る
        digest_id = add_digest(conn, [item_id] if delivered == "article" else [])
        conn.execute(
            "INSERT INTO digest_messages (digest_id, item_id, message_id, superseded_at) "
            "VALUES (?, ?, 501, ?)",
            (digest_id, item_id, None if delivered == "article" else "2026-10-20T00:00:00Z"),
        )
    conn.commit()
    api, worker = FakeApi([[card_reply("カードへの感想", 700)]]), FakeWorker()
    config = replace(
        answer_config(tmp_path, cap=0),
        obsidian=ObsidianConfig(vault_path=str(tmp_path / "vault")),
    )

    poll_once(conn, config, api, logger, answer_worker=worker)

    assert conn.execute("SELECT count(*) FROM dig_questions").fetchone()[0] == 0
    assert conn.execute("SELECT item_id FROM item_notes").fetchone()[0] == item_id
    notice = (
        "📝 感想を記録しました。明朝の export で Obsidian ノートに反映します"
        if projected
        else "📝 感想を記録しました"
    )
    assert api.sent == [(CHAT_ID, notice)]
    assert worker.kicks == 0

    # 案内は翌朝の export の投影と一致する(対象外の感想は item_notes に残るだけ)
    export_pending_notes(conn, config, logger)
    items_dir = tmp_path / "vault" / config.obsidian.folder / "Items"
    notes = [p for p in items_dir.glob("*.md") if "カードへの感想" in p.read_text()]
    assert len(notes) == (1 if projected else 0)
    exported_at = conn.execute("SELECT exported_at FROM item_notes").fetchone()[0]
    assert (exported_at is not None) == projected


def test_redelivered_card_reply_is_not_queued_twice(conn, tmp_path, monkeypatch) -> None:
    # 台帳に積んだ後、offset を保存する前に止まると同じ update が再配達される
    _item_id, _dig_id = add_dig_card(conn)
    api, worker = RedeliveringApi([card_reply("質問", 700)]), FakeWorker()
    config = answer_config(tmp_path)
    stop_before_saving_offset(monkeypatch)

    with pytest.raises(_Stopped):
        poll_once(conn, config, api, logger, answer_worker=worker)
    poll_once(conn, config, api, logger, answer_worker=worker)  # 再起動の後

    assert api.offsets == [None, None]  # 同じ update が再配達された
    assert conn.execute("SELECT count(*) FROM dig_questions").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM item_notes").fetchone()[0] == 1
    assert len(api.sent) == 1
    assert worker.kicks == 1
    assert saved_offset(conn) == "2"


@pytest.mark.parametrize("cap", [0, 1])  # 返事をしない設定 / 今日の上限に達した
def test_redelivered_card_reply_recorded_only_is_not_noted_twice(
    conn, tmp_path, monkeypatch, cap
) -> None:
    # GH#193: 質問として受け付けなかった感想は台帳(dig_questions)に無い。感想の記帳そのもので
    # 再配達を見分け、感想を二重にしない
    _item_id, dig_id = add_dig_card(conn)
    if cap:
        conn.execute(
            "INSERT INTO dig_questions (dig_result_id, question, question_message_id) "
            "VALUES (?, '今日の 1 件目', 80)",
            (dig_id,),
        )
    api, worker = RedeliveringApi([card_reply("感想", 700)]), FakeWorker()
    config = answer_config(tmp_path, cap=cap)
    stop_before_saving_offset(monkeypatch)

    with pytest.raises(_Stopped):
        poll_once(conn, config, api, logger, answer_worker=worker)
    poll_once(conn, config, api, logger, answer_worker=worker)  # 再起動の後

    assert api.offsets == [None, None]
    assert conn.execute("SELECT count(*) FROM item_notes").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM dig_questions").fetchone()[0] == cap
    assert len(api.sent) == 1
    assert worker.kicks == 0
    assert saved_offset(conn) == "2"


@pytest.mark.parametrize("fail_updates", [False, True])
def test_run_poller_sweeps_answers_each_cycle(conn, tmp_path, fail_updates) -> None:
    # 受信が失敗する周期でも見回る(終わった子の回収・起動し直しを止めない)
    class FailingApi(FakeApi):
        def get_updates(self, offset):
            raise DeliveryError("接続失敗")

    worker = FakeWorker()
    dig_now_worker = FakeWorker()  # 今すぐの深掘り(GH#388)も同じく見回る
    translate_worker = FakeWorker()  # 記事の和訳(GH#719)も
    calls = {"n": 0}

    def should_stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 2  # 2周で停止

    run_poller(
        conn,
        make_config(tmp_path),
        FailingApi() if fail_updates else FakeApi(),
        logger,
        sleep=lambda _s: None,
        should_stop=should_stop,
        answer_worker=worker,
        dig_now_worker=dig_now_worker,
        translate_worker=translate_worker,
    )
    assert worker.sweeps == 2
    assert dig_now_worker.sweeps == 2
    assert translate_worker.sweeps == 2


@pytest.mark.parametrize("active_worker", ["answer", "dig-now", "translate"])
@pytest.mark.parametrize(
    "running,pending,expected",
    [
        (True, True, 5),
        (True, False, LONG_POLL_S),
        (False, True, LONG_POLL_S),
    ],
)
def test_run_poller_shortens_wait_only_for_running_worker_with_pending_work(
    conn,
    tmp_path,
    active_worker,
    running,
    pending,
    expected,
) -> None:
    class TimeoutApi(FakeApi):
        def __init__(self):
            super().__init__()
            self.timeouts = []

        def get_updates(self, offset, *, timeout=LONG_POLL_S):
            self.timeouts.append(timeout)
            return super().get_updates(offset)

    api = TimeoutApi()
    workers = {name: FakeWorker() for name in ("answer", "dig-now", "translate")}
    worker = workers[active_worker]
    worker.running = running
    worker.pending = pending
    calls = 0

    def should_stop() -> bool:
        nonlocal calls
        calls += 1
        return calls > 1

    run_poller(
        conn,
        make_config(tmp_path),
        api,
        logger,
        should_stop=should_stop,
        answer_worker=workers["answer"],
        dig_now_worker=workers["dig-now"],
        translate_worker=workers["translate"],
    )
    assert api.timeouts == [expected]


SWEEP_NAMES = {
    "answer": "質問への返事の見回り",
    "dig-now": "今すぐの深掘りの見回り",
    "translate": "記事の和訳の見回り",
}


class BrokenWorker(FakeWorker):
    def __init__(self, error: Exception):
        super().__init__()
        self.error = error

    def sweep(self, conn, logger) -> None:
        super().sweep(conn, logger)
        raise self.error


@pytest.mark.parametrize("broken", list(SWEEP_NAMES))
def test_run_poller_survives_unexpected_sweep_failure(
    conn, tmp_path, monkeypatch, caplog, broken
) -> None:
    # GH#743: 子の見回り 1 つの想定外の例外で、ほかの見回り・内蔵タイマー・受信を止めない
    from app.delivery import poller
    from app.delivery.surveys import timer_failures

    now = datetime(2026, 12, 23, 10, 0, tzinfo=JST)
    timers: list[datetime] = []
    monkeypatch.setattr(poller, "run_due_timers", lambda *args, **kwargs: timers.append(args[4]))
    workers = {name: FakeWorker() for name in SWEEP_NAMES}
    workers[broken] = BrokenWorker(KeyError("SECRET-BODY"))
    api = FakeApi([[make_message_update("https://example.com/a")]])
    clocks = [0.0, 1.0, poller.TIMER_RETRY_S - 1.0]  # 3 周とも、試し直すまでの間隔の中
    elapsed = {"now": 0.0}

    def should_stop() -> bool:
        if not clocks:
            return True
        elapsed["now"] = clocks.pop(0)
        return False

    with caplog.at_level(logging.ERROR, logger=logger.name):
        run_poller(
            conn,
            make_config(tmp_path),
            api,
            logger,
            sleep=lambda s: pytest.fail("待たずに受信を続ける"),
            should_stop=should_stop,
            now_fn=lambda: now,
            clock=lambda: elapsed["now"],
            answer_worker=workers["answer"],
            dig_now_worker=workers["dig-now"],
            translate_worker=workers["translate"],
        )

    assert {name: worker.sweeps for name, worker in workers.items()} == {
        name: 1 if name == broken else 3 for name in SWEEP_NAMES
    }
    assert len(timers) == len(api.offsets) == 3
    assert len(manual_items(conn)) == 1
    assert timer_failures(conn) == {SWEEP_NAMES[broken]: now}  # 翌朝の知らせと doctor #8 が読む
    errors = [record.getMessage() for record in caplog.records]
    assert len(errors) == 1
    assert SWEEP_NAMES[broken] in errors[0] and "KeyError (app/delivery/" in errors[0]
    assert "SECRET-BODY" not in caplog.text


def test_run_poller_retries_failed_sweep_after_interval(conn, tmp_path) -> None:
    from app.delivery.poller import TIMER_RETRY_S

    class OnceBrokenWorker(FakeWorker):
        def sweep(self, conn, logger) -> None:
            super().sweep(conn, logger)
            if self.sweeps == 1:
                raise KeyError("title")

    worker = OnceBrokenWorker()
    clocks = [0.0, TIMER_RETRY_S, TIMER_RETRY_S + 1.0]
    elapsed = {"now": 0.0}
    sweeps = []

    def should_stop() -> bool:
        sweeps.append(worker.sweeps)
        if not clocks:
            return True
        elapsed["now"] = clocks.pop(0)
        return False

    run_poller(
        conn,
        make_config(tmp_path),
        FakeApi(),
        logger,
        should_stop=should_stop,
        clock=lambda: elapsed["now"],
        answer_worker=worker,
        dig_now_worker=FakeWorker(),
        translate_worker=FakeWorker(),
    )
    assert sweeps == [0, 1, 2, 3]  # 間隔が過ぎたら試し直し、成功した後は毎周期に戻る


@pytest.mark.parametrize("broken", list(SWEEP_NAMES))
def test_run_poller_sweep_db_error_boundary(conn, tmp_path, broken) -> None:
    # GH#743: ロック競合は今までどおり 30 秒待って次の周期で見回り、恒久的な DB エラーは落とす
    from app.delivery.surveys import timer_failures

    def run(error: Exception, api: FakeApi, sleeps: list[float]) -> FakeWorker:
        workers = {name: FakeWorker() for name in SWEEP_NAMES}
        workers[broken] = BrokenWorker(error)
        cycles = {"n": 0}

        def should_stop() -> bool:
            cycles["n"] += 1
            return cycles["n"] > 2

        run_poller(
            conn,
            make_config(tmp_path),
            api,
            logger,
            sleep=sleeps.append,
            should_stop=should_stop,
            clock=lambda: 0.0,
            answer_worker=workers["answer"],
            dig_now_worker=workers["dig-now"],
            translate_worker=workers["translate"],
        )
        return workers[broken]

    api, sleeps = FakeApi(), []
    worker = run(sqlite3.OperationalError("database is locked"), api, sleeps)
    assert worker.sweeps == 2 and sleeps == [RECONNECT_BACKOFF_S] * 2
    assert api.offsets == []
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        run(sqlite3.OperationalError("no such table: dig_queue"), api, sleeps)
    assert api.offsets == []
    assert timer_failures(conn) == {}


@pytest.mark.parametrize(
    "error", [sqlite3.OperationalError("database is locked"), KeyError("title")]
)
def test_run_poller_uses_normal_wait_when_pending_check_fails(conn, tmp_path, error) -> None:
    class FailingWorker(FakeWorker):
        def has_pending_while_running(self, conn):
            raise error

    worker = FailingWorker()
    api = FakeApi()
    run_poller(
        conn,
        make_config(tmp_path),
        api,
        logger,
        should_stop=lambda: bool(api.offsets),
        answer_worker=worker,
        dig_now_worker=FakeWorker(),
    )
    assert api.offsets == [None]


def test_run_poller_retries_reception_after_short_wait_failure(conn, tmp_path) -> None:
    class FailingApi(FakeApi):
        def __init__(self):
            super().__init__()
            self.timeouts = []

        def get_updates(self, offset, *, timeout=LONG_POLL_S):
            self.timeouts.append(timeout)
            if len(self.timeouts) == 1:
                raise DeliveryError("接続失敗")
            return super().get_updates(offset)

    api = FailingApi()
    worker = FakeWorker()
    worker.running = True
    worker.pending = True
    calls = 0
    sleeps = []

    def should_stop() -> bool:
        nonlocal calls
        calls += 1
        return calls > 2

    run_poller(
        conn,
        make_config(tmp_path),
        api,
        logger,
        should_stop=should_stop,
        sleep=sleeps.append,
        answer_worker=worker,
        dig_now_worker=FakeWorker(),
    )
    assert api.timeouts == [5, 5]
    assert worker.sweeps == 2
    assert sleeps == [RECONNECT_BACKOFF_S]


def test_reply_outside_item_ledger_falls_back_to_url_flow(conn, tmp_path) -> None:
    # 送信済みのダイジェストが無い(この digest は送信前)ので、残す先が無い(GH#844)
    item_id = add_item(conn, "https://a/article")
    digest_id = add_digest(conn, [item_id])
    conn.execute(  # ヘッダメッセージ(item_id IS NULL)
        "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (?, NULL, 400)",
        (digest_id,),
    )
    conn.commit()
    api = FakeApi(
        [
            [
                make_reply_update("感想のつもり", 999, update_id=1),  # 台帳に無い message_id
                make_reply_update("   ", 400, update_id=2),  # 空白のみ → 従来フロー
                make_reply_update("https://example.com/a", 999, update_id=3),  # 台帳外 + URL
            ]
        ]
    )
    poll_once(conn, make_config(tmp_path), api, logger)

    assert conn.execute("SELECT count(*) FROM item_notes").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM digest_notes").fetchone()[0] == 0
    assert api.sent[0] == (CHAT_ID, NO_URL_GUIDE)
    assert api.sent[1] == (CHAT_ID, NO_URL_GUIDE)
    assert len(manual_items(conn)) == 1  # 台帳外へのリプライは URL 投入として扱う


def test_reply_with_malformed_reply_to_is_url_flow(conn, tmp_path) -> None:
    # 外部 API 由来のネスト値は形を仮定しない(型不正は「記事へのリプライでない」扱い)。
    # 台帳側に一致しうる行(500・1)を用意し、型不正が「たまたま不一致」でなく
    # 型検査で弾かれていることを確認する
    add_delivered_item(conn, "https://a/article", message_id=500)
    second = add_item(conn, "https://a/second")
    conn.execute(  # 同一 digest に2本目の記事メッセージ(message_id=1)を台帳登録
        "INSERT INTO digest_messages (digest_id, item_id, message_id) "
        "SELECT digest_id, ?, 1 FROM digest_messages LIMIT 1",
        (second,),
    )
    conn.commit()
    api = FakeApi(
        [
            [
                make_reply_update(
                    "感想テキスト", "500", update_id=1
                ),  # 文字列(SQLite 型親和で一致しうる)
                # bool は int の派生型で ID 1 に一致しうる(Codex should)。素通りさせない
                make_reply_update("感想テキスト", True, update_id=2),
            ]
        ]
    )
    poll_once(conn, make_config(tmp_path), api, logger)

    assert conn.execute("SELECT count(*) FROM item_notes").fetchone()[0] == 0
    assert api.sent == [(CHAT_ID, NO_URL_GUIDE), (CHAT_ID, NO_URL_GUIDE)]


@pytest.mark.parametrize("chat", [{"id": CHAT_ID + 1}, {"id": str(CHAT_ID)}, {}, "broken"])
def test_message_outside_the_delivery_chat_is_dropped(conn, tmp_path, caplog, chat) -> None:
    # 本人の発言でも、設定した配信先の chat でなければ、感想・URL のどちらも受け付けず返信もしない
    add_delivered_item(conn, "https://a/article", message_id=500)
    updates = [
        make_reply_update("別の chat での感想", 500, update_id=1),
        make_reply_update("別の chat から https://example.com/g", 500, update_id=2),
        make_message_update("https://example.com/h", update_id=3),
    ]
    for update in updates:
        update["message"]["chat"] = chat
    api = FakeApi([updates])
    with caplog.at_level("WARNING"):
        poll_once(conn, make_config(tmp_path), api, logger)

    assert conn.execute("SELECT count(*) FROM item_notes").fetchone()[0] == 0
    assert manual_items(conn) == []
    assert api.sent == []
    assert caplog.messages == ["配信先でない chat の message を破棄"] * 3
    assert saved_offset(conn) == "4"  # 破棄しても先へ進む


def test_boolean_chat_id_is_not_the_delivery_chat(conn, tmp_path) -> None:
    # True は 1 と等しいので、型まで見ないと、番号が 1 の配信先と取り違える
    config = make_config(tmp_path)
    config = replace(config, telegram=replace(config.telegram, owner_chat_id=1))
    update = make_message_update("https://example.com/h", update_id=3)
    for chat_id, count in ((True, 0), (1, 1)):
        update["message"]["chat"] = {"id": chat_id}
        api = FakeApi([[update]])
        poll_once(conn, config, api, logger)
        assert (len(manual_items(conn)), len(api.sent)) == (count, count)


def big_updates(count: int, size: int) -> list[dict]:
    """1 件あたり size 文字ほどの、処理しない種類の update。"""
    return [{"update_id": n, "poll": {"id": "x" * size}} for n in range(1, count + 1)]


def telegram_server(
    updates: list[dict], seen: list[dict], *, broken: list[bytes] | None = None
) -> TelegramApi:
    """offset と limit を Telegram と同じに扱い、本文を少しずつ送る、HTTP の応答まで通す API。

    broken は、先に返す応答の本文(エラーの応答など)。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        query = dict(httpx.QueryParams(request.content.decode()))
        seen.append({**query, "read": request.extensions["timeout"]["read"]})
        if broken:
            body = broken.pop(0)
        else:
            waiting = [u for u in updates if u["update_id"] >= int(query.get("offset", 0))]
            result = waiting[: int(query.get("limit", 100))]
            body = json.dumps({"ok": True, "result": result}).encode()
        parts = (body[i : i + 100] for i in range(0, len(body), 100))
        return httpx.Response(200, content=parts)

    return TelegramApi("tok", transport=httpx.MockTransport(handler), sleep=lambda _s: None)


def test_oversized_response_is_received_one_by_one(conn, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.http.MAX_RESPONSE_BYTES", 1000)
    seen: list[dict] = []
    poller._save_offset(conn, 1)
    api = telegram_server(big_updates(3, 400), seen)
    succeeded: list[int] = []
    for _ in range(3):
        poll_once(
            conn,
            make_config(tmp_path),
            api,
            logger,
            on_get_updates_success=lambda: succeeded.append(1),
        )
    # 3 件は上限を超えるので 1 件だけ取り直し、残りの 2 件は次の周期でまとめて受け取る
    assert [(q.get("offset"), q.get("limit")) for q in seen] == [
        ("1", None),
        ("1", "1"),
        ("2", None),
        ("4", None),
    ]
    assert saved_offset(conn) == "4"
    assert len(succeeded) == 3
    assert conn.execute("SELECT count(*) FROM failed_updates").fetchone()[0] == 0


@pytest.mark.parametrize("offset", [None, 5, 7])
def test_single_oversized_update_is_recorded_and_skipped(
    conn, tmp_path, monkeypatch, offset
) -> None:
    # 記録する番号は応答の先頭から読む。初回(offset なし)でも、番号が飛んでいても、1 回で次へ進む
    monkeypatch.setattr("app.http.MAX_RESPONSE_BYTES", 1000)
    after = make_message_update("https://example.com/after", update_id=8)
    if offset is not None:
        poller._save_offset(conn, offset)
    api = telegram_server([{"update_id": 7, "poll": {"id": "x" * 2000}}, after], [])
    replies: list[str] = []
    monkeypatch.setattr(api, "send_message", lambda _chat, text, **_kw: replies.append(text) or 1)

    assert poll_once(conn, make_config(tmp_path), api, logger) == 0
    assert saved_offset(conn) == "8"
    row = conn.execute("SELECT * FROM failed_updates").fetchone()
    assert (row["update_id"], row["update_kind"]) == (7, "other")
    assert (row["error_class"], row["failure_path"]) == ("OversizedResponseError", "permanent")
    assert poll_once(conn, make_config(tmp_path), api, logger) == 1  # 次の message は受け取れる
    assert saved_offset(conn) == "9"
    assert len(manual_items(conn)) == 1 and len(replies) == 1
    assert conn.execute("SELECT count(*) FROM failed_updates").fetchone()[0] == 1


@pytest.mark.parametrize(
    "head",
    [
        b'{"ok":false,"error_code":500,"description":"',
        b'{"ok":false,"result":[{"update_id":7,"x":"',
        b'{"ok":true,"result":[{"message":{},"update_id":7,"x":"',
        b'{"ok":true,"result":[],"x":[{"update_id":7,"y":"',
        b'<html>{"ok":true,"result":[{"update_id":7,"x":"',
    ],
)
def test_oversized_response_without_a_readable_update_id_changes_nothing(
    conn, tmp_path, monkeypatch, head
) -> None:
    # どの update を飛ばすかが決まらない応答では、受信位置も失敗の記録も変えない(待つ分を失わない)
    monkeypatch.setattr("app.http.MAX_RESPONSE_BYTES", 1000)
    waiting = make_message_update("https://example.com/waiting", update_id=7)
    poller._save_offset(conn, 7)
    api = telegram_server([waiting], [], broken=[head + b"x" * 2000] * 2)
    monkeypatch.setattr(api, "send_message", lambda _chat, _text, **_kw: 1)
    succeeded: list[int] = []

    def poll() -> int:
        return poll_once(
            conn,
            make_config(tmp_path),
            api,
            logger,
            on_get_updates_success=lambda: succeeded.append(1),
        )

    with pytest.raises(DeliveryError):  # run_poller が待ってから、同じ所から受け取り直す
        poll()
    assert saved_offset(conn) == "7"
    assert succeeded == []
    assert conn.execute("SELECT count(*) FROM failed_updates").fetchone()[0] == 0
    assert poll() == 1
    assert len(manual_items(conn)) == 1


def test_oversized_response_is_retried_with_the_same_timeout(conn, tmp_path, monkeypatch) -> None:
    # 子に未処理の仕事が残る周期の短い待ちは、取り直しでも保つ
    monkeypatch.setattr("app.http.MAX_RESPONSE_BYTES", 1000)
    seen: list[dict] = []
    api = telegram_server(big_updates(3, 400), seen)
    poll_once(conn, make_config(tmp_path), api, logger, poll_timeout_s=poller.SHORT_POLL_S)
    assert [(q["timeout"], q["read"], q.get("limit")) for q in seen] == [
        ("5", 15, None),
        ("5", 15, "1"),
    ]


def test_reply_to_header_records_digest_note(conn, tmp_path) -> None:
    # GH#96: ヘッダ(item_id IS NULL)へのリプライは日次感想として digest_notes へ
    item_id = add_item(conn, "https://a/article")
    digest_id = add_digest(conn, [item_id])
    conn.execute(
        "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (?, NULL, 400)",
        (digest_id,),
    )
    conn.commit()
    api = FakeApi([[make_reply_update("今日は全体的にツール寄りで良かった", 400)]])
    poll_once(conn, make_config(tmp_path), api, logger)

    rows = conn.execute("SELECT * FROM digest_notes").fetchall()
    assert len(rows) == 1
    assert rows[0]["digest_id"] == digest_id
    assert rows[0]["note"] == "今日は全体的にツール寄りで良かった"
    assert rows[0]["exported_at"] is None
    assert conn.execute("SELECT count(*) FROM item_notes").fetchone()[0] == 0
    assert manual_items(conn) == []  # URL フローに落ちない
    assert api.sent == [
        (
            CHAT_ID,
            "📝 ダイジェストへの感想を記録しました。明朝の export で Daily ノートに反映します",
        )
    ]


def test_reply_to_message_replaced_by_force_records_note(conn, tmp_path) -> None:
    # GH#190: --force の置換と送り直しの後も、Telegram に残る前のメッセージへのリプライを
    # 感想として記録する。再選抜で外れた記事(dropped)も、その記事の感想になる
    from app.config import DigestConfig
    from app.delivery.telegram import deliver_digest
    from app.digest import generate_digest
    from tests.test_delivery import ApiRecorder
    from tests.test_ranking import add_analyzed

    kept = add_analyzed(conn, "https://a/kept", relevance=90)
    dropped = add_analyzed(conn, "https://a/dropped", relevance=80)
    config = replace(make_config(tmp_path), digest=DigestConfig(max_items=2))
    digest_id = generate_digest(conn, config, logger)
    recorder = ApiRecorder()  # message_id はヘッダ 101・kept 102・dropped 103 の順
    deliver_digest(conn, config, recorder.api(), digest_id, logger)

    narrowed = replace(config, digest=DigestConfig(max_items=1))
    assert generate_digest(conn, narrowed, logger, force=True) == digest_id
    row = conn.execute("SELECT item_ids FROM digests").fetchone()
    assert json.loads(row["item_ids"]) == [kept]  # dropped は再選抜で外れた
    deliver_digest(conn, narrowed, recorder.api(), digest_id, logger)  # 104・105 を送り直す

    api = FakeApi(
        [
            [
                make_reply_update("外れた記事への感想", 103, update_id=1),
                make_reply_update("置換の前のヘッダへの感想", 101, update_id=2),
                make_reply_update("送り直した記事への感想", 105, update_id=3),
            ]
        ]
    )
    poll_once(conn, config, api, logger)

    notes = conn.execute("SELECT item_id, note FROM item_notes ORDER BY id").fetchall()
    assert [tuple(r) for r in notes] == [
        (dropped, "外れた記事への感想"),
        (kept, "送り直した記事への感想"),
    ]
    digest_notes = conn.execute("SELECT digest_id, note FROM digest_notes").fetchall()
    assert [tuple(r) for r in digest_notes] == [(digest_id, "置換の前のヘッダへの感想")]
    assert all(text != NO_URL_GUIDE for _, text in api.sent)  # URL 投入へ落ちない
    assert manual_items(conn) == []


@pytest.mark.parametrize("table", ["item_notes", "digest_notes"])  # 記事への感想 / 日次感想
def test_redelivered_note_is_recorded_once(conn, tmp_path, monkeypatch, table) -> None:
    # GH#193: 感想を記帳した後、offset を保存する前に止まると同じ update が再配達される。
    # 同じリプライ(chat_id と message_id)は 1 回だけ記帳し、知らせも二重にしない。
    # 別のリプライは同じ文面でも別の感想として記帳する
    item_id = add_item(conn, "https://a/article")
    digest_id = add_digest(conn, [item_id])
    conn.execute(
        "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (?, ?, 500)",
        (digest_id, item_id if table == "item_notes" else None),
    )
    first = make_reply_update("同じ文面", 500, update_id=9)
    first["message"]["message_id"] = 31
    second = make_reply_update("同じ文面", 500, update_id=10)
    second["message"]["message_id"] = 32
    api = RedeliveringApi([first, second])
    stop_before_saving_offset(monkeypatch)

    with pytest.raises(_Stopped):
        poll_once(conn, make_config(tmp_path), api, logger)
    poll_once(conn, make_config(tmp_path), api, logger)  # 再起動の後

    assert api.offsets == [None, None]  # first が再配達された
    rows = conn.execute(f"SELECT note, chat_id, message_id FROM {table} ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("同じ文面", CHAT_ID, 31), ("同じ文面", CHAT_ID, 32)]
    assert len(api.sent) == 2  # first と second に 1 回ずつ
    assert saved_offset(conn) == "11"


# --- 未消化一覧へのリプライ = 深掘り指定(GH#104) ---

BACKLOG_MSG_ID = 640


def add_dig_candidate(conn, url: str, *, backlog_message_id: int = BACKLOG_MSG_ID) -> int:
    """未消化候補(🔖 reaction 済み)と一覧メッセージの台帳行を作る。"""
    item_id = add_item(conn, url)
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('reaction', ?, 'dig', '2026-07-19')",
        (item_id,),
    )
    conn.execute(
        "INSERT OR IGNORE INTO dig_backlog_messages (message_id, sent_date) "
        "VALUES (?, '2026-07-19')",
        (backlog_message_id,),
    )
    return item_id


def test_dig_reply_registers_request_with_angle(conn, tmp_path) -> None:
    item = add_dig_candidate(conn, "https://a/1")
    api = FakeApi([[make_reply_update(f"{item} を承認フローの観点で", BACKLOG_MSG_ID)]])

    poll_once(conn, make_config(tmp_path), api, logger)

    row = conn.execute("SELECT * FROM dig_queue WHERE item_id = ?", (item,)).fetchone()
    assert (row["status"], row["source"], row["angle"]) == (
        "queued",
        "request",
        "承認フローの観点で",
    )
    assert row["requested_at"] is not None
    assert api.sent == [(CHAT_ID, f"🔍 {item} を登録しました(観点: 承認フローの観点で)")]


def test_dig_reply_pass_and_request_combined(conn, tmp_path) -> None:
    first = add_dig_candidate(conn, "https://a/1")
    second = add_dig_candidate(conn, "https://a/2")
    api = FakeApi([[make_reply_update(f"{first} はパス、あと {second} も", BACKLOG_MSG_ID)]])

    poll_once(conn, make_config(tmp_path), api, logger)

    statuses = {
        row["item_id"]: row["status"]
        for row in conn.execute("SELECT item_id, status FROM dig_queue")
    }
    assert statuses == {first: "passed", second: "queued"}
    text = api.sent[0][1]
    assert f"⏭️ {first} を深掘り対象から外しました" in text
    assert f"🔍 {second} を登録しました(観点なし)" in text


def test_dig_reply_failed_midway_applies_nothing_until_redelivered(
    conn, tmp_path, monkeypatch
) -> None:
    # GH#181: 2 件目の反映がロック競合で失敗したら 1 件目も戻し、再配達で全部を 1 回で反映する
    # (反映済みの 1 件目をやり直して requested_at を動かすと、生成中の深掘りの
    # compare-and-set が外れて同じ依頼を翌朝も掘ってしまう)。リプライの記帳も一緒に戻し、
    # 再配達を反映済みとして捨てない(GH#335)
    first = add_dig_candidate(conn, "https://a/1")
    second = add_dig_candidate(conn, "https://a/2")
    update = make_reply_update(f"{first} を観点Aで、{second} も", BACKLOG_MSG_ID)
    update["message"]["message_id"] = 31
    api = RedeliveringApi([update])
    real_apply_instructions = poller_messages.apply_instructions

    def locked_at_second(conn, instructions):
        monkeypatch.setattr(poller_messages, "apply_instructions", real_apply_instructions)
        real_apply_instructions(conn, instructions[:1])
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(poller_messages, "apply_instructions", locked_at_second)

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        poll_once(conn, make_config(tmp_path), api, logger)
    assert conn.execute("SELECT count(*) FROM dig_queue").fetchone()[0] == 0  # 1 件目も戻した
    assert conn.execute("SELECT count(*) FROM dig_backlog_replies").fetchone()[0] == 0
    assert saved_offset(conn) is None
    assert api.sent == []

    poll_once(conn, make_config(tmp_path), api, logger)  # 再配達
    rows = conn.execute("SELECT item_id, status, angle FROM dig_queue ORDER BY item_id").fetchall()
    assert [tuple(r) for r in rows] == [(first, "queued", "観点Aで"), (second, "queued", None)]
    assert len(api.sent) == 1
    assert saved_offset(conn) == "2"


def test_redelivered_dig_reply_is_applied_once(conn, tmp_path, monkeypatch) -> None:
    # GH#335: 指定を反映した後、offset を保存する前に止まると同じ update が再配達される。
    # 同じリプライ(chat_id と message_id)は 1 回だけ反映し、確認の返信も二重にしない
    # (やり直すと requested_at が動き、掘り終えた done の行も queued に戻る)。
    # 本人が別のメッセージで同じ指定をし直したときは、新しい指定として受け付ける
    item = add_dig_candidate(conn, "https://a/1")
    first = make_reply_update(f"{item} を観点Aで", BACKLOG_MSG_ID, update_id=9)
    first["message"]["message_id"] = 31
    api = RedeliveringApi([first])
    stop_before_saving_offset(monkeypatch)

    with pytest.raises(_Stopped):
        poll_once(conn, make_config(tmp_path), api, logger)
    # 再起動までの間に朝の深掘りが掘り終えた
    conn.execute(
        "UPDATE dig_queue SET status = 'done', requested_at = '2026-07-19T00:00:00Z' "
        "WHERE item_id = ?",
        (item,),
    )
    poll_once(conn, make_config(tmp_path), api, logger)  # 再起動の後

    assert api.offsets == [None, None]  # first が再配達された
    row = conn.execute("SELECT * FROM dig_queue WHERE item_id = ?", (item,)).fetchone()
    assert (row["status"], row["requested_at"], row["angle"]) == (
        "done",
        "2026-07-19T00:00:00Z",
        "観点Aで",
    )
    assert api.sent == [(CHAT_ID, f"🔍 {item} を登録しました(観点: 観点Aで)")]
    assert saved_offset(conn) == "10"

    again = make_reply_update(f"{item} を観点Aで", BACKLOG_MSG_ID, update_id=10)
    again["message"]["message_id"] = 32
    poll_once(conn, make_config(tmp_path), RedeliveringApi([again]), logger)

    row = conn.execute("SELECT * FROM dig_queue WHERE item_id = ?", (item,)).fetchone()
    assert row["status"] == "queued"
    assert row["requested_at"] != "2026-07-19T00:00:00Z"
    ledger = conn.execute(
        "SELECT chat_id, message_id FROM dig_backlog_replies ORDER BY message_id"
    ).fetchall()
    assert [tuple(r) for r in ledger] == [(CHAT_ID, 31), (CHAT_ID, 32)]


def test_dig_reply_without_valid_numbers_gets_guide(conn, tmp_path) -> None:
    add_dig_candidate(conn, "https://a/1")
    api = FakeApi([[make_reply_update("9999 をパスで", BACKLOG_MSG_ID)]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert conn.execute("SELECT count(*) FROM dig_queue").fetchone()[0] == 0
    from app.delivery.poller import DIG_REPLY_GUIDE

    assert api.sent == [(CHAT_ID, DIG_REPLY_GUIDE)]


def test_dig_reply_does_not_hijack_url_ingestion(conn, tmp_path) -> None:
    # 台帳にないメッセージへのリプライは従来どおり URL 投入経路へ
    add_dig_candidate(conn, "https://a/1")
    api = FakeApi([[make_reply_update("https://example.com/article", 999)]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert conn.execute("SELECT count(*) FROM dig_queue").fetchone()[0] == 0
    assert manual_items(conn) != []


def test_dig_reply_accepts_queued_id_not_in_pending(conn, tmp_path) -> None:
    # 一覧から消えていてもキュー在籍なら指定できる(パス済みの復帰など)
    item = add_item(conn, "https://a/queued-only")
    conn.execute(
        "INSERT INTO dig_queue (item_id, status, source) VALUES (?, 'passed', 'request')",
        (item,),
    )
    conn.execute(
        "INSERT OR IGNORE INTO dig_backlog_messages (message_id, sent_date) "
        "VALUES (?, '2026-07-19')",
        (BACKLOG_MSG_ID,),
    )
    api = FakeApi([[make_reply_update(f"{item} を再検討の観点で", BACKLOG_MSG_ID)]])

    poll_once(conn, make_config(tmp_path), api, logger)

    row = conn.execute("SELECT * FROM dig_queue WHERE item_id = ?", (item,)).fetchone()
    assert (row["status"], row["angle"]) == ("queued", "再検討の観点で")


def test_dig_reply_ack_escapes_html_in_angle(conn, tmp_path) -> None:
    # GH#194: 返信は parse_mode=HTML。自由文の観点は escape して埋め込み、キューには原文
    item = add_dig_candidate(conn, "https://a/1")
    angle = "R&D と <b>A<B</b> の観点で"
    api = FakeApi([[make_reply_update(f"{item} を{angle}", BACKLOG_MSG_ID)]])

    poll_once(conn, make_config(tmp_path), api, logger)

    row = conn.execute("SELECT angle FROM dig_queue WHERE item_id = ?", (item,)).fetchone()
    assert row["angle"] == angle
    assert api.sent == [
        (
            CHAT_ID,
            f"🔍 {item} を登録しました(観点: R&amp;D と &lt;b&gt;A&lt;B&lt;/b&gt; の観点で)",
        )
    ]


def test_dig_reply_ack_shows_retained_angle_on_bare_rerequest(conn, tmp_path) -> None:
    # GH#228: 観点を省いた再指定は前回の観点を引き継ぐ(apply_instructions の COALESCE)。
    # 確認の返信は「観点なし」ではなく、引き継いだ観点を(escape して)出す
    item = add_dig_candidate(conn, "https://a/1")
    fresh = add_dig_candidate(conn, "https://a/2")
    conn.execute(
        "INSERT INTO dig_queue (item_id, status, source, angle) "
        "VALUES (?, 'passed', 'request', '旧<観点>&')",
        (item,),
    )
    conn.commit()
    api = FakeApi([[make_reply_update(f"{item} も、{fresh} も", BACKLOG_MSG_ID)]])

    poll_once(conn, make_config(tmp_path), api, logger)

    row = conn.execute("SELECT * FROM dig_queue WHERE item_id = ?", (item,)).fetchone()
    assert (row["status"], row["angle"]) == ("queued", "旧<観点>&")
    assert api.sent == [
        (
            CHAT_ID,
            f"🔍 {item} を登録しました(前回の観点を引き継ぎ: 旧&lt;観点&gt;&amp;)\n"
            f"🔍 {fresh} を登録しました(観点なし)",
        )
    ]


def test_dig_reply_ack_with_many_long_retained_angles_fits_message_limit(conn, tmp_path) -> None:
    # GH#228 の Codex must: 長い観点を引き継ぐ item を何件もまとめて再指定しても、確認の
    # 返信が Telegram の 1 通の上限を超えない(観点は表示だけ切り詰め、行単位で複数通に分ける)
    from app.delivery.poller import DIG_ACK_ANGLE_MAX_CHARS, DIG_ACK_MAX_CHARS
    from app.delivery.telegram import escape_and_truncate

    long_angle = "あ&" * 1_050  # 2,100 字(escape 後はもっと長い)
    items = [add_dig_candidate(conn, f"https://a/{n}") for n in range(15)]
    for item in items:
        conn.execute(
            "INSERT INTO dig_queue (item_id, status, source, angle) "
            "VALUES (?, 'passed', 'request', ?)",
            (item, long_angle),
        )
    conn.commit()
    text = "、".join(f"{item} も" for item in items)
    api = FakeApi([[make_reply_update(text, BACKLOG_MSG_ID)]])

    poll_once(conn, make_config(tmp_path), api, logger)

    # キューの観点は原文のまま(切り詰めは表示だけ)
    angles = {r["angle"] for r in conn.execute("SELECT angle FROM dig_queue")}
    assert angles == {long_angle}
    assert len(api.sent) >= 2
    assert all(chat == CHAT_ID for chat, _ in api.sent)
    assert all(len(message) <= DIG_ACK_MAX_CHARS for _, message in api.sent)
    lines = [line for _, message in api.sent for line in message.split("\n")]
    shown = escape_and_truncate(long_angle, DIG_ACK_ANGLE_MAX_CHARS)
    assert shown.endswith("…")
    assert lines == [f"🔍 {item} を登録しました(前回の観点を引き継ぎ: {shown})" for item in items]


def dig_button(
    dig_id: int,
    code: str,
    *,
    card_message_id: int = 700,
    update_id: int = 1,
    chat_id: int = CHAT_ID,
) -> dict:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb{update_id}",
            "from": {"id": OWNER_ID},
            "data": f"d:{dig_id}:{code}",
            "message": {"message_id": card_message_id, "chat": {"id": chat_id}},
        },
    }


def dig_requests(conn) -> list[tuple]:
    rows = conn.execute(
        "SELECT dig_result_id, request, question_message_id, status FROM dig_questions ORDER BY id"
    )
    return [tuple(r) for r in rows]


def test_card_buttons_queue_requests_and_kick_answer(conn, tmp_path) -> None:
    # GH#141: 📝 要約・📖 詳しく は質問と同じ台帳に積み、返事はカードへのリプライ
    _item_id, dig_id = add_dig_card(conn)
    api = FakeApi([[dig_button(dig_id, "s"), dig_button(dig_id, "m", update_id=2)]])
    worker = FakeWorker()

    poll_once(conn, answer_config(tmp_path), api, logger, answer_worker=worker)

    assert dig_requests(conn) == [
        (dig_id, "summary", None, "pending"),
        (dig_id, "more", None, "pending"),
    ]
    assert api.answered == [
        ("cb1", "📝 要約を作っています(数分かかることがあります)"),
        ("cb2", "📖 詳しい説明を作っています(数分かかることがあります)"),
    ]
    assert worker.kicks == 2
    assert conn.execute("SELECT count(*) FROM item_notes").fetchone()[0] == 0  # 感想ではない


def test_same_button_twice_is_accepted_once(conn, tmp_path) -> None:
    # 再配達・二重押しで 2 回作らない。上限に達していても「受け付け済み」と分かるように返す
    _item_id, dig_id = add_dig_card(conn)
    api = FakeApi([[dig_button(dig_id, "s"), dig_button(dig_id, "s", update_id=2)]])
    worker = FakeWorker()

    poll_once(conn, answer_config(tmp_path, cap=1), api, logger, answer_worker=worker)

    assert dig_requests(conn) == [(dig_id, "summary", None, "pending")]
    assert api.answered[1] == ("cb2", "受け付け済みです(返事は届いているか作成中)")
    assert worker.kicks == 1


REQUEST_ACCEPTED = "受け付け済みです(返事は届いているか作成中)"
REQUEST_FAILED = "⚠️ 作れませんでした。届いた知らせにリプライすると作り直します"
REQUEST_FAILED_UNSENT = "⚠️ 作れませんでした。これから届く知らせにリプライすると作り直します"


def close_request(conn, question_id: int, status: str, answer_message_id: int | None) -> None:
    """`intel answer` が返事(または失敗の知らせ)を作った後の行にする。None = まだ送れていない。"""
    conn.execute(
        "UPDATE dig_questions SET status = ?, answer = ?, error = ?, answer_message_id = ? "
        "WHERE id = ?",
        (
            status,
            "返事" if status == "answered" else None,
            "LLMError: x" if status == "failed" else None,
            answer_message_id,
            question_id,
        ),
    )
    conn.commit()


@pytest.mark.parametrize("code", ["s", "m"])
@pytest.mark.parametrize(
    ("status", "answer_message_id", "answer"),
    [
        ("failed", 950, REQUEST_FAILED),
        ("failed", None, REQUEST_FAILED_UNSENT),  # 失敗の知らせはまだ届いていない
        ("answered", 950, REQUEST_ACCEPTED),
        ("answered", None, REQUEST_ACCEPTED),
    ],
)
def test_pressing_finished_request_again_answers_its_state(
    conn, tmp_path, code, status, answer_message_id, answer
) -> None:
    # GH#730: 作れなかった依頼を押し直したら、作れなかったことと、やり直し方を答える。
    # 1 日の上限に達していても同じ。新しい依頼は積まず、子も起動しない(GH#141)
    _item_id, dig_id = add_dig_card(conn)
    config, worker = answer_config(tmp_path, cap=1), FakeWorker()
    poll_once(conn, config, FakeApi([[dig_button(dig_id, code)]]), logger, answer_worker=worker)
    close_request(conn, 1, status, answer_message_id)
    before = dig_requests(conn)
    api = FakeApi([[dig_button(dig_id, code, update_id=2)]])

    poll_once(conn, config, api, logger, answer_worker=worker)

    assert api.answered == [("cb2", answer)]
    assert dig_requests(conn) == before
    assert worker.kicks == 1  # 初めに押したときだけ


def test_pressing_failed_request_follows_its_retries(conn, tmp_path) -> None:
    # GH#730: 知らせへのリプライでのやり直し(GH#236)があれば、答えはやり直しの状態に合わせる。
    # やり直しも失敗したら、届いている知らせへのリプライでまた作り直せるので、失敗として答える
    _item_id, dig_id = add_dig_card(conn)
    config, updates = answer_config(tmp_path), iter(range(1, 100))

    def poll(update: dict) -> FakeApi:
        api = FakeApi([[update]])
        poll_once(conn, config, api, logger, answer_worker=FakeWorker())
        return api

    def press() -> str:
        before = dig_requests(conn)
        ((_callback_id, text),) = poll(dig_button(dig_id, "m", update_id=next(updates))).answered
        assert dig_requests(conn) == before  # 押し直しでは積まない
        return text

    def reply_to(notice: int, message_id: int) -> None:
        poll(card_reply("もう一度", notice, message_id=message_id, update_id=next(updates)))

    poll(dig_button(dig_id, "m", update_id=next(updates)))  # 初めの依頼
    close_request(conn, 1, "failed", 950)
    assert press() == REQUEST_FAILED
    reply_to(950, 81)  # 1 回目のやり直し
    assert press() == REQUEST_ACCEPTED
    close_request(conn, 2, "failed", None)
    assert press() == REQUEST_FAILED  # 初めの知らせは届いている
    close_request(conn, 2, "failed", 951)
    assert press() == REQUEST_FAILED
    reply_to(951, 82)  # やり直しの失敗の知らせへのリプライ
    assert press() == REQUEST_ACCEPTED
    close_request(conn, 3, "failed", 952)
    reply_to(950, 83)  # 初めの知らせへ、もう一度リプライ
    assert press() == REQUEST_ACCEPTED
    close_request(conn, 4, "answered", 953)
    assert press() == REQUEST_ACCEPTED
    retries = conn.execute("SELECT retry_of FROM dig_questions ORDER BY id").fetchall()
    assert [row["retry_of"] for row in retries] == [None, 1, 2, 1]


def test_failed_request_is_judged_per_card_and_button(conn, tmp_path) -> None:
    # 同じカードの別のボタンや、失敗した質問・別のカードの失敗とは取り違えない
    _item_id, dig_id = add_dig_card(conn)
    _other_item, other_id = add_dig_card(conn, message_id=701)
    config = answer_config(tmp_path)
    first = [dig_button(dig_id, "s"), dig_button(dig_id, "m", update_id=2)]
    first.append(dig_button(other_id, "m", card_message_id=701, update_id=3))
    first.append(card_reply("質問", 700, message_id=81, update_id=4))
    poll_once(conn, config, FakeApi([first]), logger, answer_worker=FakeWorker())
    for question_id in (1, 3, 4):  # 📖 詳しく(2 行目)以外を失敗にする
        close_request(conn, question_id, "failed", 950 + question_id)
    again = [dig_button(dig_id, "m", update_id=5), dig_button(dig_id, "s", update_id=6)]
    again.append(dig_button(other_id, "m", card_message_id=701, update_id=7))
    api = FakeApi([again])

    poll_once(conn, config, api, logger, answer_worker=FakeWorker())

    assert api.answered == [
        ("cb5", REQUEST_ACCEPTED),
        ("cb6", REQUEST_FAILED),
        ("cb7", REQUEST_FAILED),  # 初めのカードの 📖 が作成中でも、このカードの失敗を答える
    ]


def test_card_button_over_daily_cap_or_disabled_is_not_queued(conn, tmp_path) -> None:
    _item_id, dig_id = add_dig_card(conn)
    conn.execute(
        "INSERT INTO dig_questions (dig_result_id, question, question_message_id) "
        "VALUES (?, '今日の 1 件目', 80)",
        (dig_id,),
    )
    conn.commit()
    api, worker = FakeApi([[dig_button(dig_id, "s")]]), FakeWorker()
    poll_once(conn, answer_config(tmp_path, cap=1), api, logger, answer_worker=worker)
    assert api.answered == [("cb1", "今日の返事の上限(1 件)に達しました")]

    api = FakeApi([[dig_button(dig_id, "m", update_id=2)]])
    poll_once(conn, answer_config(tmp_path, cap=0), api, logger, answer_worker=worker)
    assert api.answered == [("cb2", "返事をしない設定です")]
    assert len(dig_requests(conn)) == 1  # 今日の 1 件目だけ
    assert worker.kicks == 0


def test_card_button_when_disabled_and_locked_asks_to_press_again(conn, tmp_path) -> None:
    _item_id, dig_id = add_dig_card(conn)
    conn.execute("PRAGMA busy_timeout=0")
    api = FakeApi([[dig_button(dig_id, "s")]])
    with contextlib.closing(connect(tmp_path / "intel.db")) as other:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):  # offset の保存も待つ
            poll_once(conn, answer_config(tmp_path, cap=0), api, logger)
    assert api.answered == [("cb1", "⚠️ 受け付けに失敗、もう一度")]


@pytest.mark.parametrize(
    ("cap", "withdrawn", "answer"),
    [
        (0, False, "返事をしない設定です"),
        (1, False, "今日の返事の上限(1 件)に達しました"),
        (1, True, "⚠️ 取り下げた記事のため、対応できません"),
    ],
)
def test_refused_card_button_does_not_look_up_the_past_request(
    conn, tmp_path, monkeypatch, cap, withdrawn, answer
) -> None:
    # 断る理由が決まった後の照会で失敗して、理由の代わりに押し直しを頼まない
    item_id, dig_id = add_dig_card(conn)
    now = datetime(2026, 12, 29, 3, 0, tzinfo=UTC)
    conn.execute(
        "INSERT INTO dig_questions (dig_result_id, question, question_message_id, created_at) "
        "VALUES (?, '今日の 1 件目', 80, '2026-12-29T03:00:00Z')",
        (dig_id,),
    )
    if withdrawn:
        conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', ?)", (item_id,))

    def unreadable(*_args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(poller_dig_cards, "failed_request_notice", unreadable)
    api = FakeApi([[dig_button(dig_id, "s")]])

    poll_once(conn, answer_config(tmp_path, cap=cap), api, logger, now_fn=lambda: now)

    assert api.answered == [("cb1", answer)]


@pytest.mark.parametrize(
    ("card_message_id", "chat_id"),
    [(701, CHAT_ID), (700, 999)],  # 別のメッセージ / owner の chat 以外
)
def test_card_button_not_bound_to_the_card_is_rejected(
    conn, tmp_path, card_message_id, chat_id
) -> None:
    # callback_data だけを信じない: 押されたのが、そのカードとして送ったメッセージか確かめる
    _item_id, dig_id = add_dig_card(conn)
    api = FakeApi([[dig_button(dig_id, "s", card_message_id=card_message_id, chat_id=chat_id)]])
    worker = FakeWorker()

    poll_once(conn, answer_config(tmp_path), api, logger, answer_worker=worker)

    assert dig_requests(conn) == []
    assert api.answered == [("cb1", "⚠️ このカードには対応できません")]
    assert worker.kicks == 0


@pytest.mark.parametrize(
    ("url", "has_url_button"),
    [
        ("https://a.example/1", True),
        ("ftp://a.example/1", False),
        ("https://例え.jp/記事", False),  # 送信が 400 で恒久失敗しないよう、ASCII の URL だけ
        (None, False),
        ("https://a.example/" + "x" * 3000, False),
        ("https://bad host.example/article", False),  # ホストに空白
        ("https://a.example/a b", False),  # 空白
        ("https://a.example/\x01", False),  # 制御文字
        ("https://localhost/x", False),  # ドットの無いホスト
        ("https://A.Example:8443/path?q=1#f", True),
    ],
)
def test_dig_card_keyboard_only_links_safe_urls(url, has_url_button) -> None:
    keyboard = dig_card_keyboard(5, url, with_requests=True)
    buttons = keyboard["inline_keyboard"][0]
    assert ("url" in buttons[0]) is has_url_button
    # 📝 要約(GH#403)と 💬 話す(GH#706)は付けない
    assert [b["callback_data"] for b in buttons if "callback_data" in b] == ["d:5:m"]


READ = {"text": "✅ 読んだ", "callback_data": "d:5:r"}
UNREAD = {"text": "↩️ 読んだを取り消す", "callback_data": "d:5:u"}
UNDISMISS = {"text": "↩️ 不要を取り消す", "callback_data": "d:5:y"}
KEEP = {"text": "⭐ 保存版", "callback_data": "d:5:k"}
KEPT = {"text": "⭐ 保存版 ✓", "callback_data": "d:5:o"}


@pytest.mark.parametrize(
    ("read", "dismissed", "kept", "rows"),
    [
        (False, False, False, [[READ, KEEP]]),
        (True, False, False, [[UNREAD, KEEP]]),
        (True, False, True, [[UNREAD, KEPT]]),
        (False, True, False, [[READ, KEEP], [UNDISMISS]]),
        (True, True, True, [[UNREAD, KEPT], [UNDISMISS]]),
    ],
)
def test_dig_card_keyboard_has_read_keep_and_dismiss_rows(read, dismissed, kept, rows) -> None:
    # GH#398: 2 行目は ✅ 読んだ。押した後は取り消すボタン。その右に ⭐ 保存版(GH#757)。👎 不要は
    # 付けず(GH#706)、不要にしてある item にだけ ↩️ 不要を取り消すを付ける。返事をしない設定でも
    # 付ける
    state = {"read": read, "dismissed": dismissed, "kept": kept}
    keyboard = dig_card_keyboard(5, "https://a.example/1", with_requests=True, **state)
    assert keyboard["inline_keyboard"][1:] == rows
    assert dig_card_keyboard(5, None, with_requests=False, **state) == {"inline_keyboard": rows}


TRANSLATION = {"text": "🇯🇵 和訳", "callback_data": "d:5:j"}


def test_dig_card_keyboard_has_translation_button_only_when_asked() -> None:
    # GH#708: 対訳の日本語があるカードにだけ、1 行目の最後に 🇯🇵 和訳。LLM を呼ばないので、返事を
    # しない設定(詳しくが無い)でも付ける
    keyboard = dig_card_keyboard(5, "https://a.example/1", with_requests=True, translation=True)
    assert keyboard["inline_keyboard"][0][1:] == [
        {"text": "📖 詳しく", "callback_data": "d:5:m"},
        TRANSLATION,
    ]
    assert dig_card_keyboard(5, None, with_requests=False, translation=True) == {
        "inline_keyboard": [[TRANSLATION], [READ, KEEP]]
    }
    assert "d:5:j" not in str(dig_card_keyboard(5, "https://a.example/1", with_requests=True))


# --- 深掘りカードの 🇯🇵 和訳(GH#708。設計 04 §3・06 §5.3) ---

TRANSLATION_SENDING = "🇯🇵 和訳を送ります(このカードへの返信で届きます)"
TRANSLATION_SENT = "🇯🇵 和訳は送ってあります(このカードへの返信を見てください)"


def add_translated_card(
    conn, text: str = "第一段落 <b>&\n\n## 見出し\n\n第二段落", *, message_id: int = 700
) -> tuple[int, int]:
    item_id, dig_id = add_dig_card(conn, message_id=message_id)
    conn.execute("UPDATE dig_results SET translation_ja = ? WHERE id = ?", (text, dig_id))
    conn.commit()
    return item_id, dig_id


def translation_sent_at(conn, dig_id: int) -> str | None:
    return conn.execute(
        "SELECT translation_sent_at FROM dig_results WHERE id = ?", (dig_id,)
    ).fetchone()[0]


def test_translation_button_sends_japanese_as_replies_once(conn, tmp_path) -> None:
    # 押すと、台帳の和訳の文を escape してカードへの返信で送る(見出しの行は太字)。answer は送る
    # 前に返す。二重押し・再配達では送り直さない。返事をしない設定でも送る(LLM を呼ばない)
    _item_id, dig_id = add_translated_card(conn)
    config = answer_config(tmp_path, cap=0)
    api = FakeApi(
        [
            [dig_button(dig_id, "j")],
            [dig_button(dig_id, "j", update_id=2)],
            [dig_button(dig_id, "j")],  # 同じ callback の再配達
        ]
    )
    for _ in range(3):
        poll_once(conn, config, api, logger)

    assert api.sent == [
        (CHAT_ID, "<b>🇯🇵 和訳 1/1</b>\n\n第一段落 &lt;b&gt;&amp;\n\n<b>見出し</b>\n\n第二段落"),
    ]
    assert api.replies_to == [700]
    assert api.answered == [
        ("cb1", TRANSLATION_SENDING),
        ("cb2", TRANSLATION_SENT),
        ("cb1", TRANSLATION_SENT),
    ]
    assert translation_sent_at(conn, dig_id) is not None
    assert api.edited == []  # 盤面は変えない


def test_long_translation_is_split_into_numbered_replies(conn, tmp_path) -> None:
    # 1 通は返事と同じ上限まで。段落の行の単位で分け、各通に「🇯🇵 和訳 N/M」を置く
    paragraphs = [f"{index}" + "あ" * 3000 for index in range(3)]
    _item_id, dig_id = add_translated_card(conn, "\n\n".join(paragraphs))
    api = FakeApi([[dig_button(dig_id, "j")]])

    poll_once(conn, answer_config(tmp_path), api, logger)

    assert [text.split("\n", 1)[0] for _, text in api.sent] == [
        f"<b>🇯🇵 和訳 {index}/3</b>" for index in (1, 2, 3)
    ]
    assert [text.split("\n\n", 1)[1] for _, text in api.sent] == paragraphs
    assert api.replies_to == [700, 700, 700]


def test_translation_send_failure_leaves_it_unsent(conn, tmp_path) -> None:
    # 途中で送れなければ印を書かず(押し直すと頭から送る)、知らせを 1 通試みる
    _item_id, dig_id = add_translated_card(conn, "あ" * 3000 + "\n\n" + "い" * 3000)
    api = FakeApi([[dig_button(dig_id, "j")]])
    api.fail_after = 1
    poll_once(conn, answer_config(tmp_path), api, logger)

    assert len(api.sent) == 1 and api.sent[0][1].startswith("<b>🇯🇵 和訳 1/2</b>")
    assert translation_sent_at(conn, dig_id) is None
    assert api.answered == [("cb1", TRANSLATION_SENDING)]

    retry = FakeApi([[dig_button(dig_id, "j", update_id=2)]])
    poll_once(conn, answer_config(tmp_path), retry, logger)
    assert [text.split("\n", 1)[0] for _, text in retry.sent] == [
        "<b>🇯🇵 和訳 1/2</b>",
        "<b>🇯🇵 和訳 2/2</b>",
    ]
    assert translation_sent_at(conn, dig_id) is not None


def test_translation_failure_notice_is_sent_when_possible(conn, tmp_path) -> None:
    # 2 通目で失敗し、知らせは送れたとき(FakeApi が 2 通目だけを落とす)
    class FailSecond(FakeApi):
        def send_message(self, chat_id, text, **options) -> int:
            if text.startswith("<b>🇯🇵 和訳 2/2</b>"):
                raise DeliveryError("Telegram sendMessage が失敗: HTTP 500")
            return super().send_message(chat_id, text, **options)

    _item_id, dig_id = add_translated_card(conn, "あ" * 3000 + "\n\n" + "い" * 3000)
    api = FailSecond([[dig_button(dig_id, "j")]])
    poll_once(conn, answer_config(tmp_path), api, logger)

    assert api.sent[-1] == (
        CHAT_ID,
        "⚠️ 和訳を送りきれませんでした。もう一度 🇯🇵 和訳を押してください",
    )
    assert api.replies_to == [700, 700]
    assert translation_sent_at(conn, dig_id) is None


def test_translation_is_sent_even_if_the_answer_fails(conn, tmp_path) -> None:
    # 先の処理で待たされて callback の応答が期限切れになっても、和訳は送って印を書く
    class AnswerFails(FakeApi):
        def answer_callback_query(self, callback_query_id: str, *, text: str | None = None):
            if text == TRANSLATION_SENDING:
                raise DeliveryError("Telegram answerCallbackQuery が失敗: HTTP 400")
            super().answer_callback_query(callback_query_id, text=text)

    _item_id, dig_id = add_translated_card(conn)
    api = AnswerFails([[dig_button(dig_id, "j")]])
    poll_once(conn, answer_config(tmp_path), api, logger)

    assert len(api.sent) == 1 and api.replies_to == [700]
    assert translation_sent_at(conn, dig_id) is not None


def test_translation_mark_failure_is_retried_without_resending(conn, tmp_path, monkeypatch) -> None:
    # 送り終えた後の記帳が DB のロック競合で失敗しても、次の押下では送り直さず印だけを書き直す

    original = poller_dig_cards._mark_processed_callback
    calls = []

    def flaky(conn, callback_id, kind):
        calls.append(callback_id)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return original(conn, callback_id, kind)

    monkeypatch.setattr(poller_dig_cards, "_mark_processed_callback", flaky)
    _item_id, dig_id = add_translated_card(conn)
    api = FakeApi([[dig_button(dig_id, "j")], [dig_button(dig_id, "j", update_id=2)]])
    try:
        poll_once(conn, answer_config(tmp_path), api, logger)
        assert translation_sent_at(conn, dig_id) is None
        assert dig_id in poller_dig_cards._TRANSLATIONS_SENT_UNRECORDED
        # 書き直す印は、押し直した時刻ではなく送り終えた時刻(持っている値)にする
        sent_at = "2026-12-01T00:00:00Z"
        poller_dig_cards._TRANSLATIONS_SENT_UNRECORDED[dig_id] = sent_at
        poll_once(conn, answer_config(tmp_path), api, logger)
    finally:
        poller_dig_cards._TRANSLATIONS_SENT_UNRECORDED.clear()

    assert len(api.sent) == 1
    assert api.answered == [("cb1", TRANSLATION_SENDING), ("cb2", TRANSLATION_SENT)]
    assert translation_sent_at(conn, dig_id) == sent_at  # 送り終えた時刻のまま


def test_translation_button_without_text_or_on_other_message(conn, tmp_path) -> None:
    # 文が無い(保存の期間を過ぎて purge が消した)カードは送るものが無いと答える。押された
    # メッセージがそのカードでなければ送らない(callback_data だけを信じない)
    _item_id, expired = add_dig_card(conn)
    _item_id, translated = add_translated_card(conn, message_id=701)
    api = FakeApi(
        [
            [dig_button(expired, "j")],
            [dig_button(translated, "j", update_id=2, card_message_id=700)],
            [dig_button(translated, "j", update_id=3, card_message_id=701, chat_id=CHAT_ID + 1)],
        ]
    )
    for _ in range(3):
        poll_once(conn, answer_config(tmp_path), api, logger)

    assert api.sent == []
    assert api.answered == [
        ("cb1", "和訳がありません(保存の期間を過ぎました。対訳ノートは PC の Obsidian にあります)"),
        ("cb2", "⚠️ このカードには対応できません"),
        ("cb3", "⚠️ このカードには対応できません"),
    ]
    assert translation_sent_at(conn, translated) is None


@pytest.mark.parametrize("arg", ["²", "99999999999999999999"])
def test_callback_with_non_ascii_or_huge_number_is_discarded(conn, tmp_path, arg) -> None:
    # 番号は ASCII の数字で SQLite の整数に収まるものだけ。外れたら不正形式として破棄する
    api = FakeApi(
        [
            [
                {
                    "update_id": 1,
                    "callback_query": {
                        "id": "cb1",
                        "from": {"id": OWNER_ID},
                        "data": f"d:{arg}:j",
                        "message": {"message_id": 700, "chat": {"id": CHAT_ID}},
                    },
                }
            ]
        ]
    )
    poll_once(conn, answer_config(tmp_path), api, logger)

    assert api.answered == [("cb1", None)]
    assert api.sent == []


def test_read_button_keeps_translation_button(conn, tmp_path) -> None:
    # 読んだ・不要で盤面を作り直しても、和訳のあるカードの 🇯🇵 和訳は残す
    _item_id, dig_id = add_translated_card(conn)
    api = FakeApi([[dig_button(dig_id, "r")], [dig_button(dig_id, "x", update_id=2)]])
    poll_once(conn, answer_config(tmp_path), api, logger)
    poll_once(conn, answer_config(tmp_path), api, logger)

    translation = {"text": "🇯🇵 和訳", "callback_data": f"d:{dig_id}:j"}
    assert all(translation in edited[2]["inline_keyboard"][0] for edited in api.edited)
    assert len(api.edited) == 2


# --- 深掘りカードの読んだのボタン(GH#398。設計 04 §3・06 §6) ---


def followups(conn) -> list[tuple]:
    rows = conn.execute(
        "SELECT item_id, value, signal_date FROM signals WHERE kind = 'followup_dig' ORDER BY id"
    )
    return [tuple(r) for r in rows]


def add_bookmark(conn, item_id: int) -> None:
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, item_id) VALUES ('bookmark', ?, ?)",
        (f"t{item_id}", item_id),
    )
    conn.commit()


def test_read_button_records_read_and_undo(conn, tmp_path) -> None:
    # 読んだ = followup_dig = yes で未消化一覧から外れ、取り消す = no で戻る。🔖 の無い item は
    # 押した日(JST)
    item_id, dig_id = add_dig_card(conn)
    add_bookmark(conn, item_id)
    today = datetime.now(JST).date().isoformat()
    assert [r["item_id"] for r in pending_dig_items(conn)] == [item_id]

    api = FakeApi([[dig_button(dig_id, "r")]])
    poll_once(conn, answer_config(tmp_path), api, logger)

    assert followups(conn) == [(item_id, "yes", today)]
    assert pending_dig_items(conn) == []
    assert api.answered == [("cb1", "✅ 読んだにしました(夜の一覧から外れます)")]
    assert api.edited == [
        (
            CHAT_ID,
            700,
            dig_card_keyboard(dig_id, "https://a/dig/700", with_requests=True, read=True),
        ),
    ]

    api = FakeApi([[dig_button(dig_id, "u", update_id=2)]])
    poll_once(conn, answer_config(tmp_path), api, logger)

    assert followups(conn) == [(item_id, "yes", today), (item_id, "no", today)]
    assert [r["item_id"] for r in pending_dig_items(conn)] == [item_id]
    assert api.answered == [("cb2", "↩️ 読んだを取り消しました(夜の一覧に戻ります)")]
    assert api.edited[0][2]["inline_keyboard"][1] == [
        {"text": "✅ 読んだ", "callback_data": f"d:{dig_id}:r"},
        {"text": "⭐ 保存版", "callback_data": f"d:{dig_id}:k"},
    ]


def test_read_button_twice_or_undo_first_writes_nothing_new(conn, tmp_path) -> None:
    # 再配達・二重押し・古い盤面: 最新の記録と同じ値は書かない。読んでいないのに取り消しても
    # no は書かない(🔖 なら、その夜の追い掛けが来なくなる)
    item_id, dig_id = add_dig_card(conn)
    api = FakeApi(
        [
            [
                dig_button(dig_id, "u"),
                dig_button(dig_id, "r", update_id=2),
                dig_button(dig_id, "r", update_id=3),
            ]
        ]
    )

    poll_once(conn, answer_config(tmp_path, cap=0), api, logger)

    assert [value for _, value, _ in followups(conn)] == ["yes"]
    assert api.answered == [
        ("cb1", "↩️ 読んだにはしていません"),
        ("cb2", "✅ 読んだにしました(夜の一覧から外れます)"),
        ("cb3", "✅ 読んだにしてあります"),
    ]
    # 返事をしない設定でも記録でき、盤面は読んだの行だけ
    assert api.edited[-1][2] == dig_card_keyboard(
        dig_id, "https://a/dig/700", with_requests=False, read=True
    )


def test_read_callback_redelivery_after_undo_does_not_write(conn, tmp_path) -> None:
    _item_id, dig_id = add_dig_card(conn)
    api = FakeApi(
        [
            [
                dig_button(dig_id, "r"),
                dig_button(dig_id, "u", update_id=2),
                dig_button(dig_id, "r"),
                dig_button(dig_id, "r", update_id=3),
            ]
        ]
    )
    poll_once(conn, answer_config(tmp_path), api, logger)

    assert [value for _, value, _ in followups(conn)] == ["yes", "no", "yes"]
    assert api.edited[2][2] == dig_card_keyboard(
        dig_id, "https://a/dig/700", with_requests=True, read=False
    )
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT callback_id, kind FROM processed_callbacks ORDER BY callback_id"
        )
    ] == [("cb1", "dig_read"), ("cb2", "dig_read"), ("cb3", "dig_read")]


def test_read_callback_ledger_failure_rolls_back_read(conn, tmp_path) -> None:
    _item_id, dig_id = add_dig_card(conn)
    conn.execute(
        "CREATE TRIGGER reject_processed_callback BEFORE INSERT ON processed_callbacks "
        "BEGIN SELECT RAISE(ABORT, 'ledger unavailable'); END"
    )
    api = FakeApi([[dig_button(dig_id, "r")]])
    poll_once(conn, answer_config(tmp_path), api, logger)

    assert followups(conn) == []
    assert api.answered == [("cb1", "⚠️ 記録失敗、もう一度")]
    conn.execute("DROP TRIGGER reject_processed_callback")
    conn.commit()
    poll_once(conn, answer_config(tmp_path), FakeApi([[dig_button(dig_id, "r")]]), logger)
    assert [value for _, value, _ in followups(conn)] == ["yes"]
    assert (
        conn.execute("SELECT kind FROM processed_callbacks WHERE callback_id = 'cb1'").fetchone()[0]
        == "dig_read"
    )


def test_read_button_uses_the_bookmark_reaction_day(conn, tmp_path) -> None:
    # 🔖 の付いた item は 🔖 の reaction と同じ配信日(KPI 06 の帰属。take と同じ)
    item_id, dig_id = add_dig_card(conn)
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('reaction', ?, 'dig', '2026-07-20')",
        (item_id,),
    )
    conn.commit()

    poll_once(conn, answer_config(tmp_path), FakeApi([[dig_button(dig_id, "r")]]), logger)

    assert followups(conn) == [(item_id, "yes", "2026-07-20")]


@pytest.mark.parametrize(
    ("card_message_id", "chat_id"),
    [(701, CHAT_ID), (700, 999)],  # 別のメッセージ / owner の chat 以外
)
def test_read_button_not_bound_to_the_card_is_rejected(
    conn, tmp_path, card_message_id, chat_id
) -> None:
    _item_id, dig_id = add_dig_card(conn)
    api = FakeApi([[dig_button(dig_id, "r", card_message_id=card_message_id, chat_id=chat_id)]])

    poll_once(conn, answer_config(tmp_path), api, logger)

    assert followups(conn) == []
    assert api.answered == [("cb1", "⚠️ このカードには対応できません")]
    assert api.edited == []


# --- 深掘りカードの不要のボタン(GH#403。設計 04 §3・06 §5.3) ---


def dismissals(conn) -> list[tuple]:
    rows = conn.execute("SELECT item_id, dig_result_id FROM dig_dismissals ORDER BY item_id")
    return [tuple(r) for r in rows]


@pytest.mark.parametrize("mark", ["bookmark", "reaction"])
def test_dismiss_button_records_dismissal_and_undo(conn, tmp_path, mark) -> None:
    # 不要 = 台帳 dig_dismissals の 1 行で未消化一覧から外れ、取り消すと戻る。X のブックマークでも
    # 🔖 でも外れる。反応・followup_dig(signals)には書かない
    item_id, dig_id = add_dig_card(conn)
    if mark == "bookmark":
        add_bookmark(conn, item_id)
    else:
        conn.execute(
            "INSERT INTO signals (kind, item_id, value, signal_date) "
            "VALUES ('reaction', ?, 'dig', '2026-07-20')",
            (item_id,),
        )
        conn.commit()
    signals_before = conn.execute("SELECT count(*) FROM signals").fetchone()[0]
    assert [r["item_id"] for r in pending_dig_items(conn)] == [item_id]

    api = FakeApi([[dig_button(dig_id, "x")]])
    poll_once(conn, answer_config(tmp_path), api, logger)

    assert dismissals(conn) == [(item_id, dig_id)]
    assert pending_dig_items(conn) == []
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == signals_before
    assert api.answered == [("cb1", "👎 不要にしました(夜の一覧に載りません)")]
    assert api.edited == [
        (
            CHAT_ID,
            700,
            dig_card_keyboard(dig_id, "https://a/dig/700", with_requests=True, dismissed=True),
        ),
    ]

    api = FakeApi([[dig_button(dig_id, "y", update_id=2)]])
    poll_once(conn, answer_config(tmp_path), api, logger)

    assert dismissals(conn) == []
    assert [r["item_id"] for r in pending_dig_items(conn)] == [item_id]
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == signals_before
    assert api.answered == [("cb2", "↩️ 不要を取り消しました")]
    assert api.edited == [
        (CHAT_ID, 700, dig_card_keyboard(dig_id, "https://a/dig/700", with_requests=True)),
    ]


def test_dismiss_button_twice_or_undo_first_writes_nothing_new(conn, tmp_path) -> None:
    # 再配達・二重押し・古い盤面: 今の状態と同じなら書かない。返事をしない設定でも記録できる
    item_id, dig_id = add_dig_card(conn)
    api = FakeApi(
        [
            [
                dig_button(dig_id, "y"),
                dig_button(dig_id, "x", update_id=2),
                dig_button(dig_id, "x", update_id=3),
            ]
        ]
    )

    poll_once(conn, answer_config(tmp_path, cap=0), api, logger)

    assert dismissals(conn) == [(item_id, dig_id)]
    assert api.answered == [
        ("cb1", "↩️ 不要にはしていません"),
        ("cb2", "👎 不要にしました(夜の一覧に載りません)"),
        ("cb3", "👎 不要にしてあります"),
    ]
    assert api.edited[-1][2] == dig_card_keyboard(
        dig_id, "https://a/dig/700", with_requests=False, dismissed=True
    )


def test_dismiss_callback_redelivery_after_undo_does_not_write(conn, tmp_path) -> None:
    item_id, dig_id = add_dig_card(conn)
    api = FakeApi(
        [
            [
                dig_button(dig_id, "x"),
                dig_button(dig_id, "y", update_id=2),
                dig_button(dig_id, "x"),
                dig_button(dig_id, "x", update_id=3),
            ]
        ]
    )
    poll_once(conn, answer_config(tmp_path), api, logger)

    assert dismissals(conn) == [(item_id, dig_id)]
    assert api.edited[2][2] == dig_card_keyboard(
        dig_id, "https://a/dig/700", with_requests=True, dismissed=False
    )
    assert [
        row["callback_id"]
        for row in conn.execute("SELECT callback_id FROM processed_callbacks ORDER BY callback_id")
    ] == ["cb1", "cb2", "cb3"]


def test_read_and_dismiss_buttons_keep_each_others_state(conn, tmp_path) -> None:
    # 片方を押しても、もう片方のボタンは今の状態のまま。不要にしてある item の読んだを取り消しても
    # 一覧には戻らないので、そう知らせる
    item_id, dig_id = add_dig_card(conn)
    add_bookmark(conn, item_id)
    api = FakeApi(
        [
            [
                dig_button(dig_id, "x"),
                dig_button(dig_id, "r", update_id=2),
                dig_button(dig_id, "u", update_id=3),
            ]
        ]
    )

    poll_once(conn, answer_config(tmp_path), api, logger)

    url = "https://a/dig/700"
    assert [markup for _, _, markup in api.edited] == [
        dig_card_keyboard(dig_id, url, with_requests=True, dismissed=True),
        dig_card_keyboard(dig_id, url, with_requests=True, read=True, dismissed=True),
        dig_card_keyboard(dig_id, url, with_requests=True, dismissed=True),
    ]
    assert api.answered[2] == (
        "cb3",
        "↩️ 読んだを取り消しました(不要にしてあるので、一覧には載りません)",
    )
    assert pending_dig_items(conn) == []


def test_dismiss_button_passes_a_requeued_item(conn, tmp_path) -> None:
    # 調べ直しを頼んでキューに戻っていた item を不要にすると、⏭️ 外すと同じくパスにし、明朝の
    # 予定(夜の一覧の 🗓 明朝)に載せない。取り消してもパスは戻さない
    item_id, dig_id = add_dig_card(conn)
    conn.execute(
        "INSERT INTO documents (item_id, extracted_text, language, extraction_status,"
        " expires_at) VALUES (?, ?, 'ja', 'ok', '2099-01-01T00:00:00Z')",
        (item_id, "本文の段落です。" * 50),
    )
    conn.execute(
        "INSERT INTO dig_queue (item_id, status, source, requested_at) "
        "VALUES (?, 'queued', 'request', strftime('%Y-%m-%dT%H:%M:%SZ','now'))",
        (item_id,),
    )
    conn.commit()
    config = answer_config(tmp_path)
    tomorrow = (datetime.now(JST) + timedelta(days=1)).date().isoformat()
    assert [c.item_id for c in next_morning_plan(conn, config, tomorrow)] == [item_id]

    api = FakeApi(
        [
            [
                dig_button(dig_id, "x"),
                dig_button(dig_id, "x", update_id=2),
                dig_button(dig_id, "y", update_id=3),
            ]
        ]
    )
    poll_once(conn, config, api, logger)

    assert api.answered == [
        ("cb1", "👎 不要にしました(夜の一覧に載りません。深掘りの予定も外しました)"),
        ("cb2", "👎 不要にしてあります"),
        ("cb3", "↩️ 不要を取り消しました"),
    ]
    status = conn.execute("SELECT status FROM dig_queue WHERE item_id = ?", (item_id,))
    assert status.fetchone()[0] == "passed"
    assert next_morning_plan(conn, config, tomorrow) == []


@pytest.mark.parametrize(
    ("card_message_id", "chat_id"),
    [(701, CHAT_ID), (700, 999)],  # 別のメッセージ / owner の chat 以外
)
def test_dismiss_button_not_bound_to_the_card_is_rejected(
    conn, tmp_path, card_message_id, chat_id
) -> None:
    _item_id, dig_id = add_dig_card(conn)
    api = FakeApi([[dig_button(dig_id, "x", card_message_id=card_message_id, chat_id=chat_id)]])

    poll_once(conn, answer_config(tmp_path), api, logger)

    assert dismissals(conn) == []
    assert api.answered == [("cb1", "⚠️ このカードには対応できません")]
    assert api.edited == []


# --- 深掘りカードの議論(GH#407。設計 06 §6・04 §3) ---


def discussions(conn) -> list[tuple]:
    rows = conn.execute(
        "SELECT dig_result_id, closed_at IS NULL AS open FROM dig_discussions ORDER BY id"
    )
    return [tuple(r) for r in rows]


def test_discuss_button_opens_one_discussion(conn, tmp_path) -> None:
    _item_id, dig_id = add_dig_card(conn)
    api = FakeApi([[dig_button(dig_id, "t"), dig_button(dig_id, "t", update_id=2)]])

    poll_once(conn, answer_config(tmp_path), api, logger)

    assert discussions(conn) == [(dig_id, 1)]
    assert api.answered == [
        (
            "cb1",
            "💬 議論を始めました。カードか返事にリプライしてください。"
            "終えるときは「まとめて」と送ってください",
        ),
        ("cb2", "💬 議論中です。リプライで続け、終えるときは「まとめて」と送ってください"),
    ]
    assert api.edited == []  # 盤面は変えない


@pytest.mark.parametrize(
    ("card_message_id", "chat_id", "cap", "answer"),
    [
        (701, CHAT_ID, 20, "⚠️ このカードには対応できません"),  # 別のメッセージ
        (700, 999, 20, "⚠️ このカードには対応できません"),  # owner の chat 以外
        (700, CHAT_ID, 0, "返事をしない設定です"),  # 議論の返事を作れない
    ],
)
def test_discuss_button_rejected(conn, tmp_path, card_message_id, chat_id, cap, answer) -> None:
    _item_id, dig_id = add_dig_card(conn)
    api = FakeApi([[dig_button(dig_id, "t", card_message_id=card_message_id, chat_id=chat_id)]])

    poll_once(conn, answer_config(tmp_path, cap=cap), api, logger)

    assert discussions(conn) == []
    assert api.answered == [("cb1", answer)]


def test_reply_in_discussion_is_a_turn_and_wrap_closes_it(conn, tmp_path) -> None:
    # 議論中のカードへのリプライは議論の一手。「まとめて」で閉じ、その後は今までどおりの質問
    item_id, dig_id = add_dig_card(conn)
    api, worker = FakeApi([[dig_button(dig_id, "t")]]), FakeWorker()
    poll_once(conn, answer_config(tmp_path), api, logger, answer_worker=worker)
    api = RedeliveringApi(
        [
            card_reply("費用が本質では", 700, message_id=81, update_id=2),
            card_reply("まとめて", 700, message_id=82, update_id=3),
            card_reply("別の質問", 700, message_id=83, update_id=4),
        ]
    )

    poll_once(conn, answer_config(tmp_path), api, logger, answer_worker=worker)

    queued = conn.execute(
        "SELECT question, discussion_id IS NOT NULL, discussion_wrap FROM dig_questions ORDER BY id"
    ).fetchall()
    assert [tuple(r) for r in queued] == [
        ("費用が本質では", 1, 0),
        ("まとめて", 1, 1),
        ("別の質問", 0, 0),
    ]
    assert discussions(conn) == [(dig_id, 0)]
    assert [text for _, text in api.sent] == [
        "💬 返事を作っています(数分かかることがあります)",
        "🧾 議論をまとめています(数分かかることがあります)",
        "📝 記録しました。返事を作っています(数分かかることがあります)",
    ]
    # 感想としても今までどおり記録する(原文は item_notes に残る)
    notes = conn.execute("SELECT note FROM item_notes WHERE item_id = ? ORDER BY id", (item_id,))
    assert [r[0] for r in notes] == ["費用が本質では", "まとめて", "別の質問"]
    assert worker.kicks == 3


def test_wrap_is_accepted_over_the_daily_cap(conn, tmp_path) -> None:
    # 1 日の上限を超えた日も、まとめは受ける(議論を閉じられなくならないように)
    _item_id, dig_id = add_dig_card(conn)
    poll_once(conn, answer_config(tmp_path, cap=1), FakeApi([[dig_button(dig_id, "t")]]), logger)
    api = RedeliveringApi(
        [
            card_reply("一手目", 700, message_id=81, update_id=2),
            card_reply("二手目", 700, message_id=82, update_id=3),
            card_reply("まとめて", 700, message_id=83, update_id=4),
        ]
    )

    poll_once(conn, answer_config(tmp_path, cap=1), api, logger)

    queued = conn.execute("SELECT question FROM dig_questions ORDER BY id").fetchall()
    assert [r[0] for r in queued] == ["一手目", "まとめて"]
    assert api.sent[1][1] == "📝 記録しました。今日の返事の上限(1 件)に達したため、返事は作りません"
    assert discussions(conn) == [(dig_id, 0)]


# --- 朝の digest の記事の今すぐのボタン(GH#388。設計 06 §2〜3・04 §3) ---

DIG_BODY = "本文の段落です。" * 50


def add_digest_item_messages(
    conn, message_ids: tuple[int, ...] = (55,), *, body: str | None = DIG_BODY
) -> list[int]:
    """今日の digest に載せて送った記事を作り、item id を返す(本文つき。1 記事 1 メッセージ)。"""
    item_ids = []
    for message_id in message_ids:
        item_id = add_item(conn, f"https://a/now/{message_id}")
        if body is not None:
            conn.execute(
                "INSERT INTO documents (item_id, extracted_text, language, extraction_status,"
                " expires_at) VALUES (?, ?, 'ja', 'ok', '2099-01-01T00:00:00Z')",
                (item_id, body),
            )
        item_ids.append(item_id)
    digest_id = add_digest(conn, item_ids)
    conn.executemany(
        "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (?, ?, ?)",
        [(digest_id, item_id, m) for item_id, m in zip(item_ids, message_ids, strict=True)],
    )
    return item_ids


def reaction_press(item_id: int, code: str, *, update_id: int, markup: dict) -> dict:
    """digest の記事の反応のボタン(押されたメッセージの盤面つき)。"""
    update = make_callback_update(item_id, code, update_id=update_id)
    update["callback_query"]["message"]["reply_markup"] = markup
    return update


def digest_now_press(
    item_id: int,
    *,
    update_id: int = 1,
    message_id: object = 55,
    chat_id: object = CHAT_ID,
    markup: dict | None = None,
) -> dict:
    update = make_callback_update(item_id, update_id=update_id, data=f"g:{item_id}:n")
    message = update["callback_query"]["message"]
    message.update({"message_id": message_id, "chat": {"id": chat_id}})
    message["reply_markup"] = markup or reaction_keyboard(item_id, with_now=True)
    return update


NOW_UNSENT = (
    "⚡ {id} は作り終えています。ノートの保存かカードの送信がまだ済んでいません。"
    "済みしだいカードが届きます"
)


def test_digest_now_button_accepts_request(conn, tmp_path) -> None:
    [item] = add_digest_item_messages(conn)
    worker = FakeWorker()
    api = FakeApi([[digest_now_press(item)]])

    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=worker)

    row = conn.execute("SELECT * FROM dig_queue WHERE item_id = ?", (item,)).fetchone()
    assert (row["status"], row["source"], row["requested_at"]) == ("queued", "request", None)
    assert row["now_requested_at"] is not None and row["now_callback_id"] == "cb1"
    assert row["backlog_op_question_id"] is None  # 未消化一覧への操作ではない
    assert api.answered == [("cb1", f"⚡ {item} を今すぐ掘ります。数分でカードが届きます")]
    assert worker.kicks == 1
    assert api.edited == [(CHAT_ID, 55, reaction_keyboard(item, with_now=True, now_marked=True))]
    kinds = conn.execute("SELECT count(*) FROM signals WHERE item_id = ?", (item,)).fetchone()
    assert kinds[0] == 0  # 反応(KPI)には書かない


def test_digest_now_board_keeps_reaction_check(conn, tmp_path) -> None:
    # 先に 👍 を押した記事で ⚡ を押しても、👍 の ✓ は残る。反応を押し直しても ⚡ の ✓ は残る
    [item] = add_digest_item_messages(conn)
    config = make_config(tmp_path)
    sent = reaction_keyboard(item, with_now=True)
    api = FakeApi(
        [
            [reaction_press(item, "up", update_id=1, markup=sent)],
            [digest_now_press(item, update_id=2)],
            [reaction_press(item, "dig", update_id=3, markup=sent)],
        ]
    )
    for _ in range(3):
        poll_once(conn, config, api, logger, dig_now_worker=FakeWorker())

    assert [markup for _, _, markup in api.edited] == [
        reaction_keyboard(item, selected="up", with_now=True),
        reaction_keyboard(item, selected="up", with_now=True, now_marked=True),
        reaction_keyboard(item, selected="dig", with_now=True, now_marked=True),
    ]


def test_reaction_on_message_without_now_button_does_not_add_it(conn, tmp_path) -> None:
    # 本文が足りなかった記事と、GH#388 より前の配信には今すぐのボタンが無い。反応で足さない
    [item] = add_digest_item_messages(conn)
    api = FakeApi([[reaction_press(item, "up", update_id=1, markup=reaction_keyboard(item))]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert api.edited == [(CHAT_ID, 55, reaction_keyboard(item, selected="up"))]


@pytest.mark.parametrize(
    ("press", "answered"),
    [
        ({"message_id": 9999}, "⚠️ この記事には対応できません"),  # digest として送っていない
        ({"chat_id": CHAT_ID + 1}, "⚠️ この記事には対応できません"),  # owner の chat 以外
    ],
)
def test_digest_now_button_rejected_unless_recorded_message(
    conn, tmp_path, press, answered
) -> None:
    [item] = add_digest_item_messages(conn)
    api = FakeApi([[digest_now_press(item, **press)]])

    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=FakeWorker())

    assert conn.execute("SELECT count(*) FROM dig_queue").fetchone()[0] == 0
    assert api.answered == [("cb1", answered)]
    assert api.edited == []


def test_digest_now_button_for_other_items_message_is_rejected(conn, tmp_path) -> None:
    # 押されたメッセージが別の記事のもの(callback_data の item id と結び付かない)
    _, other = add_digest_item_messages(conn, (55, 56))
    api = FakeApi([[digest_now_press(other, message_id=55)]])

    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=FakeWorker())

    assert conn.execute("SELECT count(*) FROM dig_queue").fetchone()[0] == 0
    assert api.answered == [("cb1", "⚠️ この記事には対応できません")]


def test_digest_now_button_refused_when_dig_is_off(conn, tmp_path) -> None:
    [item] = add_digest_item_messages(conn)
    config = replace(make_config(tmp_path), dig=DigConfig(daily_cap=0))
    api = FakeApi([[digest_now_press(item)]])

    poll_once(conn, config, api, logger, dig_now_worker=FakeWorker())

    assert conn.execute("SELECT count(*) FROM dig_queue").fetchone()[0] == 0
    assert api.answered == [("cb1", "深掘りをしない設定です")]


def test_digest_now_button_on_unsent_dig_starts_dig_now(conn, tmp_path) -> None:
    [item] = add_digest_item_messages(conn)
    conn.execute(
        "INSERT INTO dig_queue (item_id, status, source) VALUES (?, 'done', 'request')", (item,)
    )
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text) VALUES (?, 'n', 'カード')", (item,)
    )
    worker = FakeWorker()
    api = FakeApi([[digest_now_press(item)]])

    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=worker)

    assert api.answered == [("cb1", NOW_UNSENT.format(id=item))]
    assert worker.kicks == 1
    assert api.edited == [(CHAT_ID, 55, reaction_keyboard(item, with_now=True, now_marked=True))]


def test_digest_now_button_without_body_answers_and_writes_nothing(conn, tmp_path) -> None:
    [item] = add_digest_item_messages(conn, body=None)
    # 本文の無い記事のうち断るのは、リンク先から取り直せない X の投稿そのもの(GH#446)
    conn.execute(
        "UPDATE items SET canonical_url = 'https://x.com/i/web/status/9' WHERE id = ?", (item,)
    )
    worker = FakeWorker()
    api = FakeApi([[digest_now_press(item)]])

    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=worker)

    assert conn.execute("SELECT count(*) FROM dig_queue").fetchone()[0] == 0
    assert api.answered == [("cb1", f"⚠️ {item} は本文が無いため掘れません")]
    assert worker.kicks == 0


ENGLISH_BODY = "The company said that sales rose in the quarter. " * 10


def translation_press(item_id: int, *, callback_id: str = "cb1", **kwargs) -> dict:
    """digest の記事の「🇯🇵 和訳」(GH#719)。"""
    kwargs.setdefault("markup", reaction_keyboard(item_id, with_now=True, with_translation=True))
    update = digest_now_press(item_id, **kwargs)
    update["callback_query"].update({"id": callback_id, "data": f"g:{item_id}:j"})
    return update


def translation_rows(conn) -> list[tuple]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT item_id, reply_to_message_id, status FROM item_translations ORDER BY id"
        )
    ]


@pytest.mark.parametrize(
    ("marks", "second_row"),
    [
        ({}, ["⚡ 今すぐ深掘り", "🇯🇵 和訳"]),
        ({"now_marked": True}, ["⚡ 今すぐ深掘り ✓", "🇯🇵 和訳"]),
        ({"translation_marked": True}, ["⚡ 今すぐ深掘り", "🇯🇵 和訳 ✓"]),
        ({"with_now": False, "translation_marked": True}, ["🇯🇵 和訳 ✓", "⭐ 保存版"]),
        ({"with_translation": False, "kept": True}, ["⚡ 今すぐ深掘り", "⭐ 保存版 ✓"]),
    ],
)
def test_reaction_keyboard_marks_now_and_translation_separately(marks, second_row) -> None:
    board = reaction_keyboard(7, **{"with_now": True, "with_translation": True, **marks})

    assert [b["text"] for b in board["inline_keyboard"][1]] == second_row
    # 3 つあるときは、⭐ 保存版(GH#757)を次の行に送る
    assert [b["callback_data"] for row in board["inline_keyboard"][2:] for b in row] == (
        ["g:7:k"] if "⭐" not in "".join(second_row) else []
    )


def test_digest_translation_button_accepts_request(conn, tmp_path) -> None:
    [item] = add_digest_item_messages(conn, body=ENGLISH_BODY)
    worker, now_worker = FakeWorker(), FakeWorker()
    api = FakeApi([[translation_press(item)]])

    poll_once(
        conn,
        make_config(tmp_path),
        api,
        logger,
        dig_now_worker=now_worker,
        translate_worker=worker,
    )

    assert translation_rows(conn) == [(item, 55, "requested")]
    assert api.answered == [("cb1", "🇯🇵 和訳します。数分で届きます")]
    assert (worker.kicks, now_worker.kicks) == (1, 0)
    board = reaction_keyboard(item, with_now=True, with_translation=True, translation_marked=True)
    assert api.edited == [(CHAT_ID, 55, board)]
    assert api.sent == []  # 受信デーモンは和訳を作らず、送らない
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 0  # KPI には書かない
    assert conn.execute("SELECT count(*) FROM dig_queue").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("setup", "answer", "kicks", "marked"),
    [
        ("status = 'requested'", "⏳ 受け付け済みです。順番に作っています", 0, True),
        ("status = 'running'", "✍️ 和訳を作っています", 0, True),
        ("status = 'done', translation_ja = '和訳'", "🇯🇵 和訳を送り直します", 1, True),
        (
            "status = 'done', translation_ja = '和訳', sent_at = '2026-07-05T00:00:00Z'",
            "🇯🇵 和訳は送ってあります",
            0,
            True,
        ),
        # 作れなかった依頼は、押し直すと新しく受け付ける
        (
            "status = 'failed', sent_at = '2026-07-05T00:00:00Z'",
            "🇯🇵 和訳します。数分で届きます",
            1,
            True,
        ),
    ],
)
def test_digest_translation_button_pressed_again(
    conn, tmp_path, setup, answer, kicks, marked
) -> None:
    [item] = add_digest_item_messages(conn, body=ENGLISH_BODY)
    conn.execute(
        "INSERT INTO item_translations (item_id, reply_to_message_id) VALUES (?, 55)", (item,)
    )
    conn.execute(f"UPDATE item_translations SET {setup}")
    worker = FakeWorker()
    api = FakeApi([[translation_press(item)]])

    poll_once(conn, make_config(tmp_path), api, logger, translate_worker=worker)

    assert api.answered == [("cb1", answer)]
    assert worker.kicks == kicks
    board = reaction_keyboard(item, with_now=True, with_translation=True, translation_marked=marked)
    assert api.edited == [(CHAT_ID, 55, board)]


def test_digest_translation_button_redelivery_does_not_request_again(conn, tmp_path) -> None:
    # 答えた後、offset を保存する前に止まり、その間に依頼が失敗して閉じた。再配達で 2 回目を作らない
    [item] = add_digest_item_messages(conn, body=ENGLISH_BODY)
    worker = FakeWorker()
    config = make_config(tmp_path)
    poll_once(conn, config, FakeApi([[translation_press(item)]]), logger, translate_worker=worker)
    conn.execute("UPDATE item_translations SET status = 'failed'")
    api = FakeApi([[translation_press(item, update_id=2)]])

    poll_once(conn, config, api, logger, translate_worker=worker)

    assert translation_rows(conn) == [(item, 55, "failed")]
    assert api.answered == [("cb1", "🇯🇵 受け付け済みです")]
    assert worker.kicks == 1
    # 盤面は今の状態で作り直す。作れなかった依頼には ✓ を付けない(押し直せる)
    board = reaction_keyboard(item, with_now=True, with_translation=True)
    assert api.edited == [(CHAT_ID, 55, board)]


@pytest.mark.parametrize(
    ("setup", "answer", "kicks"),
    [
        ("status = 'requested'", "⏳ 受け付け済みです。順番に作っています", 0),
        ("status = 'running'", "✍️ 和訳を作っています", 0),
        ("status = 'done', translation_ja = '和訳'", "🇯🇵 和訳を送り直します", 1),
    ],
)
def test_digest_translation_button_redelivery_after_second_press_does_not_request_again(
    conn, tmp_path, setup, answer, kicks
) -> None:
    # 待っている依頼に別の押下で答えた後に止まり、その間に依頼が失敗して閉じた。その押下の再配達で
    # 新しい依頼を作らない
    [item] = add_digest_item_messages(conn, body=ENGLISH_BODY)
    conn.execute(
        "INSERT INTO item_translations (item_id, reply_to_message_id) VALUES (?, 55)", (item,)
    )
    conn.execute(f"UPDATE item_translations SET {setup}")
    worker = FakeWorker()
    api = FakeApi([[translation_press(item)], [translation_press(item, update_id=2)]])
    config = make_config(tmp_path)

    poll_once(conn, config, api, logger, translate_worker=worker)
    conn.execute("UPDATE item_translations SET status = 'failed', translation_ja = NULL")
    poll_once(conn, config, api, logger, translate_worker=worker)

    assert api.answered == [("cb1", answer), ("cb1", "🇯🇵 受け付け済みです")]
    assert translation_rows(conn) == [(item, 55, "failed")]
    assert worker.kicks == kicks


def test_digest_translation_button_redelivery_of_refused_press_repeats_the_reason(
    conn, tmp_path
) -> None:
    # 上限で断った後、offset を保存する前に止まった。再配達でも、受け付け済みとは答えない
    first, second = add_digest_item_messages(conn, (55, 56), body=ENGLISH_BODY)
    config = replace(make_config(tmp_path), dig=DigConfig(translation_daily_cap=1))
    press = translation_press(second, message_id=56, update_id=2, callback_id="cb2")
    api = FakeApi([[translation_press(first), press], [{**press, "update_id": 3}]])
    for _ in range(2):
        poll_once(conn, config, api, logger, translate_worker=FakeWorker())

    refused = "⚠️ 今日の和訳の上限(1 件)に達しました。明日また押してください"
    assert [text for callback, text in api.answered if callback == "cb2"] == [refused] * 2
    assert translation_rows(conn) == [(first, 55, "requested")]


@pytest.mark.parametrize("press", [{"message_id": 9999}, {"chat_id": CHAT_ID + 1}])
def test_digest_translation_button_rejected_unless_recorded_message(conn, tmp_path, press) -> None:
    [item] = add_digest_item_messages(conn, body=ENGLISH_BODY)
    worker = FakeWorker()
    api = FakeApi([[translation_press(item, **press)]])

    poll_once(conn, make_config(tmp_path), api, logger, translate_worker=worker)

    assert translation_rows(conn) == []
    assert api.answered == [("cb1", "⚠️ この記事には対応できません")]
    assert (api.edited, worker.kicks) == ([], 0)


def test_digest_translation_button_refused_when_off(conn, tmp_path) -> None:
    [item] = add_digest_item_messages(conn, body=ENGLISH_BODY)
    config = replace(make_config(tmp_path), dig=DigConfig(translation_daily_cap=0))
    worker = FakeWorker()
    api = FakeApi([[translation_press(item)]])

    poll_once(conn, config, api, logger, translate_worker=worker)

    assert translation_rows(conn) == []
    assert api.answered == [("cb1", "和訳をしない設定です")]
    assert worker.kicks == 0


def test_digest_translation_button_answers_capped_and_unavailable(conn, tmp_path) -> None:
    first, second, expired = add_digest_item_messages(conn, (55, 56, 57), body=ENGLISH_BODY)
    conn.execute("UPDATE documents SET extracted_text = NULL WHERE item_id = ?", (expired,))
    config = replace(make_config(tmp_path), dig=DigConfig(translation_daily_cap=1))
    worker = FakeWorker()
    presses = [
        translation_press(item, message_id=message_id, update_id=n, callback_id=f"cb{n}")
        for n, (item, message_id) in enumerate(((first, 55), (second, 56), (expired, 57)), start=1)
    ]
    api = FakeApi([presses])

    poll_once(conn, config, api, logger, now_fn=lambda: datetime.now(JST), translate_worker=worker)

    assert translation_rows(conn) == [(first, 55, "requested")]
    assert [text for _, text in api.answered] == [
        "🇯🇵 和訳します。数分で届きます",
        "⚠️ 今日の和訳の上限(1 件)に達しました。明日また押してください",
        "⚠️ この記事は和訳できません(本文の保存の期間が過ぎました)",
    ]
    assert worker.kicks == 1


def test_digest_translation_board_keeps_other_marks(conn, tmp_path) -> None:
    # 和訳・反応・今すぐを順に押しても、前に押したボタンの ✓ は残る
    [item] = add_digest_item_messages(conn, body=ENGLISH_BODY)
    config = make_config(tmp_path)
    sent = reaction_keyboard(item, with_now=True, with_translation=True)
    api = FakeApi(
        [
            [translation_press(item, update_id=1, callback_id="t")],
            [reaction_press(item, "up", update_id=2, markup=sent)],
            [digest_now_press(item, update_id=3, markup=sent)],
        ]
    )
    for _ in range(3):
        poll_once(
            conn,
            config,
            api,
            logger,
            dig_now_worker=FakeWorker(),
            translate_worker=FakeWorker(),
        )

    marks = {"with_now": True, "with_translation": True, "translation_marked": True}
    assert [markup for _, _, markup in api.edited] == [
        reaction_keyboard(item, **marks),
        reaction_keyboard(item, selected="up", **marks),
        reaction_keyboard(item, selected="up", now_marked=True, **marks),
    ]


def test_digest_translation_press_keeps_earlier_marks(conn, tmp_path) -> None:
    # 反応と今すぐを先に押してから和訳を押しても、先の ✓ は残る
    [item] = add_digest_item_messages(conn, body=ENGLISH_BODY)
    sent = reaction_keyboard(item, with_now=True, with_translation=True)
    presses = [
        reaction_press(item, "up", update_id=1, markup=sent),
        digest_now_press(item, update_id=2, markup=sent),
        translation_press(item, update_id=3, callback_id="t", markup=sent),
    ]
    api = FakeApi([presses])

    poll_once(
        conn,
        make_config(tmp_path),
        api,
        logger,
        dig_now_worker=FakeWorker(),
        translate_worker=FakeWorker(),
    )

    assert api.edited[-1][2] == reaction_keyboard(
        item,
        selected="up",
        with_now=True,
        now_marked=True,
        with_translation=True,
        translation_marked=True,
    )


# 2 つ目の台帳だけが書けないときも、依頼だけを残さない
@pytest.mark.parametrize("table", ["item_translations", "processed_callbacks"])
def test_digest_translation_button_db_error_asks_to_press_again(conn, tmp_path, table) -> None:
    [item] = add_digest_item_messages(conn, body=ENGLISH_BODY)
    conn.execute(
        f"CREATE TRIGGER refuse BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'refused'); END"
    )
    worker = FakeWorker()
    api = FakeApi([[translation_press(item)]])

    poll_once(conn, make_config(tmp_path), api, logger, translate_worker=worker)

    assert api.answered == [("cb1", "⚠️ 受け付けに失敗、もう一度押してください")]
    assert (api.edited, worker.kicks) == ([], 0)
    assert translation_rows(conn) == []
    # callback を処理済みにしていないので、押し直しも再配達も受け付けられる
    assert conn.execute("SELECT count(*) FROM processed_callbacks").fetchone()[0] == 0


def test_digest_now_board_uses_latest_reaction_by_created_at(conn, tmp_path) -> None:
    # 反応の最新は KPI と同じく created_at の最新(同じ秒は id の大きい方。設計 01 §7)。挿入の順と
    # 時刻が逆でも、盤面の ✓ は集計上の最新に合わせる
    [item] = add_digest_item_messages(conn)
    history = (("useful", "2026-07-05T10:00:00Z"), ("noise", "2026-07-05T09:00:00Z"))
    for value, created_at in history:
        conn.execute(
            "INSERT INTO signals (kind, item_id, value, signal_date, created_at) "
            "VALUES ('reaction', ?, ?, '2026-07-05', ?)",
            (item, value, created_at),
        )
    api = FakeApi([[digest_now_press(item)]])

    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=FakeWorker())

    assert api.edited == [
        (CHAT_ID, 55, reaction_keyboard(item, selected="up", with_now=True, now_marked=True))
    ]


# --- ヘッダの出来事の調査のボタン(GH#415 の 4 本目) ---


HEADER_MESSAGE_ID = 54


def add_header_with_buttons(conn, labels=("障害", "人事", "決算"), *, sources=True) -> int:
    """今日の digest のヘッダを、調査のボタンと出来事の写しを付けて送ったことにする。"""
    a = add_item(conn, "https://a/header")
    trend = json.dumps(
        {
            "events": [
                {
                    "label": label,
                    "summary": f"{label}の要約",
                    "item_ids": [a] if sources else [],
                    "source_ids": [a] if sources else [],
                }
                for label in labels
            ]
        },
        ensure_ascii=False,
    )
    digest_id = add_digest(conn, [a], trend_json=trend)
    conn.execute(
        "INSERT INTO digest_messages (digest_id, item_id, message_id, news_json) "
        "VALUES (?, NULL, ?, ?)",
        (digest_id, HEADER_MESSAGE_ID, trend),
    )
    return digest_id


def investigate_press(
    digest_id: int,
    number: int,
    *,
    update_id: int = 1,
    message_id: object = HEADER_MESSAGE_ID,
    chat_id: object = CHAT_ID,
    data: str | None = None,
) -> dict:
    update = make_callback_update(0, update_id=update_id, data=data or f"e:{digest_id}:{number}")
    message = update["callback_query"]["message"]
    message.update({"message_id": message_id, "chat": {"id": chat_id}})
    return update


def investigations(conn) -> list[tuple]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT event_index, label, status, request_callback_id FROM news_investigations "
            "ORDER BY id"
        )
    ]


def entries_of(conn, digest_id):
    from app.models import parse_news_json

    row = conn.execute("SELECT trend_json FROM digests WHERE id = ?", (digest_id,)).fetchone()
    return parse_news_json(row[0])


def test_investigate_button_requests_the_event_and_starts_dig_now(conn, tmp_path) -> None:
    from app.delivery.telegram import investigate_keyboard

    digest_id = add_header_with_buttons(conn)
    worker = FakeWorker()
    api = FakeApi([[investigate_press(digest_id, 2)]])

    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=worker)

    assert investigations(conn) == [(2, "人事", "requested", "cb1")]
    assert api.answered == [("cb1", "🔎 2 件目を調べます。数分でカードが届きます")]
    assert worker.kicks == 1
    # 押した出来事のボタンに ✓ を付ける
    assert api.edited == [
        (
            CHAT_ID,
            HEADER_MESSAGE_ID,
            investigate_keyboard(digest_id, entries_of(conn, digest_id), marked={2}),
        )
    ]
    assert api.edited[0][2]["inline_keyboard"][0][1]["text"] == "🔎 2 ✓"


def test_investigate_button_pressed_again_is_answered_without_a_second_request(
    conn, tmp_path
) -> None:
    digest_id = add_header_with_buttons(conn)
    worker = FakeWorker()
    config = make_config(tmp_path)
    api = FakeApi(
        [
            [investigate_press(digest_id, 1, update_id=1)],
            [investigate_press(digest_id, 1, update_id=2)],
        ]
    )
    for _ in range(2):
        poll_once(conn, config, api, logger, dig_now_worker=worker)

    assert investigations(conn) == [(1, "障害", "requested", "cb2")]
    assert api.answered[1] == ("cb2", "🔎 1 件目は受け付け済みです。順番に調べます")
    assert worker.kicks == 1


def test_investigate_button_after_a_request_from_outside(conn, tmp_path) -> None:
    from app.investigate_ledger import delivered_event_generation, request_investigation

    digest_id = add_header_with_buttons(conn)
    for number, entry in enumerate(entries_of(conn, digest_id)[:2], start=1):
        generation = delivered_event_generation(conn, digest_id, number, entry)
        request_investigation(conn, digest_id, generation, number, entry, telegram=False)
    api = FakeApi([[investigate_press(digest_id, 1)]])
    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=FakeWorker())
    assert api.answered == [("cb1", "🔎 1 件目は受け付け済みです。順番に調べます")]
    rows = conn.execute("SELECT telegram FROM news_investigations ORDER BY id").fetchall()
    assert [row[0] for row in rows] == [1, 0]
    # 外のアプリからだけ頼まれた出来事には ✓ を付けない(押せばカードが届く)
    buttons = [button["text"] for button in api.edited[0][2]["inline_keyboard"][0]]
    assert buttons[:2] == ["🔎 1 ✓", "🔎 2"]


def test_investigate_buttons_with_same_label_are_separate(conn, tmp_path) -> None:
    digest_id = add_header_with_buttons(conn, labels=("同じ見出し", "同じ見出し"))
    config = make_config(tmp_path)
    first = FakeApi([[investigate_press(digest_id, 1, update_id=1)]])
    second = FakeApi([[investigate_press(digest_id, 2, update_id=2)]])
    poll_once(conn, config, first, logger, dig_now_worker=FakeWorker())
    poll_once(conn, config, second, logger, dig_now_worker=FakeWorker())

    rows = conn.execute(
        "SELECT generation_key, event_index, label FROM news_investigations ORDER BY id"
    ).fetchall()
    assert [tuple(row) for row in rows] == [
        ("header:1", 1, "同じ見出し"),
        ("header:1", 2, "同じ見出し"),
    ]
    assert [button["text"] for button in first.edited[0][2]["inline_keyboard"][0]] == [
        "🔎 1 ✓",
        "🔎 2",
    ]
    assert [button["text"] for button in second.edited[0][2]["inline_keyboard"][0]] == [
        "🔎 1 ✓",
        "🔎 2 ✓",
    ]


def test_investigation_after_replacement_uses_new_header_generation(conn, tmp_path) -> None:
    digest_id = add_header_with_buttons(conn, labels=("同じ見出し",))
    config = make_config(tmp_path)
    poll_once(
        conn,
        config,
        FakeApi([[investigate_press(digest_id, 1, update_id=1)]]),
        logger,
        dig_now_worker=FakeWorker(),
    )
    conn.execute(
        "UPDATE digest_messages SET superseded_at = '2026-11-14T00:00:00Z' WHERE digest_id = ?",
        (digest_id,),
    )
    old = conn.execute(
        "SELECT news_json FROM digest_messages WHERE digest_id = ?", (digest_id,)
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO digest_messages (digest_id, message_id, news_json) VALUES (?, 55, ?)",
        (digest_id, old),
    )
    api = FakeApi([[investigate_press(digest_id, 1, update_id=2, message_id=55)]])
    poll_once(conn, config, api, logger, dig_now_worker=FakeWorker())

    assert [
        (row[0], row[1])
        for row in conn.execute(
            "SELECT generation_key, event_index FROM news_investigations ORDER BY id"
        )
    ] == [("header:1", 1), ("header:2", 1)]
    assert api.answered == [("cb2", "🔎 1 件目を調べます。数分でカードが届きます")]


def test_investigate_button_redelivery_does_not_reopen_a_failed_request(conn, tmp_path) -> None:
    # 答えた後、offset を保存する前に止まって同じ callback が再配達されても、失敗して閉じた依頼を
    # 受け付け直さない。押し直した callback は受け付け直す
    digest_id = add_header_with_buttons(conn)
    worker = FakeWorker()
    config = make_config(tmp_path)
    poll_once(
        conn, config, FakeApi([[investigate_press(digest_id, 1)]]), logger, dig_now_worker=worker
    )
    conn.execute("UPDATE news_investigations SET status = 'failed'")

    redelivered = FakeApi([[investigate_press(digest_id, 1, update_id=1)]])
    poll_once(conn, config, redelivered, logger, dig_now_worker=worker)
    assert investigations(conn)[0][2] == "failed"
    assert redelivered.answered == [
        ("cb1", "⚠️ 1 件目は調べられませんでした。もう一度押してください")
    ]
    # 失敗して閉じた出来事のボタンには ✓ を付けない
    [(_, _, board)] = redelivered.edited
    assert [b["text"] for b in board["inline_keyboard"][0]] == ["🔎 1", "🔎 2", "🔎 3"]

    again = FakeApi([[investigate_press(digest_id, 1, update_id=2)]])
    poll_once(conn, config, again, logger, dig_now_worker=worker)
    assert investigations(conn) == [(1, "障害", "requested", "cb2")]
    assert worker.kicks == 2


def test_investigate_button_reads_the_snapshot_of_the_pressed_header(conn, tmp_path) -> None:
    # --force の置換で trend_json の出来事が入れ替わっても、押したメッセージに載っていた
    # 出来事を調べる(置換の前の世代のヘッダも)
    digest_id = add_header_with_buttons(conn)
    conn.execute(
        "UPDATE digests SET trend_json = ? WHERE id = ?",
        (
            json.dumps({"events": [{"label": "別の出来事", "summary": "s", "item_ids": [1]}]}),
            digest_id,
        ),
    )
    conn.execute("UPDATE digest_messages SET superseded_at = '2026-11-14T00:00:00Z'")
    api = FakeApi([[investigate_press(digest_id, 3)]])
    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=FakeWorker())
    assert investigations(conn) == [(3, "決算", "requested", "cb1")]


@pytest.mark.parametrize(
    "case",
    ["other_chat", "item_message", "no_snapshot", "other_digest", "zero", "beyond", "no_message"],
)
def test_investigate_button_not_tied_to_a_header_is_rejected(conn, tmp_path, case) -> None:
    digest_id = add_header_with_buttons(conn)
    press = {
        "other_chat": lambda: investigate_press(digest_id, 1, chat_id=CHAT_ID + 1),
        "item_message": lambda: investigate_press(digest_id, 1, message_id=55),
        "no_snapshot": lambda: investigate_press(digest_id, 1),
        "other_digest": lambda: investigate_press(digest_id + 1, 1),
        "zero": lambda: investigate_press(digest_id, 0),
        "beyond": lambda: investigate_press(digest_id, 4),  # 写しは 3 件
        "no_message": lambda: investigate_press(digest_id, 1, message_id="54"),
    }[case]()
    if case == "item_message":  # 記事の行(写しは無い)
        conn.execute(
            "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (?, 1, 55)",
            (digest_id,),
        )
    if case == "no_snapshot":  # ボタンを付けずに送ったヘッダ(この PR より前の配信など)
        conn.execute("UPDATE digest_messages SET news_json = NULL")
    worker = FakeWorker()
    api = FakeApi([[press]])
    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=worker)
    assert investigations(conn) == []
    assert api.answered == [("cb1", "⚠️ この出来事には対応できません")]
    assert (worker.kicks, api.edited) == (0, [])


def test_investigate_button_when_dig_is_off(conn, tmp_path) -> None:
    digest_id = add_header_with_buttons(conn)
    off = replace(make_config(tmp_path), dig=DigConfig(daily_cap=0))
    api = FakeApi([[investigate_press(digest_id, 1)]])
    poll_once(conn, off, api, logger, dig_now_worker=FakeWorker())
    assert api.answered == [("cb1", "深掘りをしない設定です")] and investigations(conn) == []


def test_investigate_button_for_an_event_without_sources(conn, tmp_path) -> None:
    # 材料の記事の無い出来事にはボタンを付けないが、届いても依頼にしない
    digest_id = add_header_with_buttons(conn, sources=False)
    api = FakeApi([[investigate_press(digest_id, 1)]])
    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=FakeWorker())
    assert api.answered == [("cb1", "⚠️ 1 件目には材料の記事がありません")]
    assert investigations(conn) == [] and api.edited == []


def test_investigate_button_resends_a_made_but_unsent_card(conn, tmp_path) -> None:
    digest_id = add_header_with_buttons(conn)
    config = make_config(tmp_path)
    poll_once(
        conn,
        config,
        FakeApi([[investigate_press(digest_id, 1)]]),
        logger,
        dig_now_worker=FakeWorker(),
    )
    conn.execute("UPDATE news_investigations SET status = 'done', note_name = 'n', card_text = 'c'")
    worker = FakeWorker()
    api = FakeApi([[investigate_press(digest_id, 1, update_id=2)]])
    poll_once(conn, config, api, logger, dig_now_worker=worker)
    assert api.answered == [("cb2", "🔎 1 件目は調べ終えています。カードを送り直します")]
    assert worker.kicks == 1  # 送れていないカードを送り直す


def test_investigate_button_starts_dig_now_even_if_answer_expired(conn, tmp_path) -> None:
    # 答えが期限切れで失敗しても、子の起動は試みる(次の見回りまで最大 10 分待たせない。GH#730)
    class ExpiredApi(FakeApi):
        def answer_callback_query(self, callback_query_id, *, text=None):
            raise DeliveryError("query is too old")

    worker = FakeWorker()
    api = ExpiredApi([[investigate_press(add_header_with_buttons(conn), 1)]])

    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=worker)

    assert worker.kicks == 1


@pytest.mark.parametrize("data", ["e:1:²", "e:1:12", "e:x:1", "e:1:1:1"])
def test_malformed_investigate_callback_is_discarded(conn, tmp_path, data) -> None:
    digest_id = add_header_with_buttons(conn)
    assert digest_id == 1
    api = FakeApi([[investigate_press(digest_id, 1, data=data)]])
    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=FakeWorker())
    assert api.answered == [("cb1", None)] and investigations(conn) == []


# --- ヘッダの今の重点を外す・戻すボタン(GH#433 の 3 本目) ---


def add_header_with_focus(conn, *, with_news: bool = True) -> tuple[int, list[int]]:
    """今日の digest のヘッダを、今の重点のボタン(と調査のボタン)と写しを付けて送ったことにする。"""
    from app.models import FocusEntry, focus_to_json

    ids = [
        conn.execute(
            "INSERT INTO focus_topics (name, status) VALUES (?, 'active')", (name,)
        ).lastrowid
        for name in ("A", "B")
    ]
    focus = focus_to_json([FocusEntry(ids[0], "A", 3), FocusEntry(ids[1], "B", 2)])
    digest_id = add_header_with_buttons(conn) if with_news else add_digest(conn, [])
    if with_news:
        conn.execute("UPDATE digest_messages SET focus_json = ?", (focus,))
    else:
        conn.execute(
            "INSERT INTO digest_messages (digest_id, item_id, message_id, focus_json) "
            "VALUES (?, NULL, ?, ?)",
            (digest_id, HEADER_MESSAGE_ID, focus),
        )
    return digest_id, ids


def focus_press(digest_id, number, *, restore=False, update_id=1, **kwargs) -> dict:
    prefix = "u" if restore else "t"
    return investigate_press(
        digest_id, number, update_id=update_id, data=f"{prefix}:{digest_id}:{number}", **kwargs
    )


def topic_status(conn, topic_id) -> tuple:
    row = conn.execute(
        "SELECT status, dismissed_at IS NOT NULL FROM focus_topics WHERE id = ?", (topic_id,)
    ).fetchone()
    return tuple(row)


def test_focus_dismiss_button_dismisses_and_keeps_investigate_buttons(conn, tmp_path) -> None:
    digest_id, (a, b) = add_header_with_focus(conn)
    api = FakeApi([[focus_press(digest_id, 2)], [focus_press(digest_id, 2, update_id=2)]])

    poll_once(conn, make_config(tmp_path), api, logger)
    assert topic_status(conn, b) == ("dismissed", 1)
    assert topic_status(conn, a) == ("active", 0)
    assert api.answered == [("cb1", "🎯 外しました。重みが上がっても戻しません")]
    keyboard = api.edited[0][2]["inline_keyboard"]
    assert [button["text"] for button in keyboard[0]] == ["🔎 1", "🔎 2", "🔎 3"]
    assert keyboard[1] == [
        {"text": "🎯 外す: A", "callback_data": f"t:{digest_id}:1"},
        {"text": "↩️ 戻す: B", "callback_data": f"u:{digest_id}:2"},
    ]

    poll_once(conn, make_config(tmp_path), api, logger)  # 同じ「外す」がもう一度届いた
    assert topic_status(conn, b) == ("dismissed", 1)
    assert api.answered[-1] == ("cb2", "🎯 外し済みです")


def test_focus_restore_button_returns_the_topic_to_candidates(conn, tmp_path) -> None:
    digest_id, (a, b) = add_header_with_focus(conn, with_news=False)
    conn.execute(
        "UPDATE focus_topics SET status = 'dismissed', dismissed_at = '2026-11-20T00:00:00Z' "
        "WHERE id = ?",
        (a,),
    )
    api = FakeApi(
        [
            [focus_press(digest_id, 1, restore=True)],
            [focus_press(digest_id, 1, restore=True, update_id=2)],
        ]
    )

    poll_once(conn, make_config(tmp_path), api, logger)
    assert topic_status(conn, a) == ("candidate", 0)
    assert api.answered == [("cb1", "↩️ 戻しました。次の朝から重みで決めます")]
    assert api.edited[0][2] == {
        "inline_keyboard": [
            [
                {"text": "🎯 外す: A", "callback_data": f"t:{digest_id}:1"},
                {"text": "🎯 外す: B", "callback_data": f"t:{digest_id}:2"},
            ]
        ]
    }

    poll_once(conn, make_config(tmp_path), api, logger)
    assert api.answered[-1] == ("cb2", "↩️ 外していません")


def test_investigate_button_keeps_the_focus_buttons(conn, tmp_path) -> None:
    digest_id, (a, b) = add_header_with_focus(conn)
    conn.execute(
        "UPDATE focus_topics SET status = 'dismissed', dismissed_at = '2026-11-20T00:00:00Z' "
        "WHERE id = ?",
        (b,),
    )
    api = FakeApi([[investigate_press(digest_id, 1)]])
    poll_once(conn, make_config(tmp_path), api, logger, dig_now_worker=FakeWorker())
    keyboard = api.edited[0][2]["inline_keyboard"]
    assert keyboard[0][0]["text"] == "🔎 1 ✓"
    assert [button["text"] for button in keyboard[1]] == ["🎯 外す: A", "↩️ 戻す: B"]


@pytest.mark.parametrize(
    "case", ["other_chat", "no_snapshot", "other_digest", "zero", "beyond", "missing_topic"]
)
def test_focus_button_not_tied_to_a_header_is_rejected(conn, tmp_path, case) -> None:
    digest_id, (a, b) = add_header_with_focus(conn)
    press = {
        "other_chat": lambda: focus_press(digest_id, 1, chat_id=CHAT_ID + 1),
        "no_snapshot": lambda: focus_press(digest_id, 1),
        "other_digest": lambda: focus_press(digest_id + 1, 1),
        "zero": lambda: focus_press(digest_id, 0),
        "beyond": lambda: focus_press(digest_id, 3),  # 写しは 2 件
        "missing_topic": lambda: focus_press(digest_id, 1),
    }[case]()
    if case == "no_snapshot":  # 重点のボタンを付けずに送ったヘッダ(この PR より前の配信など)
        conn.execute("UPDATE digest_messages SET focus_json = NULL")
    if case == "missing_topic":  # 写しの話題が台帳に無い
        conn.execute("DELETE FROM focus_topics WHERE id = ?", (a,))
    api = FakeApi([[press]])
    poll_once(conn, make_config(tmp_path), api, logger)
    assert api.answered == [("cb1", "⚠️ この話題には対応できません")]
    assert api.edited == []
    statuses = [row[0] for row in conn.execute("SELECT status FROM focus_topics")]
    assert "dismissed" not in statuses
