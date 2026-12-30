"""🔖 の追い掛け(深掘りした?)に付けたボタンの処理(GH#720。設計 04 §3)。

はい / いいえの記帳は poller_signals。ここは「⚡ 今すぐ深掘り」「🇯🇵 和訳」「📖 詳しく」で、どれも
followup_dig には書かない。押した時点ではまだ読んでいないので、読んだことは、届いたカードの
✅ 読んだか、追い掛けの「はい」で記録する(2026-12-22 のユーザーの判断)。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

from app.config import Config
from app.delivery.answer_worker import DigNowWorker, TranslateWorker
from app.delivery.poller_backlog import _accept_dig_now
from app.delivery.poller_common import (
    WITHDRAWN_ANSWER,
    _answer_best_effort,
    _edit_markup_best_effort,
    _mark_processed_callback,
    _owner_message_id,
    _processed_callback_exists,
    _shown_callback_data,
)
from app.delivery.poller_translation import _accept_translation
from app.delivery.surveys import followup_keyboard
from app.delivery.telegram import DeliveryError, TelegramApi, item_card_text, keep_keyboard
from app.dig import dig_now_marked
from app.item_keep import is_kept
from app.item_translation_ledger import translation_accepted
from app.reply_targets import record_reply_target
from app.withdrawals import is_withdrawn_item


def _pressed_followup(config: Config, callback: dict, item_id: int, code: str) -> int | None:
    """押されたのが owner の chat の追い掛けで、その盤面に押したボタンがあるなら、メッセージの id。

    押されたメッセージの盤面(Telegram が付けて送る)と照合する(夜の一覧の行のボタンと同じ考え)。
    リプライの帰属に使う reply_targets とは照合しない。残し始める前(GH#844)の追い掛けと、
    書けなかった追い掛けの行が無いため。`f:` のボタンは追い掛けにしか付けない。
    """
    if f"f:{item_id}:{code}" not in _shown_callback_data(callback):
        return None
    return _owner_message_id(config, callback)


def _followup_board(conn: sqlite3.Connection, callback: dict, item_id: int) -> dict:
    """追い掛けの盤面を作り直す。はい / いいえの ✓ は最新の followup_dig、ほかの ✓ は今の状態。

    ほかのボタンは、押されたメッセージに付いていたときだけ残す(送ったときに条件に合わなかった記事と、
    そのボタンができる前の追い掛けには付いていない)。保存版(GH#757)は条件が無いので、いつも付ける。
    """
    shown = _shown_callback_data(callback)
    with_now = f"f:{item_id}:w" in shown
    with_translation = f"f:{item_id}:j" in shown
    message = callback.get("message")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    latest = conn.execute(
        "SELECT value FROM signals WHERE kind = 'followup_dig' AND item_id = ? "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    return followup_keyboard(
        item_id,
        selected=None if latest is None else "y" if latest["value"] == "yes" else "n",
        with_now=with_now,
        now_marked=with_now and item_id in dig_now_marked(conn, [item_id]),
        with_translation=with_translation,
        translation_marked=with_translation
        and type(message_id) is int
        and translation_accepted(conn, item_id, message_id),
        with_detail=f"f:{item_id}:m" in shown,
        kept=is_kept(conn, item_id),
    )


def _record_followup_now(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    item_id: int,
    logger: logging.Logger,
    now: datetime,
    dig_now_worker: DigNowWorker | None,
) -> None:
    """追い掛けの「⚡ 今すぐ深掘り」。受け付けは digest の記事・夜の一覧と共通(_accept_dig_now)。

    夜の一覧への操作ではないので、受付の順序の印(GH#235)は付けない。
    """
    if _pressed_followup(config, callback, item_id, "w") is None:
        _reject(api, callback_id, logger)
        return
    if _accept_dig_now(
        conn, config, api, callback_id, item_id, logger, now, dig_now_worker, from_backlog=False
    ):
        _edit_markup_best_effort(api, callback, _followup_board(conn, callback, item_id), logger)


def _record_followup_translation(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    item_id: int,
    logger: logging.Logger,
    translate_worker: TranslateWorker | None,
) -> None:
    """追い掛けの「🇯🇵 和訳」。和訳は追い掛けへの返信で届く。受け付けは digest の記事と共通。"""
    message_id = _pressed_followup(config, callback, item_id, "j")
    if message_id is None:
        _reject(api, callback_id, logger)
        return
    if _accept_translation(
        conn, config, api, callback_id, item_id, message_id, logger, translate_worker
    ):
        _edit_markup_best_effort(api, callback, _followup_board(conn, callback, item_id), logger)


def _record_followup_detail(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    item_id: int,
    logger: logging.Logger,
) -> bool:
    """追い掛けの「📖 詳しく」。digest の記事のメッセージと同じ本文を、追い掛けへの返信で送る。

    保存済みの分析から作るので LLM は呼ばず、その場で送る。押し直せばもう一度送る(前の返信が流れて
    いても読める)。同じ callback の再配達では送らない。callback は、送れたと分かった後に記録する。
    その間に止まったとき・記録に失敗したとき・送信の結果が分からないときの再配達は、もう一度送る
    (届かないより重なる方を選ぶ)。1 通だけなので、送ってから結果を answer で返す。
    追い掛けと結び付かないときと、送る本文を読めないときは、何も送らずに断って False を返す。
    """
    message_id = _pressed_followup(config, callback, item_id, "m")
    if message_id is None:
        _reject(api, callback_id, logger)
        return False
    refusal, answer = _send_followup_detail(
        conn, config, api, callback_id, item_id, message_id, logger
    )
    if refusal:
        # 何も送っていないので、応答に失敗したら、処理できなかった操作として後で知らせる
        api.answer_callback_query(callback_id, text=answer)
        return False
    log_extra = {"stage": "poll", "item_id": item_id}
    _answer_best_effort(api, callback_id, answer, logger, log_extra)
    return True


def _send_followup_detail(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback_id: str,
    item_id: int,
    message_id: int,
    logger: logging.Logger,
) -> tuple[bool, str]:
    """詳しくの本文を送り、(送る前に断ったか, answer の文) を返す。"""
    log_extra = {"stage": "poll", "item_id": item_id}
    try:
        if _processed_callback_exists(conn, callback_id):
            logger.info("詳しくは送ってある(再配達)", extra=log_extra)
            return False, "📖 返信で送ってあります"
        if is_withdrawn_item(conn, item_id):
            logger.info("取り下げた記事の詳しくを破棄", extra=log_extra)
            return True, WITHDRAWN_ANSWER
        text = item_card_text(conn, item_id)
        keyboard = keep_keyboard(conn, item_id)
    except sqlite3.Error as e:
        logger.error(f"詳しくの本文を読めなかった: {type(e).__name__}: {e}", extra=log_extra)
        return True, "⚠️ 読み込みに失敗、もう一度押してください"
    if text is None:
        logger.warning("分析の無い記事の詳しくを破棄", extra=log_extra)
        return True, "⚠️ この記事の要約が見つかりません"
    try:
        chat_id = config.telegram.owner_chat_id
        sent_id = api.send_message(
            chat_id, text, reply_markup=keyboard, reply_to_message_id=message_id
        )
    except DeliveryError as e:
        # Telegram が受け取った後に応答だけを失ったときも、ここに来る。届いていないとは言い切れない
        logger.error(f"詳しくの送信を確認できなかった: {e}", extra=log_extra)
        return False, "⚠️ 送信を確認できませんでした。届いていなければ、もう一度押してください"
    record_reply_target(conn, chat_id, sent_id, item_id, logger, log_extra)
    try:
        _mark_processed_callback(conn, callback_id, "followup_detail")
    except sqlite3.Error as e:
        logger.error(f"詳しくを送った印を書けなかった: {type(e).__name__}: {e}", extra=log_extra)
    logger.info("詳しくを送った", extra=log_extra)
    return False, "📖 返信で送りました"


def _reject(api: TelegramApi, callback_id: str, logger: logging.Logger) -> None:
    logger.warning("追い掛けと結び付かないボタンを破棄", extra={"stage": "poll"})
    api.answer_callback_query(callback_id, text="⚠️ この記事には対応できません")
