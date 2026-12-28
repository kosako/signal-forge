"""受信した操作のcommon処理。"""

from __future__ import annotations

import logging
import sqlite3

from app.config import Config
from app.delivery.telegram import (
    DeliveryError,
    TelegramApi,
    reaction_keyboard,
)
from app.dig import (
    dig_now_marked,
)
from app.item_keep import is_kept
from app.item_translation_ledger import translation_accepted

# callback_data の code → signals.value(設計 04 §3 / 01 §7)
_REACTION_VALUES = {"up": "useful", "dig": "dig", "knw": "known", "no": "noise"}
# 取り下げた記事の文を作る・送るボタンの answer(設計 07 §7)
WITHDRAWN_ANSWER = "⚠️ 取り下げた記事のため、対応できません"
# 取り下げる前に受け付けたボタンを、取り下げた後に押し直したとき(再配達を含む)の answer。返事や
# 知らせはもう届かないので、待つことも、続きの操作も案内しない
ACCEPTED_BEFORE_WITHDRAWAL_ANSWER = "受け付け済みです"


def _processed_callback_exists(conn: sqlite3.Connection, callback_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM processed_callbacks WHERE callback_id = ?", (callback_id,)
        ).fetchone()
        is not None
    )


def _mark_processed_callback(conn: sqlite3.Connection, callback_id: str, kind: str) -> None:
    conn.execute(
        "INSERT INTO processed_callbacks (callback_id, kind) VALUES (?, ?)",
        (callback_id, kind),
    )


# 反映した反応の値(signals.value)→ callback_data の code。digest の記事の盤面を作り直すときに使う
_REACTION_CODES = {value: code for code, value in _REACTION_VALUES.items()}


