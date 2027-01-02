import gc
import hashlib
import inspect
import json
import logging
import re
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.config import (
    BudgetConfig,
    Config,
    DigConfig,
    FocusConfig,
    TelegramConfig,
    WeeklyConfig,
    XConfig,
    XSearchConfig,
)
from app.db import apply_migrations, connect
from app.delivery import poller_backlog
from app.delivery import surveys as surveys_module
from app.delivery.poller import TIMER_RETRY_S, _run_timers, poll_once, run_poller
from app.delivery.state import get_state, set_state
from app.delivery.surveys import (
    DIG_BACKLOG_BUTTON_ROWS,
    DIG_BACKLOG_READ_NOTE,
    STATE_BACKLOG_OLD_CURSOR,
    STATE_COST_CHECKED,
    STATE_FAILED_UPDATE_NOTIFIED,
    STATE_READ_CONFIRM_SENT,
    STATE_RUN_FAILURE_NOTIFIED,
    STATE_RUN_FAILURE_NOTIFIED_STAGES,
    STATE_SOURCE_REPORT_SENT,
    STATE_SURVEY_SENT,
    STATE_WATCHDOG_CHECKED,
    STATE_WATCHDOG_NOTIFIED,
    STATE_WEEKLY_SENT,
    BacklogButtons,
    backlog_keyboard,
    notify_run_failure,
    old_bulk_button,
    old_rows_count,
    on_backlog,
    pending_dig_items,
    pick_old_rows,
    q1_keyboard,
    q2_keyboard,
    read_confirm_keyboard,
    run_due_timers,
)
from app.delivery.telegram import DeliveryError
from app.jst import JST, today_jst
from tests.test_delivery import add_corrected_analysis, add_digest, add_item
from tests.test_poller import (
    CHAT_ID,
    NOW_UNSENT,
    OWNER_ID,
    FakeApi,
    FakeWorker,
    RedeliveringApi,
    _Stopped,
    make_callback_update,
    make_config,
    make_reply_update,
    saved_offset,
    stop_before_saving_offset,
)

logger = logging.getLogger("test-surveys")


def _add_failed_update(conn, update_id: int, kind: str, at: str) -> None:
    conn.execute(
        "INSERT INTO failed_updates (update_id, update_kind, error_class, failure_path, failed_at) "
        "VALUES (?, ?, 'ValueError', 'permanent', ?)",
        (update_id, kind, at),
    )


def test_failed_update_notice_groups_once_and_sends_next_day(conn, tmp_path) -> None:
    now = datetime(2026, 10, 20, 6, 0, tzinfo=JST)
    config = make_config(tmp_path)
    api = FakeApi()
    _add_failed_update(conn, 1, "callback_query", "2026-10-19T15:00:00Z")
    _add_failed_update(conn, 2, "message", "2026-10-19T16:30:00Z")
    run_due_timers(conn, config, api, logger, now)
    assert len(api.sent) == 1
    text = api.sent[0][1]
    assert "2 件" in text and "ボタン: 1 件" in text and "メッセージ: 1 件" in text
    assert "その他" not in text and "2026-10-20 00:00 JST" in text
    assert "2026-10-20 01:30 JST" in text and "runbook §19" in text
    assert "もう一度押し" in text and "もう一度送って" in text
    assert "秘密の本文" not in text
    notified = conn.execute(
        "SELECT count(*) FROM failed_updates WHERE notified_at IS NOT NULL"
    ).fetchone()[0]
    assert notified == 2
    assert get_state(conn, STATE_FAILED_UPDATE_NOTIFIED) == "2026-10-20"

    _add_failed_update(conn, 3, "message", "2026-10-20T00:00:00Z")
    run_due_timers(conn, config, api, logger, now)
    assert len(api.sent) == 1
    pending = conn.execute("SELECT notified_at FROM failed_updates WHERE update_id = 3").fetchone()[
        0
    ]
    assert pending is None

    run_due_timers(conn, config, api, logger, now + timedelta(days=1))
    assert len(api.sent) == 2
    assert "1 件" in api.sent[1][1] and "メッセージ" in api.sent[1][1]
    assert conn.execute("SELECT notified_at FROM failed_updates WHERE update_id = 3").fetchone()[0]


def test_failed_update_notice_retries_after_send_failure(conn, tmp_path) -> None:
    now = datetime(2026, 10, 20, 6, 0, tzinfo=JST)
    _add_failed_update(conn, 1, "other", "2026-10-19T15:00:00Z")

    class FailOnce(FakeApi):
        def __init__(self):
            super().__init__()
            self.attempts = 0

        def send_message(self, chat_id, text, *, reply_markup=None):
            self.attempts += 1
            if self.attempts == 1:
                raise DeliveryError("send failed")
            return super().send_message(chat_id, text, reply_markup=reply_markup)

    api = FailOnce()
    with pytest.raises(DeliveryError):
        run_due_timers(conn, make_config(tmp_path), api, logger, now)
    assert get_state(conn, STATE_FAILED_UPDATE_NOTIFIED) is None
    assert conn.execute("SELECT notified_at FROM failed_updates").fetchone()[0] is None
    run_due_timers(conn, make_config(tmp_path), api, logger, now)
    assert api.attempts == 2 and len(api.sent) == 1
    assert get_state(conn, STATE_FAILED_UPDATE_NOTIFIED) == "2026-10-20"


def test_failed_update_notice_marks_only_rows_in_message(conn, tmp_path) -> None:
    now = datetime(2026, 10, 20, 6, 0, tzinfo=JST)
    _add_failed_update(conn, 1, "message", "2026-10-19T15:00:00Z")

    class ArrivesDuringSend(FakeApi):
        def send_message(self, chat_id, text, *, reply_markup=None):
            _add_failed_update(conn, 2, "message", "2026-10-19T16:00:00Z")
            return super().send_message(chat_id, text, reply_markup=reply_markup)

    api = ArrivesDuringSend()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)
    assert "1 件" in api.sent[0][1]
    rows = conn.execute(
        "SELECT update_id, notified_at FROM failed_updates ORDER BY update_id"
    ).fetchall()
    assert rows[0]["notified_at"] is not None
    assert rows[1]["notified_at"] is None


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


def jst_now(hhmm: str = "21:30") -> datetime:
    hour, minute = map(int, hhmm.split(":"))
    return datetime.now(JST).replace(hour=hour, minute=minute, second=0, microsecond=0)


def add_dig_reaction(
    conn, item_id: int, signal_date: str, *, pressed_at: str | None = None
) -> None:
    """🔖 の reaction。signal_date は配信日。押した時刻 pressed_at(created_at の形)の既定は
    配信日の 12:00 JST(追い掛けの対象は押した日で選ぶ。GH#226)。"""
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date, created_at) "
        "VALUES ('reaction', ?, 'dig', ?, ?)",
        (item_id, signal_date, pressed_at or jst_to_created_at(signal_date, "12:00:00")),
    )


def jst_to_created_at(day: str, hms: str) -> str:
    """JST の日時を signals.created_at の形(UTC の ISO)に直す。"""
    moment = datetime.strptime(f"{day} {hms}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def silence_watchdog(conn) -> None:
    """当日 digest を配信済みにして watchdog を発火させない(夜アンケート単体の検証用)。"""
    digest_id = add_digest(conn, [])
    conn.execute("UPDATE digests SET delivery_status = 'sent' WHERE id = ?", (digest_id,))


# --- 内蔵タイマー: 夜アンケート ---


def test_survey_not_sent_before_time(conn, tmp_path) -> None:
    silence_watchdog(conn)
    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, jst_now("21:29"))
    assert api.sent == []
    assert get_state(conn, STATE_SURVEY_SENT) is None


def test_survey_sent_once_at_time(conn, tmp_path) -> None:
    silence_watchdog(conn)
    api = FakeApi()
    now = jst_now("21:30")
    config = make_config(tmp_path)

    run_due_timers(conn, config, api, logger, now)
    run_due_timers(conn, config, api, logger, now)  # 同日2回目は送らない

    # 夜アンケートの 2 問は送らない(GH#440 の 3 本目)。未消化一覧も追い掛けも無い夜は何も送らない
    assert api.sent == []
    assert get_state(conn, STATE_SURVEY_SENT) == now.strftime("%Y-%m-%d")


def test_evening_sends_the_backlog_without_the_two_questions(conn, tmp_path) -> None:
    silence_watchdog(conn)
    item_id = add_item(conn, "https://a/backlog", title="未読の記事")
    add_dig_reaction(conn, item_id, (jst_now("21:30") - timedelta(days=3)).strftime("%Y-%m-%d"))
    api = FakeApi()

    run_due_timers(conn, make_config(tmp_path), api, logger, jst_now("21:30"))

    texts = [t for _, t in api.sent]
    assert len(texts) == 1 and "未読の記事" in texts[0]
    assert not any("巡回した?" in t or "かかった時間" in t for t in texts)


def test_survey_callback_data_carries_date() -> None:
    # 2026-11-22 までに送った質問のボタンは今も受け付ける。盤面の形は変えない
    date_compact = "20261122"
    q1_buttons = q1_keyboard(date_compact)["inline_keyboard"][0]
    assert [b["callback_data"] for b in q1_buttons] == [
        f"q1:{date_compact}:y",
        f"q1:{date_compact}:n",
    ]
    q2_buttons = q2_keyboard(date_compact)["inline_keyboard"][0]
    assert [b["callback_data"] for b in q2_buttons] == [
        f"q2:{date_compact}:5",
        f"q2:{date_compact}:10",
        f"q2:{date_compact}:15",
        f"q2:{date_compact}:20",
        f"q2:{date_compact}:30",
    ]
    assert all(len(b["callback_data"].encode()) <= 64 for b in q1_buttons + q2_buttons)


def test_followup_sent_for_yesterdays_dig(conn, tmp_path) -> None:
    now = jst_now("21:30")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    dug = add_item(conn, "https://a/dug", title="深掘り対象 <X>")
    add_dig_reaction(conn, dug, yesterday)
    retapped = add_item(conn, "https://a/retap")  # dig 後に noise へ変更 → 対象外
    add_dig_reaction(conn, retapped, yesterday)
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('reaction', ?, 'noise', ?)",
        (retapped, yesterday),
    )
    answered = add_item(conn, "https://a/answered")  # followup_dig 記録済み → 対象外
    add_dig_reaction(conn, answered, yesterday)
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('followup_dig', ?, 'yes', ?)",
        (answered, yesterday),
    )

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    followup_texts = [t for _, t in api.sent if "深掘りした?" in t]
    assert len(followup_texts) == 1
    assert "深掘り対象 &lt;X&gt;" in followup_texts[0]  # HTML エスケープ済み


def test_followup_prefers_title_ja(conn, tmp_path) -> None:
    now = jst_now("21:30")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    silence_watchdog(conn)
    dug = add_item(conn, "https://a/en", title="English Title", title_ja="日本語の見出し")
    add_dig_reaction(conn, dug, yesterday)

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    followup = next(t for _, t in api.sent if "深掘りした?" in t)
    assert "日本語の見出し" in followup
    assert "English Title" not in followup


@pytest.mark.parametrize("by", ["time", "id"])
def test_evening_messages_use_the_latest_analysis(conn, tmp_path, by) -> None:
    # 直した分析があるときは、夜の一覧も追い掛けも直した題で示す(GH#857)
    now = jst_now("21:30")
    add_sent_watchdog_digest(conn, now)
    item = add_item(conn, "https://a/1", title_ja="直す前の題")
    add_corrected_analysis(conn, item, by=by)
    add_dig_reaction(conn, item, (now - timedelta(days=1)).strftime("%Y-%m-%d"))

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    backlog, followup = [t for _, t in api.sent]
    assert "まだ読んでいない記事" in backlog and "深掘りした?" in followup
    for text in (backlog, followup):
        assert "直した題" in text
        assert "直す前" not in text and "古い" not in text


def test_followup_links_to_canonical_url(conn, tmp_path) -> None:
    # GH#88: その場から対象を読みに行ける(タイトルが canonical_url へのリンク)
    now = jst_now("21:30")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    silence_watchdog(conn)
    dug = add_item(conn, "https://a/dug?x=1&y=2", title="対象記事")
    add_dig_reaction(conn, dug, yesterday)

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    followup = next(t for _, t in api.sent if "深掘りした?" in t)
    assert '<a href="https://a/dug?x=1&amp;y=2">対象記事</a>' in followup  # 属性エスケープ済み


def test_followup_targets_chosen_by_jst_date_dig_was_pressed(conn, tmp_path) -> None:
    # GH#226: 追い掛けの対象は 🔖 を押した日(created_at を JST に直した日付)で選ぶ。
    # 配信日(signal_date)では選ばない。回答の帰属は配信日のまま(KPI の意味は変えない)
    now = jst_now("21:30")
    today = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    two_days_ago = (now - timedelta(days=2)).strftime("%Y-%m-%d")
    older = (now - timedelta(days=5)).strftime("%Y-%m-%d")
    silence_watchdog(conn)
    # 過去の digest に昨日の 0:00 JST に付けた 🔖(UTC では前々日)→ 対象
    late = add_item(conn, "https://a/late", title="過去の配信に昨日🔖")
    add_dig_reaction(conn, late, older, pressed_at=jst_to_created_at(yesterday, "00:00:00"))
    # 昨日の digest に昨日の 23:59:59 JST に付けた 🔖 → 対象
    last = add_item(conn, "https://a/last", title="昨日の終わりに🔖")
    add_dig_reaction(conn, last, yesterday, pressed_at=jst_to_created_at(yesterday, "23:59:59"))
    # 昨日の digest に今日の 0:00 JST に付けた 🔖(UTC では昨日)→ 明日の夜の対象
    today_mark = add_item(conn, "https://a/today", title="今日🔖")
    add_dig_reaction(conn, today_mark, yesterday, pressed_at=jst_to_created_at(today, "00:00:00"))
    # 前々日に付けた 🔖 → 昨日の夜の対象で、今夜は送らない
    earlier = add_item(conn, "https://a/earlier", title="前々日🔖")
    add_dig_reaction(conn, earlier, older, pressed_at=jst_to_created_at(two_days_ago, "23:59:59"))

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    followups = [t for _, t in api.sent if "深掘りした?" in t]
    assert len(followups) == 2
    assert "過去の配信に昨日🔖" in followups[0]
    assert "昨日の終わりに🔖" in followups[1]

    answer = FakeApi([[make_callback_update(0, data=f"f:{late}:y")]])
    poll_once(conn, make_config(tmp_path), answer, logger)
    row = conn.execute("SELECT * FROM signals WHERE kind = 'followup_dig'").fetchone()
    assert (row["item_id"], row["value"], row["signal_date"]) == (late, "yes", older)


def test_followup_judges_latest_reaction_per_item(conn, tmp_path) -> None:
    # GH#226: 最新 reaction は配信日ごとでなく item ごとに決める(回答の記帳と同じ判定)。
    # 2 つの配信日に 🔖 がある item も 1 通だけ送り、最新が 🔖 でない item は送らない
    now = jst_now("21:30")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    older = (now - timedelta(days=4)).strftime("%Y-%m-%d")
    silence_watchdog(conn)
    twice = add_item(conn, "https://a/twice", title="2つの配信で🔖")
    add_dig_reaction(conn, twice, older, pressed_at=jst_to_created_at(yesterday, "09:00:00"))
    add_dig_reaction(conn, twice, yesterday, pressed_at=jst_to_created_at(yesterday, "10:00:00"))
    undone = add_item(conn, "https://a/undone", title="後の配信で👎")
    add_dig_reaction(conn, undone, older, pressed_at=jst_to_created_at(yesterday, "09:00:00"))
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date, created_at) "
        "VALUES ('reaction', ?, 'noise', ?, ?)",
        (undone, yesterday, jst_to_created_at(yesterday, "10:00:00")),
    )

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    followups = [t for _, t in api.sent if "深掘りした?" in t]
    assert len(followups) == 1
    assert "2つの配信で🔖" in followups[0]


def test_dig_backlog_list_sent_before_followups(conn, tmp_path) -> None:
    # GH#88: 未消化 🔖 の累計一覧を追い掛けの前に1通。「いいえ」回答済みは残し、
    # 「はい」(深掘り済み)と reaction 訂正済みは載せない。新しい 🔖 が上
    now = jst_now("21:30")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    older = (now - timedelta(days=3)).strftime("%Y-%m-%d")
    silence_watchdog(conn)

    not_dug_yet = add_item(conn, "https://a/not-dug", title="いいえ回答済み")
    add_dig_reaction(conn, not_dug_yet, older)
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('followup_dig', ?, 'no', ?)",
        (not_dug_yet, older),
    )
    done = add_item(conn, "https://a/done", title="深掘り済み")  # yes → 一覧に載せない
    add_dig_reaction(conn, done, older)
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('followup_dig', ?, 'yes', ?)",
        (done, older),
    )
    corrected = add_item(conn, "https://a/corrected", title="訂正済み")  # 最新が noise
    add_dig_reaction(conn, corrected, older)
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('reaction', ?, 'noise', ?)",
        (corrected, older),
    )
    fresh = add_item(conn, "https://a/fresh", title="昨日の🔖")
    add_dig_reaction(conn, fresh, yesterday)

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    texts = [t for _, t in api.sent]
    backlog = next(t for t in texts if "まだ読んでいない記事" in t)
    assert "(2件)" in backlog
    assert backlog.index("昨日の🔖") < backlog.index("いいえ回答済み")  # 新しい 🔖 が上
    assert "深掘り済み" not in backlog
    assert "訂正済み" not in backlog
    followup_index = next(i for i, t in enumerate(texts) if "深掘りした?" in t)
    assert texts.index(backlog) < followup_index  # 一覧は追い掛けより前


def test_evening_lists_show_an_overlong_url_as_plain_text(conn, tmp_path) -> None:
    # 上限(2,048 字)を超える URL の記事は、題名だけを出す。同じ 1 通の、ほかの記事のリンクは残る
    now = jst_now("21:30")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    silence_watchdog(conn)
    fits = "https://a/" + "f" * (2048 - len("https://a/"))
    over = "https://a/" + "o" * (2049 - len("https://a/"))
    for url, title in ((fits, "ちょうど"), (over, "長すぎる")):
        add_dig_reaction(conn, add_item(conn, url, title=title), yesterday)

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    texts = [t for _, t in api.sent]
    [backlog] = [t for t in texts if "まだ読んでいない記事" in t]
    assert f'<a href="{fits}">ちょうど</a>' in backlog
    assert "⚠️ 本文なし 長すぎる\n" in backlog
    followups = [t for t in texts if t.startswith("🔖 深掘りした?")]
    assert sorted(followups) == sorted(
        ["🔖 深掘りした?\n長すぎる", f'🔖 深掘りした?\n<a href="{fits}">ちょうど</a>']
    )


def test_dig_backlog_follows_latest_followup_answer(conn, tmp_path) -> None:
    # GH#195: 一覧から外すのは最新の followup_dig が yes のときだけ。追い掛けのボタンで
    # 「はい」→「いいえ」と訂正すると一覧に戻り、「いいえ」→「はい」で消える
    now = jst_now("21:30")
    older = (now - timedelta(days=3)).strftime("%Y-%m-%d")
    silence_watchdog(conn)
    back = add_item(conn, "https://a/back", title="はいからいいえへ")
    add_dig_reaction(conn, back, older)
    gone = add_item(conn, "https://a/gone", title="いいえからはいへ")
    add_dig_reaction(conn, gone, older)
    api = FakeApi(
        [
            [
                make_callback_update(0, update_id=1, data=f"f:{back}:y"),
                make_callback_update(0, update_id=2, data=f"f:{back}:n"),
                make_callback_update(0, update_id=3, data=f"f:{gone}:n"),
                make_callback_update(0, update_id=4, data=f"f:{gone}:y"),
            ]
        ]
    )
    poll_once(conn, make_config(tmp_path), api, logger)
    assert [a for a in api.answered if a[1] != "🔖 記録しました"] == []

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    backlog = next(t for _, t in api.sent if "まだ読んでいない記事" in t)
    assert "(1件)" in backlog
    assert "はいからいいえへ" in backlog
    assert "いいえからはいへ" not in backlog


def test_dig_backlog_latest_followup_by_created_at_then_id(conn) -> None:
    # GH#195: 最新の followup_dig は created_at の新しい行。同じ秒なら id の大きい行
    # (id の順だけでも、created_at の順だけでも決めない)
    def add_followups(item_id: int, rows: list[tuple[str, str]]) -> None:
        for value, created_at in rows:  # この順に INSERT する(後ほど id が大きい)
            conn.execute(
                "INSERT INTO signals (kind, item_id, value, signal_date, created_at) "
                "VALUES ('followup_dig', ?, ?, '2026-10-15', ?)",
                (item_id, value, created_at),
            )

    items = {}
    for name, rows in {
        "later_no": [("no", "2026-10-16T12:00:00Z"), ("yes", "2026-10-16T11:00:00Z")],
        "later_yes": [("yes", "2026-10-16T12:00:00Z"), ("no", "2026-10-16T11:00:00Z")],
        "same_sec_no": [("yes", "2026-10-16T12:00:00Z"), ("no", "2026-10-16T12:00:00Z")],
        "same_sec_yes": [("no", "2026-10-16T12:00:00Z"), ("yes", "2026-10-16T12:00:00Z")],
    }.items():
        items[name] = add_item(conn, f"https://a/{name}")
        add_dig_reaction(conn, items[name], "2026-10-15")
        add_followups(items[name], rows)

    pending = {row["item_id"] for row in pending_dig_items(conn)}

    assert pending == {items["later_no"], items["same_sec_no"]}


def test_dig_backlog_not_sent_when_empty(conn, tmp_path) -> None:
    # GH#88: 0件の日は一覧を送らない(followup_dig=yes 済みのみ → 未消化ゼロ)
    now = jst_now("21:30")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    silence_watchdog(conn)
    done = add_item(conn, "https://a/done")
    add_dig_reaction(conn, done, yesterday)
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('followup_dig', ?, 'yes', ?)",
        (done, yesterday),
    )

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    assert not any("まだ読んでいない記事" in t for _, t in api.sent)


def test_dig_backlog_caps_at_max_items(conn, tmp_path) -> None:
    # GH#88: 上限 15 件 + 「他 N 件」。可視テキストを 4096 字制限内に保つ
    now = jst_now("21:30")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    silence_watchdog(conn)
    for i in range(17):
        item = add_item(conn, f"https://a/many-{i}", title=f"記事{i}")
        add_dig_reaction(conn, item, yesterday)

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    backlog = next(t for _, t in api.sent if "まだ読んでいない記事" in t)
    assert "(17件)" in backlog
    assert backlog.count("<a href=") == 15
    assert "(他 2 件)" in backlog
    assert "🗂 古い記事" not in backlog  # 🔖 から 30 日を過ぎていない(GH#449)


# --- 内蔵タイマー: watchdog ---


def test_watchdog_notifies_when_digest_missing(conn, tmp_path) -> None:
    api = FakeApi()
    config = make_config(tmp_path)
    now = jst_now("07:15")

    run_due_timers(conn, config, api, logger, now)
    run_due_timers(conn, config, api, logger, now)  # 同一種別1日1通

    warnings = [t for _, t in api.sent if "watchdog" in t]
    assert len(warnings) == 1
    assert "未生成" in warnings[0]
    assert get_state(conn, STATE_WATCHDOG_NOTIFIED) == now.strftime("%Y-%m-%d")
    assert get_state(conn, STATE_WATCHDOG_CHECKED) == now.strftime("%Y-%m-%d")


def test_watchdog_notifies_when_digest_unsent(conn, tmp_path) -> None:
    add_digest(conn, [])  # delivery_status='pending'
    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, jst_now("07:15"))
    assert any("未配信" in t for _, t in api.sent)


def test_watchdog_unsent_tells_resend_by_date(conn, tmp_path) -> None:
    # 翌日の配信は当日分しか送らないので、日をまたいだときの送り直し方をその日の日付で添える
    # (GH#247)
    add_undelivered_digest(conn, [], WATCHDOG_DUE)
    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, WATCHDOG_DUE)
    ((_, text),) = api.sent
    assert "未配信" in text
    assert "`intel deliver --date 2026-10-20`" in text


def test_watchdog_silent_when_digest_sent(conn, tmp_path) -> None:
    digest_id = add_digest(conn, [])
    conn.execute("UPDATE digests SET delivery_status = 'sent' WHERE id = ?", (digest_id,))
    api = FakeApi()
    now = jst_now("07:15")
    run_due_timers(conn, make_config(tmp_path), api, logger, now)
    assert api.sent == []
    assert get_state(conn, STATE_WATCHDOG_NOTIFIED) is None  # 問題なし = 通知枠を消費しない
    assert get_state(conn, STATE_WATCHDOG_CHECKED) == now.strftime("%Y-%m-%d")


def test_month_cost_alert_is_sent_once_per_stage(conn, tmp_path) -> None:
    # 有料の呼び出しの合計が月の上限を超えそうなとき・超えたときに、1 回ずつ知らせる(GH#780)
    class FailingApi(FakeApi):
        def send_message(self, chat_id, text, *, reply_markup=None):
            raise DeliveryError("送信失敗")

    source = conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'cost')").lastrowid

    def spend(cost: float) -> None:
        conn.execute(
            "INSERT INTO collect_runs (source_id, status, estimated_cost_usd, started_at) "
            "VALUES (?, 'ok', ?, '2026-10-02T21:30:00Z')",
            (source, cost),
        )

    def morning(day: int, hhmm: str = "07:15", cap: float = 30, api=None) -> list[str]:
        api = api or FakeApi()
        set_state(conn, STATE_WATCHDOG_NOTIFIED, f"2026-10-{day:02}")
        hour, minute = map(int, hhmm.split(":"))
        config = replace(make_config(tmp_path), budget=BudgetConfig(monthly_cap_usd=cap))
        now = datetime(2026, 10, day, hour, minute, tzinfo=JST)
        run_due_timers(conn, config, api, logger, now)
        return [text for _, text in api.sent]

    spend(20)
    assert morning(12, "07:14") == []
    with pytest.raises(DeliveryError):
        morning(12, api=FailingApi())
    [text] = morning(12)  # 送れなかったら、次の周期に送り直す
    assert text.startswith("💰 10 月の費用が上限を超えそうです")
    assert "実績 $20.00(LLM $0.00 / X $20.00)" in text and "runbook §24" in text
    assert morning(12) == morning(13) == []
    assert "上限 $25.5" in morning(14, cap=25.5)[0]  # 上限を変えたら、もう一度知らせる
    assert morning(14) == []  # 見るのは 1 日 1 回
    assert morning(15) == []  # 上限を戻しても、同じ知らせは繰り返さない
    spend(20)
    assert "上限を超えました" in morning(16)[0]
    assert morning(17) == []


def test_month_cost_alert_keeps_the_month_when_resent_late(conn, tmp_path) -> None:
    # 11 月 1 日の朝(UTC では 10 月 31 日)に送れず、UTC でも 11 月になってから送り直す
    silence_watchdog(conn)
    set_state(conn, STATE_WATCHDOG_NOTIFIED, "2026-11-01")
    conn.execute(
        "INSERT INTO collect_runs (source_id, status, estimated_cost_usd, started_at) "
        "VALUES ((SELECT min(id) FROM sources), 'ok', 31, '2026-10-02T21:30:00Z')"
    )
    api = FakeApi()
    now = datetime(2026, 11, 1, 10, 0, tzinfo=JST)
    run_due_timers(conn, make_config(tmp_path), api, logger, now)
    [(_, text)] = api.sent
    assert text.startswith("💰 10 月の費用が上限を超えました")


