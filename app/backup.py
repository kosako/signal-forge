"""日次バックアップ(設計 05 §5)。朝バッチ末尾(purge 後)に実行する。

- SQLite は backup API で一貫スナップショット(WAL 中のファイルコピーは破損リスク)
- 同梱: DB スナップショット / ~/.config/intel/(config.toml・.env・関心プロファイル)/
  prompts/(git 管理だが世代の一貫性のため)/ 設定ディレクトリの外の関心プロファイル
  ([analysis].profile_path で外に置いた場合だけ profile/ に。GH#199)
- tar.gz は 600 を強制(.env の secrets が同梱されるため。doctor #10 が検査)
- 完成した一時アーカイブは読み戻し、gzip・tar・intel.db の整合性を確かめてから置換する。
  doctor #10 も最新世代に同じ検証を行う
- 日次14世代。同日の再実行は当日世代を置換(冪等)。世代に数えて消すのは日次の世代名だけ(GH#339)
- ~/Backups/intel/ をクラウド同期対象外に置く確認は運用(runbook)の責務
"""

from __future__ import annotations

import contextlib
import fcntl
import gzip
import logging
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import time
import zlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.config import Config
from app.db import migration_lock
from app.delivery.state import set_state
from app.jst import JST, today_jst

GENERATIONS = 14
# 最後のバックアップがこれより古ければ、doctor #10 と watchdog(GH#751)が知らせる
STALE_AFTER_HOURS = 48
STATE_LAST_OK_AT = "backup_last_ok_at"  # telegram_state のキー。値は UTC の ISO 8601
# 日次の世代名 intel-YYYYMMDD.tar.gz(backup_daily が作る名前)。世代の削除と doctor #10 が
# 同じ判定を使い、置き場に手で置いた別名の intel-*.tar.gz を世代に数えず、消さない(GH#253・GH#339)
BACKUP_ARCHIVE_NAME = re.compile(r"intel-\d{8}\.tar\.gz")
BACKUP_PARTIAL_NAME = re.compile(r"\.intel-\d{8}\.tar\.gz\.partial(?:\.[a-z0-9_]+)?")
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"


class BackupVerificationError(ValueError):
    """バックアップ世代の検証失敗。メッセージは内容を含まない種類だけにする。"""


def verify_backup_archive(archive: Path) -> None:
    """gzip・tar を最後まで読み、intel.db を一時展開して整合性を検証する。"""
    try:
        with gzip.open(archive, "rb") as stream:
            while stream.read(1024 * 1024):
                pass
        with tarfile.open(archive, "r:gz") as tar:
            try:
                member = tar.getmember("intel.db")
            except KeyError as exc:
                raise BackupVerificationError("intel.db が無い") from exc
            if not member.isfile():
                raise BackupVerificationError("intel.db が通常の file ではない")
            with tempfile.TemporaryDirectory(prefix="intel-backup-verify-") as tmp:
                db_path = Path(tmp) / "intel.db"
                source = tar.extractfile(member)
                if source is None:
                    raise BackupVerificationError("intel.db を読み取れない")
                with source, db_path.open("wb") as target:
                    shutil.copyfileobj(source, target)
                try:
                    with contextlib.closing(
                        sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
                    ) as conn:
                        rows = conn.execute("PRAGMA integrity_check")
                        if rows.fetchone() != ("ok",) or rows.fetchone() is not None:
                            raise BackupVerificationError("intel.db の整合性の検査が通らない")
                except sqlite3.DatabaseError as exc:
                    raise BackupVerificationError("intel.db の整合性の検査が通らない") from exc
    except (OSError, EOFError, tarfile.TarError, zlib.error) as exc:
        raise BackupVerificationError("アーカイブを読み取れない") from exc


