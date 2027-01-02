import contextlib
import fcntl
import json
import os
import shutil
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from app.db import (
    MIGRATIONS_DIR,
    MigrationError,
    apply_migrations,
    connect,
    discover_migrations,
    is_permanent_db_error,
    write_transaction,
)

_HANG_GUARD_SECONDS = 30  # 並行のテストが止まったときだけ効く上限(正否の判定には使わない)


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    yield conn
    conn.close()


def test_connect_sets_pragmas(tmp_path: Path) -> None:
    conn = connect(tmp_path / "intel.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL


def _raised(sql: str, connection: sqlite3.Connection, params: tuple = ()) -> Exception:
    with pytest.raises(sqlite3.Error) as caught:
        connection.execute(sql, params).fetchall()
    return caught.value


def test_permanent_db_error_is_missing_schema_or_corruption(conn, tmp_path: Path) -> None:
    # GH#731: IntegrityError なども DatabaseError の子クラスなので、実際の失敗で範囲を固定する
    assert is_permanent_db_error(_raised("SELECT * FROM missing", conn))
    assert is_permanent_db_error(_raised("SELECT blocked FROM sources", conn))  # locked を含む名前
    duplicate = _raised("INSERT INTO sources (id, type, name) VALUES (1, 'rss', 'x')", conn)
    assert isinstance(duplicate, sqlite3.IntegrityError)
    assert not is_permanent_db_error(duplicate)
    misuse = _raised("SELECT ?", conn)
    assert isinstance(misuse, sqlite3.ProgrammingError)
    assert not is_permanent_db_error(misuse)
    assert not is_permanent_db_error(KeyError("title"))

    conn.execute("PRAGMA busy_timeout=0")
    other = connect(tmp_path / "intel.db")
    other.execute("BEGIN IMMEDIATE")
    locked = _raised("DELETE FROM sources", conn)
    other.close()
    assert "locked" in str(locked) and not is_permanent_db_error(locked)
    # errorcode の付かない例外は、SQLite の決まった文だけをロック競合とみなす
    assert not is_permanent_db_error(sqlite3.OperationalError("database is locked"))
    assert is_permanent_db_error(sqlite3.OperationalError("no such column: blocked"))


@pytest.mark.parametrize(
    ("offset", "code"),
    [(0, sqlite3.SQLITE_NOTADB), (100, sqlite3.SQLITE_CORRUPT)],
    ids=["not-a-db", "malformed"],
)
def test_permanent_db_error_includes_broken_file(conn, tmp_path: Path, offset, code) -> None:
    conn.close()
    broken = tmp_path / "broken.db"
    data = bytearray((tmp_path / "intel.db").read_bytes())
    data[offset : offset + 100] = b"\xff" * 100  # 先頭は DB の印、100 byte 目からは schema の表
    broken.write_bytes(data)
    connection = sqlite3.connect(broken)
    error = _raised("SELECT * FROM sources", connection)
    connection.close()
    assert type(error) is sqlite3.DatabaseError and error.sqlite_errorcode == code
    assert is_permanent_db_error(error)


def test_permanent_db_error_includes_index_corruption() -> None:
    # GH#731: 索引と行の食い違いは、file の形が正しくても拡張コード(SQLITE_CORRUPT_INDEX)で届く
    connection = sqlite3.connect(":memory:", autocommit=True)
    connection.executescript(
        "CREATE TABLE t (id INTEGER PRIMARY KEY, a); INSERT INTO t (a) VALUES (1);"
        "CREATE INDEX ix ON t (a); CREATE TABLE empty (a); CREATE INDEX ix_empty ON empty (a);"
        "PRAGMA writable_schema = ON;"
        "UPDATE sqlite_schema SET rootpage ="
        " (SELECT rootpage FROM sqlite_schema WHERE name = 'ix_empty') WHERE name = 'ix';"
        "PRAGMA writable_schema = RESET;"
    )
    error = _raised("DELETE FROM t WHERE id = 1", connection)
    connection.close()
    assert error.sqlite_errorcode == sqlite3.SQLITE_CORRUPT_INDEX
    assert is_permanent_db_error(error)


def test_connect_without_create_opens_only_an_existing_db(tmp_path: Path) -> None:
    db_path = tmp_path / "空白 と?#%.db"
    with pytest.raises(sqlite3.DatabaseError):
        connect(db_path, create=False)
    assert list(tmp_path.iterdir()) == []
    connect(db_path).execute("CREATE TABLE t (id INTEGER)").connection.close()
    conn = connect(db_path, create=False)
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn.execute("INSERT INTO t VALUES (1)")
    conn.close()


@pytest.mark.parametrize("content", [None, "", "DB でないファイル\n" * 100])
def test_connect_without_create_leaves_anything_else_alone(tmp_path: Path, content) -> None:
    db_path = tmp_path / "intel.db"
    if content is None:
        db_path.mkdir()
    else:
        db_path.write_text(content, encoding="utf-8")
    db_path.chmod(0o755)
    with pytest.raises(sqlite3.DatabaseError):
        connect(db_path, create=False)
    assert db_path.stat().st_mode & 0o777 == 0o755
    assert content is None or db_path.read_text(encoding="utf-8") == content
    assert [path.name for path in tmp_path.iterdir()] == ["intel.db"]


@pytest.mark.parametrize("mode", ["DELETE", "WAL"])
def test_connect_without_create_does_not_change_another_db(tmp_path: Path, mode: str) -> None:
    db_path = tmp_path / "intel.db"
    other = sqlite3.connect(db_path, autocommit=True)
    other.execute(f"PRAGMA journal_mode={mode}")
    other.execute("CREATE TABLE t (id INTEGER)")
    other.close()
    db_path.chmod(0o644)
    content = db_path.read_bytes()
    if mode == "DELETE":
        with pytest.raises(sqlite3.DatabaseError):
            connect(db_path, create=False)
    else:  # 開けるが、並んでできる file の権限も変えない
        conn = connect(db_path, create=False)
        modes = {path.name: path.stat().st_mode & 0o777 for path in tmp_path.iterdir()}
        conn.close()
        assert modes == dict.fromkeys(("intel.db", "intel.db-wal", "intel.db-shm"), 0o644)
    assert (db_path.read_bytes(), db_path.stat().st_mode & 0o777) == (content, 0o644)


def test_connect_creates_a_private_db_in_a_read_only_directory(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "intel.db"
    db_path.parent.mkdir()
    db_path.parent.chmod(0o500)
    connect(db_path).close()
    assert db_path.stat().st_mode & 0o777 == 0o600


def test_connect_creates_private_db_and_sidecars(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "intel.db"
    connection = connect(db_path)
    try:
        connection.execute("CREATE TABLE sample (id INTEGER)")
        assert db_path.parent.stat().st_mode & 0o777 == 0o700
        for path in (db_path, db_path.with_name("intel.db-wal"), db_path.with_name("intel.db-shm")):
            assert path.exists()
            assert path.stat().st_mode & 0o777 == 0o600
        apply_migrations(connection, db_path)
        assert db_path.with_name("intel.db.bak").stat().st_mode & 0o777 == 0o600
    finally:
        connection.close()


def test_connect_restricts_existing_db_sidecars_and_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "intel.db"
    connection = connect(db_path)
    connection.execute("CREATE TABLE sample (id INTEGER)")
    backup_path = db_path.with_name("intel.db.bak")
    backup_path.write_bytes(b"backup")
    db_path.parent.chmod(0o755)
    paths = (
        db_path,
        db_path.with_name("intel.db-wal"),
        db_path.with_name("intel.db-shm"),
        backup_path,
    )
    for path in paths:
        path.chmod(0o644)
    second = connect(db_path)
    try:
        assert db_path.parent.stat().st_mode & 0o777 == 0o700
        for path in paths:
            assert path.stat().st_mode & 0o777 == 0o600
    finally:
        second.close()
        connection.close()


def test_connect_continues_when_chmod_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "intel.db"
    db_path.touch(mode=0o644)

    def deny_chmod(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("chmod denied")

    monkeypatch.setattr(os, "chmod", deny_chmod)
    connection = connect(db_path)
    try:
        connection.execute("CREATE TABLE sample (id INTEGER)")
        assert connection.execute("SELECT count(*) FROM sample").fetchone()[0] == 0
    finally:
        connection.close()


def test_apply_migrations_records_ledger_and_seeds_manual(conn: sqlite3.Connection) -> None:
    ledger = conn.execute("SELECT version, filename FROM schema_migrations").fetchall()
    assert [(row["version"], row["filename"]) for row in ledger] == [
        (1, "001_init.sql"),
        (2, "002_analyses_title_ja.sql"),
        (3, "003_digests_trend_markdown.sql"),
        (4, "004_x_signals.sql"),
        (5, "005_item_notes.sql"),
        (6, "006_digest_notes.sql"),
        (7, "007_x_signals_item_id.sql"),
        (8, "008_digests_bookmark_item_ids.sql"),
        (9, "009_dig_queue.sql"),
        (10, "010_dig_results.sql"),
        (11, "011_dig_questions.sql"),
        (12, "012_dig_questions_unique_message.sql"),
        (13, "013_dig_questions_take_recorded.sql"),
        (14, "014_dig_questions_card_requests.sql"),
        (15, "015_dig_questions_redig.sql"),
        (16, "016_sources_moved_url.sql"),
        (17, "017_dig_results_review.sql"),
        (18, "018_llm_fallback_calls.sql"),
        (19, "019_notes_received_message.sql"),
        (20, "020_dig_questions_retry.sql"),
        (21, "021_analyses_extraction_failed.sql"),
        (22, "022_dig_queue_backlog_op.sql"),
        (23, "023_x_signal_runs_backfill.sql"),
        (24, "024_digest_messages_superseded.sql"),
        (25, "025_dig_questions_received_signal.sql"),
        (26, "026_dig_backlog_replies.sql"),
        (27, "027_dig_queue_source_digest.sql"),
        (28, "028_budget_cuts.sql"),
        (29, "029_dig_now.sql"),
        (30, "030_read_confirm_messages.sql"),
        (31, "031_dig_dismissals.sql"),
        (32, "032_dig_discussions.sql"),
        (33, "033_dig_dismissals_from_backlog.sql"),
        (34, "034_digests_trend_json.sql"),
        (35, "035_news_investigations.sql"),
        (36, "036_investigation_x_reads.sql"),
        (37, "037_investigation_buttons.sql"),
        (38, "038_analysis_reviews.sql"),
        (39, "039_focus_topics.sql"),
        (40, "040_digests_focus_json.sql"),
        (41, "041_digest_messages_focus_json.sql"),
        (42, "042_focus_matches.sql"),
        (43, "043_analyses_source_language.sql"),
        (44, "044_weekly_questions.sql"),
        (45, "045_weekly_answers_use.sql"),
        (46, "046_focus_x_slots.sql"),
        (47, "047_dig_backlog_old_items.sql"),
        (48, "048_weekly_focus_dismissal.sql"),
        (49, "049_dig_results_dig_date.sql"),
        (50, "050_dig_review_calls.sql"),
        (51, "051_failed_updates.sql"),
        (52, "052_budget_cuts_deadline.sql"),
        (53, "053_signal_callback_id.sql"),
        (54, "054_focus_dismiss_seq.sql"),
        (55, "055_investigation_generation.sql"),
        (56, "056_processed_callbacks.sql"),
        (57, "057_dig_results_translation.sql"),
        (58, "058_item_translations.sql"),
        (59, "059_weekly_evidence_x_titles.sql"),
        (60, "060_item_keeps.sql"),
        (61, "061_dig_results_kept_note.sql"),
        (62, "062_card_json.sql"),
        (63, "063_withdrawals.sql"),
        (64, "064_bilingual_language.sql"),
        (65, "065_collect_run_requested.sql"),
        (66, "066_x_signal_run_outcomes.sql"),
        (67, "067_reader_operations.sql"),
        (68, "068_reader_choices.sql"),
        (69, "069_item_translations_outside.sql"),
        (70, "070_news_investigations_telegram.sql"),
        (71, "071_dig_outside_requests.sql"),
        (72, "072_dig_questions_outside.sql"),
        (73, "073_reply_targets.sql"),
    ]
    manual = conn.execute("SELECT type, name, enabled FROM sources").fetchone()
    assert (manual["type"], manual["name"], manual["enabled"]) == ("manual", "manual", 1)


def test_apply_migrations_is_idempotent(conn: sqlite3.Connection, tmp_path: Path) -> None:
    assert apply_migrations(conn, tmp_path / "intel.db") == []
    assert conn.execute("SELECT count(*) FROM sources").fetchone()[0] == 1


def test_processed_callbacks_migration_preserves_existing_rows(tmp_path: Path) -> None:
    before = tmp_path / "before"
    before.mkdir()
    for path in MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name[:3]) <= 55:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path, before)
    conn.execute(
        "INSERT INTO signals (kind, value, signal_date) "
        "VALUES ('survey_patrol', 'yes', '2026-11-20')"
    )

    assert apply_migrations(conn, db_path) == [
        "056_processed_callbacks.sql",
        "057_dig_results_translation.sql",
        "058_item_translations.sql",
        "059_weekly_evidence_x_titles.sql",
        "060_item_keeps.sql",
        "061_dig_results_kept_note.sql",
        "062_card_json.sql",
        "063_withdrawals.sql",
        "064_bilingual_language.sql",
        "065_collect_run_requested.sql",
        "066_x_signal_run_outcomes.sql",
        "067_reader_operations.sql",
        "068_reader_choices.sql",
        "069_item_translations_outside.sql",
        "070_news_investigations_telegram.sql",
        "071_dig_outside_requests.sql",
        "072_dig_questions_outside.sql",
        "073_reply_targets.sql",
    ]
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 1
    assert conn.execute("PRAGMA table_list('processed_callbacks')").fetchone()["strict"] == 1
    conn.execute("INSERT INTO processed_callbacks (callback_id, kind) VALUES ('cb1', 'dig_read')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO processed_callbacks (callback_id, kind) VALUES ('cb1', 'dig_read')"
        )
    conn.close()


def test_signal_callback_migration_preserves_existing_rows(tmp_path: Path) -> None:
    before = tmp_path / "before"
    before.mkdir()
    for path in MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name[:3]) <= 52:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path, before)
    conn.execute(
        "INSERT INTO signals (kind, value, signal_date) "
        "VALUES ('survey_patrol', 'yes', '2026-11-20')"
    )

    assert apply_migrations(conn, db_path) == [
        "053_signal_callback_id.sql",
        "054_focus_dismiss_seq.sql",
        "055_investigation_generation.sql",
        "056_processed_callbacks.sql",
        "057_dig_results_translation.sql",
        "058_item_translations.sql",
        "059_weekly_evidence_x_titles.sql",
        "060_item_keeps.sql",
        "061_dig_results_kept_note.sql",
        "062_card_json.sql",
        "063_withdrawals.sql",
        "064_bilingual_language.sql",
        "065_collect_run_requested.sql",
        "066_x_signal_run_outcomes.sql",
        "067_reader_operations.sql",
        "068_reader_choices.sql",
        "069_item_translations_outside.sql",
        "070_news_investigations_telegram.sql",
        "071_dig_outside_requests.sql",
        "072_dig_questions_outside.sql",
        "073_reply_targets.sql",
    ]
    rows = conn.execute("SELECT kind, value, signal_date, callback_id FROM signals").fetchall()
    assert [tuple(row) for row in rows] == [("survey_patrol", "yes", "2026-11-20", None)]
    conn.execute(
        "INSERT INTO signals (kind, value, signal_date, callback_id) "
        "VALUES ('survey_patrol', 'no', '2026-11-20', 'cb1')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO signals (kind, value, signal_date, callback_id) "
            "VALUES ('survey_patrol', 'yes', '2026-11-20', 'cb1')"
        )
    conn.execute(
        "INSERT INTO signals (kind, value, signal_date) "
        "VALUES ('survey_patrol', 'no', '2026-11-20')"
    )
    assert conn.execute("SELECT count(*) FROM signals WHERE callback_id IS NULL").fetchone()[0] == 2
    conn.close()


