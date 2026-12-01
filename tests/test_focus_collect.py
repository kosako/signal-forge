"""今の重点の語で HN を検索して取り込む段(GH#433 の 5 本目・app/focus_collect.py)。"""

import json
import logging
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.config import Config, FocusConfig
from app.connectors.hn_search import ITEM_URL
from app.db import apply_migrations, connect
from app.focus_collect import (
    SOURCE_NAME,
    FocusSourceError,
    collect_focus_items,
    collected_today,
    ensure_source,
)
from tests.test_extraction import make_http

logger = logging.getLogger("test-focus-collect")


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    yield conn
    conn.close()


@pytest.fixture
def now() -> datetime:
    # 取り込んだ行の fetched_at は DB の今の時刻なので、日次の上限の暦日も今の時刻で見る
    return datetime.now(UTC)


def make_config(tmp_path: Path, **focus) -> Config:
    return Config(config_dir=tmp_path, focus=FocusConfig(enabled=True, **focus))


def add_topic(conn, name: str, terms: list[str], status: str = "active") -> int:
    return conn.execute(
        "INSERT INTO focus_topics (name, terms, status, dismissed_at) VALUES (?, ?, ?, ?)",
        (
            name,
            json.dumps(terms, ensure_ascii=False),
            status,
            "2026-11-19T00:00:00Z" if status == "dismissed" else None,
        ),
    ).lastrowid


def hit(story_id: str, points: int, now: datetime, *, url: str | None = None) -> dict:
    return {
        "objectID": story_id,
        "title": f"story {story_id}",
        "url": url or f"https://example.com/{story_id}",
        "points": points,
        "created_at_i": int((now - timedelta(hours=1)).timestamp()),
        "author": "someone",
    }


def responder(by_query: dict[str, object], seen: list):
    def handler(request: httpx.Request) -> httpx.Response:
        query = parse_qs(urlsplit(str(request.url)).query)["query"][0]
        seen.append(query)
        answer = by_query.get(query, [])
        if isinstance(answer, int):
            return httpx.Response(answer, text="error")
        return httpx.Response(200, json={"hits": answer})

    return handler


def stored(conn) -> list[tuple]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT i.external_id, i.url, i.title, i.status FROM items i "
            "JOIN sources s ON s.id = i.source_id WHERE s.name = ? ORDER BY i.id",
            (SOURCE_NAME,),
        )
    ]


def test_collects_the_best_new_posts_into_the_focus_source(conn, tmp_path, now) -> None:
    terms = ["ソフトウェアファクトリー", "software factory", "Claude Code"]
    add_topic(conn, "ソフトウェアファクトリー", terms)
    add_topic(conn, "候補", ["candidate term"], status="candidate")
    add_topic(conn, "外した", ["dismissed term"], status="dismissed")
    # ほかのソースと同じ URL の投稿は除き、上限にも数えない
    conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, title, content_hash) "
        "VALUES (1, 'https://example.com/9', 'https://example.com/9', 't', 'sha256:x')"
    )
    seen: list[str] = []
    http = make_http(
        responder(
            {
                "software factory": [hit("9", 90, now), hit("1", 20, now), hit("2", 10, now)],
                "Claude Code": [hit("3", 30, now)],
            },
            seen,
        )
    )

    result = collect_focus_items(
        conn, make_config(tmp_path, hn_items=2), http, logger, run_id="R", now=now
    )

    # 日本語だけの語・候補と外した話題の語は送らない
    assert seen == ["software factory", "Claude Code"]
    assert (result.queries, result.limit) == (2, 2)
    assert stored(conn) == [
        (ITEM_URL.format(id="3"), "https://example.com/3", "story 3", "new"),
        (ITEM_URL.format(id="1"), "https://example.com/1", "story 1", "new"),
    ]
    source = conn.execute("SELECT * FROM sources WHERE name = ?", (SOURCE_NAME,)).fetchone()
    assert (source["type"], source["enabled"]) == ("rss", 0)
    assert json.loads(source["config"]) == {"mode": "hn_focus"}
    assert source["consecutive_failures"] == 0 and source["last_success_at"] is not None
    run = conn.execute("SELECT status, items_fetched FROM collect_runs").fetchone()
    assert tuple(run) == ("ok", 4)


