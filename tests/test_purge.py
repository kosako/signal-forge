import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.config import Config, RetentionConfig
from app.db import apply_migrations, connect
from app.dig import has_unsent_cards
from app.purge import purge_expired

logger = logging.getLogger("test-purge")


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed-a')")  # id=2
    conn.execute("INSERT INTO sources (type, name) VALUES ('x', 'home-tl')")  # id=3
    yield conn
    conn.close()


def add_item(conn, url, *, source_id, fetched_days_ago, payload='{"raw_content": "x"}'):
    return conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash, raw_payload, fetched_at) "
        "VALUES (?, ?, ?, 'sha256:x', ?, strftime('%Y-%m-%dT%H:%M:%SZ','now', ?))",
        (source_id, url, url, payload, f"-{fetched_days_ago} days"),
    ).lastrowid


def add_document(conn, item_id, *, expires_days: int):
    sign = "+" if expires_days >= 0 else ""
    conn.execute(
        "INSERT INTO documents (item_id, extraction_status, expires_at) "
        "VALUES (?, 'ok', strftime('%Y-%m-%dT%H:%M:%SZ','now', ?))",
        (item_id, f"{sign}{expires_days} days"),
    )


def test_expired_documents_deleted(conn, tmp_path) -> None:
    live = add_item(conn, "https://a/live", source_id=2, fetched_days_ago=1)
    dead = add_item(conn, "https://a/dead", source_id=2, fetched_days_ago=40)
    add_document(conn, live, expires_days=10)
    add_document(conn, dead, expires_days=-1)

    counts = purge_expired(conn, Config(config_dir=tmp_path), logger)
    assert counts["documents_deleted"] == 1
    remaining = [r["item_id"] for r in conn.execute("SELECT item_id FROM documents")]
    assert remaining == [live]


def test_processed_callbacks_older_than_thirty_days_are_purged(conn, tmp_path) -> None:
    conn.executemany(
        "INSERT INTO processed_callbacks (callback_id, kind, processed_at) "
        "VALUES (?, 'dig_read', ?)",
        [
            ("old", utc_iso(timedelta(days=-31))),
            ("recent", utc_iso(timedelta(days=-29))),
        ],
    )

    counts = purge_expired(conn, Config(config_dir=tmp_path), logger)

    assert counts["processed_callbacks_deleted"] == 1
    assert [
        row["callback_id"] for row in conn.execute("SELECT callback_id FROM processed_callbacks")
    ] == ["recent"]


def test_card_translations_older_than_cache_ttl_are_nullified(conn, tmp_path) -> None:
    # 深掘りカードの 🇯🇵 和訳の文(GH#708)は、記事の本文と同じ cache_ttl_days(既定 30 日)を
    # 過ぎたら NULL にする。カードの行と送った印は残す
    item = add_item(conn, "https://a/1", source_id=2, fetched_days_ago=1)
    for days, sent in ((31, "2026-07-01T00:00:00Z"), (29, None)):
        conn.execute(
            "INSERT INTO dig_results (item_id, note_name, card_text, translation_ja,"
            " translation_sent_at, created_at) VALUES (?, ?, 'カード', '和訳', ?, ?)",
            (item, f"n{days}", sent, utc_iso(timedelta(days=-days))),
        )

    counts = purge_expired(conn, Config(config_dir=tmp_path), logger)

    assert counts["translations_nullified"] == 1
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT note_name, translation_ja, translation_sent_at FROM dig_results ORDER BY id"
        )
    ] == [("n31", None, "2026-07-01T00:00:00Z"), ("n29", "和訳", None)]


def test_source_notes_older_than_cache_ttl_are_nullified(conn, tmp_path) -> None:
    # 台帳に残した対訳(原文を含む)も、カードを作った時刻から cache_ttl_days で消す(GH#762)。解説は
    # 残す。まだ vault に書き出していない行は、本文がほかに無いので消さない
    item = add_item(conn, "https://a/1", source_id=2, fetched_days_ago=1)
    # 期限は公開した時刻でなく、カードを作った時刻から数える
    for name, days, published in (("old", 31, 1), ("recent", 29, 29), ("unsaved", 31, None)):
        conn.execute(
            "INSERT INTO dig_results (item_id, note_name, card_text, kept_note_markdown,"
            " source_note_markdown, created_at, published_at)"
            " VALUES (?, ?, 'カード', '解説', '対訳', ?, ?)",
            (
                item,
                name,
                utc_iso(timedelta(days=-days)),
                utc_iso(timedelta(days=-published)) if published is not None else None,
            ),
        )

    counts = purge_expired(conn, Config(config_dir=tmp_path), logger)

    assert counts["source_notes_nullified"] == 1
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT note_name, kept_note_markdown, source_note_markdown FROM dig_results"
            " ORDER BY id"
        )
    ] == [("old", "解説", None), ("recent", "解説", "対訳"), ("unsaved", "解説", "対訳")]


