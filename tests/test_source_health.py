"""週 1 回のソースの健康診断(GH#150 / 設計 02 §1〜3)。"""

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from app.config import Config, FocusConfig, XConfig, XSignalsConfig
from app.db import apply_migrations, connect
from app.delivery.surveys import SOURCE_REPORT_MAX_CHARS
from app.delivery.telegram import escape_and_truncate, escape_text
from app.jst import JST
from app.source_health import source_health_report, zero_yield_alerts

TODAY = "2026-10-25"  # 日曜(JST)
OLD = "2026-01-01T00:00:00Z"


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    yield conn
    conn.close()


def config(tmp_path: Path, *, x_enabled: bool = True) -> Config:
    return Config(config_dir=tmp_path, x=XConfig(enabled=x_enabled))


def add_source(
    conn, name, *, type_="rss", enabled=1, failures=0, error=None, moved=None, created=OLD
) -> int:
    return conn.execute(
        "INSERT INTO sources (type, name, enabled, consecutive_failures, last_error, moved_url, "
        "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (type_, name, enabled, failures, error, moved, created),
    ).lastrowid


def add_item(conn, source_id: int, url: str, fetched_at: str) -> int:
    return conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash, fetched_at) "
        "VALUES (?, ?, ?, 'sha256:x', ?)",
        (source_id, url, url, fetched_at),
    ).lastrowid