def test_budget_cut_deadline_migration_keeps_rows_and_index(tmp_path: Path) -> None:
    before = tmp_path / "before"
    before.mkdir()
    for path in MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name[:3]) <= 51:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path, before)
    conn.execute(
        "INSERT INTO budget_cuts (id, created_at, run_id, kind, deferred) "
        "VALUES (7, '2026-10-01T00:00:00Z', 'run-1', 'collect_time', 3)"
    )

    assert apply_migrations(conn, db_path) == [
        "052_budget_cuts_deadline.sql",
        "053_signal_callback_id.sql",
        "054_focus_dismiss_seq.sql",
        "055_investigation_generation.sql",
        "056_processed_callbacks.sql",
        "057_dig_results_translation.sql",
        "058_item_translations.sql",
        "059_weekly_evidence_x_titles.sql",
        "060_item_keeps.sql",
        "061_dig_results_kept_note.sql",
        "062_card_json.sql",
        "063_withdrawals.sql",
        "064_bilingual_language.sql",
        "065_collect_run_requested.sql",
        "066_x_signal_run_outcomes.sql",
        "067_reader_operations.sql",
        "068_reader_choices.sql",
        "069_item_translations_outside.sql",
        "070_news_investigations_telegram.sql",
        "071_dig_outside_requests.sql",
        "072_dig_questions_outside.sql",
        "073_reply_targets.sql",
    ]
    assert [
        tuple(row)
        for row in conn.execute("SELECT id, created_at, run_id, kind, deferred FROM budget_cuts")
    ] == [(7, "2026-10-01T00:00:00Z", "run-1", "collect_time", 3)]
    conn.execute("INSERT INTO budget_cuts (kind, deferred) VALUES ('analyze_deadline', 2)")
    assert conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'ix_budget_cuts_created'"
    ).fetchone()
    conn.close()