def test_month_cost_alert_is_not_sent_after_the_date_changed(conn, tmp_path) -> None:
    # 前のタイマーの間に 11 月 2 日になったら、11 月 1 日の分(10 月の費用)を送らない
    silence_watchdog(conn)
    set_state(conn, STATE_WATCHDOG_NOTIFIED, "2026-11-01")
    conn.execute(
        "INSERT INTO collect_runs (source_id, status, estimated_cost_usd, started_at) "
        "VALUES ((SELECT min(id) FROM sources), 'ok', 40.0, '2026-10-20T21:30:00Z')"
    )
    api = FakeApi()
    now = datetime(2026, 11, 1, 7, 30, tzinfo=JST)  # UTC では 10 月 31 日
    config = make_config(tmp_path)
    run_due_timers(conn, config, api, logger, now, now_fn=lambda: now + timedelta(days=1))
    assert api.sent == []
    assert get_state(conn, STATE_COST_CHECKED) != "2026-11-01"
    run_due_timers(conn, config, api, logger, now, now_fn=lambda: now)
    assert len(api.sent) == 1


def test_month_cost_alert_reads_the_clock_when_it_checks(conn, tmp_path) -> None:
    # 周期の始まりは 8:59(UTC では 7 日)、前のタイマーの後は 9:01(UTC では 8 日)
    silence_watchdog(conn)
    set_state(conn, STATE_WATCHDOG_NOTIFIED, "2026-02-08")
    conn.execute(
        "INSERT INTO collect_runs (source_id, status, estimated_cost_usd, started_at) "
        "VALUES ((SELECT min(id) FROM sources), 'ok', 7.58, '2026-02-02T21:30:00Z')"
    )
    api = FakeApi()
    now = datetime(2026, 2, 8, 8, 59, tzinfo=JST)
    later = now + timedelta(minutes=2)
    run_due_timers(conn, make_config(tmp_path), api, logger, now, now_fn=lambda: later)
    assert api.sent == []


def test_month_cost_alert_counts_days_until_a_late_check(conn, tmp_path) -> None:
    # 2 月 8 日の 10:00 は、UTC でも 8 日。7 日で割ると、見込みが $30.32 になって早く知らせてしまう
    silence_watchdog(conn)
    set_state(conn, STATE_WATCHDOG_NOTIFIED, "2026-02-08")
    conn.execute(
        "INSERT INTO collect_runs (source_id, status, estimated_cost_usd, started_at) "
        "VALUES ((SELECT min(id) FROM sources), 'ok', 7.58, '2026-02-02T21:30:00Z')"
    )
    api = FakeApi()
    now = datetime(2026, 2, 8, 10, 0, tzinfo=JST)
    run_due_timers(conn, make_config(tmp_path), api, logger, now)
    assert api.sent == []


def test_watchdog_not_due_before_time(conn, tmp_path) -> None:
    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, jst_now("07:14"))
    assert api.sent == []


# --- 朝バッチ失敗通知 ---


def test_notify_run_failure_sends_only_for_new_stages_that_day(conn, tmp_path) -> None:
    api = FakeApi()
    config = make_config(tmp_path)
    # 送れたかを返す(材料不足のリプライ指定は、送れたときだけ外す。GH#337)
    assert notify_run_failure(conn, config, api, ["collect", "digest"], "01RUN", logger)
    assert not notify_run_failure(conn, config, api, ["collect"], "01RUN2", logger)
    assert notify_run_failure(
        conn,
        config,
        api,
        ["collect", "deliver"],
        "01RUN3",
        logger,
        deliver_date="2026-10-23",
        digest_held=True,
        digest_held_date=today_jst(),
    )
    assert not notify_run_failure(conn, config, api, ["deliver"], "01RUN4", logger)

    assert len(api.sent) == 2
    assert "collect, digest" in api.sent[0][1]
    assert "新しく失敗" not in api.sent[0][1]
    assert "intel run" in api.sent[0][1]
    assert "段: collect, deliver (新しく失敗: deliver)" in api.sent[1][1]
    assert "今日のダイジェストを作れませんでした" in api.sent[1][1]
    assert "`intel deliver --date 2026-10-23`" in api.sent[1][1]
    assert json.loads(get_state(conn, STATE_RUN_FAILURE_NOTIFIED_STAGES)) == {
        "date": today_jst(),
        "stages": ["collect", "deliver", "digest"],
    }
    assert "ダイジェストを作れませんでした" not in api.sent[0][1]


def test_notify_run_failure_resets_stages_next_day(conn, tmp_path, monkeypatch) -> None:
    day = ["2026-10-23"]
    monkeypatch.setattr("app.delivery.surveys.today_jst", lambda: day[0])
    api = FakeApi()
    config = make_config(tmp_path)
    assert notify_run_failure(conn, config, api, ["analyze"], "01RUN", logger)

    day[0] = "2026-10-24"
    assert notify_run_failure(conn, config, api, ["analyze"], "01RUN2", logger)
    assert len(api.sent) == 2
    assert "新しく失敗" not in api.sent[1][1]
    assert json.loads(get_state(conn, STATE_RUN_FAILURE_NOTIFIED_STAGES)) == {
        "date": "2026-10-24",
        "stages": ["analyze"],
    }


def test_notify_run_failure_keeps_legacy_day_suppressed(conn, tmp_path) -> None:
    set_state(conn, STATE_RUN_FAILURE_NOTIFIED, today_jst())
    api = FakeApi()
    assert not notify_run_failure(conn, make_config(tmp_path), api, ["deliver"], "01RUN", logger)
    assert api.sent == []
    assert get_state(conn, STATE_RUN_FAILURE_NOTIFIED_STAGES) is None


def test_notify_run_failure_tells_resend_by_date_of_failed_delivery(
    conn, tmp_path, monkeypatch
) -> None:
    # 配信の段が失敗した日は、日をまたいだら日付を指定して送り直せることを添える(GH#247)。
    # 日付は送ろうとした digest のもの。通知までに 0 時を越えても、通知の時点の日付にしない
    monkeypatch.setattr("app.delivery.surveys.today_jst", lambda: "2026-10-24")
    api = FakeApi()
    notify_run_failure(
        conn,
        make_config(tmp_path),
        api,
        ["deliver"],
        "01RUN",
        logger,
        deliver_date="2026-10-23",
    )

    ((_, text),) = api.sent
    assert "`intel run` で再走してください" in text
    assert "`intel deliver --date 2026-10-23`" in text


@pytest.mark.parametrize(
    ("failures", "deliver_date"),
    [
        (["digest", "export", "deliver"], None),  # 送る digest を引けなかった
        (["dig"], "2026-10-23"),  # 配信は届いた
    ],
)
def test_notify_run_failure_omits_resend_by_date_unless_delivery_failed(
    conn, tmp_path, failures, deliver_date
) -> None:
    api = FakeApi()
    notify_run_failure(
        conn, make_config(tmp_path), api, failures, "01RUN", logger, deliver_date=deliver_date
    )

    ((_, text),) = api.sent
    assert "`intel run` で再走してください" in text
    assert "intel deliver" not in text


def test_notify_run_failure_tells_same_day_rerun_when_digest_held(conn, tmp_path) -> None:
    # 分析の障害で当日の digest を確定しなかった日は、同じ 1 通で同じ日の再走で届くことを知らせる
    # (GH#191)。別の通知は足さず、同一種別 1 日 1 通の枠も同じ
    api = FakeApi()
    config = make_config(tmp_path)
    today = today_jst()
    notify_run_failure(
        conn,
        config,
        api,
        ["analyze"],
        "01RUN",
        logger,
        digest_held=True,
        digest_held_date=today,
    )
    notify_run_failure(
        conn,
        config,
        api,
        ["analyze"],
        "01RUN2",
        logger,
        digest_held=True,
        digest_held_date=today,
    )

    ((_, text),) = api.sent
    assert text == (
        "⚠️ 朝バッチ失敗(段: analyze / run_id=01RUN)。"
        "分析の障害で今日のダイジェストを作れませんでした。"
        "復旧したら今日のうちに `intel run` で再走すれば届きます"
    )


def test_notify_run_failure_uses_today_when_held_date_missing(conn, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.delivery.surveys.today_jst", lambda: "2026-10-26")
    api = FakeApi()

    assert notify_run_failure(
        conn,
        make_config(tmp_path),
        api,
        ["analyze"],
        "01RUN",
        logger,
        digest_held=True,
    )

    ((_, text),) = api.sent
    assert text == (
        "⚠️ 朝バッチ失敗(段: analyze / run_id=01RUN)。"
        "分析の障害で今日のダイジェストを作れませんでした。"
        "復旧したら今日のうちに `intel run` で再走すれば届きます"
    )


def test_notify_run_failure_explains_held_digest_after_midnight(
    conn, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr("app.delivery.surveys.today_jst", lambda: "2026-10-26")
    api = FakeApi()

    notify_run_failure(
        conn,
        make_config(tmp_path),
        api,
        ["analyze", "deliver"],
        "01RUN",
        logger,
        digest_held=True,
        digest_held_date="2026-10-25",
        deliver_date="2026-10-25",
    )

    ((_, text),) = api.sent
    assert "2026-10-25 のダイジェストは保留したままで" in text
    assert "日をまたいだので再走では作れません" in text
    assert "今日の分は今日の `intel run` で届きます" in text
    assert "今日のうちに `intel run` で再走すれば届きます" not in text
    assert "`intel deliver --date 2026-10-25`" in text


def test_notify_run_failure_swallows_send_error(conn, tmp_path) -> None:
    class FailingApi(FakeApi):
        def send_message(self, chat_id, text, *, reply_markup=None):
            raise DeliveryError("送信失敗")

    assert not notify_run_failure(
        conn, make_config(tmp_path), FailingApi(), ["deliver"], "01RUN", logger
    )  # 例外が漏れず、送れなかったと返す(GH#337)
    # 送信できなかった日は通知枠を消費しない(次の再走で再通知できる)
    assert get_state(conn, STATE_RUN_FAILURE_NOTIFIED_STAGES) is None
    api = FakeApi()
    assert notify_run_failure(conn, make_config(tmp_path), api, ["deliver"], "01RUN2", logger)
    assert len(api.sent) == 1


def test_notify_run_failure_retries_new_stage_after_send_error(conn, tmp_path) -> None:
    class FailingApi(FakeApi):
        def send_message(self, chat_id, text, *, reply_markup=None):
            raise DeliveryError("送信失敗")

    config = make_config(tmp_path)
    api = FakeApi()
    assert notify_run_failure(conn, config, api, ["collect"], "01RUN", logger)
    assert not notify_run_failure(conn, config, FailingApi(), ["deliver"], "01RUN2", logger)
    assert json.loads(get_state(conn, STATE_RUN_FAILURE_NOTIFIED_STAGES))["stages"] == ["collect"]
    assert notify_run_failure(conn, config, api, ["deliver"], "01RUN3", logger)
    assert len(api.sent) == 2


def test_watchdog_retries_after_send_failure(conn, tmp_path) -> None:
    class FailOnceApi(FakeApi):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def send_message(self, chat_id, text, *, reply_markup=None):
            self.calls += 1
            if self.calls == 1:
                raise DeliveryError("送信失敗")
            return super().send_message(chat_id, text, reply_markup=reply_markup)

    api = FailOnceApi()
    config = make_config(tmp_path)
    with pytest.raises(DeliveryError):
        run_due_timers(conn, config, api, logger, jst_now("07:15"))
    assert get_state(conn, STATE_WATCHDOG_NOTIFIED) is None  # 枠を消費しない
    assert get_state(conn, STATE_WATCHDOG_CHECKED) is None

    run_due_timers(conn, config, api, logger, jst_now("07:16"))  # 次周期で成功
    assert len(api.sent) == 1
    assert get_state(conn, STATE_WATCHDOG_NOTIFIED) is not None


def test_watchdog_reports_unsent_day_after_failed_notice_only_once(conn, tmp_path) -> None:
    yesterday = WATCHDOG_DUE
    today = yesterday + timedelta(days=1)
    tomorrow = today + timedelta(days=1)
    add_undelivered_digest(conn, [], yesterday)
    set_state(conn, STATE_WATCHDOG_CHECKED, "2026-10-19")

    class FailOnceApi(FakeApi):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def send_message(self, chat_id, text, *, reply_markup=None):
            self.calls += 1
            if self.calls == 1:
                raise DeliveryError("送信失敗")
            return super().send_message(chat_id, text, reply_markup=reply_markup)

    api = FailOnceApi()
    config = make_config(tmp_path)
    with pytest.raises(DeliveryError):
        run_due_timers(conn, config, api, logger, yesterday)
    assert get_state(conn, STATE_WATCHDOG_CHECKED) == "2026-10-19"

    add_sent_watchdog_digest(conn, today)
    run_due_timers(conn, config, api, logger, today)
    ((_, text),) = api.sent
    assert "2026-10-20 のダイジェストが未配信" in text
    assert "intel deliver --date 2026-10-20" in text
    assert get_state(conn, STATE_WATCHDOG_CHECKED) == "2026-10-21"
    assert get_state(conn, STATE_WATCHDOG_NOTIFIED) == "2026-10-21"
    run_due_timers(conn, config, api, logger, today)
    add_sent_watchdog_digest(conn, tomorrow)
    run_due_timers(conn, config, api, logger, tomorrow)
    assert len(api.sent) == 1


def test_watchdog_does_not_repeat_day_after_successful_notice(conn, tmp_path) -> None:
    today = WATCHDOG_DUE + timedelta(days=1)
    add_undelivered_digest(conn, [], WATCHDOG_DUE)
    api = FakeApi()
    config = make_config(tmp_path)
    run_due_timers(conn, config, api, logger, WATCHDOG_DUE)
    add_sent_watchdog_digest(conn, today)
    run_due_timers(conn, config, api, logger, today)
    assert len(api.sent) == 1
    assert get_state(conn, STATE_WATCHDOG_CHECKED) == "2026-10-21"


def test_watchdog_reports_missing_intermediate_day(conn, tmp_path) -> None:
    today = WATCHDOG_DUE + timedelta(days=1)
    set_state(conn, STATE_WATCHDOG_CHECKED, "2026-10-18")
    add_sent_watchdog_digest(conn, today)
    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, today)
    ((_, text),) = api.sent
    assert "2026-10-19 のダイジェストは作られていません" in text
    assert "2026-10-20 のダイジェストは作られていません" in text
    assert text.index("2026-10-19") < text.index("2026-10-20")
    assert "今朝のダイジェスト" not in text


def test_watchdog_limits_intermediate_days_to_seven(conn, tmp_path) -> None:
    today = WATCHDOG_DUE
    set_state(conn, STATE_WATCHDOG_CHECKED, "2026-10-10")
    for days_ago in range(1, 7):
        add_sent_watchdog_digest(conn, today - timedelta(days=days_ago))
    add_sent_watchdog_digest(conn, today)
    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, today)
    ((_, text),) = api.sent
    assert "2026-10-13 のダイジェストは作られていません" in text
    assert "2026-10-12 のダイジェスト" not in text
    assert "7 日より前の未確認の日が 2 日" in text
    assert "runbook §16" in text


def test_watchdog_without_checked_state_starts_with_today(conn, tmp_path) -> None:
    add_undelivered_digest(conn, [], WATCHDOG_DUE - timedelta(days=1))
    add_sent_watchdog_digest(conn, WATCHDOG_DUE)
    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, WATCHDOG_DUE)
    assert api.sent == []
    assert get_state(conn, STATE_WATCHDOG_CHECKED) == "2026-10-20"


def test_watchdog_advances_checked_day_when_all_digests_sent(conn, tmp_path) -> None:
    set_state(conn, STATE_WATCHDOG_CHECKED, "2026-10-18")
    for days_ago in (2, 1, 0):
        add_sent_watchdog_digest(conn, WATCHDOG_DUE - timedelta(days=days_ago))
    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, WATCHDOG_DUE)
    assert api.sent == []
    assert get_state(conn, STATE_WATCHDOG_CHECKED) == "2026-10-20"
    assert get_state(conn, STATE_WATCHDOG_NOTIFIED) is None


# --- watchdog: X ソースの連続失敗(GH#124 / 設計 02 §2) ---

X_400 = "FatalError: X が HTTP 400: https://api.twitter.com/2/tweets/search/recent"


def add_source(
    conn, type_: str, name: str, failures: int, *, enabled: int = 1, error: str = X_400
) -> None:
    conn.execute(
        "INSERT INTO sources (type, name, enabled, consecutive_failures, last_error) "
        "VALUES (?, ?, ?, ?, ?)",
        (type_, name, enabled, failures, error),
    )


def x_config(tmp_path: Path, *, enabled: bool = True) -> Config:
    return replace(make_config(tmp_path), x=XConfig(enabled=enabled))


def test_watchdog_notifies_x_source_failing_three_times(conn, tmp_path) -> None:
    silence_watchdog(conn)
    add_source(conn, "x", "x:search", 3)
    api = FakeApi()
    config = x_config(tmp_path)
    now = jst_now("07:15")

    run_due_timers(conn, config, api, logger, now)
    run_due_timers(conn, config, api, logger, now)  # 同一種別1日1通

    assert len(api.sent) == 1
    text = api.sent[0][1]
    assert "「x:search」が 3 回連続で失敗" in text
    assert "HTTP 400" in text
    assert "sources.enabled=0" in text
    assert "intel run" not in text  # 再走では直らない問題に再走を勧めない
    assert get_state(conn, STATE_WATCHDOG_NOTIFIED) == now.strftime("%Y-%m-%d")


@pytest.mark.parametrize(
    ("type_", "failures", "enabled", "x_enabled"),
    [
        ("x", 2, 1, True),  # しきい値未満
        ("x", 9, 0, True),  # 人が止めたソース
        ("x", 9, 1, False),  # X ごと止めている間は回数が進まない(古い回数で鳴らさない)
        ("rss", 30, 1, True),  # RSS は doctor #14 のみ(設計 02 §3)
    ],
)
def test_watchdog_silent_for_sources_not_to_alert(
    conn, tmp_path, type_, failures, enabled, x_enabled
) -> None:
    silence_watchdog(conn)
    add_source(conn, type_, "src", failures, enabled=enabled)
    api = FakeApi()
    run_due_timers(conn, x_config(tmp_path, enabled=x_enabled), api, logger, jst_now("07:15"))
    assert api.sent == []
    assert get_state(conn, STATE_WATCHDOG_NOTIFIED) is None  # 問題なし = 通知枠を消費しない


def test_watchdog_combines_digest_and_source_problems(conn, tmp_path) -> None:
    add_source(conn, "x", "x:home", 4)
    add_source(conn, "x", "x:search", 5)
    api = FakeApi()  # digest 未生成
    run_due_timers(conn, x_config(tmp_path), api, logger, jst_now("07:15"))

    assert len(api.sent) == 1  # 同一種別1日1通 = 1通にまとめる
    lines = api.sent[0][1].split("\n")
    assert len(lines) == 3
    assert "未生成" in lines[0] and "intel run" in lines[0]
    assert "「x:home」が 4 回" in lines[1]
    assert "「x:search」が 5 回" in lines[2]


def test_watchdog_combines_zero_yield_with_digest_and_x_failure(conn, tmp_path) -> None:
    now = WATCHDOG_DUE
    source_id = conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'daily<&')").lastrowid
    for offset in range(3, 31):
        day = now - timedelta(days=offset)
        at = day.replace(hour=0, minute=0).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            "INSERT INTO collect_runs (source_id, started_at, status) VALUES (?, ?, 'ok')",
            (source_id, at),
        )
        conn.execute(
            "INSERT INTO items (source_id, url, canonical_url, content_hash, fetched_at) "
            "VALUES (?, ?, ?, 'hash', ?)",
            (source_id, f"https://example.test/{offset}", f"https://example.test/{offset}", at),
        )
    for offset in range(3):
        day = now - timedelta(days=offset)
        at = day.replace(hour=0, minute=0).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            "INSERT INTO collect_runs (source_id, started_at, status) VALUES (?, ?, 'ok')",
            (source_id, at),
        )
    add_source(conn, "x", "x:search", 3)
    set_state(conn, STATE_WATCHDOG_CHECKED, (now - timedelta(days=2)).strftime("%Y-%m-%d"))
    add_undelivered_digest(conn, [], now - timedelta(days=1))
    api = FakeApi()

    run_due_timers(conn, x_config(tmp_path), api, logger, now)
    run_due_timers(conn, x_config(tmp_path), api, logger, now)

    assert len(api.sent) == 1
    text = api.sent[0][1]
    assert "のダイジェストが未配信" in text
    assert "今朝のダイジェストが未生成" in text
    assert "「x:search」が 3 回連続で失敗" in text
    assert "「daily&lt;&amp;」に 3 日続けて新しい記事が入っていない" in text
    assert "sources.enabled=0" in text and "runbook §12" in text


def test_watchdog_skips_zero_yield_x_when_x_disabled(conn, tmp_path) -> None:
    now = WATCHDOG_DUE
    source_id = conn.execute("INSERT INTO sources (type, name) VALUES ('x', 'x:daily')").lastrowid
    for offset in range(24):
        day = now - timedelta(days=offset)
        at = day.replace(hour=0, minute=0).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            "INSERT INTO collect_runs (source_id, started_at, status, api_reads) "
            "VALUES (?, ?, 'ok', 1)",
            (source_id, at),
        )
        if offset >= 3:
            conn.execute(
                "INSERT INTO items (source_id, url, canonical_url, content_hash, fetched_at) "
                "VALUES (?, ?, ?, 'hash', ?)",
                (
                    source_id,
                    f"https://example.test/x/{offset}",
                    f"https://example.test/x/{offset}",
                    at,
                ),
            )
    add_sent_watchdog_digest(conn, now)
    api = FakeApi()

    run_due_timers(conn, x_config(tmp_path, enabled=False), api, logger, now)

    assert api.sent == []


def add_backup_record(conn, value: str | bytes) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO telegram_state (key, value) "
        "VALUES ('backup_last_ok_at', CAST(? AS TEXT))",
        (value,),
    )


def test_watchdog_tells_stale_backup_once_a_day_until_it_recovers(conn, tmp_path) -> None:
    # 配信の後で朝バッチが止まると、ダイジェストは届くのにバックアップが増えない(GH#751)
    config = make_config(tmp_path)
    api = FakeApi()
    now = WATCHDOG_DUE
    for days in range(3):
        add_sent_watchdog_digest(conn, now + timedelta(days=days))
    ok_at = (now - timedelta(hours=49)).astimezone(UTC)
    add_backup_record(conn, ok_at.isoformat())

    run_due_timers(conn, config, api, logger, now)
    run_due_timers(conn, config, api, logger, now)
    ((_, text),) = api.sent
    assert text.startswith("⚠️ watchdog: バックアップが止まっています。")
    assert "最後に成功したのは 2026-10-18 06:15 です" in text and "runbook §7" in text
    assert text.count("\n") == 0

    run_due_timers(conn, config, api, logger, now + timedelta(days=1))  # 直るまで毎朝
    assert len(api.sent) == 2
    add_backup_record(conn, (now + timedelta(days=1, hours=23)).astimezone(UTC).isoformat())
    run_due_timers(conn, config, api, logger, now + timedelta(days=2))
    assert len(api.sent) == 2


@pytest.mark.parametrize("hours", [24, 48, None], ids=["1 回抜けた", "48 時間", "記録なし"])
def test_watchdog_silent_while_backup_is_recent_or_unrecorded(conn, tmp_path, hours) -> None:
    add_sent_watchdog_digest(conn, WATCHDOG_DUE)
    if hours is not None:
        add_backup_record(conn, (WATCHDOG_DUE - timedelta(hours=hours)).isoformat())
    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, WATCHDOG_DUE)
    assert api.sent == []


@pytest.mark.parametrize("value", ["壊れた値", "", "2026-10-01T00:00:00", b"\xff"])
def test_watchdog_tells_missing_digest_even_if_backup_record_is_broken(
    conn, tmp_path, value: str | bytes
) -> None:
    # 記録の値で例外になると、watchdog ごと失敗して「未生成」も届かなくなる
    add_backup_record(conn, value)
    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, WATCHDOG_DUE)
    ((_, text),) = api.sent
    assert "未生成" in text and "バックアップ" not in text


def test_watchdog_keeps_backup_line_when_source_lines_are_cut(conn, tmp_path) -> None:
    add_backup_record(conn, (WATCHDOG_DUE - timedelta(days=3)).isoformat())
    for i in range(40):
        add_source(conn, "x", f"x:{i}-" + "n" * 100, 3, error="e" * 300)
    api = FakeApi()
    run_due_timers(conn, x_config(tmp_path), api, logger, WATCHDOG_DUE)
    text = api.sent[0][1]
    assert text.endswith("…")
    assert "未生成" in text and "バックアップが止まっています" in text


def test_watchdog_escapes_and_truncates_source_error(conn, tmp_path) -> None:
    silence_watchdog(conn)
    add_source(conn, "x", "x:<home>", 3, error="E: <b>" + "x" * 500)
    api = FakeApi()
    run_due_timers(conn, x_config(tmp_path), api, logger, jst_now("07:15"))

    text = api.sent[0][1]
    assert "<b>" not in text and "&lt;b&gt;" in text  # parse_mode=HTML で壊れない
    assert "「x:&lt;home&gt;」" in text
    assert "x" * 200 not in text and "…" in text


def test_watchdog_keeps_one_line_per_source(conn, tmp_path) -> None:
    silence_watchdog(conn)
    add_source(conn, "x", "x:\nsearch", 3, error="FatalError: first\nsecond")
    api = FakeApi()
    run_due_timers(conn, x_config(tmp_path), api, logger, jst_now("07:15"))

    assert api.sent[0][1].count("\n") == 0  # 例外の文言が複数行でも 1 件 1 行
    assert "「x: search」" in api.sent[0][1] and "first second" in api.sent[0][1]


def test_watchdog_message_stays_within_telegram_limit(conn, tmp_path) -> None:
    # 4096 字を超えると試し直すたびに送信が失敗し、watchdog が届かない
    silence_watchdog(conn)
    for i in range(40):
        add_source(conn, "x", f"x:{i}-" + "n" * 100, 3, error="e" * 300)
    api = FakeApi()
    run_due_timers(conn, x_config(tmp_path), api, logger, jst_now("07:15"))

    assert len(api.sent[0][1]) <= 4000
    assert api.sent[0][1].endswith("…")


def test_watchdog_repeats_source_alert_next_morning(conn, tmp_path) -> None:
    # 「直すか止めるまで毎朝通知」: 翌朝は再送し、同じ朝の再実行では増やさない
    add_source(conn, "x", "x:search", 3)
    api = FakeApi()
    config = x_config(tmp_path)
    today = jst_now("07:15")

    run_due_timers(conn, config, api, logger, today - timedelta(days=1))
    run_due_timers(conn, config, api, logger, today)
    run_due_timers(conn, config, api, logger, today)

    assert len(api.sent) == 2
    assert all("「x:search」が 3 回" in text for _, text in api.sent)
    assert get_state(conn, STATE_WATCHDOG_NOTIFIED) == today.strftime("%Y-%m-%d")


# --- callback: 夜アンケート回答(q1/q2) ---