def _at(day: date) -> str:
    return (
        datetime.combine(day, datetime.min.time(), JST)
        .astimezone(UTC)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def _read(
    conn, source_id: int, day: date, *, status: str = "ok", reads: int = 1, requested: int = 0
) -> None:
    conn.execute(
        "INSERT INTO collect_runs (source_id, started_at, status, api_reads, requested) "
        "VALUES (?, ?, ?, ?, ?)",
        (source_id, _at(day), status, reads, requested),
    )


def _baseline(
    conn,
    source_id: int,
    first_zero: date,
    *,
    read_days: int = 28,
    zero_offsets: tuple[int, ...] = (),
    reads: int = 1,
) -> None:
    for offset in range(1, read_days + 1):
        day = first_zero - timedelta(days=offset)
        _read(conn, source_id, day, reads=reads)
        if offset not in zero_offsets:
            add_item(conn, source_id, f"https://example.test/{source_id}/{day}", _at(day))


def test_zero_yield_alerts_require_three_days_and_daily_baseline(conn) -> None:
    today = date.fromisoformat(TODAY)
    expected = add_source(conn, "daily\nfeed")
    short = add_source(conn, "two-days")
    _baseline(conn, expected, today - timedelta(days=2))
    _baseline(conn, short, today - timedelta(days=1))
    for offset in range(3):
        _read(conn, expected, today - timedelta(days=offset))
        if offset < 2:
            _read(conn, short, today - timedelta(days=offset))

    assert zero_yield_alerts(conn, ["rss"], TODAY) == [
        "「daily feed」に 3 日続けて新しい記事が入っていない(取得は成功。ふだんはほぼ毎日入る)"
    ]


def test_zero_yield_keeps_baseline_before_streak(conn) -> None:
    today = date.fromisoformat(TODAY)
    source_id = add_source(conn, "daily")
    _baseline(conn, source_id, today - timedelta(days=3))
    for offset in range(4):
        _read(conn, source_id, today - timedelta(days=offset))

    assert "4 日続けて" in zero_yield_alerts(conn, ["rss"], TODAY)[0]


def test_zero_yield_alerts_exclude_sparse_and_new_sources(conn) -> None:
    today = date.fromisoformat(TODAY)
    sparse = add_source(conn, "sparse")
    new = add_source(conn, "new", created=_at(today - timedelta(days=22)))
    first_zero = today - timedelta(days=2)
    _baseline(conn, sparse, first_zero, zero_offsets=(2, 4, 6, 8))
    _baseline(conn, new, first_zero, read_days=20)
    for offset in range(3):
        for source_id in (sparse, new):
            _read(conn, source_id, today - timedelta(days=offset))

    assert zero_yield_alerts(conn, ["rss"], TODAY) == []


def test_zero_yield_baseline_zeros_extend_streak_when_adjacent(conn) -> None:
    today = date.fromisoformat(TODAY)
    source_id = add_source(conn, "adjacent")
    first_zero = today - timedelta(days=2)
    _baseline(conn, source_id, first_zero, zero_offsets=(1, 2, 3, 4))
    for offset in range(3):
        _read(conn, source_id, today - timedelta(days=offset))

    assert "7 日続けて" in zero_yield_alerts(conn, ["rss"], TODAY)[0]


@pytest.mark.parametrize("gap", ["error", "missing"])
def test_zero_yield_streak_stops_on_unread_day(conn, gap) -> None:
    today = date.fromisoformat(TODAY)
    source_id = add_source(conn, "gap")
    _baseline(conn, source_id, today - timedelta(days=4))
    for offset in (0, 1, 3, 4):
        _read(conn, source_id, today - timedelta(days=offset))
    if gap == "error":
        _read(conn, source_id, today - timedelta(days=2), status="error")

    assert zero_yield_alerts(conn, ["rss"], TODAY) == []


def test_zero_yield_x_requires_api_reads_and_enabled_type(conn) -> None:
    today = date.fromisoformat(TODAY)
    source_id = add_source(conn, "x:daily", type_="x")
    _baseline(conn, source_id, today - timedelta(days=2))
    for offset in range(3):
        _read(conn, source_id, today - timedelta(days=offset), reads=0 if offset == 1 else 1)
    assert zero_yield_alerts(conn, ["rss", "x"], TODAY) == []
    _read(conn, source_id, today - timedelta(days=1))
    assert len(zero_yield_alerts(conn, ["rss", "x"], TODAY)) == 1
    assert zero_yield_alerts(conn, ["rss"], TODAY) == []


def test_zero_yield_x_counts_requested_empty_reads(conn) -> None:
    # 読みに行って 0 件だった日は api_reads も 0 になる。枠が無く読まなかった日とは分ける(GH#778)
    today = date.fromisoformat(TODAY)
    for name, requested in (("x:empty", 1), ("x:no-budget", 0)):
        source_id = add_source(conn, name, type_="x")
        _baseline(conn, source_id, today - timedelta(days=2))
        for offset in range(3):
            day = today - timedelta(days=offset)
            _read(conn, source_id, day, reads=0, requested=requested)
    [alert] = zero_yield_alerts(conn, ["rss", "x"], TODAY)
    assert "x:empty" in alert and "3 日続けて" in alert


def test_zero_yield_starts_yesterday_before_todays_read(conn) -> None:
    today = date.fromisoformat(TODAY)
    source_id = add_source(conn, "daily")
    _baseline(conn, source_id, today - timedelta(days=3))
    for offset in (1, 2, 3):
        _read(conn, source_id, today - timedelta(days=offset))
    assert "3 日続けて" in zero_yield_alerts(conn, ["rss"], TODAY)[0]


def test_zero_yield_excludes_disabled_and_manual(conn) -> None:
    today = date.fromisoformat(TODAY)
    disabled = add_source(conn, "disabled", enabled=0)
    manual = conn.execute("SELECT id FROM sources WHERE type = 'manual'").fetchone()[0]
    first_zero = today - timedelta(days=2)
    for source_id in (disabled, manual):
        _baseline(conn, source_id, first_zero)
        for offset in range(3):
            _read(conn, source_id, today - timedelta(days=offset))
    assert zero_yield_alerts(conn, ["rss", "manual"], TODAY) == []


def test_zero_yield_uses_jst_boundary_for_runs_and_items(conn) -> None:
    today = date.fromisoformat(TODAY)
    source_id = add_source(conn, "boundary")
    _baseline(conn, source_id, today - timedelta(days=2))
    for offset in range(3):
        day = today - timedelta(days=offset)
        previous_utc = day - timedelta(days=1)
        conn.execute(
            "INSERT INTO collect_runs (source_id, started_at, status) VALUES (?, ?, 'ok')",
            (source_id, f"{previous_utc}T15:00:00Z"),
        )
    assert len(zero_yield_alerts(conn, ["rss"], TODAY)) == 1
    add_item(
        conn,
        source_id,
        "https://example.test/before",
        f"{today - timedelta(days=3)}T14:59:59Z",
    )
    assert len(zero_yield_alerts(conn, ["rss"], TODAY)) == 1
    add_item(conn, source_id, "https://example.test/at", f"{today - timedelta(days=3)}T15:00:00Z")
    assert zero_yield_alerts(conn, ["rss"], TODAY) == []


def test_zero_yield_run_before_jst_midnight_stays_on_previous_day(conn) -> None:
    today = date.fromisoformat(TODAY)
    source_id = add_source(conn, "run-boundary")
    _baseline(conn, source_id, today - timedelta(days=2))
    for offset in (0, 1):
        _read(conn, source_id, today - timedelta(days=offset))
    conn.execute(
        "INSERT INTO collect_runs (source_id, started_at, status) VALUES (?, ?, 'ok')",
        (source_id, f"{today - timedelta(days=1)}T14:59:59Z"),
    )
    assert zero_yield_alerts(conn, ["rss"], TODAY) == []
    conn.execute(
        "INSERT INTO collect_runs (source_id, started_at, status) VALUES (?, ?, 'ok')",
        (source_id, f"{today - timedelta(days=2)}T14:59:59Z"),
    )
    assert "3 日続けて" in zero_yield_alerts(conn, ["rss"], TODAY)[0]


def test_report_lists_failing_moved_and_quiet_sources(conn, tmp_path) -> None:
    failing = add_source(conn, "feed-fail", failures=2, error="HTTP 500:\nhttps://a/feed")
    add_item(conn, failing, "https://a/1", "2026-10-24T00:00:00Z")
    moved = add_source(conn, "feed-moved", moved="https://new.example/feed")
    add_item(conn, moved, "https://m/1", "2026-10-24T00:00:00Z")
    quiet = add_source(conn, "feed-quiet")
    add_item(conn, quiet, "https://q/1", "2026-10-05T00:00:00Z")  # 20 日前が最後
    ok = add_source(conn, "feed-ok")
    add_item(conn, ok, "https://o/1", "2026-10-24T00:00:00Z")
    add_source(conn, "feed-new", created="2026-10-22T00:00:00Z")  # 登録して間もない
    add_source(conn, "feed-off", enabled=0, failures=9, moved="https://x/y")  # 人が止めた
    x_home = add_source(conn, "x:home", type_="x", failures=4, error="HTTP 429")
    add_item(conn, x_home, "https://x.com/1", "2026-10-24T00:00:00Z")

    report = source_health_report(conn, config(tmp_path), TODAY)

    assert report.startswith("🩺 ソースの健康診断")
    assert "⚠️ 「feed-fail」が 2 回連続で失敗(直近: HTTP 500: https://a/feed)" in report
    assert "⚠️ 「x:home」が 4 回連続で失敗(直近: HTTP 429)" in report
    assert "↪️ 「feed-moved」のフィードが移転している(移転先: https://new.example/feed)" in report
    assert "💤 「feed-quiet」に 14 日間、新しい記事が入っていない" in report
    for name in ("feed-ok", "feed-new", "feed-off", "manual"):
        assert f"「{name}」" not in report
    assert "✅" not in report


def _hn_source(conn, at: str) -> None:
    source = add_source(conn, "hn:focus", enabled=0, failures=4, error="検索を読めない")
    conn.execute(
        "UPDATE sources SET last_error_at = ?, config = ? WHERE id = ?",
        (at, json.dumps({"mode": "hn_focus"}), source),
    )


def _signal_run(conn, at: str, outcomes: dict | None, error=None, *, backfill=0) -> None:
    conn.execute(
        "INSERT INTO x_signal_runs (started_at, status, outcomes, error, backfill) "
        "VALUES (?, 'ok', ?, ?, ?)",
        (at, None if outcomes is None else json.dumps(outcomes), error, backfill),
    )


def test_report_lists_failing_intake_outside_the_collect_stage(conn, tmp_path) -> None:
    # HN の検索は enabled=0 の行、興味シグナルは一部の種類の失敗なので、ほかの知らせに出ない(GH#781)
    _hn_source(conn, "2026-10-23T21:30:00Z")
    _signal_run(conn, "2026-10-17T21:30:00Z", {"self_rt": "failed"})  # 続きは 7 日より前も数える
    _signal_run(conn, "2026-10-19T21:30:00Z", None, "前の形の行")
    _signal_run(
        conn,
        "2026-10-20T21:30:00Z",
        {"bookmark": "failed", "like": "failed", "self_rt": "failed"},
        "読めない",
    )
    _signal_run(conn, "2026-10-21T21:30:00Z", {"bookmark": "ok", "like": "failed"})
    _signal_run(conn, "2026-10-22T21:30:00Z", {"bookmark": "failed", "like": "failed"})
    _signal_run(conn, "2026-10-23T21:30:00Z", {"like": "ok"})  # 枠が無く bookmark は試していない
    _signal_run(conn, "2026-10-24T21:30:00Z", {"bookmark": "failed", "like": "ok"}, "権限なし")
    _signal_run(conn, "2026-10-24T22:30:00Z", {"bookmark": "ok"}, backfill=1)

    def lines(*, hn_items: int = 5, cap: int = 50, enabled: bool = True) -> list[str]:
        report = source_health_report(
            conn,
            Config(
                config_dir=tmp_path,
                focus=FocusConfig(enabled=enabled, hn_items=hn_items),
                x_signals=XSignalsConfig(daily_read_cap=cap),
            ),
            TODAY,
        )
        return [line for line in report.splitlines() if "連続で失敗" in line]

    search = "⚠️ 今の重点の Hacker News 検索が 4 回連続で失敗(直近: 検索を読めない)"
    bookmark = "⚠️ X のブックマークの取り込みが 2 回連続で失敗(直近: 権限なし)"
    repost = "⚠️ X のリポストの取り込みが 2 回連続で失敗(直近: 読めない)"
    assert lines() == [search, bookmark, repost]
    # 設定で止めた取り込みの、止める前の失敗は知らせない
    assert lines(hn_items=0) == [bookmark, repost]
    assert lines(enabled=False) == [bookmark, repost]
    assert lines(cap=0) == [search]
    # 試していない実行がどれだけ挟まっても、続きを数える
    for _ in range(150):
        _signal_run(conn, "2026-10-24T23:00:00Z", {"like": "ok"})
    assert lines() == [search, bookmark, repost]


@pytest.mark.parametrize(
    ("enabled", "mode"), [(1, "hn_focus"), (0, None)], ids=["enabled", "別の RSS"]
)
def test_report_ignores_a_different_source_with_the_search_name(
    conn, tmp_path, enabled, mode
) -> None:
    # 検索はこの行を断って何も取りに行かない(focus_collect.ensure_source)
    _hn_source(conn, "2026-10-23T21:30:00Z")
    conn.execute(
        "UPDATE sources SET enabled = ?, config = ?", (enabled, json.dumps({"mode": mode}))
    )
    report = source_health_report(
        conn, Config(config_dir=tmp_path, focus=FocusConfig(enabled=True)), TODAY
    )
    assert "Hacker News 検索" not in report


def test_report_ignores_old_failures_of_intake_no_longer_tried(conn, tmp_path) -> None:
    _hn_source(conn, "2026-10-18T14:59:59Z")
    _signal_run(conn, "2026-10-18T14:59:59Z", {"bookmark": "failed", "like": "failed"})

    def report() -> str:
        return source_health_report(
            conn,
            Config(
                config_dir=tmp_path,
                focus=FocusConfig(enabled=True),
                x_signals=XSignalsConfig(daily_read_cap=50),
            ),
            TODAY,
        )

    assert "✅ 失敗・移転・新着なしのソースはありません" in report()
    # 別の種類の続きを 7 日より前へさかのぼっても、試していない種類は知らせない
    _signal_run(conn, "2026-10-24T21:30:00Z", {"like": "failed"})
    assert "いいねの取り込みが 2 回連続で失敗" in report()
    assert "ブックマーク" not in report()


def test_report_skips_x_while_x_is_stopped(conn, tmp_path) -> None:
    # X を止めている間は回数も新着も進まないので、止める前の状態で知らせ続けない
    add_source(conn, "x:home", type_="x", failures=4, error="HTTP 429")
    report = source_health_report(conn, config(tmp_path, x_enabled=False), TODAY)
    assert "x:home" not in report


def test_report_is_sent_even_when_all_healthy(conn, tmp_path) -> None:
    ok = add_source(conn, "feed-ok")
    add_item(conn, ok, "https://o/1", "2026-10-24T00:00:00Z")
    report = source_health_report(conn, config(tmp_path), TODAY)
    assert "✅ 失敗・移転・新着なしのソースはありません" in report
    assert "(対象のソースなし)" in report
    assert "runbook §12" in report


def test_short_report_keeps_exact_existing_text(conn, tmp_path) -> None:
    report = source_health_report(conn, config(tmp_path), TODAY)
    assert report == (
        "🩺 ソースの健康診断(週 1 回)\n\n"
        "✅ 失敗・移転・新着なしのソースはありません\n\n"
        "📊 👍・🔖 の率が低いソース(直近 4 週・配信 10 件以上)\n"
        "(対象のソースなし)\n\n"
        "止める・URL を直すかはあなたが決めます(自動では変えません。手順は runbook §12)"
    )


def test_long_report_keeps_headings_guidance_and_omission_counts(conn, tmp_path) -> None:
    source_ids = []
    for n in range(100):
        source_ids.append(
            add_source(
                conn,
                f"feed-{n:03d}<&",
                failures=1,
                error="HTTP 500 & retry",
                created="2026-10-24T00:00:00Z",
            )
        )
    item_ids = [
        add_item(conn, source_id, f"https://example.test/{n}/{i}", "2026-10-24T00:00:00Z")
        for n, source_id in enumerate(source_ids[:3])
        for i in range(10)
    ]
    deliver(conn, "2026-10-24", item_ids)

    report = source_health_report(conn, config(tmp_path), TODAY)
    escaped = escape_text(report)
    shown_findings = sum(line.startswith("⚠️ ") for line in report.splitlines())
    shown_rates = sum(line.startswith("・") for line in report.splitlines())

    assert len(escaped.encode("utf-16-le")) // 2 <= SOURCE_REPORT_MAX_CHARS
    assert escape_and_truncate(report, SOURCE_REPORT_MAX_CHARS) == escaped
    assert report.startswith("🩺 ソースの健康診断(週 1 回)\n")
    assert "📊 👍・🔖 の率が低いソース" in report
    assert report.endswith(
        "止める・URL を直すかはあなたが決めます(自動では変えません。手順は runbook §12)"
    )
    assert shown_findings < 100 and shown_rates < 3
    note = "(省いた。DB の sources・collect_runs・x_signal_runs で確かめる)"
    assert f"…ほか {100 - shown_findings} 件{note}" in report
    assert f"…ほか {3 - shown_rates} 件{note}" in report
    assert report.count("…ほか ") == 2
    assert "feed-000" in report
    assert "feed-099" not in report


def test_long_moved_url_truncates_only_that_line(conn, tmp_path) -> None:
    add_source(conn, "moved", moved="https://example.test/" + "<&" * 3000)
    report = source_health_report(conn, config(tmp_path), TODAY)

    assert len(escape_text(report).encode("utf-16-le")) // 2 <= SOURCE_REPORT_MAX_CHARS
    assert "↪️ 「moved」のフィードが移転している(移転先: https://example.test/" in report
    assert "…\n" in report
    assert "📊 👍・🔖 の率が低いソース" in report
    assert report.endswith("runbook §12)")


def deliver(conn, digest_date: str, item_ids: list[int]) -> None:
    conn.execute(
        "INSERT INTO digests (digest_date, status, markdown, item_ids, item_count, "
        "delivery_status) VALUES (?, 'ok', 'md', ?, ?, 'sent')",
        (digest_date, json.dumps(item_ids), len(item_ids)),
    )


def react(conn, item_id: int, value: str, signal_date: str) -> None:
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) VALUES ('reaction', ?, ?, ?)",
        (item_id, value, signal_date),
    )


