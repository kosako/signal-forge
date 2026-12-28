"""DB の隣の file を使うロック。

- 同じ DB を使う実行を 1 つに絞る、待たないロック(db_side_lock)。深掘り(app.deepdive)と
  記事の和訳(app.item_translation)が使う
- DB に書く処理が動いている間に持つ共有ロック(db_in_use)と、DB から文を消す側が取る
  排他ロック(db_alone)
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


_USE_LOCK_SUFFIX = ".use.lock"


@contextlib.contextmanager
def db_in_use(conn: sqlite3.Connection) -> Iterator[None]:
    """DB に書く処理が、動いている間ずっと持つ共有ロック。処理どうしは同時に持てる。

    処理は読んだ文をメモリに持ち、LLM や送信を待った後に書く。DB から文を消す側は、db_alone で
    動いている処理が無いことを確認し、消した文が後から書き戻されないようにする。消している間に
    始まった処理は、ここで終わりを待つ(消すのは 1 つのトランザクションなので、すぐ終わる)。
    """
    db_file = main_db_file(conn)
    if db_file is None:  # メモリ上の DB は、ほかの処理と共有しない
        yield
        return
    fd = os.open(
        db_file.with_name(db_file.name + _USE_LOCK_SUFFIX), os.O_WRONLY | os.O_CREAT, 0o600
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def db_alone(conn: sqlite3.Connection) -> contextlib.AbstractContextManager[bool]:
    """ほかに db_in_use を持つ処理が無ければ True。待たずに答え、持つ間は、新しい処理を待たせる。"""
    return db_side_lock(conn, _USE_LOCK_SUFFIX)
