"""受信した操作のcommon処理。"""

from __future__ import annotations

import logging
import sqlite3

from app.delivery.telegram import (
    DeliveryError,
    TelegramApi,
    reaction_keyboard,
)
from app.dig import (
    dig_now_marked,
)

# callback_data の code → signals.value(設計 04 §3 / 01 §7)
_REACTION_VALUES = {"up": "useful", "dig": "dig", "knw": "known", "no": "noise"}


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


def _digest_item_keyboard(
    conn: sqlite3.Connection, callback: dict, item_id: int, *, selected: str | None
) -> dict:
    """digest の記事の盤面を作り直す(反応の ✓ = selected、今すぐの ✓ = 今の状態。GH#388)。

    今すぐのボタンは、押されたメッセージに付いていたときだけ残す(送ったときに材料の無かった記事と、
    GH#388 より前の配信には付いていない)。Telegram の値の文言は使わず、callback_data だけを読む。
    """
    message = callback.get("message")
    markup = message.get("reply_markup") if isinstance(message, dict) else None
    rows = markup.get("inline_keyboard") if isinstance(markup, dict) else None
    now_data = f"g:{item_id}:n"
    with_now = any(
        isinstance(button, dict) and button.get("callback_data") == now_data
        for buttons in (rows if isinstance(rows, list) else [])
        for button in (buttons if isinstance(buttons, list) else [])
    )
    return reaction_keyboard(
        item_id,
        selected=selected,
        with_now=with_now,
        now_marked=with_now and item_id in dig_now_marked(conn, [item_id]),
    )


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
