"""本番の checkout と本番の DB の見分け(GH#745。設計 01 §10)。

DB の既定の場所はどの checkout から動かしても同じなので、開発用の worktree や clone で CLI を
1 回動かすと、未 merge の migration が本番の DB に当たる。本番のコードは、台帳に自分の知らない
番号があると起動できない。適用してよい checkout かを、migration のランナー(db.py)と doctor #3 が
ここで確かめる。
"""

from __future__ import annotations

import os
import plistlib
import tomllib
from pathlib import Path

from app.config import default_config_dir, resolve_db_path

POLLER_JOB = "com.intel.poller"
LAUNCHD_JOBS = ("com.intel.morning", POLLER_JOB)  # 設計 05 §1


def migration_refusal(repo_dir: Path, db_path: Path) -> str | None:
    """repo_dir の migration を db_path に適用しない理由。適用してよければ None。

    本番の checkout は、配置済みの launchd の plist が指す checkout とする。plist が無い・使えない
    ときは本番の場所が分からないので、開発用と分かる linked worktree だけを止める(初回の
    セットアップと復旧は、launchd に登録する前に DB を作る)。
    """
    checkouts = _launchd_checkouts()
    production_db = _production_db_path()
    # 設定が相対 path なら、起点は launchd がジョブを動かす場所(絶対 path なら base は効かない)
    if not any(_same_file(db_path, base / production_db) for base in checkouts or [Path()]):
        return None
    if any(_same_file(repo_dir, checkout) for checkout in checkouts):
        return None
    if checkouts:
        return (
            f"本番の DB には、launchd の plist が指す checkout({checkouts[0]})からだけ適用する。"
            "開発では DB のコピーで試す(README の「開発」)。"
            "本番の checkout を移したときは plist を作り直す(runbook §1)"
        )
    if os.path.isfile(repo_dir / ".git"):
        return (
            "本番の DB には、linked worktree から適用しない。"
            "開発では DB のコピーで試す(README の「開発」)"
        )
    return None


def _production_db_path() -> Path:
    """launchd の 2 ジョブが使う DB(設定のまま。相対 path もありうる)。

    どちらのジョブも --config-dir を渡さず、既定の設定で動く。

    load_config は使わない。--config-dir で別の設定を渡した起動を、既定の設定の不備で止めないため。
    """
    try:
        text = (default_config_dir() / "config.toml").read_text(encoding="utf-8")
        return resolve_db_path(tomllib.loads(text)["storage"]["db_path"])
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):  # RuntimeError は ~user の解決
        return resolve_db_path(None)


def launchd_search_paths() -> dict[str, str]:
    """配置済みの plist がジョブに渡す PATH(ジョブ名 → PATH。読めないジョブは含まない)。"""
    paths = {}
    for job in LAUNCHD_JOBS:
        try:
            path = _launchd_plist(job)["EnvironmentVariables"]["PATH"]
        except Exception:
            continue
        if isinstance(path, str):
            paths[job] = path
    return paths


def _launchd_plist(job: str) -> dict:
    with (Path.home() / "Library" / "LaunchAgents" / f"{job}.plist").open("rb") as f:
        return plistlib.load(f)


def _launchd_checkouts() -> list[Path]:
    checkouts = []
    for job in LAUNCHD_JOBS:
        try:
            working_dir = _launchd_plist(job)["WorkingDirectory"]
        except Exception:  # 壊れ方で例外の型が変わる。ここで落とすと朝の配信が止まる
            continue
        # 相対 path(実行中の場所で意味が変わる)と、移した後に残った古い場所は手がかりにしない
        if (
            isinstance(working_dir, str)
            and os.path.isabs(working_dir)
            and os.path.isdir(working_dir)
        ):
            checkouts.append(Path(working_dir))
    return checkouts


def _same_file(a: Path, b: Path) -> bool:
    # symlink や大文字小文字の違いがあっても同じものと分かるように、path の文字列では比べない
    try:
        return os.path.samefile(a, b)
    except OSError:
        # どちらかがまだ無い(DB を作る前の doctor)。リンクを解いて名前が同じなら、実在する親まで
        # 遡って比べる
        a, b = Path(os.path.realpath(a)), Path(os.path.realpath(b))
        if a.name != b.name or a.parent == a or b.parent == b:
            return False
        return _same_file(a.parent, b.parent)