def test_rates_list_lowest_sources_with_enough_deliveries(conn, tmp_path) -> None:
    low = add_source(conn, "low")
    high = add_source(conn, "high")
    few = add_source(conn, "few")
    old = add_source(conn, "old")
    items: dict[str, list[int]] = {}
    for name, source_id, count in (
        ("low", low, 10),
        ("high", high, 10),
        ("few", few, 9),
        ("old", old, 10),
    ):
        items[name] = [
            add_item(conn, source_id, f"https://{name}/{n}", "2026-10-20T00:00:00Z")
            for n in range(count)
        ]
    deliver(conn, "2026-10-20", items["low"] + items["high"] + items["few"])
    deliver(conn, "2026-09-20", items["old"])  # 4 週より前の配信は数えない
    react(conn, items["low"][0], "useful", "2026-10-20")
    react(conn, items["low"][1], "useful", "2026-10-20")
    react(conn, items["low"][1], "known", "2026-10-21")  # 最新の反応で数える(訂正)
    for item_id in items["high"][:5]:
        react(conn, item_id, "dig", "2026-10-20")
    react(conn, items["few"][0], "noise", "2026-10-20")

    report = source_health_report(conn, config(tmp_path), TODAY)

    low_line = "・「low」10%(👍・🔖 1 / 配信 10)"
    high_line = "・「high」50%(👍・🔖 5 / 配信 10)"
    assert low_line in report and high_line in report
    assert report.index(low_line) < report.index(high_line)  # 低い順
    assert "「few」" not in report  # 配信が少ないと率がぶれるので出さない
    assert "「old」" not in report


