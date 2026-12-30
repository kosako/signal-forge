"""受信した操作の「⭐ 保存版」の処理(GH#757。設計 04 §3・06 §11)。

1 つの記事を扱うメッセージ(朝の digest の記事・深掘りカード・🔖 の追い掛けと、和訳・📖 詳しく・
深掘りカードへのリプライへの返事 = GH#847)のボタンを受け付ける。記録は記事ごとに 1 つ
(app.item_keep)で、どこから押しても同じ。ほかのメッセージの盤面は直さない(そのメッセージのボタンを
押したときに、今の状態に直る)。
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable

from app.config import Config
from app.delivery.poller_common import (
    _answer_best_effort,
    _digest_item_keyboard,
    _digest_item_message,
    _edit_markup_best_effort,
    _latest_reaction_code,
    _mark_processed_callback,
    _owner_message_id,
    _processed_callback_exists,
    _shown_callback_data,
)
from app.delivery.poller_dig_cards import _dig_card_board, _pressed_dig_card
from app.delivery.poller_followup import _followup_board, _pressed_followup
from app.delivery.telegram import DeliveryError, TelegramApi, keep_button, keep_keyboard
from app.dig_take import is_dismissed, is_read
from app.item_keep import is_kept, mark_kept

KEEP_PREFIXES = ("g", "d", "f", "a")
KEEP_CODES = {"k": True, "o": False}  # 保存版にする・外す

# ボタンの答え。(保存版にするか, 書いたか) で決める
_ANSWERS = {
    (True, True): "⭐ 保存版にしました",
    (True, False): "⭐ 保存版にしてあります",
    (False, True): "保存版から外しました",
    (False, False): "保存版にはしていません",
}
# ボタンの付くどのメッセージへのリプライも、感想として残る(設計 04 §5・06 §6)
_REPLY_HINT = "。良かった点は、このメッセージへのリプライで残せます"


def _record_keep(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    prefix: str,
    arg: int,
    kept: bool,
    logger: logging.Logger,
) -> None:
    """⭐ 保存版にする・外す。

    押されたメッセージが、その記事として owner の chat に送ったものであることを確かめる
    (callback_data だけを信じない)。今の状態の確認と記録は 1 つのトランザクションで行い、同じ
    callback の再配達では書かない(先に外した記事を、前の「する」の再配達で戻さない)。盤面は、
    ほかのボタンの ✓ を残したまま、押した後の状態に差し替える(answer に失敗しても差し替える)。
    """
    target = _pressed_item(conn, config, callback, prefix, arg)
    if target is None:
        logger.warning("記事と結び付かない保存版のボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ この記事には対応できません")
        return
    item_id, board = target
    log_extra = {"stage": "poll", "item_id": item_id, "extra": {"kept": kept}}
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            duplicate = _processed_callback_exists(conn, callback_id)
            written = False
            if not duplicate:
                written = mark_kept(conn, item_id, kept)
                _mark_processed_callback(conn, callback_id, "item_keep")
            current = is_kept(conn, item_id)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(f"保存版のボタンを記録できなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    logger.info(
        "保存版のボタンの再配達を省いた"
        if duplicate
        else "保存版のボタンを記録した"
        if written
        else "保存版のボタン(記録済み。書かない)",
        extra=log_extra,
    )
    answer = _ANSWERS[(current if duplicate else kept, written)]
    if kept and written:
        answer += _REPLY_HINT
    _answer_best_effort(api, callback_id, answer, logger, log_extra)
    _edit_markup_best_effort(api, callback, board(), logger)


def _refresh_keep_button(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    prefix: str,
    arg: int,
    logger: logging.Logger,
) -> None:
    """盤面を変えないボタン(詳しく・カードの和訳)の後に、⭐ の表示が古ければ盤面を作り直す。

    別のメッセージで付け外しした記事の表示を、押したときに今の状態にする。受け付けた操作の後だけに
    呼ぶ。⭐ の無い盤面には触らない(前に送ったカードを作り直すと、💬 話すと 👎 不要が消える)。
    押された操作は終わっているので、ここで失敗しても、処理の失敗(押し直しを促す通知)にしない。
    """
    try:
        target = _pressed_item(conn, config, callback, prefix, arg)
        if target is None:
            return
        item_id, board = target
        stale = keep_button(f"{prefix}:{arg}", not is_kept(conn, item_id))
        if stale["callback_data"] in _shown_callback_data(callback):
            _edit_markup_best_effort(api, callback, board(), logger)
    except (sqlite3.Error, DeliveryError) as e:
        logger.warning(
            f"保存版の表示を直せなかった: {type(e).__name__}: {e}", extra={"stage": "poll"}
        )


def _pressed_item(
    conn: sqlite3.Connection, config: Config, callback: dict, prefix: str, arg: int
) -> tuple[int, Callable[[], dict]] | None:
    """押されたメッセージの記事の id と、その盤面を今の状態で作り直す関数。結び付かなければ None。

    arg は、深掘りカードでは dig_result の id、ほかは記事の id。追い掛けは、押されたメッセージの
    盤面と照合する(_pressed_followup)。続けて押したときに、盤面が先に差し替わっていても受け付けるよう、
    する・外すのどちらかのボタンがあればよいことにする。和訳・詳しく・返事(a)も盤面と照合する。
    台帳(reply_targets・dig_questions)は送った後に書くので、書けなかった通と、別のプロセスが書く前の
    通で、押せないボタンになるため。
    """
    if prefix == "g":
        if _digest_item_message(conn, config, callback, arg) is None:
            return None
        return arg, lambda: _digest_item_keyboard(
            conn, callback, arg, selected=_latest_reaction_code(conn, arg)
        )
    if prefix == "f":
        if all(_pressed_followup(config, callback, arg, code) is None for code in KEEP_CODES):
            return None
        return arg, lambda: _followup_board(conn, callback, arg)
    if prefix == "a":
        shown = _shown_callback_data(callback)
        if shown.isdisjoint(f"a:{arg}:{code}" for code in KEEP_CODES):
            return None
        if _owner_message_id(config, callback) is None:
            return None
        return arg, lambda: keep_keyboard(conn, arg)
    card = _pressed_dig_card(conn, config, callback, arg)
    if card is None:
        return None
    item_id = card["item_id"]
    return item_id, lambda: _dig_card_board(
        config,
        callback,
        arg,
        card,
        read=is_read(conn, item_id),
        dismissed=is_dismissed(conn, item_id),
        kept=is_kept(conn, item_id),
    )