def test_item_translations_older_than_cache_ttl_are_nullified(conn, tmp_path) -> None:
    # 記事の和訳(GH#719)も同じ期間で消す。数え始めは、頼まれた時刻ではなく訳した時刻
    item = add_item(conn, "https://a/1", source_id=2, fetched_days_ago=1)
    for message_id, days in ((1, 31), (2, 29)):
        conn.execute(
            "INSERT INTO item_translations (item_id, reply_to_message_id, status, translation_ja,"
            " translated_at) VALUES (?, ?, 'done', '和訳', ?)",
            (item, message_id, utc_iso(timedelta(days=-days))),
        )

    counts = purge_expired(conn, Config(config_dir=tmp_path), logger)

    assert counts["item_translations_nullified"] == 1
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT reply_to_message_id, status, translation_ja FROM item_translations ORDER BY id"
        )
    ] == [(1, "done", None), (2, "done", "和訳")]


def test_raw_payload_nullified_by_source_ttl(conn, tmp_path) -> None:
    rss_fresh = add_item(conn, "https://a/1", source_id=2, fetched_days_ago=10)  # 30日未満
    rss_old = add_item(conn, "https://a/2", source_id=2, fetched_days_ago=31)
    x_fresh = add_item(conn, "https://x/1", source_id=3, fetched_days_ago=6)  # 7日未満
    x_old = add_item(conn, "https://x/2", source_id=3, fetched_days_ago=8)
    # documents を持たない・status を問わない行も対象(duplicate)
    dup_old = add_item(conn, "https://a/3", source_id=2, fetched_days_ago=31)
    conn.execute("UPDATE items SET status='duplicate' WHERE id = ?", (dup_old,))

    counts = purge_expired(conn, Config(config_dir=tmp_path), logger)
    assert counts["raw_payload_nullified"] == 3
    payloads = {
        r["id"]: r["raw_payload"] for r in conn.execute("SELECT id, raw_payload FROM items")
    }
    assert payloads[rss_fresh] is not None
    assert payloads[x_fresh] is not None
    assert payloads[rss_old] is None
    assert payloads[x_old] is None
    assert payloads[dup_old] is None