def _latest_reaction_code(conn: sqlite3.Connection, item_id: int) -> str | None:
    """その記事に最後に付けた反応の code(盤面の ✓ を残すため)。

    最新は KPI の集計と同じ規則で決める(created_at の最新、同じ秒は id の大きい方。設計 01 §7)。
    """
    row = conn.execute(
        "SELECT value FROM signals WHERE kind = 'reaction' AND item_id = ? "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    return _REACTION_CODES.get(row["value"]) if row is not None else None


def _owner_message_id(config: Config, callback: dict) -> int | None:
    """押されたメッセージが owner の chat にあれば、その id(正の整数)。形が不正なら None。"""
    message = callback.get("message")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    if type(message_id) is not int or message_id < 1:
        return None
    return message_id if chat_id == config.telegram.owner_chat_id else None


def _shown_callback_data(callback: dict) -> set[str]:
    """押されたメッセージの盤面にあるボタンの callback_data。Telegram の値の文言は使わない。"""
    message = callback.get("message")
    markup = message.get("reply_markup") if isinstance(message, dict) else None
    rows = markup.get("inline_keyboard") if isinstance(markup, dict) else None
    return {
        button["callback_data"]
        for buttons in (rows if isinstance(rows, list) else [])
        for button in (buttons if isinstance(buttons, list) else [])
        if isinstance(button, dict) and isinstance(button.get("callback_data"), str)
    }


def _digest_item_message(
    conn: sqlite3.Connection, config: Config, callback: dict, item_id: int
) -> int | None:
    """押されたのが、その記事として owner の chat に送った digest のメッセージなら、その id。

    digest_messages(置換の前の世代も含む)と照合する(callback_data だけを信じない)。結び付かなければ
    None。
    """
    message_id = _owner_message_id(config, callback)
    if message_id is None:
        return None
    row = conn.execute(
        "SELECT 1 FROM digest_messages WHERE message_id = ? AND item_id = ?",
        (message_id, item_id),
    ).fetchone()
    return message_id if row is not None else None


def _is_another_items_message(
    conn: sqlite3.Connection, callback: dict, item_id: int, code: str
) -> bool:
    """反応のボタンが、別の記事のメッセージから届いたと分かるか。

    盤面に押したボタンが無いか、digest_messages で別の記事のメッセージなら True。
    盤面は記事の id から作り直すので、そのまま受け付けると別の記事の盤面に差し替わる。どちらでも
    分からなければ False(反応は KPI の材料なので、確かめられないだけでは捨てない)。
    """
    shown = _shown_callback_data(callback)
    if shown and f"s:{item_id}:{code}" not in shown:
        return True
    message = callback.get("message")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    if type(message_id) is not int:
        return False
    sent_items = {
        row["item_id"]
        for row in conn.execute(
            "SELECT item_id FROM digest_messages WHERE message_id = ?", (message_id,)
        )
    }
    return bool(sent_items) and item_id not in sent_items


def _digest_item_keyboard(
    conn: sqlite3.Connection, callback: dict, item_id: int, *, selected: str | None
) -> dict:
    """digest の記事の盤面を作り直す(反応の ✓ = selected、今すぐ・和訳・保存版の ✓ = 今の状態)。

    今すぐ(GH#388)と和訳(GH#719)のボタンは、押されたメッセージに付いていたときだけ残す
    (送ったときに条件に合わなかった記事と、そのボタンができる前の配信には付いていない)。Telegram の
    値の文言は使わず、callback_data だけを読む。保存版(GH#757)は条件が無いので、いつも付ける
    (ボタンができる前の配信でも、どれかのボタンを押すと付く)。
    """
    shown = _shown_callback_data(callback)
    message = callback.get("message")
    with_now = f"g:{item_id}:n" in shown
    with_translation = f"g:{item_id}:j" in shown
    message_id = message.get("message_id") if isinstance(message, dict) else None
    return reaction_keyboard(
        item_id,
        selected=selected,
        with_now=with_now,
        now_marked=with_now and item_id in dig_now_marked(conn, [item_id]),
        with_translation=with_translation,
        translation_marked=with_translation
        and type(message_id) is int
        and translation_accepted(conn, item_id, message_id),
        kept=is_kept(conn, item_id),
    )


def _answer_best_effort(
    api: TelegramApi, callback_id: str, text: str, logger: logging.Logger, log_extra: dict
) -> None:
    """記録や送信を終えた後の answer。失敗しても(応答の期限切れなど)、後の処理に進む。

    失敗を投げると盤面の更新が飛び、終わっている操作に、押し直しを促す通知が出る。
    """
    try:
        api.answer_callback_query(callback_id, text=text)
    except DeliveryError as e:
        logger.warning(f"ボタンに応答できなかった: {e}", extra=log_extra)


def _edit_markup_best_effort(
    api: TelegramApi, callback: dict, markup: dict, logger: logging.Logger
) -> None:
    # ✓ 反映は best-effort: chat/message の形が不正でも記帳と answer は完了済みなので
    # edit だけ skip する(型不正で落とすと offset 前に例外 → 再処理で二重記帳になる)
    message = callback.get("message")
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    if (
        isinstance(message, dict)
        and isinstance(message.get("message_id"), int)
        and isinstance(chat_id, int)
    ):
        try:
            api.edit_message_reply_markup(chat_id, message["message_id"], markup)
        except DeliveryError as e:
            # 同一ボタンの再押下は markup 不変で Telegram が 400「message is not
            # modified」を返す。冪等な再押下は成功扱いにする(GH#55)
            if "message is not modified" not in str(e):
                raise
            logger.info(
                "markup 不変のため ✓ 反映を skip(同一ボタン再押下)",
                extra={"stage": "poll"},
            )
    else:
        logger.warning("message/chat の形が不正なため ✓ 反映を skip", extra={"stage": "poll"})


def _digest_date_of_item(conn: sqlite3.Connection, item_id: int) -> str | None:
    """item が配信された digest_date(帰属検証を兼ねる。設計 04 §3 / 01 §7)。

    items 実在と digests.item_ids 包含を同時に確認する。複数 digest に載る事は
    ない想定だが、--force 再生成を考慮し最新の digest_date を採る。
    """
    row = conn.execute(
        """
        SELECT max(digests.digest_date) AS digest_date
        FROM digests, json_each(digests.item_ids) AS je
        JOIN items ON items.id = je.value
        WHERE items.id = ?
        """,
        (item_id,),
    ).fetchone()
    return row["digest_date"]
