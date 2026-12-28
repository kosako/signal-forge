"""受信した操作のsignals処理。"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

from app.config import Config
from app.delivery.poller_common import (
    _REACTION_VALUES,
    _answer_best_effort,
    _digest_item_keyboard,
    _edit_markup_best_effort,
    _is_another_items_message,
    _latest_reaction_code,
)
from app.delivery.poller_followup import _followup_board, _pressed_followup, _reject
from app.delivery.surveys import (
    READ_MIN_CHOICES,
    q1_keyboard,
    q2_keyboard,
    survey_deadline,
)
from app.delivery.telegram import (
    TelegramApi,
)
from app.item_feedback import Reaction, reaction_recorded, record_reaction

_REACTION_EMOJI = {"up": "👍", "dig": "🔖", "knw": "✅", "no": "👎"}


def _record_reaction(
    conn: sqlite3.Connection,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    item_id: int,
    code: str,
    logger: logging.Logger,
) -> None:
    # 検証+INSERT を answer より先に行う(ローカル SQLite でミリ秒オーダー。10秒失効に
    # 対して十分速く、「記帳できたら記録しました / 記帳できなければ警告」を answer 1回の
    # 制約(設計 04 §3)で満たすには書込を先にする必要がある)
    if _is_another_items_message(conn, callback, item_id, code):
        logger.warning("別の記事のメッセージの反応を破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ この記事には対応できません")
        return
    log_extra = {"stage": "poll", "item_id": item_id}
    value = _REACTION_VALUES[code]
    try:
        # 記録済みの再配達は、書き込みのロックを待たずに答える
        if reaction_recorded(conn, callback_id):
            reaction = Reaction("repeated")
        else:
            conn.execute("BEGIN IMMEDIATE")
            try:
                reaction = record_reaction(conn, item_id, value, callback_id)
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    except sqlite3.Error as e:
        logger.error(f"reaction を記録できなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    if reaction.outcome == "undelivered":
        # 古いメッセージ・偽造 data を KPI 分母に入れない(設計 04 §3)
        logger.warning("digests 帰属のない item への reaction を破棄", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    _answer_best_effort(
        api, callback_id, f"{_REACTION_EMOJI[code]} 記録しました", logger, log_extra
    )
    if reaction.outcome == "recorded":
        logger.info(
            "reaction 記録",
            extra=log_extra | {"extra": {"value": value, "signal_date": reaction.digest_date}},
        )
    else:
        logger.info("signals callback 再送: 行を追加しない", extra=log_extra)
    keyboard = _digest_item_keyboard(
        conn, callback, item_id, selected=_latest_reaction_code(conn, item_id)
    )
    _edit_markup_best_effort(api, callback, keyboard, logger)


def _survey_value(prefix: str, code: str) -> str | None:
    """q1/q2 の code を signals.value に写像(不正は None)。"""
    if prefix == "q1":
        return {"y": "yes", "n": "no"}.get(code)
    return code if code in READ_MIN_CHOICES else None


def _record_survey(
    conn: sqlite3.Connection,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    prefix: str,
    date_compact: str,
    code: str,
    value: str,
    logger: logging.Logger,
    *,
    now: datetime,
) -> None:
    """夜アンケート回答。callback_data 内の日付に帰属(送信日時に依存しない)。"""
    try:
        deadline = survey_deadline(date_compact)
    except ValueError:
        api.answer_callback_query(callback_id)
        logger.warning("callback_data の日付が不正", extra={"stage": "poll"})
        return
    already_recorded = _signal_callback_exists(conn, callback_id, logger)
    if already_recorded is None:
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    if now > deadline and not already_recorded:
        # 翌日 12:00 JST を過ぎた回答は記帳しない(設計 04 §4)
        api.answer_callback_query(callback_id, text="⚠️ 回答期限(翌日12:00)を過ぎています")
        logger.warning("期限切れの survey 回答を破棄", extra={"stage": "poll"})
        return

    signal_date = f"{date_compact[:4]}-{date_compact[4:6]}-{date_compact[6:]}"
    kind = "survey_patrol" if prefix == "q1" else "survey_read_min"
    if not already_recorded:
        inserted = _insert_signal(conn, kind, None, value, signal_date, callback_id, logger)
        if inserted is None:
            api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
            return
    else:
        inserted = False

    api.answer_callback_query(callback_id, text="📝 記録しました")
    if inserted:
        logger.info(
            "survey 記録",
            extra={"stage": "poll", "extra": {"kind": kind, "signal_date": signal_date}},
        )
    latest = conn.execute(
        "SELECT value FROM signals WHERE kind = ? AND signal_date = ? "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (kind, signal_date),
    ).fetchone()
    selected = ("y" if latest["value"] == "yes" else "n") if prefix == "q1" else latest["value"]
    keyboard = (
        q1_keyboard(date_compact, selected=selected)
        if prefix == "q1"
        else q2_keyboard(date_compact, selected=selected)
    )
    _edit_markup_best_effort(api, callback, keyboard, logger)


def _record_followup(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    item_id: int,
    code: str,
    logger: logging.Logger,
) -> None:
    """🔖追い掛け回答。signal_date は 🔖 の reaction と同じ配信日(KPI の帰属。設計 01 §7)。

    item の**最新 reaction が dig のときだけ**記帳する(タイブレークは送信側と同一)。
    dig の後に 👎 等へ訂正された item は 🔖 対象でなくなるため、古い追い掛けボタン
    からの回答を過去の dig 日へフォールバックさせない(followup_dig 率の汚染防止)。

    押されたメッセージの盤面に、押したボタンがあることを確かめる(ほかの追い掛けのボタンと同じ)。
    盤面は記事の id から作り直すので、確かめないと、別の記事の盤面に差し替えうる。
    """
    if _pressed_followup(config, callback, item_id, code) is None:
        _reject(api, callback_id, logger)
        return
    already_recorded = _signal_callback_exists(conn, callback_id, logger)
    if already_recorded is None:
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    latest = conn.execute(
        """
        SELECT value, signal_date FROM signals
        WHERE kind = 'reaction' AND item_id = ?
        ORDER BY created_at DESC, id DESC LIMIT 1
        """,
        (item_id,),
    ).fetchone()
    if not already_recorded and (latest is None or latest["value"] != "dig"):
        # 🔖 が付いていない(または訂正で外れた)item への追い掛け回答は破棄
        logger.warning(
            "🔖 状態でない item への followup を破棄",
            extra={"stage": "poll", "item_id": item_id},
        )
        api.answer_callback_query(
            callback_id,
            text="今は 🔖 の付いた記事ではありません。記事の反応ボタンで 🔖 を付け直せます",
        )
        return
    value = {"y": "yes", "n": "no"}[code]
    if not already_recorded:
        inserted = _insert_signal(
            conn, "followup_dig", item_id, value, latest["signal_date"], callback_id, logger
        )
        if inserted is None:
            api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
            return
    else:
        inserted = False

    log_extra = {"stage": "poll", "item_id": item_id}
    _answer_best_effort(api, callback_id, "🔖 記録しました", logger, log_extra)
    if inserted:
        logger.info(
            "followup_dig 記録",
            extra={
                "stage": "poll",
                "item_id": item_id,
                "extra": {"value": value, "signal_date": latest["signal_date"]},
            },
        )
    _edit_markup_best_effort(api, callback, _followup_board(conn, callback, item_id), logger)


def _signal_callback_exists(
    conn: sqlite3.Connection, callback_id: str, logger: logging.Logger
) -> bool | None:
    try:
        exists = (
            conn.execute("SELECT 1 FROM signals WHERE callback_id = ?", (callback_id,)).fetchone()
            is not None
        )
    except sqlite3.Error as e:
        logger.error(f"signals callback 確認失敗: {type(e).__name__}: {e}", extra={"stage": "poll"})
        return None
    if exists:
        logger.info("signals callback 再送: 行を追加しない", extra={"stage": "poll"})
    return exists


def _insert_signal(
    conn: sqlite3.Connection,
    kind: str,
    item_id: int | None,
    value: str,
    signal_date: str,
    callback_id: str,
    logger: logging.Logger,
) -> bool | None:
    try:
        cursor = conn.execute(
            "INSERT INTO signals (kind, item_id, value, signal_date, callback_id) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(callback_id) WHERE callback_id IS NOT NULL DO NOTHING",
            (kind, item_id, value, signal_date, callback_id),
        )
        if cursor.rowcount == 0:
            logger.info("signals callback 再送: 行を追加しない", extra={"stage": "poll"})
            return False
        return True
    except sqlite3.Error as e:
        # 記帳失敗を owner に伝える(⚠️)ため、ここでは握りつぶして answer 側で分岐する
        logger.error(f"signals INSERT 失敗: {type(e).__name__}: {e}", extra={"stage": "poll"})
        return None