# --- 週 1 回のソースの健康診断(GH#150) ---

SUNDAY = datetime(2026, 10, 25, 21, 30, tzinfo=JST)


def only_source_report_due(conn, monkeypatch, now: datetime) -> None:
    """曜日を日曜に戻し、同じ時刻に動く夜アンケート・watchdog は送信済みにする。"""
    from app import source_health

    monkeypatch.setattr(source_health, "REPORT_WEEKDAY", 6)
    day = now.strftime("%Y-%m-%d")
    set_state(conn, STATE_SURVEY_SENT, day)
    set_state(conn, STATE_WATCHDOG_NOTIFIED, day)
    set_state(conn, STATE_COST_CHECKED, day)


def test_source_report_sent_once_on_sunday_evening(conn, tmp_path, monkeypatch) -> None:
    only_source_report_due(conn, monkeypatch, SUNDAY)
    api = FakeApi()
    config = make_config(tmp_path)

    run_due_timers(conn, config, api, logger, SUNDAY)
    run_due_timers(conn, config, api, logger, SUNDAY + timedelta(minutes=1))  # 同じ日は 1 通

    assert len(api.sent) == 1
    assert "🩺 ソースの健康診断" in api.sent[0][1]
    assert get_state(conn, STATE_SOURCE_REPORT_SENT) == "2026-10-25"


@pytest.mark.parametrize("sunday_checks", [0, 1, 2, 3])
def test_weekly_timers_recheck_day_before_each_send(
    conn, tmp_path, monkeypatch, sunday_checks
) -> None:
    only_source_report_due(conn, monkeypatch, SUNDAY)
    add_note(conn, add_bookmarked(conn, "https://c/weekly", "2026-10-24T00:00:00Z"))
    config = replace(make_config(tmp_path), weekly=WeeklyConfig(enabled=True))
    api = FakeApi()

    def send_weekly(*args):
        api.send_message(CHAT_ID, "週の仮説の問い")
        return True

    monkeypatch.setattr("app.delivery.surveys.send_weekly_questions", send_weekly)
    checks = 0

    def now_fn():
        nonlocal checks
        checks += 1
        return SUNDAY if checks <= sunday_checks else SUNDAY + timedelta(hours=3)

    run_due_timers(conn, config, api, logger, SUNDAY, now_fn=now_fn)

    assert checks == 3
    assert len(api.sent) == sunday_checks
    assert get_state(conn, STATE_SOURCE_REPORT_SENT) == (
        "2026-10-25" if sunday_checks >= 1 else None
    )
    assert get_state(conn, STATE_READ_CONFIRM_SENT) == (
        "2026-10-25" if sunday_checks >= 2 else None
    )
    assert get_state(conn, STATE_WEEKLY_SENT) == ("2026-10-25" if sunday_checks >= 3 else None)


@pytest.mark.parametrize(
    "now",
    [SUNDAY - timedelta(minutes=1), SUNDAY - timedelta(days=1), SUNDAY + timedelta(days=1)],
    ids=["before-time", "saturday", "monday"],
)
def test_source_report_not_sent_other_times(conn, tmp_path, monkeypatch, now) -> None:
    only_source_report_due(conn, monkeypatch, now)
    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)
    assert api.sent == []
    assert get_state(conn, STATE_SOURCE_REPORT_SENT) is None


def test_source_report_retried_after_send_failure(conn, tmp_path, monkeypatch) -> None:
    only_source_report_due(conn, monkeypatch, SUNDAY)

    class FailOnceApi(FakeApi):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def send_message(self, chat_id, text, *, reply_markup=None):
            self.calls += 1
            if self.calls == 1:
                raise DeliveryError("送信失敗")
            return super().send_message(chat_id, text, reply_markup=reply_markup)

    api = FailOnceApi()
    config = make_config(tmp_path)
    with pytest.raises(DeliveryError):
        run_due_timers(conn, config, api, logger, SUNDAY)
    assert get_state(conn, STATE_SOURCE_REPORT_SENT) is None  # 届くまで再試行する

    run_due_timers(conn, config, api, logger, SUNDAY + timedelta(minutes=1))
    assert len(api.sent) == 1
    assert get_state(conn, STATE_SOURCE_REPORT_SENT) == "2026-10-25"


def test_source_report_escapes_external_strings(conn, tmp_path, monkeypatch) -> None:
    # 外部由来の文字列(ソース名・エラー・移転先)で parse_mode=HTML の送信を壊さない
    only_source_report_due(conn, monkeypatch, SUNDAY)
    conn.execute(
        "INSERT INTO sources (type, name, moved_url) VALUES ('rss', 'feed<&>', ?)",
        ("https://n.example/feed?a=1&b=<2>",),
    )
    add_source(conn, "rss", "r<x>", 1, error="E: <b>&")
    api = FakeApi()

    run_due_timers(conn, make_config(tmp_path), api, logger, SUNDAY)

    text = api.sent[0][1]
    assert "<b>" not in text and "&lt;b&gt;&amp;" in text
    assert "「r&lt;x&gt;」" in text
    assert "「feed&lt;&amp;&gt;」" in text and "a=1&amp;b=&lt;2&gt;" in text


def test_source_report_stays_within_telegram_limit(conn, tmp_path, monkeypatch) -> None:
    # 長い週も 1 通に収め、省略件数と判断の案内を残す
    only_source_report_due(conn, monkeypatch, SUNDAY)
    for i in range(40):
        add_source(conn, "rss", f"r{i}<" + "n" * 100, 1, error="E: <b>&" + "e" * 300)
    api = FakeApi()

    run_due_timers(conn, make_config(tmp_path), api, logger, SUNDAY)

    assert len(api.sent) == 1
    text = api.sent[0][1]
    assert len(text.encode("utf-16-le")) // 2 <= 4000
    assert text.startswith("🩺 ソースの健康診断(週 1 回)")
    assert re.search(
        r"^…ほか \d+ 件\(省いた。DB の sources・collect_runs・x_signal_runs で確かめる\)$",
        text,
        re.MULTILINE,
    )
    assert text.endswith(
        "止める・URL を直すかはあなたが決めます(自動では変えません。手順は runbook §12)"
    )


def test_q1_answer_recorded_with_date_attribution(conn, tmp_path) -> None:
    now = datetime.now(JST)  # 日付は1回だけ取る(深夜跨ぎで date_compact とずれない)
    date_compact = now.strftime("%Y%m%d")
    update = make_callback_update(0, data=f"q1:{date_compact}:y")
    api = FakeApi([[update]])

    poll_once(conn, make_config(tmp_path), api, logger)

    row = conn.execute("SELECT * FROM signals").fetchone()
    assert (row["kind"], row["value"], row["item_id"]) == ("survey_patrol", "yes", None)
    assert row["signal_date"] == now.strftime("%Y-%m-%d")
    assert api.answered == [("cb1", "📝 記録しました")]
    _, _, markup = api.edited[0]
    assert "はい ✓" in json.dumps(markup, ensure_ascii=False)


def test_q2_answer_recorded(conn, tmp_path) -> None:
    date_compact = datetime.now(JST).strftime("%Y%m%d")
    update = make_callback_update(0, data=f"q2:{date_compact}:15")
    api = FakeApi([[update]])

    poll_once(conn, make_config(tmp_path), api, logger)

    row = conn.execute("SELECT * FROM signals").fetchone()
    assert (row["kind"], row["value"]) == ("survey_read_min", "15")


def test_expired_survey_answer_discarded(conn, tmp_path) -> None:
    old = (datetime.now(JST) - timedelta(days=10)).strftime("%Y%m%d")
    update = make_callback_update(0, data=f"q1:{old}:y")
    api = FakeApi([[update]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 0
    assert api.answered == [("cb1", "⚠️ 回答期限(翌日12:00)を過ぎています")]


@pytest.mark.parametrize(
    "bad_data",
    [
        "q1:20261399:y",  # 実在しない日付
        "q1:2026070:y",  # 桁不足
        "q2:20260707:7",  # 5択にない分数
        "q1:20260707:x",  # 不明 code
    ],
)
def test_malformed_survey_callback_discarded(conn, tmp_path, bad_data) -> None:
    api = FakeApi([[make_callback_update(0, data=bad_data)]])
    poll_once(conn, make_config(tmp_path), api, logger)
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 0
    assert api.answered == [("cb1", None)]


# --- callback: 🔖追い掛け回答(f) ---


def test_followup_answer_attributed_to_dig_date(conn, tmp_path) -> None:
    item = add_item(conn, "https://a/1")
    dig_date = (datetime.now(JST) - timedelta(days=1)).strftime("%Y-%m-%d")
    add_dig_reaction(conn, item, dig_date)
    api = FakeApi([[make_callback_update(0, data=f"f:{item}:y")]])

    poll_once(conn, make_config(tmp_path), api, logger)

    row = conn.execute("SELECT * FROM signals WHERE kind = 'followup_dig'").fetchone()
    assert (row["item_id"], row["value"]) == (item, "yes")
    assert row["signal_date"] == dig_date  # 🔖 の reaction と同じ配信日に帰属(設計 01 §7)
    assert api.answered == [("cb1", "🔖 記録しました")]
    _, _, markup = api.edited[0]
    assert "はい ✓" in json.dumps(markup, ensure_ascii=False)


def test_followup_without_dig_rejected(conn, tmp_path) -> None:
    item = add_item(conn, "https://a/1")  # 🔖 なし
    api = FakeApi([[make_callback_update(0, data=f"f:{item}:n")]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 0
    assert api.answered == [
        ("cb1", "今は 🔖 の付いた記事ではありません。記事の反応ボタンで 🔖 を付け直せます")
    ]
    assert len(api.answered[0][1]) <= 200


def test_followup_after_dig_corrected_to_noise_rejected(conn, tmp_path) -> None:
    # 追い掛け送信後に digest ボタンで dig → noise に訂正 → 古い追い掛けボタンの回答は
    # 記帳しない(送信側と同じ「item の最新 reaction が dig」判定。followup_dig 率の汚染防止)
    item = add_item(conn, "https://a/1")
    dig_date = (datetime.now(JST) - timedelta(days=1)).strftime("%Y-%m-%d")
    add_dig_reaction(conn, item, dig_date)
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('reaction', ?, 'noise', ?)",
        (item, dig_date),
    )
    api = FakeApi([[make_callback_update(0, data=f"f:{item}:y")]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert conn.execute("SELECT count(*) FROM signals WHERE kind='followup_dig'").fetchone()[0] == 0
    assert api.answered == [
        ("cb1", "今は 🔖 の付いた記事ではありません。記事の反応ボタンで 🔖 を付け直せます")
    ]


def test_followup_multiday_dig_with_latest_correction_rejected(conn, tmp_path) -> None:
    # 複数日に dig があり、最新の reaction が noise に訂正されている → 過去日の dig に
    # フォールバックして記帳しない(Codex SF36-01 再指摘の回帰テスト)
    item = add_item(conn, "https://a/1")
    add_dig_reaction(conn, item, "2026-07-05")
    add_dig_reaction(conn, item, "2026-07-06")
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('reaction', ?, 'noise', '2026-07-06')",
        (item,),
    )
    api = FakeApi([[make_callback_update(0, data=f"f:{item}:y")]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert conn.execute("SELECT count(*) FROM signals WHERE kind='followup_dig'").fetchone()[0] == 0
    assert api.answered == [
        ("cb1", "今は 🔖 の付いた記事ではありません。記事の反応ボタンで 🔖 を付け直せます")
    ]


def test_survey_deadline_boundary(conn, tmp_path) -> None:
    # 対象日の翌日 12:00 JST ちょうどは受理、12:00 を過ぎたら破棄(設計 04 §4)
    target = datetime(2026, 7, 6, tzinfo=JST)
    date_compact = target.strftime("%Y%m%d")
    at_noon = datetime(2026, 7, 7, 12, 0, 0, tzinfo=JST)

    api = FakeApi([[make_callback_update(0, data=f"q1:{date_compact}:y")]])
    poll_once(conn, make_config(tmp_path), api, logger, now_fn=lambda: at_noon)
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 1

    api = FakeApi([[make_callback_update(0, data=f"q2:{date_compact}:10", update_id=2)]])
    poll_once(
        conn,
        make_config(tmp_path),
        api,
        logger,
        now_fn=lambda: at_noon + timedelta(seconds=1),
    )
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 1  # 増えない
    assert api.answered == [("cb2", "⚠️ 回答期限(翌日12:00)を過ぎています")]


# --- run_poller 統合 ---


def test_run_poller_requires_owner_chat_id(conn, tmp_path) -> None:
    config = Config(
        config_dir=tmp_path,
        telegram=TelegramConfig(owner_user_id=10, owner_chat_id=None),
    )
    with pytest.raises(DeliveryError, match="owner_chat_id"):
        run_poller(conn, config, FakeApi(), logger)


def test_run_poller_fires_timers_each_cycle(conn, tmp_path) -> None:
    api = FakeApi([[], []])
    calls = {"n": 0}

    def should_stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 2

    run_poller(
        conn,
        make_config(tmp_path),
        api,
        logger,
        should_stop=should_stop,
        now_fn=lambda: jst_now("21:30"),
    )
    # タイマーが動いた(夜の送信の state と、朝の未生成を知らせる watchdog)
    assert get_state(conn, STATE_SURVEY_SENT) == jst_now("21:30").strftime("%Y-%m-%d")
    assert [t for _, t in api.sent if "watchdog" in t]
    assert api.sent[0][0] == CHAT_ID


def test_run_poller_passes_clock_to_weekly_timers(conn, tmp_path, monkeypatch) -> None:
    only_source_report_due(conn, monkeypatch, SUNDAY)
    api = FakeApi([[]])
    reads = 0

    def now_fn():
        nonlocal reads
        reads += 1
        return SUNDAY if reads == 1 else SUNDAY + timedelta(hours=3)

    stops = 0

    def should_stop():
        nonlocal stops
        stops += 1
        return stops > 1

    run_poller(
        conn,
        make_config(tmp_path),
        api,
        logger,
        should_stop=should_stop,
        now_fn=now_fn,
    )

    assert reads >= 2
    assert not any("ソースの健康診断" in text for _, text in api.sent)
    assert get_state(conn, STATE_SOURCE_REPORT_SENT) is None


class SendFailingApi(FakeApi):
    """送信だけが失敗する FakeApi(通知先 chat の誤りなど。GH#224)。fail_first 回まで失敗し、
    以降は送れる(None なら失敗し続ける)。送信を試みた周期を cycle() で記録する。"""

    def __init__(self, batches=None, *, cycle, fail_first: int | None = None):
        super().__init__(batches)
        self._cycle = cycle
        self._fail_first = fail_first
        self.attempt_cycles: list[int] = []

    def send_message(self, chat_id, text, *, reply_markup=None):
        self.attempt_cycles.append(self._cycle())
        if self._fail_first is None or len(self.attempt_cycles) <= self._fail_first:
            raise DeliveryError("HTTP 400: chat not found")
        return super().send_message(chat_id, text, reply_markup=reply_markup)


# 日付を固定する(実際の日付を取り直すと、日付の変わり目で翌日分の watchdog が動いて揺れる)
WATCHDOG_DUE = datetime(2026, 10, 20, 7, 15, tzinfo=JST)


def add_undelivered_digest(conn, item_ids: list[int], day: datetime) -> None:
    """day の未配信の digest(その日の watchdog が通知を試みる)。"""
    digest_id = add_digest(conn, item_ids)
    conn.execute(
        "UPDATE digests SET digest_date = ? WHERE id = ?", (day.strftime("%Y-%m-%d"), digest_id)
    )


def add_sent_watchdog_digest(conn, day: datetime) -> None:
    add_undelivered_digest(conn, [], day)
    conn.execute(
        "UPDATE digests SET delivery_status = 'sent' WHERE digest_date = ?",
        (day.strftime("%Y-%m-%d"),),
    )


def test_run_poller_keeps_receiving_while_notification_keeps_failing(conn, tmp_path) -> None:
    # GH#224: 内蔵タイマーの送信が失敗し続けても、同じ周期の getUpdates を飛ばさない
    # (以前は同じ try の中で受信まで飛ばし、30s 待ってまた送信からやり直していた)
    item_id = add_item(conn, "https://a/1")
    add_undelivered_digest(conn, [item_id], WATCHDOG_DUE)
    calls = {"n": 0}

    def should_stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 3

    api = SendFailingApi([[make_callback_update(item_id, "up")], []], cycle=lambda: calls["n"])
    sleeps: list[float] = []
    run_poller(
        conn,
        make_config(tmp_path),
        api,
        logger,
        sleep=sleeps.append,
        should_stop=should_stop,
        answer_worker=FakeWorker(),
        now_fn=lambda: WATCHDOG_DUE,
        clock=lambda: calls["n"] * TIMER_RETRY_S,  # 毎周期、再試行の間隔が過ぎている
    )

    assert api.attempt_cycles == [1, 2, 3]  # 毎周期の通知は失敗した
    assert len(api.offsets) == 3  # それでも毎周期 getUpdates を呼んだ
    assert api.answered == [("cb1", "👍 記録しました")]  # ボタン操作を受け取って応答した
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 1
    assert sleeps == []  # 受信は失敗していないので、再接続の待ちも無い
    assert get_state(conn, STATE_WATCHDOG_NOTIFIED) is None  # 届くまで枠を消費しない


def test_run_poller_retries_failed_notification_at_own_interval(conn, tmp_path) -> None:
    # GH#224: 失敗した通知は受信の周期ごとではなく、失敗から TIMER_RETRY_S 経ってから試し直す
    # (受信が続く間に、送れない通知で Telegram を毎周期叩かない)。届いたら枠を消費する
    add_undelivered_digest(conn, [], WATCHDOG_DUE)
    elapsed = [0, 60, TIMER_RETRY_S - 1, TIMER_RETRY_S, TIMER_RETRY_S + 60]  # 周期ごとの clock
    cycle = {"i": -1}

    def should_stop() -> bool:
        cycle["i"] += 1
        return cycle["i"] >= len(elapsed)

    api = SendFailingApi(cycle=lambda: cycle["i"], fail_first=1)
    sleeps: list[float] = []
    run_poller(
        conn,
        make_config(tmp_path),
        api,
        logger,
        sleep=sleeps.append,
        should_stop=should_stop,
        answer_worker=FakeWorker(),
        now_fn=lambda: WATCHDOG_DUE,
        clock=lambda: elapsed[cycle["i"]],
    )

    assert api.attempt_cycles == [0, 3]  # 失敗した周期と、間隔が過ぎた周期だけ試した
    assert len(api.offsets) == len(elapsed)  # 受信は毎周期
    assert sleeps == []
    assert len(api.sent) == 1 and "⚠️ watchdog" in api.sent[0][1]
    assert get_state(conn, STATE_WATCHDOG_NOTIFIED) == "2026-10-20"


# 内蔵タイマーの名前・そこから呼ぶ関数(surveys の中の名前)・下の 3 周期のうち、その関数が
# 呼ばれる周期。夜の一覧は送る前に送信済みを記録するので、試し直しでは送信に進まない
TIMER_ENTRIES = [
    ("夜アンケート", "send_evening_survey", [0]),
    ("watchdog", "_watchdog_problems", [0, 2]),
    ("費用の知らせ", "month_cost_alert", [0, 2]),
    ("処理できなかった操作の通知", "_notify_failed_updates", [0, 2]),
    ("ソースの健康診断", "source_health.source_health_report", [0, 2]),
    ("まとめ確認の記録", "record_unrecorded_read_confirms", [0, 2]),
    ("読んだのまとめ確認", "send_read_confirm", [0, 2]),
    ("週の仮説の問い", "send_weekly_questions", [0, 2]),
    ("X の検索枠の案", "send_focus_x_proposal", [0, 2]),
]


@pytest.mark.parametrize(
    ("name", "function", "attempt_cycles"), TIMER_ENTRIES, ids=[t[1] for t in TIMER_ENTRIES]
)
def test_run_poller_keeps_receiving_after_unexpected_timer_error(
    conn, tmp_path, monkeypatch, caplog, name, function, attempt_cycles
) -> None:
    # GH#731: すべてのタイマーがどれも動く時刻(日曜の夜)に、1 つが KeyError を出し続ける。同じ
    # 周期の受信は止めず、失敗したタイマーは TIMER_RETRY_S 経ってから試し直す
    monkeypatch.setattr("app.source_health.REPORT_WEEKDAY", SUNDAY.weekday())
    item_id = add_item(conn, "https://a/1")
    add_undelivered_digest(conn, [item_id], SUNDAY)
    conn.execute("UPDATE digests SET delivery_status = 'sent'")
    config = replace(
        make_config(tmp_path),
        weekly=WeeklyConfig(enabled=True),
        x=XConfig(enabled=True),
        x_search=XSearchConfig(slots=("agent",)),
        focus=FocusConfig(enabled=True),
    )
    elapsed = [0, TIMER_RETRY_S - 1, TIMER_RETRY_S]  # 周期ごとの clock
    cycle = {"i": -1}
    attempts: list[int] = []

    def should_stop() -> bool:
        cycle["i"] += 1
        return cycle["i"] >= len(elapsed)

    def broken(*args, **kwargs):
        attempts.append(cycle["i"])
        raise KeyError("title")

    monkeypatch.setattr(f"app.delivery.surveys.{function}", broken)
    api = FakeApi([[make_callback_update(item_id, "up")]])
    sleeps: list[float] = []
    with caplog.at_level(logging.ERROR, logger=logger.name):
        run_poller(
            conn,
            config,
            api,
            logger,
            sleep=sleeps.append,
            should_stop=should_stop,
            answer_worker=FakeWorker(),
            now_fn=lambda: SUNDAY,
            clock=lambda: elapsed[cycle["i"]],
        )

    assert attempts == attempt_cycles  # そのタイマーが動いて失敗し、間隔を空けて試し直した
    assert len(api.offsets) == len(elapsed)  # 受信は毎周期
    assert api.answered == [("cb1", "👍 記録しました")]  # 失敗した周期に届いた操作を処理した
    assert sleeps == []
    failed = [r.getMessage() for r in caplog.records if r.getMessage().startswith("定時の処理 ")]
    assert len(failed) == len(attempt_cycles)
    assert all(m.startswith(f"定時の処理 {name} 失敗: KeyError ") for m in failed)
    assert surveys_module.timer_failures(conn) == {name: SUNDAY}  # 朝の知らせと doctor が読む


@pytest.mark.parametrize(
    ("error", "is_recorded"),
    [
        (KeyError("title"), True),
        (sqlite3.IntegrityError("UNIQUE constraint failed"), True),
        (DeliveryError("HTTP 400"), False),
        (sqlite3.OperationalError("database is locked"), False),
        (sqlite3.OperationalError("no such table: items"), False),
    ],
    ids=["bug", "constraint", "send", "locked", "permanent"],
)
def test_only_unexpected_timer_failure_is_recorded(
    conn, tmp_path, monkeypatch, error, is_recorded
) -> None:
    # GH#731: 送信の失敗とロック競合は試し直しで直りうる。恒久的な DB エラーはプロセスを落とす
    earlier = {"watchdog": WATCHDOG_DUE - timedelta(days=1), "前の失敗": WATCHDOG_DUE}
    surveys_module.set_timer_failures(conn, earlier)

    def broken(*args):
        raise error

    monkeypatch.setattr(surveys_module, "_watchdog_problems", broken)

    with pytest.raises(type(error)):
        run_due_timers(conn, make_config(tmp_path), FakeApi(), logger, WATCHDOG_DUE)

    failed_now = {"watchdog": WATCHDOG_DUE} if is_recorded else {}
    assert surveys_module.timer_failures(conn) == earlier | failed_now


@pytest.mark.parametrize(
    "value",
    [
        "{",
        "[1]",
        '{"watchdog": 1}',
        '{"watchdog": "昨日"}',
        '{"watchdog": "0001-01-01T00:00:00+09:00"}',
        '{"watchdog": "9999-12-31T23:59:59+00:00"}',
    ],
)
def test_unreadable_timer_failures_are_rewritten_by_the_next_failure(conn, value) -> None:
    # GH#731: 読めない記録は無いものとして扱い、次の失敗の記録で書き直す
    set_state(conn, surveys_module.STATE_TIMER_FAILURES, value)
    assert surveys_module.timer_failures(conn) == {}

    failure = surveys_module._TimerFailure(KeyError("title"), WATCHDOG_DUE)
    surveys_module._record_timer_failures(conn, {"watchdog": failure}, logger)

    assert surveys_module.timer_failures(conn) == {"watchdog": WATCHDOG_DUE}


def test_timer_failures_are_saved_in_utc(conn) -> None:
    # 読み取りは JST で返すので、書き足すときに表記が混ざらないよう UTC にそろえる
    surveys_module.set_timer_failures(conn, {"watchdog": WATCHDOG_DUE})
    saved = json.loads(get_state(conn, surveys_module.STATE_TIMER_FAILURES))
    assert saved["watchdog"].endswith("+00:00")
    assert surveys_module.timer_failures(conn) == {"watchdog": WATCHDOG_DUE}


def test_timer_failure_is_recorded_at_the_time_it_failed(conn, tmp_path, monkeypatch) -> None:
    # GH#731: 前のタイマーが長引いても、周期の始まりでなく、それぞれが失敗した時刻を残す
    clock = {"now": WATCHDOG_DUE}

    def broken(*args):
        clock["now"] += timedelta(minutes=3)
        raise KeyError("title")

    monkeypatch.setattr(surveys_module, "_watchdog_problems", broken)
    monkeypatch.setattr(surveys_module, "_notify_failed_updates", broken)

    with pytest.raises(KeyError):
        run_due_timers(
            conn,
            make_config(tmp_path),
            FakeApi(),
            logger,
            WATCHDOG_DUE,
            now_fn=lambda: clock["now"],
        )

    assert surveys_module.timer_failures(conn) == {
        "watchdog": WATCHDOG_DUE + timedelta(minutes=3),
        "処理できなかった操作の通知": WATCHDOG_DUE + timedelta(minutes=6),
    }


def test_timer_failure_that_cannot_be_recorded_does_not_stop_receiving(
    conn, tmp_path, monkeypatch, caplog
) -> None:
    # GH#731: 失敗の記録は受信を止めないための経路の中なので、書けなくても受信へ進む
    def broken(*args):
        raise KeyError("title")

    def unwritable(*args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(surveys_module, "_watchdog_problems", broken)
    monkeypatch.setattr(surveys_module, "set_timer_failures", unwritable)
    api = FakeApi()
    stops = iter([False, True])

    with caplog.at_level(logging.ERROR, logger=logger.name):
        run_poller(
            conn,
            make_config(tmp_path),
            api,
            logger,
            should_stop=lambda: next(stops),
            answer_worker=FakeWorker(),
            now_fn=lambda: WATCHDOG_DUE,
        )

    assert len(api.offsets) == 1
    assert "失敗した定時の処理を記録できない: OperationalError" in caplog.text


def break_table(db_path: Path, name: str) -> None:
    """表の先頭のページを壊す(DB の破損の再現)。接続を閉じてから呼ぶ。"""
    raw = sqlite3.connect(db_path)
    (root,) = raw.execute("SELECT rootpage FROM sqlite_master WHERE name = ?", (name,)).fetchone()
    (page_size,) = raw.execute("PRAGMA page_size").fetchone()
    raw.close()
    with db_path.open("r+b") as f:
        f.seek((root - 1) * page_size)
        f.write(b"\xff" * page_size)


@pytest.mark.parametrize(
    ("corrupt", "error", "message"),
    [
        (False, sqlite3.OperationalError, "no such table"),
        (True, sqlite3.DatabaseError, "malformed"),
    ],
    ids=["missing-table", "corrupt-file"],
)
def test_run_poller_stops_on_permanent_db_error_after_other_failure(
    conn, tmp_path, corrupt, error, message
) -> None:
    # GH#731: watchdog の送信の失敗が先にあっても、後ろのタイマーの恒久的な DB エラーは隠れずに
    # プロセスを落とす(受信へ進まない)
    add_undelivered_digest(conn, [], WATCHDOG_DUE)
    if corrupt:
        conn.close()
        break_table(tmp_path / "intel.db", "ix_failed_updates_pending")
        break_table(tmp_path / "intel.db", "failed_updates")
        conn = connect(tmp_path / "intel.db")
    else:
        conn.execute("DROP TABLE failed_updates")
    api = SendFailingApi(cycle=lambda: 0)
    stops = iter([False, True])

    with pytest.raises(error, match=message):
        run_poller(
            conn,
            make_config(tmp_path),
            api,
            logger,
            should_stop=lambda: next(stops),
            answer_worker=FakeWorker(),
            now_fn=lambda: WATCHDOG_DUE,
        )

    assert api.attempt_cycles == [0]  # 送信の失敗が先に起きた
    assert api.offsets == []
    conn.close()


def test_run_poller_does_not_swallow_interrupt_in_timer(conn, tmp_path, monkeypatch) -> None:
    # GH#731: 受け止めるのは Exception だけ。Ctrl-C などでは、後ろのタイマーも試さずに止まる
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    later: list[tuple] = []
    monkeypatch.setattr(surveys_module, "_notify_failed_updates", interrupted)
    monkeypatch.setattr(
        surveys_module, "record_unrecorded_read_confirms", lambda *args: later.append(args)
    )
    api = FakeApi()
    stops = iter([False, True])
    with pytest.raises(KeyboardInterrupt):
        run_poller(
            conn,
            make_config(tmp_path),
            api,
            logger,
            should_stop=lambda: next(stops),
            answer_worker=FakeWorker(),
            now_fn=lambda: WATCHDOG_DUE,
        )
    assert later == []
    assert api.offsets == []


def test_run_poller_rolls_back_transaction_left_by_failed_timer(
    conn, tmp_path, monkeypatch
) -> None:
    # GH#731: BEGIN の後で失敗したタイマーがトランザクションを残しても、後ろのタイマーと受信の
    # 書き込みは確定され、ほかのプロセス(朝バッチ)を書き込みのロックで止めない
    def broken(conn_, *args):
        conn_.execute("BEGIN IMMEDIATE")
        set_state(conn_, "half_written", "1")
        raise KeyError("title")

    item_id = add_item(conn, "https://a/1")
    add_digest(conn, [item_id])
    later: list[bool] = []
    monkeypatch.setattr(surveys_module, "_notify_failed_updates", broken)
    monkeypatch.setattr(
        surveys_module,
        "record_unrecorded_read_confirms",
        lambda conn_, unrecorded: later.append(conn_.in_transaction),
    )
    api = FakeApi([[make_callback_update(item_id, "up")]])
    stops = iter([False, True])
    run_poller(
        conn,
        make_config(tmp_path),
        api,
        logger,
        should_stop=lambda: next(stops),
        answer_worker=FakeWorker(),
        now_fn=lambda: WATCHDOG_DUE,
    )

    assert later == [False]
    other = sqlite3.connect(tmp_path / "intel.db", timeout=0, autocommit=True)
    try:
        other.row_factory = sqlite3.Row
        assert saved_offset(other) == "2"
        assert other.execute("SELECT count(*) FROM signals").fetchone()[0] == 1
        assert get_state(other, "half_written") is None
        set_state(other, "from_other_process", "1")  # ロックが残っていれば locked で落ちる
    finally:
        other.close()


@pytest.mark.parametrize("how", ["raised", "wrapped", "wrapped-later"])
def test_run_poller_saves_updates_after_timer_failed_while_reading(
    conn, tmp_path, monkeypatch, how
) -> None:
    # GH#731: 行を読んでいる途中で失敗したタイマーの SELECT が開いたまま残ると、ほかのプロセスが
    # 書いた後、この接続の書き込みは locked で失敗し続ける。同じ周期に届いたボタンも保存できること
    def reading(conn_) -> None:
        rows = conn_.execute("SELECT id FROM timer_rows")
        for _ in rows:
            raise KeyError("title")

    def broken(conn_, *args) -> None:
        try:
            reading(conn_)
        except KeyError as e:
            if how == "raised":
                raise
            if how == "wrapped":
                raise ValueError("title") from e
            saved = e
        raise ValueError("title") from saved  # except を抜けた後は __cause__ だけに付く

    conn.execute("CREATE TABLE timer_rows (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO timer_rows VALUES (1), (2)")
    item_id = add_item(conn, "https://a/1")
    add_digest(conn, [item_id])
    monkeypatch.setattr(surveys_module, "_notify_failed_updates", broken)
    other = connect(tmp_path / "intel.db")

    class OtherWritesApi(FakeApi):
        def get_updates(self, offset):
            set_state(other, "from_other_process", "1")
            return super().get_updates(offset)

    api = OtherWritesApi([[make_callback_update(item_id, "up")]])
    stops = iter([False, True])
    sleeps: list[float] = []
    gc.disable()  # 循環参照の回収がいつ走るかに、結果を任せない
    try:
        run_poller(
            conn,
            make_config(tmp_path),
            api,
            logger,
            sleep=sleeps.append,
            should_stop=lambda: next(stops),
            answer_worker=FakeWorker(),
            now_fn=lambda: WATCHDOG_DUE,
        )
        assert api.answered == [("cb1", "👍 記録しました")]
        assert saved_offset(other) == "2"
        assert sleeps == []
    finally:
        gc.enable()
        other.close()


def test_timer_failure_log_has_app_location_without_message(conn, tmp_path, caplog) -> None:
    # GH#731: 失敗の ERROR には、型と、app/ の中で最後に通った file と行だけを残す。壊れた時刻の
    # 例外は標準ライブラリ(_strptime)の奥で起き、本文に元の値を含む
    _add_failed_update(conn, 1, "message", "秘密の値")
    now = datetime(2026, 10, 20, 6, 0, tzinfo=JST)
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        assert not _run_timers(conn, make_config(tmp_path), FakeApi(), logger, now)

    failed = caplog.records[0]
    found = re.fullmatch(
        r"定時の処理 処理できなかった操作の通知 失敗: ValueError "
        r"\(app/delivery/surveys\.py:(\d+)\)",
        failed.getMessage(),
    )
    assert failed.levelno == logging.ERROR and found
    lines, start = inspect.getsourcelines(surveys_module._notify_failed_updates)
    assert "strptime" in lines[int(found[1]) - start]
    assert all(r.exc_info is None for r in caplog.records)
    assert "秘密の値" not in caplog.text


def test_timer_failure_location_outside_app_is_file_name_only() -> None:
    # app/ の frame が無くても、絶対 path は出さない
    try:
        raise KeyError("title")
    except KeyError as e:
        assert re.fullmatch(r"test_surveys\.py:\d+", surveys_module._raised_at(e))


def test_dig_backlog_includes_x_bookmarks(conn, tmp_path) -> None:
    # GH#99: X ブックマークの保存アイテムも未消化一覧に合流する。followup_dig=yes で
    # 消え、dig 反応と両方ある item は 1 行に dedupe
    silence_watchdog(conn)
    older = "2026-07-10"

    bm_only = add_item(conn, "https://b/only", title="ブクマのみ")
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, item_id, observed_at) "
        "VALUES ('bookmark', 't1', ?, '2026-07-18T00:00:00Z')",
        (bm_only,),
    )
    bm_done = add_item(conn, "https://b/done", title="ブクマ深掘り済み")
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, item_id, observed_at) "
        "VALUES ('bookmark', 't2', ?, '2026-07-18T00:00:00Z')",
        (bm_done,),
    )
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('followup_dig', ?, 'yes', ?)",
        (bm_done, older),
    )
    both = add_item(conn, "https://b/both", title="ブクマと🔖両方")
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, item_id, observed_at) "
        "VALUES ('bookmark', 't3', ?, '2026-07-01T00:00:00Z')",
        (both,),
    )
    add_dig_reaction(conn, both, older)

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, jst_now("21:30"))

    backlog = next(t for _, t in api.sent if "まだ読んでいない記事" in t)
    assert "(2件)" in backlog  # dedupe 済み(bm_only + both)
    assert "ブクマのみ" in backlog
    assert "ブクマと🔖両方" in backlog
    assert "ブクマ深掘り済み" not in backlog  # followup_dig=yes で消える