def utc_iso(delta: timedelta = timedelta()) -> str:
    return (datetime.now(UTC) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_raw_payload_ttl_counts_from_cached_at(conn, tmp_path) -> None:
    # 全文を書き戻した payload は cached_at から TTL を数える(fetched_at は初回の取込の
    # 時刻のまま。GH#332)。cached_at の無い行は従来どおり fetched_at
    revived = add_item(
        conn,
        "https://x/r",
        source_id=3,
        fetched_days_ago=30,
        payload=json.dumps({"raw_content": "x", "cached_at": utc_iso()}),
    )
    revived_old = add_item(
        conn,
        "https://x/o",
        source_id=3,
        fetched_days_ago=30,
        payload='{"raw_content": "x", "cached_at": "2020-01-01T00:00:00Z"}',
    )
    plain_old = add_item(conn, "https://x/p", source_id=3, fetched_days_ago=30)

    counts = purge_expired(conn, Config(config_dir=tmp_path), logger)
    assert counts["raw_payload_nullified"] == 2
    payloads = {
        r["id"]: r["raw_payload"] for r in conn.execute("SELECT id, raw_payload FROM items")
    }
    assert payloads[revived] is not None
    assert payloads[revived_old] is None
    assert payloads[plain_old] is None


@pytest.mark.parametrize(
    "cached_at",
    [
        "not-a-date",
        "2999-01-01T00:00:00Z",  # 未来: そのままだと長く消されない
        "+1 day",  # 下で今の 1 日後に置き換える(近い未来も同じ)
        "2026-02-30T00:00:00Z",  # 実在しない日付
        "2025-02-29T00:00:00Z",  # 平年の 2/29
        "2026-00-10T00:00:00Z",  # 月の 00
        "2026-10-00T00:00:00Z",  # 日の 00
        "2026-13-01T00:00:00Z",
        "2026-10-28T24:00:00Z",  # 時の 24(修飾子の無い strftime はそのまま返す)
        "2026-10-28T24:30:00Z",
        "2026-10-28T25:00:00Z",
        "2026-10-28T23:60:00Z",  # 分の 60
        "2026-10-28T23:59:60Z",  # 秒の 60
        "2026-10-28T12:00:00.5Z",  # 小数の秒
        "2026-10-28T12:00:00+09:00",  # 時差つき
        "2026-10-31 00:00:00",  # 形が違う
        "2026-10-31T00:00:00Z ",
        12345,
        None,
        {"at": "2026-10-31T00:00:00Z"},
    ],
)
def test_raw_payload_with_malformed_cached_at_is_purged(conn, tmp_path, cached_at) -> None:
    # 異常な cached_at は期限切れとして扱い、fetched_at が新しくても本文を消す。
    # X の本文を長く残す向きに外さない(設計 01 §6。GH#332)。日付の古さで消えたのでなく
    # 異常として消えたことを見るため、TTL を十分に長くする(どの日付も TTL の内)
    if cached_at == "+1 day":
        cached_at = utc_iso(timedelta(days=1))
    item = add_item(
        conn,
        "https://x/m",
        source_id=3,
        fetched_days_ago=1,
        payload=json.dumps({"raw_content": "x", "cached_at": cached_at}),
    )
    long_ttl = RetentionConfig(cache_ttl_days=36500, x_cache_ttl_days=36500)
    counts = purge_expired(conn, Config(config_dir=tmp_path, retention=long_ttl), logger)
    assert counts["raw_payload_nullified"] == 1
    assert (
        conn.execute("SELECT raw_payload FROM items WHERE id = ?", (item,)).fetchone()[
            "raw_payload"
        ]
        is None
    )


def test_cached_at_with_hour_24_within_ttl_is_purged(conn, tmp_path) -> None:
    # 既定の TTL の内の「N 日前の 24:30」も異常として消す。正規化を強いないと一致と未来の
    # 検査を通り、TTL の間は残る(GH#332)。修飾子の無い strftime が 24 時をそのまま返すか
    # は日付によって違う(月末の 3 日は日を繰り上げる)ため、1〜6 日前をすべて入れて
    # 少なくとも 1 日はそのまま返る日を含める
    bad = []
    for days in range(1, 7):
        day = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
        bad.append(
            add_item(
                conn,
                f"https://x/h{days}",
                source_id=3,
                fetched_days_ago=1,
                payload=json.dumps({"raw_content": "x", "cached_at": f"{day}T24:30:00Z"}),
            )
        )
    yesterday = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
    good = add_item(
        conn,
        "https://x/g",
        source_id=3,
        fetched_days_ago=30,
        payload=json.dumps({"raw_content": "x", "cached_at": f"{yesterday}T00:30:00Z"}),
    )
    purge_expired(conn, Config(config_dir=tmp_path), logger)
    payloads = {
        r["id"]: r["raw_payload"] for r in conn.execute("SELECT id, raw_payload FROM items")
    }
    assert [payloads[i] for i in bad] == [None] * 6
    assert payloads[good] is not None


def test_vacuum_triggered_by_nullified_rows(conn, tmp_path, monkeypatch) -> None:
    import app.purge as purge_module

    monkeypatch.setattr(purge_module, "VACUUM_THRESHOLD_ROWS", 2)
    for i in range(3):
        add_item(conn, f"https://a/{i}", source_id=2, fetched_days_ago=31)

    class SpyConn:
        def __init__(self, inner):
            self._inner = inner
            self.sqls: list[str] = []

        def execute(self, sql, *args):
            self.sqls.append(sql)
            return self._inner.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    spy = SpyConn(conn)
    counts = purge_expired(spy, Config(config_dir=tmp_path), logger)
    assert counts["raw_payload_nullified"] == 3
    assert any(sql.strip() == "VACUUM" for sql in spy.sqls)  # NULL 化のみでも発動


def test_purge_is_idempotent(conn, tmp_path) -> None:
    item = add_item(conn, "https://a/1", source_id=2, fetched_days_ago=31)
    add_document(conn, item, expires_days=-1)
    purge_expired(conn, Config(config_dir=tmp_path), logger)
    counts = purge_expired(conn, Config(config_dir=tmp_path), logger)
    assert counts == {
        "documents_deleted": 0,
        "raw_payload_nullified": 0,
        "x_signal_excerpts_nullified": 0,
        "short_url_resolutions_deleted": 0,
        "processed_callbacks_deleted": 0,
        "translations_nullified": 0,
        "source_notes_nullified": 0,
        "item_translations_nullified": 0,
    }


def test_old_short_url_resolutions_deleted(conn, tmp_path) -> None:
    # 短縮 URL の解決の結果は 30 日より前の行を消す(GH#340)。消しても次に解決し直すだけ
    for url, days in (("https://bit.ly/old", 31), ("https://bit.ly/new", 29)):
        conn.execute(
            "INSERT INTO short_url_resolutions (source_id, entry_key, url, canonical_url, "
            "resolved_at) VALUES (2, ?, ?, 'https://example.com/x', "
            "strftime('%Y-%m-%dT%H:%M:%SZ','now', ?))",
            (url, url, f"-{days} days"),
        )
    counts = purge_expired(conn, Config(config_dir=tmp_path), logger)
    assert counts["short_url_resolutions_deleted"] == 1
    rows = conn.execute("SELECT url FROM short_url_resolutions").fetchall()
    assert [r[0] for r in rows] == ["https://bit.ly/new"]


def test_x_signal_excerpts_nullified_by_ttl(conn, tmp_path) -> None:
    # x_signals の本文抜粋は TTL キャッシュのみ(Issue #2 / GH#58 S1b)。行自体は残す
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, text_excerpt, observed_at) "
        "VALUES ('bookmark', 'old', '古い本文', strftime('%Y-%m-%dT%H:%M:%SZ','now','-8 days'))"
    )
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, text_excerpt) VALUES ('like', 'new', '新しい本文')"
    )
    counts = purge_expired(conn, Config(config_dir=tmp_path), logger)
    assert counts["x_signal_excerpts_nullified"] == 1
    rows = {
        r["tweet_id"]: r["text_excerpt"]
        for r in conn.execute("SELECT tweet_id, text_excerpt FROM x_signals")
    }
    assert rows == {"old": None, "new": "新しい本文"}  # シグナル行は消えない


