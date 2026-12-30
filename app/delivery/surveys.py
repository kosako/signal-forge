"""夜の未消化一覧・🔖追い掛け・watchdog・朝バッチ失敗通知・週 1 回の読んだのまとめ確認と仮説の問い
(設計 04 §4 / 05 §1.2, §4)。

夜アンケートの 2 問(巡回した?・読むのにかかった時間)は 2026-11-22 で送るのをやめた(GH#440 の
3 本目)。巡回は日曜の夜の週の仮説の問いで確かめる
([weekly].enabled のとき)。送った質問のボタンは受信デーモンが今までどおり
受け付ける(q1_keyboard・q2_keyboard は ✓ の盤面に使う)。夜の送信の時刻と送信済みの state は、
未消化一覧と追い掛けのために残す。

- 起動は受信デーモン(intel poll)の内蔵タイマー(送信経路をポーラーに集約)。
  時刻は config([telegram].survey_time / watchdog_time。JST)
- 送信済み管理は telegram_state の日付キー。**送信前に記録する**(途中まで送れた
  一覧を、もう一度頭から送らないため。送れなかった晩の記事も翌晩の一覧に出る。
  Telegram 送信自体のリトライは TelegramApi が3回行う)
- 通知のレート制限: 同一種別1日1通。朝バッチ失敗は新しい段があれば追加する(設計 05 §4)
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import traceback
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import NamedTuple

from app import source_health
from app.backup import stale_backup_since
from app.config import Config
from app.costs import month_cost_alert
from app.db import is_permanent_db_error, is_transient_db_error
from app.delivery.state import get_state, set_state
from app.delivery.telegram import (
    TITLE_MAX_CHARS,
    DeliveryError,
    TelegramApi,
    escape_and_truncate,
    escape_text,
    extra_button_rows,
    keep_button,
    link_html,
    now_and_translation_buttons,
    pack_line_groups,
    visible_length,
)
from app.dig import (
    DigCandidate,
    DigState,
    dig_now_marked,
    dig_states,
    dug_on,
    items_with_cards,
    next_morning_plan,
    refetchable_items,
)
from app.dig_take import dismissed_items, read_items
from app.item_keep import kept_items
from app.item_translation_ledger import translatable_items
from app.jst import JST, jst_day_bounds_utc, today_jst
from app.reply_targets import record_reply_target
from app.source_health import X_FAILURE_ALERT, source_failure_alerts
from app.weekly import (
    ANSWER_CODES,
    ANSWER_LABELS,
    SECTION_LABELS,
    answer_effect,
    evidence_line,
)
from app.withdrawals import ERASED, withdrawn_item

STATE_SURVEY_SENT = "survey_sent_date"
STATE_WATCHDOG_NOTIFIED = "watchdog_notified_date"
STATE_WATCHDOG_CHECKED = "watchdog_checked_date"
STATE_RUN_FAILURE_NOTIFIED = "run_failure_notified_date"  # 旧キー。配備当日の抑止にだけ使う
STATE_RUN_FAILURE_NOTIFIED_STAGES = "run_failure_notified_stages"
STATE_FAILED_UPDATE_NOTIFIED = "failed_update_notified_date"
STATE_SOURCE_REPORT_SENT = "source_report_sent_date"
STATE_COST_CHECKED = "cost_checked_date"
# 今月に知らせ終えたもの(costs.month_cost_alert の key。空白区切り)
STATE_COST_NOTIFIED = "cost_notified"
STATE_READ_CONFIRM_SENT = "read_confirm_sent_date"
STATE_WEEKLY_SENT = "weekly_sent_date"
# 想定外の例外で失敗した内蔵タイマー(GH#731)と子の見回り(GH#743)。{名前: 最後に失敗した時刻(UTC)}
# の JSON
STATE_TIMER_FAILURES = "timer_failures"
STATE_TIMER_FAILURES_NOTIFIED = "timer_failures_notified"  # 朝に知らせ終えた分(同じ形)

READ_MIN_CHOICES = ("5", "10", "15", "20", "30")  # 質問2の5択(設計 04 §4)

# 未消化 🔖 一覧(GH#88)。可視テキストを 4096 字制限に収める(URL は href 側で不算入)
DIG_BACKLOG_MAX_ITEMS = 15
DIG_BACKLOG_TITLE_MAX_CHARS = 80
# 1 通の可視の長さの上限(Telegram の 4096 字に余裕を残す)。明朝の予定の行は上限 15 件に
# 数えないので、超えたら行の単位で次の 1 通に分ける(GH#349)
DIG_BACKLOG_TEXT_MAX_CHARS = 4000
# 見出しは「まだ読んでいない記事」(GH#409。消えるのは読んだ・不要にしたとき。掘っただけでは消えない)
DIG_BACKLOG_TITLE = "🔖 まだ読んでいない記事"
DIG_BACKLOG_CONTINUED = f"{DIG_BACKLOG_TITLE}(続き)"
# 一覧の行のボタン(明朝の予定の行の skip = GH#349、今すぐ = GH#388、読んだ・不要 = GH#409。
# 設計 06 §2・04 §3)。1 通のボタンの数の上限は、Telegram の inline keyboard の上限(約 100)に
# 余裕を残す。超えるなら行の単位で次の 1 通に分ける
DIG_BACKLOG_MAX_BUTTONS = 50
# 古い記事の枠(GH#449)。新しい側の DIG_BACKLOG_MAX_ITEMS 行に入らず、🔖 から
# [dig].backlog_old_min_days を過ぎた未読を、古い順に毎晩出す。数は対象 DIG_BACKLOG_OLD_PER 件に
# つき 1 件(切り上げ)で、[dig].backlog_old_max_rows まで。押さなかった記事は次の夜に次の分へ回し、
# 一巡したら古い側の先頭に戻る(勝手には外さない)
DIG_BACKLOG_OLD_PER = 5
# 前の夜に出した古い記事の最後の 1 件(`<marked_at>\t<item_id>`)。次の夜はこの次から出す
STATE_BACKLOG_OLD_CURSOR = "dig_backlog_old_cursor"
DIG_BACKLOG_OLD_BULK = "b:0:z"  # 「古い記事をまとめて不要」のボタンの callback_data
# 行のボタンを付ける行の数(明朝の予定の行は数えずに必ず付ける。GH#411)。15 行すべてに付けると
# ボタンが縦に 15 段以上並び、多すぎる(ユーザーのフィードバック 2026-11-13)。付けるのは新しい順の
# 上から。下の行は、上の行が一覧から外れると次の夜から上がってくる
DIG_BACKLOG_BUTTON_ROWS = 5
# 今すぐのボタンを付ける行の状態(本文があり、掘り終えておらず、パスもしていない。GH#388)。
# 明朝の予定の行(planned)の今すぐは、この状態によらず付ける
DIG_NOW_STATES: frozenset[DigState | None] = frozenset({"planned", "waiting", None})
# 一覧から消える操作の案内(GH#398・GH#409)。深掘りの段が動いているときだけ、注記の最後に置く。
# カードへのリプライは、返事をしない設定・返事の上限を超えた日は感想として残るだけで take に
# ならず、一覧から外れない。どの設定でも確かに外れるボタンだけを案内する。深掘りカードには
# ✅ 読んだだけがある(👎 不要は GH#706 で外した)
DIG_BACKLOG_READ_NOTE = (
    "✅ 読み終えたら「✅ 読んだ」、要らなければ「👎 不要」を押すと一覧から外れます"
    "(✅ 読んだは深掘りカードにもあります)"
)
# 未消化一覧の各行の深掘りの状態の印(GH#349。設計 06 §2)。None(キューに無く本文もある)と
# done(掘り終えた)は印なし。掘ったかどうかは本人にとって意味がなく、読む材料があることは行の
# ✅ 読んだのボタンで分かる(GH#409。ユーザーの判断)
DIG_STATE_MARKS: dict[DigState, str] = {
    "planned": "🗓 明朝",
    "waiting": "⏳ 待ち",
    "passed": "⏭️ パス",
    "no_body": "⚠️ 本文なし",
}

# watchdog の 1 通の上限。Telegram の 4096 字に余裕を残す(超えると試し直すたびに送信が
# 失敗し、watchdog が届かない。GH#124 でソースの行が可変長になった)
WATCHDOG_TEXT_MAX_CHARS = 4000
SOURCE_REPORT_MAX_CHARS = 4000
FAILED_UPDATE_TEXT_MAX_CHARS = 4000

# 週 1 回の読んだのまとめ確認(GH#399。設計 04 §4・06 §2)。日曜の夜アンケート(未消化一覧)の後に
# 1 通。載せる行は未消化一覧と同じく 15 件まで(行のボタン 15 個と全部のボタン 1 個)
READ_CONFIRM_WEEKDAY = 6  # datetime.weekday() の日曜
READ_CONFIRM_MAX_ITEMS = 15
READ_CONFIRM_BUTTONS_PER_ROW = 3
READ_CONFIRM_ALL_LABEL = "✅ 全部読んだにする"

# 週の仮説の問い(GH#440。設計 04 §4)。日曜の夜、読んだのまとめ確認の後に 1 つずつ送る
WEEKLY_WEEKDAY = 6  # datetime.weekday() の日曜(作る朝と同じ。app/weekly.py の WEEKDAY)
WEEKLY_QUESTION_MAX_CHARS = 300  # 問いの表示の上限(作るときに 120 字を超える問いは捨てている)
WEEKLY_INTRO = (
    "今週の行動から立てた仮説です。合っているかをボタンで答えてください。"
    "補足は、そのメッセージへのリプライで書けます"
)


def _mark(text: str, is_selected: bool) -> str:
    return f"{text} ✓" if is_selected else text


def q1_keyboard(date_compact: str, *, selected: str | None = None) -> dict:
    """質問1(巡回した?)。selected は y|n(✓ 反映用。設計 04 §3)。"""
    return {
        "inline_keyboard": [
            [
                {"text": _mark("はい", selected == "y"), "callback_data": f"q1:{date_compact}:y"},
                {"text": _mark("いいえ", selected == "n"), "callback_data": f"q1:{date_compact}:n"},
            ]
        ]
    }


def q2_keyboard(date_compact: str, *, selected: str | None = None) -> dict:
    """質問2(読了時間)。selected は分数文字列。"""
    return {
        "inline_keyboard": [
            [
                {
                    "text": _mark(f"{minutes}分", selected == minutes),
                    "callback_data": f"q2:{date_compact}:{minutes}",
                }
                for minutes in READ_MIN_CHOICES
            ]
        ]
    }


def weekly_keyboard(question_id: int, *, selected: str | None = None) -> dict:
    """週の仮説の問い(GH#440)。selected は yes|no|unsure(✓ 反映用)。"""
    return {
        "inline_keyboard": [
            [
                {
                    "text": _mark(ANSWER_LABELS[value], selected == value),
                    "callback_data": f"w:{question_id}:{code}",
                }
                for code, value in ANSWER_CODES.items()
            ]
        ]
    }


# 関心プロファイルに足す案のボタン(GH#440 の 2 本目)。a = 足す / x = やめる
PROPOSAL_CODES = {"a": "applied", "x": "declined"}
PROPOSAL_LABELS = {"applied": "✅ 足す", "declined": "やめる"}


def proposal_keyboard(proposal_id: int, *, selected: str | None = None) -> dict:
    """関心プロファイルに足す案(GH#440 の 2 本目)。selected は applied|declined(✓ 反映用)。"""
    return {
        "inline_keyboard": [
            [
                {
                    "text": _mark(PROPOSAL_LABELS[status], selected == status),
                    "callback_data": f"p:{proposal_id}:{code}",
                }
                for code, status in PROPOSAL_CODES.items()
            ]
        ]
    }


def proposal_text(position: int, section: str, line: str) -> str:
    """関心プロファイルに足す案の本文。行は外部の本文に由来する LLM の文なので escape する。

    行は切らずに全文を出す(承認で足すのは、この行の写しそのもの。作るときに 1 行に潰して 60 字まで
    に限っているので、escape しても Telegram の上限に届かない)。
    """
    return "\n".join(
        [
            f"📝 関心のメモに足す案(今週の仮説 {position})",
            f"「{SECTION_LABELS[section]}」の節に、次の 1 行を足します。",
            f"- {escape_text(line)}",
            "足すのは「✅ 足す」を押したときだけです。",
        ]
    )


# 今の重点で X の検索の枠を入れ替える案(GH#433 の 6 本目。設計 04 §3・§4)。
# callback は x:{id}:{N|n|r}
# 案に並べる config の枠の表示の上限。入れる検索の文は切らない(承認する文と送る文を同じにする。
# 検索の語は 40 字 × 3 個までなので、escape しても Telegram の上限に届かない)
FOCUS_X_SLOT_MAX_CHARS = 300


def focus_x_keyboard(
    proposal_id: int,
    slot_count: int,
    *,
    status: str = "proposed",
    slot: int | None = None,
) -> dict:
    """案のボタン。status は台帳の状態(proposed・approved・declined・reverted・expired)。"""
    if status == "approved":
        rows = [
            [
                {"text": f"✓ {slot} と入れ替え中", "callback_data": f"x:{proposal_id}:{slot}"},
                {"text": "↩️ 元に戻す", "callback_data": f"x:{proposal_id}:r"},
            ]
        ]
    elif status == "declined":
        rows = [[{"text": "入れない ✓", "callback_data": f"x:{proposal_id}:n"}]]
    elif status == "reverted":
        rows = [[{"text": "↩️ 元に戻した ✓", "callback_data": f"x:{proposal_id}:r"}]]
    elif status == "expired":
        rows = [[{"text": "重点から外れました", "callback_data": f"x:{proposal_id}:n"}]]
    else:
        rows = [
            [
                {"text": f"{n} と入れ替える", "callback_data": f"x:{proposal_id}:{n}"}
                for n in range(1, slot_count + 1)
            ],
            [{"text": "入れない", "callback_data": f"x:{proposal_id}:n"}],
        ]
    return {"inline_keyboard": rows}


def focus_x_text(row: Mapping, slots: Sequence[str], activated_at: str | None) -> str:
    """案の 1 通の本文。話題の名前と検索の文は外部の本文に由来するので escape する。"""
    since = ""
    if activated_at:
        day = datetime.strptime(activated_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        day = day.astimezone(JST)
        since = f" {day.month}/{day.day} から"
    name = escape_and_truncate(" ".join(str(row["topic_name"]).split()), 60)
    lines = [
        "🔍 X の検索の枠を、今の重点で 1 本入れ替えますか?",
        f"「{name}」が{since}今の重点です。",
        f"入れる検索: {escape_text(row['query'])}",
        "今の枠:",
    ]
    lines += [
        f"{n}. {escape_and_truncate(slot, FOCUS_X_SLOT_MAX_CHARS)}"
        for n, slot in enumerate(slots, start=1)
    ]
    lines.append(
        "入れ替える枠の番号を押してください。重点から外れたら、次の朝から元の枠に戻します。"
        "1 日に読む件数は変わりません。"
    )
    return "\n".join(lines)


def followup_keyboard(
    item_id: int,
    *,
    selected: str | None = None,
    with_now: bool = False,
    now_marked: bool = False,
    with_translation: bool = False,
    translation_marked: bool = False,
    with_detail: bool = False,
    kept: bool = False,
) -> dict:
    """🔖追い掛け(深掘りした?)。selected は y|n。

    2 行目からは GH#720 と GH#757 のボタンで、1 行に 2 つまで並べる(3 つ並べると、携帯の幅で文言が
    切れる)。
    digest の記事と同じ「⚡ 今すぐ深掘り」と「🇯🇵 和訳」は、使える記事にだけ付ける。今すぐの code は
    w(n は「いいえ」)。「📖 詳しく」は digest の記事の本文を返信で送る。何度でも押せるので、✓ は
    付けない。最後の「⭐ 保存版」はどの記事にも付け、kept(保存版にしてある)なら ✓ を付ける。
    """
    rows = [
        [
            {"text": _mark("はい", selected == "y"), "callback_data": f"f:{item_id}:y"},
            {"text": _mark("いいえ", selected == "n"), "callback_data": f"f:{item_id}:n"},
        ]
    ]
    extra = now_and_translation_buttons(
        f"f:{item_id}",
        now_code="w",
        with_now=with_now,
        now_marked=now_marked,
        with_translation=with_translation,
        translation_marked=translation_marked,
    )
    if with_detail:
        extra.append({"text": "📖 詳しく", "callback_data": f"f:{item_id}:m"})
    extra.append(keep_button(f"f:{item_id}", kept))
    return {"inline_keyboard": rows + extra_button_rows(extra)}


class BacklogButtons(NamedTuple):
    """未消化一覧の 1 行のボタン。

    now = ⚡ 今すぐ(GH#388)、skip = ⏭️ 外す(明朝の予定の行。GH#349)、read = ✅ 読んだ(カードを
    送ったことがある行)、dismiss = 👎 不要(どの行にも。GH#409)。新しく送る一覧には skip を
    付けない(GH#710。使われず、👎 不要が予定からも外す)。skip は、既に送った一覧の盤面を、
    押されたメッセージのボタンから作り直すときに残すためにある。
    """

    item_id: int
    now: bool
    skip: bool
    read: bool = False
    dismiss: bool = False

    @property
    def count(self) -> int:
        return int(self.now) + int(self.skip) + int(self.read) + int(self.dismiss)


def backlog_keyboard(
    rows: Sequence[BacklogButtons],
    *,
    passed: Collection[int] = (),
    now_marked: Collection[int] = (),
    read: Collection[int] = (),
    dismissed: Collection[int] = (),
) -> dict:
    """未消化一覧の 1 通のボタン。その 1 通に載せた行ごとに 1 列(⚡ 今すぐ・⏭️ 外す・✅ 読んだ・
    👎 不要 の順)。

    押した後の盤面(設計 04 §3)では、外した item(passed)の skip と、今すぐの依頼を受け付けた・
    掘り終えた item(now_marked)の今すぐに ✓ を付ける。読んだにしてある item(read)の読んだと、
    不要にしてある item(dismissed)の不要には ✓ を付け、押すと取り消す(b:{id}:u・b:{id}:y。
    日曜のまとめ確認と同じ形。GH#409)。
    """
    keyboard: list[list[dict]] = []
    for row in rows:
        buttons = []
        if row.now:
            buttons.append(
                {
                    "text": _mark(f"⚡ {row.item_id} を今すぐ", row.item_id in now_marked),
                    "callback_data": f"b:{row.item_id}:n",
                }
            )
        if row.skip:
            buttons.append(
                {
                    "text": _mark(f"⏭️ {row.item_id} を外す", row.item_id in passed),
                    "callback_data": f"b:{row.item_id}:p",
                }
            )
        if row.read:
            is_read = row.item_id in read
            buttons.append(
                {
                    "text": _mark(f"✅ {row.item_id} を読んだ", is_read),
                    "callback_data": f"b:{row.item_id}:{'u' if is_read else 'r'}",
                }
            )
        if row.dismiss:
            is_dismissed = row.item_id in dismissed
            buttons.append(
                {
                    "text": _mark(f"👎 {row.item_id} は不要", is_dismissed),
                    "callback_data": f"b:{row.item_id}:{'y' if is_dismissed else 'x'}",
                }
            )
        keyboard.append(buttons)
    return {"inline_keyboard": keyboard}


_APP_DIR = Path(__file__).parents[1]


def _raised_at(error: Exception) -> str:
    """例外が発生した場所(`app/...:行`。GH#731)。

    標準ライブラリなどの奥で起きたときも直す場所が分かるよう、app/ の中で最後の frame を選ぶ。
    app/ の frame が無ければ最後の frame の file 名だけを使う(絶対 path を出さない)。
    """
    frames = [
        (Path(frame.f_code.co_filename), line)
        for frame, line in traceback.walk_tb(error.__traceback__)
    ]
    for path, line in reversed(frames):
        if path.is_relative_to(_APP_DIR):
            return f"{path.relative_to(_APP_DIR.parent)}:{line}"
    path, line = frames[-1]
    return f"{path.name}:{line}"


def _is_unexpected(error: Exception) -> bool:
    """送信の失敗・ロック競合・恒久的な DB エラーのどれでもないか(GH#731)。"""
    return not (
        isinstance(error, DeliveryError)
        or is_transient_db_error(error)
        or is_permanent_db_error(error)
    )


def _failure_to_raise(failures: Sequence[Exception]) -> Exception:
    """重なった失敗のうち投げる 1 つ。恒久的な DB エラー、想定外の例外、最初の失敗の順に選ぶ。

    恒久的な DB エラーだけがプロセスを落とし、想定外の例外だけを翌朝に知らせるので、先に起きた
    送信の失敗などに隠さない(GH#731)。
    """
    for is_first_choice in (is_permanent_db_error, _is_unexpected):
        for error in failures:
            if is_first_choice(error):
                return error
    return failures[0]


def timer_failures(
    conn: sqlite3.Connection, key: str = STATE_TIMER_FAILURES
) -> dict[str, datetime]:
    """想定外の例外で失敗したことのある定時の処理の名前と、最後に失敗した時刻(GH#731・#743)。

    読めない値は、記録が無いものとして扱う(受信停止の知らせと doctor を道連れにしない。次の失敗の
    記録で書き直される)。
    """
    recorded = get_state(conn, key) or "{}"
    try:
        # 表示に使う JST までここで変換し、変換できない日時も読めない値に含める
        return {
            name: datetime.fromisoformat(at).astimezone(JST)
            for name, at in json.loads(recorded).items()
        }
    except Exception:
        return {}


def set_timer_failures(
    conn: sqlite3.Connection, failures: Mapping[str, datetime], key: str = STATE_TIMER_FAILURES
) -> None:
    recorded = {name: at.astimezone(UTC).isoformat() for name, at in failures.items()}
    set_state(conn, key, json.dumps(recorded, ensure_ascii=False))


def format_timer_failures(failures: Mapping[str, datetime]) -> str:
    return "、".join(
        f"{name} ({at.astimezone(JST).strftime('%m-%d %H:%M')})" for name, at in failures.items()
    )


class _TimerFailure(NamedTuple):
    error: Exception
    at: datetime  # 失敗した時刻。前のタイマーが長引くと、周期の始まりとは分の単位でずれる


def _record_timer_failures(
    conn: sqlite3.Connection, failures: Mapping[str, _TimerFailure], logger: logging.Logger
) -> None:
    """想定外の例外で失敗したタイマーがあれば残す。朝の知らせと doctor #8 が読む(GH#731)。

    受信を止めないための経路なので、残せなくても投げない(失敗そのものは ERROR に残っている)。
    """
    unexpected = {
        name: failure.at for name, failure in failures.items() if _is_unexpected(failure.error)
    }
    if not unexpected:
        return
    try:
        set_timer_failures(conn, timer_failures(conn) | unexpected)
    except Exception as e:
        logger.error(
            "失敗した定時の処理を記録できない: %s", type(e).__name__, extra={"stage": "poll"}
        )


@contextmanager
def _isolate_timer(
    conn: sqlite3.Connection,
    name: str,
    failures: dict[str, _TimerFailure],
    logger: logging.Logger,
    current_time: Callable[[], datetime],
) -> Iterator[None]:
    try:
        yield
    except Exception as error:
        # 例外の本文には Telegram の応答や送信内容が含まれ得る。
        logger.error(
            "定時の処理 %s 失敗: %s (%s)",
            name,
            type(error).__name__,
            _raised_at(error),
            extra={"stage": "poll"},
        )
        failures[name] = _TimerFailure(error, current_time())
        # 読みかけの SELECT は、例外の traceback が cursor を持つ間、古い snapshot を残す。ほかの
        # プロセスが書くと、この接続の書き込みは locked で失敗し続けるので、ここで手放す(GH#731)。
        # except を抜けてから包んだ例外は __cause__ だけに付くので、両方をたどる
        chain: list[BaseException | None] = [error]
        seen: set[int] = set()
        while chain:
            linked = chain.pop()
            if linked is None or id(linked) in seen:
                continue
            seen.add(id(linked))
            traceback.clear_frames(linked.__traceback__)
            chain += [linked.__cause__, linked.__context__]
        if conn.in_transaction:
            # BEGIN の後で失敗したまま続けると、後ろのタイマーと受信の書き込みが確定されず、
            # 書き込みのロックも残る(GH#731)。戻せなければ投げて、恒久的な DB エラーとして落とす
            conn.execute("ROLLBACK")


def run_isolated(
    conn: sqlite3.Connection,
    name: str,
    action: Callable[[], None],
    logger: logging.Logger,
    current_time: Callable[[], datetime],
) -> bool:
    """受信の周期で動かす処理 1 つを実行し、成功したかを返す(GH#743)。

    想定外の例外は受け止め、内蔵タイマーと同じ記録に残す(翌朝に知らせる)。DB のロック競合と
    恒久的な DB エラーは投げる(待つか、プロセスを落とすかは run_poller が決める)。
    """
    failures: dict[str, _TimerFailure] = {}
    with _isolate_timer(conn, name, failures, logger, current_time):
        action()
    if not failures:
        return True
    if not _is_unexpected(failures[name].error):
        raise failures[name].error
    _record_timer_failures(conn, failures, logger)
    return False


def run_due_timers(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    logger: logging.Logger,
    now: datetime,
    *,
    now_fn: Callable[[], datetime] | None = None,
    unrecorded_read_confirms: list[SentReadConfirm] | None = None,
    unrecorded_backlog_messages: list[SentBacklogMessage] | None = None,
) -> None:
    """期限が来たタイマー(夜アンケート・watchdog・週 1 回のソースの健康診断と読んだのまとめ
    確認)を実行する。
    poll ループから毎周期呼ぶ(失敗した後は受信と別に間を空けて試し直す。poller の
    TIMER_RETRY_S。GH#224)。
    1 つが失敗しても後続を試し、最後に失敗を 1 つ投げる(選び方は _failure_to_raise)。想定外の
    例外で失敗したタイマーは、翌朝に知らせるために記録する(GH#731)。

    now は JST aware。ポーラー停止中に時刻を跨いだ場合は次の起動周期で送る(遅延送信)。
    日付を跨いだ分は送らない(昨日の夜アンケートを今日送っても回答が汚れるだけ)。
    unrecorded_read_confirms は、送れたのに台帳へ記録できなかったまとめ確認(GH#399)。run_poller が
    周期をまたいで持ち、ここで記録だけを試し直す(送り直さない)。
    unrecorded_backlog_messages も同様に、夜の一覧の記録だけを試し直す(GH#471)。
    """
    today = now.strftime("%Y-%m-%d")
    # poller は実時計を渡す。直接呼ぶ場合は渡された周期時刻を使う。
    current_time = now_fn if now_fn is not None else lambda: now
    if unrecorded_read_confirms is None:
        unrecorded_read_confirms = []
    if unrecorded_backlog_messages is None:
        unrecorded_backlog_messages = []
    failures: dict[str, _TimerFailure] = {}
    with _isolate_timer(conn, "夜アンケート", failures, logger, current_time):
        # 前の夜の記録と古い記事の枠の位置を戻してから、次の一覧を作る。
        record_unrecorded_backlog_messages(conn, unrecorded_backlog_messages)
        if (
            _is_due(now, config.telegram.survey_time)
            and get_state(conn, STATE_SURVEY_SENT) != today
        ):
            set_state(conn, STATE_SURVEY_SENT, today)
            send_evening_survey(conn, config, api, logger, now, unrecorded_backlog_messages)
    with _isolate_timer(conn, "watchdog", failures, logger, current_time):
        if (
            _is_due(now, config.telegram.watchdog_time)
            and get_state(conn, STATE_WATCHDOG_NOTIFIED) != today
        ):
            problems = _watchdog_problems(
                conn, config, now, get_state(conn, STATE_WATCHDOG_CHECKED)
            )
            if problems:
                # 通知系は送信成功後に state を立てる(失敗した日に沈黙しない。夜アンケートの
                # 送信前記録とは目的が逆: 通知は届くまで再試行してよい)。
                # 同一種別1日1通なので、見つけた問題は1通にまとめる
                api.send_message(
                    _require_chat_id(config),
                    escape_and_truncate(
                        "\n".join(f"⚠️ watchdog: {p}" for p in problems), WATCHDOG_TEXT_MAX_CHARS
                    ),
                )
                set_state(conn, STATE_WATCHDOG_NOTIFIED, today)
                logger.warning(f"watchdog 通知: {' / '.join(problems)}", extra={"stage": "poll"})
            set_state(conn, STATE_WATCHDOG_CHECKED, today)
    with _isolate_timer(conn, "費用の知らせ", failures, logger, current_time):
        # 前のタイマーの間に日付が変わっていたら送らない(変わった日の周期で見直す)
        if (
            _is_due(now, config.telegram.watchdog_time)
            and get_state(conn, STATE_COST_CHECKED) != today
            and (checked_at := current_time()).strftime("%Y-%m-%d") == today
        ):
            # 送り直す間に UTC の月をまたいだら、またぐ前の月を見る
            hour, minute = map(int, config.telegram.watchdog_time.split(":"))
            due = now.replace(hour=hour, minute=minute)
            same_month = due.astimezone(UTC).month == checked_at.astimezone(UTC).month
            alert = month_cost_alert(conn, config, checked_at if same_month else due)
            notified = (get_state(conn, STATE_COST_NOTIFIED) or "").split()
            if alert is not None and alert[0] not in notified:
                key, text = alert
                api.send_message(_require_chat_id(config), escape_text(text))
                this_month = [k for k in notified if k.split(":")[0] == key.split(":")[0]]
                set_state(conn, STATE_COST_NOTIFIED, " ".join([*this_month, key]))
                logger.info("費用の知らせを送った", extra={"stage": "poll"})
            set_state(conn, STATE_COST_CHECKED, today)
    with _isolate_timer(conn, "処理できなかった操作の通知", failures, logger, current_time):
        if get_state(conn, STATE_FAILED_UPDATE_NOTIFIED) != today:
            _notify_failed_updates(conn, config, api, now, today)
    # 週 1 回のソースの健康診断(GH#150)。夜アンケートと同じ時刻。日曜を逃したらその週は送らない
    # (夜アンケートと同じく、日付を跨いだ分は送らない)。通知系なので送れた後に state を立てる
    with _isolate_timer(conn, "ソースの健康診断", failures, logger, current_time):
        if (
            now.weekday() == source_health.REPORT_WEEKDAY
            and _is_due(now, config.telegram.survey_time)
            and get_state(conn, STATE_SOURCE_REPORT_SENT) != today
        ):
            report = source_health.source_health_report(conn, config, today)
            if current_time().strftime("%Y-%m-%d") == today:
                api.send_message(
                    _require_chat_id(config), escape_and_truncate(report, SOURCE_REPORT_MAX_CHARS)
                )
                set_state(conn, STATE_SOURCE_REPORT_SENT, today)
                logger.info("ソースの健康診断を送った", extra={"stage": "poll"})
    # 週 1 回の読んだのまとめ確認(GH#399)。日曜の夜アンケート(未消化一覧)の後。日曜を逃したら
    # その週は送らない。送れた後に state を立てる(健康診断と同じ。対象が無い週も立てる)。
    # 送れたのに記録できなかった分は、曜日を問わず先に記録する(日付を跨いでも 1 通のボタンを生かす)
    with _isolate_timer(conn, "まとめ確認の記録", failures, logger, current_time):
        record_unrecorded_read_confirms(conn, unrecorded_read_confirms)
    with _isolate_timer(conn, "読んだのまとめ確認", failures, logger, current_time):
        if (
            now.weekday() == READ_CONFIRM_WEEKDAY
            and _is_due(now, config.telegram.survey_time)
            and get_state(conn, STATE_READ_CONFIRM_SENT) != today
            and current_time().strftime("%Y-%m-%d") == today
        ):
            send_read_confirm(conn, config, api, logger, today, unrecorded_read_confirms)
            set_state(conn, STATE_READ_CONFIRM_SENT, today)
    # 週の仮説の問い(GH#440)。日曜の夜、まとめ確認の後。問いがあって全部送れたときだけ state を
    # 立てる(朝バッチが作れなかった日は、同じ日の再走で作られたら送れるよう、夜のうちは見続ける)
    with _isolate_timer(conn, "週の仮説の問い", failures, logger, current_time):
        if (
            config.weekly.enabled
            and now.weekday() == WEEKLY_WEEKDAY
            and _is_due(now, config.telegram.survey_time)
            and get_state(conn, STATE_WEEKLY_SENT) != today
            and current_time().strftime("%Y-%m-%d") == today
            and send_weekly_questions(conn, config, api, logger, today)
        ):
            set_state(conn, STATE_WEEKLY_SENT, today)
    # 今の重点で X の検索の枠を入れ替える案(GH#433 の 6 本目)。その日の朝のダイジェストを送った後に
    # 1 通。案があるかは毎周期確かめる(台帳の行が送った印。送れなければ次の周期に送り直す)
    with _isolate_timer(conn, "X の検索枠の案", failures, logger, current_time):
        if (
            config.focus.enabled
            and config.x.enabled
            and config.x_search.slots
            and _digest_sent(conn, today)
        ):
            send_focus_x_proposal(conn, config, api, logger, now)
    _record_timer_failures(conn, failures, logger)
    if failures:
        raise _failure_to_raise([failure.error for failure in failures.values()])


def _notify_failed_updates(
    conn: sqlite3.Connection, config: Config, api: TelegramApi, now: datetime, today: str
) -> None:
    rows = conn.execute(
        "SELECT update_id, update_kind, failed_at FROM failed_updates "
        "WHERE notified_at IS NULL ORDER BY failed_at, update_id"
    ).fetchall()
    if not rows:
        return
    counts = {kind: 0 for kind in ("callback_query", "message", "other")}
    for row in rows:
        counts[row["update_kind"]] += 1
    labels = {
        "callback_query": "ボタン",
        "message": "メッセージ",
        "other": "その他",
    }
    first = datetime.strptime(rows[0]["failed_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    last = datetime.strptime(rows[-1]["failed_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    lines = [f"⚠️ 処理できなかった操作が {len(rows)} 件あります。"]
    lines.extend(f"{labels[kind]}: {count} 件" for kind, count in counts.items() if count)
    lines.extend(
        (
            f"最初: {first.astimezone(JST):%Y-%m-%d %H:%M} JST",
            f"最後: {last.astimezone(JST):%Y-%m-%d %H:%M} JST",
            "ボタンはもう一度押し、URL やリプライはもう一度送ってください。",
            "詳しくは runbook §19 を参照してください。",
        )
    )
    api.send_message(
        _require_chat_id(config),
        escape_and_truncate("\n".join(lines), FAILED_UPDATE_TEXT_MAX_CHARS),
    )
    conn.execute(
        "UPDATE failed_updates SET notified_at = ? "
        "WHERE notified_at IS NULL AND update_id IN (SELECT value FROM json_each(?))",
        (
            now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            json.dumps([row["update_id"] for row in rows]),
        ),
    )
    set_state(conn, STATE_FAILED_UPDATE_NOTIFIED, today)


def _digest_sent(conn: sqlite3.Connection, day: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM digests WHERE digest_date = ? AND delivery_status = 'sent'", (day,)
        ).fetchone()
        is not None
    )


def send_focus_x_proposal(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    logger: logging.Logger,
    now: datetime,
) -> None:
    """X の検索の枠を入れ替える案があれば 1 通送り、message_id を台帳に残す(GH#433 の 6 本目)。

    送れなかったときは投げる(内蔵タイマーの失敗として次の周期に試し直す。台帳の行は残るので、
    同じ案を送り直す)。記録の前に止まった分も次の周期に送り直す(無配信より二重送信)。
    """
    from app.focus_x import next_proposal, record_sent

    row = next_proposal(conn, config, now)
    if row is None:
        return
    slots = config.x_search.slots
    message_id = api.send_message(
        _require_chat_id(config),
        focus_x_text(row, slots, row["activated_at"]),
        reply_markup=focus_x_keyboard(row["id"], len(slots)),
    )
    record_sent(conn, row["id"], message_id, slots)
    logger.info(
        "X の検索の枠を入れ替える案を送った",
        extra={"stage": "poll", "extra": {"proposal_id": row["id"], "topic_id": row["topic_id"]}},
    )


def send_evening_survey(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    logger: logging.Logger,
    now: datetime,
    unrecorded: list[SentBacklogMessage] | None = None,
) -> None:
    """夜の未消化一覧、続けて 🔖追い掛けを送る(設計 04 §4)。

    夜アンケートの 2 問は 2026-11-22 で送るのをやめた(GH#440 の 3 本目。モジュールの docstring)。
    """
    if unrecorded is None:
        unrecorded = []
    chat_id = _require_chat_id(config)
    backlog = pending_dig_items(conn)
    # 明朝の予定(GH#349)。夜の時点のキューを朝の選定と同じ規則で並べる(読むだけ)
    plan = next_morning_plan(conn, config, (now + timedelta(days=1)).strftime("%Y-%m-%d"))
    failures: list[Exception] = []
    # 0件で予定も無い日は送らない(GH#88・GH#349)。長ければ行の単位で複数通に分ける(GH#349)。
    # 行のボタン(明朝の予定の skip = GH#349、今すぐ = GH#388)は、その行を載せた 1 通に付ける
    today = now.strftime("%Y-%m-%d")
    messages, old_cursor = _dig_backlog_message(conn, config, backlog, plan, today, now)
    for text, keyboard, old_item_ids in messages:
        try:
            message_id = api.send_message(chat_id, text, reply_markup=keyboard)
        except DeliveryError as e:
            # 一覧の失敗で追い掛けを止めない。送れた分は台帳に残っている。失敗は追い掛けの
            # 後に投げ直し、内蔵タイマーの失敗として残す(夜アンケートは送信前に記録済みなので
            # 一覧は送り直さない。モジュールの docstring)
            failures.append(e)
            break
        unrecorded.append(SentBacklogMessage(message_id, today, old_item_ids))
    if not failures and old_cursor is not None:
        # 古い記事の枠を送れたら、次の夜は続きから出す(送れなかった夜は同じ分をもう一度)
        unrecorded[-1] = unrecorded[-1]._replace(old_cursor=old_cursor)
        try:
            set_state(conn, STATE_BACKLOG_OLD_CURSOR, old_cursor)
        except sqlite3.Error as e:
            failures.append(e)
    try:
        record_unrecorded_backlog_messages(conn, unrecorded)
    except Exception as e:
        failures.append(e)
    try:
        followups = _followup_targets(conn, (now - timedelta(days=1)).strftime("%Y-%m-%d"))
        followup_ids = [row["item_id"] for row in followups]
        # ⭐ は ⚡ と 🇯🇵 とは別に読む(片方を読めない夜も、もう片方の表示を記録に合わせる)
        kept: set[int] = set()
        try:
            kept = kept_items(conn, followup_ids)
        except sqlite3.Error as e:
            logger.error(
                "追い掛けの保存版の印を読めない(付けていない表示で送る): %s (%s)",
                type(e).__name__,
                _raised_at(e),
                extra={"stage": "poll"},
            )
            failures.append(e)
        try:
            keyboards = _followup_keyboards(conn, config, followup_ids, today, kept)
        except sqlite3.Error as e:
            # ⚡ と 🇯🇵 を付けるか決められなくても、追い掛けはその 2 つ無しで送る(夜の送信は送る前に
            # 記録済みなので、止めるとその日は 1 通も届かない)。失敗は送った後に投げ直す。例外の
            # 本文は、読めなかった列の値(記事の本文)を含みうるので残さない
            logger.error(
                "追い掛けの今すぐと和訳のボタンを決められない(付けずに送る): %s (%s)",
                type(e).__name__,
                _raised_at(e),
                extra={"stage": "poll"},
            )
            failures.append(e)
            keyboards = {
                i: followup_keyboard(i, with_detail=True, kept=i in kept) for i in followup_ids
            }
        for row in followups:
            item_id = row["item_id"]
            message_id = api.send_message(
                chat_id,
                f"🔖 深掘りした?\n{_linked_title(row, TITLE_MAX_CHARS)}",
                reply_markup=keyboards[item_id],
            )
            # 追い掛けへのリプライを、その記事への感想にする(GH#844)
            log_extra = {"stage": "poll", "item_id": item_id}
            record_reply_target(conn, chat_id, message_id, item_id, logger, log_extra)
    except Exception as e:
        failures.append(e)
    else:
        logger.info(
            "夜アンケート送信",
            extra={
                "stage": "poll",
                "extra": {
                    "followups": len(followups),
                    "dig_backlog": len(backlog),
                    "dig_plan": len(plan),
                },
            },
        )
    if failures:
        raise _failure_to_raise(failures)


class SentBacklogMessage(NamedTuple):
    """送れた夜の一覧。old_cursor は全通送れた夜の古い記事の枠の続き。"""

    message_id: int
    sent_date: str
    old_item_ids: tuple[int, ...]
    old_cursor: str | None = None


def record_unrecorded_backlog_messages(
    conn: sqlite3.Connection, unrecorded: list[SentBacklogMessage]
) -> None:
    """送れた一覧の台帳と古い記事の枠の続きだけを再試行する。

    制約違反などの想定外の例外で記録できない一覧は手放す(その 1 通のボタンは受け付けない)。待っても
    記録できず、残すと後の夜の一覧まで送れなくなる(GH#731)。
    """
    while unrecorded:
        sent = unrecorded[0]
        try:
            # 過去の一覧も受け付ける。REPLACE は同じ message_id の再試行で重ねない。
            conn.execute(
                "INSERT OR REPLACE INTO dig_backlog_messages "
                "(message_id, sent_date, old_item_ids) VALUES (?, ?, ?)",
                (
                    sent.message_id,
                    sent.sent_date,
                    json.dumps(list(sent.old_item_ids)) if sent.old_item_ids else None,
                ),
            )
            conn.commit()
            if sent.old_cursor is not None:
                set_state(conn, STATE_BACKLOG_OLD_CURSOR, sent.old_cursor)
        except Exception as e:
            if not is_transient_db_error(e) and not is_permanent_db_error(e):
                unrecorded.pop(0)
            raise
        unrecorded.pop(0)


def read_confirm_items(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """読んだのまとめ確認の対象(GH#399): 未消化(pending_dig_items)のうち、感想がある
    item。並びは未消化一覧と同じ。

    感想は item_notes の行(Telegram のリプライと、外のアプリから記事に書いたもの)で、深掘りへの
    質問・依頼として台帳(dig_questions)に積んだものは除く(質問は読んだ印にしない。ユーザーの判断)。返事をしない設定・上限を超えた
    日のカードへのリプライは、質問として積まずに感想として残るので含む。
    """
    rows = pending_dig_items(conn)
    if not rows:
        return []
    placeholders = ", ".join("?" for _ in rows)
    noted = {
        row["item_id"]
        for row in conn.execute(
            "SELECT DISTINCT n.item_id FROM item_notes n "
            f"WHERE n.item_id IN ({placeholders}) AND NOT EXISTS ("
            "  SELECT 1 FROM dig_questions q "
            "  WHERE q.question_message_id = n.message_id OR q.item_note_id = n.id)",
            [row["item_id"] for row in rows],
        )
    }
    return [row for row in rows if row["item_id"] in noted]


def read_confirm_keyboard(item_ids: Sequence[int], read: Collection[int]) -> dict:
    """読んだのまとめ確認の 1 通のボタン(GH#399)。行ごとの ✅ {id} と、最後の行に全部。

    読んだにしてある item(read)の行は ✓ を付け、押すと取り消す(c:{id}:u)。押していない行は
    読んだにする(c:{id}:r)。全部(c:0:a)は、載せた item のうち読んでいないものを読んだにする。
    """
    buttons = [
        {
            "text": _mark(f"✅ {item_id}", item_id in read),
            "callback_data": f"c:{item_id}:{'u' if item_id in read else 'r'}",
        }
        for item_id in item_ids
    ]
    rows = [
        buttons[i : i + READ_CONFIRM_BUTTONS_PER_ROW]
        for i in range(0, len(buttons), READ_CONFIRM_BUTTONS_PER_ROW)
    ]
    all_read = bool(item_ids) and all(item_id in read for item_id in item_ids)
    rows.append([{"text": _mark(READ_CONFIRM_ALL_LABEL, all_read), "callback_data": "c:0:a"}])
    return {"inline_keyboard": rows}


def _read_confirm_message(rows: Sequence[Mapping]) -> tuple[str, list[int]]:
    """読んだのまとめ確認の本文と、載せた item の id(載せた順)。"""
    shown = list(rows[:READ_CONFIRM_MAX_ITEMS])
    lines = [
        f"📝 感想を書いた未消化({len(rows)}件)",
        "感想をリプライした記事です。読み終えたものは ✅ を押すと、夜の一覧から外れます",
        "",
        *(f"{row['item_id']}. {_linked_title(row, DIG_BACKLOG_TITLE_MAX_CHARS)}" for row in shown),
    ]
    if len(rows) > len(shown):
        lines.append(f"(他 {len(rows) - len(shown)} 件は来週の確認に回します)")
    return "\n".join(lines), [row["item_id"] for row in shown]


class SentReadConfirm(NamedTuple):
    """送れたまとめ確認の 1 通(台帳 read_confirm_messages の 1 行。GH#399)。"""

    message_id: int
    sent_date: str
    item_ids: list[int]


def send_read_confirm(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    logger: logging.Logger,
    day: str,
    unrecorded: list[SentReadConfirm],
) -> None:
    """読んだのまとめ確認を 1 通送り、載せた item を台帳に記録する(GH#399)。対象が無ければ送らない。

    台帳(read_confirm_messages)は、ボタンを受け付けるときの照合と盤面の作り直しに使う。
    送り直さない: その日の台帳の行があれば送らない(送って記録した後、送信済みの state だけを
    立てられなかったとき)。送れたのに記録できなかったとき(DB のロック競合)は、unrecorded に
    残して投げ直し、次の周期の record_unrecorded_read_confirms が記録だけを試し直す。
    """
    if conn.execute(
        "SELECT 1 FROM read_confirm_messages WHERE sent_date = ? LIMIT 1", (day,)
    ).fetchone() is not None or any(sent.sent_date == day for sent in unrecorded):
        logger.info("読んだのまとめ確認は送り済み(送り直さない)", extra={"stage": "poll"})
        return
    rows = read_confirm_items(conn)
    if not rows:
        logger.info("読んだのまとめ確認の対象なし(送らない)", extra={"stage": "poll"})
        return
    text, item_ids = _read_confirm_message(rows)
    message_id = api.send_message(
        _require_chat_id(config), text, reply_markup=read_confirm_keyboard(item_ids, ())
    )
    unrecorded.append(SentReadConfirm(message_id, day, item_ids))
    logger.info(
        "読んだのまとめ確認を送った",
        extra={"stage": "poll", "extra": {"items": len(item_ids), "candidates": len(rows)}},
    )
    record_unrecorded_read_confirms(conn, unrecorded)


def weekly_question_text(row: Mapping, total: int, *, first: bool) -> str:
    """週の仮説の問いの 1 通の本文(GH#440)。問いと根拠は外部の本文に由来するので escape する。"""
    lines = [WEEKLY_INTRO, ""] if first else []
    lines.append(f"🔎 今週の仮説 {row['position']}/{total}")
    question = " ".join(str(row["question"]).split())
    lines.append(escape_and_truncate(question, WEEKLY_QUESTION_MAX_CHARS))
    evidence = evidence_line(row["evidence_json"])
    if evidence:
        lines.append(escape_text(evidence))
    effect = answer_effect(row)
    if effect:
        lines.append(effect)
    return "\n".join(lines)


def send_weekly_questions(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    logger: logging.Logger,
    day: str,
) -> bool:
    """その日(JST の日曜)の仮説の問いを、まだ送っていないものから 1 つずつ送る(GH#440)。

    送れたらすぐに message_id を台帳に残す(ボタンの照合とリプライの帰属に使う)。途中で送れなかった
    ときは投げる(内蔵タイマーの失敗として次の周期に試し直し、送れた分は送り直さない)。記録の前に
    止まった分は次の周期に送り直す(無配信より二重送信)。問いが無ければ False(送らない)。
    """
    rows = conn.execute(
        "SELECT * FROM weekly_questions WHERE week_date = ? ORDER BY position", (day,)
    ).fetchall()
    if not rows:
        return False
    chat_id = _require_chat_id(config)
    sent = 0
    first = all(row["message_id"] is None for row in rows)
    for row in rows:
        if row["message_id"] is not None or row["question"] == ERASED:
            continue
        message_id = api.send_message(
            chat_id,
            weekly_question_text(row, len(rows), first=first and not sent),
            reply_markup=weekly_keyboard(row["id"]),
        )
        conn.execute(
            "UPDATE weekly_questions SET message_id = ?, "
            "sent_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = ? AND message_id IS NULL",
            (message_id, row["id"]),
        )
        conn.commit()
        sent += 1
    logger.info(
        "週の仮説の問いを送った",
        extra={"stage": "poll", "extra": {"sent": sent, "questions": len(rows)}},
    )
    return True


def record_unrecorded_read_confirms(
    conn: sqlite3.Connection, unrecorded: list[SentReadConfirm]
) -> None:
    """送れたのに台帳へ記録していないまとめ確認を記録する(GH#399)。記録できた分は unrecorded から
    除く。

    DB の失敗は投げる(内蔵タイマーの失敗として、次の周期に試し直す)。記録できない 1 通があっても、
    後の週の分は記録する(GH#731)。poller が止まると unrecorded は失われ、その 1 通のボタンは
    受け付けなくなる(稀。無配信より二重送信の方針の範囲で、次の起動がその日の分を送り直す)。
    """
    failures: list[Exception] = []
    for sent in list(unrecorded):
        try:
            conn.execute(
                "INSERT OR REPLACE INTO read_confirm_messages (message_id, sent_date, item_ids) "
                "VALUES (?, ?, ?)",
                (sent.message_id, sent.sent_date, json.dumps(sent.item_ids)),
            )
            conn.commit()
        except Exception as e:
            failures.append(e)
        else:
            unrecorded.remove(sent)
    if failures:
        raise _failure_to_raise(failures)


def _linked_title(row: Mapping, budget: int) -> str:
    """タイトルを深掘り動線(canonical_url へのリンク)にする(GH#88)。"""
    title = escape_and_truncate(
        (row["title_ja"] or row["title"] or "(タイトルなし)").strip(), budget
    )
    return link_html(row["canonical_url"], title)


class BacklogMessage(NamedTuple):
    """夜の一覧の 1 通。old_item_ids はその 1 通の古い記事の枠に載せた item(GH#449)。"""

    text: str
    keyboard: dict | None
    old_item_ids: tuple[int, ...] = ()


def old_cursor_value(row: Mapping) -> str:
    return f"{row['marked_at']}\t{row['item_id']}"


def old_rows_count(old_total: int, max_rows: int) -> int:
    """古い記事の枠に出す数(GH#449)。

    対象 DIG_BACKLOG_OLD_PER 件につき 1 件(切り上げ)で、max_rows まで。対象が無ければ 0。
    """
    return min(max_rows, -(-old_total // DIG_BACKLOG_OLD_PER)) if old_total > 0 else 0


_CURSOR_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def _parse_old_cursor(cursor: str | None) -> tuple[str, int] | None:
    """前の夜の最後の 1 件(`<marked_at>\t<item_id>`)。読めなければ None(古い側の先頭から選ぶ)。"""
    if not cursor:
        return None
    marked_at, sep, item_id = cursor.partition("\t")
    # 時刻は台帳の 🔖 の時刻の形(UTC の 'YYYY-MM-DDTHH:MM:SSZ')だけを受け、実在する日時かも確かめる
    if (
        not sep
        or not _CURSOR_TIME.fullmatch(marked_at)
        or not re.fullmatch(r"[0-9]{1,18}", item_id)
    ):
        return None
    try:
        datetime.strptime(marked_at, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return marked_at, int(item_id)


def pick_old_rows(pool: Sequence[Mapping], cursor: str | None, limit: int) -> list[Mapping]:
    """古い記事の枠に出す行(GH#449)。pool は新しい側の行に入らない未読(新しい 🔖 順)。

    古い順に並べ、前の夜に出した最後の 1 件(cursor)より後ろから limit 件を選ぶ。足りなければ古い側の
    先頭に戻って埋める(一巡)。cursor の記事が一覧から消えていても、🔖 の時刻と id の順で次が決まる。
    """
    oldest_first = sorted(pool, key=lambda r: (r["marked_at"], r["item_id"]))
    after = oldest_first
    key = _parse_old_cursor(cursor)  # 壊れた値は読まずに先頭から(一覧を止めない)
    if key is not None:
        after = [r for r in oldest_first if (r["marked_at"], r["item_id"]) > key]
    picked = list(after[:limit])
    picked_ids = {r["item_id"] for r in picked}
    for row in oldest_first:
        if len(picked) >= limit:
            break
        if row["item_id"] not in picked_ids:
            picked.append(row)
            picked_ids.add(row["item_id"])
    return picked


def _dig_backlog_message(
    conn: sqlite3.Connection,
    config: Config,
    backlog: list[sqlite3.Row],
    plan: Sequence[DigCandidate],
    today: str,
    now: datetime | None = None,
) -> tuple[list[BacklogMessage], str | None]:
    """未消化一覧の本文とボタン(1 通以上)。空 = 送らない(🔖 の一覧が 0 件で、明朝の予定も無い日)。

    today は一覧を送る日(JST)。今日もう掘った item には今すぐのボタンを付けない(同じ日に 2 回は
    掘らない。押しても受け付けないため。GH#388)。深掘りカードを送ったことがある item の行には
    ✅ 読んだを付ける(GH#409)。読んだ・不要のボタンは今の記録で ✓ を付けて送る(🔖 の一覧の行は
    読んだ・不要なら載らないが、予定の行は、不要や読んだの後に調べ直しでキューへ戻った item でも
    載るため。✓ が無いと、不要を取り消すつもりで押して予定から外してしまう)。

    `[dig].daily_cap = 0`(深掘りの段が止まっている)なら印も予定も出さず、今までの一覧のまま
    にする(GH#349。設計 06 §2)。予定の行は先頭に置いて上限(DIG_BACKLOG_MAX_ITEMS)に数えず、
    🔖 の一覧に無い予定(カードからの調べ直しの依頼など)も行として足す。予定の行の番号も
    キューにあるので、一覧へのリプライで指定できる(poller の valid_ids は queue_item_ids を含む)。
    """
    if config.dig.daily_cap <= 0:
        return (_dig_backlog_text(backlog) if backlog else []), None
    if not has_dig_backlog_message(backlog, plan):
        return [], None
    by_id = {row["item_id"]: row for row in backlog}
    planned_ids = {candidate.item_id for candidate in plan}
    plan_rows: list[Mapping] = [
        by_id.get(candidate.item_id)
        or {
            "item_id": candidate.item_id,
            "title": candidate.title,
            "title_ja": candidate.title_ja,
            "canonical_url": candidate.canonical_url,
        }
        for candidate in plan
    ]
    rest = [row for row in backlog if row["item_id"] not in planned_ids]
    # 古い記事の枠(GH#449): 新しい側の行に入らず、🔖 から backlog_old_min_days を過ぎた未読から、
    # 前の夜の続きを古い順に選ぶ。数は溜まり具合で決める(old_rows_count)
    cutoff = (now or datetime.now(UTC)) - timedelta(days=config.dig.backlog_old_min_days)
    cutoff_stamp = cutoff.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_pool = [
        row for row in rest[DIG_BACKLOG_MAX_ITEMS:] if (row["marked_at"] or "")[:20] < cutoff_stamp
    ]
    old_rows = pick_old_rows(
        old_pool,
        get_state(conn, STATE_BACKLOG_OLD_CURSOR),
        old_rows_count(len(old_pool), config.dig.backlog_old_max_rows),
    )
    shown_ids = [row["item_id"] for row in rest[:DIG_BACKLOG_MAX_ITEMS]]
    old_ids = [row["item_id"] for row in old_rows]
    all_ids = [*planned_ids, *shown_ids, *old_ids]
    messages = _dig_backlog_text(
        rest,
        plan_rows=plan_rows,
        old_rows=old_rows,
        old_total=len(old_pool),
        old_min_days=config.dig.backlog_old_min_days,
        states=dig_states(conn, config, [*shown_ids, *old_ids], planned_ids),
        digest_fill=config.dig.daily_cap - len(plan),
        with_buttons=True,
        dug_today={item_id for item_id in all_ids if dug_on(conn, item_id, today)},
        carded=items_with_cards(conn, all_ids),
        read_marked=read_items(conn, all_ids),
        dismissed=dismissed_items(conn, all_ids),
        refetchable=refetchable_items(conn, [*shown_ids, *old_ids]),
    )
    return messages, (old_cursor_value(old_rows[-1]) if old_rows else None)


def _dig_backlog_text(
    rows: Sequence[Mapping],
    *,
    plan_rows: Sequence[Mapping] = (),
    states: Mapping[int, DigState | None] | None = None,
    digest_fill: int = 0,
    with_buttons: bool = False,
    dug_today: Collection[int] = (),
    carded: Collection[int] = (),
    read_marked: Collection[int] = (),
    dismissed: Collection[int] = (),
    refetchable: Collection[int] = (),
    old_rows: Sequence[Mapping] = (),
    old_total: int = 0,
    old_min_days: int = 0,
) -> list[BacklogMessage]:
    """未消化 🔖 一覧(見出しは「まだ読んでいない記事」。GH#409)。新しい 🔖 順・上限超過分は
    件数だけ示す(GH#88)。

    番号は item id(GH#104)。表示位置の連番だと日ごとに変わり、リプライ指定
    「3664 を◯◯の観点で」が翌日以降の一覧や記憶と食い違うため、安定な id を使う。
    GH#349: states があれば番号の後に深掘りの状態の印を添える。plan_rows(明朝の予定)は
    先頭に 🗓 明朝 で置き、上限に数えない。rows は予定を除いた残りの行。digest_fill は
    予定が翌日の上限に足りない件数(明朝の digest の上位から埋める分)。既定の引数では
    今までの一覧のまま(`[dig].daily_cap = 0`)。
    予定の行には上限が無い(`[dig].daily_cap` に上限が無い)ので、可視の長さが 1 通の上限
    (DIG_BACKLOG_TEXT_MAX_CHARS)を超えるときは行の単位で複数通に分ける。見出しは 1 通目、
    注記は最後の 1 通に置き、2 通目以降には続きの見出しを付ける(GH#349)。リプライでの指定の
    案内は出さない(GH#710。リプライでの指定は今までどおり受け付ける)。
    with_buttons なら行のボタンを、その行を載せた 1 通に付ける(他の 1 通の行のボタンは付けない。
    1 通のボタンは DIG_BACKLOG_MAX_BUTTONS 個まで)。ボタンを付けるのは予定の行と、残りの行の
    上から DIG_BACKLOG_BUTTON_ROWS 件だけ(GH#411)。それより下の行は本文だけで、ボタンの無い行が
    あるときは注記で、ボタンを付けた行の数を知らせる。予定の行は ⚡ 今すぐ(⏭️ 外すは GH#710 で
    外した)、残りの行は状態が DIG_NOW_STATES のときだけ ⚡ 今すぐ(GH#388)。dug_today(今日
    もう掘った)の行には今すぐを付けない。carded(深掘りカードを送ったことがある)の行には
    ✅ 読んだを、ボタンを付けるどの行にも 👎 不要を付ける(GH#409)。read_marked・dismissed
    (読んだ・不要にしてある)の行のボタンには ✓ を付ける(押すと取り消す)。ボタンの無い 1 通は
    ボタンなし。
    ⚡ 今すぐは、上の行より下でも、今すぐ掘れる行に付ける(GH#446。✅ と 👎 は上の行だけ)。今すぐ
    掘れる = 状態が DIG_NOW_STATES、または本文が消えていても(no_body)リンク先から取り直せる
    (refetchable。`intel dig-now` が取り直す)行で、今日もう掘っていないもの。
    old_rows があれば、新しい側の行の後に「🗂 古い記事」の枠を置く(GH#449。old_total は新しい側の
    行に入らない未読の数)。枠の行には ⚡ 今すぐ(掘れる行)・✅ 読んだ・👎 不要を付け、枠の最後の行を
    載せた 1 通に「👎 古い記事 N 件をまとめて不要」(DIG_BACKLOG_OLD_BULK)を足す。
    """
    planned, shown, old = _backlog_entries(
        rows, plan_rows, old_rows, states or {}, with_buttons, dug_today, carded, refetchable
    )
    lines = _format_backlog_lines(
        planned, shown, old, len(rows), digest_fill, with_buttons, old_total, old_min_days
    )
    return _pack_backlog_lines(lines, read_marked, dismissed)


class BacklogEntry(NamedTuple):
    """表示する記事と、その行に付ける操作。"""

    row: Mapping
    state: DigState | None
    buttons: BacklogButtons | None


class BacklogLine(NamedTuple):
    """整形済みの 1 行。古い記事の ID と一括操作は分割後の通に引き継ぐ。"""

    text: str
    buttons: BacklogButtons | None = None
    old_item_id: int | None = None
    bulk: bool = False


def _backlog_entries(
    rows: Sequence[Mapping],
    plan_rows: Sequence[Mapping],
    old_rows: Sequence[Mapping],
    states: Mapping[int, DigState | None],
    with_buttons: bool,
    dug_today: Collection[int],
    carded: Collection[int],
    refetchable: Collection[int],
) -> tuple[list[BacklogEntry], list[BacklogEntry], list[BacklogEntry]]:
    def now_ok(item_id: int) -> bool:
        return item_id not in dug_today and _can_dig_now(
            states.get(item_id), item_id in refetchable
        )

    planned = [
        BacklogEntry(
            row,
            "planned",
            BacklogButtons(
                row["item_id"],
                now=row["item_id"] not in dug_today,
                skip=False,
                read=row["item_id"] in carded,
                dismiss=True,
            )
            if with_buttons
            else None,
        )
        for row in plan_rows
    ]
    shown = []
    for position, row in enumerate(rows[:DIG_BACKLOG_MAX_ITEMS]):
        item_id = row["item_id"]
        buttons = None
        if with_buttons:
            if position < DIG_BACKLOG_BUTTON_ROWS:
                buttons = BacklogButtons(
                    item_id,
                    now=now_ok(item_id),
                    skip=False,
                    read=item_id in carded,
                    dismiss=True,
                )
            elif now_ok(item_id):
                buttons = BacklogButtons(item_id, now=True, skip=False)
        shown.append(BacklogEntry(row, states.get(item_id), buttons))
    old = []
    for row in old_rows:
        item_id = row["item_id"]
        buttons = (
            BacklogButtons(
                item_id,
                now=now_ok(item_id),
                skip=False,
                read=item_id in carded,
                dismiss=True,
            )
            if with_buttons
            else None
        )
        old.append(BacklogEntry(row, states.get(item_id), buttons))
    return planned, shown, old


def _format_backlog_lines(
    planned: Sequence[BacklogEntry],
    shown: Sequence[BacklogEntry],
    old: Sequence[BacklogEntry],
    total_rows: int,
    digest_fill: int,
    with_buttons: bool,
    old_total: int,
    old_min_days: int,
) -> list[BacklogLine]:
    lines = [BacklogLine(f"{DIG_BACKLOG_TITLE}({len(planned) + total_rows}件)")]
    for entry in planned:
        row = entry.row
        lines.append(
            BacklogLine(
                f"{row['item_id']}. {DIG_STATE_MARKS['planned']} "
                f"{_linked_title(row, DIG_BACKLOG_TITLE_MAX_CHARS)}",
                entry.buttons,
            )
        )
    for entry in shown:
        row = entry.row
        label = DIG_STATE_MARKS.get(entry.state) if entry.state is not None else None
        mark = f"{label} " if label is not None else ""
        lines.append(
            BacklogLine(
                f"{row['item_id']}. {mark}{_linked_title(row, DIG_BACKLOG_TITLE_MAX_CHARS)}",
                entry.buttons,
            )
        )
    if total_rows > DIG_BACKLOG_MAX_ITEMS:
        lines.append(BacklogLine(f"(他 {total_rows - DIG_BACKLOG_MAX_ITEMS} 件)"))
    if old:
        lines.append(
            BacklogLine(
                f"\n🗂 古い記事(🔖 から {old_min_days} 日を過ぎた {old_total} 件のうち、古い順に "
                f"{len(old)} 件。毎晩入れ替わります)"
            )
        )
        for position, entry in enumerate(old):
            row = entry.row
            label = DIG_STATE_MARKS.get(entry.state) if entry.state is not None else None
            mark = f"{label} " if label is not None else ""
            lines.append(
                BacklogLine(
                    f"{row['item_id']}. {mark}{_linked_title(row, DIG_BACKLOG_TITLE_MAX_CHARS)}"
                    f"(🔖 {_jst_month_day(row['marked_at'])})",
                    entry.buttons,
                    row["item_id"] if with_buttons else None,
                    with_buttons and position == len(old) - 1,
                )
            )
    # 夜の予定は確約ではない(GH#349。設計 06 §2)。② は新しい順なので、朝の x_signals 段が
    # 取り込む新しい 🔖 が押し出しうる。③ は朝の digest で決まるので件数だけ示す
    notes = []
    if planned:
        notes.append("🗓 明朝 = キューからの予定。朝に新しい 🔖 が入ると入れ替わることがあります")
    if digest_fill > 0:
        notes.append(f"残り {digest_fill} 件は明朝のダイジェストの上位から選びます")
    if with_buttons and len(shown) > DIG_BACKLOG_BUTTON_ROWS:
        rows_at = f"上の {len(planned) + DIG_BACKLOG_BUTTON_ROWS} 行"
        if old:
            rows_at += "と古い記事の行"
        notes.append(f"✅・👎 のボタンは{rows_at}にだけ付けます(⚡ は今すぐ掘れる行に付けます)")
    if with_buttons and any(
        entry.state == "no_body" and entry.buttons is not None and entry.buttons.now
        for entry in shown
    ):
        notes.append("⚠️ 本文なしの行でも ⚡ があれば、リンク先から本文を取り直して掘ります")
    if with_buttons:
        notes.append(DIG_BACKLOG_READ_NOTE)
    # リプライでの指定(「{id} を◯◯の観点で」「{id} はパス」)の案内は出さない(GH#710。ほとんど
    # 使われず、その場で頼むときは ⚡ 今すぐが使われていた)。リプライの受け付けは残す
    if notes:
        lines.append(BacklogLine("\n".join(["", *notes])))
    return lines


def _pack_backlog_lines(
    lines: Sequence[BacklogLine],
    read_marked: Collection[int],
    dismissed: Collection[int],
) -> list[BacklogMessage]:
    counted = {
        index: (line.buttons.count if line.buttons else 0) + int(line.bulk)
        for index, line in enumerate(lines)
        if line.buttons is not None or line.bulk
    }
    groups = pack_line_groups(
        [line.text for line in lines],
        DIG_BACKLOG_TEXT_MAX_CHARS - visible_length(DIG_BACKLOG_CONTINUED) - 1,
        measure=visible_length,
        counted=counted,
        max_counted=DIG_BACKLOG_MAX_BUTTONS,
    )
    messages: list[BacklogMessage] = []
    for position, group in enumerate(groups):
        text = "\n".join(lines[index].text for index in group)
        if position > 0:
            text = DIG_BACKLOG_CONTINUED + "\n" + text.removeprefix("\n")
        buttons = [lines[index].buttons for index in group if lines[index].buttons is not None]
        keyboard = (
            backlog_keyboard(buttons, read=read_marked, dismissed=dismissed) if buttons else None
        )
        old_ids = tuple(
            lines[index].old_item_id for index in group if lines[index].old_item_id is not None
        )
        bulk = any(lines[index].bulk for index in group)
        if keyboard is not None and bulk and old_ids:
            keyboard["inline_keyboard"].append(
                [
                    old_bulk_button(
                        len(old_ids), done=all(i in dismissed or i in read_marked for i in old_ids)
                    )
                ]
            )
        messages.append(BacklogMessage(text, keyboard, old_ids if bulk else ()))
    return messages


def old_bulk_button(count: int, *, done: bool = False) -> dict:
    """古い記事の枠の「まとめて不要」(GH#449)。枠の記事がすべて不要か読んだなら ✓ を付ける。"""
    return {
        "text": _mark(f"👎 古い記事 {count} 件をまとめて不要", done),
        "callback_data": DIG_BACKLOG_OLD_BULK,
    }


def _jst_month_day(stamp: str) -> str:
    """UTC の 'YYYY-MM-DDTHH:MM:SS…' を JST の 'M/D' にする(古い記事の 🔖 の日付。GH#449)。"""
    try:
        moment = datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return "?"
    day = moment.astimezone(JST)
    return f"{day.month}/{day.day}"


def notify_run_failure(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    failures: list[str],
    run_id: str,
    logger: logging.Logger,
    *,
    digest_held: bool = False,
    digest_held_date: str | None = None,
    deliver_date: str | None = None,
) -> bool:
    """朝バッチ失敗通知(設計 05 §4)。その日初めて失敗した段を知らせる。

    この呼び出しで送れたときだけ True(同じ段の再失敗・送信の失敗は False)。材料不足の
    リプライ指定は、送れたときだけ外す(GH#337)。

    digest_held: 分析の障害で digest を確定しなかった(GH#191)。
    digest_held_date: 保留した digest の日付。省略時は今日として案内する。
    同じ日の再走ができるか、この日付で判断する。
    deliver_date: deliver 段が送ろうとした digest の日付。その配信が失敗したら、日をまたいだ
    ときに日付を指定して送り直せることを添える。翌日の再走は当日分しか送らないため(GH#247)。
    """
    today = today_jst()
    if digest_held and digest_held_date is None:
        digest_held_date = today
    notified = get_state(conn, STATE_RUN_FAILURE_NOTIFIED_STAGES)
    if notified is None and get_state(conn, STATE_RUN_FAILURE_NOTIFIED) == today:
        # 旧キーだけでは通知済みの段が分からない。配備日は従来の抑止を保つ。
        return False
    saved = json.loads(notified) if notified is not None else None
    notified_stages = (
        set(saved["stages"]) if saved is not None and saved["date"] == today else set()
    )
    new_stages = set(failures) - notified_stages
    if not new_stages:
        return False
    stages_text = ", ".join(failures)
    if notified_stages:
        new_in_run = [stage for stage in failures if stage in new_stages]
        stages_text += f" (新しく失敗: {', '.join(new_in_run)})"
    if digest_held and digest_held_date != today:
        guide = (
            f"{digest_held_date} のダイジェストは保留したままで、"
            "日をまたいだので再走では作れません。"
            "今日の分は今日の `intel run` で届きます"
        )
    elif digest_held:
        guide = (
            "分析の障害で今日のダイジェストを作れませんでした。"
            "復旧したら今日のうちに `intel run` で再走すれば届きます"
        )
    else:
        guide = "`intel run` で再走してください"
    if deliver_date is not None and "deliver" in failures:
        guide += f"。日をまたいだら `intel deliver --date {deliver_date}` で送れます"
    try:
        api.send_message(
            _require_chat_id(config),
            f"⚠️ 朝バッチ失敗(段: {stages_text} / run_id={run_id})。{guide}",
        )
        # 送信成功後に記録(失敗した日は次の再走で再通知できる)
        set_state(
            conn,
            STATE_RUN_FAILURE_NOTIFIED_STAGES,
            json.dumps({"date": today, "stages": sorted(notified_stages | new_stages)}),
        )
    except Exception as e:
        # 通知の失敗で run の終了コードを汚さない(フォールバック経路は作らない)
        logger.error(f"失敗通知の送信に失敗: {type(e).__name__}: {e}", extra={"stage": "run"})
        return False
    return True


def _followup_targets(conn: sqlite3.Connection, dig_date: str) -> list[sqlite3.Row]:
    """最新 reaction が 🔖 で、その 🔖 を dig_date(JST)に押し、followup_dig 未記録の
    アイテム(設計 04 §4)。

    押した日は reaction の created_at(UTC)を JST に直した日付で見る。signal_date は
    KPI の帰属(配信日)なので、過去の digest に後から付けた 🔖 を取りこぼす(GH#226)。
    最新 reaction は item ごとに決める(追い掛け回答の記帳 poller._record_followup と同じ)。
    取り下げた記事は送らない(設計 07 §7)。
    """
    start, end = jst_day_bounds_utc(dig_date)
    return conn.execute(
        f"""
        SELECT items.id AS item_id, items.title, items.canonical_url,
               (SELECT a.title_ja FROM analyses AS a WHERE a.item_id = items.id
                ORDER BY a.analyzed_at DESC, a.id DESC LIMIT 1) AS title_ja
        FROM signals AS s
        JOIN items ON items.id = s.item_id
        WHERE s.kind = 'reaction' AND s.value = 'dig'
          AND s.created_at >= ? AND s.created_at < ?
          AND s.id = (
            SELECT id FROM signals AS s2
            WHERE s2.kind = 'reaction' AND s2.item_id = s.item_id
            ORDER BY s2.created_at DESC, s2.id DESC LIMIT 1
          )
          AND NOT EXISTS (
            SELECT 1 FROM signals AS f
            WHERE f.kind = 'followup_dig' AND f.item_id = s.item_id
          )
          AND NOT {withdrawn_item("s.item_id")}
        ORDER BY items.id
        """,
        (start, end),
    ).fetchall()


def _followup_keyboards(
    conn: sqlite3.Connection,
    config: Config,
    item_ids: Sequence[int],
    today: str,
    kept: Collection[int],
) -> dict[int, dict]:
    """追い掛けの 1 通ごとのボタン(item id → 盤面。GH#720)。today は送る日(JST)。

    ⚡ 今すぐは夜の一覧の行と同じ条件(_can_dig_now)で、深掘りの段が動いているときだけ付ける。
    今すぐの依頼を受け付けてある記事には、✓ を付けて送る。🇯🇵 和訳は digest の記事と同じ条件。
    📖 詳しくはどの記事にも付ける(🔖 は digest に載せた記事にだけ付き、どれにも分析がある)。
    ⭐ 保存版(GH#757)もどの記事にも付け、保存版にしてある記事(kept)には ✓ を付けて送る。
    """
    now_ids: set[int] = set()
    if config.dig.daily_cap > 0:
        states = dig_states(conn, config, item_ids, set())
        refetchable = refetchable_items(conn, item_ids)
        now_ids = {
            item_id
            for item_id in item_ids
            if not dug_on(conn, item_id, today)
            and _can_dig_now(states.get(item_id), item_id in refetchable)
        }
    now_marked = dig_now_marked(conn, now_ids)
    translation_ids = translatable_items(conn, config, item_ids)
    return {
        item_id: followup_keyboard(
            item_id,
            with_now=item_id in now_ids,
            now_marked=item_id in now_marked,
            with_translation=item_id in translation_ids,
            with_detail=True,
            kept=item_id in kept,
        )
        for item_id in item_ids
    }


def _can_dig_now(state: DigState | None, refetchable: bool) -> bool:
    """その状態の記事を今すぐ掘れるか(今日もう掘ったかは、呼び出し側が別に見る)。

    本文が消えていても(no_body)、リンク先から取り直せるなら掘れる(GH#446)。
    """
    return state in DIG_NOW_STATES or (state == "no_body" and refetchable)


def has_dig_backlog_message(backlog: Sequence[sqlite3.Row], plan: Sequence[DigCandidate]) -> bool:
    """未読 🔖 または明朝の予定があれば、夜の一覧を送る。"""
    return bool(backlog or plan)


_PENDING_DIG_ITEMS_MARKED_SQL = """
    WITH marked AS (
          SELECT s.item_id, s.created_at AS marked_at
          FROM signals AS s
          WHERE s.kind = 'reaction' AND s.value = 'dig'
            AND s.id = (
              SELECT id FROM signals AS s2
              WHERE s2.kind = 'reaction' AND s2.item_id = s.item_id
              ORDER BY s2.created_at DESC, s2.id DESC LIMIT 1
            )
          UNION ALL
          SELECT xs.item_id, MAX(xs.observed_at) AS marked_at
          FROM x_signals AS xs
          WHERE xs.kind = 'bookmark' AND xs.item_id IS NOT NULL
          GROUP BY xs.item_id
    )
"""

_PENDING_DIG_ITEMS_FROM_SQL = f"""
        FROM marked
        JOIN items ON items.id = marked.item_id
        WHERE (
            SELECT f.value FROM signals AS f
            WHERE f.kind = 'followup_dig' AND f.item_id = marked.item_id
            ORDER BY f.created_at DESC, f.id DESC LIMIT 1
          ) IS NOT 'yes'
          AND NOT EXISTS (SELECT 1 FROM dig_dismissals AS d WHERE d.item_id = marked.item_id)
          AND NOT {withdrawn_item("marked.item_id")}
"""


def pending_dig_items(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """未消化 🔖 の累計: Telegram の 🔖 反応と X ブックマーク(GH#99)を合流した
    深掘り候補一覧(GH#88)。

    - Telegram 側: 最新 reaction が 🔖 のまま(「いいえ」回答済みは残す = まだ深掘って
      いない)
    - X 側: bookmark 紐付けのある保存アイテム。Telegram の訂正(👎等)があっても
      X 上のブックマークが実在する限り候補に残す
    - どちらも深掘り実施(最新の followup_dig が yes)の記録で消える。「はい」から
      「いいえ」への訂正で一覧に戻る(GH#195)。両方に該当する item は 1 行(マーク時刻は
      新しい方)。新しいマークが上(直近の関心を先頭に)
    - 深掘りカードの 👎 不要(台帳 dig_dismissals。GH#403)の item も消える。取り消すと戻る
    - 取り下げた記事は載せない(設計 07 §7)
    """
    return conn.execute(
        f"""
        {_PENDING_DIG_ITEMS_MARKED_SQL}
        SELECT items.id AS item_id, items.title, items.canonical_url,
               (SELECT a.title_ja FROM analyses AS a WHERE a.item_id = items.id
                ORDER BY a.analyzed_at DESC, a.id DESC LIMIT 1) AS title_ja,
               MAX(marked.marked_at) AS marked_at
        {_PENDING_DIG_ITEMS_FROM_SQL}
        GROUP BY items.id
        ORDER BY marked_at DESC, items.id DESC
        """
    ).fetchall()


def on_backlog(conn: sqlite3.Connection, item_id: int) -> bool:
    """item が未消化 🔖 の一覧(pending_dig_items)に載るか。読むだけ。

    夜の一覧の行の読んだ・不要のボタン(GH#409)の answer で、押した後に一覧から外れる・戻るかを
    言い分けるのに使う(予定の行だけで載った item は、🔖 もブックマークも無いので戻らない)。
    一覧と同じ候補条件で、指定した item が載るかだけを調べる。
    """
    return (
        conn.execute(
            f"""
        {_PENDING_DIG_ITEMS_MARKED_SQL}
        SELECT 1
        {_PENDING_DIG_ITEMS_FROM_SQL}
          AND items.id = ?
        LIMIT 1
        """,
            (item_id,),
        ).fetchone()
        is not None
    )


def _watchdog_problems(
    conn: sqlite3.Connection, config: Config, now: datetime, checked_date: str | None
) -> list[str]:
    """watchdog が知らせる問題(平文)。空 = 問題なし。now は JST aware。"""
    today = now.strftime("%Y-%m-%d")
    problems = []
    if checked_date is not None:
        today_date = date.fromisoformat(today)
        days_since_checked = (today_date - date.fromisoformat(checked_date)).days
        older_count = max(0, days_since_checked - 8)
        if older_count:
            problems.append(
                f"7 日より前の未確認の日が {older_count} 日あります。runbook §16 で確かめてください"
            )
        for days_ago in range(min(7, days_since_checked - 1), 0, -1):
            missed_date = (today_date - timedelta(days=days_ago)).isoformat()
            missed = conn.execute(
                "SELECT delivery_status FROM digests WHERE digest_date = ?", (missed_date,)
            ).fetchone()
            if missed is None:
                problems.append(f"{missed_date} のダイジェストは作られていません")
            elif missed["delivery_status"] != "sent":
                problems.append(
                    f"{missed_date} のダイジェストが未配信です "
                    f"(`intel deliver --date {missed_date}`)"
                )
    row = conn.execute(
        "SELECT delivery_status FROM digests WHERE digest_date = ?", (today,)
    ).fetchone()
    if row is None:
        problems.append("今朝のダイジェストが未生成です。`intel run` で再走できます")
    elif row["delivery_status"] != "sent":
        # 翌日の配信は当日分しか送らないので、日をまたいだときの送り直し方も添える(GH#247)
        problems.append(
            "今朝のダイジェストが未配信です。`intel run` で再走できます"
            f"(日をまたいだら `intel deliver --date {today}`)"
        )
    # バックアップは朝バッチの最後の段。配信の後で止まると、ダイジェストは届くので、ここで
    # 知らせないと気づけない(GH#751)。ソースの行は多くなりうるので、切り詰めで落ちない前に置く
    backup_since = stale_backup_since(conn, now)
    if backup_since is not None:
        problems.append(
            f"バックアップが止まっています。最後に成功したのは {backup_since} です。"
            "調べ方は runbook §7「バックアップが止まったと知らされたとき」"
        )
    # X ソースの連続失敗(設計 02 §2)。collect はソースの失敗を run の失敗にしないので、
    # ここで拾わないと誰も気づかない(GH#124)。X を止めている間は回数が進まないので見ない
    if config.x.enabled:
        problems.extend(
            f"X ソース{alert}。直すか sources.enabled=0 で止めるまで毎朝通知します"
            for alert in source_failure_alerts(conn, "x", X_FAILURE_ALERT)
        )
    types = ["rss", "x"] if config.x.enabled else ["rss"]
    problems.extend(
        f"{alert}。直すか sources.enabled=0 で止めるまで毎朝通知します。調べ方は runbook §12"
        for alert in source_health.zero_yield_alerts(conn, types, today)
    )
    return problems


def _require_chat_id(config: Config) -> int:
    if config.telegram.owner_chat_id is None:
        raise ValueError("config.toml の [telegram].owner_chat_id が未設定(設計 04 §6)")
    return config.telegram.owner_chat_id


def _is_due(now: datetime, hhmm: str) -> bool:
    hour, minute = hhmm.split(":")
    return now.timetz().replace(tzinfo=None) >= time(int(hour), int(minute))


def survey_deadline(target_date_compact: str) -> datetime:
    """遅延回答の締切: 質問対象日の翌日 12:00 JST(設計 04 §4)。"""
    target = datetime.strptime(target_date_compact, "%Y%m%d").replace(tzinfo=JST)
    return target.replace(hour=12) + timedelta(days=1)