# --- 未消化一覧の深掘り指定動線(GH#104) ---


def test_dig_backlog_uses_item_ids_without_reply_hint(conn, tmp_path) -> None:
    # 番号は表示位置の連番でなく item id(リプライ指定の安定性。設計 06 §2)。リプライでの指定の
    # 案内は出さない(GH#710。リプライの受け付けは残す)
    now = jst_now("21:30")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    silence_watchdog(conn)
    item = add_item(conn, "https://a/fresh", title="候補記事")
    add_dig_reaction(conn, item, yesterday)

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    backlog = next(t for _, t in api.sent if "まだ読んでいない記事" in t)
    assert f"{item}. " in backlog  # item id が行頭の番号
    assert "リプライで指定" not in backlog
    assert "を◯◯の観点で" not in backlog


def test_dig_backlog_message_id_recorded_in_ledger(conn, tmp_path) -> None:
    # リプライ先の認識用に message_id を台帳へ(GH#104)
    now = jst_now("21:30")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    silence_watchdog(conn)
    item = add_item(conn, "https://a/fresh")
    add_dig_reaction(conn, item, yesterday)

    api = FakeApi()
    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    texts = [t for _, t in api.sent]
    backlog_position = next(i for i, t in enumerate(texts) if "まだ読んでいない記事" in t)
    rows = conn.execute("SELECT * FROM dig_backlog_messages").fetchall()
    assert len(rows) == 1
    # FakeApi の message_id は 900 + 送信順(1始まり)
    assert rows[0]["message_id"] == 900 + backlog_position + 1
    assert rows[0]["sent_date"] == now.strftime("%Y-%m-%d")


# --- 未消化一覧の各行の状態と明朝の予定(GH#349。設計 06 §2) ---

BODY = "深掘りの材料になる本文。" * 30  # min_body_chars(既定 200 字)を満たす


def add_body(conn, item_id: int, text: str = BODY) -> None:
    conn.execute(
        "INSERT INTO documents (item_id, extracted_text, language, extraction_status,"
        " expires_at) VALUES (?, ?, 'ja', 'ok', '2099-01-01T00:00:00Z')",
        (item_id, text),
    )


def add_queue(
    conn,
    item_id: int,
    status: str = "queued",
    *,
    requested_at: str | None = None,
    enqueued_at: str = "2026-07-01T00:00:00Z",
) -> None:
    conn.execute(
        "INSERT INTO dig_queue (item_id, status, source, requested_at, enqueued_at) "
        "VALUES (?, ?, 'bookmark', ?, ?)",
        (item_id, status, requested_at, enqueued_at),
    )


def config_with_cap(tmp_path: Path, daily_cap: int, **dig) -> Config:
    return replace(make_config(tmp_path), dig=DigConfig(daily_cap=daily_cap, **dig))


def send_backlog(conn, config: Config, now: datetime | None = None) -> str | None:
    """夜アンケートを送り、未消化一覧の本文を返す(送らなければ None)。"""
    api = FakeApi()
    run_due_timers(conn, config, api, logger, now or jst_now("21:30"))
    return next((t for _, t in api.sent if "まだ読んでいない記事" in t), None)


def backlog_line(text: str, item_id: int) -> str:
    return next(line for line in text.splitlines() if line.startswith(f"{item_id}. "))


@pytest.mark.parametrize(
    ("case", "expected_count", "expected_old_ids", "expected_digest"),
    [
        ("small", 1, [()], "70338d3346bb46b7c0f4a7355fe1edfbd4ed3a367366e671aef5198cd8ac89fe"),
        ("planned", 1, [()], "b183c1e3336ff17b2fe5afd97a832e27f91c04833bf4b11faf7c1e5a23903420"),
        ("boundary", 1, [()], "a760491c76da8efb05d9b40557dcce109d8cb7768c6873cf4cc924a1646ffde9"),
        ("old", 1, [(21, 22)], "0f6b664310562e31d2021a1b9cfa497f50a70fe37210dffe623943a58224ecfe"),
        (
            "split",
            5,
            [(), (), (), (31, 32), ()],
            "7761bd340b39dd9250dc84d8679fb8e99410da71a8470b658ff1ebe1ebad0dfb",
        ),
    ],
)
def test_dig_backlog_render_matches_before_refactor(
    monkeypatch, case, expected_count, expected_old_ids, expected_digest
) -> None:
    # 各 digest は分割前の _dig_backlog_text の本文・全ボタン・古い記事 ID から固定した。
    # 一覧から消える操作の案内の括弧の中を GH#706 で直したので、案内を含む 4 件は固定し直した
    # (旧の文に戻すと旧の digest と一致することを確かめた)。
    # GH#710 で予定の行の ⏭️ 外すと、リプライでの指定の案内の行を外したので、5 件とも固定し直した
    # (前の出力からその 2 つを除くと、新しい出力と一致することを確かめた)。
    def row(item_id, *, title=None):
        return {
            "item_id": item_id,
            "title": title or f"記事 {item_id}",
            "title_ja": None,
            "canonical_url": f"https://example.com/{item_id}",
            "marked_at": "2026-07-01T00:00:00Z",
        }

    cases = {
        "small": ([row(1)], {"with_buttons": False}),
        "planned": (
            [row(11), row(12)],
            {
                "plan_rows": [row(1), row(2)],
                "states": {11: "waiting", 12: "no_body"},
                "digest_fill": 2,
                "with_buttons": True,
                "dug_today": {2},
                "carded": {1, 11},
                "read_marked": {1},
                "dismissed": {2},
                "refetchable": {12},
            },
        ),
        "boundary": (
            [row(i) for i in range(1, 8)],
            {
                "states": {6: "no_body", 7: "passed"},
                "with_buttons": True,
                "carded": {1, 5, 6},
                "refetchable": {6},
            },
        ),
        "old": (
            [row(i) for i in range(1, 17)],
            {
                "old_rows": [row(21), row(22)],
                "old_total": 10,
                "old_min_days": 14,
                "states": {21: "no_body"},
                "with_buttons": True,
                "carded": {21, 22},
                "read_marked": {21},
                "dismissed": {22},
                "refetchable": {21},
            },
        ),
        "split": (
            [row(i) for i in range(21, 28)],
            {
                "plan_rows": [
                    row(i, title=f"予定記事 {i} " + "長い題名" * 5) for i in range(1, 15)
                ],
                "old_rows": [row(31), row(32)],
                "old_total": 9,
                "old_min_days": 14,
                "with_buttons": True,
                "carded": {31},
                "dismissed": {32},
            },
        ),
    }
    if case == "split":
        monkeypatch.setattr(surveys_module, "DIG_BACKLOG_TEXT_MAX_CHARS", 240)
    rows, options = cases[case]
    messages = surveys_module._dig_backlog_text(rows, **options)
    serialized = json.dumps(
        [message._asdict() for message in messages],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )

    assert len(messages) == expected_count
    assert [message.old_item_ids for message in messages] == expected_old_ids
    assert hashlib.sha256(serialized.encode()).hexdigest() == expected_digest, serialized


def test_dig_backlog_marks_each_state(conn, tmp_path) -> None:
    # 各行の番号の後に深掘りの状態の印を添える。上限 1 件なので 2 件目の queued は ⏳ 待ち。
    # 掘り終えた(done)行は印なし(掘ったかどうかは本人にとって意味がない。GH#409)
    now = jst_now("21:30")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    silence_watchdog(conn)
    items = {}
    for name in ("planned", "waiting", "done", "passed", "queued_no_body", "gone", "plain"):
        items[name] = add_item(conn, f"https://a/{name}", title=f"記事-{name}")
        add_dig_reaction(conn, items[name], yesterday)
    for name in ("planned", "waiting", "done", "passed", "plain"):
        add_body(conn, items[name])
    add_queue(conn, items["planned"], enqueued_at="2026-07-03T00:00:00Z")  # ② の新しい順で先
    add_queue(conn, items["waiting"], enqueued_at="2026-07-02T00:00:00Z")
    add_queue(conn, items["done"], "done")
    add_queue(conn, items["passed"], "passed")
    add_queue(conn, items["queued_no_body"])  # キューにあるが本文が消えた
    # gone = キューに無く本文も無い / plain = キューに無く本文あり(印なし)

    backlog = send_backlog(conn, config_with_cap(tmp_path, 1), now)

    assert backlog is not None
    expected = {
        "planned": "🗓 明朝 ",
        "waiting": "⏳ 待ち ",
        "done": "",
        "passed": "⏭️ パス ",
        "queued_no_body": "⚠️ 本文なし ",
        "gone": "⚠️ 本文なし ",
        "plain": "",
    }
    for name, mark in expected.items():
        assert backlog_line(backlog, items[name]).startswith(f"{items[name]}. {mark}<a "), name
    assert "(7件)" in backlog
    assert "掘った" not in backlog


def test_dig_backlog_done_and_passed_marks_ignore_missing_body(conn, tmp_path) -> None:
    # done・passed はキューの状態のまま示す(本文が消えていても ⚠️ にしない。done は印なし。GH#409)
    now = jst_now("21:30")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    silence_watchdog(conn)
    done = add_item(conn, "https://a/done", title="掘った")
    passed = add_item(conn, "https://a/passed", title="パスした")
    for item, status in ((done, "done"), (passed, "passed")):
        add_dig_reaction(conn, item, yesterday)
        add_queue(conn, item, status)

    backlog = send_backlog(conn, config_with_cap(tmp_path, 2), now)

    assert backlog_line(backlog, done).startswith(f"{done}. <a ")
    assert "⏭️ パス <a " in backlog_line(backlog, passed)


def test_dig_backlog_plan_rows_on_top_and_not_counted_in_limit(conn, tmp_path) -> None:
    # 予定の行は先頭に置き、上限 15 件に数えずに必ず載せる。🔖 が一番古い行でも先頭へ
    now = jst_now("21:30")
    silence_watchdog(conn)
    planned = add_item(conn, "https://a/planned", title="予定の記事")
    add_dig_reaction(conn, planned, (now - timedelta(days=30)).strftime("%Y-%m-%d"))
    add_body(conn, planned)
    add_queue(conn, planned)
    for i in range(16):
        item = add_item(conn, f"https://a/many-{i}", title=f"記事{i}")
        add_dig_reaction(conn, item, (now - timedelta(days=1)).strftime("%Y-%m-%d"))

    backlog = send_backlog(conn, config_with_cap(tmp_path, 1), now)

    lines = backlog.splitlines()
    assert lines[0] == "🔖 まだ読んでいない記事(17件)"
    assert lines[1].startswith(f"{planned}. 🗓 明朝 ")
    assert backlog.count("<a href=") == 16  # 予定 1 + 残りの上限 15
    assert sum(line.startswith(f"{planned}. ") for line in lines) == 1  # 残りの行に重ねない
    assert "(他 1 件)" in backlog


def test_dig_backlog_adds_plan_rows_outside_bookmarks(conn, tmp_path) -> None:
    # 🔖 の一覧に無い予定(カードからの調べ直しの依頼など)も行として足す。① が ② より先
    now = jst_now("21:30")
    silence_watchdog(conn)
    bookmarked = add_item(conn, "https://a/bookmarked", title="🔖の記事")
    add_dig_reaction(conn, bookmarked, (now - timedelta(days=1)).strftime("%Y-%m-%d"))
    add_body(conn, bookmarked)
    add_queue(conn, bookmarked, enqueued_at="2026-07-05T00:00:00Z")
    redig = add_item(conn, "https://a/redig", title="調べ直しの記事", title_ja="調べ直し(和題)")
    add_body(conn, redig)
    add_queue(conn, redig, requested_at="2026-07-04T00:00:00Z")

    backlog = send_backlog(conn, config_with_cap(tmp_path, 2), now)

    lines = backlog.splitlines()
    assert lines[0] == "🔖 まだ読んでいない記事(2件)"
    assert lines[1] == f'{redig}. 🗓 明朝 <a href="https://a/redig">調べ直し(和題)</a>'
    assert lines[2].startswith(f"{bookmarked}. 🗓 明朝 ")
    assert "ダイジェストの上位" not in backlog  # 予定が上限に届いている