def test_investigation_generation_migration_preserves_children(tmp_path: Path) -> None:
    before = tmp_path / "before"
    before.mkdir()
    for path in MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name[:3]) <= 54:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path, before)
    digest_id = conn.execute(
        "INSERT INTO digests (digest_date, markdown, item_ids, item_count) "
        "VALUES ('2026-11-14', '# md', '[]', 0)"
    ).lastrowid
    conn.execute(
        "INSERT INTO digest_messages (digest_id, message_id, news_json) "
        'VALUES (?, 54, \'{"events":[{"label":"A","summary":"a","source_ids":[1]}]}\')',
        (digest_id,),
    )
    for investigation_id, index, label in [(7, 1, "A"), (8, 2, "B")]:
        conn.execute(
            "INSERT INTO news_investigations "
            "(id, digest_id, event_index, label, summary, item_ids, request_callback_id) "
            "VALUES (?, ?, ?, ?, ?, '[1]', ?)",
            (investigation_id, digest_id, index, label, label.lower(), f"cb{index}"),
        )
        conn.execute(
            "INSERT INTO investigation_x_reads "
            "(investigation_id, searched_at, query, status, api_reads, estimated_cost_usd) "
            "VALUES (?, '2026-11-14T00:00:00Z', 'q', 'ok', 1, 0.004)",
            (investigation_id,),
        )

    assert apply_migrations(conn, db_path) == [
        "055_investigation_generation.sql",
        "056_processed_callbacks.sql",
        "057_dig_results_translation.sql",
        "058_item_translations.sql",
        "059_weekly_evidence_x_titles.sql",
        "060_item_keeps.sql",
        "061_dig_results_kept_note.sql",
        "062_card_json.sql",
        "063_withdrawals.sql",
        "064_bilingual_language.sql",
        "065_collect_run_requested.sql",
        "066_x_signal_run_outcomes.sql",
        "067_reader_operations.sql",
        "068_reader_choices.sql",
        "069_item_translations_outside.sql",
        "070_news_investigations_telegram.sql",
        "071_dig_outside_requests.sql",
        "072_dig_questions_outside.sql",
        "073_reply_targets.sql",
    ]
    rows = conn.execute(
        "SELECT id, generation_key, event_index, request_callback_id "
        "FROM news_investigations ORDER BY id"
    ).fetchall()
    assert [tuple(row) for row in rows] == [(7, "header:1", 1, "cb1"), (8, None, 2, "cb2")]
    assert [
        row[0]
        for row in conn.execute(
            "SELECT investigation_id FROM investigation_x_reads ORDER BY investigation_id"
        )
    ] == [7, 8]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'ix_news_investigations_status'"
    ).fetchone()
    conn.close()


def test_card_json_migration_leaves_existing_rows_null(tmp_path: Path) -> None:
    before = tmp_path / "before"
    before.mkdir()
    for path in MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name[:3]) <= 61:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path, migrations_dir=before)
    conn.execute(
        "INSERT INTO items (id, source_id, url, canonical_url, title, content_hash)"
        " VALUES (1, 1, 'https://a.example/1', 'https://a.example/1', '題', 'sha256:1')"
    )
    # 版が違うプロセスは、migration の後も列の名前を挙げずに書く
    add_dig = "INSERT INTO dig_results (item_id, note_name, card_text) VALUES (1, ?, 'カード')"
    add_investigation = (
        "INSERT INTO news_investigations"
        " (digest_id, generation_key, event_index, label, summary, item_ids)"
        " VALUES (1, 'k', ?, '出来事', '要約', '[1]')"
    )
    conn.execute(
        "INSERT INTO digests (id, digest_date, markdown, item_ids, item_count)"
        " VALUES (1, '2026-12-25', '# md', '[1]', 1)"
    )
    conn.execute(add_dig, ("前",))
    conn.execute(add_investigation, (1,))

    assert apply_migrations(conn, db_path) == [
        "062_card_json.sql",
        "063_withdrawals.sql",
        "064_bilingual_language.sql",
        "065_collect_run_requested.sql",
        "066_x_signal_run_outcomes.sql",
        "067_reader_operations.sql",
        "068_reader_choices.sql",
        "069_item_translations_outside.sql",
        "070_news_investigations_telegram.sql",
        "071_dig_outside_requests.sql",
        "072_dig_questions_outside.sql",
        "073_reply_targets.sql",
    ]
    conn.execute(add_dig, ("後",))
    conn.execute(add_investigation, (2,))

    for table in ("dig_results", "news_investigations"):
        assert [row[0] for row in conn.execute(f"SELECT card_json FROM {table}")] == [None, None]
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute(f"UPDATE {table} SET card_json = '壊れた JSON'")
    conn.close()


@pytest.mark.parametrize("row", [("article", 1), ("item", "abc"), ("item", None)])
def test_withdrawal_rejects_a_mistyped_row(conn, row) -> None:
    # 人が手で入れるので、書き間違いを表が止める
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES (?, ?)", row)


def test_dig_date_migration_backfills_existing_jst_date(tmp_path: Path) -> None:
    before = tmp_path / "before"
    before.mkdir()
    for path in MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name[:3]) <= 48:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path, before)
    conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (1, 'https://example.test/1', 'https://example.test/1', 'hash1')"
    )
    conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (1, 'https://example.test/2', 'https://example.test/2', 'hash2')"
    )
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, created_at) "
        "VALUES (1, 'n1', 'card', '2026-07-22T14:59:59Z'), "
        "(2, 'n2', 'card', '2026-07-22T15:00:00Z')"
    )

    apply_migrations(conn, db_path)

    assert [row[0] for row in conn.execute("SELECT dig_date FROM dig_results ORDER BY id")] == [
        "2026-07-22",
        "2026-07-23",
    ]
    conn.close()


def test_dig_review_calls_migration_preserves_monthly_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from app.deepdive import _review_cost_this_month

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 15, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr("app.deepdive.datetime", FixedDatetime)

    before = tmp_path / "before"
    before.mkdir()
    for path in MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name[:3]) <= 49:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path, before)
    month = "2026-07"
    conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (1, 'https://example.test/1', 'https://example.test/1', 'hash1')"
    )
    conn.execute(
        "INSERT INTO dig_results (item_id, run_id, note_name, card_text, review_status, "
        "review_cost_usd, created_at) VALUES "
        "(1, 'run-1', 'n1', 'card', 'clean', 0.25, ?), "
        "(1, 'run-2', 'n2', 'card', 'failed', 0.5, '2000-01-15T00:00:00Z'), "
        "(1, 'run-3', 'n3', 'card', 'skipped', 0, ?)",
        (f"{month}-01T00:00:00Z", f"{month}-02T00:00:00Z"),
    )
    old_monthly_cost = conn.execute(
        "SELECT sum(review_cost_usd) FROM dig_results WHERE created_at LIKE ? || '%'",
        (month,),
    ).fetchone()[0]

    apply_migrations(conn, db_path)

    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT run_id, item_id, model, ok, cost_usd, created_at "
            "FROM dig_review_calls ORDER BY id"
        )
    ] == [
        ("run-1", 1, "legacy", 1, 0.25, f"{month}-01T00:00:00Z"),
        ("run-2", 1, "legacy", 0, 0.5, "2000-01-15T00:00:00Z"),
    ]
    assert _review_cost_this_month(conn) == old_monthly_cost
    conn.close()


def test_weekly_focus_dismissal_migration_keeps_existing_answers(tmp_path: Path) -> None:
    before = tmp_path / "before"
    before.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name[:3]) <= 47:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path, before)
    question_id = conn.execute(
        "INSERT INTO weekly_questions (week_date, position, kind, question, prompt_version) "
        "VALUES ('2026-10-25', 1, 'focus', '重点のまま?', 'weekly-v002')"
    ).lastrowid
    conn.execute("INSERT INTO weekly_answers (question_id, value) VALUES (?, 'no')", (question_id,))
    conn.commit()

    apply_migrations(conn, db_path)

    answer = conn.execute(
        "SELECT value, focus_dismissed_at FROM weekly_answers WHERE question_id = ?",
        (question_id,),
    ).fetchone()
    assert (answer["value"], answer["focus_dismissed_at"]) == ("no", None)
    conn.close()


def test_backup_created_before_apply(tmp_path: Path) -> None:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    assert (tmp_path / "intel.db.bak").exists()


