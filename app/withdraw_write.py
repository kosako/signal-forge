"""取り下げの対象の文を DB から消し、取り下げを記録する(`intel withdraw --write`。GH#768)。

消すと戻せないので、人に見せた報告を DB から作り直し、1 文字でも違えば何も書かない。呼び出す側は、
ほかの処理が動いていないことを app.db_lock.db_alone で確認する。手順は設計 01 §6。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import NamedTuple

from app.focus import dismiss_topic
from app.withdraw import (
    LINKED_COLUMNS,
    OPEN_WORK,
    TEXT_COLUMNS,
    Change,
    Targets,
    find_targets,
    mixed_rows,
    report,
    text_rows,
)

# OPEN_WORK の行に書く値。話題は dismiss_topic で外す
_CLOSED = {
    "items": "status = 'skipped', skip_reason = 'withdrawn'",
    "dig_queue": "status = CASE status WHEN 'queued' THEN 'passed' ELSE status END,"
    " now_requested_at = NULL, now_started_at = NULL,"
    " updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')",
    "dig_outside_requests": "status = 'failed', failure = 'withdrawn',"
    " finished_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')",
    "news_investigations": "status = 'failed', failure = 'withdrawn',"
    " finished_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')",
    # 証拠が無ければ、「↩️ 戻す」を押しても重みが 0 のままで、LLM にも名前を渡さない
    "focus_evidence": "topic_id = NULL",
}


class ReportChanged(Exception):
    """見せた後に、対象か、消える文が変わった。"""


class UnsentDigest(Exception):
    """送り終えていない配信の本文を読めない。残した文が、後でヘッダに載って届く。"""


class Written(NamedTuple):
    rows: dict[str, int]  # 文を消した行の数(table ごと。0 の table は入れない)
    unreadable: list[str]  # 対象の文を消せずに残した配信の日付
    unrecorded: list[str]  # 記録できなかった投稿(Targets.unrecorded)


def write_withdraw(
    conn: sqlite3.Connection,
    shown: str,
    now: datetime,
    refs: Sequence[str],
    item_ids: Sequence[int] = (),
    investigation_ids: Sequence[int] = (),
    weeks: Sequence[str] = (),
) -> Written:
    """取り下げを記録し、終わっていない仕事を閉じ、文を消す。1 つのトランザクションで行う。

    shown は、同じ引数の render_withdraw が返し、人が読んだ報告。DB から作り直した報告と違えば
    ReportChanged にして、何も書かない。本文を読めない配信は、送り終えたものだけを残して書く。
    """
    # 空いた所を 0 で上書きする。DB の file をページごとコピーするバックアップに、消した文を残さない
    conn.execute("PRAGMA secure_delete = ON")
    conn.execute("BEGIN IMMEDIATE")
    try:
        targets = find_targets(conn, refs, item_ids, investigation_ids, weeks)
        if report(conn, targets) != shown:
            raise ReportChanged
        mixed = mixed_rows(conn, targets)
        if unsent := _unsent(conn, mixed.unreadable):
            raise UnsentDigest(", ".join(unsent))
        rows = text_rows(conn, targets, mixed.changes)
        _record(conn, targets)
        _erase(conn, targets, mixed.changes)
        _close(conn, targets, now)
        # 話題を証拠から外したので、対象は選び直さない
        again = mixed_rows(conn, targets)
        left = text_rows(conn, targets, again.changes)
        if any(left.values()) or again.unreadable != mixed.unreadable:
            raise RuntimeError(f"文が残った: {left} {again.unreadable}")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return Written(
        {table: count for table, count in rows.items() if count},
        mixed.unreadable,
        targets.unrecorded,
    )


def _unsent(conn: sqlite3.Connection, dates: Sequence[str]) -> list[str]:
    rows = conn.execute(
        "SELECT digest_date FROM digests WHERE delivery_status <> 'sent'"
        " AND digest_date IN (SELECT value FROM json_each(?)) ORDER BY digest_date",
        (json.dumps(dates),),
    )
    return [row["digest_date"] for row in rows]


def _record(conn: sqlite3.Connection, targets: Targets) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO withdrawals (kind, ref_id) VALUES (?, ?)",
        [("item", item) for item in targets.items + targets.linked]
        + [("investigation", investigation) for investigation in targets.investigations],
    )


def _erase(conn: sqlite3.Connection, targets: Targets, changes: Iterable[Change]) -> None:
    for table, (scope, columns) in TEXT_COLUMNS.items():
        _clear(conn, table, scope, columns, targets)
    _clear(conn, "items", *LINKED_COLUMNS, targets)
    for change in changes:
        values = ", ".join(f"{column} = ?" for column in change.values)
        conn.execute(
            f"UPDATE {change.table} SET {values} WHERE id = ?", (*change.values.values(), change.id)
        )


def _clear(
    conn: sqlite3.Connection, table: str, scope: str, columns: Iterable[str], targets: Targets
) -> None:
    required = {
        row["name"]
        for row in conn.execute("SELECT * FROM pragma_table_info(?)", (table,))
        if row["notnull"]
    }
    values = ", ".join(c + (" = ''" if c in required else " = NULL") for c in columns)
    conn.execute(f"UPDATE {table} SET {values} WHERE {scope}", targets.params())


def _close(conn: sqlite3.Connection, targets: Targets, now: datetime) -> None:
    for table, values in _CLOSED.items():
        conn.execute(f"UPDATE {table} SET {values} WHERE {OPEN_WORK[table]}", targets.params())
    for topic in targets.topics:
        dismiss_topic(conn, topic, now)