def test_dig_backlog_sent_with_plan_only_and_reply_accepts_plan_id(conn, tmp_path) -> None:
    # 🔖 の一覧が空でも予定があれば送り、予定の行の番号はリプライで指定できる(案内は出さないが、
    # リプライの受け付けは残す。GH#710)
    now = jst_now("21:30")
    silence_watchdog(conn)
    redig = add_item(conn, "https://a/redig", title="調べ直しの記事")
    add_body(conn, redig)
    add_queue(conn, redig, requested_at="2026-07-04T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    assert pending_dig_items(conn) == []

    api = FakeApi()
    run_due_timers(conn, config, api, logger, now)

    texts = [t for _, t in api.sent]
    position = next(i for i, t in enumerate(texts) if "まだ読んでいない記事" in t)
    backlog = texts[position]
    assert "(1件)" in backlog
    assert backlog_line(backlog, redig).startswith(f"{redig}. 🗓 明朝 ")
    assert "リプライで指定" not in backlog
    message_id = 900 + position + 1
    assert conn.execute(
        "SELECT 1 FROM dig_backlog_messages WHERE message_id = ?", (message_id,)
    ).fetchone()

    poll_once(conn, config, FakeApi([[make_reply_update(f"{redig} はパス", message_id)]]), logger)

    status = conn.execute("SELECT status FROM dig_queue WHERE item_id = ?", (redig,)).fetchone()[
        "status"
    ]
    assert status == "passed"


def test_dig_backlog_not_sent_without_bookmarks_or_plan(conn, tmp_path) -> None:
    # 🔖 の一覧が空で予定も無い日は今までどおり送らない(本文の無い queued は予定にならない)
    silence_watchdog(conn)
    gone = add_item(conn, "https://a/gone")
    add_queue(conn, gone, requested_at="2026-07-04T00:00:00Z")

    assert send_backlog(conn, config_with_cap(tmp_path, 2)) is None


def test_dig_backlog_caveat_lines(conn, tmp_path) -> None:
    # 予定があれば入れ替わりの 1 行、予定が翌日の上限に足りなければ digest で埋める 1 行
    now = jst_now("21:30")
    silence_watchdog(conn)
    planned = add_item(conn, "https://a/planned")
    add_dig_reaction(conn, planned, (now - timedelta(days=1)).strftime("%Y-%m-%d"))
    add_body(conn, planned)
    add_queue(conn, planned)
    swap_note = "🗓 明朝 = キューからの予定。朝に新しい 🔖 が入ると入れ替わることがあります"

    short = send_backlog(conn, config_with_cap(tmp_path, 3), now)
    assert swap_note in short.splitlines()
    assert "残り 2 件は明朝のダイジェストの上位から選びます" in short.splitlines()

    set_state(conn, STATE_SURVEY_SENT, "")  # 同じ日にもう一度送る
    full = send_backlog(conn, config_with_cap(tmp_path, 1), now)
    assert swap_note in full.splitlines()
    assert "ダイジェストの上位" not in full

    conn.execute("UPDATE dig_queue SET status = 'passed'")
    set_state(conn, STATE_SURVEY_SENT, "")
    none_planned = send_backlog(conn, config_with_cap(tmp_path, 2), now)
    assert swap_note not in none_planned
    lines = none_planned.splitlines()
    # 注記は行の後に空行で区切って置き、最後に消化のしかた(GH#398)。リプライの案内は出さない
    # (GH#710)
    assert lines[-3:] == [
        "",
        "残り 2 件は明朝のダイジェストの上位から選びます",
        DIG_BACKLOG_READ_NOTE,
    ]


def test_dig_backlog_unchanged_when_daily_cap_zero(conn, tmp_path) -> None:
    # [dig].daily_cap = 0 なら印も予定も出さず、今の一覧のまま。🔖 に無い予定も足さない
    now = jst_now("21:30")
    silence_watchdog(conn)
    item = add_item(conn, "https://a/fresh", title="候補記事")
    add_dig_reaction(conn, item, (now - timedelta(days=1)).strftime("%Y-%m-%d"))
    add_body(conn, item)
    add_queue(conn, item)
    redig = add_item(conn, "https://a/redig", title="調べ直しの記事")
    add_body(conn, redig)
    add_queue(conn, redig, requested_at="2026-07-04T00:00:00Z")

    backlog = send_backlog(conn, config_with_cap(tmp_path, 0), now)

    assert backlog == (
        f'🔖 まだ読んでいない記事(1件)\n{item}. <a href="https://a/fresh">候補記事</a>'
    )  # リプライでの指定の案内は出さない(GH#710)


def test_dig_backlog_plan_only_not_sent_when_daily_cap_zero(conn, tmp_path) -> None:
    silence_watchdog(conn)
    redig = add_item(conn, "https://a/redig")
    add_body(conn, redig)
    add_queue(conn, redig, requested_at="2026-07-04T00:00:00Z")

    assert send_backlog(conn, config_with_cap(tmp_path, 0)) is None


def test_dig_backlog_plan_row_outside_bookmarks_is_escaped(conn, tmp_path) -> None:
    # 🔖 に無い予定の行も、タイトルは escape・URL は属性の escape(設計 04 §1)
    silence_watchdog(conn)
    url = 'https://a/x?q="1"&r=<2>'
    redig = add_item(conn, url, title="<b>危ない</b> & タイトル")
    add_body(conn, redig)
    add_queue(conn, redig, requested_at="2026-07-04T00:00:00Z")

    backlog = send_backlog(conn, config_with_cap(tmp_path, 1))

    line = backlog_line(backlog, redig)
    assert "&lt;b&gt;危ない&lt;/b&gt; &amp; タイトル" in line
    assert "<b>" not in line
    assert 'href="https://a/x?q=&quot;1&quot;&amp;r=&lt;2&gt;"' in line


def test_dig_backlog_does_not_write_queue(conn, tmp_path) -> None:
    # 夜の一覧は読むだけ(キューは変えない。設計 06 §7 の 3)
    now = jst_now("21:30")
    silence_watchdog(conn)
    for i, status in enumerate(("queued", "queued", "done", "passed")):
        item = add_item(conn, f"https://a/{i}")
        add_dig_reaction(conn, item, (now - timedelta(days=1)).strftime("%Y-%m-%d"))
        add_body(conn, item)
        add_queue(conn, item, status)
    conn.commit()
    before = [tuple(row) for row in conn.execute("SELECT * FROM dig_queue ORDER BY item_id")]

    assert send_backlog(conn, config_with_cap(tmp_path, 1), now) is not None

    after = [tuple(row) for row in conn.execute("SELECT * FROM dig_queue ORDER BY item_id")]
    assert after == before


def test_next_morning_plan_matches_morning_queue_selection(conn, tmp_path) -> None:
    # 夜の予定と朝の選定の ①② は同じ関数(GH#349)。③ の digest の上位は夜には含めない
    from app.deepdive import _select_candidates
    from app.dig import next_morning_plan

    config = config_with_cap(tmp_path, 3)
    requested = add_item(conn, "https://a/requested")
    add_body(conn, requested)
    add_queue(conn, requested, requested_at="2026-07-04T00:00:00Z")
    no_body = add_item(conn, "https://a/no-body")
    add_queue(conn, no_body, requested_at="2026-07-05T00:00:00Z")  # 材料不足の指定は予定にしない
    auto = add_item(conn, "https://a/auto")
    add_body(conn, auto)
    add_queue(conn, auto)
    top = add_item(conn, "https://a/digest-top")
    add_body(conn, top)
    day = "2026-07-23"
    digest_id = add_digest(conn, [top])
    conn.execute(
        "UPDATE digests SET digest_date = ?, delivery_status = 'sent' WHERE id = ?",
        (day, digest_id),
    )

    plan = next_morning_plan(conn, config, day)
    morning, skipped = _select_candidates(conn, config, 3, day)

    assert [c.item_id for c in plan] == [requested, auto]
    assert [c.item_id for c in morning] == [requested, auto, top]  # 朝は ③ で埋める
    assert [c.item_id for c in skipped] == [no_body]
    assert next_morning_plan(conn, config_with_cap(tmp_path, 0), day) == []


def test_dig_backlog_splits_many_plan_rows_into_messages(conn, tmp_path) -> None:
    # 予定の行に上限は無い(daily_cap に上限が無い)。1 通に収まらなければ行の単位で分け、
    # 全部の予定を載せ、どの 1 通も台帳に残してリプライを受け付ける。追い掛けも届く
    now = jst_now("21:30")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    silence_watchdog(conn)
    planned = []
    for i in range(60):
        item = add_item(conn, f"https://a/plan-{i}?" + "q" * 300, title="長い題" * 60 + str(i))
        add_body(conn, item)
        add_queue(conn, item, enqueued_at=f"2026-07-01T00:{i:02d}:00Z")
        planned.append(item)
    followup = add_item(conn, "https://a/followup", title="追い掛けの記事")
    add_dig_reaction(conn, followup, yesterday)
    config = config_with_cap(tmp_path, 60)

    api = FakeApi()  # Telegram の長さの制約に反する本文は DeliveryError(GH#343)
    run_due_timers(conn, config, api, logger, now)

    texts = [t for _, t in api.sent]
    positions = [i for i, t in enumerate(texts) if "まだ読んでいない記事" in t]
    assert len(positions) >= 2
    backlog = [texts[i] for i in positions]
    assert backlog[0].startswith("🔖 まだ読んでいない記事(61件)\n")
    assert all(t.startswith("🔖 まだ読んでいない記事(続き)\n") for t in backlog[1:])
    joined = "\n".join(backlog)
    for item in planned:
        assert sum(line.startswith(f"{item}. 🗓 明朝 ") for line in joined.splitlines()) == 1
    # 注記は最後の 1 通。リプライでの指定の案内は出さない(GH#710)
    assert all("入れ替わることがあります" not in t for t in backlog[:-1])
    assert "入れ替わることがあります" in backlog[-1]
    assert all("リプライで指定" not in t for t in backlog)
    recorded = {row["message_id"] for row in conn.execute("SELECT * FROM dig_backlog_messages")}
    assert recorded == {900 + i + 1 for i in positions}
    assert any("深掘りした?" in t for t in texts[positions[-1] + 1 :])  # 追い掛けは一覧の後

    reply = FakeApi([[make_reply_update(f"{planned[0]} はパス", 900 + positions[0] + 1)]])
    poll_once(conn, config, reply, logger)
    status = conn.execute(
        "SELECT status FROM dig_queue WHERE item_id = ?", (planned[0],)
    ).fetchone()["status"]
    assert status == "passed"


def test_dig_backlog_send_failure_does_not_skip_followups(conn, tmp_path) -> None:
    # 一覧の送信に失敗しても追い掛けは送り、失敗は最後に投げ直す(内蔵タイマーの失敗として残る)
    from app.delivery.surveys import send_evening_survey

    class BacklogFailingApi(FakeApi):
        def send_message(self, chat_id, text, *, reply_markup=None):
            if "まだ読んでいない記事" in text:
                raise DeliveryError("Telegram sendMessage が失敗: HTTP 400")
            return super().send_message(chat_id, text, reply_markup=reply_markup)

    now = jst_now("21:30")
    item = add_item(conn, "https://a/followup", title="追い掛けの記事")
    add_dig_reaction(conn, item, (now - timedelta(days=1)).strftime("%Y-%m-%d"))
    api = BacklogFailingApi()

    with pytest.raises(DeliveryError):
        send_evening_survey(conn, config_with_cap(tmp_path, 2), api, logger, now)

    assert any("深掘りした?" in t for _, t in api.sent)
    assert conn.execute("SELECT count(*) AS n FROM dig_backlog_messages").fetchone()["n"] == 0


@pytest.mark.parametrize("followup", ["sent", "send-fails"])
def test_permanent_db_error_is_raised_over_other_failures_of_the_evening(
    conn, tmp_path, monkeypatch, caplog, followup
) -> None:
    # GH#731: 一覧の送信の失敗が先にあり、追い掛けの送信も失敗しても、その間に起きた恒久的な DB
    # エラーを投げる。ログには、読めなかった列の値を含みうる例外の本文を残さない
    class EveningApi(FakeApi):
        def send_message(self, chat_id, text, *, reply_markup=None):
            if "まだ読んでいない記事" in text:
                raise DeliveryError("HTTP 400")
            if followup == "send-fails":
                raise KeyError("title")
            return super().send_message(chat_id, text, reply_markup=reply_markup)

    def broken(*args):
        raise sqlite3.OperationalError("Could not decode column with text '記事の本文'")

    now = jst_now("21:30")
    item = add_item(conn, "https://a/followup", title="追い掛けの記事")
    add_dig_reaction(conn, item, (now - timedelta(days=1)).strftime("%Y-%m-%d"))
    monkeypatch.setattr(surveys_module, "_followup_keyboards", broken)
    api = EveningApi()

    with (
        caplog.at_level(logging.DEBUG, logger=logger.name),
        pytest.raises(sqlite3.OperationalError, match="Could not decode"),
    ):
        surveys_module.send_evening_survey(conn, config_with_cap(tmp_path, 2), api, logger, now)

    assert len(api.sent) == (1 if followup == "sent" else 0)
    assert (
        "ボタンを決められない(付けずに送る): OperationalError (app/delivery/surveys.py:"
        in caplog.text
    )
    assert "記事の本文" not in caplog.text


def test_unexpected_error_of_the_evening_is_raised_over_send_failure(conn, tmp_path) -> None:
    # GH#731: 一覧の送信の失敗が先にあっても、追い掛けで起きた想定外の例外を翌朝に知らせられる
    class BrokenFollowupApi(FakeApi):
        def send_message(self, chat_id, text, *, reply_markup=None):
            if "まだ読んでいない記事" in text:
                raise DeliveryError("HTTP 400")
            raise KeyError("title")

    now = jst_now("21:30")
    item = add_item(conn, "https://a/followup", title="追い掛けの記事")
    add_dig_reaction(conn, item, (now - timedelta(days=1)).strftime("%Y-%m-%d"))

    with pytest.raises(KeyError):
        run_due_timers(conn, config_with_cap(tmp_path, 2), BrokenFollowupApi(), logger, now)

    assert surveys_module.timer_failures(conn)["夜アンケート"] == now


def test_permanent_db_error_of_old_cursor_is_raised_over_record_failure(
    conn, tmp_path, monkeypatch
) -> None:
    # GH#731: 古い記事の枠の続きを保存するときの恒久的な DB エラーを、台帳への記録で起きた
    # sqlite3 以外の例外(INTEGER に入らない id の OverflowError)に隠さない。追い掛けは送る
    class HugeIdApi(FakeApi):
        def send_message(self, chat_id, text, *, reply_markup=None):
            super().send_message(chat_id, text, reply_markup=reply_markup)
            return 2**63

    def broken(conn_, key, value):
        raise sqlite3.OperationalError("disk I/O error")

    now = datetime(2026, 11, 30, 21, 30, tzinfo=JST)
    old_backlog(conn, 45)
    item = add_item(conn, "https://a/followup", title="追い掛けの記事")
    add_dig_reaction(conn, item, "2026-11-29")
    monkeypatch.setattr(surveys_module, "set_state", broken)
    api = HugeIdApi()

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        surveys_module.send_evening_survey(conn, config_with_cap(tmp_path, 2), api, logger, now)

    assert ["深掘りした?" in text for _, text in api.sent] == [False, True]


def test_dig_backlog_plans_item_dug_today_and_requested_again(conn, tmp_path) -> None:
    # 夜の予定は翌朝の暦日で選ぶ。今日掘って指定し直した item は、今日の日付で選ぶと同日の
    # 実行済みとして外れるが、翌朝には掘るので予定に出す(GH#349)
    from app.delivery.surveys import send_evening_survey

    now = datetime(2026, 7, 22, 21, 30, tzinfo=JST)
    item = add_item(conn, "https://a/redig", title="今日掘った記事")
    add_body(conn, item)
    add_queue(conn, item, requested_at="2026-07-22T11:00:00Z")  # 夜 20:00 JST に指定し直した
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, created_at,"
        " published_at, message_id, dig_date)"
        " VALUES (?, 'n', 'カード', '2026-07-21T22:00:00Z', '2026-07-21T22:00:01Z',"
        " 800, '2026-07-22')",
        (item,),
    )  # created_at は UTC。+9h で JST 2026-07-22 の朝 = 今日の実行
    api = FakeApi()

    send_evening_survey(conn, config_with_cap(tmp_path, 2), api, logger, now)

    backlog = next(t for _, t in api.sent if "まだ読んでいない記事" in t)
    assert backlog_line(backlog, item).startswith(f"{item}. 🗓 明朝 ")


# --- 未消化一覧の skip のボタン(GH#349。設計 06 §2・04 §3) ---


def sent_backlog(conn, config: Config, now: datetime | None = None):
    """夜アンケートを送り、未消化一覧の (message_id, 本文, reply_markup) を送った順に返す。"""
    api = FakeApi()
    run_due_timers(conn, config, api, logger, now or jst_now("21:30"))
    return [
        (900 + position + 1, text, markup)
        for position, ((_, text), markup) in enumerate(zip(api.sent, api.markups, strict=True))
        if "まだ読んでいない記事" in text
    ]


def planned_ids_in(text: str) -> list[int]:
    """1 通の本文の明朝の予定の行の番号(載せた順)。"""
    return [
        int(line.split(".", 1)[0]) for line in text.splitlines() if re.match(r"\d+\. 🗓 明朝 ", line)
    ]


def button_ids(markup: dict | None, code: str) -> list[int]:
    """1 通のボタンのうち、callback_data が b:{id}:{code} のものの番号(載せた順)。"""
    if markup is None:
        return []
    return [
        int(button["callback_data"].split(":")[1])
        for row in markup["inline_keyboard"]
        for button in row
        if button["callback_data"].endswith(f":{code}")
    ]


def skip_ids(markup: dict | None) -> list[int]:
    return button_ids(markup, "p")


def now_ids(markup: dict | None) -> list[int]:
    return button_ids(markup, "n")


def button_count(markup: dict | None) -> int:
    return 0 if markup is None else sum(len(row) for row in markup["inline_keyboard"])


def _button(text: str, data: str, checked: bool) -> dict:
    return {"text": text + (" ✓" if checked else ""), "callback_data": data}


def read_button(item_id: int, *, read: bool = False) -> dict:
    """一覧の行の ✅ 読んだ(カードを送ったことがある行。GH#409)。読んだなら ✓ で取り消し。"""
    return _button(f"✅ {item_id} を読んだ", f"b:{item_id}:{'u' if read else 'r'}", read)


def dismiss_button(item_id: int, *, dismissed: bool = False) -> dict:
    """一覧の行の 👎 不要(どの行にも。GH#409)。不要にしてあれば ✓ で取り消し。"""
    return _button(f"👎 {item_id} は不要", f"b:{item_id}:{'y' if dismissed else 'x'}", dismissed)


def plan_buttons(
    item_id: int,
    *,
    skip: bool = False,
    passed: bool = False,
    now: bool = False,
    read: bool | None = None,
    dismissed: bool = False,
) -> list[dict]:
    """明朝の予定の行のボタン(⚡ 今すぐ・✅ 読んだ・👎 不要。GH#388・GH#409)。

    read = None はカードの無い行(✅ 読んだを付けない)。skip = True は、⏭️ 外す(GH#349)の付いた
    前の一覧の行(GH#710 で新しい一覧には付けない)。passed はその ⏭️ に付く ✓。
    """
    return [
        _button(f"⚡ {item_id} を今すぐ", f"b:{item_id}:n", now),
        *([_button(f"⏭️ {item_id} を外す", f"b:{item_id}:p", passed)] if skip else []),
        *([] if read is None else [read_button(item_id, read=read)]),
        dismiss_button(item_id, dismissed=dismissed),
    ]


def with_skip(markup: dict, *item_ids: int) -> dict:
    """GH#710 より前に送った一覧の盤面にする。item_ids の行の ⚡ 今すぐの後ろに ⏭️ 外すを足す。

    前の一覧の予定の行は ⚡ 今すぐ・⏭️ 外す・✅ 読んだ・👎 不要の順だった。押された 1 通の盤面に
    その行の ⏭️ があれば、poller は今までどおり受け付ける。
    """
    rows = []
    for row in markup["inline_keyboard"]:
        row = list(row)
        for item_id in item_ids:
            if any(b.get("callback_data", "").startswith(f"b:{item_id}:") for b in row):
                position = next(
                    (i + 1 for i, b in enumerate(row) if b["callback_data"] == f"b:{item_id}:n"), 0
                )
                row.insert(position, _button(f"⏭️ {item_id} を外す", f"b:{item_id}:p", False))
        rows.append(row)
    return {"inline_keyboard": rows}


def now_buttons(
    item_id: int, *, now: bool = False, read: bool | None = None, dismissed: bool = False
) -> list[dict]:
    """予定でない行の今すぐのボタン(GH#388)と、✅ 読んだ・👎 不要(GH#409)。"""
    return [
        _button(f"⚡ {item_id} を今すぐ", f"b:{item_id}:n", now),
        *([] if read is None else [read_button(item_id, read=read)]),
        dismiss_button(item_id, dismissed=dismissed),
    ]


def add_queued_bookmark(conn, url: str, *, enqueued_at: str, **queue) -> int:
    item = add_item(conn, url, title=f"記事 {url}")
    add_dig_reaction(conn, item, (jst_now() - timedelta(days=1)).strftime("%Y-%m-%d"))
    add_body(conn, item)
    add_queue(conn, item, enqueued_at=enqueued_at, **queue)
    return item


def skip_press(
    item_id: int,
    message_id: object,
    markup: dict | None,
    *,
    update_id: int = 1,
    from_id: int = OWNER_ID,
    chat_id: object = CHAT_ID,
) -> dict:
    """skip のボタンの callback。Telegram は押されたメッセージの reply_markup も渡す。"""
    message: dict = {"message_id": message_id, "chat": {"id": chat_id}}
    if markup is not None:
        message["reply_markup"] = markup
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb{update_id}",
            "from": {"id": from_id},
            "data": f"b:{item_id}:p",
            "message": message,
        },
    }


def queue_row(conn, item_id: int) -> sqlite3.Row:
    return conn.execute("SELECT * FROM dig_queue WHERE item_id = ?", (item_id,)).fetchone()


def test_plan_rows_have_no_skip_button(conn, tmp_path) -> None:
    # 「明朝」の行に ⏭️ 外すは付けない(GH#710。使われず、👎 不要が予定からも外す)。⏳ 待ちの行は
    # 今すぐだけ(GH#388)、⚠️ 本文なしの行には付けない。👎 不要はどの行にも付く(本文の無い行も
    # 一覧から消せる。GH#409)
    silence_watchdog(conn)
    first = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-03T00:00:00Z")
    second = add_queued_bookmark(conn, "https://a/2", enqueued_at="2026-07-02T00:00:00Z")
    waiting = add_queued_bookmark(conn, "https://a/3", enqueued_at="2026-07-01T00:00:00Z")
    no_body = add_item(conn, "https://x.com/i/web/status/77")  # 取り直せない(GH#446)
    add_dig_reaction(conn, no_body, (jst_now() - timedelta(days=1)).strftime("%Y-%m-%d"))

    [(_, text, markup)] = sent_backlog(conn, config_with_cap(tmp_path, 2))

    assert planned_ids_in(text) == [first, second]
    assert "⏳ 待ち " in backlog_line(text, waiting)
    assert "⚠️ 本文なし " in backlog_line(text, no_body)
    assert markup == {
        "inline_keyboard": [
            plan_buttons(first),
            plan_buttons(second),
            [dismiss_button(no_body)],
            now_buttons(waiting),
        ]
    }
    assert skip_ids(markup) == []
    biggest = 2**63 - 1  # SQLite の id の最大でも callback_data は 64 バイト以内(設計 04 §3)
    assert len(f"b:{biggest}:p".encode()) <= 64
    assert len(f"b:{biggest}:n".encode()) <= 64
    assert all(len(f"b:{biggest}:{code}".encode()) <= 64 for code in "ruxy")


def test_no_skip_buttons_without_plan_or_when_daily_cap_zero(conn, tmp_path) -> None:
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-03T00:00:00Z")

    [(_, _, stopped)] = sent_backlog(conn, config_with_cap(tmp_path, 0))
    assert stopped is None  # [dig].daily_cap = 0 は今の一覧のまま(設計 06 §2)

    conn.execute("UPDATE dig_queue SET status = 'passed' WHERE item_id = ?", (item,))
    set_state(conn, STATE_SURVEY_SENT, "")  # 同じ日にもう一度送る
    [(_, text, no_plan)] = sent_backlog(conn, config_with_cap(tmp_path, 2))
    assert planned_ids_in(text) == []
    assert no_plan == {"inline_keyboard": [[dismiss_button(item)]]}  # 👎 不要だけ(GH#409)


def test_plan_row_buttons_follow_rows_when_list_is_split(conn, tmp_path) -> None:
    # 一覧が複数通に分かれても(GH#349)、どの 1 通も、その 1 通に載せた予定の行のボタンだけを持つ
    silence_watchdog(conn)
    planned = []
    for i in range(60):
        item = add_queued_bookmark(
            conn, f"https://a/plan-{i}?" + "q" * 300, enqueued_at=f"2026-07-01T00:{i:02d}:00Z"
        )
        conn.execute(
            "UPDATE analyses SET title_ja = ? WHERE item_id = ?", ("長い題" * 60 + str(i), item)
        )
        planned.append(item)

    messages = sent_backlog(conn, config_with_cap(tmp_path, 60))

    assert len(messages) >= 2
    for _, text, markup in messages:
        assert now_ids(markup) == planned_ids_in(text)
        assert skip_ids(markup) == []  # GH#710
    assert sorted(i for _, _, markup in messages for i in now_ids(markup)) == sorted(planned)
    assert all(markup is not None for _, _, markup in messages[:-1])


def test_plan_row_buttons_per_message_are_capped(conn, tmp_path) -> None:
    # 短い行なら 1 通に多くの行が入る。ボタンは 1 通に DIG_BACKLOG_MAX_BUTTONS 個までにし、
    # 超える分は次の 1 通に分ける(Telegram の inline keyboard の上限)
    from app.delivery.surveys import DIG_BACKLOG_MAX_BUTTONS

    silence_watchdog(conn)
    count = DIG_BACKLOG_MAX_BUTTONS * 2 + 3
    planned = [
        add_queued_bookmark(
            conn, f"https://a/{i}", enqueued_at=f"2026-07-01T{i // 60:02d}:{i % 60:02d}:00Z"
        )
        for i in range(count)
    ]
    conn.execute("UPDATE analyses SET title_ja = 't'")

    messages = sent_backlog(conn, config_with_cap(tmp_path, count))

    # 予定の行は ⚡ 今すぐ・👎 不要の 2 つ(GH#388・GH#409。⏭️ 外すは GH#710 で外した)なので、
    # 1 通に上限の半分の行まで
    per_message = DIG_BACKLOG_MAX_BUTTONS // 2
    assert [len(now_ids(markup)) for _, _, markup in messages] == (
        [per_message] * (count // per_message) + [count % per_message]
    )
    assert all(button_count(markup) <= DIG_BACKLOG_MAX_BUTTONS for _, _, markup in messages)
    for _, text, markup in messages:
        assert now_ids(markup) == planned_ids_in(text)
    assert sorted(i for _, _, markup in messages for i in now_ids(markup)) == sorted(planned)
    assert messages[0][1].startswith(f"🔖 まだ読んでいない記事({count}件)\n")
    assert all(t.startswith("🔖 まだ読んでいない記事(続き)\n") for _, t, _ in messages[1:])
    assert all("リプライで指定" not in t for _, t, _ in messages)


def add_question(conn) -> int:
    """受け付け済みの質問を 1 件作り、id を返す(受付の順序の印の比較用。GH#235)。"""
    card_item = add_item(conn, "https://a/card")
    dig_id = conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, message_id) "
        "VALUES (?, 'note', 'カード', 700)",
        (card_item,),
    ).lastrowid
    return conn.execute(
        "INSERT INTO dig_questions (dig_result_id, question, question_message_id) "
        "VALUES (?, '質問', 81)",
        (dig_id,),
    ).lastrowid


def test_skip_button_passes_like_reply(conn, tmp_path) -> None:
    # 押した後はリプライのパスと同じ(status = passed。観点・requested_at・受付の順序の印)。
    # 未消化は変えないので、次の夜の一覧に ⏭️ パスで残る。盤面は押したボタンに ✓
    silence_watchdog(conn)
    by_button = add_queued_bookmark(
        conn,
        "https://a/1",
        enqueued_at="2026-07-01T00:00:00Z",
        requested_at="2026-07-04T00:00:00Z",
    )
    by_reply = add_queued_bookmark(
        conn,
        "https://a/2",
        enqueued_at="2026-07-01T00:00:00Z",
        requested_at="2026-07-03T00:00:00Z",
    )
    conn.execute("UPDATE dig_queue SET angle = '運用の観点'")
    question_id = add_question(conn)
    config = config_with_cap(tmp_path, 2)
    [(message_id, text, markup)] = sent_backlog(conn, config)
    markup = with_skip(markup, by_button, by_reply)  # GH#710 より前の一覧
    assert planned_ids_in(text) == [by_button, by_reply]

    api = FakeApi(
        [
            [skip_press(by_button, message_id, markup, update_id=1)],
            [make_reply_update(f"{by_reply} はパス", message_id, update_id=2)],
        ]
    )
    poll_once(conn, config, api, logger)
    poll_once(conn, config, api, logger)

    button_row, reply_row = queue_row(conn, by_button), queue_row(conn, by_reply)
    assert (button_row["status"], button_row["angle"], button_row["requested_at"]) == (
        "passed",
        "運用の観点",
        "2026-07-04T00:00:00Z",
    )
    assert (reply_row["status"], reply_row["angle"], reply_row["requested_at"]) == (
        "passed",
        "運用の観点",
        "2026-07-03T00:00:00Z",
    )
    assert button_row["backlog_op_question_id"] == question_id
    assert reply_row["backlog_op_question_id"] == question_id
    kinds = {
        row["kind"]
        for row in conn.execute("SELECT kind FROM signals WHERE item_id = ?", (by_button,))
    }
    assert kinds == {"reaction"}  # signals には書かない
    assert api.answered == [
        ("cb1", f"⏭️ {by_button} を外しました(戻すときは一覧へ「{by_button} も」とリプライ)")
    ]
    assert api.edited == [
        (
            CHAT_ID,
            message_id,
            {
                "inline_keyboard": [
                    plan_buttons(by_button, skip=True, passed=True),
                    plan_buttons(by_reply, skip=True),
                ]
            },
        )
    ]

    set_state(conn, STATE_SURVEY_SENT, "")  # 次の夜の一覧には ⏭️ パスで残る
    [(_, next_text, _)] = sent_backlog(conn, config)
    assert "⏭️ パス <a " in backlog_line(next_text, by_button)