def backup_daily(
    conn: sqlite3.Connection,
    config: Config,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    prompts_dir: Path = PROMPTS_DIR,
) -> Path:
    """当日世代の tar.gz を作成し、パスを返す。古い世代は14世代を超えた分を削除。"""
    backup_dir = config.backup_dir  # 置き場の正本は config(既定 ~/Backups/intel。設計 05 §5)
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup_root = backup_dir.resolve()
    # 世代名は JST 日付(朝バッチ・digest_date と同じ暦日。UTC だと朝バッチ時点で1日ずれる)
    stamp = today_jst().replace("-", "")
    archive_path = backup_dir / f"intel-{stamp}.tar.gz"

    with (
        _backup_lock(conn) as db_path,
        migration_lock(db_path) if db_path is not None else contextlib.nullcontext(),
    ):
        # 前回クラッシュの残骸は、ほかの実行が作業中でない状態で片付ける。
        for path in backup_dir.glob(".intel-*.tar.gz.partial*"):
            if BACKUP_PARTIAL_NAME.fullmatch(path.name):
                path.unlink(missing_ok=True)

        with tempfile.TemporaryDirectory(prefix="intel-backup-") as tmp:
            snapshot = Path(tmp) / "intel.db"
            target = sqlite3.connect(snapshot)
            try:
                snapshot_started_ns = time.time_ns()
                conn.backup(target)  # オンラインバックアップ API(一貫スナップショット)
            finally:
                target.close()

            # 同じディレクトリに 0600 で作る。別ボリュームからの置換は EXDEV になりうる。
            fd, partial_name = tempfile.mkstemp(
                prefix=f".{archive_path.name}.partial.", dir=backup_dir
            )
            partial_path = Path(partial_name)
            try:
                with os.fdopen(fd, "wb") as fh, tarfile.open(fileobj=fh, mode="w:gz") as tar:
                    tar.add(snapshot, arcname="intel.db")
                    excluded = _add_dir_if_exists(
                        tar, config.config_dir, "config", logger, backup_root, run_id=run_id
                    )
                    excluded |= _add_profile_if_outside(
                        tar, config, logger, backup_root, run_id=run_id
                    )
                    excluded |= _add_dir_if_exists(
                        tar, prompts_dir, "prompts", logger, backup_root, run_id=run_id
                    )
                    if excluded:
                        logger.info(
                            "バックアップ置き場をアーカイブから除外",
                            extra={"run_id": run_id, "stage": "backup"},
                        )
                verify_backup_archive(partial_path)
                os.replace(partial_path, archive_path)  # 当日再実行は置換(冪等)
            except BaseException:
                partial_path.unlink(missing_ok=True)
                raise

        removed = _rotate(backup_dir)
        removed_copies = _remove_migration_copies(db_path, snapshot_started_ns, logger, run_id)
    logger.info(
        "バックアップ作成",
        extra={
            "run_id": run_id,
            "stage": "backup",
            "extra": {
                "archive": archive_path.name,
                "rotated_out": removed,
                "removed_copies": removed_copies,
            },
        },
    )
    return archive_path


def record_backup_ok(
    conn: sqlite3.Connection,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    now: datetime | None = None,
) -> None:
    """backup 段が成功した時刻を、watchdog のために残す(GH#751)。

    poller に置き場の file を読ませないよう、DB に残す。残せなくてもバックアップはできているので、
    段の失敗にはしない。続けて残せなければ、watchdog が古い時刻のまま知らせる。
    """
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    try:
        set_state(conn, STATE_LAST_OK_AT, moment.isoformat().replace("+00:00", "Z"))
    except sqlite3.Error as e:
        logger.warning(
            f"バックアップが成功した時刻を残せない: {type(e).__name__}",
            extra={"run_id": run_id, "stage": "backup"},
        )


def stale_backup_since(conn: sqlite3.Connection, now: datetime) -> str | None:
    """最後の成功が STALE_AFTER_HOURS より古ければ、その日時(JST)。そうでなければ None。

    記録が無い・読めないときも None(配備の直後。壊れた値は、次に成功したときに置き換わる)。
    DB そのもののエラーは、watchdog のほかの読み取りと同じく呼び出し側に投げる。
    """
    # 文字として読めない値は、TEXT のまま取り出すと DB の恒久的なエラーになり、poller が落ちる
    row = conn.execute(
        "SELECT CAST(value AS BLOB) FROM telegram_state WHERE key = ?", (STATE_LAST_OK_AT,)
    ).fetchone()
    if row is None:
        return None
    try:
        last_ok = datetime.fromisoformat(row[0].decode())
        if now - last_ok <= timedelta(hours=STALE_AFTER_HOURS):
            return None
        return last_ok.astimezone(JST).strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError, OverflowError):  # TypeError はタイムゾーンの無い値との比較
        return None


@contextlib.contextmanager
def _backup_lock(conn: sqlite3.Connection) -> Iterator[Path | None]:
    """同じ DB のバックアップを、世代整理の完了まで直列化する。"""
    db_file = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
    if not db_file:  # メモリ DB は別プロセスと共有されない
        yield None
        return
    db_path = Path(db_file)
    lock_path = db_path.with_name(db_path.name + ".backup.lock")
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield db_path
    finally:
        os.close(fd)  # close で flock は解放される


