"""🔖 の追い掛け(深掘りした?)に付けたボタンの処理(GH#720。設計 04 §3)。

はい / いいえの記帳は poller_signals。ここは「⚡ 今すぐ深掘り」と「🇯🇵 和訳」で、どちらも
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
    _edit_markup_best_effort,
    _owner_message_id,
    _shown_callback_data,
)
from app.delivery.poller_translation import _accept_translation
from app.delivery.surveys import followup_keyboard
from app.delivery.telegram import TelegramApi
from app.dig import dig_now_marked
from app.item_translation_ledger import translation_accepted


def _pressed_followup(config: Config, callback: dict, item_id: int, code: str) -> int | None:
    """押されたのが owner の chat の追い掛けで、その盤面に押したボタンがあるなら、メッセージの id。

    送った追い掛けの台帳は無いので、押されたメッセージの盤面(Telegram が付けて送る)と照合する
    (夜の一覧の行のボタンと同じ考え)。`f:` のボタンは追い掛けにしか付けない。
    """
    if f"f:{item_id}:{code}" not in _shown_callback_data(callback):
        return None
    return _owner_message_id(config, callback)


def _followup_board(conn: sqlite3.Connection, callback: dict, item_id: int) -> dict:
    """追い掛けの盤面を作り直す。はい / いいえの ✓ は最新の followup_dig、ほかの ✓ は今の状態。

    今すぐと和訳のボタンは、押されたメッセージに付いていたときだけ残す(送ったときに条件に合わなかった
    記事と、GH#720 より前の追い掛けには付いていない)。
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


def _reject(api: TelegramApi, callback_id: str, logger: logging.Logger) -> None:
    logger.warning("追い掛けと結び付かないボタンを破棄", extra={"stage": "poll"})
    api.answer_callback_query(callback_id, text="⚠️ この記事には対応できません")