def test_skip_button_keeps_checks_and_is_idempotent_and_undoable(conn, tmp_path) -> None:
    # 前に押したボタンの ✓ は残る。二重押しは外し済みと知らせ、戻すのはリプライ(「{id} も」)
    silence_watchdog(conn)
    first = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-02T00:00:00Z")
    second = add_queued_bookmark(conn, "https://a/2", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    markup = with_skip(markup, first, second)  # GH#710 より前の一覧

    api = FakeApi(
        [
            [skip_press(first, message_id, markup, update_id=1)],
            [skip_press(second, message_id, markup, update_id=2)],
            [skip_press(first, message_id, markup, update_id=3)],
        ]
    )
    for _ in range(3):
        poll_once(conn, config, api, logger)

    assert queue_row(conn, first)["status"] == "passed"
    assert queue_row(conn, second)["status"] == "passed"
    assert api.answered[2] == ("cb3", f"⏭️ {first} は外し済みです")
    board = [BacklogButtons(item, now=True, skip=True, dismiss=True) for item in (first, second)]
    both_checked = backlog_keyboard(board, passed={first, second})
    assert [markup for _, _, markup in api.edited] == [
        backlog_keyboard(board, passed={first}),
        both_checked,
        both_checked,
    ]

    undo = FakeApi([[make_reply_update(f"{first} も", message_id, update_id=4)]])
    poll_once(conn, config, undo, logger)
    assert queue_row(conn, first)["status"] == "queued"

    again = FakeApi([[skip_press(first, message_id, markup, update_id=5)]])
    poll_once(conn, config, again, logger)
    assert queue_row(conn, first)["status"] == "passed"
    assert again.answered[0][1].startswith(f"⏭️ {first} を外しました")


def test_skip_button_on_previous_nights_list_is_accepted(conn, tmp_path) -> None:
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    conn.execute(
        "INSERT INTO dig_backlog_messages (message_id, sent_date) VALUES (321, '2026-07-01')"
    )

    api = FakeApi([[skip_press(item, 321, backlog_keyboard([BacklogButtons(item, True, True)]))]])
    poll_once(conn, config_with_cap(tmp_path, 2), api, logger)

    assert queue_row(conn, item)["status"] == "passed"


@pytest.mark.parametrize(
    ("press", "answered"),
    [
        # allowlist 外(設計 04 §6): 応答も返さない
        ({"from_id": OWNER_ID + 1}, []),
        # 未消化一覧として送っていないメッセージ(callback_data だけを信じない)
        ({"message_id": 9999}, [("cb1", "⚠️ この一覧には対応できません")]),
        ({"message_id": "901"}, [("cb1", "⚠️ この一覧には対応できません")]),
        # owner の chat 以外
        ({"chat_id": CHAT_ID + 1}, [("cb1", "⚠️ この一覧には対応できません")]),
    ],
)
def test_skip_button_rejected_unless_owner_presses_recorded_list(
    conn, tmp_path, press, answered
) -> None:
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    markup = with_skip(markup, item)  # GH#710 より前の一覧(盤面に ⏭️ があっても照合で拒む)
    options = {"message_id": message_id, **press}

    api = FakeApi([[skip_press(item, options.pop("message_id"), markup, **options)]])
    poll_once(conn, config, api, logger)

    row = queue_row(conn, item)
    assert (row["status"], row["backlog_op_question_id"]) == ("queued", None)
    assert api.answered == answered
    assert api.edited == []


def test_skip_button_without_message_is_rejected(conn, tmp_path) -> None:
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    sent_backlog(conn, config)
    update = skip_press(item, 0, None)
    del update["callback_query"]["message"]

    api = FakeApi([[update]])
    poll_once(conn, config, api, logger)

    assert queue_row(conn, item)["status"] == "queued"
    assert api.answered == [("cb1", "⚠️ この一覧には対応できません")]


@pytest.mark.parametrize(
    ("status", "answered"),
    [
        ("done", "✅ {id} はもう掘り終えています"),  # 朝に掘り終えた後の古い一覧
        (None, "⚠️ この番号は深掘りのキューにありません"),  # 偽造・壊れた data
    ],
)
def test_skip_button_for_item_out_of_queue_writes_nothing(conn, tmp_path, status, answered) -> None:
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    markup = with_skip(markup, item)  # GH#710 より前の一覧
    if status is None:
        conn.execute("DELETE FROM dig_queue")
    else:
        conn.execute("UPDATE dig_queue SET status = ? WHERE item_id = ?", (status, item))
    before = [tuple(row) for row in conn.execute("SELECT * FROM dig_queue")]

    api = FakeApi([[skip_press(item, message_id, markup)]])
    poll_once(conn, config, api, logger)

    assert [tuple(row) for row in conn.execute("SELECT * FROM dig_queue")] == before
    assert api.answered == [("cb1", answered.format(id=item))]
    assert api.edited == []


def test_redelivered_skip_press_is_safe(conn, tmp_path, monkeypatch) -> None:
    # GH#181: 反映した後、offset を保存する前に止まると同じ callback が再配達される。
    # キューは passed のまま、外し済みとして知らせ、offset を進める
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    markup = with_skip(markup, item)  # GH#710 より前の一覧
    api = RedeliveringApi([skip_press(item, message_id, markup, update_id=7)])
    stop_before_saving_offset(monkeypatch)

    with pytest.raises(_Stopped):
        poll_once(conn, config, api, logger)
    poll_once(conn, config, api, logger)  # 再起動の後

    assert api.offsets == [None, None]  # 同じ callback が再配達された
    assert queue_row(conn, item)["status"] == "passed"
    assert [text for _, text in api.answered] == [
        f"⏭️ {item} を外しました(戻すときは一覧へ「{item} も」とリプライ)",
        f"⏭️ {item} は外し済みです",
    ]
    assert saved_offset(conn) == "8"


def test_skip_button_db_failure_answers_warning(conn, tmp_path, monkeypatch) -> None:
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    markup = with_skip(markup, item)  # GH#710 より前の一覧

    def locked(conn, instructions):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(poller_backlog, "apply_instructions", locked)
    api = FakeApi([[skip_press(item, message_id, markup)]])
    poll_once(conn, config, api, logger)

    assert queue_row(conn, item)["status"] == "queued"
    assert api.answered == [("cb1", "⚠️ 外せませんでした。もう一度押してください")]
    assert api.edited == []
    assert saved_offset(conn) == "2"  # 押し直せば済むので、再配達を待たずに進める


@pytest.mark.parametrize(
    "markup", [None, {"inline_keyboard": "x"}, {"inline_keyboard": [[{"callback_data": 1}]]}]
)
def test_skip_button_with_unreadable_markup_is_refused(conn, tmp_path, markup) -> None:
    # 盤面を読めないと、その行のボタンを押したと確かめられないので受け付けない(GH#411。前は盤面を
    # 差し替えずにパスだけ反映していた)。Telegram は押されたメッセージの盤面を付けて送る
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, _)] = sent_backlog(conn, config)

    api = FakeApi([[skip_press(item, message_id, markup)]])
    poll_once(conn, config, api, logger)

    assert queue_row(conn, item)["status"] == "queued"
    assert api.answered == [("cb1", "⚠️ この一覧には対応できません")]
    assert api.edited == []


# --- 未消化一覧の今すぐのボタン(GH#388。設計 06 §2〜3・04 §3) ---


def now_press(item_id: int, message_id: object, markup: dict | None, **options) -> dict:
    update = skip_press(item_id, message_id, markup, **options)
    update["callback_query"]["data"] = f"b:{item_id}:n"
    return update


def test_now_buttons_on_rows_that_can_be_dug(conn, tmp_path) -> None:
    # 今すぐは、本文があり、掘り終えておらず、パスもしていない行に付ける(明朝・⏳ 待ち・印なし)
    silence_watchdog(conn)
    yesterday = (jst_now() - timedelta(days=1)).strftime("%Y-%m-%d")
    planned = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-03T00:00:00Z")
    waiting = add_queued_bookmark(conn, "https://a/2", enqueued_at="2026-07-02T00:00:00Z")
    rows = {}
    for name in ("plain", "done", "passed", "no_body"):
        # 本文なしの行は、リンク先から取り直せない X の投稿(GH#446)
        url = "https://x.com/i/web/status/5" if name == "no_body" else f"https://a/{name}"
        rows[name] = add_item(conn, url, title=f"記事-{name}")
        add_dig_reaction(conn, rows[name], yesterday)
        if name != "no_body":
            add_body(conn, rows[name])
    add_queue(conn, rows["done"], "done")
    add_queue(conn, rows["passed"], "passed")

    [(_, text, markup)] = sent_backlog(conn, config_with_cap(tmp_path, 1))

    assert planned_ids_in(text) == [planned]
    assert skip_ids(markup) == []  # GH#710
    assert sorted(now_ids(markup)) == sorted([planned, waiting, rows["plain"]])
    assert markup["inline_keyboard"][0] == plan_buttons(planned)


def test_now_button_accepts_request_and_kicks_worker(conn, tmp_path) -> None:
    silence_watchdog(conn)
    planned = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-02T00:00:00Z")
    waiting = add_queued_bookmark(conn, "https://a/2", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 1)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    before = queue_row(conn, waiting)
    worker = FakeWorker()

    api = FakeApi([[now_press(waiting, message_id, markup)]])
    poll_once(conn, config, api, logger, dig_now_worker=worker)

    row = queue_row(conn, waiting)
    assert row["now_requested_at"] is not None
    assert (row["status"], row["updated_at"]) == (before["status"], before["updated_at"])
    assert api.answered == [("cb1", f"⚡ {waiting} を今すぐ掘ります。数分でカードが届きます")]
    assert worker.kicks == 1
    assert api.edited == [
        (
            CHAT_ID,
            message_id,
            {"inline_keyboard": [plan_buttons(planned), now_buttons(waiting, now=True)]},
        )
    ]


def test_now_button_twice_answers_accepted_once(conn, tmp_path) -> None:
    # 二重押し・再配達は受け付け済みとして答え、起動し直さない
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    worker = FakeWorker()

    api = FakeApi(
        [
            [now_press(item, message_id, markup, update_id=1)],
            [now_press(item, message_id, markup, update_id=2)],
        ]
    )
    poll_once(conn, config, api, logger, dig_now_worker=worker)
    poll_once(conn, config, api, logger, dig_now_worker=worker)

    assert [text for _, text in api.answered] == [
        f"⚡ {item} を今すぐ掘ります。数分でカードが届きます",
        f"⚡ {item} は受け付け済みです(数分でカードが届きます)",
    ]
    assert worker.kicks == 1


def test_now_button_answer_shows_requests_ahead(conn, tmp_path) -> None:
    # 今すぐの深掘りは 1 件ずつ順に作る。続けて押した 2 件目以降は、前に待っている件数と
    # 届く目安を答える(GH#396)。前の件が無いときは今までの答えのまま
    silence_watchdog(conn)
    items = [
        add_queued_bookmark(conn, f"https://a/{i}", enqueued_at=f"2026-07-0{i}T00:00:00Z")
        for i in (1, 2, 3)
    ]
    config = config_with_cap(tmp_path, 1)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    worker = FakeWorker()
    first, second, third = items

    presses = [first, second, third, third]
    api = FakeApi(
        [
            [now_press(item, message_id, markup, update_id=index)]
            for index, item in enumerate(presses, start=1)
        ]
    )
    for _ in presses:
        poll_once(conn, config, api, logger, dig_now_worker=worker)
    conn.execute(  # 先頭を作り始めた(作っている途中も前の件に数える)
        "UPDATE dig_queue SET now_started_at = '2026-07-22T00:00:00Z' WHERE item_id = ?",
        (first,),
    )
    later = FakeApi([[now_press(second, message_id, markup, update_id=5)]])
    poll_once(conn, config, later, logger, dig_now_worker=worker)

    assert [text for _, text in api.answered + later.answered] == [
        f"⚡ {first} を今すぐ掘ります。数分でカードが届きます",
        f"⚡ {second} を受け付けました。前に 1 件あり、順番に作ります(8 分ほどで届きます)",
        f"⚡ {third} を受け付けました。前に 2 件あり、順番に作ります(12 分ほどで届きます)",
        f"⚡ {third} は受け付け済みです(前に 2 件。12 分ほどで届きます)",
        f"⚡ {second} は受け付け済みです(前に 1 件。8 分ほどで届きます)",
    ]
    assert worker.kicks == 3  # 起動するのは受け付けたときだけ


def test_skip_after_now_cancels_request(conn, tmp_path) -> None:
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    markup = with_skip(markup, item)  # GH#710 より前の一覧

    api = FakeApi(
        [
            [now_press(item, message_id, markup, update_id=1)],
            [skip_press(item, message_id, markup, update_id=2)],
        ]
    )
    poll_once(conn, config, api, logger, dig_now_worker=FakeWorker())
    poll_once(conn, config, api, logger, dig_now_worker=FakeWorker())

    row = queue_row(conn, item)
    assert (row["status"], row["now_requested_at"]) == ("passed", None)
    assert api.edited[-1][2] == {"inline_keyboard": [plan_buttons(item, skip=True, passed=True)]}


@pytest.mark.parametrize(
    ("setup", "answered"),
    [
        ("done", "✅ {id} はもう掘り終えています"),
        ("running", "⚡ {id} は作成中です"),
        ("dug_today", "🗓 {id} は今日もう掘りました(掘り直しは明日以降)"),
        ("no_body", "⚠️ {id} は本文が無いため掘れません"),
    ],
)
def test_now_button_refusals(conn, tmp_path, setup, answered) -> None:
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    if setup == "done":
        conn.execute("UPDATE dig_queue SET status = 'done'")
    elif setup == "running":
        conn.execute(
            "UPDATE dig_queue SET now_requested_at = '2026-07-01T00:00:00Z', "
            "now_started_at = '2026-07-01T00:00:01Z'"
        )
    elif setup == "dug_today":
        conn.execute(
            "INSERT INTO dig_results (item_id, note_name, card_text, dig_date) "
            "VALUES (?, 'n', 'カード', ?)",
            (item, today_jst()),
        )
    else:
        # 本文が消え、リンク先からも取り直せない(X の投稿そのもの。GH#446)
        conn.execute("DELETE FROM documents")
        conn.execute("UPDATE items SET canonical_url = 'https://x.com/i/web/status/3'")
    columns = "item_id, status, angle, requested_at, updated_at, now_requested_at, now_started_at"
    before = [tuple(row) for row in conn.execute(f"SELECT {columns} FROM dig_queue")]
    worker = FakeWorker()

    api = FakeApi([[now_press(item, message_id, markup)]])
    poll_once(conn, config, api, logger, dig_now_worker=worker)

    assert [tuple(row) for row in conn.execute(f"SELECT {columns} FROM dig_queue")] == before
    assert api.answered == [("cb1", answered.format(id=item))]
    assert worker.kicks == 0


def test_now_button_on_unsent_dig_starts_dig_now(conn, tmp_path) -> None:
    # 作り終えてカードを送れていない記事は、掘り終えたと言い切らず、公開と送信を進める(GH#730)
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    conn.execute("UPDATE dig_queue SET status = 'done'")
    add_card(conn, item, message_id=None)
    worker = FakeWorker()

    api = FakeApi([[now_press(item, message_id, markup)]])
    poll_once(conn, config, api, logger, dig_now_worker=worker)

    assert api.answered == [("cb1", NOW_UNSENT.format(id=item))]
    assert worker.kicks == 1
    [(_, _, board)] = api.edited
    assert board == {"inline_keyboard": [plan_buttons(item, now=True)]}  # 掘り終えたときと同じ ✓

    conn.execute("UPDATE dig_results SET message_id = 700")
    sent = FakeApi([[now_press(item, message_id, markup, update_id=2)]])
    poll_once(conn, config, sent, logger, dig_now_worker=worker)

    assert sent.answered == [("cb2", f"✅ {item} はもう掘り終えています")]
    assert worker.kicks == 1


@pytest.mark.parametrize(
    ("press", "answered"),
    [
        ({"from_id": OWNER_ID + 1}, []),  # allowlist 外(設計 04 §6): 応答も返さない
        ({"message_id": 9999}, [("cb1", "⚠️ この一覧には対応できません")]),
        ({"chat_id": CHAT_ID + 1}, [("cb1", "⚠️ この一覧には対応できません")]),
    ],
)
def test_now_button_rejected_unless_owner_presses_recorded_list(
    conn, tmp_path, press, answered
) -> None:
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    options = {"message_id": message_id, **press}

    api = FakeApi([[now_press(item, options.pop("message_id"), markup, **options)]])
    poll_once(conn, config, api, logger, dig_now_worker=FakeWorker())

    assert queue_row(conn, item)["now_requested_at"] is None
    assert api.answered == answered
    assert api.edited == []


def test_now_button_refused_when_dig_is_off(conn, tmp_path) -> None:
    # 前の一覧のボタンを、深掘りの段を止めた後に押した
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    [(message_id, _, markup)] = sent_backlog(conn, config_with_cap(tmp_path, 2))

    api = FakeApi([[now_press(item, message_id, markup)]])
    poll_once(conn, config_with_cap(tmp_path, 0), api, logger, dig_now_worker=FakeWorker())

    assert queue_row(conn, item)["now_requested_at"] is None
    assert api.answered == [("cb1", "深掘りをしない設定です")]


def test_now_button_db_failure_answers_warning(conn, tmp_path, monkeypatch) -> None:
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(poller_backlog, "request_dig_now", locked)
    worker = FakeWorker()
    api = FakeApi([[now_press(item, message_id, markup)]])
    poll_once(conn, config, api, logger, dig_now_worker=worker)

    assert api.answered == [("cb1", "⚠️ 受け付けに失敗、もう一度押してください")]
    assert worker.kicks == 0 and api.edited == []


def test_no_now_button_on_rows_dug_today(conn, tmp_path) -> None:
    # 今日もう掘った item は、押しても受け付けない(同じ日に 2 回は掘らない)のでボタンを付けない。
    # 調べ直しで明朝の予定に戻った行は 👎 不要だけ(⏭️ 外すは GH#710 で外した)
    silence_watchdog(conn)
    now = jst_now("21:30")
    planned = add_queued_bookmark(
        conn,
        "https://a/1",
        enqueued_at="2026-07-03T00:00:00Z",
        requested_at="2026-07-03T00:00:00Z",
    )
    waiting = add_queued_bookmark(conn, "https://a/2", enqueued_at="2026-07-02T00:00:00Z")
    for item in (planned, waiting):
        conn.execute(
            "INSERT INTO dig_results (item_id, note_name, card_text, created_at, dig_date) "
            "VALUES (?, 'n', 'カード', ?, ?)",
            (
                item,
                jst_to_created_at(now.strftime("%Y-%m-%d"), "06:45:00"),
                now.strftime("%Y-%m-%d"),
            ),
        )

    [(_, text, markup)] = sent_backlog(conn, config_with_cap(tmp_path, 1), now)

    assert planned_ids_in(text) == [planned]  # 明朝は翌日なので予定になる(掘り直し)
    assert now_ids(markup) == [] and skip_ids(markup) == []


def test_redelivered_now_press_after_request_closed_is_not_new(conn, tmp_path) -> None:
    # 受け付けた後、offset を保存する前に poller が止まり、その間に依頼が閉じた(作れずに明朝へ
    # 回した)。同じ callback の再配達を新しい依頼にしない(1 回押して 1 回だけ作る)
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-01T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    press = now_press(item, message_id, markup, update_id=7)
    worker = FakeWorker()

    poll_once(conn, config, FakeApi([[press]]), logger, dig_now_worker=worker)
    conn.execute("UPDATE dig_queue SET now_requested_at = NULL")  # 依頼を閉じた
    again = FakeApi([[press]])
    poll_once(conn, config, again, logger, dig_now_worker=worker)

    assert again.answered == [("cb7", f"⚡ {item} は受け付け済みです")]
    assert queue_row(conn, item)["now_requested_at"] is None
    assert worker.kicks == 1


# --- 週 1 回の読んだのまとめ確認(GH#399。設計 04 §4・06 §2) ---


def only_read_confirm_due(conn, now: datetime) -> None:
    """同じ時刻に動く夜アンケート・watchdog・健康診断は送信済みにする(まとめ確認単体の検証用)。"""
    day = now.strftime("%Y-%m-%d")
    for key in (STATE_SURVEY_SENT, STATE_WATCHDOG_NOTIFIED, STATE_SOURCE_REPORT_SENT):
        set_state(conn, key, day)


def add_note(conn, item_id: int, note: str = "感想") -> None:
    conn.execute("INSERT INTO item_notes (item_id, note) VALUES (?, ?)", (item_id, note))


def add_bookmarked(conn, url: str, observed_at: str, *, title: str = "記事") -> int:
    item_id = add_item(conn, url, title=title)
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, item_id, observed_at) VALUES ('bookmark', ?, ?, ?)",
        (url, item_id, observed_at),
    )
    return item_id


def confirm_button(
    data: str, *, message_id: int = 901, chat_id: int = CHAT_ID, update_id: int = 1
) -> dict:
    update = make_callback_update(0, data=data, update_id=update_id)
    update["callback_query"]["message"] = {"message_id": message_id, "chat": {"id": chat_id}}
    return update


def latest_followups(conn) -> dict[int, str]:
    rows = conn.execute(
        "SELECT item_id, value FROM signals WHERE kind = 'followup_dig' ORDER BY created_at, id"
    )
    return {row["item_id"]: row["value"] for row in rows}


def test_read_confirm_lists_unread_items_with_notes_on_sunday(conn, tmp_path) -> None:
    # 対象は未消化で感想のある item だけ。感想の無い未消化と、読んだにした item は載せない
    only_read_confirm_due(conn, SUNDAY)
    newer = add_bookmarked(conn, "https://c/newer", "2026-10-24T00:00:00Z", title="新しい方")
    older = add_item(conn, "https://c/older", title="古い方")
    add_dig_reaction(conn, older, "2026-10-20")
    no_note = add_bookmarked(conn, "https://c/no-note", "2026-10-24T01:00:00Z")
    done = add_bookmarked(conn, "https://c/done", "2026-10-24T02:00:00Z")
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('followup_dig', ?, 'yes', '2026-10-24')",
        (done,),
    )
    for item_id in (newer, older, done):
        add_note(conn, item_id)
    add_note(conn, newer, "2 つ目の感想")
    assert no_note  # 感想の無い未消化
    api = FakeApi()
    config = make_config(tmp_path)

    run_due_timers(conn, config, api, logger, SUNDAY)
    run_due_timers(conn, config, api, logger, SUNDAY + timedelta(minutes=1))  # 同じ日は 1 通

    assert len(api.sent) == 1
    assert api.sent[0][1] == (
        "📝 感想を書いた未消化(2件)\n"
        "感想をリプライした記事です。読み終えたものは ✅ を押すと、夜の一覧から外れます\n"
        "\n"
        f'{newer}. <a href="https://c/newer">新しい方</a>\n'
        f'{older}. <a href="https://c/older">古い方</a>'
    )
    assert api.markups[0] == read_confirm_keyboard([newer, older], ())
    ledger = conn.execute("SELECT * FROM read_confirm_messages").fetchone()
    assert (ledger["message_id"], ledger["sent_date"]) == (901, "2026-10-25")
    assert json.loads(ledger["item_ids"]) == [newer, older]
    assert get_state(conn, STATE_READ_CONFIRM_SENT) == "2026-10-25"


@pytest.mark.parametrize(
    "now",
    [SUNDAY - timedelta(days=1), SUNDAY.replace(hour=20)],  # 土曜 / 夜の時刻の前
)
def test_read_confirm_not_sent_other_times(conn, tmp_path, now) -> None:
    only_read_confirm_due(conn, now)
    add_note(conn, add_bookmarked(conn, "https://c/1", "2026-10-24T00:00:00Z"))
    api = FakeApi()

    run_due_timers(conn, make_config(tmp_path), api, logger, now)

    assert api.sent == []
    assert get_state(conn, STATE_READ_CONFIRM_SENT) is None


def test_read_confirm_skipped_without_candidates(conn, tmp_path) -> None:
    # 対象が無い週は送らず、その日はもう見ない
    only_read_confirm_due(conn, SUNDAY)
    add_bookmarked(conn, "https://c/1", "2026-10-24T00:00:00Z")  # 感想なし
    api = FakeApi()

    run_due_timers(conn, make_config(tmp_path), api, logger, SUNDAY)

    assert api.sent == []
    assert get_state(conn, STATE_READ_CONFIRM_SENT) == "2026-10-25"


def test_read_confirm_caps_rows_and_buttons(conn, tmp_path) -> None:
    only_read_confirm_due(conn, SUNDAY)
    ids = [
        add_bookmarked(conn, f"https://c/{n}", f"2026-10-24T00:{59 - n:02d}:00Z") for n in range(17)
    ]
    for item_id in ids:
        add_note(conn, item_id)
    api = FakeApi()

    run_due_timers(conn, make_config(tmp_path), api, logger, SUNDAY)

    text = api.sent[0][1]
    assert text.startswith("📝 感想を書いた未消化(17件)")
    assert text.endswith("(他 2 件は来週の確認に回します)")
    keyboard = api.markups[0]["inline_keyboard"]
    assert [len(row) for row in keyboard] == [3, 3, 3, 3, 3, 1]
    assert keyboard[0][0] == {"text": f"✅ {ids[0]}", "callback_data": f"c:{ids[0]}:r"}
    assert keyboard[-1] == [{"text": "✅ 全部読んだにする", "callback_data": "c:0:a"}]
    assert (
        json.loads(conn.execute("SELECT item_ids FROM read_confirm_messages").fetchone()[0])
        == ids[:15]
    )


def sent_read_confirm(conn, tmp_path) -> tuple[int, int]:
    """まとめ確認を 1 通送り(message_id 901)、載せた 2 件の item id を返す。"""
    only_read_confirm_due(conn, SUNDAY)
    a = add_bookmarked(conn, "https://c/a", "2026-10-24T01:00:00Z")
    b = add_item(conn, "https://c/b")
    add_dig_reaction(conn, b, "2026-10-20")
    add_note(conn, a)
    add_note(conn, b)
    run_due_timers(conn, make_config(tmp_path), FakeApi(), logger, SUNDAY)
    return a, b


def test_read_confirm_row_button_marks_and_undoes(conn, tmp_path) -> None:
    a, b = sent_read_confirm(conn, tmp_path)

    api = FakeApi([[confirm_button(f"c:{a}:r")]])
    poll_once(conn, make_config(tmp_path), api, logger)

    assert latest_followups(conn) == {a: "yes"}
    assert [row["item_id"] for row in pending_dig_items(conn)] == [b]
    assert api.answered == [("cb1", f"✅ {a} を読んだにしました(夜の一覧から外れます)")]
    assert api.edited == [(CHAT_ID, 901, read_confirm_keyboard([a, b], {a}))]
    assert api.edited[0][2]["inline_keyboard"][0][0] == {
        "text": f"✅ {a} ✓",
        "callback_data": f"c:{a}:u",
    }

    api = FakeApi(
        [[confirm_button(f"c:{a}:u", update_id=2), confirm_button(f"c:{a}:u", update_id=3)]]
    )
    poll_once(conn, make_config(tmp_path), api, logger)

    assert latest_followups(conn) == {a: "no"}
    signals = conn.execute("SELECT count(*) FROM signals WHERE kind = 'followup_dig'")
    assert signals.fetchone()[0] == 2  # 二重押しで no を 2 回書かない
    assert api.answered == [
        ("cb2", f"↩️ {a} の読んだを取り消しました(夜の一覧に戻ります)"),
        ("cb3", f"↩️ {a} は読んだにしていません"),
    ]
    assert api.edited[-1][2] == read_confirm_keyboard([a, b], set())


def test_read_confirm_all_button_marks_every_listed_item(conn, tmp_path) -> None:
    a, b = sent_read_confirm(conn, tmp_path)
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('followup_dig', ?, 'yes', '2026-10-24')",
        (a,),
    )
    conn.commit()

    api = FakeApi([[confirm_button("c:0:a"), confirm_button("c:0:a", update_id=2)]])
    poll_once(conn, make_config(tmp_path), api, logger)

    assert latest_followups(conn) == {a: "yes", b: "yes"}
    b_date = conn.execute(
        "SELECT signal_date FROM signals WHERE kind = 'followup_dig' AND item_id = ?", (b,)
    ).fetchone()[0]
    assert b_date == "2026-10-20"  # 🔖 の配信日(KPI 06 の帰属)
    assert pending_dig_items(conn) == []
    assert api.answered == [
        ("cb1", "✅ 1 件を読んだにしました"),
        ("cb2", "✅ 全部読んだにしてあります"),
    ]
    all_row = api.edited[-1][2]["inline_keyboard"][-1]
    assert all_row == [{"text": "✅ 全部読んだにする ✓", "callback_data": "c:0:a"}]


def test_read_confirm_callback_redelivery_after_undo_skips_all_rows(conn, tmp_path) -> None:
    a, b = sent_read_confirm(conn, tmp_path)
    api = FakeApi(
        [
            [
                confirm_button("c:0:a"),
                confirm_button(f"c:{a}:u", update_id=2),
                confirm_button(f"c:{b}:u", update_id=3),
                confirm_button("c:0:a"),
                confirm_button("c:0:a", update_id=4),
            ]
        ]
    )
    poll_once(conn, make_config(tmp_path), api, logger)

    rows = [
        tuple(row)
        for row in conn.execute(
            "SELECT item_id, value FROM signals WHERE kind = 'followup_dig' ORDER BY id"
        )
    ]
    assert rows == [(a, "yes"), (b, "yes"), (a, "no"), (b, "no"), (a, "yes"), (b, "yes")]
    assert api.edited[3][2] == read_confirm_keyboard([a, b], set())


def test_read_confirm_row_redelivery_after_undo_skips_row(conn, tmp_path) -> None:
    a, b = sent_read_confirm(conn, tmp_path)
    api = FakeApi(
        [
            [
                confirm_button(f"c:{a}:r"),
                confirm_button(f"c:{a}:u", update_id=2),
                confirm_button(f"c:{a}:r"),
                confirm_button(f"c:{a}:r", update_id=3),
            ]
        ]
    )
    poll_once(conn, make_config(tmp_path), api, logger)

    assert latest_followups(conn) == {a: "yes"}
    assert (
        conn.execute("SELECT count(*) FROM signals WHERE kind = 'followup_dig'").fetchone()[0] == 3
    )
    assert api.edited[2][2] == read_confirm_keyboard([a, b], set())


