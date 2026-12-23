"""動いている受信デーモンのコードの版(GH#749。設計 05 §1.2)。

poller は起動したときのコードを持ち続ける。朝バッチと子は起動のたびに新しいコードを読むので、
`git pull` の後に poller を入れ直し忘れると、poller だけが古い版のまま、エラーも出さずに動く。
起動時にコードの指紋を残し、doctor #8 と朝の知らせが、今の checkout の指紋と比べる。

cli.py が最初に読むので、ここでは標準ライブラリだけを読み込む。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

REPO_DIR = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class PollerStart:
    started_at: datetime
    repo_dir: Path
    code: str | None  # 計算できなければ None(版を比べない)


def poller_lock_path(db_path: Path) -> Path:
    return db_path.with_name("poller.lock")


def _files(folder: Path, suffix: str) -> list[Path]:
    """folder の下の、名前が suffix で終わるファイル。読めないフォルダがあれば OSError。

    rglob は読めないフォルダを飛ばして続けるので使わない(一部だけの指紋になる)。
    """

    def fail(error: OSError) -> None:
        raise error

    return [
        Path(parent, name)
        for parent, _, names in os.walk(folder, onerror=fail)
        for name in names
        if name.endswith(suffix)
    ]


def code_fingerprint(repo_dir: Path) -> str | None:
    """poller の入れ直しが要るファイルの指紋。読めないファイルやフォルダがあれば None。

    commit の hash を使わないのは、文書や test だけの更新で変わらないようにするため。prompts/ は
    使うたびに読むので、入れ直しが要らない。
    """
    digest = hashlib.sha256()
    try:
        paths = [
            *_files(repo_dir / "app", ".py"),
            *_files(repo_dir / "migrations", ".sql"),
            repo_dir / "uv.lock",
        ]
        for path in sorted(paths):
            content = path.read_bytes()
            digest.update(os.fsencode(path.relative_to(repo_dir)))
            digest.update(f"\0{len(content)}\0".encode())
            digest.update(content)
    except OSError:
        return None
    return digest.hexdigest()


def current_start() -> PollerStart:
    """この process の版。app のほかの module を読み込む前に呼ぶ。

    読み込みの途中で pull されても、古い方の指紋が残り、入れ直しを案内できるようにするため。
    """
    return PollerStart(datetime.now(UTC), REPO_DIR, code_fingerprint(REPO_DIR))


def record_start(lock: TextIO, db_path: Path, start: PollerStart) -> None:
    """poller.lock に版を残す。lock を取った直後に呼ぶ。

    DB に置かないのは、ロック競合で書けない間、前の poller の記録が残るため。その間は、
    入れ直した後も「古いコードのまま」と知らせてしまう。
    """
    # 設定や symlink の誤りで、DB・WAL・バックアップなどを指していても消さない
    if os.pread(lock.fileno(), 1, 0) not in (b"", b"{"):
        raise OSError(f"{lock.name} に版の記録でない中身がある")
    if db_path.exists() and os.path.samestat(os.fstat(lock.fileno()), db_path.stat()):
        raise OSError(f"{lock.name} が DB と同じファイル")
    lock.seek(0)
    lock.truncate()
    json.dump(
        {
            "started_at": start.started_at.isoformat(),
            "repo_dir": str(start.repo_dir),
            "code": start.code,
        },
        lock,
    )
    lock.flush()


def outdated_since(db_path: Path) -> str | None:
    """poller のコードが今の checkout と違えば、その poller の起動の日時(JST)。

    判定できないときは None: 記録が無い・読めない、記録した checkout と違う所で動いている、
    指紋を計算できない。
    """
    from app.jst import JST

    try:
        with poller_lock_path(db_path).open("rb") as lock:
            value = json.loads(lock.read(4096))  # 誤って DB を指していても、全部は読まない
        started_at = datetime.fromisoformat(value["started_at"]).astimezone(JST)
        code = value["code"]
        if not os.path.samefile(value["repo_dir"], REPO_DIR):
            return None
    except Exception:  # 記録の前・書いている途中・壊れた記録・移した後の古い場所
        return None
    current = code_fingerprint(REPO_DIR)
    if not (isinstance(code, str) and re.fullmatch("[0-9a-f]{64}", code)):
        return None
    if current is None or code == current:
        return None
    return started_at.strftime("%m-%d %H:%M")
