"""1 つの記事について送ったメッセージと、その記事の対応(台帳 reply_targets。GH#841)。

記事・深掘りカード・その返事は、それぞれの台帳に message_id がある。ここに残すのは、🇯🇵 和訳
(1 つの記事で何通も送ることがある)、追い掛けの 📖 詳しく、夜の追い掛け(GH#844)で、1 通が 1 行。
和訳を作れなかった・送れなかったという知らせは残さない(「もう一度」のようなリプライを、その記事への
感想にしないため)。

送る側(受信デーモンと `intel translate`)の両方が使うので、DB だけに依存する。
"""

from __future__ import annotations

import logging
import sqlite3


def record_reply_target(
    conn: sqlite3.Connection,
    chat_id: int | None,
    message_id: int,
    item_id: int,
    logger: logging.Logger,
    log_extra: dict[str, object],
    *,
    dig_result_id: int | None = None,
) -> None:
    """送ったメッセージを記事に結び付ける。dig_result_id は、深掘りカードから送った和訳のカード。

    送れた後に呼ぶ。書けなくても例外を出さない(送り直しになると、同じ文が 2 回届くため)。
    そのメッセージへのリプライは、どの記事か分からないリプライとして扱われる(設計 04 §5)。
    """
    try:
        # bot を替えると、同じ chat でも番号が最初からになり、重なりうる。新しい方に結び付ける
        conn.execute(
            "INSERT INTO reply_targets (chat_id, message_id, item_id, dig_result_id) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT (chat_id, message_id) DO UPDATE SET item_id = excluded.item_id, "
            "dig_result_id = excluded.dig_result_id, sent_at = excluded.sent_at",
            (chat_id, message_id, item_id, dig_result_id),
        )
    except sqlite3.Error as e:
        logger.warning(
            f"送ったメッセージを記事に結び付けられなかった(リプライは記事への感想にならない): "
            f"{type(e).__name__}: {e}",
            extra=log_extra,
        )


def find_reply_target(
    conn: sqlite3.Connection, chat_id: int, message_id: int
) -> sqlite3.Row | None:
    """そのメッセージの記事(item_id)と、深掘りカード(dig_result_id。無ければ NULL)。"""
    return conn.execute(
        "SELECT item_id, dig_result_id FROM reply_targets WHERE chat_id = ? AND message_id = ?",
        (chat_id, message_id),
    ).fetchone()