@pytest.mark.parametrize(
    ("data", "message_id", "chat_id"),
    [
        ("c:{other}:r", 901, CHAT_ID),  # 載せていない item
        ("c:{a}:r", 902, CHAT_ID),  # まとめ確認として送っていないメッセージ
        ("c:0:a", 902, CHAT_ID),
        ("c:{a}:r", 901, 999),  # owner の chat 以外
    ],
)
def test_read_confirm_button_not_bound_is_rejected(
    conn, tmp_path, data, message_id, chat_id
) -> None:
    a, _b = sent_read_confirm(conn, tmp_path)
    other = add_item(conn, "https://c/other")
    add_note(conn, other)
    button = confirm_button(data.format(a=a, other=other), message_id=message_id, chat_id=chat_id)
    api = FakeApi([[button]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert latest_followups(conn) == {}
    assert api.answered == [("cb1", "⚠️ この確認には対応できません")]
    assert api.edited == []


class LockAfterSendApi(FakeApi):
    """送れた直後に別の接続が書き込みのロックを取る(台帳への記録をロック競合で失敗させる)。"""

    def __init__(self, db_path: Path):
        super().__init__()
        self.other = sqlite3.connect(db_path, isolation_level=None)

    def send_message(self, chat_id, text, *, reply_markup=None):
        message_id = super().send_message(chat_id, text, reply_markup=reply_markup)
        self.other.execute("BEGIN IMMEDIATE")
        return message_id

    def release(self) -> None:
        self.other.execute("ROLLBACK")
        self.other.close()


def test_read_confirm_record_failure_is_retried_without_resending(conn, tmp_path) -> None:
    # 送れたのに台帳へ記録できなかった(ロック競合)。次の周期は送り直さず、記録だけを試し直す。
    # 記録すれば、その 1 通のボタンを受け付ける
    only_read_confirm_due(conn, SUNDAY)
    item = add_bookmarked(conn, "https://c/1", "2026-10-24T00:00:00Z")
    add_note(conn, item)
    conn.execute("PRAGMA busy_timeout=0")
    api = LockAfterSendApi(tmp_path / "intel.db")
    config = make_config(tmp_path)
    unrecorded: list = []

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        run_due_timers(conn, config, api, logger, SUNDAY, unrecorded_read_confirms=unrecorded)
    assert [sent.message_id for sent in unrecorded] == [901]
    assert get_state(conn, STATE_READ_CONFIRM_SENT) is None

    api.release()
    later = SUNDAY + timedelta(minutes=5)
    run_due_timers(conn, config, api, logger, later, unrecorded_read_confirms=unrecorded)

    assert len(api.sent) == 1  # 送り直さない
    assert unrecorded == []
    assert conn.execute("SELECT message_id FROM read_confirm_messages").fetchall()[0][0] == 901
    assert get_state(conn, STATE_READ_CONFIRM_SENT) == "2026-10-25"
    press = FakeApi([[confirm_button(f"c:{item}:r")]])
    poll_once(conn, config, press, logger)
    assert latest_followups(conn) == {item: "yes"}


def test_backlog_record_failure_retries_after_midnight_with_buttons(conn, tmp_path) -> None:
    # 一覧の送信後だけ DB をロックする。記録できなくても追い掛けを送り、
    # 次の周期に送信済みの一覧と古い記事の枠を記録する。
    class BacklogLockAfterSendApi(LockAfterSendApi):
        def send_message(self, chat_id, text, *, reply_markup=None):
            message_id = FakeApi.send_message(self, chat_id, text, reply_markup=reply_markup)
            if "まだ読んでいない記事" in text:
                self.other.execute("BEGIN IMMEDIATE")
            return message_id

    now = datetime(2026, 11, 30, 21, 30, tzinfo=JST)
    silence_watchdog(conn)
    set_state(conn, STATE_WATCHDOG_NOTIFIED, "2026-11-30")
    newest_first = old_backlog(conn, 45)
    oldest_first = list(reversed(newest_first[15:]))[:5]
    followup = add_item(conn, "https://a/followup", title="追い掛けの記事")
    add_dig_reaction(conn, followup, "2026-11-29")
    config = config_with_cap(tmp_path, 2)
    conn.execute("PRAGMA busy_timeout=0")
    api = BacklogLockAfterSendApi(tmp_path / "intel.db")
    unrecorded: list = []

    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            run_due_timers(conn, config, api, logger, now, unrecorded_backlog_messages=unrecorded)
        assert get_state(conn, STATE_SURVEY_SENT) == "2026-11-30"
        assert [sent.message_id for sent in unrecorded] == [901]
        assert unrecorded[0].sent_date == "2026-11-30"
        assert unrecorded[0].old_item_ids == tuple(oldest_first)
        assert conn.execute("SELECT count(*) FROM dig_backlog_messages").fetchone()[0] == 0
        assert len(api.sent) == 2
        assert "深掘りした?" in api.sent[1][1]
        markup = api.markups[0]
    finally:
        api.release()

    run_due_timers(
        conn,
        config,
        api,
        logger,
        now + timedelta(hours=3),
        unrecorded_backlog_messages=unrecorded,
    )

    assert len(api.sent) == 2
    assert unrecorded == []
    row = conn.execute(
        "SELECT sent_date, old_item_ids FROM dig_backlog_messages WHERE message_id = 901"
    ).fetchone()
    assert row["sent_date"] == "2026-11-30"
    assert json.loads(row["old_item_ids"]) == oldest_first
    assert get_state(conn, STATE_BACKLOG_OLD_CURSOR).endswith(f"\t{oldest_first[-1]}")

    row_press = FakeApi([[backlog_press(f"b:{oldest_first[0]}:x", 901, markup)]])
    poll_once(conn, config, row_press, logger)
    assert row_press.answered == [
        ("cb1", f"👎 {oldest_first[0]} を不要にしました(夜の一覧から外れます)")
    ]
    bulk_press = FakeApi([[backlog_press("b:0:z", 901, row_press.edited[0][2], update_id=2)]])
    poll_once(conn, config, bulk_press, logger)
    assert bulk_press.answered == [
        ("cb2", "👎 古い記事 4 件を不要にしました(夜の一覧に載りません)")
    ]
    assert {row[0] for row in conn.execute("SELECT item_id FROM dig_dismissals")} == set(
        oldest_first
    )


def test_run_poller_carries_unrecorded_backlog_into_next_cycle(conn, tmp_path) -> None:
    class BacklogLockAfterSendApi(LockAfterSendApi):
        def __init__(self, db_path):
            super().__init__(db_path)
            self.released = False
            self.first_cycle_rows = None

        def send_message(self, chat_id, text, *, reply_markup=None):
            message_id = FakeApi.send_message(self, chat_id, text, reply_markup=reply_markup)
            if "まだ読んでいない記事" in text:
                self.other.execute("BEGIN IMMEDIATE")
            return message_id

        def get_updates(self, offset):
            updates = super().get_updates(offset)
            if len(self.offsets) == 1:
                self.first_cycle_rows = conn.execute(
                    "SELECT count(*) FROM dig_backlog_messages"
                ).fetchone()[0]
                self.release()
                self.released = True
            return updates

    now = datetime(2026, 11, 30, 21, 30, tzinfo=JST)
    silence_watchdog(conn)
    set_state(conn, STATE_WATCHDOG_NOTIFIED, "2026-11-30")
    item = old_backlog(conn, 1)[0]
    conn.execute("PRAGMA busy_timeout=0")
    config = make_config(tmp_path)
    api = BacklogLockAfterSendApi(tmp_path / "intel.db")
    cycles = 0

    def should_stop() -> bool:
        nonlocal cycles
        cycles += 1
        return cycles > 2

    try:
        run_poller(
            conn,
            config,
            api,
            logger,
            should_stop=should_stop,
            now_fn=lambda: now if cycles == 1 else now + timedelta(hours=3),
            clock=lambda: cycles * TIMER_RETRY_S,
            answer_worker=FakeWorker(),
            dig_now_worker=FakeWorker(),
        )
    finally:
        if not api.released:
            api.release()

    assert len(api.offsets) == 2
    assert api.first_cycle_rows == 0
    assert sum("まだ読んでいない記事" in text for _, text in api.sent) == 1
    backlog_index = next(
        i for i, (_, text) in enumerate(api.sent) if "まだ読んでいない記事" in text
    )
    message_id = 901 + backlog_index
    row = conn.execute(
        "SELECT sent_date FROM dig_backlog_messages WHERE message_id = ?", (message_id,)
    ).fetchone()
    assert row["sent_date"] == "2026-11-30"

    press = FakeApi([[backlog_press(f"b:{item}:x", message_id, api.markups[backlog_index])]])
    poll_once(conn, config, press, logger)
    assert press.answered == [("cb1", f"👎 {item} を不要にしました(夜の一覧から外れます)")]
    assert conn.execute("SELECT item_id FROM dig_dismissals").fetchone()[0] == item


def reject_insert(conn, table: str, day: str) -> None:
    """その日の行の追加だけを制約違反にする(待っても記録できない 1 通の再現)。"""
    conn.execute(
        f"CREATE TRIGGER reject_insert BEFORE INSERT ON {table} WHEN NEW.sent_date = '{day}' "
        "BEGIN SELECT RAISE(ABORT, 'rejected'); END"
    )


def test_run_poller_sends_next_backlog_after_unrecordable_one(conn, tmp_path) -> None:
    # GH#731: 想定外の例外でもプロセスが落ちないので、記録できない一覧をメモリに持ち続けると、
    # 翌晩からの一覧が送れなくなる。その 1 通だけを手放し、翌晩の一覧は送って記録する
    nights = [datetime(2026, 11, day, 21, 30, tzinfo=JST) for day in (24, 24, 25)]
    old_backlog(conn, 1)
    reject_insert(conn, "dig_backlog_messages", "2026-11-24")
    api = FakeApi()
    cycle = {"i": -1}

    def should_stop() -> bool:
        cycle["i"] += 1
        return cycle["i"] >= len(nights)

    run_poller(
        conn,
        make_config(tmp_path),
        api,
        logger,
        should_stop=should_stop,
        answer_worker=FakeWorker(),
        now_fn=lambda: nights[cycle["i"]],
        clock=lambda: cycle["i"] * TIMER_RETRY_S,
    )

    assert sum("まだ読んでいない記事" in text for _, text in api.sent) == 2
    rows = conn.execute("SELECT sent_date FROM dig_backlog_messages").fetchall()
    assert [row["sent_date"] for row in rows] == ["2026-11-25"]


def test_read_confirm_recorded_after_unrecordable_week(conn, tmp_path) -> None:
    # GH#731: 前の週の 1 通を記録できないままでも、次の週の 1 通は記録してボタンを受け付ける。
    # 記録できない 1 通は送り直さない
    item = add_bookmarked(conn, "https://c/1", "2026-10-24T00:00:00Z")
    add_note(conn, item)
    reject_insert(conn, "read_confirm_messages", "2026-10-25")
    config = make_config(tmp_path)
    api = FakeApi()
    unrecorded: list = []
    for now in (SUNDAY, SUNDAY + timedelta(minutes=5), SUNDAY + timedelta(days=7)):
        only_read_confirm_due(conn, now)
        with pytest.raises(sqlite3.IntegrityError):
            run_due_timers(conn, config, api, logger, now, unrecorded_read_confirms=unrecorded)

    assert len(api.sent) == 2
    rows = conn.execute("SELECT message_id, sent_date FROM read_confirm_messages").fetchall()
    assert [tuple(row) for row in rows] == [(902, "2026-11-01")]
    assert [sent.sent_date for sent in unrecorded] == ["2026-10-25"]


def test_read_confirm_record_raises_permanent_db_error_over_earlier_failure(conn) -> None:
    # GH#731: 1 通目の制約違反の陰に、2 通目の恒久的な DB エラーを隠さない。残りの分は記録する
    reject_insert(conn, "read_confirm_messages", "2026-10-25")
    sent = [
        surveys_module.SentReadConfirm(message_id, day, [1])
        for message_id, day in ((901, "2026-10-25"), (902, "2026-11-01"), (903, "2026-11-08"))
    ]

    class BrokenOnSecond:
        def execute(self, sql, params):
            if params[0] == 902:
                raise sqlite3.OperationalError("disk I/O error")
            return conn.execute(sql, params)

        def commit(self):
            conn.commit()

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        surveys_module.record_unrecorded_read_confirms(BrokenOnSecond(), sent)

    assert [s.message_id for s in sent] == [901, 902]


def test_read_confirm_not_resent_when_only_state_failed(conn, tmp_path, monkeypatch) -> None:
    # 台帳に記録した後、送信済みの state だけを立てられなかった。次の周期は、その日の台帳を見て
    # 送らない
    from app.delivery import surveys

    only_read_confirm_due(conn, SUNDAY)
    add_note(conn, add_bookmarked(conn, "https://c/1", "2026-10-24T00:00:00Z"))
    real_set_state = surveys.set_state

    def failing_set_state(conn_, key, value):
        if key == STATE_READ_CONFIRM_SENT:
            raise sqlite3.OperationalError("database is locked")
        real_set_state(conn_, key, value)

    monkeypatch.setattr(surveys, "set_state", failing_set_state)
    api = FakeApi()
    config = make_config(tmp_path)
    with pytest.raises(sqlite3.OperationalError):
        run_due_timers(conn, config, api, logger, SUNDAY)
    monkeypatch.setattr(surveys, "set_state", real_set_state)

    run_due_timers(conn, config, api, logger, SUNDAY + timedelta(minutes=5))

    assert len(api.sent) == 1
    assert get_state(conn, STATE_READ_CONFIRM_SENT) == "2026-10-25"


def test_read_confirm_ignores_card_questions(conn, tmp_path) -> None:
    # 深掘りカードへの質問として積んだリプライ(dig_questions)は感想に数えない。返事をしない
    # 設定などで質問として積まなかったカードへのリプライは感想として数える
    only_read_confirm_due(conn, SUNDAY)
    asked = add_bookmarked(conn, "https://c/asked", "2026-10-24T01:00:00Z")
    noted = add_bookmarked(conn, "https://c/noted", "2026-10-24T00:00:00Z")
    for item_id, message_id in ((asked, 81), (noted, 82)):
        dig_id = conn.execute(
            "INSERT INTO dig_results (item_id, note_name, card_text, message_id) "
            "VALUES (?, 'note', 'カード', ?)",
            (item_id, 700 + message_id),
        ).lastrowid
        conn.execute(
            "INSERT INTO item_notes (item_id, note, chat_id, message_id) "
            "VALUES (?, 'リプライ', ?, ?)",
            (item_id, CHAT_ID, message_id),
        )
        if item_id == asked:
            conn.execute(
                "INSERT INTO dig_questions (dig_result_id, question, question_message_id) "
                "VALUES (?, 'リプライ', ?)",
                (dig_id, message_id),
            )
    api = FakeApi()

    run_due_timers(conn, make_config(tmp_path), api, logger, SUNDAY)

    assert api.sent[0][1].startswith("📝 感想を書いた未消化(1件)")
    assert json.loads(conn.execute("SELECT item_ids FROM read_confirm_messages").fetchone()[0]) == [
        noted
    ]


def test_read_confirm_and_backlog_skip_dismissed_items(conn, tmp_path) -> None:
    # GH#403: 深掘りカードの 👎 不要にした item は、未消化一覧にも日曜のまとめ確認にも載せない
    only_read_confirm_due(conn, SUNDAY)
    kept = add_bookmarked(conn, "https://c/kept", "2026-10-24T00:00:00Z")
    dismissed = add_bookmarked(conn, "https://c/dismissed", "2026-10-24T01:00:00Z")
    dig_id = conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, message_id) "
        "VALUES (?, 'note', 'カード', 700)",
        (dismissed,),
    ).lastrowid
    conn.execute(
        "INSERT INTO dig_dismissals (item_id, dig_result_id) VALUES (?, ?)", (dismissed, dig_id)
    )
    for item_id in (kept, dismissed):
        add_note(conn, item_id)
    api = FakeApi()

    assert [row["item_id"] for row in pending_dig_items(conn)] == [kept]
    run_due_timers(conn, make_config(tmp_path), api, logger, SUNDAY)

    assert json.loads(conn.execute("SELECT item_ids FROM read_confirm_messages").fetchone()[0]) == [
        kept
    ]


def test_read_confirm_undo_on_a_dismissed_item_says_it_stays_off(conn, tmp_path) -> None:
    # GH#403: カードで不要にしてある item は、まとめ確認で読んだを取り消しても一覧に戻らない
    a, b = sent_read_confirm(conn, tmp_path)
    dig_id = conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, message_id) "
        "VALUES (?, 'note', 'カード', 700)",
        (a,),
    ).lastrowid
    conn.execute("INSERT INTO dig_dismissals (item_id, dig_result_id) VALUES (?, ?)", (a, dig_id))
    conn.commit()
    api = FakeApi([[confirm_button(f"c:{a}:r"), confirm_button(f"c:{a}:u", update_id=2)]])

    poll_once(conn, make_config(tmp_path), api, logger)

    assert api.answered[1] == (
        "cb2",
        f"↩️ {a} の読んだを取り消しました(不要にしてあるので、一覧には載りません)",
    )
    assert [row["item_id"] for row in pending_dig_items(conn)] == [b]


# --- 夜の一覧の行の ✅ 読んだ・👎 不要(GH#409) ---


def add_card(conn, item_id: int, *, message_id: int | None = 700) -> int:
    """深掘りカード(dig_results)。message_id が None なら、まだ送っていない。"""
    return conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, message_id) "
        "VALUES (?, 'note', 'カード', ?)",
        (item_id, message_id),
    ).lastrowid


def backlog_press(
    data: str, message_id: object, markup: dict | None, *, update_id: int = 1
) -> dict:
    """一覧の行のボタンの callback(skip_press と同じ形で、callback_data を選べる)。"""
    update = skip_press(0, message_id, markup, update_id=update_id)
    update["callback_query"]["data"] = data
    return update


@pytest.mark.parametrize("kind", ["read", "dismiss"])
def test_backlog_callback_redelivery_after_undo_does_not_write(conn, tmp_path, kind) -> None:
    silence_watchdog(conn)
    observed_at = (jst_now() - timedelta(days=1)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    item = add_bookmarked(conn, f"https://x/{kind}", observed_at)
    if kind == "read":
        add_card(conn, item)
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    start, undo = ("r", "u") if kind == "read" else ("x", "y")
    api = FakeApi(
        [
            [
                backlog_press(f"b:{item}:{start}", message_id, markup),
                backlog_press(f"b:{item}:{undo}", message_id, markup, update_id=2),
                backlog_press(f"b:{item}:{start}", message_id, markup),
                backlog_press(f"b:{item}:{start}", message_id, markup, update_id=3),
            ]
        ]
    )
    poll_once(conn, config, api, logger)

    if kind == "read":
        assert [value for value, _ in followups(conn, item)] == ["yes", "no", "yes"]
        assert read_button(item) in [
            button for row in api.edited[2][2]["inline_keyboard"] for button in row
        ]
    else:
        assert (
            conn.execute(
                "SELECT count(*) FROM dig_dismissals WHERE item_id = ?", (item,)
            ).fetchone()[0]
            == 1
        )
        assert dismiss_button(item) in [
            button for row in api.edited[2][2]["inline_keyboard"] for button in row
        ]
    assert [
        row["callback_id"]
        for row in conn.execute("SELECT callback_id FROM processed_callbacks ORDER BY callback_id")
    ] == ["cb1", "cb2", "cb3"]


def followups(conn, item_id: int) -> list[tuple[str, str]]:
    return [
        (row["value"], row["signal_date"])
        for row in conn.execute(
            "SELECT value, signal_date FROM signals WHERE kind = 'followup_dig' AND item_id = ? "
            "ORDER BY id",
            (item_id,),
        )
    ]


def listed_ids(conn) -> list[int]:
    return [row["item_id"] for row in pending_dig_items(conn)]


def test_on_backlog_matches_pending_items_without_loading_list(conn) -> None:
    day = "2026-10-24"
    reaction = add_item(conn, "https://a/reaction")
    bookmarked = add_bookmarked(conn, "https://a/bookmark", "2026-10-24T01:00:00Z")
    retapped = add_item(conn, "https://a/retapped")
    answered = add_item(conn, "https://a/answered")
    dismissed = add_bookmarked(conn, "https://a/dismissed", "2026-10-24T02:00:00Z")
    plain = add_item(conn, "https://a/plain")
    for item_id in (reaction, retapped, answered):
        add_dig_reaction(conn, item_id, day)
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('reaction', ?, 'noise', ?)",
        (retapped, day),
    )
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('followup_dig', ?, 'yes', ?)",
        (answered, day),
    )
    dig_result = add_card(conn, dismissed)
    conn.execute(
        "INSERT INTO dig_dismissals (item_id, dig_result_id) VALUES (?, ?)",
        (dismissed, dig_result),
    )

    expected = {
        reaction: True,
        bookmarked: True,
        retapped: False,
        answered: False,
        dismissed: False,
        plain: False,
    }
    for item_id, listed in expected.items():
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            actual = on_backlog(conn, item_id)
        finally:
            conn.set_trace_callback(None)
        assert actual == (item_id in listed_ids(conn)) == listed
        assert len(statements) == 1
        assert "LIMIT 1" in statements[0]
        assert "ORDER BY marked_at" not in statements[0]
        assert "SELECT items.id AS item_id, items.title" not in statements[0]

    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('followup_dig', ?, 'no', ?)",
        (answered, day),
    )
    assert answered in listed_ids(conn)
    assert on_backlog(conn, answered)


def test_backlog_rows_get_read_button_only_when_a_card_was_sent(conn, tmp_path) -> None:
    # カードを送ったことがある行だけに ✅ 読んだ。カードがまだ送れていない行と、カードの無い行は
    # ⚡ 今すぐ(付けられるとき)と 👎 不要。掘った印は出さない(GH#409)
    silence_watchdog(conn)
    day = (jst_now() - timedelta(days=1)).strftime("%Y-%m-%d")
    dug = add_item(conn, "https://a/dug", title="掘った記事")
    unsent = add_item(conn, "https://a/unsent", title="カード未送信")
    plain = add_item(conn, "https://a/plain", title="カードなし")
    for item in (dug, unsent, plain):
        add_dig_reaction(conn, item, day)
        add_body(conn, item)
    add_queue(conn, dug, "done")
    add_card(conn, dug)
    add_queue(conn, unsent, "done")
    add_card(conn, unsent, message_id=None)

    [(_, text, markup)] = sent_backlog(conn, config_with_cap(tmp_path, 2))

    rows = {int(row[0]["callback_data"].split(":")[1]): row for row in markup["inline_keyboard"]}
    assert rows[dug] == [read_button(dug), dismiss_button(dug)]
    assert rows[unsent] == [dismiss_button(unsent)]
    assert rows[plain] == now_buttons(plain)
    assert "掘った" not in text.replace("掘った記事", "")
    assert DIG_BACKLOG_READ_NOTE in text


def test_backlog_read_button_records_like_the_card_and_can_be_undone(conn, tmp_path) -> None:
    # 一覧の ✅ 読んだはカードの ✅ 読んだと同じ記録(followup_dig。signal_date は 🔖 の配信日)。
    # 再配達は書かず、✓ の付いたボタンで取り消すと一覧に戻る
    silence_watchdog(conn)
    day = (jst_now() - timedelta(days=1)).strftime("%Y-%m-%d")
    item = add_item(conn, "https://a/dug")
    add_dig_reaction(conn, item, day)
    add_body(conn, item)
    add_queue(conn, item, "done")
    add_card(conn, item)
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)

    api = FakeApi(
        [
            [backlog_press(f"b:{item}:r", message_id, markup, update_id=1)],
            [backlog_press(f"b:{item}:r", message_id, markup, update_id=1)],  # 再配達
            [backlog_press(f"b:{item}:r", message_id, markup, update_id=2)],  # 二重押し
        ]
    )
    for _ in range(3):
        poll_once(conn, config, api, logger)

    assert followups(conn, item) == [("yes", day)]
    assert listed_ids(conn) == []
    assert api.answered == [
        ("cb1", f"✅ {item} を読んだにしました(夜の一覧から外れます)"),
        ("cb1", f"✅ {item} は読んだにしてあります"),
        ("cb2", f"✅ {item} は読んだにしてあります"),
    ]
    checked = {"inline_keyboard": [[read_button(item, read=True), dismiss_button(item)]]}
    assert [edited for _, _, edited in api.edited] == [checked] * 3

    undo = FakeApi([[backlog_press(f"b:{item}:u", message_id, checked, update_id=3)]])
    poll_once(conn, config, undo, logger)

    assert followups(conn, item) == [("yes", day), ("no", day)]
    assert listed_ids(conn) == [item]
    assert undo.answered == [("cb3", f"↩️ {item} の読んだを取り消しました(夜の一覧に戻ります)")]
    assert undo.edited[0][2] == {"inline_keyboard": [[read_button(item), dismiss_button(item)]]}


def test_backlog_dismiss_button_hides_an_item_without_a_card(conn, tmp_path) -> None:
    # カードの無い X のブックマークも、一覧の 👎 不要で消せる。台帳のカードの列は NULL で、反応・
    # followup_dig は書かない。取り消すと戻る
    silence_watchdog(conn)
    kept = add_bookmarked(conn, "https://x/kept", "2026-10-24T00:00:00Z")
    item = add_bookmarked(conn, "https://x/no-card", "2026-10-24T01:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    assert dismiss_button(item) in [b for row in markup["inline_keyboard"] for b in row]

    api = FakeApi([[backlog_press(f"b:{item}:x", message_id, markup, update_id=1)]])
    poll_once(conn, config, api, logger)

    assert [
        tuple(row) for row in conn.execute("SELECT item_id, dig_result_id FROM dig_dismissals")
    ] == [(item, None)]
    assert (
        conn.execute("SELECT count(*) FROM signals WHERE item_id = ?", (item,)).fetchone()[0] == 0
    )
    assert listed_ids(conn) == [kept]
    assert api.answered == [("cb1", f"👎 {item} を不要にしました(夜の一覧から外れます)")]
    edited = api.edited[0][2]
    assert dismiss_button(item, dismissed=True) in edited["inline_keyboard"][0]
    assert dismiss_button(kept) in edited["inline_keyboard"][1]

    again = FakeApi(
        [
            [backlog_press(f"b:{item}:x", message_id, markup, update_id=2)],
            [backlog_press(f"b:{item}:y", message_id, edited, update_id=3)],
            [backlog_press(f"b:{item}:y", message_id, edited, update_id=4)],
        ]
    )
    for _ in range(3):
        poll_once(conn, config, again, logger)

    assert conn.execute("SELECT count(*) FROM dig_dismissals").fetchone()[0] == 0
    assert listed_ids(conn) == [item, kept]
    assert [text for _, text in again.answered] == [
        f"👎 {item} は不要にしてあります",
        f"↩️ {item} の不要を取り消しました(夜の一覧に戻ります)",
        f"↩️ {item} は不要にしていません",
    ]


def test_backlog_dismiss_on_a_plan_row_also_passes_it(conn, tmp_path) -> None:
    # 明朝の予定の行を不要にすると、カードの 👎 不要と同じく深掘りの予定からも外す(passed)
    silence_watchdog(conn)
    item = add_queued_bookmark(conn, "https://a/1", enqueued_at="2026-07-03T00:00:00Z")
    config = config_with_cap(tmp_path, 2)
    [(message_id, text, markup)] = sent_backlog(conn, config)
    assert planned_ids_in(text) == [item]

    api = FakeApi([[backlog_press(f"b:{item}:x", message_id, markup, update_id=1)]])
    poll_once(conn, config, api, logger)

    assert queue_row(conn, item)["status"] == "passed"
    assert listed_ids(conn) == []
    assert api.answered == [
        ("cb1", f"👎 {item} を不要にしました(夜の一覧から外れます。深掘りの予定も外しました)")
    ]
    assert api.edited[0][2] == {
        "inline_keyboard": [plan_buttons(item, passed=True, dismissed=True)]
    }


def test_backlog_undo_says_when_the_other_mark_keeps_it_off(conn, tmp_path) -> None:
    # 読んだと不要の片方を取り消しても、もう片方があれば一覧には戻らない(そう知らせる)
    silence_watchdog(conn)
    day = (jst_now() - timedelta(days=1)).strftime("%Y-%m-%d")
    item = add_item(conn, "https://a/dug")
    add_dig_reaction(conn, item, day)
    add_body(conn, item)
    add_queue(conn, item, "done")
    add_card(conn, item)
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)

    api = FakeApi(
        [
            [backlog_press(f"b:{item}:r", message_id, markup, update_id=1)],
            [backlog_press(f"b:{item}:x", message_id, markup, update_id=2)],
            [backlog_press(f"b:{item}:y", message_id, markup, update_id=3)],
            [backlog_press(f"b:{item}:x", message_id, markup, update_id=4)],
            [backlog_press(f"b:{item}:u", message_id, markup, update_id=5)],
        ]
    )
    for _ in range(5):
        poll_once(conn, config, api, logger)

    assert [text for _, text in api.answered][1:] == [
        f"👎 {item} を不要にしました",  # 読んだで、もう一覧に載っていない
        f"↩️ {item} の不要を取り消しました(読んだにしてあるので、一覧には載りません)",
        f"👎 {item} を不要にしました",
        f"↩️ {item} の読んだを取り消しました(不要にしてあるので、一覧には載りません)",
    ]
    assert listed_ids(conn) == []
    assert api.edited[-1][2] == {
        "inline_keyboard": [[read_button(item), dismiss_button(item, dismissed=True)]]
    }