def test_backup_is_consistent_snapshot_of_pre_apply_state(tmp_path: Path) -> None:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (1, 'https://a', 'https://a', 'sha256:x')"
    )
    other = tmp_path / "migrations"
    other.mkdir()
    applied = _copy_real_migrations(other)
    (other / f"{applied + 1:03d}_extra.sql").write_text(
        "CREATE TABLE extra (id INTEGER PRIMARY KEY) STRICT;"
    )
    apply_migrations(conn, db_path, other)

    bak = sqlite3.connect(tmp_path / "intel.db.bak")
    assert bak.execute("SELECT count(*) FROM items").fetchone()[0] == 1  # WAL 内容を含む
    tables = {row[0] for row in bak.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "extra" not in tables  # 適用「前」のスナップショット
    bak.close()


def test_failed_migration_restores_backup_and_can_apply_again(tmp_path: Path) -> None:
    db_path = tmp_path / "intel.db"
    bak_path = tmp_path / "intel.db.bak"
    marker_path = tmp_path / "intel.db.migrate.incomplete"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (1, 'https://restore.test/item', 'https://restore.test/item', 'restore-hash')"
    )
    conn.commit()
    other = tmp_path / "migrations"
    other.mkdir()
    applied = _copy_real_migrations(other)
    first = other / f"{applied + 1:03d}_first.sql"
    second = other / f"{applied + 2:03d}_second.sql"
    first.write_text("CREATE TABLE first_extra (id INTEGER PRIMARY KEY) STRICT;")
    second.write_text("INVALID SQL;")

    with pytest.raises(MigrationError, match=second.name):
        apply_migrations(conn, db_path, other)
    assert "first_extra" in _table_names(db_path)
    assert marker_path.exists()
    conn.close()

    old_files = tmp_path / "pre-restore"
    old_files.mkdir()
    for suffix in ("", "-wal", "-shm"):
        path = db_path.with_name(db_path.name + suffix)
        if path.exists():
            shutil.move(path, old_files / path.name)
    shutil.copy2(bak_path, db_path)
    marker_path.unlink()

    restored = connect(db_path)
    assert restored.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert "first_extra" not in _table_names(db_path)
    assert (
        restored.execute(
            "SELECT count(*) FROM items WHERE canonical_url = 'https://restore.test/item'"
        ).fetchone()[0]
        == 1
    )
    second.write_text("CREATE TABLE second_extra (id INTEGER PRIMARY KEY) STRICT;")
    assert apply_migrations(restored, db_path, other) == [first.name, second.name]
    assert "second_extra" in _table_names(db_path)
    assert (
        restored.execute(
            "SELECT count(*) FROM items WHERE canonical_url = 'https://restore.test/item'"
        ).fetchone()[0]
        == 1
    )
    restored.close()


def test_failed_batch_keeps_original_backup_across_retry(tmp_path: Path) -> None:
    db_path = tmp_path / "intel.db"
    bak_path = tmp_path / "intel.db.bak"
    retry_path = tmp_path / "intel.db.bak.retry"
    marker_path = tmp_path / "intel.db.migrate.incomplete"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    other = tmp_path / "migrations"
    other.mkdir()
    applied = _copy_real_migrations(other)
    first = other / f"{applied + 1:03d}_first.sql"
    second = other / f"{applied + 2:03d}_second.sql"
    third = other / f"{applied + 3:03d}_third.sql"
    first.write_text("CREATE TABLE first_extra (id INTEGER PRIMARY KEY) STRICT;")
    second.write_text("INVALID SQL;")
    third.write_text("CREATE TABLE third_extra (id INTEGER PRIMARY KEY) STRICT;")

    with pytest.raises(MigrationError, match=second.name):
        apply_migrations(conn, db_path, other)
    marker_after_failure = marker_path.exists()
    retry_after_failure = retry_path.exists()
    assert "first_extra" in _table_names(db_path)
    assert "second_extra" not in _table_names(db_path)
    assert "third_extra" not in _table_names(db_path)
    assert "first_extra" not in _table_names(bak_path)

    second.write_text("CREATE TABLE second_extra (id INTEGER PRIMARY KEY) STRICT;")
    assert apply_migrations(conn, db_path, other) == [second.name, third.name]
    assert "first_extra" not in _table_names(bak_path)
    assert marker_after_failure
    assert not retry_after_failure
    assert "first_extra" in _table_names(retry_path)
    assert "second_extra" not in _table_names(retry_path)
    assert not marker_path.exists()

    fourth = other / f"{applied + 4:03d}_fourth.sql"
    fourth.write_text("CREATE TABLE fourth_extra (id INTEGER PRIMARY KEY) STRICT;")
    assert apply_migrations(conn, db_path, other) == [fourth.name]
    assert "first_extra" in _table_names(bak_path)
    assert "third_extra" in _table_names(bak_path)
    assert "fourth_extra" not in _table_names(bak_path)
    assert not marker_path.exists()

    fifth = other / f"{applied + 5:03d}_fifth.sql"
    fifth.write_text("INVALID SQL;")
    with pytest.raises(MigrationError, match=fifth.name):
        apply_migrations(conn, db_path, other)
    assert not retry_path.exists()
    assert "fourth_extra" in _table_names(bak_path)
    assert marker_path.exists()
    conn.close()


def test_successful_batch_leaves_no_marker_or_retry_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    assert (tmp_path / "intel.db.bak").exists()
    assert not (tmp_path / "intel.db.migrate.incomplete").exists()
    assert not (tmp_path / "intel.db.bak.retry").exists()
    conn.close()


def test_no_pending_clears_incomplete_marker(tmp_path: Path) -> None:
    db_path = tmp_path / "intel.db"
    marker_path = tmp_path / "intel.db.migrate.incomplete"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    marker_path.touch()
    assert apply_migrations(conn, db_path) == []
    assert not marker_path.exists()
    conn.close()


def test_strict_rejects_wrong_type(conn: sqlite3.Connection) -> None:
    # STRICT の型強制(数値変換できない TEXT は INTEGER 列に入らない)
    with pytest.raises(sqlite3.IntegrityError, match="cannot store TEXT"):
        conn.execute(
            "INSERT INTO items (source_id, url, canonical_url, content_hash) "
            "VALUES ('abc', 'https://a', 'https://a', 'sha256:x')"
        )


def test_unique_canonical_url_absorbs_duplicates(conn: sqlite3.Connection) -> None:
    insert = (
        "INSERT OR IGNORE INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (1, 'https://a', 'https://a', 'sha256:x')"
    )
    assert conn.execute(insert).rowcount == 1
    assert conn.execute(insert).rowcount == 0  # 冪等性契約(設計 02 §1)


def test_signals_reaction_requires_item_id(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO signals (kind, item_id, value, signal_date) "
            "VALUES ('reaction', NULL, 'useful', '2026-07-06')"
        )


def test_digest_messages_header_is_unique_per_digest(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO digests (digest_date, markdown, item_ids, item_count) "
        "VALUES ('2026-07-06', '# d', '[]', 0)"
    )
    conn.execute(
        "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (1, NULL, 10)"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO digest_messages (digest_id, item_id, message_id) VALUES (1, NULL, 11)"
        )


def test_digest_messages_unique_within_current_generation(conn: sqlite3.Connection) -> None:
    # GH#190: --force の置換で印(superseded_at)を付けた前の世代の行を残したまま、今の世代の
    # ヘッダと記事を記帳できる。今の世代の中の重複は従来どおり入らない
    conn.execute(
        "INSERT INTO digests (digest_date, markdown, item_ids, item_count) "
        "VALUES ('2026-07-06', '# d', '[]', 0)"
    )
    conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (1, 'https://a', 'https://a', 'sha256:x')"
    )
    insert = (
        "INSERT INTO digest_messages (digest_id, item_id, message_id, superseded_at) "
        "VALUES (1, ?, ?, ?)"
    )
    conn.execute(insert, (None, 10, "2026-07-06T00:00:00Z"))
    conn.execute(insert, (1, 11, "2026-07-06T00:00:00Z"))
    conn.execute(insert, (None, 20, None))
    conn.execute(insert, (1, 21, None))
    for item_id in (None, 1):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, (item_id, 22, None))


def test_documents_cascade_on_item_delete(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (1, 'https://a', 'https://a', 'sha256:x')"
    )
    conn.execute(
        "INSERT INTO documents (item_id, extraction_status, expires_at) "
        "VALUES (1, 'ok', '2026-08-01T00:00:00Z')"
    )
    conn.execute("DELETE FROM items WHERE id = 1")
    assert conn.execute("SELECT count(*) FROM documents").fetchone()[0] == 0


