"""気に入った記事に付ける「⭐ 保存版」の台帳(GH#757。設計 06 §11)。

- 後から探すときに先に見る記事の印。記事ごとに 1 つで、どのメッセージから押しても同じ記録になる
- 反応(signals)には書かない(👍 や「読んだ」とは別の記録で、KPI・今の重点・週の仮説の問いを変えない)
- DB だけを使う(poller・配信・深掘りの段が使うので、軽量に保つ)
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable


def mark_kept(conn: sqlite3.Connection, item_id: int, kept: bool) -> bool:
    """保存版にする・外す。書いたら True。

    今の状態と同じなら書かない(二重押し・古い盤面のボタン)。保存版にし直すと、時刻は新しくなる。
    呼び出し側のトランザクションの中で呼ぶ。
    """
    if kept:
        cur = conn.execute("INSERT OR IGNORE INTO item_keeps (item_id) VALUES (?)", (item_id,))
    else:
        cur = conn.execute("DELETE FROM item_keeps WHERE item_id = ?", (item_id,))
    return cur.rowcount == 1


def is_kept(conn: sqlite3.Connection, item_id: int) -> bool:
    """保存版にしてあるか。読むだけ。"""
    return (
        conn.execute("SELECT 1 FROM item_keeps WHERE item_id = ?", (item_id,)).fetchone()
        is not None
    )


def kept_items(conn: sqlite3.Connection, item_ids: Iterable[int]) -> set[int]:
    """item のうち、保存版にしてあるもの(送るときの盤面の ✓ に使う)。読むだけ。"""
    return {item_id for item_id in dict.fromkeys(item_ids) if is_kept(conn, item_id)}
