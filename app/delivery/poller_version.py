"""動いている受信デーモンのコードの版(GH#749。設計 05 §1.2)。

poller は起動したときのコードを持ち続ける。朝バッチと子は起動のたびに新しいコードを読むので、
`git pull` の後に poller を入れ直し忘れると、poller だけが古い版のまま、エラーも出さずに動く。
起動時にコードの指紋を残し、doctor #8 と朝の知らせが、今の checkout の指紋と比べる。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.db import is_transient_db_error
from app.delivery.state import get_state, set_state
from app.jst import JST

REPO_DIR = Path(__file__).resolve().parents[2]
POLLER_START_KEY = "poller_start"


@dataclass(frozen=True)
class PollerStart:
    started_at: datetime
    repo_dir: Path
    code: str | None  # 計算できなければ None(版を比べない)


def code_fingerprint(repo_dir: Path) -> str | None:
    """poller の入れ直しが要るファイルの指紋。読めないファイルがあれば None。

    commit の hash を使わないのは、文書や test だけの更新で変わらないようにするため。prompts/ は
    使うたびに読むので、入れ直しが要らない。
    """
    digest = hashlib.sha256()
    try:
        for path in sorted(
            [
                *(repo_dir / "app").rglob("*.py"),
                *(repo_dir / "migrations").glob("*.sql"),
                repo_dir / "uv.lock",
            ]
        ):
            content = path.read_bytes()
            name = path.relative_to(repo_dir).as_posix()
            digest.update(f"{name}\0{len(content)}\0".encode())
            digest.update(content)
    except OSError:
        return None
    return digest.hexdigest()


def current_start() -> PollerStart:
    """この process の版。コードの読み込みが進む前に呼ぶ。

    読み込みの途中で pull されても、古い方の指紋が残り、入れ直しを案内できるようにするため。
    """
    return PollerStart(datetime.now(UTC), REPO_DIR, code_fingerprint(REPO_DIR))


def record_start(conn: sqlite3.Connection, start: PollerStart, logger: logging.Logger) -> bool:
    """版を残せたかを返す。ロック競合なら False(呼び出し側が次の周期に試し直す)。

    前の poller の記録が残ると、入れ直した後も「古い版のまま」と知らせ続ける。
    """
    value = json.dumps(
        {
            "started_at": start.started_at.isoformat(),
            "repo_dir": str(start.repo_dir),
            "code": start.code,
        }
    )
    try:
        set_state(conn, POLLER_START_KEY, value)
    except sqlite3.OperationalError as e:
        if not is_transient_db_error(e):
            raise
        logger.warning(f"poller の版を記録できない: {e}", extra={"stage": "poll"})
        return False
    return True


def outdated_since(conn: sqlite3.Connection) -> str | None:
    """poller のコードが今の checkout と違えば、その poller の起動の日時(JST)。

    判定できないときは None: 記録が無い・読めない、記録した checkout と違う所で動いている、
    指紋を計算できない。
    """
    recorded = get_state(conn, POLLER_START_KEY)
    if recorded is None:
        return None
    try:
        value = json.loads(recorded)
        started_at = datetime.fromisoformat(value["started_at"]).astimezone(JST)
        code = value["code"]
        if not os.path.samefile(value["repo_dir"], REPO_DIR):
            return None
    except Exception:  # 壊れた記録と、移した後の古い場所。次の起動で書き直される
        return None
    current = code_fingerprint(REPO_DIR)
    if code is None or current is None or code == current:
        return None
    return started_at.strftime("%m-%d %H:%M")