REMOVAL_DOC = Path(__file__).parent.parent / "docs" / "design" / "01-data-model.md"


def removal_statements() -> list[str]:
    """設計 01 §6 の削除リクエストの手順に書いてある SQL。"""
    section = REMOVAL_DOC.read_text(encoding="utf-8").split("**削除リクエストの即時対応")[1]
    block = section.split("```sql")[1].split("```")[0]
    return [statement for statement in block.split(";") if statement.strip()]


def add_copies(conn, item_id: int, post_id: str, copy: str) -> None:
    """1 つの投稿の文の写しを、写しが入りうる列に入れる。送った分と、まだ送っていない分を作る。"""
    conn.execute("UPDATE items SET raw_payload = json_array(?) WHERE id = ?", (copy, item_id))
    conn.execute(
        "INSERT INTO documents (item_id, extracted_text, extraction_status, expires_at)"
        " VALUES (?, ?, 'ok', '2099-01-01T00:00:00Z')",
        (item_id, copy),
    )
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, text_excerpt) VALUES ('like', ?, ?)",
        (post_id, copy),
    )
    conn.execute(
        "INSERT INTO dig_queue (item_id, source, now_requested_at)"
        " VALUES (?, 'bookmark', '2026-07-01T00:00:00Z')",
        (item_id,),
    )
    for message_id, sent_at in ((item_id * 100, "2026-07-01T00:00:00Z"), (None, None)):
        result = conn.execute(
            "INSERT INTO dig_results (item_id, note_name, card_text, note_markdown,"
            " kept_note_markdown, source_note_markdown, translation_ja, review_findings,"
            " published_at, message_id) VALUES (?, 'n', ?, ?, ?, ?, ?, ?, ?, ?)",
            (item_id, copy, copy, copy, copy, copy, copy, sent_at, message_id),
        ).lastrowid
        conn.execute(
            "INSERT INTO item_translations (item_id, reply_to_message_id, status, translation_ja,"
            " sent_at) VALUES (?, ?, 'done', ?, ?)",
            (item_id, message_id or 1, copy, sent_at),
        )
        if message_id is not None:  # 質問は、カードが届いた後にだけ付く
            for answer_message_id in (message_id + 1, None):
                conn.execute(
                    "INSERT INTO dig_questions (dig_result_id, question, question_message_id,"
                    " status, answer, answer_message_id) VALUES (?, '質問', ?, 'answered', ?, ?)",
                    (result, message_id + 2 + (answer_message_id or 0), copy, answer_message_id),
                )
    # 調査: 記事として材料に入った投稿と、検索で足した投稿(items に無く、ノートの URL でだけ分かる)
    digest = conn.execute(
        "INSERT INTO digests (digest_date, markdown, item_ids, item_count) VALUES (?, '', '[]', 0)",
        (f"2026-07-{item_id:02d}",),
    ).lastrowid
    searched = f"{copy} https://x.com/i/web/status/{post_id}"
    for index, (item_ids, note, message_id) in enumerate(
        (
            (f"[{item_id}]", copy, None),
            (f"[{item_id}]", copy, 1),
            ("[]", searched, None),
            ("[]", searched, 2),
        ),
        start=1,
    ):
        conn.execute(
            "INSERT INTO news_investigations (digest_id, event_index, label, summary, item_ids,"
            " status, note_name, note_markdown, card_text, message_id)"
            " VALUES (?, ?, '見出し', '要約', ?, 'done', 'n', ?, ?, ?)",
            (digest, index, item_ids, note, note, message_id),
        )