def _remove_migration_copies(
    db_path: Path | None, snapshot_started_ns: int, logger: logging.Logger, run_id: str | None
) -> list[str]:
    if db_path is None:
        return []
    marker = db_path.with_name(db_path.name + ".migrate.incomplete")
    try:
        marker_present = marker.exists()
    except OSError as exc:
        logger.warning(
            "マイグレーション完了印を読み取れない",
            extra={
                "run_id": run_id,
                "stage": "backup",
                "extra": {"marker": marker.name, "error_type": type(exc).__name__},
            },
        )
        return []
    if marker_present:
        return []
    removed = []
    for suffix in (".bak", ".bak.retry"):
        path = db_path.with_name(db_path.name + suffix)
        try:
            if path.stat().st_mtime_ns >= snapshot_started_ns:
                continue
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning(
                "マイグレーション退避コピーを削除できない",
                extra={
                    "run_id": run_id,
                    "stage": "backup",
                    "extra": {"copy": path.name, "error_type": type(exc).__name__},
                },
            )
        else:
            removed.append(path.name)
    return removed


def _add_dir_if_exists(
    tar: tarfile.TarFile,
    directory: Path,
    arcname: str,
    logger: logging.Logger,
    backup_root: Path,
    *,
    run_id: str | None,
) -> bool:
    # config_dir / prompts が無い環境(セットアップ前・テスト)は黙って skip せず
    # tar に含めない事実だけが残る(復旧時に気付ける)。存在すれば再帰追加
    if directory.is_symlink():
        # tarfile は既定で symlink をたどらず、リンクの 1 件だけが入って中身が残らない。
        # 実体を解決してから中身を入れる(arcname はそのまま。中の symlink はリンクのまま。GH#279)。
        # 循環・リンク切れで解決できなければ、その dir は入れずに WARN を残し、DB を含む世代は
        # 作る(resolve() は循環で Python 3.12 は RuntimeError、3.13 以降は OSError を出す)
        try:
            directory = directory.resolve(strict=True)
        except (OSError, RuntimeError) as e:
            logger.warning(
                f"symlink を解決できず {arcname}/ をバックアップに入れない: {type(e).__name__}",
                extra={"run_id": run_id, "stage": "backup"},
            )
            return False
    if directory.is_dir():
        excluded = False

        def exclude_backup(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
            nonlocal excluded
            source = directory / Path(info.name).relative_to(arcname)
            try:
                resolved = source.resolve()
            except (OSError, RuntimeError):
                # 解決できない配下の symlink は、従来どおりリンクのまま残す。
                return info
            if resolved.is_relative_to(backup_root):
                excluded = True
                return None
            return info

        tar.add(directory, arcname=arcname, filter=exclude_backup)
        return excluded
    return False


def _add_profile_if_outside(
    tar: tarfile.TarFile,
    config: Config,
    logger: logging.Logger,
    backup_root: Path,
    *,
    run_id: str | None,
) -> bool:
    # 関心プロファイルは分析・深掘り・返事が読む正本で、欠落すると止まる(設計 03 §4)。
    # [analysis].profile_path で設定ディレクトリの外に置くと config/ に入らないので、
    # 実際に読むファイルを profile/<読む名前> に別に入れる(GH#199)。中にあれば config/ に
    # 入っているので二重に入れない(設定ディレクトリ自体が symlink でも config/ には実体の
    # 中身が入るので、実体の側を指す profile_path も中として扱う。GH#279)。中の symlink が
    # 外を指す場合は config/ にリンクしか残らないので、解決した先で中か外かを決め、中身を入れる。
    # 無ければ入れない
    profile = config.profile_path
    if profile.is_symlink():
        # 循環・リンク切れで解決できなければ入れずに WARN を残し、DB を含む世代は作る
        # (_add_dir_if_exists と同じ扱い。resolve() は循環で Python 3.12 は RuntimeError を出す)
        try:
            profile = profile.resolve(strict=True)
        except (OSError, RuntimeError) as e:
            logger.warning(
                f"symlink を解決できず関心プロファイルを profile/ に入れない: {type(e).__name__}",
                extra={"run_id": run_id, "stage": "backup"},
            )
            return False
    if not profile.is_file():
        return False
    profile = profile.resolve()  # 親の dir の symlink も解決してから設定ディレクトリと比べる
    if profile.is_relative_to(backup_root):
        return True
    try:
        config_dir = config.config_dir.resolve(strict=True)
    except (OSError, RuntimeError):
        # 解決できない設定ディレクトリは config/ に入らない(GH#279)ので、外として扱う
        config_dir = None
    if config_dir is not None and profile.is_relative_to(config_dir):
        return False
    tar.add(profile, arcname=f"profile/{config.profile_path.name}")
    return False


def _rotate(backup_dir: Path) -> list[str]:
    # 日次の世代だけを数えて消す。名前が日付なので名前順 = 古い順
    archives = sorted(
        p for p in backup_dir.glob("intel-*.tar.gz") if BACKUP_ARCHIVE_NAME.fullmatch(p.name)
    )
    excess = archives[:-GENERATIONS] if len(archives) > GENERATIONS else []
    for path in excess:
        path.unlink(missing_ok=True)
    return [p.name for p in excess]
