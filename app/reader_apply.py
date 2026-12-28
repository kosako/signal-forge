"""外のアプリの操作をまとめて受け取る(`intel reader apply`。GH#824・設計 07 §11・ADR 0008)。

- 操作ごとに 1 つのトランザクションで、書き込みと結果(reader_operations)を一緒に確定する。途中で
  止まっても、同じ入力をもう一度渡せば、済んだ操作は前の結果が返り、残りが進む
- 頼める相手は、呼んだ時点の `intel reader list` に出る記事だけ
- 受け付けてよいかの判定と記録は、Telegram のボタンと同じ関数を使う
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import NamedTuple

from app.config import Config
from app.dig_take import mark_read
from app.item_feedback import mark_useful
from app.item_keep import mark_kept
from app.jst import JST
from app.reader_list import not_listed

VERSION = 1
_OPERATION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ARTICLE = re.compile(r"article:([1-9][0-9]{0,17})")


class Operation(NamedTuple):
    """操作 1 件。invalid は、実行する前に分かった断る理由。"""

    id: str
    kind: str
    target: str
    invalid: str | None = None


def _useful(conn: sqlite3.Connection, item_id: int, day: str) -> str | None:
    return None if mark_useful(conn, item_id) else "not_delivered"


def _keep(conn: sqlite3.Connection, item_id: int, day: str) -> None:
    mark_kept(conn, item_id, True)


def _unkeep(conn: sqlite3.Connection, item_id: int, day: str) -> None:
    mark_kept(conn, item_id, False)


def _read(conn: sqlite3.Connection, item_id: int, day: str) -> None:
    mark_read(conn, item_id, True, day)


def _unread(conn: sqlite3.Connection, item_id: int, day: str) -> None:
    mark_read(conn, item_id, False, day)


# 操作の種類 → 実行する関数。断るなら理由を返す。day は今日の日付(JST)
_ACTIONS: dict[str, Callable[[sqlite3.Connection, int, str], str | None]] = {
    "useful": _useful,
    "keep": _keep,
    "unkeep": _unkeep,
    "read": _read,
    "unread": _unread,
}


def parse_operations(text: str) -> list[Operation]:
    """入力の JSON。全体の形か操作の id が違えば ValueError(1 件も実行しない)。"""
    try:
        data = json.loads(text, parse_constant=_no_constant, parse_int=_small_int)
    except RecursionError:
        raise ValueError("入れ子が深すぎる") from None
    if not isinstance(data, dict) or data.keys() != {"version", "operations"}:
        raise ValueError("version と operations の組ではない")
    if type(data["version"]) is not int or data["version"] != VERSION:
        raise ValueError(f"version が {VERSION} ではない")
    if not isinstance(data["operations"], list):
        raise ValueError("operations が配列ではない")
    return [_operation(number, raw) for number, raw in enumerate(data["operations"], start=1)]


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} は JSON の値ではない")


def _small_int(digits: str) -> int | None:
    """長い整数は値にしない(桁の多い整数の変換は ValueError になり、ほかの操作まで断ってしまう)。"""
    return int(digits) if len(digits) < 20 else None


def _operation(number: int, raw: object) -> Operation:
    operation_id = raw.get("id") if isinstance(raw, dict) else None
    if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
        raise ValueError(f"{number} 件目の id が、英数字と _ - の 64 字までの文字列ではない")
    kind, target = raw.get("kind"), raw.get("target")
    if not isinstance(kind, str) or kind not in _ACTIONS:
        return Operation(operation_id, "", "", "unknown_kind")
    # 知らない項目を無視すると、相手は伝わったと思う。値ごと断る
    if (
        raw.keys() != {"id", "kind", "target"}
        or not isinstance(target, str)
        or not _ARTICLE.fullmatch(target)
    ):
        return Operation(operation_id, kind, "", "invalid")
    return Operation(operation_id, kind, target)


def reader_apply(
    conn: sqlite3.Connection,
    config: Config,
    operations: list[Operation],
    *,
    now: datetime | None = None,
) -> dict:
    """操作を順に実行し、1 件ずつの結果を、受け取った順に返す。"""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    targets = [operation.target for operation in operations]
    unlisted = not_listed(conn, config, targets, now=moment)
    day = moment.astimezone(JST).date().isoformat()
    return {
        "version": VERSION,
        "results": [
            _result(operation.id, _apply(conn, operation, unlisted, day))
            for operation in operations
        ],
    }


def _result(operation_id: str, refused: str | None) -> dict:
    return {
        "id": operation_id,
        "status": "accepted" if refused is None else "refused",
        "reason": refused,
    }


def _apply(
    conn: sqlite3.Connection, operation: Operation, unlisted: dict[str, str], day: str
) -> str | None:
    """1 件を実行して結果を残す。断ったなら、その理由を返す。

    同じ id の結果があれば、中身を見ずにそれを返す。無くて形が違う操作は、断るだけで残さない。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        done = conn.execute(
            "SELECT refused_reason FROM reader_operations WHERE operation_id = ?", (operation.id,)
        ).fetchone()
        if done is not None:
            refused = done["refused_reason"]
        elif operation.invalid is not None:
            refused = operation.invalid
        else:
            refused = unlisted.get(operation.target)
            if refused is None:
                item_id = int(operation.target.removeprefix("article:"))
                refused = _ACTIONS[operation.kind](conn, item_id, day)
            conn.execute(
                "INSERT INTO reader_operations (operation_id, kind, refused_reason)"
                " VALUES (?, ?, ?)",
                (operation.id, operation.kind, refused),
            )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return refused
