"""受信した操作の記事の和訳の処理(GH#719。設計 06 §10)。"""

from __future__ import annotations

import logging
import sqlite3

from app.config import Config
from app.delivery.answer_worker import TranslateWorker
from app.delivery.poller_common import (
    _answer_best_effort,
    _digest_item_keyboard,
    _digest_item_message,
    _edit_markup_best_effort,
    _latest_reaction_code,
    _mark_processed_callback,
    _processed_callback_exists,
)
from app.delivery.telegram import TelegramApi
from app.item_translation_ledger import request_translation
from app.withdrawals import is_withdrawn_item

# ボタンの答え。固定の文言だけ(記事の題名などを入れない)
_ANSWERS = {
    "accepted": "🇯🇵 和訳します。数分で届きます",
    "requested": "⏳ 受け付け済みです。順番に作っています",
    "running": "✍️ 和訳を作っています",
    "unsent": "🇯🇵 和訳を送り直します",
    "done": "🇯🇵 和訳は送ってあります",
    "unavailable": "⚠️ この記事は和訳できません(本文の保存の期間が過ぎました)",
    "withdrawn": "⚠️ 取り下げた記事のため、和訳できません",
    "repeated": "🇯🇵 受け付け済みです",
    "capped": "⚠️ 今日の和訳の上限({cap} 件)に達しました。明日また押してください",
}
_KICK = frozenset({"accepted", "unsent"})  # intel translate を起動する答え
# 今ある依頼に当てて答えた callback。その依頼が後で失敗して閉じても、再配達で受け付け直さない
_RECORDED = frozenset({"accepted", "requested", "running", "unsent"})
_REFUSED = frozenset({"unavailable", "withdrawn", "capped"})  # 断った。依頼は残らない


def _record_digest_translation(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    item_id: int,
    logger: logging.Logger,
    translate_worker: TranslateWorker | None,
) -> None:
    """朝の digest の記事の「🇯🇵 和訳」。

    押されたメッセージが、その記事として送った digest のメッセージであることを確かめる
    (_digest_item_message)。受け付けは追い掛けのボタンと共通(_accept_translation)。押した後は、
    記事の反応の ✓ を残したまま和訳に ✓ を付ける。
    """
    message_id = _digest_item_message(conn, config, callback, item_id)
    if message_id is None:
        logger.warning("digest の記事と結び付かない和訳のボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ この記事には対応できません")
        return
    if _accept_translation(
        conn, config, api, callback_id, item_id, message_id, logger, translate_worker
    ):
        _edit_markup_best_effort(
            api,
            callback,
            _digest_item_keyboard(
                conn, callback, item_id, selected=_latest_reaction_code(conn, item_id)
            ),
            logger,
        )


def _accept_translation(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback_id: str,
    item_id: int,
    message_id: int,
    logger: logging.Logger,
    translate_worker: TranslateWorker | None,
) -> bool:
    """和訳の依頼を台帳に積み、`intel translate` を起動して答える。盤面を差し替えてよければ True。

    message_id は押されたメッセージ(和訳の返信先)。呼び出し側が確かめておく。状態の確認と反映は
    1 つのトランザクションで行う。受け付けた callback も、今ある依頼に当てて答えた callback も
    記録し、再配達では受け付け直さない(poller が答えた後、offset を保存する前に止まり、その間に
    依頼が失敗して閉じていても、2 回目を作らない)。断った callback は記録せず、再配達でも今の
    状態から理由を答える。
    """
    if config.dig.translation_daily_cap <= 0:  # ボタンも付かないので、前のメッセージのボタン
        api.answer_callback_query(callback_id, text="和訳をしない設定です")
        return False
    log_extra = {"stage": "poll", "item_id": item_id}
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if _processed_callback_exists(conn, callback_id):
                outcome = "repeated"
            else:
                outcome = request_translation(conn, config, item_id, message_id)
                if outcome in _RECORDED:
                    _mark_processed_callback(conn, callback_id, "item_translation")
            withdrawn = is_withdrawn_item(conn, item_id)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(f"和訳のボタンを記帳できなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 受け付けに失敗、もう一度押してください")
        return False
    logger.info(f"和訳のボタン: {outcome}", extra=log_extra)
    if outcome in _KICK and translate_worker is not None:
        translate_worker.kick(logger)
    text = _ANSWERS[outcome].format(cap=config.dig.translation_daily_cap)
    if outcome in _REFUSED:
        # 依頼が残らないので、応答に失敗したら、処理できなかった操作として後で知らせる
        api.answer_callback_query(callback_id, text=text)
    else:
        _answer_best_effort(api, callback_id, text, logger, log_extra)
    return not withdrawn  # 盤面を差し替えられない失敗で、もう一度押すよう知らせない