def test_daily_limit_counts_what_the_same_day_already_collected(conn, tmp_path, now) -> None:
    add_topic(conn, "話題", ["software factory"])
    source = ensure_source(conn)
    for n in range(4):
        conn.execute(
            "INSERT INTO items (source_id, url, canonical_url, title, content_hash) "
            "VALUES (?, ?, ?, 't', ?)",
            (source.id, f"https://old/{n}", f"https://old/{n}", f"sha256:{n}"),
        )
    seen: list[str] = []
    answer = {"software factory": [hit("1", 20, now), hit("2", 10, now)]}
    http = make_http(responder(answer, seen))
    config = make_config(tmp_path, hn_items=5)

    assert collect_focus_items(conn, config, http, logger, now=now).limit == 1
    assert [row[0] for row in stored(conn)][-1] == ITEM_URL.format(id="1")
    assert collected_today(conn, source.id) == 5

    # 上限に達した日は検索しない
    assert collect_focus_items(conn, config, http, logger, now=now).limit == 0
    assert seen == ["software factory"]
    # 前の JST の暦日に取り込んだ分は数えない(JST の 0 時 = UTC の 15 時が境目)
    conn.execute(
        "UPDATE items SET fetched_at = strftime('%Y-%m-%dT%H:%M:%SZ', date('now', '+9 hours'), "
        "'-9 hours', '-1 second') WHERE source_id = ?",
        (source.id,),
    )
    assert collected_today(conn, source.id) == 0


def test_invalid_top_urls_do_not_use_daily_slots(conn, tmp_path, now, caplog) -> None:
    add_topic(conn, "話題", ["software factory"])
    hits = [
        hit("1", 100, now, url="https://example.com:99999/story"),
        hit("2", 90, now, url="https://user:pass@example.com/story"),
        hit("3", 20, now),
        hit("4", 10, now),
    ]
    http = make_http(responder({"software factory": hits}, []))

    with caplog.at_level(logging.INFO, logger=logger.name):
        collect_focus_items(conn, make_config(tmp_path, hn_items=2), http, logger, now=now)

    assert stored(conn) == [
        (ITEM_URL.format(id="3"), "https://example.com/3", "story 3", "new"),
        (ITEM_URL.format(id="4"), "https://example.com/4", "story 4", "new"),
    ]
    assert collected_today(conn, ensure_source(conn).id) == 2
    search_log = next(r for r in caplog.records if r.message == "今の重点の語で HN を検索した")
    assert search_log.extra["discarded"] == 2
    assert search_log.extra["inserted"] == 2


def test_the_day_is_the_db_clock_not_the_start_of_the_stage(conn, tmp_path, now) -> None:
    # 日付をまたいで重なった実行: 前の日に始めた実行(now が前の日)も、保存の時刻と同じ DB の
    # 時計で今日の使用量を数える。今日の枠を別の実行が使い切っていれば、取り込まない
    add_topic(conn, "話題", ["software factory"])
    source = ensure_source(conn)
    for n in range(2):
        conn.execute(
            "INSERT INTO items (source_id, url, canonical_url, title, content_hash) "
            "VALUES (?, ?, ?, 't', ?)",
            (source.id, f"https://today/{n}", f"https://today/{n}", f"sha256:{n}"),
        )
    started = now - timedelta(days=1)
    seen: list[str] = []
    http = make_http(responder({"software factory": [hit("1", 20, started)]}, seen))
    config = make_config(tmp_path, hn_items=2)
    assert collect_focus_items(conn, config, http, logger, now=started).limit == 0
    assert seen == [] and len(stored(conn)) == 2


def test_no_latin_terms_makes_no_request_and_no_source(conn, tmp_path, now) -> None:
    add_topic(conn, "日本語だけ", ["日本語の語"])
    seen: list[str] = []
    http = make_http(responder({}, seen))
    result = collect_focus_items(conn, make_config(tmp_path), http, logger, now=now)
    assert result.queries == 0 and seen == []
    assert conn.execute("SELECT 1 FROM sources WHERE name = ?", (SOURCE_NAME,)).fetchone() is None


@pytest.mark.parametrize("status", [403, 500])
def test_search_failure_is_recorded_on_the_source_without_raising(
    conn, tmp_path, now, status
) -> None:
    add_topic(conn, "話題", ["software factory"])
    http = make_http(responder({"software factory": status}, []))
    collect_focus_items(conn, make_config(tmp_path), http, logger, now=now)
    source = conn.execute("SELECT * FROM sources WHERE name = ?", (SOURCE_NAME,)).fetchone()
    assert source["consecutive_failures"] == 1
    run = conn.execute("SELECT status, error FROM collect_runs").fetchone()
    assert run["status"] == "error"
    # 失敗の文に検索の語を残さない(共通 HTTP クライアントの例外の文は URL を含む)
    for text in (source["last_error"], run["error"]):
        assert text and "software" not in text and "algolia" not in text
    assert stored(conn) == []