def test_discover_rejects_gap(tmp_path: Path) -> None:
    (tmp_path / "001_a.sql").write_text("SELECT 1;")
    (tmp_path / "003_b.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match="連番"):
        discover_migrations(tmp_path)


def test_discover_rejects_bad_name(tmp_path: Path) -> None:
    (tmp_path / "1_a.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match="NNN_name"):
        discover_migrations(tmp_path)


def test_renamed_applied_file_fails(tmp_path: Path) -> None:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    other = tmp_path / "migrations"
    other.mkdir()
    (other / "001_renamed.sql").write_text((MIGRATIONS_DIR / "001_init.sql").read_text())
    with pytest.raises(MigrationError, match="編集・改名は禁止"):
        apply_migrations(conn, db_path, other)


def test_failed_migration_rolls_back(tmp_path: Path) -> None:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    other = tmp_path / "migrations"
    other.mkdir()
    applied = _copy_real_migrations(other)
    bad_name = f"{applied + 1:03d}_bad.sql"
    (other / bad_name).write_text(
        "CREATE TABLE will_rollback (id INTEGER PRIMARY KEY) STRICT;\nINVALID SQL;"
    )
    with pytest.raises(MigrationError, match=bad_name):
        apply_migrations(conn, db_path, other)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "will_rollback" not in tables
    assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == applied


def test_concurrent_apply_runs_each_migration_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # GH#200: 2 つの起動が重なっても、同じ migration を 2 回流さずに両方が成功する。
    # 先の方を「未適用を確定した後・適用の前」(.bak の取得)で止め、その間に後の方を走らせる。
    # GH#344: 先の方を止めたまま、後の方が自分の fd の flock で実際に阻まれたことを確かめてから
    # 先の方を進める(後の方がロックを取らずに .bak へ進む回帰も、同じ合図で拾って落とす)。
    # 正否は時間に頼らない(上限は止まったときに suite を止めないためだけのもの)
    from app import db

    db_path = tmp_path / "intel.db"
    lock_path = db_path.with_name(db_path.name + ".migrate.lock")
    connect(db_path).close()
    first_paused = threading.Event()
    second_progressed = threading.Event()  # 後の方が flock で阻まれた、または .bak まで進んだ
    resume_first = threading.Event()
    backups: list[str] = []
    second_events: list[str] = []
    results: dict[str, object] = {}
    real_backup, real_flock = db._backup, fcntl.flock

    def paused_backup(conn: sqlite3.Connection, path: Path) -> None:
        name = threading.current_thread().name
        backups.append(name)
        if name == "first":
            first_paused.set()
            assert resume_first.wait(_HANG_GUARD_SECONDS)
        else:
            second_events.append("backup")  # ロックを素通りした(先の方はまだ .bak の前)
            second_progressed.set()
        real_backup(conn, path)

    def observed_flock(fd: int, operation: int) -> None:
        if threading.current_thread().name != "second" or operation != fcntl.LOCK_EX:
            real_flock(fd, operation)
            return
        # 後の方が使う fd そのもので、先に非ブロッキングで試す。阻まれたら、ここからの
        # ブロッキングの取得は先の方の解放まで返らない(先の方は合図の後まで止まっている)
        try:
            real_flock(fd, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            second_events.append("blocked")
            second_progressed.set()
            real_flock(fd, operation)
        else:
            second_events.append("acquired")  # 先の方がロックを持っていない
            second_progressed.set()

    monkeypatch.setattr(db, "_backup", paused_backup)
    monkeypatch.setattr(fcntl, "flock", observed_flock)

    def run() -> None:
        name = threading.current_thread().name
        conn = connect(db_path)
        try:
            results[name] = apply_migrations(conn, db_path)
        except Exception as e:  # スレッドの例外を本体の assert で見せる
            results[name] = e
        finally:
            conn.close()

    first = threading.Thread(target=run, name="first", daemon=True)
    second = threading.Thread(target=run, name="second", daemon=True)
    try:
        first.start()
        assert first_paused.wait(_HANG_GUARD_SECONDS)
        # 先の方が止まっている間、別の fd からはロックを取れない(実際に排他している)
        assert _flock_is_held(lock_path, real_flock)
        second.start()
        assert second_progressed.wait(_HANG_GUARD_SECONDS)
        assert second_events == ["blocked"]  # 先の方を進める前に、後の方は flock で待っている
    finally:
        # 途中の assert で抜けても先の方を止めたままにせず、起動したスレッドの終わりを待つ
        resume_first.set()
        for thread in (first, second):
            if thread.ident is not None:  # 起動前のスレッドは join できない
                thread.join(_HANG_GUARD_SECONDS)
    assert not first.is_alive() and not second.is_alive()

    all_files = [m.filename for m in discover_migrations(MIGRATIONS_DIR)]
    assert results == {"first": all_files, "second": []}  # 後の方は台帳を読み直して何もしない
    assert backups == ["first"]  # .bak は先の方の適用前の 1 回だけ(後の方が上書きしない)
    assert second_events == ["blocked"]
    assert not _flock_is_held(lock_path, real_flock)  # 両方が終わればロックは残らない
    conn = connect(db_path)
    ledger = conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
    versions = [row[0] for row in ledger]
    assert versions == list(range(1, len(all_files) + 1))
    conn.close()


def _flock_is_held(lock_path: Path, flock: Callable[[int, int], None]) -> bool:
    """独立した fd で非ブロッキングの排他ロックを試し、他が持っているかを返す(取れたらすぐ放す)。"""
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)  # close で flock は解放される
    return False


def _copy_real_migrations(other: Path) -> int:
    """実マイグレーション一式を複製し、適用済み件数(= 既存の最大版番号)を返す。"""
    files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    for f in files:
        (other / f.name).write_text(f.read_text())
    return len(files)


def _table_names(db_path: Path) -> set[str]:
    with sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_card_requests_migration_keeps_questions_and_enforces_rules(tmp_path: Path) -> None:
    # GH#141(migration 014): 表を作り直しても既存の質問は残り、ボタンの依頼の決まりが効く
    before = tmp_path / "before"
    before.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name[:3]) <= 13:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db = tmp_path / "intel.db"
    conn = connect(db)
    apply_migrations(conn, db, before)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    conn.execute(
        "INSERT INTO items (id, source_id, url, canonical_url, content_hash) "
        "VALUES (1, 2, 'https://a/1', 'https://a/1', 'sha256:x')"
    )
    conn.execute(
        "INSERT INTO dig_results (id, item_id, note_name, card_text, message_id) "
        "VALUES (1, 1, 'n', 'カード', 700)"
    )
    conn.execute(
        "INSERT INTO dig_questions (dig_result_id, question, question_message_id, status, kind, "
        "answer, answer_message_id, take_recorded_at) "
        "VALUES (1, '質問', 81, 'answered', 'take', '返事', 82, '2026-10-19T00:00:00Z')"
    )

    apply_migrations(conn, db)

    row = conn.execute("SELECT * FROM dig_questions").fetchone()
    assert (row["question"], row["question_message_id"], row["request"], row["kind"]) == (
        "質問",
        81,
        None,
        "take",
    )
    assert row["take_recorded_at"] == "2026-10-19T00:00:00Z"
    conn.execute(
        "INSERT INTO dig_questions (dig_result_id, question, request) VALUES (1, '要約', 'summary')"
    )
    with pytest.raises(sqlite3.IntegrityError):  # 同じカードの同じボタンは 1 行だけ
        conn.execute(
            "INSERT INTO dig_questions (dig_result_id, question, request) "
            "VALUES (1, '要約', 'summary')"
        )
    with pytest.raises(sqlite3.IntegrityError):  # 本人のリプライでもボタンでもない行は作れない
        conn.execute("INSERT INTO dig_questions (dig_result_id, question) VALUES (1, '?')")
    with pytest.raises(sqlite3.IntegrityError):  # 再配達の二重受付は従来どおり防ぐ
        conn.execute(
            "INSERT INTO dig_questions (dig_result_id, question, question_message_id) "
            "VALUES (1, '質問', 81)"
        )
    conn.close()


def test_x_signal_runs_backfill_migration_defaults_existing_runs_to_daily(tmp_path: Path) -> None:
    # GH#178(migration 023): 既存の取込の行は通常の取込(backfill = 0)になり、0 / 1 以外は入らない
    before = tmp_path / "before"
    before.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name[:3]) <= 22:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db = tmp_path / "intel.db"
    conn = connect(db)
    apply_migrations(conn, db, before)
    conn.execute("INSERT INTO x_signal_runs (status, api_reads) VALUES ('ok', 7)")

    apply_migrations(conn, db)

    assert conn.execute("SELECT backfill FROM x_signal_runs").fetchone()["backfill"] == 0
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE x_signal_runs SET backfill = 2")
    conn.close()


