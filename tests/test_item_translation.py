"""記事の和訳(GH#719。設計 06 §10)の台帳・生成・送信。"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app import item_translation
from app.body_translation import TranslationChunk, TranslationSection
from app.config import Config, DigConfig, RetentionConfig
from app.db import apply_migrations, connect
from app.db_lock import db_side_lock
from app.delivery.telegram import TRANSLATION_MAX_MESSAGES
from app.item_translation import (
    _LOCK_SUFFIX,
    CUT_NOTE,
    EXPIRED_NOTICE,
    FAILED_NOTICE,
    NO_SOURCE_NOTICE,
    run_translations,
)
from app.item_translation_ledger import (
    has_translation_requests,
    has_unsent_translations,
    latest_digest_message,
    request_translation,
    translation_source,
)
from app.purge import purge_expired

logger = logging.getLogger("test-item-translation")

ENGLISH = "The company said that sales rose in the quarter. " * 10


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
    return Config(config_dir=tmp_path)


def add_item(conn, url: str = "https://a.example/1", body: str | None = ENGLISH) -> int:
    item_id = conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, title, content_hash) "
        "VALUES (2, ?, ?, 'Title', 'sha256:x')",
        (url, url),
    ).lastrowid
    if body is not None:
        conn.execute(
            "INSERT INTO documents (item_id, extracted_text, extraction_status, expires_at) "
            "VALUES (?, ?, 'ok', '2099-01-01T00:00:00Z')",
            (item_id, body),
        )
    return item_id


def request(conn, config, item_id: int, message_id: int = 100) -> str:
    return request_translation(conn, config, item_id, message_id)


def only_row(conn) -> sqlite3.Row:
    rows = conn.execute("SELECT * FROM item_translations").fetchall()
    assert len(rows) == 1
    return rows[0]


class Engine:
    """入力の全段落を 1 つの節として、決まった訳文を返す。"""

    name = "fake"

    def __init__(self, translation: str = "売上が伸びた。", error: Exception | None = None):
        self.calls = 0
        self._translation = translation
        self._error = error

    def complete_structured(self, prompt, schema, timeout_s=120):
        self.calls += 1
        if self._error is not None:
            raise self._error
        assert schema is TranslationChunk
        return TranslationChunk(
            sections=[TranslationSection(paragraphs=[1], heading="", translation=self._translation)]
        )


class Replies:
    """送った返信を記録する。fail_at 通目(1 から)だけ失敗する。"""

    def __init__(self, fail_at: int | None = None):
        self.sent: list[tuple[int, str]] = []
        self.keep_items: list[int | None] = []  # sent と同じ順の、⭐ 保存版を付ける記事
        self._calls = 0
        self._fail_at = fail_at

    def __call__(self, reply_to: int, text: str, item_id: int | None) -> int:
        self._calls += 1
        if self._calls == self._fail_at:
            raise RuntimeError("送信失敗")
        self.sent.append((reply_to, text))
        self.keep_items.append(item_id)
        return 900 + len(self.sent)


def run(conn, config, engine: Engine, replies: Replies) -> bool:
    return run_translations(conn, config, lambda _effort: engine, replies, logger)


# --- 和訳する記事の判定 ---


@pytest.mark.parametrize(
    ("url", "body"),
    [
        ("https://x.com/a/status/1", ENGLISH),  # RSS の記事が X の投稿を指すこともある
        ("https://www.x.com/a/status/1", ENGLISH),  # GH#232 より前の行の形
        ("https://twitter.com/a/status/1", ENGLISH),
        ("https://a.example/1", None),
        ("https://a.example/1", "The sales rose in the quarter."),  # 短い
        ("https://a.example/1", "この会社の売上は、四半期で大きく伸びた。" * 20),
        # 言語が決まらない本文: 英単語の多い短い日本語の記事と、取り出しに失敗した PDF の中身
        ("https://a.example/1", "GitHubは、Pull Request の新機能を公開。" + " a b c" * 40),
        ("https://a.example/1", "%PDF-1.7 " + ENGLISH),
    ],
)
def test_unavailable_items_are_not_accepted(conn, config, url, body) -> None:
    item = add_item(conn, url, body)
    assert translation_source(conn, config, item) is None
    assert request(conn, config, item) == "unavailable"
    assert conn.execute("SELECT count(*) FROM item_translations").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("url", "body"),
    [
        ("https://x.com/a/status/1", ENGLISH),
        # 深掘りの対訳は、言語の決まらない本文からも作られることがある。本文があれば同じ条件で断る
        ("https://a.example/1", "%PDF-1.7 " + ENGLISH),
        ("https://a.example/1", "The sales rose in the quarter."),
    ],
)
def test_stored_translation_does_not_bypass_the_conditions(conn, config, url, body) -> None:
    item = add_item(conn, url, body)
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, translation_ja,"
        " bilingual_language) VALUES (?, 'n', 'カード', '和訳', 'en')",
        (item,),
    )
    assert request(conn, config, item) == "unavailable"


def test_deepdive_translation_of_undecided_language_is_not_reused(conn, config) -> None:
    # 本文が消えた後に使い回すと、言語の条件を通らずに記事の和訳になり、外のアプリへも出る(GH#765)
    item = add_item(conn, body=None)
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, translation_ja) "
        "VALUES (?, 'n', 'カード', '和訳')",
        (item,),
    )
    assert request(conn, config, item) == "unavailable"
    conn.execute("UPDATE dig_results SET bilingual_language = 'en'")
    assert request(conn, config, item) == "accepted"


# --- 受け付けから送信まで ---


def test_request_is_translated_and_sent_as_reply_once(conn, config) -> None:
    item = add_item(conn)
    engine, replies = Engine(), Replies()
    assert request(conn, config, item) == "accepted"
    assert request(conn, config, item) == "requested"  # 続けて押しても増えない

    assert run(conn, config, engine, replies)

    assert replies.sent == [(100, "<b>🇯🇵 和訳 1/1</b>\n\n売上が伸びた。")]
    row = only_row(conn)
    assert (row["status"], row["translation_ja"], row["sent_parts"]) == (
        "done",
        "売上が伸びた。",
        1,
    )
    assert row["sent_at"] is not None and row["translated_at"] is not None
    assert request(conn, config, item) == "done"
    assert run(conn, config, engine, replies)
    assert engine.calls == 1 and len(replies.sent) == 1


def test_another_message_of_same_item_reuses_the_translation(conn, config) -> None:
    # --force の置換などで、同じ記事のメッセージが 2 つあるとき。返信は送るが、LLM は呼び直さない
    item = add_item(conn)
    engine, replies = Engine(), Replies()
    request(conn, config, item, 100)
    run(conn, config, engine, replies)
    conn.execute("UPDATE item_translations SET translated_at = '2099-01-01T00:00:00Z'")

    assert request(conn, config, item, 200) == "accepted"
    run(conn, config, engine, replies)

    assert engine.calls == 1
    assert [reply_to for reply_to, _ in replies.sent] == [100, 200]
    times = [r["translated_at"] for r in conn.execute("SELECT * FROM item_translations")]
    assert times == ["2099-01-01T00:00:00Z"] * 2  # 使い回しても、消す時刻は延びない


def test_deepdive_translation_is_reused_without_llm(conn, config) -> None:
    item = add_item(conn, body=None)  # 本文が消えていても、残っている和訳は送れる
    made_at = (datetime.now(UTC) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, translation_ja, created_at,"
        " bilingual_language)"
        " VALUES (?, 'n', 'カード', '深掘りの和訳', ?, 'en')",
        (item, made_at),
    )
    engine, replies = Engine(), Replies()
    assert request(conn, config, item) == "accepted"
    run(conn, config, engine, replies)
    assert engine.calls == 0
    assert replies.sent == [(100, "<b>🇯🇵 和訳 1/1</b>\n\n深掘りの和訳")]
    assert only_row(conn)["translated_at"] == made_at


def test_daily_cap_counts_failed_requests_and_resets_next_day(conn, config) -> None:
    config = replace(config, dig=DigConfig(translation_daily_cap=2))
    item = add_item(conn)
    for _ in range(2):  # 失敗した依頼も LLM を呼んでいるので数える
        assert request(conn, config, item) == "accepted"
        run(conn, config, Engine(error=RuntimeError("故障")), Replies())
    assert request(conn, config, item) == "capped"
    # JST の暦日で数える(UTC の 15:00 が JST の翌日 0:00)
    conn.execute("UPDATE item_translations SET requested_at = '2026-12-21T14:59:59Z'")
    before = datetime(2026, 12, 21, 14, 59, 59, tzinfo=UTC)
    assert request_translation(conn, config, item, 100, now=before) == "capped"
    after = before + timedelta(seconds=1)
    assert request_translation(conn, config, item, 100, now=after) == "accepted"
    # 数えた日と同じ時刻で記帳する
    requested_at = "SELECT requested_at FROM item_translations ORDER BY id DESC LIMIT 1"
    assert conn.execute(requested_at).fetchone()[0] == "2026-12-21T15:00:00Z"


def test_zero_cap_accepts_nothing(conn, config) -> None:
    config = replace(config, dig=DigConfig(translation_daily_cap=0))
    assert request(conn, config, add_item(conn)) == "capped"


# --- 失敗と再試行 ---


def test_failure_is_notified_and_can_be_requested_again(conn, config) -> None:
    item = add_item(conn)
    other = add_item(conn, "https://a.example/2")
    replies = Replies()
    request(conn, config, item)
    request(conn, config, other, 101)
    engine = Engine(error=RuntimeError("秘密の本文"))

    assert run(conn, config, engine, replies)

    assert replies.sent == [(100, FAILED_NOTICE), (101, FAILED_NOTICE)]  # 1 件の失敗で止まらない
    assert replies.keep_items == [None, None]  # 知らせに ⭐ 保存版は付けない
    rows = conn.execute("SELECT status, failure, sent_at FROM item_translations").fetchall()
    assert [(r["status"], r["failure"]) for r in rows] == [("failed", "RuntimeError")] * 2
    assert all(r["sent_at"] is not None for r in rows)

    assert request(conn, config, item) == "accepted"
    run(conn, config, Engine(), replies)
    assert replies.sent[-1] == (100, "<b>🇯🇵 和訳 1/1</b>\n\n売上が伸びた。")
    assert len(replies.sent) == 3  # 前の失敗は知らせ直さない


@pytest.mark.parametrize("gone", [True, False])
def test_source_lost_after_request_is_notified(conn, config, gone) -> None:
    # 頼まれた後に、本文が消えたか、設定を変えて条件に合わなくなった
    item = add_item(conn)
    request(conn, config, item)
    if gone:
        conn.execute("DELETE FROM documents")
    else:
        config = replace(config, dig=DigConfig(min_body_chars=10_000))
    engine, replies = Engine(), Replies()
    run(conn, config, engine, replies)
    assert engine.calls == 0
    assert replies.sent == [(100, NO_SOURCE_NOTICE)]


def test_interrupted_request_is_closed_without_calling_llm(conn, config) -> None:
    item = add_item(conn)
    request(conn, config, item)
    conn.execute("UPDATE item_translations SET status = 'running'")
    assert request(conn, config, item) == "running"
    engine, replies = Engine(), Replies()
    run(conn, config, engine, replies)
    assert engine.calls == 0
    assert replies.sent == [(100, FAILED_NOTICE)]
    assert only_row(conn)["failure"] == "interrupted"


def test_send_failure_resumes_from_the_unsent_part(conn, config) -> None:
    item = add_item(conn)
    request(conn, config, item)
    engine = Engine("\n".join("訳" * 500 for _ in range(20)))  # 数通に分かれる長さ
    first, second = Replies(fail_at=2), Replies()
    run(conn, config, engine, first)
    row = only_row(conn)
    assert (row["status"], row["sent_parts"], row["sent_at"]) == ("done", 1, None)
    assert request(conn, config, item) == "unsent"

    run(conn, config, engine, second)

    assert engine.calls == 1
    texts = [text for _, text in first.sent + second.sent]
    total = len(texts)
    assert total >= 3
    assert [text.split("</b>")[0] for text in texts] == [
        f"<b>🇯🇵 和訳 {n}/{total}" for n in range(1, total + 1)
    ]
    assert request(conn, config, item) == "done"
    # ⭐ 保存版は、送り直しても最後の 1 通にだけ付ける(GH#847)
    assert first.keep_items + second.keep_items == [None] * (total - 1) + [item]


def test_send_failure_of_one_item_does_not_stop_the_next(conn, config) -> None:
    for index in (1, 2):
        request(conn, config, add_item(conn, f"https://a.example/{index}"), 100 + index)
    replies = Replies(fail_at=1)
    run(conn, config, Engine(), replies)
    assert [reply_to for reply_to, _ in replies.sent] == [102]
    # 前の実行で送れなかった分が 2 件残っているときも、1 件目で止まらない
    conn.execute("UPDATE item_translations SET sent_at = NULL, sent_parts = 0")
    replies = Replies(fail_at=1)
    run(conn, config, Engine(), replies)
    assert [reply_to for reply_to, _ in replies.sent] == [102]


def purge(conn, config) -> None:
    """保存の期間を過ぎた和訳を消す(本物の purge)。"""
    conn.execute(
        "UPDATE item_translations SET translated_at = '2026-01-01T00:00:00Z' "
        "WHERE translation_ja IS NOT NULL"
    )
    purge_expired(conn, config, logger)


@pytest.mark.parametrize("fail_at", [1, 2])
def test_translation_expired_before_sending_is_notified_and_can_be_requested_again(
    conn, config, fail_at
) -> None:
    # 送れないまま保存の期間が過ぎた。途中の通まで送ってあっても、知らせは届く
    item = add_item(conn)
    request(conn, config, item)
    long = Engine("\n".join("訳" * 500 for _ in range(20)))
    run(conn, config, long, Replies(fail_at=fail_at))
    purge(conn, config)

    replies = Replies()
    run(conn, config, Engine(), replies)
    assert replies.sent == [(100, EXPIRED_NOTICE)]
    row = only_row(conn)
    assert (row["status"], row["failure"], row["translation_ja"]) == ("failed", "expired", None)
    # 本文を取り直した後(今すぐの深掘りなど)なら、もう一度頼める
    assert request(conn, config, item) == "accepted"


def test_purge_while_sending_another_item_is_respected(conn, config) -> None:
    # 1 件目を送っている間に、2 件目の和訳の期限が過ぎて消えた。読んであった文を送らない
    for index in (1, 2):
        request(conn, config, add_item(conn, f"https://a.example/{index}"), 100 + index)
    run(conn, config, Engine(), Replies(fail_at=1))
    conn.execute("UPDATE item_translations SET sent_at = NULL, sent_parts = 0")
    sent: list[tuple[int, str]] = []

    def send(reply_to: int, text: str, _item_id: int | None) -> None:
        if not sent:
            purge(conn, config)
        sent.append((reply_to, text))

    run_translations(conn, config, lambda _effort: Engine(), send, logger)

    assert [reply_to for reply_to, _ in sent] == [101, 102]
    assert sent[1][1] == EXPIRED_NOTICE


def test_purge_between_parts_stops_the_rest_and_notifies(conn, config) -> None:
    # 1 通目を送っている間に期限が過ぎて消えた。読んであった続きは送らない
    request(conn, config, add_item(conn))
    sent: list[str] = []

    def send(_reply_to: int, text: str, _item_id: int | None) -> None:
        sent.append(text)
        if len(sent) == 1:
            purge(conn, config)

    long = Engine("\n".join("訳" * 500 for _ in range(20)))
    run_translations(conn, config, lambda _effort: long, send, logger)

    assert sent[0].startswith("<b>🇯🇵 和訳 1/")
    assert sent[1:] == [EXPIRED_NOTICE]
    assert only_row(conn)["sent_at"] is not None


def test_purge_during_the_last_part_leaves_the_request_done(conn, config) -> None:
    # 最後の通を送っている間に消えても、和訳はすべて届いた。知らせず、頼み直しも受け付けない
    item = add_item(conn)
    request(conn, config, item)
    sent: list[str] = []
    during: list[str] = []

    def send(_reply_to: int, text: str, _item_id: int | None) -> None:
        sent.append(text)
        purge(conn, config)
        during.append(request(conn, config, item))  # 送っている間の頼み直しも、新しい行にしない

    run_translations(conn, config, lambda _effort: Engine(), send, logger)

    assert sent == ["<b>🇯🇵 和訳 1/1</b>\n\n売上が伸びた。"]
    assert during == ["unsent"]
    assert request(conn, config, item) == "done"
    assert only_row(conn)["status"] == "done"


@pytest.mark.parametrize("error", [None, RuntimeError("故障")])
def test_last_part_and_completion_are_recorded_at_once(conn, config, error) -> None:
    # 送った数だけを書いて止まると、知らせは二重に届き、送り終えた和訳は期限切れの失敗に変わりうる
    request(conn, config, add_item(conn))
    updates: list[str] = []
    conn.set_trace_callback(
        lambda sql: updates.append(sql) if sql.startswith("UPDATE") and "sent_" in sql else None
    )
    run(conn, config, Engine(error=error), Replies())
    conn.set_trace_callback(None)
    assert len(updates) == 1
    row = only_row(conn)
    assert row["sent_parts"] == 1 and row["sent_at"] is not None


def test_failure_notice_is_dropped_after_requesting_again(conn, config) -> None:
    # 失敗の知らせを送れないうちに頼み直され、和訳が届いた。後から古い失敗の知らせを送らない
    item = add_item(conn)
    request(conn, config, item)
    run(conn, config, Engine(error=RuntimeError("故障")), Replies(fail_at=1))
    assert request(conn, config, item) == "accepted"
    replies = Replies()
    run(conn, config, Engine(), replies)
    run(conn, config, Engine(), replies)
    assert [text for _, text in replies.sent] == ["<b>🇯🇵 和訳 1/1</b>\n\n売上が伸びた。"]


def test_stored_translation_is_copied_before_purge_can_remove_it(conn, config, monkeypatch) -> None:
    # 使い回す和訳を読んでから写すまでの間に、別の接続の purge が割り込めない
    item = add_item(conn, body=None)
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, translation_ja, created_at,"
        " bilingual_language)"
        " VALUES (?, 'n', 'カード', '深掘りの和訳',"
        " strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-3 days'), 'en')",
        (item,),
    )
    assert request(conn, config, item) == "accepted"
    short = replace(
        config, retention=RetentionConfig(cache_ttl_days=1)
    )  # purge だけが期限切れと見る
    # Config の既定の db_path は本番の DB なので使わない。conn と同じ test 用の DB を開く
    db_file = conn.execute("SELECT file FROM pragma_database_list WHERE name = 'main'").fetchone()
    other = connect(Path(db_file[0]))
    other.execute("PRAGMA busy_timeout = 0")
    blocked: list[str] = []

    def source(*args):
        found = translation_source(*args)
        try:
            purge_expired(other, short, logger)
        except sqlite3.OperationalError as e:
            blocked.append(str(e))
        return found

    monkeypatch.setattr(item_translation, "translation_source", source)
    run(conn, config, Engine(), Replies(fail_at=1))
    assert blocked == ["database is locked"]
    purge_expired(other, short, logger)  # 写した後の purge は、写した先も同じ期限で消す
    other.close()
    assert only_row(conn)["translation_ja"] is None


def test_too_long_translation_points_to_the_article_not_a_note(conn, config) -> None:
    request(conn, config, add_item(conn))
    replies = Replies()
    run(conn, config, Engine("\n".join("訳" * 1000 for _ in range(60))), replies)
    assert len(replies.sent) == TRANSLATION_MAX_MESSAGES
    assert replies.sent[-1][1].endswith(CUT_NOTE)
    assert "Obsidian" not in replies.sent[-1][1]


def test_second_run_does_nothing_while_another_holds_the_lock(conn, config) -> None:
    request(conn, config, add_item(conn))
    engine, replies = Engine(), Replies()
    with db_side_lock(conn, _LOCK_SUFFIX) as acquired:
        assert acquired
        assert run(conn, config, engine, replies) is False
    assert (engine.calls, replies.sent) == (0, [])
    assert only_row(conn)["status"] == "requested"


def test_request_during_the_last_moment_of_a_run_is_not_left_behind(
    conn, config, monkeypatch
) -> None:
    # 残りが無いと見てからロックを放すまでに頼まれた。頼んだ側はロックを取れずに終わっている
    first, late = add_item(conn), add_item(conn, "https://a.example/2")
    request(conn, config, first)
    engine, replies = Engine(), Replies()
    claim = item_translation._claim

    def claim_then_request(conn):
        row = claim(conn)
        if row is None and request(conn, config, late, 200) == "accepted":
            assert run(conn, config, engine, replies) is False  # 頼んだ側の実行
        return row

    monkeypatch.setattr(item_translation, "_claim", claim_then_request)

    assert run(conn, config, engine, replies)

    assert [reply_to for reply_to, _ in replies.sent] == [100, 200]


# --- intel translate ---


def test_translate_command_requests_item_and_runs(tmp_path, monkeypatch) -> None:
    from app import cli, logs

    monkeypatch.setattr(logs, "DEFAULT_LOG_DIR", tmp_path / "logs")  # 本物のログに書かない
    (tmp_path / "config.toml").write_text(
        f'[storage]\ndb_path = "{tmp_path}/intel.db"\n'
        "[telegram]\nowner_user_id = 1\nowner_chat_id = 10\n",
        encoding="utf-8",
    )
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=\n", encoding="utf-8")
    env.chmod(0o600)
    conn = connect(tmp_path / "intel.db")
    apply_migrations(conn, tmp_path / "intel.db")
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    sent, unsent = add_item(conn), add_item(conn, "https://a.example/2")
    japanese = add_item(conn, "https://a.example/3", "この会社の売上は大きく伸びた。" * 20)
    digest_id = conn.execute(
        "INSERT INTO digests (digest_date, markdown, item_ids, item_count) "
        "VALUES ('2026-12-22', '# md', '[]', 0)"
    ).lastrowid
    for item, message_id in ((sent, 55), (japanese, 56)):
        conn.execute(
            "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (?, ?, ?)",
            (digest_id, item, message_id),
        )
    assert latest_digest_message(conn, sent) == 55

    ran: list[bool] = []

    def spy(*args) -> bool:
        ran.append(True)
        return len(ran) == 1  # 2 回目は、別の実行がロックを持っている

    monkeypatch.setattr(item_translation, "run_translations", spy)

    def invoke(*args: str):
        return CliRunner().invoke(cli.app, ["translate", *args, "--config-dir", str(tmp_path)])

    # トークンが無ければ、依頼を積む前に止める(積むと 1 日の上限を使い、後の実行が送ってしまう)
    result = invoke("--item", str(sent))
    assert result.exit_code == 1 and "TELEGRAM_BOT_TOKEN がない" in result.output
    assert conn.execute("SELECT count(*) FROM item_translations").fetchone()[0] == 0
    env.write_text("TELEGRAM_BOT_TOKEN=test-token\n", encoding="utf-8")

    result = invoke("--item", str(unsent))
    assert result.exit_code == 1 and "メッセージが無い" in result.output
    result = invoke("--item", str(japanese))
    assert result.exit_code == 1 and "和訳しない記事" in result.output
    conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', ?)", (sent,))
    result = invoke("--item", str(sent))
    assert result.exit_code == 1 and "取り下げた記事" in result.output
    conn.execute("DELETE FROM withdrawals")
    assert ran == []

    result = invoke("--item", str(sent))
    assert result.exit_code == 0 and "translate 完了" in result.output
    row = only_row(conn)
    assert (row["item_id"], row["reply_to_message_id"], row["status"]) == (sent, 55, "requested")
    result = invoke()
    assert result.exit_code == 0 and "別の実行" in result.output
    conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', ?)", (sent,))
    result = invoke("--item", str(sent))  # 受け付けた後に取り下げた
    assert result.exit_code == 1 and "取り下げた記事" in result.output
    assert len(ran) == 2
    assert (tmp_path / "logs" / "translate.log").exists()
    conn.close()


# --- 外のアプリからの依頼(GH#826。Telegram に送らない)---


def outside(conn, config, item_id: int, **kwargs) -> str:
    return request_translation(conn, config, item_id, None, **kwargs)


def test_outside_request_is_translated_but_never_sent(conn, config) -> None:
    item = add_item(conn)
    assert outside(conn, config, item) == "accepted"
    assert has_translation_requests(conn)  # 受信のデーモンが起動する合図
    replies = Replies()
    assert run(conn, config, Engine(), replies)
    row = only_row(conn)
    assert (row["status"], row["translation_ja"], row["sent_at"]) == (
        "done",
        "売上が伸びた。",
        None,
    )
    assert replies.sent == []
    # 送っていないことが、送り直しの合図にならない
    assert not has_translation_requests(conn) and not has_unsent_translations(conn)


@pytest.mark.parametrize("broken", ["llm", "no_source", "interrupted"])
def test_outside_failure_is_not_notified_and_can_be_requested_again(conn, config, broken) -> None:
    item = add_item(conn)
    outside(conn, config, item)
    engine = Engine(error=RuntimeError("x") if broken == "llm" else None)
    if broken == "no_source":
        conn.execute("UPDATE documents SET extracted_text = NULL")
    if broken == "interrupted":
        conn.execute("UPDATE item_translations SET status = 'running'")
    replies = Replies()
    run(conn, config, engine, replies)
    assert only_row(conn)["status"] == "failed" and replies.sent == []
    assert not has_unsent_translations(conn)
    if broken != "no_source":
        assert outside(conn, config, item) == "accepted"


@pytest.mark.parametrize("telegram_first", [True, False])
def test_requests_from_both_sides_are_translated_once(conn, config, telegram_first) -> None:
    item = add_item(conn)
    if telegram_first:
        assert request(conn, config, item) == "accepted"
        assert outside(conn, config, item) == "requested"  # 足さずに、その依頼を待つ
    else:
        assert outside(conn, config, item) == "accepted"
        assert request(conn, config, item) == "accepted"  # 返信先が要るので、別の依頼にする
    engine, replies = Engine(), Replies()
    run(conn, config, engine, replies)
    assert engine.calls == 1
    assert [reply_to for reply_to, _ in replies.sent] == [100]


@pytest.mark.parametrize("telegram_first", [True, False])
@pytest.mark.parametrize("broken", ["llm", "empty", "interrupted"])
def test_one_failure_closes_the_requests_from_both_sides(
    conn, config, monkeypatch, telegram_first, broken
) -> None:
    item, other = add_item(conn), add_item(conn, "https://a.example/2")
    sides = [100, None] if telegram_first else [None, 100]
    for message_id in sides:
        request_translation(conn, config, item, message_id)
    if broken == "interrupted":
        conn.execute("UPDATE item_translations SET status = 'running' WHERE id = 1")
    engine = Engine(error=RuntimeError("x") if broken == "llm" else None)
    if broken == "empty":  # 送れる文が残らない訳
        monkeypatch.setattr(item_translation, "translation_messages", lambda *_a, **_k: [])
    replies = Replies()
    run(conn, config, engine, replies)
    assert engine.calls == (0 if broken == "interrupted" else 1)
    assert replies.sent == [(100, FAILED_NOTICE)]
    states = conn.execute("SELECT DISTINCT status FROM item_translations").fetchall()
    assert [row[0] for row in states] == ["failed"]

    monkeypatch.undo()
    outside(conn, config, other)  # ほかの記事と、失敗の後の頼み直しは止めない
    assert outside(conn, config, item) == "accepted"
    run(conn, config, Engine(), replies)
    done = conn.execute("SELECT count(*) FROM item_translations WHERE status = 'done'")
    assert done.fetchone()[0] == 2


def test_failure_of_one_article_does_not_close_the_others(conn, config) -> None:
    first, second = add_item(conn), add_item(conn, "https://a.example/2")
    outside(conn, config, first)
    outside(conn, config, second)
    conn.execute("UPDATE item_translations SET status = 'running' WHERE item_id = ?", (first,))
    run(conn, config, Engine(), Replies())
    rows = conn.execute("SELECT item_id, status FROM item_translations ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [(first, "failed"), (second, "done")]


def test_expired_body_is_not_translated_before_purge(conn, config) -> None:
    item, waiting = add_item(conn), add_item(conn, "https://a.example/2")
    assert outside(conn, config, waiting) == "accepted"
    conn.execute(
        "UPDATE documents SET expires_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 seconds')"
    )
    assert outside(conn, config, item) == request(conn, config, item) == "unavailable"
    engine = Engine()
    run(conn, config, engine, Replies())
    assert (engine.calls, only_row(conn)["failure"]) == (0, "no_source")


def test_outside_request_waits_for_the_running_one(conn, config) -> None:
    item = add_item(conn)
    outside(conn, config, item)
    conn.execute("UPDATE item_translations SET status = 'running'")
    assert outside(conn, config, item) == "running"
    assert only_row(conn)["status"] == "running"


def test_outside_request_uses_the_readable_translation(conn, config) -> None:
    item = add_item(conn)
    request(conn, config, item)
    run(conn, config, Engine(), Replies(fail_at=1))  # 送れていなくても、文は読める
    assert outside(conn, replace(config, dig=DigConfig(translation_daily_cap=1)), item) == "done"
    assert only_row(conn)["reply_to_message_id"] == 100


def test_expired_translation_is_made_again_before_purge(conn, config) -> None:
    # 一覧は期限を過ぎた文を出さない。purge の前でも、残っている文を「できている」と答えない
    item = add_item(conn)
    outside(conn, config, item)
    run(conn, config, Engine(), Replies())
    days = config.retention.cache_ttl_days
    old = "UPDATE item_translations SET translated_at = strftime('%Y-%m-%dT%H:%M:%SZ','now', ?)"
    conn.execute(old, (f"-{days} days",))
    assert outside(conn, config, item) == "accepted"
    engine = Engine()
    run(conn, config, engine, Replies())
    assert engine.calls == 1

    conn.execute("UPDATE documents SET extracted_text = NULL")
    conn.execute(old, (f"-{days} days",))
    assert outside(conn, config, item) == "unavailable"


def test_daily_cap_counts_both_sides(conn, config) -> None:
    capped = replace(config, dig=DigConfig(translation_daily_cap=2))
    ids = [add_item(conn, f"https://a.example/{n}") for n in range(4)]
    assert request(conn, capped, ids[0]) == "accepted"
    assert outside(conn, capped, ids[1]) == "accepted"
    assert outside(conn, capped, ids[2]) == "capped"
    assert request(conn, capped, ids[3]) == "capped"


def test_outside_request_of_a_withdrawn_article(conn, config) -> None:
    item, waiting = add_item(conn), add_item(conn, "https://a.example/2")
    outside(conn, config, waiting)
    conn.execute(
        "INSERT INTO withdrawals (kind, ref_id) VALUES ('item', ?), ('item', ?)", (item, waiting)
    )
    assert outside(conn, config, item) == "withdrawn"
    assert outside(conn, config, waiting) == "repeated"