@pytest.mark.parametrize("code", ["r", "u", "x", "y"])
def test_backlog_read_and_dismiss_need_the_row_on_the_pressed_list(conn, tmp_path, code) -> None:
    # callback_data の番号だけを信じない。押した 1 通の盤面にその行のそのボタンが無い・一覧で
    # ないメッセージ・owner の chat でないなら、何も書かない
    silence_watchdog(conn)
    day = (jst_now() - timedelta(days=1)).strftime("%Y-%m-%d")
    shown = add_item(conn, "https://a/shown")
    add_dig_reaction(conn, shown, day)
    other = add_item(conn, "https://a/other")  # 一覧の 1 通に載っていない
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    kind_missing = "r" if code in "ru" else None  # shown にはカードが無く、読んだのボタンも無い

    presses = [
        backlog_press(f"b:{other}:{code}", message_id, markup, update_id=1),
        backlog_press(f"b:{shown}:{code}", 12345, markup, update_id=2),  # 一覧でない
    ]
    other_chat = backlog_press(f"b:{shown}:{code}", message_id, markup, update_id=3)
    other_chat["callback_query"]["message"]["chat"]["id"] = CHAT_ID + 1
    presses.append(other_chat)
    if kind_missing is not None:
        presses.append(backlog_press(f"b:{shown}:{code}", message_id, markup, update_id=4))
    api = FakeApi([[press] for press in presses])
    for _ in presses:
        poll_once(conn, config, api, logger)

    assert {text for _, text in api.answered} == {"⚠️ この一覧には対応できません"}
    assert len(api.answered) == len(presses)
    assert api.edited == []
    assert followups(conn, shown) == [] and followups(conn, other) == []
    assert conn.execute("SELECT count(*) FROM dig_dismissals").fetchone()[0] == 0


def test_backlog_plan_rows_show_current_read_and_dismiss_marks(conn, tmp_path) -> None:
    # 不要・読んだの後に調べ直しでキューへ戻った item は、予定の行として載る。ボタンには今の記録の
    # ✓ を付けて送る(✓ が無いと、不要を取り消すつもりで押して予定から外してしまう。Codex 指摘)
    silence_watchdog(conn)
    day = (jst_now() - timedelta(days=1)).strftime("%Y-%m-%d")
    dismissed = add_queued_bookmark(conn, "https://a/dismissed", enqueued_at="2026-07-03T00:00:00Z")
    read = add_queued_bookmark(conn, "https://a/read", enqueued_at="2026-07-02T00:00:00Z")
    card = add_card(conn, read)
    # 前の日に掘った(今日もう掘った行には ⚡ 今すぐを付けないため)
    conn.execute(
        "UPDATE dig_results SET created_at = ?, dig_date = ? WHERE id = ?",
        (jst_to_created_at(day, "09:00:00"), day, card),
    )
    conn.execute("INSERT INTO dig_dismissals (item_id) VALUES (?)", (dismissed,))
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('followup_dig', ?, 'yes', ?)",
        (read, day),
    )
    config = config_with_cap(tmp_path, 2)

    [(message_id, text, markup)] = sent_backlog(conn, config)

    assert planned_ids_in(text) == [dismissed, read]
    assert markup == {
        "inline_keyboard": [
            plan_buttons(dismissed, dismissed=True),
            plan_buttons(read, read=True),
        ]
    }
    undo = FakeApi([[backlog_press(f"b:{dismissed}:y", message_id, markup, update_id=1)]])
    poll_once(conn, config, undo, logger)
    assert queue_row(conn, dismissed)["status"] == "queued"  # 予定は外さない
    assert conn.execute("SELECT count(*) FROM dig_dismissals").fetchone()[0] == 0


def test_backlog_answers_do_not_claim_a_plan_only_row_leaves_or_returns(conn, tmp_path) -> None:
    # 🔖 もブックマークも無く、予定の行だけで載った item(カードからの調べ直しなど)は、一覧から
    # 外れる・戻るとは言わない。不要にすると予定から外れ、取り消しても予定には戻らない(Codex 指摘)
    silence_watchdog(conn)
    item = add_item(conn, "https://a/plan-only", title="予定だけ")
    add_body(conn, item)
    add_queue(conn, item, enqueued_at="2026-07-03T00:00:00Z")
    add_card(conn, item)
    config = config_with_cap(tmp_path, 2)
    [(message_id, text, markup)] = sent_backlog(conn, config)
    assert planned_ids_in(text) == [item]

    api = FakeApi(
        [
            [backlog_press(f"b:{item}:r", message_id, markup, update_id=1)],
            [backlog_press(f"b:{item}:u", message_id, markup, update_id=2)],
            [backlog_press(f"b:{item}:x", message_id, markup, update_id=3)],
            [backlog_press(f"b:{item}:y", message_id, markup, update_id=4)],
        ]
    )
    for _ in range(4):
        poll_once(conn, config, api, logger)

    assert [text for _, text in api.answered] == [
        f"✅ {item} を読んだにしました",
        f"↩️ {item} の読んだを取り消しました",
        f"👎 {item} を不要にしました(深掘りの予定も外しました)",
        f"↩️ {item} の不要を取り消しました",
    ]
    assert queue_row(conn, item)["status"] == "passed"


def keyboard_ids(markup: dict | None) -> list[int]:
    """1 通のボタンの段ごとの item id(段の順)。"""
    if markup is None:
        return []
    return [int(row[0]["callback_data"].split(":")[1]) for row in markup["inline_keyboard"]]


def test_backlog_buttons_only_on_plan_rows_and_the_newest_rows(conn, tmp_path) -> None:
    # 行のボタンは明朝の予定の行と、残りの行の上から DIG_BACKLOG_BUTTON_ROWS 件だけ(GH#411)。
    # 下の行は本文に載るがボタンは無く、注記でボタンを付けた行の数を知らせる。ボタンの無い行の
    # callback を偽っても、押した 1 通の盤面に無いので受け付けない
    silence_watchdog(conn)
    planned = [
        add_queued_bookmark(conn, f"https://a/plan-{i}", enqueued_at=f"2026-07-0{3 - i}T00:00:00Z")
        for i in range(2)
    ]
    newest_first = [
        add_bookmarked(
            conn, f"https://x.com/i/web/status/{100 + i}", f"2026-10-24T{23 - i:02d}:00:00Z"
        )
        for i in range(17)
    ]
    config = config_with_cap(tmp_path, 2, backlog_old_max_rows=0)  # 古い記事の枠は別の test

    [(message_id, text, markup)] = sent_backlog(conn, config)

    assert planned_ids_in(text) == planned
    assert keyboard_ids(markup) == planned + newest_first[:DIG_BACKLOG_BUTTON_ROWS]
    assert len(markup["inline_keyboard"]) == 2 + DIG_BACKLOG_BUTTON_ROWS
    assert all(backlog_line(text, item) for item in newest_first[:15])  # 本文は今までどおり 15 件
    assert "(他 2 件)" in text
    assert (
        f"✅・👎 のボタンは上の {2 + DIG_BACKLOG_BUTTON_ROWS} 行にだけ付けます"
        "(⚡ は今すぐ掘れる行に付けます)"
    ) in text
    assert text.index("のボタンは上の") < text.index(DIG_BACKLOG_READ_NOTE)
    assert "取り直して掘ります" not in text  # 取り直せる本文なしの行は無い

    below = newest_first[DIG_BACKLOG_BUTTON_ROWS]
    api = FakeApi([[backlog_press(f"b:{below}:x", message_id, markup, update_id=1)]])
    poll_once(conn, config, api, logger)
    assert api.answered == [("cb1", "⚠️ この一覧には対応できません")]
    assert api.edited == []
    assert conn.execute("SELECT count(*) FROM dig_dismissals").fetchone()[0] == 0


def test_now_button_also_on_lower_rows_and_on_bodies_that_can_be_refetched(conn, tmp_path) -> None:
    # ⚡ は上の 5 行より下でも、今すぐ掘れる行に付ける。本文が消えた記事も、リンク先から取り直せ
    # れば付ける(GH#446)。✅・👎 は上の 5 行だけ。X の投稿そのものの本文なしの行には付けない
    silence_watchdog(conn)
    newest_first = [
        add_bookmarked(
            conn, f"https://x.com/i/web/status/{100 + i}", f"2026-10-24T{23 - i:02d}:00:00Z"
        )
        for i in range(DIG_BACKLOG_BUTTON_ROWS + 3)
    ]
    top_refetch = add_bookmarked(conn, "https://example.com/top", "2026-10-25T00:00:00Z")
    lower_body, lower_refetch, lower_x = newest_first[-3:]
    add_body(conn, lower_body)
    conn.execute(
        "UPDATE items SET canonical_url = 'https://example.com/lower' WHERE id = ?",
        (lower_refetch,),
    )
    config = config_with_cap(tmp_path, 2)
    [(message_id, text, markup)] = sent_backlog(conn, config)

    rows = markup["inline_keyboard"]
    assert rows[0] == [now_buttons(top_refetch)[0], dismiss_button(top_refetch)]
    assert [now_buttons(lower_body)[0]] in rows
    assert [now_buttons(lower_refetch)[0]] in rows
    assert lower_x not in keyboard_ids(markup)
    assert "⚠️ 本文なし " in backlog_line(text, lower_refetch)
    assert "⚠️ 本文なしの行でも ⚡ があれば、リンク先から本文を取り直して掘ります" in text

    # 取り直せる行の ⚡ は受け付け、dig-now を起動する(取り直すのは dig-now)
    worker = FakeWorker()
    api = FakeApi([[backlog_press(f"b:{lower_refetch}:n", message_id, markup, update_id=1)]])
    poll_once(conn, config, api, logger, dig_now_worker=worker)
    assert api.answered[0][1].startswith(f"⚡ {lower_refetch} を")
    assert queue_row(conn, lower_refetch)["now_requested_at"] is not None
    assert worker.kicks == 1

    # ⚡ の無い行(X の投稿そのもの)の ⚡ は、偽っても受け付けない
    forged = FakeApi([[backlog_press(f"b:{lower_x}:n", message_id, markup, update_id=2)]])
    poll_once(conn, config, forged, logger, dig_now_worker=worker)
    assert forged.answered == [("cb2", "⚠️ この一覧には対応できません")]


@pytest.mark.parametrize("count", [DIG_BACKLOG_BUTTON_ROWS, DIG_BACKLOG_BUTTON_ROWS + 1])
def test_backlog_button_note_only_when_some_rows_have_no_buttons(conn, tmp_path, count) -> None:
    # 予定が無くても同じ。どの行にもボタンがあるときは注記を足さない(GH#411)
    silence_watchdog(conn)
    newest_first = [
        add_bookmarked(
            conn, f"https://x.com/i/web/status/{100 + i}", f"2026-10-24T{23 - i:02d}:00:00Z"
        )
        for i in range(count)
    ]

    [(_, text, markup)] = sent_backlog(conn, config_with_cap(tmp_path, 2))

    assert keyboard_ids(markup) == newest_first[:DIG_BACKLOG_BUTTON_ROWS]
    note = f"✅・👎 のボタンは上の {DIG_BACKLOG_BUTTON_ROWS} 行にだけ付けます"
    assert (note in text) is (count > DIG_BACKLOG_BUTTON_ROWS)
    assert DIG_BACKLOG_READ_NOTE in text


@pytest.mark.parametrize("code", ["p", "x"])
def test_backlog_presses_need_the_button_on_the_pressed_board(conn, tmp_path, code) -> None:
    # ボタンの無い行(上の 5 件より下)の callback は、今すぐ・外す・不要のどれも、偽っても
    # 受け付けない(GH#411。Codex 指摘)。前の夜の一覧(この変更の前に送った 1 通)のように、
    # 押した 1 通の盤面にその行のボタンがあれば受け付ける
    silence_watchdog(conn)
    add_queued_bookmark(conn, "https://a/plan", enqueued_at="2026-07-03T00:00:00Z")
    newest_first = [
        add_bookmarked(
            conn, f"https://x.com/i/web/status/{100 + i}", f"2026-10-24T{23 - i:02d}:00:00Z"
        )
        for i in range(DIG_BACKLOG_BUTTON_ROWS + 1)
    ]
    below = newest_first[-1]
    add_body(conn, below)
    add_queue(conn, below, enqueued_at="2026-07-01T00:00:00Z")  # ⏳ 待ち(今すぐも外すも効く)
    config = config_with_cap(tmp_path, 1)
    [(message_id, text, markup)] = sent_backlog(conn, config)
    assert "⏳ 待ち " in backlog_line(text, below)
    # 下の行は、今すぐ掘れるなら ⚡ だけ(GH#446)。外す・不要のボタンは無い
    assert [now_buttons(below)[0]] in markup["inline_keyboard"]
    assert f"b:{below}:{code}" not in json.dumps(markup)
    before = tuple(queue_row(conn, below))
    worker = FakeWorker()

    forged = FakeApi([[backlog_press(f"b:{below}:{code}", message_id, markup, update_id=1)]])
    poll_once(conn, config, forged, logger, dig_now_worker=worker)

    assert forged.answered == [("cb1", "⚠️ この一覧には対応できません")]
    assert forged.edited == []
    assert tuple(queue_row(conn, below)) == before
    assert conn.execute("SELECT count(*) FROM dig_dismissals").fetchone()[0] == 0
    assert worker.kicks == 0

    old_board = {"inline_keyboard": [[{"text": "前の一覧", "callback_data": f"b:{below}:{code}"}]]}
    old = FakeApi([[backlog_press(f"b:{below}:{code}", message_id, old_board, update_id=2)]])
    poll_once(conn, config, old, logger, dig_now_worker=worker)

    assert old.answered[0][1] != "⚠️ この一覧には対応できません"
    after = queue_row(conn, below)
    if code == "p":
        assert after["status"] == "passed"
    else:
        assert [row[0] for row in conn.execute("SELECT item_id FROM dig_dismissals")] == [below]


# --- 古い記事の枠(GH#449) ---


def old_backlog(conn, count: int) -> list[int]:
    """🔖 の新しい順に count 件の未読(X の投稿そのもの。本文なし・取り直せない)。

    古いほど前の日付。
    """
    return [
        add_bookmarked(
            conn,
            f"https://x.com/i/web/status/{500 + i}",
            f"2026-{7 + i // 28:02d}-{1 + i % 28:02d}T00:00:00Z",
        )
        for i in reversed(range(count))
    ]  # 新しい順(i が大きいほど新しい)


def test_old_rows_rotate_oldest_first_and_wrap_around() -> None:
    pool = [
        {"item_id": i, "marked_at": f"2026-07-{i:02d}T00:00:00Z"} for i in range(12, 0, -1)
    ]  # 新しい順の 12 件
    first = pick_old_rows(pool, None, 5)
    assert [r["item_id"] for r in first] == [1, 2, 3, 4, 5]
    cursor = f"{first[-1]['marked_at']}\t{first[-1]['item_id']}"
    second = pick_old_rows(pool, cursor, 5)
    assert [r["item_id"] for r in second] == [6, 7, 8, 9, 10]
    third = pick_old_rows(pool, f"{second[-1]['marked_at']}\t{second[-1]['item_id']}", 5)
    assert [r["item_id"] for r in third] == [11, 12, 1, 2, 3]  # 一巡したら古い側の先頭へ
    # 前の夜の最後の記事が一覧から消えていても、時刻と id の順で次が決まる
    gone = [r for r in pool if r["item_id"] != 5]
    assert [r["item_id"] for r in pick_old_rows(gone, cursor, 5)] == [6, 7, 8, 9, 10]
    assert pick_old_rows([], cursor, 5) == []
    assert [r["item_id"] for r in pick_old_rows(pool[:3], None, 5)] == [10, 11, 12]
    # 壊れた cursor は読まずに古い側の先頭から(一覧を止めない。Codex 指摘)
    for broken in [
        "2026-07-05T00:00:00Z\t²",
        "x",
        "\t5",
        "2026-07-05T00:00:00Z\t-1",
        "",
        "2026-07-05Tbroken\t5",
        "2026-07-05 00:00:00\t5",
        "2026-02-30T00:00:00Z\t5",
        "２０２６-07-05T00:00:00Z\t5",
        "2026-07-05T0:00:00Z\t5",  # 日時としては読めるが桁が揃わず、文字列の順を誤る
    ]:
        assert [r["item_id"] for r in pick_old_rows(pool, broken, 2)] == [1, 2]


def test_old_section_lists_the_oldest_with_buttons_and_moves_on_next_night(conn, tmp_path) -> None:
    silence_watchdog(conn)
    newest_first = old_backlog(conn, 15 + 30)
    oldest_first = list(reversed(newest_first[15:]))
    config = config_with_cap(tmp_path, 2)

    [(message_id, text, markup)] = sent_backlog(conn, config)

    assert (
        "🗂 古い記事(🔖 から 30 日を過ぎた 30 件のうち、古い順に 5 件。毎晩入れ替わります)"
    ) in text
    assert "✅・👎 のボタンは上の 5 行と古い記事の行にだけ付けます" in text
    for item in oldest_first[:5]:
        assert "(🔖 " in backlog_line(text, item)
    assert keyboard_ids(markup)[-6:] == oldest_first[:5] + [0]
    assert [dismiss_button(oldest_first[0])] in markup["inline_keyboard"]
    assert markup["inline_keyboard"][-1] == [old_bulk_button(5)]
    stored = conn.execute(
        "SELECT old_item_ids FROM dig_backlog_messages WHERE message_id = ?", (message_id,)
    ).fetchone()[0]
    assert json.loads(stored) == oldest_first[:5]
    assert get_state(conn, STATE_BACKLOG_OLD_CURSOR).endswith(f"\t{oldest_first[4]}")

    set_state(conn, STATE_SURVEY_SENT, "")  # 次の夜
    [(_, text2, markup2)] = sent_backlog(conn, config)
    # 押さなかった記事は回し、次の 5 件
    assert keyboard_ids(markup2)[-6:] == oldest_first[5:10] + [0]
    assert "古い順に 5 件" in text2


def test_old_section_absent_when_everything_fits_in_the_newest_rows(conn, tmp_path) -> None:
    silence_watchdog(conn)
    old_backlog(conn, 15)

    [(message_id, text, markup)] = sent_backlog(conn, config_with_cap(tmp_path, 2))

    assert "🗂 古い記事" not in text
    assert 0 not in keyboard_ids(markup)
    assert (
        conn.execute(
            "SELECT old_item_ids FROM dig_backlog_messages WHERE message_id = ?", (message_id,)
        ).fetchone()[0]
        is None
    )
    assert get_state(conn, STATE_BACKLOG_OLD_CURSOR) is None


def test_bulk_dismiss_marks_only_the_old_rows_of_the_pressed_message(conn, tmp_path) -> None:
    silence_watchdog(conn)
    newest_first = old_backlog(conn, 15 + 25)
    oldest_first = list(reversed(newest_first[15:]))
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    already = oldest_first[1]
    conn.execute("INSERT INTO dig_dismissals (item_id) VALUES (?)", (already,))
    read_after = oldest_first[2]  # 一覧を送った後に、カードなどで読んだにした
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('followup_dig', ?, 'yes', '2026-11-28')",
        (read_after,),
    )
    conn.commit()

    api = FakeApi(
        [
            [backlog_press("b:0:z", message_id, markup, update_id=1)],
            [backlog_press("b:0:z", message_id, markup, update_id=2)],  # 押し直し
        ]
    )
    poll_once(conn, config, api, logger)
    poll_once(conn, config, api, logger)

    dismissed = {row[0] for row in conn.execute("SELECT item_id FROM dig_dismissals")}
    # 枠の 5 件のうち、読んだにした記事は不要にしない(6 件目と新しい側は残る)
    assert dismissed == set(oldest_first[:5]) - {read_after}
    assert conn.execute("SELECT count(*) FROM dig_dismissals").fetchone()[0] == 4
    assert api.answered == [
        ("cb1", "👎 古い記事 3 件を不要にしました(夜の一覧に載りません)"),
        ("cb2", "👎 古い記事はどれも不要か読んだにしてあります"),
    ]
    assert api.edited[0][2]["inline_keyboard"][-1] == [old_bulk_button(5, done=True)]
    for item in set(oldest_first[:5]) - {read_after}:
        assert [dismiss_button(item, dismissed=True)] in api.edited[0][2]["inline_keyboard"]


def test_bulk_dismiss_redelivery_skips_every_row_after_undo(conn, tmp_path) -> None:
    silence_watchdog(conn)
    newest_first = old_backlog(conn, 15 + 25)
    oldest = newest_first[-1]
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    api = FakeApi(
        [
            [backlog_press("b:0:z", message_id, markup)],
            [backlog_press(f"b:{oldest}:y", message_id, markup, update_id=2)],
            [backlog_press("b:0:z", message_id, markup)],
            [backlog_press("b:0:z", message_id, markup, update_id=3)],
        ]
    )
    for _ in range(3):
        poll_once(conn, config, api, logger)
    assert (
        conn.execute("SELECT count(*) FROM dig_dismissals WHERE item_id = ?", (oldest,)).fetchone()[
            0
        ]
        == 0
    )
    poll_once(conn, config, api, logger)

    assert (
        conn.execute("SELECT count(*) FROM dig_dismissals WHERE item_id = ?", (oldest,)).fetchone()[
            0
        ]
        == 1
    )
    assert [
        row["kind"]
        for row in conn.execute("SELECT kind FROM processed_callbacks ORDER BY callback_id")
    ] == ["backlog_old_bulk", "backlog_dismiss", "backlog_old_bulk"]


@pytest.mark.parametrize("case", ["no_old_section", "not_on_board", "other_chat"])
def test_bulk_dismiss_not_tied_to_an_old_section_is_refused(conn, tmp_path, case) -> None:
    silence_watchdog(conn)
    old_backlog(conn, 15 if case == "no_old_section" else 15 + 3)
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)
    board = markup
    if case == "not_on_board":
        board = {"inline_keyboard": markup["inline_keyboard"][:-1]}  # まとめて不要の段を外す
    update = backlog_press("b:0:z", message_id, board, update_id=1)
    if case == "other_chat":
        update["callback_query"]["message"]["chat"]["id"] = CHAT_ID + 1

    api = FakeApi([[update]])
    poll_once(conn, config, api, logger)

    assert api.answered == [("cb1", "⚠️ この一覧には対応できません")]
    assert conn.execute("SELECT count(*) FROM dig_dismissals").fetchone()[0] == 0


def test_row_dismiss_in_the_old_section_keeps_the_bulk_button(conn, tmp_path) -> None:
    silence_watchdog(conn)
    newest_first = old_backlog(conn, 15 + 10)  # 古い記事 10 件 → 枠は 2 件
    oldest = newest_first[-1]
    config = config_with_cap(tmp_path, 2)
    [(message_id, _, markup)] = sent_backlog(conn, config)

    api = FakeApi([[backlog_press(f"b:{oldest}:x", message_id, markup, update_id=1)]])
    poll_once(conn, config, api, logger)

    assert api.answered[0][1].startswith(f"👎 {oldest} を不要にしました")
    board = api.edited[0][2]["inline_keyboard"]
    assert [dismiss_button(oldest, dismissed=True)] in board
    assert board[-1] == [old_bulk_button(2)]  # まとめて不要の段は残る(まだ全部ではない)


@pytest.mark.parametrize(
    ("old_total", "max_rows", "expected"),
    [
        (0, 5, 0),
        (1, 5, 1),
        (3, 5, 1),
        (5, 5, 1),
        (6, 5, 2),
        (12, 5, 3),
        (25, 5, 5),
        (175, 5, 5),
        (12, 2, 2),
        (12, 0, 0),
    ],
)
def test_old_rows_scale_with_how_many_old_items_there_are(old_total, max_rows, expected) -> None:
    # 古い記事 5 件につき 1 件(切り上げ)で、上限まで(GH#449。ユーザーの判断)
    assert old_rows_count(old_total, max_rows) == expected


def test_old_section_counts_only_items_past_the_min_days(conn, tmp_path) -> None:
    # 新しい側の 15 行に入らなくても、🔖 から 30 日を過ぎていない記事は古い記事の枠に出ない
    silence_watchdog(conn)
    recent = (jst_now() - timedelta(days=3)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    for i in range(15 + 10):
        add_bookmarked(conn, f"https://x.com/i/web/status/{900 + i}", recent)

    [(_, text, _)] = sent_backlog(conn, config_with_cap(tmp_path, 2))
    assert "🗂 古い記事" not in text

    set_state(conn, STATE_SURVEY_SENT, "")
    [(_, text0, markup0)] = sent_backlog(conn, config_with_cap(tmp_path, 2, backlog_old_min_days=0))
    assert (
        "🗂 古い記事(🔖 から 0 日を過ぎた 10 件のうち、古い順に 2 件。毎晩入れ替わります)"
    ) in text0
    assert markup0["inline_keyboard"][-1] == [old_bulk_button(2)]


def test_old_section_off_with_max_rows_zero(conn, tmp_path) -> None:
    silence_watchdog(conn)
    old_backlog(conn, 15 + 30)

    [(message_id, text, markup)] = sent_backlog(
        conn, config_with_cap(tmp_path, 2, backlog_old_max_rows=0)
    )

    assert "🗂 古い記事" not in text
    assert 0 not in keyboard_ids(markup)
    assert get_state(conn, STATE_BACKLOG_OLD_CURSOR) is None