def test_rates_skip_manual_and_stopped_x(conn, tmp_path) -> None:
    # 手動の投入と、止めている X は見直しの対象でないので、率の枠を使わない
    x_home = add_source(conn, "x:home", type_="x")
    feed = add_source(conn, "feed")
    manual = conn.execute("SELECT id FROM sources WHERE type = 'manual'").fetchone()[0]
    ids = []
    for source_id, name in ((x_home, "x"), (feed, "feed"), (manual, "manual")):
        ids += [
            add_item(conn, source_id, f"https://{name}/{n}", "2026-10-20T00:00:00Z")
            for n in range(10)
        ]
    deliver(conn, "2026-10-20", ids)

    stopped = source_health_report(conn, config(tmp_path, x_enabled=False), TODAY)
    assert "「feed」0%" in stopped
    assert "「x:home」" not in stopped and "「manual」" not in stopped
    running = source_health_report(conn, config(tmp_path), TODAY)
    assert "「x:home」0%" in running and "「manual」" not in running


def test_new_source_failing_or_moved_is_reported(conn, tmp_path) -> None:
    # 登録して間もないソースも、失敗・移転はすぐ知らせる(除くのは「新着なし」だけ)
    add_source(conn, "fresh-fail", failures=1, error="HTTP 404", created="2026-10-24T00:00:00Z")
    add_source(conn, "fresh-moved", moved="https://n/feed", created="2026-10-24T00:00:00Z")
    report = source_health_report(conn, config(tmp_path), TODAY)
    assert "「fresh-fail」が 1 回連続で失敗" in report
    assert "「fresh-moved」のフィードが移転している" in report
    assert "💤" not in report


