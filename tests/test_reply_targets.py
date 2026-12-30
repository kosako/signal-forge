"""和訳と 📖 詳しくのメッセージへのリプライを、記事への感想として受け付ける(GH#841)。"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from app.config import Config
from app.db import apply_migrations, connect
from app.delivery.poller import poll_once
from app.delivery.poller_messages import NO_URL_GUIDE, NOTED, NOTED_PROJECTED
from app.item_translation import FAILED_NOTICE, run_translations
from app.logs import JsonLinesFormatter
from tests.test_followup_buttons import add_marked_item, press
from tests.test_item_translation import ENGLISH, Engine, request
from tests.test_item_translation import add_item as add_article
from tests.test_poller import (
    CHAT_ID,
    DeliveryError,
    FakeApi,
    FakeWorker,
    RedeliveringApi,
    add_translated_card,
    answer_config,
    card_reply,
    dig_button,
    make_message_update,
    translation_sent_at,
)

logger = logging.getLogger("test-reply-targets")

QUEUED = "📝 記録しました。返事を作っています(数分かかることがあります)"
REFUSED = "⚠️ 取り下げた記事のため、感想と質問は受け付けません"
LONG = "\n\n".join(f"{n}" + "あ" * 3000 for n in range(3))  # 3 通に分かれる
SOURCES = ["card", "article", "detail"]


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


def translate(conn, config: Config, api: FakeApi, engine: Engine) -> None:
    """`intel translate` と同じく、返信で送る。"""
    run_translations(
        conn,
        config,
        lambda _effort: engine,
        lambda reply_to, text: api.send_message(CHAT_ID, text, reply_to_message_id=reply_to),
        logger,
    )


def send(conn, config: Config, source: str, api: FakeApi | None = None) -> tuple[int, FakeApi]:
    """記事の文を送る。送ったメッセージの id は、FakeApi が 901 から順に振る。"""
    api = api or FakeApi()
    if source == "article":  # 記事と追い掛けの和訳。1 行ずつ訳文の行になる
        item = add_article(conn, body=ENGLISH)
        request(conn, config, item)
        translate(conn, config, api, Engine("\n".join("訳" * 3000 for _ in range(3))))
        return item, api
    if source == "card":
        item, dig_id = add_translated_card(conn, LONG)
        update = dig_button(dig_id, "j")
    else:
        item = add_marked_item(conn)
        update = press(item, "m")
    api._batches.append([update])
    poll_once(conn, config, api, logger)
    return item, api


def sent_ids(api: FakeApi) -> list[int]:
    return [901 + index for index in range(len(api.sent))]


def reply(conn, config: Config, reply_to: object, text: str = "よさそう", **ids) -> list[str]:
    """リプライを 1 件受けて、返した文を返す。"""
    api = FakeApi([[card_reply(text, reply_to, **ids)]])
    poll_once(conn, config, api, logger, answer_worker=FakeWorker())
    return [text for _, text in api.sent]


def notes(conn) -> list[tuple]:
    return [tuple(row) for row in conn.execute("SELECT item_id, note FROM item_notes ORDER BY id")]


def questions(conn) -> list[tuple]:
    rows = conn.execute("SELECT dig_result_id, question FROM dig_questions ORDER BY id")
    return [tuple(row) for row in rows]


def targets(conn) -> list[tuple]:
    rows = conn.execute("SELECT message_id, item_id, dig_result_id FROM reply_targets ORDER BY 1")
    return [tuple(row) for row in rows]


@pytest.mark.parametrize(("source", "parts"), [("card", 3), ("article", 3), ("detail", 1)])
def test_reply_to_any_part_is_a_note_on_the_item(conn, config, source, parts) -> None:
    # URL を含む感想も、投入ではなく感想にする。カードの和訳なら、カードと同じく返事も作る
    item, api = send(conn, config, source)
    assert len(api.sent) == parts
    dig = conn.execute("SELECT id FROM dig_results").fetchone()
    expected = []
    for index, message_id in enumerate(sent_ids(api)):
        text = f"感想 {index} https://b.example/{index}"
        answers = reply(conn, config, message_id, text, message_id=80 + index)
        assert answers == [QUEUED if source == "card" else NOTED]
        expected.append(text)

    assert notes(conn) == [(item, text) for text in expected]
    assert questions(conn) == ([(dig["id"], text) for text in expected] if dig else [])
    manual = "SELECT count(*) FROM items WHERE canonical_url LIKE 'https://b.example/%'"
    assert conn.execute(manual).fetchone()[0] == 0


@pytest.mark.parametrize("source", SOURCES)
def test_redelivered_reply_is_recorded_once(conn, config, source) -> None:
    item, _ = send(conn, config, source)
    update = card_reply("よさそう", 901, update_id=5)
    api = RedeliveringApi([update])
    poll_once(conn, config, api, logger)
    conn.execute("DELETE FROM telegram_state")  # offset を保存する前に止まった
    poll_once(conn, config, api, logger)

    assert notes(conn) == [(item, "よさそう")]
    assert len(questions(conn)) == (source == "card")
    assert len(api.sent) == 1


@pytest.mark.parametrize("source", SOURCES)
def test_reply_on_a_withdrawn_article_is_refused(conn, config, source) -> None:
    item, _ = send(conn, config, source)
    conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', ?)", (item,))

    assert reply(conn, config, 901) == [REFUSED]
    assert (notes(conn), questions(conn)) == ([], [])


def test_obsidian_is_promised_only_for_delivered_articles(conn, config) -> None:
    # export が感想を書き出すのは、ダイジェストで記事として送ったものだけ(GH#229)
    item, _ = send(conn, config, "article")
    assert reply(conn, config, 901) == [NOTED]
    conn.execute(
        "INSERT INTO digests (id, digest_date, markdown, item_ids, item_count) "
        "VALUES (1, '2026-12-20', '# md', '[]', 0)"
    )
    conn.execute(
        "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (1, ?, 500)", (item,)
    )
    assert reply(conn, config, 901, message_id=82) == [NOTED_PROJECTED]


@pytest.mark.parametrize("source", SOURCES)
def test_message_is_sent_once_even_if_it_cannot_be_linked(conn, config, caplog, source) -> None:
    # 対応を残せなくても、送り終えたことは記録し、送り直さない。リプライには案内を返す
    conn.execute(
        "CREATE TRIGGER broken BEFORE INSERT ON reply_targets "
        "BEGIN SELECT RAISE(ABORT, '故障'); END"
    )
    with caplog.at_level(logging.WARNING):
        item, api = send(conn, config, source)
    sent = len(api.sent)
    assert sent == (1 if source == "detail" else 3)
    warned = [record for record in caplog.records if "結び付けられなかった" in record.message]
    assert [record.item_id for record in warned] == [item] * sent
    assert conn.execute("SELECT count(*) FROM failed_updates").fetchone()[0] == 0

    if source == "card":  # 押し直しても送らない
        dig_id = conn.execute("SELECT id FROM dig_results").fetchone()["id"]
        assert translation_sent_at(conn, dig_id) is not None
        api._batches.append([dig_button(dig_id, "j", update_id=2)])
        poll_once(conn, config, api, logger)
    elif source == "article":
        translate(conn, config, api, Engine())
    else:  # 同じ callback の再配達
        api._batches.append([press(item, "m", update_id=2)])
        poll_once(conn, config, api, logger)
    assert len(api.sent) == sent
    assert reply(conn, config, 901) == [NO_URL_GUIDE]


def test_part_sent_again_after_a_stop_is_linked_twice(conn, config) -> None:
    # 送った数を書けずに終わった通は、次の実行でもう一度送る。届いたどちらへのリプライも受け付ける
    conn.execute(
        "CREATE TRIGGER broken BEFORE UPDATE OF sent_parts ON item_translations "
        "BEGIN SELECT RAISE(ABORT, '故障'); END"
    )
    item, api = send(conn, config, "article")
    assert len(api.sent) == 1
    conn.execute("DROP TRIGGER broken")
    translate(conn, config, api, Engine())

    assert len(api.sent) == 4
    assert targets(conn) == [(message_id, item, None) for message_id in sent_ids(api)]


class FailSecond(FakeApi):
    """2 通目の和訳だけを落とす。"""

    def send_message(self, chat_id, text, **options) -> int:
        if text.startswith("<b>🇯🇵 和訳 2/"):
            raise DeliveryError("Telegram sendMessage が失敗: HTTP 500")
        return super().send_message(chat_id, text, **options)


@pytest.mark.parametrize("source", ["card", "article"])
def test_parts_sent_before_a_failure_are_linked_but_the_notice_is_not(conn, config, source) -> None:
    # 送りきれなかった知らせ(カードだけが送る)への「もう一度」を、感想にしない
    item, api = send(conn, config, source, FailSecond())
    assert len(api.sent) == (2 if source == "card" else 1)
    assert [row[:2] for row in targets(conn)] == [(901, item)]
    if source == "card":
        assert reply(conn, config, 902, "もう一度") == [NO_URL_GUIDE]
        assert notes(conn) == []


def test_notice_of_a_failed_translation_is_not_linked(conn, config) -> None:
    request(conn, config, add_article(conn))
    api = FakeApi()
    translate(conn, config, api, Engine(error=RuntimeError("故障")))
    assert [text for _, text in api.sent] == [FAILED_NOTICE]

    assert targets(conn) == []
    assert reply(conn, config, 901, "もう一度") == [NO_URL_GUIDE]
    assert notes(conn) == []


def test_reused_message_id_belongs_to_the_newer_article(conn, config) -> None:
    # bot を替えると番号が最初からになり、同じ chat でも重なりうる
    send(conn, config, "card")
    item, _ = send(conn, config, "article")
    assert reply(conn, config, 901) == [NOTED]
    assert (notes(conn), questions(conn)) == ([(item, "よさそう")], [])


@pytest.mark.parametrize("source", SOURCES)
def test_reply_in_another_chat_is_not_matched(conn, config, source) -> None:
    # message_id は chat ごとの番号。配信先を変えた後の同じ番号は、別のメッセージ
    item, _ = send(conn, config, source)
    moved = replace(config, telegram=replace(config.telegram, owner_chat_id=CHAT_ID + 1))
    update = card_reply("もう一度", 901)
    update["message"]["chat"] = {"id": CHAT_ID + 1}
    api = FakeApi([[update]])
    poll_once(conn, moved, api, logger)
    assert api.sent == [(CHAT_ID + 1, NO_URL_GUIDE)]
    assert (notes(conn), questions(conn)) == ([], [])

    assert len(reply(conn, config, 901)) == 1  # 元の chat では、今までどおり受け付ける
    assert notes(conn) == [(item, "よさそう")]


@pytest.mark.parametrize("dig", [False, True])
@pytest.mark.parametrize("malformed", [True, "1", 1.0, None])
def test_malformed_reply_target_is_not_matched(conn, config, malformed, dig) -> None:
    item, dig_id = add_translated_card(conn)
    conn.execute(
        "INSERT INTO reply_targets (chat_id, message_id, item_id, dig_result_id) "
        "VALUES (?, 1, ?, ?)",
        (CHAT_ID, item, dig_id if dig else None),
    )
    assert reply(conn, config, malformed) == [NO_URL_GUIDE]
    assert notes(conn) == []


@pytest.mark.parametrize(
    ("update", "replied"),
    [
        (make_message_update("秘密の感想"), False),
        (card_reply("秘密の感想", 999), True),
        (make_message_update(None), False),
    ],
)
def test_unrecorded_message_leaves_a_trace_without_its_text(
    conn, config, caplog, update, replied
) -> None:
    api = FakeApi([[update]])
    with caplog.at_level(logging.INFO):
        poll_once(conn, config, api, logger)

    assert api.sent == [(CHAT_ID, NO_URL_GUIDE)]
    assert "記録していません" in NO_URL_GUIDE
    lines = [json.loads(JsonLinesFormatter().format(record)) for record in caplog.records]
    assert [(line["msg"], line["extra"]) for line in lines] == [
        ("記録しないメッセージに案内を返す", {"reply": replied})
    ]
    assert "秘密" not in json.dumps(lines, ensure_ascii=False)
