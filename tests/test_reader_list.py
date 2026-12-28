"""外のアプリへ渡す一覧(`intel reader list`。GH#763・設計 07)。"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app.cli import app
from app.config import Config
from app.db import apply_migrations, connect
from app.item_translation import run_translations
from app.models import NewsEntry
from app.news_choice import event_key
from app.purge import purge_expired
from app.reader_list import reader_list
from tests.test_delivery import add_digest, add_item

NOW = datetime(2026, 12, 26, 3, 0, tzinfo=UTC)
MADE = "2026-12-20T00:00:00Z"  # 期限(30 日)は 2027-01-19
LATER = "2026-12-26T01:00:00Z"
DIG_CARD = {
    "title": "深掘りの題",
    "writer_stance": "書き手",
    "for_you": "あなた",
    "for_world": "世の中",
    "quotes": [{"text": "引用", "why": "一言"}],
}


EVENT = event_key(NewsEntry("出来事", "起きたこと", [1, 3], [1, 3]))


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "intel.db"


@pytest.fixture
def conn(db_path: Path) -> sqlite3.Connection:
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")  # id=2
    yield conn
    conn.close()


@pytest.fixture
def config(tmp_path: Path, db_path: Path) -> Config:
    (tmp_path / "config.toml").write_text(f'[storage]\ndb_path = "{db_path}"\n')
    return Config(config_dir=tmp_path)


def seed(conn) -> None:
    """記事 3 件(1・2 = 配信した記事、3 = ニュースの材料)、配信 1 回、深掘り 1 件、調査 1 件。"""
    for number, (title, title_ja) in enumerate(
        [("Raw one", "記事その一"), ("記事その二", None), ("Raw three", "記事その三")], start=1
    ):
        assert (
            add_item(conn, f"https://a.example/{number}", title=title, title_ja=title_ja) == number
        )
    conn.execute("UPDATE analyses SET source_language = 'en', topic = '話題' WHERE item_id = 1")
    events = [
        {"label": "出来事", "summary": "起きたこと", "item_ids": [1, 3]},
        {"label": "別の出来事", "summary": "別のこと", "item_ids": [2]},
    ]
    add_digest(
        conn,
        [1],
        bookmark_item_ids=[2],
        trend_json=json.dumps({"events": events}),
        focus_json=json.dumps({"topics": [{"topic_id": 1, "name": "重点の名前", "subjects": 2}]}),
    )
    conn.execute(
        "UPDATE digests SET digest_date = '2026-12-20', generated_at = '2026-12-19T21:30:00Z'"
    )
    send_header(conn)
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, source_note_name, card_text, card_json,"
        " kept_note_markdown, source_note_markdown, bilingual_language, angle, created_at,"
        " published_at)"
        " VALUES (1, 'n', 's', 'カード', ?, '解説の全文', '対訳の全文', 'en', '観点', ?, ?)",
        (json.dumps(DIG_CARD), MADE, MADE),
    )
    conn.execute(
        "INSERT INTO news_investigations (digest_id, generation_key, event_index, label, summary,"
        " item_ids, status, requested_at, finished_at, note_name, note_markdown, card_text,"
        " card_json) VALUES (1, 'header:1', 1, '出来事', '起きたこと', '[1, 3]', 'done', ?, ?, 'i',"
        " ?, 'カード', '{\"title\": \"調査の題\"}')",
        (MADE, MADE, "調査の全文\n\n## 材料\n1. [材料の題](https://a.example/1)"),
    )


def send_header(conn) -> None:
    """配信したヘッダ。調査の依頼は、ヘッダごとの世代(header:<id>)に付く。"""
    conn.execute(
        "INSERT INTO digest_messages (digest_id, message_id, news_json)"
        " SELECT id, 100 + (SELECT count(*) FROM digest_messages), trend_json FROM digests"
    )


def entries(conn, config, **kwargs) -> dict[str, dict]:
    return {entry["id"]: entry for entry in reader_list(conn, config, now=NOW, **kwargs)["entries"]}


def missing_refs(found: dict[str, dict]) -> set[str]:
    """ほかの項目を指す id のうち、一覧に無いもの。"""
    refs: set[str] = set()
    for entry in found.values():
        if entry["type"] == "digest":
            refs.update(entry["articles"], entry["bookmarks"], entry["news"])
        elif entry["type"] == "news":
            refs.add(entry["digest"])
            if entry["investigation"] is not None:
                refs.add(entry["investigation"]["id"])
        elif entry["type"] == "dig":
            refs.add(entry["article"])
        elif entry["type"] == "investigation" and entry["news"] is not None:
            refs.add(entry["news"])
    return refs - set(found)


def without_rev(entry: dict) -> dict:
    return {key: value for key, value in entry.items() if key != "rev"}


def test_format_is_fixed(conn, config) -> None:
    # 外のアプリとの約束。項目を消す・意味を変えるときは VERSION を上げ、設計 07 も直す
    seed(conn)
    conn.execute("INSERT INTO item_keeps (item_id, kept_at) VALUES (1, ?)", (LATER,))

    result = reader_list(conn, config, now=NOW)

    assert {key: value for key, value in result.items() if key != "entries"} == {
        "version": 1,
        "generated_at": "2026-12-26T03:00:00Z",
        "total": 7,
        "removed": [],
    }
    assert all(len(entry["rev"]) == 16 for entry in result["entries"])
    found = {entry["id"]: without_rev(entry) for entry in result["entries"]}
    texts = {
        kind: found[owner]["texts"][index].pop("rev")
        for kind, owner, index in [
            ("explainer", "dig:1", 0),
            ("bilingual", "dig:1", 1),
            ("note", "investigation:1", 0),
        ]
    }
    assert len(set(texts.values())) == 3
    assert list(found) == [
        "digest:1",
        "article:1",
        "article:2",
        "news:1:1",
        "news:1:2",
        "dig:1",
        "investigation:1",
    ]
    assert found["digest:1"] == {
        "id": "digest:1",
        "type": "digest",
        "date": "2026-12-20",
        "generated_at": "2026-12-19T21:30:00Z",
        "sent_at": None,
        "degraded": False,
        "articles": ["article:1"],
        "bookmarks": ["article:2"],
        "news": ["news:1:1", "news:1:2"],
        "focus": ["重点の名前"],
        "notes": 0,
    }
    assert found["article:1"] == {
        "id": "article:1",
        "type": "article",
        "title": "記事その一",
        "original_title": "Raw one",
        "url": "https://a.example/1",
        "is_post": False,
        "source": "feed",
        "published_at": "2026-07-04T10:00:00Z",
        "language": "en",
        "analyzed": True,
        "body_missing": False,
        "category": "課題直結",
        "topic": "話題",
        "summary": "要約テキスト。",
        "implication": "示唆テキスト。",
        "reason": "理由",
        "reaction": None,
        "read": False,
        "dismissed": False,
        "skipped": False,
        "kept_at": LATER,
        "notes": 0,
        "dig_request": None,
        "translation_request": None,
        "texts": [],
    }
    assert (found["article:2"]["title"], found["article:2"]["original_title"]) == (
        "記事その二",
        None,
    )
    assert found["news:1:1"] == {
        "id": "news:1:1",
        "type": "news",
        "digest": "digest:1",
        "date": "2026-12-20",
        "position": 1,
        "title": "出来事",
        "summary": "起きたこと",
        "links": [
            {"url": "https://a.example/1", "host": "a.example"},
            {"url": "https://a.example/3", "host": "a.example"},
        ],
        "event": EVENT,
        "choice": None,
        "investigation": {"id": "investigation:1", "state": "done"},
    }
    assert found["dig:1"] == {
        "id": "dig:1",
        "type": "dig",
        "article": "article:1",
        "created_at": MADE,
        "angle": "観点",
        "review": None,
        "card": DIG_CARD,
        "questions": {"waiting": 0, "answered": 0, "failed": 0},
        "texts": [
            {"kind": "explainer", "chars": 5, "expires_at": None},
            {"kind": "bilingual", "chars": 5, "expires_at": "2027-01-19T00:00:00Z"},
        ],
    }
    assert found["investigation:1"] == {
        "id": "investigation:1",
        "type": "investigation",
        "news": "news:1:1",
        "date": "2026-12-20",
        "title": "出来事",
        "summary": "起きたこと",
        "state": "done",
        "requested_at": MADE,
        "finished_at": MADE,
        "card": {"title": "調査の題"},
        "texts": [{"kind": "note", "chars": 5, "expires_at": None}],
    }


# 受け取った後に起きる変更と、変わって出てくる項目。時刻の列を進めない変更も入れる
CHANGES = [
    (
        "UPDATE digests SET delivery_status = 'sent', sent_at = '2026-12-26T01:00:00Z'",
        {"digest:1"},
    ),
    (
        "INSERT INTO signals (kind, item_id, value, signal_date, created_at)"
        " VALUES ('reaction', 1, 'useful', '2026-12-26', '2026-12-26T01:00:00Z')",
        {"article:1"},
    ),
    # 同じ秒なら id の大きい方が最新
    (
        "INSERT INTO signals (kind, item_id, value, signal_date, created_at)"
        " VALUES ('reaction', 1, 'dig', '2026-12-26', '2026-12-26T01:00:00Z')",
        {"article:1"},
    ),
    (
        "INSERT INTO signals (kind, item_id, value, signal_date)"
        " VALUES ('followup_dig', 1, 'yes', '2026-12-26')",
        {"article:1"},
    ),
    ("INSERT INTO item_keeps (item_id) VALUES (2)", {"article:2"}),
    ("DELETE FROM item_keeps", {"article:2"}),
    ("INSERT INTO dig_dismissals (item_id) VALUES (2)", {"article:2"}),
    ("DELETE FROM dig_dismissals", {"article:2"}),
    ("INSERT INTO item_skips (item_id) VALUES (2)", {"article:2"}),
    ("DELETE FROM item_skips", {"article:2"}),
    (
        f"INSERT INTO news_choices (digest_id, event_key, choice) VALUES (1, '{EVENT}', 'skip')",
        {"news:1:1"},
    ),
    ("UPDATE news_choices SET choice = 'useful'", {"news:1:1"}),
    ("INSERT INTO item_notes (item_id, note) VALUES (1, 'ひとこと')", {"article:1"}),
    ("INSERT INTO digest_notes (digest_id, note) VALUES (1, 'ひとこと')", {"digest:1"}),
    # 🔖 で並んだだけの記事は、依頼に数えない
    ("INSERT INTO dig_outside_requests (item_id) VALUES (2)", {"article:2"}),
    ("UPDATE dig_outside_requests SET status = 'failed'", {"article:2"}),
    ("UPDATE dig_outside_requests SET status = 'done'", {"article:2"}),
    ("INSERT INTO dig_queue (item_id, source) VALUES (2, 'digest')", set()),
    ("UPDATE dig_queue SET now_requested_at = '2026-12-26T01:00:00Z'", {"article:2"}),
    ("UPDATE dig_queue SET now_started_at = '2026-12-26T01:01:00Z'", {"article:2"}),
    (
        "UPDATE dig_queue SET now_requested_at = NULL, now_started_at = NULL, status = 'done'",
        {"article:2"},
    ),
    (
        "INSERT INTO item_translations (item_id, reply_to_message_id) VALUES (1, 5)",
        {"article:1"},
    ),
    (
        "UPDATE item_translations SET status = 'running', started_at = '2026-12-26T01:00:00Z'",
        {"article:1"},
    ),
    (
        "UPDATE item_translations SET status = 'done', finished_at = '2026-12-26T01:02:00Z',"
        " translated_at = '2026-12-26T01:02:00Z', translation_ja = '和訳の全文'",
        {"article:1"},
    ),
    ("UPDATE item_translations SET translation_ja = NULL", {"article:1"}),
    ("UPDATE dig_results SET source_note_markdown = NULL", {"dig:1"}),
    ("UPDATE dig_results SET kept_note_markdown = '直した全文'", {"dig:1"}),
    ("UPDATE dig_results SET review_status = 'clean'", {"dig:1"}),
    (
        "INSERT INTO dig_questions (dig_result_id, question, question_message_id)"
        " VALUES (1, '質問', 9)",
        {"dig:1"},
    ),
    (
        "INSERT INTO dig_results (item_id, note_name, card_text) VALUES (1, 'm', 'カード')",
        {"dig:2"},
    ),
    (
        "INSERT INTO news_investigations (digest_id, generation_key, event_index, label, summary,"
        " item_ids) VALUES (1, 'header:1', 2, '別の出来事', '別のこと', '[2]')",
        {"investigation:2", "news:1:2"},
    ),
    (
        "UPDATE news_investigations SET status = 'failed', failure = 'internal',"
        " started_at = '2026-12-26T01:00:00Z', finished_at = '2026-12-26T01:01:00Z' WHERE id = 2",
        {"investigation:2", "news:1:2"},
    ),
    (
        "INSERT INTO analyses (item_id, title_ja, summary, category, relevance_score, novelty,"
        " recommendation_reason, implication, engine, model, prompt_version, input_hash,"
        " analyzed_at) SELECT item_id, '付け直した題', summary, category,"
        " relevance_score, novelty, recommendation_reason, implication, engine, model,"
        " prompt_version, 'sha256:n', '2099-01-01T00:00:00Z' FROM analyses WHERE item_id = 2",
        {"article:2"},
    ),
    # --force の作り直し。同じ行の中身だけが変わる
    ("UPDATE digests SET item_ids = '[1, 3]'", {"digest:1", "article:3"}),
    ("UPDATE digests SET item_ids = '[1]'", {"digest:1"}),
    ("UPDATE digests SET trend_json = NULL", {"digest:1", "investigation:1", "investigation:2"}),
]
# 取り下げの記録と、間違えたときの取り消し。もとの記事から作ったものも一緒に消え、一緒に戻る
WITHDRAWALS = [
    (
        "INSERT INTO withdrawals (kind, ref_id) VALUES ('item', 1)",
        {"digest:1"},
        {"article:1", "news:1:1", "dig:1", "investigation:1"},
    ),
    (
        "DELETE FROM withdrawals",
        {"digest:1", "article:1", "news:1:1", "dig:1", "investigation:1"},
        set(),
    ),
    (
        "INSERT INTO withdrawals (kind, ref_id) VALUES ('item', 2)",
        {"digest:1"},
        {"article:2", "news:1:2"},
    ),
    (
        "INSERT INTO withdrawals (kind, ref_id) VALUES ('investigation', 1)",
        {"news:1:1"},
        {"investigation:1"},
    ),
    # 3 件の記録が、同時に効く
    (
        "INSERT INTO withdrawals (kind, ref_id) VALUES ('item', 1)",
        {"digest:1"},
        {"article:1", "news:1:1", "dig:1"},
    ),
]
REMOVED = {
    "UPDATE digests SET item_ids = '[1]'": {"article:3"},
    "UPDATE digests SET trend_json = NULL": {"news:1:1", "news:1:2"},
}


def test_every_change_comes_out_of_the_difference(conn, config) -> None:
    seed(conn)
    copy = entries(conn, config)
    for sql, changed in CHANGES:
        assert conn.execute(sql).rowcount >= 1, sql
        known = {key: entry["rev"] for key, entry in copy.items()}

        result = reader_list(conn, config, known, now=NOW)

        assert {entry["id"] for entry in result["entries"]} == changed, sql
        assert result["removed"] == [
            {"id": key, "reason": "gone"} for key in known if key in REMOVED.get(sql, set())
        ], sql
        copy.update({entry["id"]: entry for entry in result["entries"]})
        for removed in result["removed"]:
            del copy[removed["id"]]
        # 差分を当て続けた相手の控えが、全部を取り直したものと同じになる
        assert copy == entries(conn, config), sql
        assert len(copy) == result["total"], sql
        assert missing_refs(copy) == set(), sql


def test_withdrawal_removes_everything_made_from_it(conn, config) -> None:
    seed(conn)
    copy = entries(conn, config)
    for sql, changed, removed in WITHDRAWALS:
        assert conn.execute(sql).rowcount == 1, sql
        known = {key: entry["rev"] for key, entry in copy.items()}

        result = reader_list(conn, config, known, now=NOW)

        assert {entry["id"] for entry in result["entries"]} == changed, sql
        assert {entry["id"] for entry in result["removed"]} == removed, sql
        assert {entry["reason"] for entry in result["removed"]} <= {"withdrawn"}, sql
        copy.update({entry["id"]: entry for entry in result["entries"]})
        for entry in result["removed"]:
            del copy[entry["id"]]
        assert copy == entries(conn, config), sql
        assert len(copy) == result["total"], sql
        assert missing_refs(copy) == set(), sql


def test_an_event_that_only_links_to_a_withdrawn_article_is_removed(conn, config) -> None:
    """材料が違う調査は、その出来事に結ばない。残っても、消した出来事を指さない。"""
    seed(conn)
    news = json.loads(conn.execute("SELECT trend_json FROM digests").fetchone()[0])
    news["events"][0] |= {"item_ids": [1, 2], "source_ids": [1, 3]}  # 調査の材料は [1, 3]
    conn.execute("UPDATE digests SET trend_json = ?", (json.dumps(news),))
    known = {key: entry["rev"] for key, entry in entries(conn, config).items()}
    conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', 2)")

    result = reader_list(conn, config, known, now=NOW)

    assert {"id": "news:1:1", "reason": "withdrawn"} in result["removed"]
    assert missing_refs(entries(conn, config)) == set()


def test_an_empty_topic_name_is_not_shown(conn, config) -> None:
    seed(conn)
    focus = json.loads(conn.execute("SELECT focus_json FROM digests").fetchone()[0])
    focus["topics"].append(focus["topics"][0] | {"topic_id": 99, "name": ""})
    conn.execute("UPDATE digests SET focus_json = ?", (json.dumps(focus),))
    assert entries(conn, config)["digest:1"]["focus"] == ["重点の名前"]


def test_withdrawn_article_leaves_no_trace(conn, config) -> None:
    # 3 は、配信した記事ではなく、出来事のリンクか材料にだけ出る
    seed(conn)
    events = [
        {"label": "消える出来事", "summary": "文", "item_ids": [2, 3]},
        {"label": "これも消える", "summary": "文", "item_ids": [2], "source_ids": [2, 3]},
        {"label": "残る出来事", "summary": "別の文", "item_ids": [2]},
    ]
    conn.execute("UPDATE digests SET trend_json = ?", (json.dumps({"events": events}),))
    conn.execute("DELETE FROM news_investigations")
    for generation, index, label, items in [
        ("header:1", 1, "消える出来事", [2, 3]),
        ("header:0", 1, "前の版", [3]),
        ("header:0", 2, "残る調査", [2]),
    ]:
        conn.execute(
            "INSERT INTO news_investigations (digest_id, generation_key, event_index, label,"
            " summary, item_ids) VALUES (1, ?, ?, ?, '文', ?)",
            (generation, index, label, json.dumps(items)),
        )
    # 記事 3 の深掘りは dig:2 で、記事の id と違う
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text) VALUES (3, 'm', 'カード')"
    )
    before = entries(conn, config)
    assert before["investigation:1"]["news"] == "news:1:1"
    conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', 3)")

    found = entries(conn, config)

    # 残る出来事の番号は変えない
    assert set(before) - set(found) == {
        "article:3",
        "dig:2",
        "news:1:1",
        "news:1:2",
        "investigation:1",
        "investigation:2",
    }
    assert found["digest:1"]["news"] == ["news:1:3"]
    # 配信を作り直して、調査が出来事と結び付かなくなっても、出てこない
    conn.execute("UPDATE digests SET trend_json = NULL")
    assert entries(conn, config).keys() == before.keys() - {
        *(set(before) - set(found)),
        "news:1:3",
    }
    dump = json.dumps(found, ensure_ascii=False)
    for text in ("https://a.example/3", "Raw three", "記事その三", "消える", "前の版"):
        assert text in json.dumps(before, ensure_ascii=False), text
        assert text not in dump, text


def test_withdrawal_is_kept_without_the_row(conn, config) -> None:
    seed(conn)
    known = {key: entry["rev"] for key, entry in entries(conn, config).items()}
    # 99 は、items に行が無い
    conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', 1), ('item', 99)")
    conn.execute("UPDATE digests SET item_ids = '[]', trend_json = NULL")
    conn.execute("DELETE FROM dig_results")
    removed = reader_list(conn, config, known | {"article:99": "0" * 16}, now=NOW)["removed"]
    reasons = {entry["id"]: entry["reason"] for entry in removed}
    assert reasons.keys() == {
        "article:1",
        "article:99",
        "news:1:1",
        "news:1:2",
        "dig:1",
        "investigation:1",
    }
    assert reasons["article:1"] == reasons["article:99"] == "withdrawn"
    assert reasons["news:1:2"] == "gone"  # 取り下げと関係なく無くなったもの


def test_older_analysis_does_not_replace_the_latest(conn, config) -> None:
    seed(conn)
    before = entries(conn, config)
    conn.execute(
        "INSERT INTO analyses (item_id, title_ja, summary, category, relevance_score, novelty,"
        " recommendation_reason, implication, engine, model, prompt_version, input_hash,"
        " analyzed_at) SELECT item_id, '古い題', summary, category, relevance_score, novelty,"
        " recommendation_reason, implication, engine, model, prompt_version, 'sha256:o',"
        " '2020-01-01T00:00:00Z' FROM analyses WHERE item_id = 1"
    )
    assert entries(conn, config) == before


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO item_keeps (item_id) VALUES (3)",
        "INSERT INTO item_notes (item_id, note) VALUES (3, 'ひとこと')",
        "INSERT INTO item_translations (item_id, reply_to_message_id) VALUES (3, 5)",
        "INSERT INTO dig_results (item_id, note_name, card_text) VALUES (3, 'm', 'カード')",
        "INSERT INTO dig_queue (item_id, source, requested_at)"
        " VALUES (3, 'request', '2026-12-26T01:00:00Z')",
        "INSERT INTO dig_queue (item_id, source, now_requested_at)"
        " VALUES (3, 'digest', '2026-12-26T01:00:00Z')",
    ],
)
def test_undelivered_article_is_listed_once_it_is_used(conn, config, sql) -> None:
    seed(conn)
    assert "article:3" not in entries(conn, config)
    conn.execute(sql)
    assert "article:3" in entries(conn, config)


def test_longer_lasting_translation_is_listed(conn, config) -> None:
    seed(conn)
    conn.execute("UPDATE dig_results SET translation_ja = '深掘りの和訳'")
    conn.execute(
        "INSERT INTO item_translations (item_id, reply_to_message_id, status, started_at,"
        " finished_at, translated_at, translation_ja) VALUES (1, 5, 'done', ?, ?, ?, '和訳')",
        (LATER, LATER, LATER),
    )
    [text] = entries(conn, config)["article:1"]["texts"]
    assert (text["chars"], text["expires_at"]) == (2, "2027-01-25T01:00:00Z")


def test_all_tables_are_read_at_one_moment(conn, config, db_path) -> None:
    seed(conn)
    before = entries(conn, config)
    writer = connect(db_path)
    selects = []
    wrote = []

    def write_in_the_middle(sql: str) -> None:
        # 最初の SELECT の後、次の SELECT の前に、別のプロセスの書き込みを挟む
        if not sql.lstrip().startswith("SELECT"):
            return
        selects.append(sql)
        if len(selects) == 2:
            wrote.append(writer.execute("INSERT INTO item_keeps (item_id) VALUES (1)").rowcount)

    conn.set_trace_callback(write_in_the_middle)
    during = entries(conn, config)
    conn.set_trace_callback(None)
    writer.close()

    assert wrote == [1]
    assert during == before
    assert entries(conn, config)["article:1"]["kept_at"] is not None


def test_expired_text_disappears_before_purge(conn, config) -> None:
    seed(conn)
    conn.execute("UPDATE dig_results SET translation_ja = '和訳の全文'")
    before = entries(conn, config)
    assert before["article:1"]["texts"][0]["expires_at"] == "2027-01-19T00:00:00Z"
    known = {key: entry["rev"] for key, entry in before.items()}

    def after(moment: datetime) -> dict[str, list[str]]:
        result = reader_list(conn, config, known, now=moment)
        return {e["id"]: [text["kind"] for text in e["texts"]] for e in result["entries"]}

    assert after(datetime(2027, 1, 18, 23, 59, 59, tzinfo=UTC)) == {}
    assert after(datetime(2027, 1, 19, tzinfo=UTC)) == {"article:1": [], "dig:1": ["explainer"]}


def test_text_without_its_time_is_not_listed(conn, config) -> None:
    # 消す時刻を示せない和訳を、期限なしの文として出さない
    seed(conn)
    conn.execute(
        "INSERT INTO item_translations (item_id, reply_to_message_id, status, translation_ja)"
        " VALUES (1, 5, 'done', '和訳')"
    )
    assert entries(conn, config)["article:1"]["texts"] == []


def test_expiry_matches_purge(conn, config) -> None:
    # 一覧が付ける消す時刻と、毎朝の purge が消す行が、同じ数え方か
    seed(conn)
    for days in (29, 31):
        conn.execute(
            "INSERT INTO dig_results (item_id, note_name, source_note_name, card_text,"
            " source_note_markdown, bilingual_language, translation_ja, created_at, published_at)"
            " VALUES (2, ?, 's', 'カード', '対訳', 'en', '和訳',"
            " strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?), strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))",
            (f"d{days}", f"-{days} days"),
        )
    listed = reader_list(conn, config)

    purge_expired(conn, config, logging.getLogger("test"))

    assert reader_list(conn, config)["entries"] == listed["entries"]
    kept = {e["id"]: [t["kind"] for t in e["texts"]] for e in listed["entries"] if "texts" in e}
    assert (kept["dig:2"], kept["dig:3"]) == (["bilingual"], [])


@pytest.mark.parametrize("url", ["https://x.com/i/web/status/1", "https://mobile.x.com/u/status/1"])
def test_post_text_never_comes_out(conn, config, url) -> None:
    item_id = add_item(conn, url, title="投稿の写し", title_ja=None)
    conn.execute('UPDATE items SET raw_payload = \'{"text": "投稿の写し"}\'')
    add_digest(conn, [item_id])
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, source_note_name, card_text, note_markdown,"
        " kept_note_markdown, source_note_markdown, bilingual_language, translation_ja,"
        " review_findings, published_at)"
        " VALUES (?, 'n', 's', '投稿の写し', '投稿の写し', '解説', '投稿の写し', 'en',"
        " '投稿の写し', '投稿の写し', '2026-12-25T00:00:00Z')",
        (item_id,),
    )
    found = entries(conn, config)

    assert "投稿の写し" not in json.dumps(found, ensure_ascii=False)
    article = found[f"article:{item_id}"]
    assert (article["is_post"], article["title"], article["texts"]) == (True, None, [])
    assert [text["kind"] for text in found["dig:1"]["texts"]] == ["explainer"]


@pytest.mark.parametrize(
    ("url", "title", "summary", "original"),
    [
        ("https://x.com/i/web/status/1", "原題", "要約", None),
        ("https://mobile.x.com/u/status/1", "原題", "要約", None),
        # 短い投稿では、同じ文になることがある
        ("https://x.com/i/web/status/1", "見出し", "見出し", None),
        ("https://a.example/post", "原題", "要約", "原題"),
    ],
)
def test_headline_and_summary_are_listed_for_posts_too(
    conn, config, url, title, summary, original
) -> None:
    # LLM が書いた見出しと要約は、投稿でも渡す(ADR 0008)。渡さないのは投稿の原題
    item_id = add_item(conn, url, title=title, title_ja="見出し", summary=summary)
    add_digest(conn, [item_id])

    article = entries(conn, config)[f"article:{item_id}"]

    shown = (article["title"], article["original_title"], article["summary"])
    assert shown == ("見出し", original, summary)


def test_source_text_of_unpublished_dig_is_not_listed(conn, config) -> None:
    # 書き出す前の行の source_note_markdown は、日本語の記事の原文でありうる
    seed(conn)
    conn.execute("UPDATE dig_results SET published_at = NULL")
    assert [t["kind"] for t in entries(conn, config)["dig:1"]["texts"]] == ["explainer"]


@pytest.mark.parametrize(
    ("url", "shown"), [("https://a.example/post", "原題"), ("https://x.com/u/status/1", None)]
)
def test_article_without_analysis_shows_only_web_title(conn, config, url, shown) -> None:
    item_id = add_item(conn, url, title="原題", title_ja=None)
    conn.execute("DELETE FROM analyses")
    add_digest(conn, [item_id])
    assert entries(conn, config)[f"article:{item_id}"]["title"] == shown


@pytest.mark.parametrize(
    ("url", "title"), [("https://a.example/d", "Raw"), ("https://x.com/u/status/1", None)]
)
def test_failed_analysis_has_no_summary(conn, config, url, title) -> None:
    # 分析に失敗した行の要約は、LLM の文ではなく原題
    item_id = add_item(
        conn, url, title="Raw", title_ja=None, summary="Raw", degraded=1, extraction_failed=1
    )
    add_digest(conn, [item_id], status="degraded")
    found = entries(conn, config)
    article = found[f"article:{item_id}"]
    assert (article["title"], article["analyzed"], article["body_missing"]) == (title, False, False)
    assert {article[key] for key in ("summary", "implication", "reason", "category", "topic")} == {
        None
    }
    assert found["digest:1"]["degraded"] is True


def test_request_states(conn, config) -> None:
    seed(conn)

    def requests() -> tuple[dict | None, dict | None]:
        article = entries(conn, config)["article:2"]
        return article["dig_request"], article["translation_request"]

    def state(name: str, at: str) -> dict:
        return {"state": name, "requested_at": at}

    assert requests() == (None, None)
    # 深掘り: 夜の一覧へのリプライ → 今すぐ → 作り始め → 明朝へ回す → できた
    conn.execute(
        "INSERT INTO dig_queue (item_id, source, requested_at)"
        " VALUES (2, 'request', '2026-12-25T12:00:00Z')"
    )
    assert requests()[0] == state("accepted", "2026-12-25T12:00:00Z")
    conn.execute("UPDATE dig_queue SET now_requested_at = '2026-12-25T13:00:00Z'")
    assert requests()[0] == state("accepted", "2026-12-25T13:00:00Z")
    conn.execute("UPDATE dig_queue SET now_started_at = '2026-12-25T13:00:05Z'")
    assert requests()[0] == state("making", "2026-12-25T13:00:00Z")
    conn.execute(
        "UPDATE dig_queue SET now_requested_at = NULL, now_started_at = NULL,"
        " requested_at = '2026-12-25T13:05:00Z'"
    )
    assert requests()[0] == state("accepted", "2026-12-25T13:05:00Z")
    conn.execute("UPDATE dig_queue SET status = 'done'")
    assert requests()[0] is None

    # 外のアプリからの深掘り。Telegram でも頼んであれば、作り始めた方か、Telegram の依頼を出す
    outside, queued = "2026-12-25T13:20:00Z", "2026-12-25T13:21:00Z"
    conn.execute(
        "INSERT INTO dig_outside_requests (item_id, requested_at) VALUES (2, ?)", (outside,)
    )
    expected = {
        "requested": ("accepted", "accepted"),
        "running": ("making", "making"),
        "failed": ("failed", "accepted"),
        "done": (None, "accepted"),
    }
    for status, (alone, both) in expected.items():
        conn.execute("UPDATE dig_outside_requests SET status = ?", (status,))
        assert requests()[0] == (alone and state(alone, outside))
        conn.execute("UPDATE dig_queue SET status = 'queued', requested_at = ?", (queued,))
        assert requests()[0] == state(both, outside if status == "running" else queued)
        conn.execute("UPDATE dig_queue SET status = 'done'")

    # 和訳: 頼み直したら、前の失敗ではなく新しい依頼の状態になる
    ask = (
        "INSERT INTO item_translations (item_id, reply_to_message_id, requested_at)"
        " VALUES (2, 5, ?)"
    )
    first, second = "2026-12-25T14:00:00Z", "2026-12-25T15:00:00Z"
    conn.execute(ask, (first,))
    assert requests()[1] == state("accepted", first)
    conn.execute("UPDATE item_translations SET status = 'running'")
    assert requests()[1] == state("making", first)
    conn.execute("UPDATE item_translations SET status = 'failed'")
    assert requests()[1] == state("failed", first)
    conn.execute(ask, (second,))
    assert requests()[1] == state("accepted", second)
    conn.execute("UPDATE item_translations SET status = 'done' WHERE requested_at = ?", (second,))
    assert requests()[1] == state("done", second)

    # 作っている途中にパスして、別の観点で頼み直した
    conn.execute(
        "UPDATE dig_queue SET status = 'queued', now_requested_at = NULL,"
        " now_started_at = '2026-12-25T13:10:00Z', requested_at = '2026-12-25T13:11:00Z'"
    )
    assert requests()[0] == state("accepted", "2026-12-25T13:11:00Z")

    # 調査
    states = {}
    for status in ("requested", "running", "done", "failed"):
        conn.execute("UPDATE news_investigations SET status = ?", (status,))
        found = entries(conn, config)
        assert found["news:1:1"]["investigation"]["state"] == found["investigation:1"]["state"]
        states[status] = found["investigation:1"]["state"]
    assert states == {
        "requested": "accepted",
        "running": "making",
        "done": "done",
        "failed": "failed",
    }


def test_question_counts(conn, config) -> None:
    seed(conn)
    for message_id, status in enumerate(["pending", "answered", "answered", "failed"], start=9):
        conn.execute(
            "INSERT INTO dig_questions (dig_result_id, question, question_message_id, status)"
            " VALUES (1, '質問', ?, ?)",
            (message_id, status),
        )
    assert entries(conn, config)["dig:1"]["questions"] == {
        "waiting": 1,
        "answered": 2,
        "failed": 1,
    }


def test_passed_request_does_not_keep_an_article(conn, config) -> None:
    seed(conn)
    conn.execute(
        "INSERT INTO dig_queue (item_id, source, requested_at)"
        " VALUES (3, 'request', '2026-12-25T12:00:00Z')"
    )
    assert "article:3" in entries(conn, config)
    conn.execute("UPDATE dig_queue SET status = 'passed'")
    assert "article:3" not in entries(conn, config)


def test_investigation_belongs_to_one_generation(conn, config) -> None:
    # 同じ中身で送り直しても、前のヘッダに頼んだ調査は、今の出来事に結ばない(GH#596)
    seed(conn)
    conn.execute("UPDATE digest_messages SET superseded_at = '2026-12-20T01:00:00Z'")
    send_header(conn)
    add = (
        "INSERT INTO news_investigations (digest_id, generation_key, event_index, label, summary,"
        " item_ids) VALUES (1, ?, 1, '出来事', '起きたこと', ?)"
    )
    conn.execute(add, ("header:2", "[1, 3]"))
    conn.execute(
        "INSERT INTO news_investigations (digest_id, generation_key, event_index, label, summary,"
        " item_ids) VALUES (1, 'header:1', 2, '別の出来事', '別のこと', '[2]')"
    )
    found = entries(conn, config)
    assert found["news:1:1"]["investigation"] == {"id": "investigation:2", "state": "accepted"}
    assert found["news:1:2"]["investigation"] is None
    assert [found[f"investigation:{i}"]["news"] for i in (1, 2, 3)] == [None, "news:1:1", None]

    # 材料が違えば、別の出来事
    conn.execute("UPDATE news_investigations SET item_ids = '[1]' WHERE id = 2")
    assert entries(conn, config)["investigation:2"]["news"] is None


def test_investigation_requested_before_delivery_is_not_tied(conn, config) -> None:
    from app.investigate_ledger import cli_investigation_event, request_investigation

    seed(conn)
    conn.execute("DELETE FROM digest_messages")
    conn.execute("DELETE FROM news_investigations")
    digest_id, generation_key, entry = cli_investigation_event(conn, "2026-12-20", 1)
    assert request_investigation(conn, digest_id, generation_key, 1, entry) == "accepted"
    send_header(conn)
    # 世代を中身の hash で表すので、同じ中身で作り直した配信と見分けられない
    found = entries(conn, config)
    assert (found["investigation:1"]["news"], found["investigation:1"]["title"]) == (None, "出来事")
    assert found["news:1:1"]["investigation"] is None


def test_investigation_is_not_tied_to_another_event(conn, config) -> None:
    # 依頼した後の --force で、同じ番号が別の出来事になった
    seed(conn)
    events = [{"label": "入れ替わった出来事", "summary": "別", "item_ids": [2]}]
    conn.execute("UPDATE digests SET trend_json = ?", (json.dumps({"events": events}),))
    found = entries(conn, config)
    assert found["investigation:1"]["news"] is None
    assert found["news:1:1"]["investigation"] is None


# --- command ---


def run(config, *args: str, stdin: str | None = None):
    return CliRunner().invoke(
        app, ["reader", "list", "--config-dir", str(config.config_dir), *args], input=stdin
    )


def test_command_prints_only_changes_in_ascii(conn, config, tmp_path) -> None:
    seed(conn)
    full = run(config)
    assert full.exit_code == 0 and full.stdout.isascii()
    first = json.loads(full.stdout)
    assert first["total"] == len(first["entries"]) == 7
    known = json.dumps({entry["id"]: entry["rev"] for entry in first["entries"]})
    (tmp_path / "known.json").write_text(known)

    again = json.loads(run(config, "--known", str(tmp_path / "known.json")).stdout)
    assert (again["total"], again["entries"], again["removed"]) == (7, [], [])
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (1)")
    changed = json.loads(run(config, "--known", "-", stdin=known).stdout)
    assert [entry["id"] for entry in changed["entries"]] == ["article:1"]


@pytest.mark.parametrize("known", ["", "[]", '{"article:1": 1}', "{", "[" * 20000])
def test_command_rejects_broken_known(conn, config, known) -> None:
    result = run(config, "--known", "-", stdin=known)
    assert (result.exit_code, result.stdout) == (2, "")
    assert "--known を読めない" in result.stderr


@pytest.mark.parametrize("sent", [True, False])
def test_expired_translation_stays_done_whether_or_not_it_was_sent(conn, config, sent) -> None:
    # 送り終える前に期限が来ると、次の実行が台帳の依頼を failed に閉じる。できたことは変わらない
    seed(conn)
    conn.execute(
        "INSERT INTO item_translations (item_id, reply_to_message_id, status, requested_at,"
        " translation_ja, translated_at, sent_parts, sent_at)"
        " VALUES (2, 5, 'done', '2026-11-01T00:00:00Z', '訳', '2026-11-01T00:01:00Z', ?, ?)",
        (int(sent), "2026-11-01T00:02:00Z" if sent else None),
    )
    log = logging.getLogger("test")
    purge_expired(conn, config, log)
    run_translations(conn, config, pytest.fail, lambda *_: None, log)  # LLM は呼ばない
    status = conn.execute("SELECT status FROM item_translations").fetchone()[0]
    assert status == ("done" if sent else "failed")

    article = entries(conn, config)["article:2"]
    assert article["translation_request"] == {
        "state": "done",
        "requested_at": "2026-11-01T00:00:00Z",
    }
    assert article["texts"] == []


def test_command_neither_waits_nor_blocks_a_writer(conn, config, db_path) -> None:
    seed(conn)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (1)")
    result = json.loads(run(config).stdout)  # 書き込みの途中でも待たずに、確定した分を出す
    assert {e["id"]: e for e in result["entries"]}["article:1"]["kept_at"] is None
    conn.execute("COMMIT")

    reader = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM items").fetchone()
    conn.execute("PRAGMA busy_timeout = 0")
    conn.execute("DELETE FROM item_keeps")  # 読んでいる途中でも書ける
    reader.close()


def test_command_never_creates_or_migrates_db(config, db_path) -> None:
    missing = run(config)
    assert (missing.exit_code, missing.stdout, db_path.exists()) == (1, "", False)
    empty = sqlite3.connect(db_path)
    empty.execute("PRAGMA user_version = 1")
    empty.close()
    before = db_path.read_bytes()
    old = run(config)
    assert (old.exit_code, old.stdout, db_path.read_bytes()) == (1, "", before)
    assert "DB が読めない" in old.stderr


def test_command_stops_without_the_withdrawals_table(conn, config) -> None:
    # 取り下げを読めないまま、消したはずのものを渡さない
    seed(conn)
    conn.execute("DROP TABLE withdrawals")
    conn.commit()
    result = run(config)
    assert (result.exit_code, result.stdout) == (1, "")
    assert "DB が読めない" in result.stderr