@pytest.mark.parametrize(
    ("last_fetched", "quiet"),
    [("2026-10-10T15:00:00Z", False), ("2026-10-10T14:59:59Z", True)],
    ids=["at-boundary", "just-before"],
)
def test_quiet_boundary_is_jst_midnight_14_days_ago(conn, tmp_path, last_fetched, quiet) -> None:
    # 2026-10-25(JST)の 14 日前の 0 時 = 2026-10-11 00:00 JST = 2026-10-10T15:00:00Z(以後は新着)
    source_id = add_source(conn, "feed")
    add_item(conn, source_id, "https://f/1", last_fetched)
    report = source_health_report(conn, config(tmp_path), TODAY)
    assert ("💤 「feed」" in report) is quiet


def add_cut(conn, kind: str, created_at: str, deferred: int, source_id=None) -> None:
    conn.execute(
        "INSERT INTO budget_cuts (created_at, kind, source_id, deferred) VALUES (?, ?, ?, ?)",
        (created_at, kind, source_id, deferred),
    )


def test_report_lists_budget_cut_days_of_last_7_days(conn, tmp_path) -> None:
    # 段の上限で打ち切った日(GH#340)。2026-10-25(JST)を含む直近 7 日 = 2026-10-19 00:00 JST
    # (2026-10-18T15:00:00Z)から。日は JST の暦日で数える
    add_cut(conn, "collect_time", "2026-10-18T14:59:59Z", 9)  # 期間の前(数えない)
    add_cut(conn, "collect_time", "2026-10-18T15:00:00Z", 3)  # JST 10-19
    add_cut(conn, "collect_time", "2026-10-20T22:00:00Z", 5)  # JST 10-21
    add_cut(conn, "extract_time", "2026-10-24T21:00:00Z", 40)  # JST 10-25
    big = add_source(conn, "feed-big")
    add_cut(conn, "rss_items", "2026-10-23T20:00:00Z", 12, big)  # JST 10-24 の朝
    add_cut(conn, "rss_items", "2026-10-24T01:00:00Z", 30, big)  # 同じ JST 10-24
    off = add_source(conn, "feed-off", enabled=0)  # 人が止めたソースは知らせない
    add_cut(conn, "rss_items", "2026-10-24T01:00:00Z", 7, off)

    report = source_health_report(conn, config(tmp_path), TODAY)

    assert (
        "⏱️ 収集の段が時間の上限(600 秒)で打ち切られた(直近 7 日のうち 2 日。"
        "最も多い回は 5 ソースを次の実行へ回した)"
    ) in report
    assert (
        "⏱️ 本文抽出の段が時間の上限(600 秒)で打ち切られた(直近 7 日のうち 1 日。"
        "最も多い回は 40 件を次の実行へ回した)"
    ) in report
    assert (
        "📦 「feed-big」が 1 回の上限(100 件)を超えた(直近 7 日のうち 1 日。"
        "最も多い回は 30 件を次の実行へ回した)"
    ) in report
    assert "feed-off" not in report
    assert "✅" not in report