def test_received_signal_migration_marks_signals_before_existing_questions(
    tmp_path: Path,
) -> None:
    # GH#336(migration 025): 既存の質問の印は、受付の時刻より前に記帳された signals の id の最大。
    # 同じ秒の signals は受付の後とみなす(本人の追い掛けの回答を古い take で上書きしない)
    before = tmp_path / "before"
    before.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name[:3]) <= 24:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db = tmp_path / "intel.db"
    conn = connect(db)
    apply_migrations(conn, db, before)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    conn.execute(
        "INSERT INTO items (id, source_id, url, canonical_url, content_hash) "
        "VALUES (1, 2, 'https://a/1', 'https://a/1', 'sha256:x')"
    )
    conn.execute(
        "INSERT INTO dig_results (id, item_id, note_name, card_text, message_id) "
        "VALUES (1, 1, 'n', 'カード', 700)"
    )
    for signal_id, created_at in [
        (5, "2026-10-18T12:59:59Z"),
        (6, "2026-10-18T13:00:00Z"),
        (7, "2026-10-18T13:01:00Z"),
    ]:
        conn.execute(
            "INSERT INTO signals (id, kind, item_id, value, signal_date, created_at) "
            "VALUES (?, 'followup_dig', 1, 'no', '2026-10-15', ?)",
            (signal_id, created_at),
        )
    for message_id, created_at in [(81, "2026-10-18T13:00:00Z"), (82, "2026-10-18T12:00:00Z")]:
        conn.execute(
            "INSERT INTO dig_questions (dig_result_id, question, question_message_id, created_at) "
            "VALUES (1, '質問', ?, ?)",
            (message_id, created_at),
        )

    apply_migrations(conn, db)

    marks = conn.execute(
        "SELECT received_signal_id FROM dig_questions ORDER BY question_message_id"
    ).fetchall()
    assert [row[0] for row in marks] == [5, 0]
    conn.close()


def test_redig_migration_defaults_existing_questions_to_zero(tmp_path: Path) -> None:
    # GH#137(migration 015): 既存の質問は「調べ直しの依頼でない」になり、0 / 1 以外は入らない
    before = tmp_path / "before"
    before.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name[:3]) <= 14:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db = tmp_path / "intel.db"
    conn = connect(db)
    apply_migrations(conn, db, before)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    conn.execute(
        "INSERT INTO items (id, source_id, url, canonical_url, content_hash) "
        "VALUES (1, 2, 'https://a/1', 'https://a/1', 'sha256:x')"
    )
    conn.execute(
        "INSERT INTO dig_results (id, item_id, note_name, card_text, message_id) "
        "VALUES (1, 1, 'n', 'カード', 700)"
    )
    conn.execute(
        "INSERT INTO dig_questions (dig_result_id, question, question_message_id) "
        "VALUES (1, '質問', 81)"
    )

    apply_migrations(conn, db)

    assert conn.execute("SELECT redig FROM dig_questions").fetchone()["redig"] == 0
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE dig_questions SET redig = 2")
    conn.close()


def test_dig_queue_digest_source_migration_keeps_rows_and_rules(tmp_path: Path) -> None:
    # GH#349(migration 027): 表を作り直しても既存の行・索引・外部キーは残り、source に digest が入る
    before = tmp_path / "before"
    before.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name[:3]) <= 26:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db = tmp_path / "intel.db"
    conn = connect(db)
    apply_migrations(conn, db, before)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    for item_id in (1, 2, 3, 4):
        conn.execute(
            "INSERT INTO items (id, source_id, url, canonical_url, content_hash) "
            "VALUES (?, 2, ?, ?, 'sha256:x')",
            (item_id, f"https://a/{item_id}", f"https://a/{item_id}"),
        )
    columns = (
        "id, item_id, status, source, angle, requested_at, enqueued_at, updated_at,"
        " backlog_op_question_id"
    )
    rows = [
        (
            10,
            1,
            "queued",
            "bookmark",
            None,
            None,
            "2026-10-01T00:00:00Z",
            "2026-10-01T00:00:00Z",
            None,
        ),
        (
            11,
            2,
            "queued",
            "request",
            "観点",
            "2026-10-02T00:00:00Z",
            "2026-10-02T00:00:00Z",
            "2026-10-02T00:00:01Z",
            5,
        ),
        (
            12,
            3,
            "passed",
            "request",
            "前の観点",
            None,
            "2026-10-03T00:00:00Z",
            "2026-10-03T00:00:00Z",
            0,
        ),
    ]
    conn.executemany(f"INSERT INTO dig_queue ({columns}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    with pytest.raises(sqlite3.IntegrityError):  # 026 までは digest を受けない(前提)
        conn.execute("INSERT INTO dig_queue (item_id, status, source) VALUES (4, 'done', 'digest')")

    # 027 の後の migration(028 以降)もまとめて当たる。027 が含まれることだけを確かめる
    assert "027_dig_queue_source_digest.sql" in apply_migrations(conn, db)

    kept = conn.execute(f"SELECT {columns} FROM dig_queue ORDER BY id").fetchall()
    assert [tuple(row) for row in kept] == rows
    indexes = {row["name"]: row["unique"] for row in conn.execute("PRAGMA index_list(dig_queue)")}
    assert indexes.get("ix_dig_queue_status") == 0
    assert any(
        unique and [c["name"] for c in conn.execute(f"PRAGMA index_info('{name}')")] == ["item_id"]
        for name, unique in indexes.items()
    )  # item_id の UNIQUE
    (fk,) = conn.execute("PRAGMA foreign_key_list(dig_queue)").fetchall()
    assert (fk["table"], fk["from"], fk["to"], fk["on_delete"]) == (
        "items",
        "item_id",
        "id",
        "CASCADE",
    )
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert (
        "STRICT"
        in conn.execute("SELECT sql FROM sqlite_schema WHERE name = 'dig_queue'").fetchone()["sql"]
    )

    conn.execute("INSERT INTO dig_queue (item_id, source) VALUES (4, 'digest')")
    added = conn.execute("SELECT * FROM dig_queue WHERE item_id = 4").fetchone()
    assert added["status"] == "queued" and added["enqueued_at"] and added["updated_at"]  # 既定値
    with pytest.raises(sqlite3.IntegrityError):  # 経路の値は 3 つだけ
        conn.execute("UPDATE dig_queue SET source = 'other' WHERE item_id = 4")
    with pytest.raises(sqlite3.IntegrityError):  # 1 item 1 行のまま
        conn.execute("INSERT INTO dig_queue (item_id, source) VALUES (4, 'bookmark')")
    with pytest.raises(sqlite3.IntegrityError):  # items に無い item は積めない
        conn.execute("INSERT INTO dig_queue (item_id, source) VALUES (99, 'digest')")
    conn.execute("DELETE FROM items WHERE id = 4")  # items の削除で行も消える
    assert conn.execute("SELECT count(*) AS n FROM dig_queue").fetchone()["n"] == 3
    conn.close()


def test_dig_dismissals_from_backlog_migration_keeps_rows_and_allows_no_card(
    tmp_path: Path,
) -> None:
    # GH#409(migration 033): 表を作り直しても既存の行・外部キーは残り、カードの列を空にできる
    before = tmp_path / "before"
    before.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name[:3]) <= 32:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db = tmp_path / "intel.db"
    conn = connect(db)
    apply_migrations(conn, db, before)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    for item_id in (1, 2, 3):
        conn.execute(
            "INSERT INTO items (id, source_id, url, canonical_url, content_hash) "
            "VALUES (?, 2, ?, ?, 'sha256:x')",
            (item_id, f"https://a/{item_id}", f"https://a/{item_id}"),
        )
    conn.execute(
        "INSERT INTO dig_results (id, item_id, note_name, card_text, message_id) "
        "VALUES (7, 1, 'note', 'カード', 700)"
    )
    conn.execute(
        "INSERT INTO dig_dismissals (item_id, dig_result_id, dismissed_at) "
        "VALUES (1, 7, '2026-11-11T00:00:00Z')"
    )
    with pytest.raises(sqlite3.IntegrityError):  # 032 まではカードが要る(前提)
        conn.execute("INSERT INTO dig_dismissals (item_id, dig_result_id) VALUES (2, NULL)")

    assert "033_dig_dismissals_from_backlog.sql" in apply_migrations(conn, db)

    kept = conn.execute("SELECT item_id, dig_result_id, dismissed_at FROM dig_dismissals")
    assert [tuple(row) for row in kept] == [(1, 7, "2026-11-11T00:00:00Z")]
    fks = {
        (fk["table"], fk["from"], fk["to"])
        for fk in conn.execute("PRAGMA foreign_key_list(dig_dismissals)")
    }
    assert fks == {("items", "item_id", "id"), ("dig_results", "dig_result_id", "id")}
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert (
        "STRICT"
        in conn.execute("SELECT sql FROM sqlite_schema WHERE name = 'dig_dismissals'").fetchone()[
            "sql"
        ]
    )

    conn.execute("INSERT INTO dig_dismissals (item_id) VALUES (2)")  # 一覧の行から(カードなし)
    added = conn.execute("SELECT * FROM dig_dismissals WHERE item_id = 2").fetchone()
    assert added["dig_result_id"] is None and added["dismissed_at"]  # 既定値
    with pytest.raises(sqlite3.IntegrityError):  # 1 item 1 行のまま
        conn.execute("INSERT INTO dig_dismissals (item_id) VALUES (2)")
    with pytest.raises(sqlite3.IntegrityError):  # items に無い item は書けない
        conn.execute("INSERT INTO dig_dismissals (item_id) VALUES (99)")
    with pytest.raises(sqlite3.IntegrityError):  # 無いカードは指せない
        conn.execute("INSERT INTO dig_dismissals (item_id, dig_result_id) VALUES (3, 99)")
    conn.close()


