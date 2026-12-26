"""DB の隣の file を使う、待たないロック(同じ DB を使う実行を 1 つに絞る)。

深掘り(app.deepdive)と記事の和訳(app.item_translation)が使う。
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path


def main_db_file(conn: sqlite3.Connection) -> Path | None:
    """この接続が開いている DB のファイル(メモリ上の DB は None)。"""
    for _seq, name, file in conn.execute("PRAGMA database_list").fetchall():
        if name == "main":
            return Path(file) if file else None
    return None


@contextlib.contextmanager
def db_side_lock(
    conn: sqlite3.Connection, suffix: str, *, holder: str | None = None
) -> Iterator[bool]:
    """DB の隣の `<DB><suffix>` に flock を待たずに取る。取れたら True。メモリ上の DB は True。

    holder があれば、持つ間だけその文字列を file に書き、放す前に消す(持ち主の種類。dig.lock)。
    """
    db_file = main_db_file(conn)
    if db_file is None:
        yield True
        return
    lock_path = db_file.with_name(db_file.name + suffix)
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        if acquired and holder is not None:
            os.ftruncate(fd, 0)
            os.pwrite(fd, holder.encode("ascii"), 0)
        try:
            yield acquired
        finally:
            if acquired and holder is not None:
                os.ftruncate(fd, 0)
    finally:
        os.close(fd)  # close で flock は解放される