def rows_with(conn, text: str) -> list[str]:
    """DB のどこかの列に text が残っている行(表の名前と rowid)。"""
    tables = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    return [
        f"{table} {row[0]}"
        for table in tables
        for row in conn.execute(f'SELECT rowid, * FROM "{table}"')
        if any(isinstance(value, str) and text in value for value in tuple(row)[1:])
    ]


def test_removal_request_steps_leave_no_copy_and_nothing_to_resend(conn) -> None:
    # 設計 01 §6 の削除リクエストの SQL を、そのまま流す。写しがどの列にも残らず、公開・送信・
    # 作り直しの対象になる行も残らない。ほかの記事には触れない
    target = add_item(conn, "https://x.com/i/web/status/111", source_id=3, fetched_days_ago=1)
    other = add_item(conn, "https://x.com/i/web/status/222", source_id=3, fetched_days_ago=1)
    add_copies(conn, target, "111", "消す投稿の写し")
    add_copies(conn, other, "222", "残す投稿の写し")
    kept = rows_with(conn, "残す投稿の写し")
    assert len(rows_with(conn, "消す投稿の写し")) == len(kept) == 13

    for statement in removal_statements():
        conn.execute(statement, {"item_id": target, "post_id": "111"})

    assert rows_with(conn, "消す投稿の写し") == []
    assert rows_with(conn, "残す投稿の写し") == kept
    assert has_unsent_cards(conn, other) and not has_unsent_cards(conn, target)
    pending = {
        "公開待ちの深掘り": "SELECT item_id FROM dig_results WHERE published_at IS NULL",
        "深掘りの待ち": "SELECT item_id FROM dig_queue"
        " WHERE status = 'queued' OR now_requested_at IS NOT NULL",
        "送っていない和訳": "SELECT item_id FROM item_translations WHERE sent_at IS NULL",
        "送っていない返事": "SELECT r.item_id FROM dig_questions AS q JOIN dig_results AS r"
        " ON r.id = q.dig_result_id WHERE q.answer_message_id IS NULL",
    }
    assert {name: [row[0] for row in conn.execute(sql)] for name, sql in pending.items()} == {
        name: [other] for name in pending
    }
    # 未送信の調査は、ほかの記事の 2 件だけが残る
    assert [
        row[0]
        for row in conn.execute(
            "SELECT note_markdown FROM news_investigations"
            " WHERE status = 'done' AND message_id IS NULL ORDER BY id"
        )
    ] == ["残す投稿の写し", "残す投稿の写し https://x.com/i/web/status/222"]


def test_removal_request_without_a_post_id_touches_only_the_article(conn) -> None:
    # Web の記事では投稿の ID を入れない(NULL)。ほかの記事の x_signals と調査に当たらない
    target = add_item(conn, "https://blog.example/a", source_id=2, fetched_days_ago=1)
    other = add_item(conn, "https://blog.example/b", source_id=2, fetched_days_ago=1)
    add_copies(conn, other, "222", "残す写し")
    kept = rows_with(conn, "残す写し")

    for statement in removal_statements():
        conn.execute(statement, {"item_id": target, "post_id": None})

    assert rows_with(conn, "残す写し") == kept