def test_report_distinguishes_run_deadline_from_stage_budget(conn, tmp_path) -> None:
    conn.execute(
        "INSERT INTO budget_cuts (created_at, kind, deferred) VALUES "
        "('2026-10-24T21:00:00Z', 'collect_deadline', 2), "
        "('2026-10-24T21:00:00Z', 'extract_deadline', 3), "
        "('2026-10-24T21:00:00Z', 'analyze_deadline', 4), "
        "('2026-10-24T21:00:00Z', 'extract_time', 5)"
    )
    report = source_health_report(conn, config(tmp_path), TODAY)
    for label in ("収集", "本文抽出", "本分析"):
        assert f"{label}の段が通算期限(1680 秒)" in report
    assert "本文抽出の段が時間の上限(600 秒)" in report


def test_report_without_budget_cuts_has_no_cut_lines(conn, tmp_path) -> None:
    add_cut(conn, "extract_time", "2026-10-18T14:59:59Z", 9)  # 先週のぶんは載せない
    report = source_health_report(conn, config(tmp_path), TODAY)
    assert "⏱️" not in report and "📦" not in report


@pytest.mark.parametrize(("digest_date", "counted"), [("2026-09-28", True), ("2026-09-27", False)])
def test_rate_window_is_last_28_days(conn, tmp_path, digest_date, counted) -> None:
    # 2026-10-25 の 28 日前(2026-09-27)の配信は数えず、翌日からは数える
    source_id = add_source(conn, "feed")
    ids = [add_item(conn, source_id, f"https://f/{n}", "2026-09-27T00:00:00Z") for n in range(10)]
    deliver(conn, digest_date, ids)
    report = source_health_report(conn, config(tmp_path), TODAY)
    assert ("「feed」0%" in report) is counted