def test_overlapping_runs_do_not_exceed_the_daily_limit(conn, tmp_path, now) -> None:
    # 朝バッチが 2 本重なっても、同じ日の上限を超えて取り込まない。別の接続の実行が、先の実行の
    # 検索の最中に上限まで取り込んだ場合(残りは取得の後と保存の中で数え直す)
    add_topic(conn, "話題", ["software factory"])
    config = make_config(tmp_path, hn_items=2)
    db_path = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    other = connect(db_path)
    hits = [hit(str(n), 50 - n, now) for n in range(1, 6)]
    other_http = make_http(responder({"software factory": hits}, []))
    started: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if not started:
            started.append(True)
            collect_focus_items(other, config, other_http, logger, now=now)
        return httpx.Response(200, json={"hits": hits})

    collect_focus_items(conn, config, make_http(handler), logger, now=now)
    other.close()
    assert len(stored(conn)) == 2


def test_daily_limit_is_recounted_after_waiting_for_the_write_lock(conn, tmp_path, now) -> None:
    add_topic(conn, "話題", ["software factory"])
    config = make_config(tmp_path, hn_items=3)
    db_path = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    first_hits = [hit(str(n), 50 - n, now) for n in (1, 2)]
    second_hits = [hit(str(n), 50 - n, now) for n in (3, 4)]
    first_fetched = threading.Event()
    second_fetched = threading.Event()
    release_first_fetch = threading.Event()
    release_second_fetch = threading.Event()
    first_locked = threading.Event()
    release_first = threading.Event()
    second_attempted_write = threading.Event()
    second_finished = threading.Event()
    second_recounted = threading.Event()
    timed_out = threading.Event()

    def run(hits: list[dict], *, first: bool):
        thread_conn = connect(db_path)
        fetched = first_fetched if first else second_fetched
        release_fetch = release_first_fetch if first else release_second_fetch

        def handler(request: httpx.Request) -> httpx.Response:
            fetched.set()
            if not release_fetch.wait(15):
                timed_out.set()
            return httpx.Response(200, json={"hits": hits})

        def trace(statement: str) -> None:
            if (
                first
                and statement.lstrip().startswith("SELECT count(*) FROM items")
                and thread_conn.in_transaction
            ):
                first_locked.set()
                if not release_first.wait(15):
                    timed_out.set()
            elif not first and statement.strip().upper() == "BEGIN IMMEDIATE":
                second_attempted_write.set()
            elif (
                not first
                and statement.lstrip().startswith("SELECT count(*) FROM items")
                and thread_conn.in_transaction
            ):
                second_recounted.set()

        thread_conn.set_trace_callback(trace)
        try:
            http = make_http(handler)
            return collect_focus_items(thread_conn, config, http, logger, now=now)
        finally:
            thread_conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run, first_hits, first=True)
        try:
            assert first_fetched.wait(5)
            second = pool.submit(run, second_hits, first=False)
            second.add_done_callback(lambda _: second_finished.set())
            assert second_fetched.wait(5)
            release_first_fetch.set()
            assert first_locked.wait(5)
            release_second_fetch.set()
            assert second_attempted_write.wait(5)
            # 先の書き込みが続く間、後の保存は BEGIN IMMEDIATE で止まる
            assert not first.done() and not second_finished.wait(0.2)
        finally:
            release_first_fetch.set()
            release_second_fetch.set()
            release_first.set()
        assert first.result(timeout=10).limit == 3
        assert second.result(timeout=10).limit == 3

    assert not timed_out.is_set()
    assert second_recounted.is_set()
    assert [row[0] for row in stored(conn)] == [
        ITEM_URL.format(id=str(n)) for n in (1, 2, 3)
    ]
    assert collected_today(conn, ensure_source(conn).id) == 3


def test_the_limit_is_counted_again_inside_the_write_transaction(conn, now) -> None:
    # 取得の後に数えた残りより、保存のときの残りが少なければ、保存のときの残りまでにする
    from app.collect import collect_ranked
    from app.connectors.base import FetchResult, FetchStats, RawItem

    source = ensure_source(conn)

    class Static:
        source_type = "rss"

        def fetch(self, source_row, cursor):
            items = [
                RawItem(f"g{n}", f"https://example.com/{n}", f"t{n}", None, now, None)
                for n in range(3)
            ]
            return FetchResult(items, {}, FetchStats(3, 0, 0.0, 200, 0))

    answers = iter([3, 1])
    collect_ranked(conn, source, Static(), logger, remaining=lambda db: next(answers))
    assert [row[0] for row in stored(conn)] == ["g0"]


def test_refuses_a_different_source_row_with_the_same_name(conn, tmp_path, now) -> None:
    # 手で足した RSS など、collect の段が読む行に検索の記事を混ぜない
    conn.execute(
        "INSERT INTO sources (type, name, config) VALUES ('rss', ?, ?)",
        (SOURCE_NAME, json.dumps({"url": "https://feed.example/rss"})),
    )
    add_topic(conn, "話題", ["software factory"])
    seen: list[str] = []
    with pytest.raises(FocusSourceError):
        collect_focus_items(
            conn, make_config(tmp_path), make_http(responder({}, seen)), logger, now=now
        )
    assert seen == []