def test_digests_trend_json_migration_keeps_rows_and_checks_json(tmp_path: Path) -> None:
    # GH#413(migration 034): 前の digest は trend_json が空(trend_markdown の文で出す)。新しい列は
    # JSON だけを受け付ける
    before = tmp_path / "before"
    before.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name[:3]) <= 33:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db = tmp_path / "intel.db"
    conn = connect(db)
    apply_migrations(conn, db, before)
    conn.execute(
        "INSERT INTO digests (digest_date, markdown, item_ids, item_count, trend_markdown) "
        "VALUES ('2026-11-13', '# md', '[]', 0, '今日のトレンド')"
    )

    assert "034_digests_trend_json.sql" in apply_migrations(conn, db)

    row = conn.execute("SELECT trend_markdown, trend_json FROM digests").fetchone()
    assert (row["trend_markdown"], row["trend_json"]) == ("今日のトレンド", None)
    conn.execute("UPDATE digests SET trend_json = '{\"events\": []}'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE digests SET trend_json = 'not json'")


def test_weekly_evidence_migration_clears_x_titles_only(tmp_path: Path) -> None:
    # GH#732(migration 059): x_ で始まる種類の title だけを null にする。読めない行があっても
    # エラーにしない(止まると、朝バッチと受信デーモンが起動できない)
    before = tmp_path / "before"
    before.mkdir()
    for path in MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name[:3]) <= 58:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path, before)

    def dumps(evidence: object) -> str:  # save_questions と同じ書き方
        return json.dumps(evidence, ensure_ascii=False)

    post = "投稿の本文; \"引用\" 'と'\n改行 🧵"
    cleared = [  # (前, 後)
        (
            [
                {"kind": "note", "title": post},  # ほかの種類は、本文に見える題でも変えない
                {"kind": "x_like", "title": post},
                {"kind": "stat"},
                {"kind": "x_self_rt", "title": post},
                {"kind": "tg_dig", "title": None},
                {"kind": "x_bookmark", "title": "見出し"},
            ],
            [
                {"kind": "note", "title": post},
                {"kind": "x_like", "title": None},
                {"kind": "stat"},
                {"kind": "x_self_rt", "title": None},
                {"kind": "tg_dig", "title": None},
                {"kind": "x_bookmark", "title": None},
            ],
        ),
        # リポストだけ・ブックマークだけが X の根拠の行も直す
        (
            [{"kind": "x_self_rt", "title": post}, {"kind": "stat"}],
            [{"kind": "x_self_rt", "title": None}, {"kind": "stat"}],
        ),
        ([{"kind": "x_bookmark", "title": post}], [{"kind": "x_bookmark", "title": None}]),
        (  # 10 件を超えても順番は変わらない
            [{"kind": "x_like", "title": post}]
            + [{"kind": "note", "title": f"見出し {n}"} for n in range(12)],
            [{"kind": "x_like", "title": None}]
            + [{"kind": "note", "title": f"見出し {n}"} for n in range(12)],
        ),
        (  # object でない要素・ほかの key・入れ子の title が混ざっても、x_ の title だけを変える
            [
                "x_like",
                1,
                2.5,
                None,
                True,
                False,
                ["x_like"],
                {"kind": "x_like"},
                {"title": "種類の無い要素"},
                {"at": 1, "title": post, "kind": "x_like", "more": {"title": "中"}},
            ],
            [
                "x_like",
                1,
                2.5,
                None,
                True,
                False,
                ["x_like"],
                {"kind": "x_like"},
                {"title": "種類の無い要素"},
                {"at": 1, "title": None, "kind": "x_like", "more": {"title": "中"}},
            ],
        ),
    ]
    unchanged = [
        "",
        "壊れた",
        '[{"kind": "x_like", "title": "途中',
        '[{"kind": "x_like", "title": NaN}]',
        "null",
        "3",
        '"x_like"',
        '{"kind": "x_like", "title": "配列でない"}',
        '{"s1": {"kind": "x_like", "title": "配列でない"}}',
        "[]",
        dumps([{"kind": "stat"}]),
        dumps([{"kind": "x_like"}]),  # title の key を足さない
        dumps([{"kind": "x_like", "title": None}]),
        dumps(["x_like", 1, None, True, ["x_like"], {"title": "種類の無い要素"}]),
        # x_ で始まらない種類(_ を 1 文字の任意の字として比べない)
        dumps([{"kind": "xylophone", "title": "見出し"}, {"kind": 1, "title": "見出し"}]),
        dumps([{"kind": "tg_useful", "title": "見出し"}, {"kind": "note", "title": post}]),
    ]
    texts = [dumps(evidence) for evidence, _ in cleared] + unchanged
    conn.executemany(
        "INSERT INTO weekly_questions (week_date, position, kind, question, evidence_json, "
        "prompt_version, profile_line) VALUES ('2026-10-25', ?, 'habit', '問い?', ?, "
        "'weekly-v003', '足す 1 行')",
        list(enumerate(texts, start=1)),
    )
    other_columns = (
        "SELECT id, week_date, position, kind, question, run_id, prompt_version, created_at, "
        "message_id, sent_at, focus_topic_id, profile_line FROM weekly_questions ORDER BY id"
    )
    others = [tuple(row) for row in conn.execute(other_columns)]

    assert apply_migrations(conn, db_path) == [
        "059_weekly_evidence_x_titles.sql",
        "060_item_keeps.sql",
        "061_dig_results_kept_note.sql",
        "062_card_json.sql",
        "063_withdrawals.sql",
        "064_bilingual_language.sql",
        "065_collect_run_requested.sql",
        "066_x_signal_run_outcomes.sql",
        "067_reader_operations.sql",
        "068_reader_choices.sql",
        "069_item_translations_outside.sql",
        "070_news_investigations_telegram.sql",
        "071_dig_outside_requests.sql",
        "072_dig_questions_outside.sql",
        "073_reply_targets.sql",
    ]

    after = [
        row["evidence_json"]
        for row in conn.execute("SELECT evidence_json FROM weekly_questions ORDER BY id")
    ]
    # 書き直した行は SQLite が区切りの空白を詰めるので、同じ書き方に直して比べる(key の順も見る)
    assert [dumps(json.loads(text)) for text in after[: len(cleared)]] == [
        dumps(expected) for _, expected in cleared
    ]
    assert after[len(cleared) :] == unchanged  # ほかの行は 1 文字も変えない
    assert [tuple(row) for row in conn.execute(other_columns)] == others
    conn.close()


