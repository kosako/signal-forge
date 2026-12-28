"""記事への反応と感想を記録する(GH#823)。

- 受け付けるか断るかの判定と記帳を、頼む側(今は Telegram)に依存しない形でまとめる。答える文と、
  押されたメッセージが正しいかの確認は、頼む側が持つ
- Telegram の id は、同じ操作の再配達を見分けるためだけに使い、無くても記録できる
- DB だけを使う(受信デーモンが読むので、軽量に保つ)
"""

from __future__ import annotations

import sqlite3
from typing import Literal, NamedTuple

from app.withdrawals import is_withdrawn_item

NoteOutcome = Literal["recorded", "repeated", "withdrawn"]


class Reaction(NamedTuple):
    """反応の記録の結果。digest_date は、記録したときの配信日。

    outcome は recorded(記録した)・repeated(同じ操作の再配達)・undelivered(配信していない記事)。
    """

    outcome: Literal["recorded", "repeated", "undelivered"]
    digest_date: str | None = None


def reaction_recorded(conn: sqlite3.Connection, callback_id: str) -> bool:
    """同じ callback を記録してあるか(再配達。GH#633)。読むだけ。"""
    row = conn.execute("SELECT 1 FROM signals WHERE callback_id = ?", (callback_id,)).fetchone()
    return row is not None


def record_reaction(
    conn: sqlite3.Connection, item_id: int, value: str, callback_id: str | None = None
) -> Reaction:
    """記事への反応を、その記事を届けた配信日に記録する(設計 04 §3)。

    配信していない記事への反応は、KPI の分母と合わなくなるので記録しない。取り下げた記事への反応は
    記録する(文を作らず、送りもしないため。設計 07 §7)。記録したら、見送り(skip_item)を消す。
    呼び出し側のトランザクションの中で呼ぶ(再配達の確認と記録の間に、別の記録が入らない)。
    """
    if callback_id is not None and reaction_recorded(conn, callback_id):
        return Reaction("repeated")
    digest_date = _digest_date_of_item(conn, item_id)
    if digest_date is None:
        return Reaction("undelivered")
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date, callback_id) "
        "VALUES ('reaction', ?, ?, ?, ?)",
        (item_id, value, digest_date, callback_id),
    )
    _unskip(conn, item_id)
    return Reaction("recorded", digest_date)


def mark_useful(conn: sqlite3.Connection, item_id: int) -> bool:
    """「気になる」(ADR 0008 の決定 7)。👍 として記録する。配信していない記事なら False。

    見送りは解除する。最新の反応が 👍 か 🔖 なら、反応は足さない。🔖 は「気になる」より強い印で、
    👍 を重ねると、夜の一覧と追い掛けから外れてしまう。
    呼び出し側のトランザクションの中で呼ぶ(最新の確認と記録の間に、別の反応が入らない)。
    """
    if _digest_date_of_item(conn, item_id) is None:
        return False
    latest = conn.execute(
        "SELECT value FROM signals WHERE kind = 'reaction' AND item_id = ?"
        " ORDER BY created_at DESC, id DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    if latest is not None and latest["value"] in ("useful", "dig"):
        _unskip(conn, item_id)
        return True
    record_reaction(conn, item_id, "useful")
    return True


def skip_item(conn: sqlite3.Connection, item_id: int) -> None:
    """「見送る」(ADR 0008 の決定 7)。見たうえで選ばなかった記録で、反応(signals)には書かない。

    前に付けた反応は残る。後から反応が付くと、見送りの記録は消える(後から付けた方が今の状態)。
    """
    conn.execute("INSERT OR IGNORE INTO item_skips (item_id) VALUES (?)", (item_id,))


def _unskip(conn: sqlite3.Connection, item_id: int) -> None:
    conn.execute("DELETE FROM item_skips WHERE item_id = ?", (item_id,))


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


def record_item_note(
    conn: sqlite3.Connection,
    item_id: int,
    note: str,
    *,
    chat_id: int | None = None,
    message_id: int | None = None,
) -> NoteOutcome:
    """記事への感想を記録する(GH#92)。取り下げた記事への感想は残さない(設計 07 §7)。

    chat_id と message_id は、感想を書いたメッセージ。同じメッセージを記録済みなら repeated を返す
    (GH#193。migration 019 の UNIQUE)。取り下げる前に記録した感想の再配達も、withdrawn ではなく
    repeated にする。どちらかが無ければ、再配達を見分けずに記録する。
    呼び出し側のトランザクションの中で呼ぶ(確認と記録の間に、別の実行が取り下げを記録しない)。
    """
    if (
        conn.execute(
            "SELECT 1 FROM item_notes WHERE chat_id = ? AND message_id = ?", (chat_id, message_id)
        ).fetchone()
        is not None
    ):
        return "repeated"
    if is_withdrawn_item(conn, item_id):
        return "withdrawn"
    conn.execute(
        "INSERT INTO item_notes (item_id, note, chat_id, message_id) VALUES (?, ?, ?, ?)",
        (item_id, note, chat_id, message_id),
    )
    return "recorded"