def test_outside_translation_migration_keeps_rows_and_allows_no_message(tmp_path: Path) -> None:
    # GH#826(migration 069): 表を作り直しても、行・外部キー・索引は残り、返信先を空にできる
    before = tmp_path / "before"
    before.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name[:3]) <= 68:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db = tmp_path / "intel.db"
    conn = connect(db)
    apply_migrations(conn, db, before)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    conn.execute(
        "INSERT INTO items (id, source_id, url, canonical_url, content_hash) "
        "VALUES (1, 2, 'https://a/1', 'https://a/1', 'sha256:x')"
    )
    insert = "INSERT INTO item_translations (item_id, reply_to_message_id, status) VALUES (1, ?, ?)"
    conn.execute(insert, (5, "requested"))
    conn.execute(insert, (6, "failed"))
    conn.execute(
        "INSERT INTO item_translations VALUES (9, 1, 7, 'done', '2026-12-01T00:00:00Z',"
        " '2026-12-01T00:01:00Z', '2026-12-01T00:02:00Z', 'f', '和訳', '2026-12-01T00:02:00Z', 2,"
        " '2026-12-01T00:03:00Z')"
    )
    with pytest.raises(sqlite3.IntegrityError):  # 068 までは返信先が要る(前提)
        conn.execute(insert, (None, "requested"))
    rows = [tuple(row) for row in conn.execute("SELECT * FROM item_translations ORDER BY id")]
    shape = (
        "SELECT name, type, \"notnull\", dflt_value, pk FROM pragma_table_info('item_translations')"
    )
    columns = [tuple(row) for row in conn.execute(shape)]
    schema = "SELECT sql FROM sqlite_schema WHERE name = ?"
    kept = ("ux_item_translations_live", "ix_item_translations_status")
    indexes = [conn.execute(schema, (name,)).fetchone()[0] for name in kept]

    assert "069_item_translations_outside.sql" in apply_migrations(conn, db)

    after = conn.execute("SELECT * FROM item_translations ORDER BY id")
    assert [tuple(row) for row in after] == rows
    changed = [tuple(row) for row in conn.execute(shape)]
    assert [(a[0], b[2]) for a, b in zip(columns, changed, strict=True) if a != b] == [
        ("reply_to_message_id", 0)
    ]
    assert [conn.execute(schema, (name,)).fetchone()[0] for name in kept] == indexes
    [key] = conn.execute("PRAGMA foreign_key_list(item_translations)").fetchall()
    assert (key["table"], key["from"], key["to"]) == ("items", "item_id", "id")
    assert "STRICT" in conn.execute(schema, ("item_translations",)).fetchone()[0]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    with pytest.raises(sqlite3.IntegrityError):  # 状態と通数の制約も残る
        conn.execute(insert, (8, "other"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE item_translations SET sent_parts = -1")
    with pytest.raises(sqlite3.IntegrityError):  # 同じメッセージの依頼は 1 つ
        conn.execute(insert, (5, "requested"))
    for status in ("done", "failed", "done", "requested"):
        conn.execute(insert, (None, status))
    with pytest.raises(sqlite3.IntegrityError):  # 終わっていない外からの依頼は、記事ごとに 1 つ
        conn.execute(insert, (None, "running"))
    conn.close()


def test_outside_question_migration_keeps_rows_and_references(tmp_path: Path) -> None:
    # GH#829(migration 072): 自分と議論を指す行があっても作り直せ、id・外部キー・索引・制約が残る
    before = tmp_path / "before"
    before.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name[:3]) <= 71:
            (before / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    db = tmp_path / "intel.db"
    conn = connect(db)
    apply_migrations(conn, db, before)
    conn.executescript("""
        INSERT INTO sources (type, name) VALUES ('rss', 'feed');
        INSERT INTO items (id, source_id, url, canonical_url, content_hash)
          VALUES (1, 2, 'https://a/1', 'https://a/1', 'sha256:x');
        INSERT INTO item_notes (id, item_id, note) VALUES (4, 1, '感想');
        INSERT INTO dig_results (id, item_id, note_name, card_text) VALUES (3, 1, 'n', 'カード');
        INSERT INTO dig_results (id, item_id, note_name, card_text) VALUES (6, 1, 'm', 'カード');
        INSERT INTO dig_discussions (id, dig_result_id) VALUES (2, 3);
        INSERT INTO dig_questions (id, dig_result_id, question, question_message_id, status,
          error, created_at, answered_at, answer_message_id, sent_at, received_signal_id)
          VALUES (5, 3, '質問', 100, 'failed', 'E', '2026-12-01T00:00:00Z',
            '2026-12-01T00:01:00Z', 101, '2026-12-01T00:02:00Z', 7);
        INSERT INTO dig_questions (id, dig_result_id, question, question_message_id, retry_of,
          status, kind, answer, redig, take_recorded_at)
          VALUES (8, 3, 'もう一度', 102, 5, 'answered', 'take', '返事', 1, '2026-12-01T00:03:00Z');
        INSERT INTO dig_questions (id, dig_result_id, question, request)
          VALUES (9, 3, '要約', 'summary');
        INSERT INTO dig_questions (id, dig_result_id, question, question_message_id,
          discussion_id, discussion_wrap) VALUES (12, 3, 'まとめて', 103, 2, 1);
    """)
    rows = [tuple(row) for row in conn.execute("SELECT * FROM dig_questions ORDER BY id")]
    shape = "SELECT name, type, \"notnull\", dflt_value, pk FROM pragma_table_info('dig_questions')"
    columns = [tuple(row) for row in conn.execute(shape)]
    names = "SELECT name FROM sqlite_schema WHERE type = 'index' AND tbl_name = 'dig_questions'"
    indexes = {row[0] for row in conn.execute(names)}
    assert len(indexes) == 8

    assert "072_dig_questions_outside.sql" in apply_migrations(conn, db)

    after = conn.execute("SELECT * FROM dig_questions ORDER BY id").fetchall()
    assert [tuple(row)[:-2] for row in after] == rows
    assert {tuple(row)[-2:] for row in after} == {(1, None)}
    assert [tuple(row) for row in conn.execute(shape)][:-2] == columns
    assert {row[0] for row in conn.execute(names)} == indexes | {"ix_dig_questions_item_note"}
    plan = conn.execute(
        "EXPLAIN QUERY PLAN SELECT 1 FROM item_notes n WHERE NOT EXISTS (SELECT 1 FROM"
        " dig_questions q WHERE q.question_message_id = n.message_id OR q.item_note_id = n.id)"
    )
    assert not [row["detail"] for row in plan if row["detail"].startswith("SCAN q")]
    keys = conn.execute("PRAGMA foreign_key_list(dig_questions)").fetchall()
    assert {(key["from"], key["table"]) for key in keys} == {
        ("dig_result_id", "dig_results"),
        ("retry_of", "dig_questions"),
        ("discussion_id", "dig_discussions"),
        ("item_note_id", "item_notes"),
    }
    schema = "SELECT sql FROM sqlite_schema WHERE name = 'dig_questions'"
    assert "STRICT" in conn.execute(schema).fetchone()[0]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    def insert(**values: object) -> None:
        row = {"dig_result_id": 3, "question": "q"} | values
        marks = ", ".join("?" for _ in row)
        conn.execute(
            f"INSERT INTO dig_questions ({', '.join(row)}) VALUES ({marks})", tuple(row.values())
        )

    insert(telegram=0, item_note_id=4)
    insert(telegram=0)  # やり直しは感想を足さない
    insert(question_message_id=200)
    insert(request="more")
    for broken in (
        {},  # Telegram の行には、メッセージかボタンの種類が要る
        {"question_message_id": 201, "request": "more"},
        {"question_message_id": 201, "item_note_id": 4},
        {"question_message_id": 200},
        {"request": "more"},
        {"question_message_id": 201, "retry_of": 999},
        {"question_message_id": 201, "discussion_wrap": 2},
        {"question_message_id": 201, "status": "other"},
        {"question_message_id": 201, "kind": "other"},
        {"question_message_id": 201, "redig": 2},
        {"telegram": 2},
        {"telegram": 0, "question_message_id": 201},
        {"telegram": 0, "request": "summary", "dig_result_id": 6},
        {"telegram": 0, "answer_message_id": 1},
        {"telegram": 0, "item_note_id": 999},
    ):
        with pytest.raises(sqlite3.IntegrityError):
            insert(**broken)
    conn.close()


def test_write_transaction_keeps_all_or_nothing(tmp_path) -> None:
    with contextlib.closing(connect(tmp_path / "x.db")) as conn:
        conn.execute("CREATE TABLE t (n INTEGER)")
        with write_transaction(conn):
            conn.execute("INSERT INTO t VALUES (1)")
        with pytest.raises(KeyboardInterrupt), write_transaction(conn):  # Exception 以外も戻す
            conn.execute("INSERT INTO t VALUES (2)")
            raise KeyboardInterrupt
        with write_transaction(conn):  # 中で戻したら、何も残さずに終わる
            conn.execute("INSERT INTO t VALUES (3)")
            conn.execute("ROLLBACK")
        assert [row["n"] for row in conn.execute("SELECT n FROM t")] == [1]
        assert not conn.in_transaction


def test_write_transaction_keeps_the_error_when_sqlite_already_rolled_back(tmp_path) -> None:
    # 容量不足などでは SQLite が先に戻している。もう一度戻そうとして、元の理由を隠さない
    with contextlib.closing(connect(tmp_path / "x.db")) as conn:
        conn.execute("CREATE TABLE t (n BLOB)")
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count = {pages}")
        with pytest.raises(sqlite3.OperationalError, match="full"), write_transaction(conn):
            conn.execute("INSERT INTO t VALUES (zeroblob(100000))")
        assert not conn.in_transaction


def test_write_transaction_waits_for_the_write_lock_before_reading(tmp_path) -> None:
    # 中の読み取りと書き込みの間に、ほかの接続の書き込みを入れない
    path = tmp_path / "x.db"
    with contextlib.closing(connect(path)) as conn, contextlib.closing(connect(path)) as other:
        other.execute("PRAGMA busy_timeout = 0")
        conn.execute("CREATE TABLE t (n INTEGER)")
        with write_transaction(conn), pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("INSERT INTO t VALUES (1)")
        other.execute("INSERT INTO t VALUES (1)")
