import errno
import fcntl
import io
import logging
import os
import shutil
import sqlite3
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.analysis.profile import load_interest_profile
from app.backup import (
    GENERATIONS,
    STATE_LAST_OK_AT,
    BackupVerificationError,
    _rotate,
    backup_daily,
    record_backup_ok,
    stale_backup_since,
)
from app.config import AnalysisConfig, Config, StorageConfig, load_config
from app.connectors.x_oauth2 import XOAuth2Token, load_token, save_token
from app.db import apply_migrations, connect
from app.delivery.state import get_state

logger = logging.getLogger("test-backup")
EXCLUDED_LOG = "バックアップ置き場をアーカイブから除外"


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    yield conn
    conn.close()


def make_config(tmp_path: Path) -> Config:
    config_dir = tmp_path / "conf"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_text("# config\n", encoding="utf-8")
    (config_dir / ".env").write_text("TELEGRAM_BOT_TOKEN=tok\n", encoding="utf-8")
    return Config(
        config_dir=config_dir,
        storage=StorageConfig(backup_dir=str(tmp_path / "backups")),
    )


def make_prompts(tmp_path: Path) -> Path:
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    (prompts / "analyze-v001.md").write_text("prompt", encoding="utf-8")
    return prompts


def test_backup_creates_600_archive_with_expected_members(conn, tmp_path) -> None:
    config = make_config(tmp_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")

    archive = backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))

    assert archive.exists()
    assert archive.stat().st_mode & 0o777 == 0o600  # secrets 同梱のため 600 強制
    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert "intel.db" in names
    assert "config/config.toml" in names
    assert "config/.env" in names
    assert "prompts/analyze-v001.md" in names


def test_successful_backup_removes_completed_migration_copies(conn, tmp_path, caplog) -> None:
    db_path = tmp_path / "intel.db"
    copies = [db_path.with_name(db_path.name + suffix) for suffix in (".bak", ".bak.retry")]
    for path in copies:
        path.write_bytes(b"old migration copy")
        os.utime(path, ns=(1, 1))

    with caplog.at_level(logging.INFO, logger=logger.name):
        archive = backup_daily(
            conn, make_config(tmp_path), logger, prompts_dir=make_prompts(tmp_path)
        )

    assert archive.exists()
    assert all(not path.exists() for path in copies)
    created = next(record for record in caplog.records if record.getMessage() == "バックアップ作成")
    assert created.extra["removed_copies"] == [path.name for path in copies]


def test_incomplete_migration_preserves_copies(conn, tmp_path) -> None:
    db_path = tmp_path / "intel.db"
    copies = [db_path.with_name(db_path.name + suffix) for suffix in (".bak", ".bak.retry")]
    for path in copies:
        path.write_bytes(b"old migration copy")
        os.utime(path, ns=(1, 1))
    db_path.with_name(db_path.name + ".migrate.incomplete").touch()

    backup_daily(conn, make_config(tmp_path), logger, prompts_dir=make_prompts(tmp_path))

    assert all(path.exists() for path in copies)


def test_copy_updated_after_snapshot_start_is_preserved(conn, tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "intel.db"
    old = db_path.with_name(db_path.name + ".bak")
    recent = db_path.with_name(db_path.name + ".bak.retry")
    old.write_bytes(b"old")
    recent.write_bytes(b"recent")
    os.utime(old, ns=(1, 1))
    snapshot_start = 1_800_000_000_000_000_000
    os.utime(recent, ns=(snapshot_start + 1, snapshot_start + 1))
    monkeypatch.setattr("app.backup.time.time_ns", lambda: snapshot_start)

    backup_daily(conn, make_config(tmp_path), logger, prompts_dir=make_prompts(tmp_path))

    assert not old.exists()
    assert recent.exists()


def test_backup_without_migration_copies_succeeds(conn, tmp_path) -> None:
    db_path = tmp_path / "intel.db"
    db_path.with_name(db_path.name + ".bak").unlink(missing_ok=True)

    archive = backup_daily(conn, make_config(tmp_path), logger, prompts_dir=make_prompts(tmp_path))

    assert archive.exists()


@pytest.mark.parametrize("failure", ["verify", "replace"])
def test_failed_backup_preserves_migration_copies(conn, tmp_path, monkeypatch, failure) -> None:
    db_path = tmp_path / "intel.db"
    copies = [db_path.with_name(db_path.name + suffix) for suffix in (".bak", ".bak.retry")]
    for path in copies:
        path.write_bytes(b"migration copy")
        os.utime(path, ns=(1, 1))
    config = make_config(tmp_path)
    prompts = make_prompts(tmp_path)
    injected = BackupVerificationError("injected") if failure == "verify" else OSError("injected")

    def fail(*args, **kwargs):
        raise injected

    with monkeypatch.context() as patch:
        if failure == "verify":
            patch.setattr("app.backup.verify_backup_archive", fail)
        else:
            patch.setattr("app.backup.os.replace", fail)
        with pytest.raises(type(injected)) as excinfo:
            backup_daily(conn, config, logger, prompts_dir=prompts)

    assert excinfo.value is injected
    assert all(path.read_bytes() == b"migration copy" for path in copies)
    assert not list(config.backup_dir.glob("intel-*.tar.gz"))


def test_copy_deletion_failure_does_not_fail_backup(conn, tmp_path, monkeypatch, caplog) -> None:
    db_path = tmp_path / "intel.db"
    old = db_path.with_name(db_path.name + ".bak")
    retry = db_path.with_name(db_path.name + ".bak.retry")
    retry.write_bytes(b"retry")
    for path in (old, retry):
        os.utime(path, ns=(1, 1))
    original_unlink = Path.unlink

    def fail_old_copy(path, *args, **kwargs):
        if path == old:
            raise PermissionError(errno.EACCES, "injected")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_old_copy)
    with caplog.at_level(logging.WARNING, logger=logger.name):
        archive = backup_daily(
            conn, make_config(tmp_path), logger, prompts_dir=make_prompts(tmp_path)
        )

    assert archive.exists()
    assert old.exists()
    assert not retry.exists()
    assert any(
        record.getMessage() == "マイグレーション退避コピーを削除できない"
        for record in caplog.records
    )


def test_backup_restores_readable_x_oauth2_token(conn, tmp_path) -> None:
    config = make_config(tmp_path)
    token = XOAuth2Token(
        "test-access-token",
        "test-refresh-token",
        "2030-01-01T00:00:00Z",
        "tweet.read users.read bookmark.read like.read offline.access",
    )
    save_token(config.config_dir, token)

    archive = backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))
    restore_dir = tmp_path / "restore"
    restore_dir.mkdir()
    with tarfile.open(archive) as tar:
        assert "config/x-oauth2-token.json" in tar.getnames()
        tar.extractall(path=restore_dir, filter="data")

    assert load_token(restore_dir / "config") == token


@pytest.mark.parametrize("symlink_config", [False, True])
def test_backup_dir_inside_config_is_excluded(
    conn, tmp_path, monkeypatch, caplog, symlink_config
) -> None:
    config = make_config(tmp_path)
    real_config_dir = config.config_dir
    config_dir = real_config_dir
    if symlink_config:
        link = tmp_path / "conf-link"
        link.symlink_to(real_config_dir, target_is_directory=True)
        config_dir = link
    config = Config(
        config_dir=config_dir,
        storage=StorageConfig(backup_dir=str(real_config_dir / "backups")),
    )
    config.backup_dir.mkdir()
    (config.backup_dir / "intel-20260601.tar.gz").write_bytes(b"old generation")
    partials: list[Path] = []
    original_replace = os.replace

    def record_replace(src, dst):
        partials.append(Path(src))
        original_replace(src, dst)

    monkeypatch.setattr(os, "replace", record_replace)
    with caplog.at_level(logging.INFO, logger=logger.name):
        archive = backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))

    assert len(partials) == 1
    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert "config/config.toml" in names
    assert "config/.env" in names
    assert not [
        name for name in names if name == "config/backups" or name.startswith("config/backups/")
    ]
    assert f"config/backups/{partials[0].name}" not in names
    assert "config/backups/intel-20260601.tar.gz" not in names
    assert sum(EXCLUDED_LOG in r.getMessage() for r in caplog.records) == 1


def test_backup_dir_outside_config_keeps_expected_contents(conn, tmp_path, caplog) -> None:
    config = make_config(tmp_path)
    prompts = make_prompts(tmp_path)
    with caplog.at_level(logging.INFO, logger=logger.name):
        archive = backup_daily(conn, config, logger, prompts_dir=prompts)

    with tarfile.open(archive) as tar:
        assert tar.getnames() == [
            "intel.db",
            "config",
            "config/.env",
            "config/config.toml",
            "prompts",
            "prompts/analyze-v001.md",
        ]
        assert tar.extractfile("config/config.toml").read() == b"# config\n"
        assert tar.extractfile("config/.env").read() == b"TELEGRAM_BOT_TOKEN=tok\n"
        assert tar.extractfile("prompts/analyze-v001.md").read() == b"prompt"
    assert not any(EXCLUDED_LOG in r.getMessage() for r in caplog.records)


def test_symlink_to_backup_dir_in_config_is_excluded(conn, tmp_path, caplog) -> None:
    config = make_config(tmp_path)
    config.backup_dir.mkdir()
    (config.config_dir / "backup-link").symlink_to(config.backup_dir, target_is_directory=True)

    with caplog.at_level(logging.INFO, logger=logger.name):
        archive = backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))

    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert "config/config.toml" in names
    assert "config/backup-link" not in names
    assert sum(EXCLUDED_LOG in r.getMessage() for r in caplog.records) == 1


def test_profile_and_prompts_in_backup_dir_are_excluded(conn, tmp_path, caplog) -> None:
    original = make_config(tmp_path)
    original.backup_dir.mkdir()
    profile = original.backup_dir / "interest-profile.md"
    profile.write_text(PROFILE_TEXT, encoding="utf-8")
    prompts = original.backup_dir / "prompts"
    prompts.mkdir()
    (prompts / "analyze-v001.md").write_text("prompt", encoding="utf-8")
    config = Config(
        config_dir=original.config_dir,
        analysis=AnalysisConfig(profile_path=str(profile)),
        storage=original.storage,
    )

    with caplog.at_level(logging.INFO, logger=logger.name):
        archive = backup_daily(conn, config, logger, prompts_dir=prompts)

    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert "config/config.toml" in names
    assert not [name for name in names if name == "prompts" or name.startswith("prompts/")]
    assert not [name for name in names if name == "profile" or name.startswith("profile/")]
    assert sum(EXCLUDED_LOG in r.getMessage() for r in caplog.records) == 1


def test_backup_snapshot_is_consistent_db(conn, tmp_path) -> None:
    config = make_config(tmp_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")

    archive = backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))

    extract_dir = tmp_path / "restore"
    with tarfile.open(archive) as tar:
        tar.extract("intel.db", path=extract_dir, filter="data")
    restored = sqlite3.connect(extract_dir / "intel.db")
    names = {row[0] for row in restored.execute("SELECT name FROM sources")}
    restored.close()
    assert "feed" in names  # backup API で一貫スナップショットが取れている


def test_same_day_rerun_replaces_archive(conn, tmp_path) -> None:
    config = make_config(tmp_path)
    prompts = make_prompts(tmp_path)
    first = backup_daily(conn, config, logger, prompts_dir=prompts)
    second = backup_daily(conn, config, logger, prompts_dir=prompts)
    assert first == second
    archives = list(config.backup_dir.glob("intel-*.tar.gz"))
    assert len(archives) == 1  # 1日1世代(冪等)
    assert not list(config.backup_dir.glob(".*partial*"))  # 一時ファイルが残らない


def test_rotation_keeps_14_generations(conn, tmp_path, monkeypatch) -> None:
    # 当日の世代名は実時計の暦日で決まる。旧世代の直後の日に固定し、年が変わっても
    # 結果が変わらないようにする(GH#210)
    monkeypatch.setattr("app.backup.today_jst", lambda: "2026-06-17")
    config = make_config(tmp_path)
    config.backup_dir.mkdir(parents=True)
    for day in range(1, GENERATIONS + 3):  # 16 世代分の旧ファイル(06-01〜06-16)
        (config.backup_dir / f"intel-202606{day:02d}.tar.gz").write_bytes(b"")

    backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))

    archives = sorted(p.name for p in config.backup_dir.glob("intel-*.tar.gz"))
    # 最古の世代から削除され、当日分(06-17)を含む新しい 14 世代が残る
    assert archives == [f"intel-202606{day:02d}.tar.gz" for day in range(4, 18)]


def test_rotation_ignores_non_daily_archives(conn, tmp_path, monkeypatch) -> None:
    # 置き場に手で置いた intel-*.tar.gz(退避用など)は世代に数えず、消さない。日次の世代は
    # 14 のまま残る。名前順で日次の世代より前に並ぶ名前と後に並ぶ名前の両方を置く(GH#339)
    monkeypatch.setattr("app.backup.today_jst", lambda: "2026-06-17")
    config = make_config(tmp_path)
    config.backup_dir.mkdir(parents=True)
    for day in range(1, GENERATIONS + 3):  # 16 世代分の旧ファイル(06-01〜06-16)
        (config.backup_dir / f"intel-202606{day:02d}.tar.gz").write_bytes(b"")
    kept = ["intel-0-pre-restore.tar.gz", "intel-manual.tar.gz"]
    for name in kept:
        (config.backup_dir / name).write_bytes(b"")

    backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))

    archives = sorted(p.name for p in config.backup_dir.glob("intel-*.tar.gz"))
    assert archives == sorted(kept + [f"intel-202606{day:02d}.tar.gz" for day in range(4, 18)])


def test_rotation_tolerates_archive_removed_after_listing(tmp_path, monkeypatch) -> None:
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    oldest = backup_dir / "intel-20260601.tar.gz"
    for day in range(1, GENERATIONS + 2):
        (backup_dir / f"intel-202606{day:02d}.tar.gz").touch()
    original_unlink = Path.unlink

    def remove_before_unlink(path, missing_ok=False):
        if path == oldest:
            original_unlink(path)
        return original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", remove_before_unlink)
    assert _rotate(backup_dir) == [oldest.name]


def test_backup_follows_symlinked_config_dir(conn, tmp_path) -> None:
    # 設定ディレクトリが symlink(dotfiles の管理など)でも、リンクの 1 件ではなく中身が
    # config/ に入る。中にある symlink は今までどおりリンクのまま入る(GH#279)
    real = make_config(tmp_path).config_dir
    (real / "interest-profile.md").write_text("# profile\n", encoding="utf-8")
    (real / "profile-link.md").symlink_to(real / "interest-profile.md")
    link = tmp_path / "conf-link"
    link.symlink_to(real, target_is_directory=True)
    config = Config(
        config_dir=link,
        storage=StorageConfig(backup_dir=str(tmp_path / "backups")),
    )

    archive = backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))

    with tarfile.open(archive) as tar:
        names = tar.getnames()
        assert tar.getmember("config").isdir()  # 名前は config のまま、リンクではなく実体
        assert tar.getmember("config/profile-link.md").issym()
    assert "config/config.toml" in names
    assert "config/.env" in names
    assert "config/interest-profile.md" in names
    assert "prompts/analyze-v001.md" in names


def test_backup_skips_circular_symlink_config_dir_with_warning(conn, tmp_path, caplog) -> None:
    # 循環する symlink は resolve() が例外を出す(Python 3.12 は RuntimeError)。その dir は
    # 入れずに WARN を残し、DB を含む世代は作る(GH#279)
    loop_a = tmp_path / "loop-a"
    loop_b = tmp_path / "loop-b"
    loop_a.symlink_to(loop_b, target_is_directory=True)
    loop_b.symlink_to(loop_a, target_is_directory=True)
    config = Config(
        config_dir=loop_a,
        storage=StorageConfig(backup_dir=str(tmp_path / "backups")),
    )

    with caplog.at_level(logging.WARNING, logger=logger.name):
        archive = backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))

    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert "intel.db" in names
    assert "prompts/analyze-v001.md" in names
    assert not [n for n in names if n == "config" or n.startswith("config/")]
    assert any(r.levelno == logging.WARNING and "config/" in r.getMessage() for r in caplog.records)


# --- 設定ディレクトリの外の関心プロファイル(GH#199) ---

PROFILE_TEXT = "---\nupdated: 2026-10-01\n---\n# 関心プロファイル\n本文\n"


def test_outside_profile_is_backed_up_and_restorable(conn, tmp_path) -> None:
    # [analysis].profile_path で設定ディレクトリの外に置いたプロファイルも世代に入り、
    # 元のファイルを失っても、復元した config.toml が指す場所へ置けば分析が読める(設計 05 §5)
    profile = tmp_path / "vault" / "my-profile.md"
    profile.parent.mkdir()
    profile.write_text(PROFILE_TEXT, encoding="utf-8")
    config_dir = tmp_path / "conf"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(
        f'[analysis]\nprofile_path = "{profile}"\n\n'
        f'[storage]\nbackup_dir = "{tmp_path / "backups"}"\n',
        encoding="utf-8",
    )
    config = load_config(config_dir)

    archive = backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))
    profile.unlink()  # 元のプロファイルを失った

    restore_dir = tmp_path / "restore"
    with tarfile.open(archive) as tar:
        names = tar.getnames()
        tar.extractall(path=restore_dir, filter="data")
    assert "profile/my-profile.md" in names
    assert "config/config.toml" in names
    restored = load_config(restore_dir / "config")
    shutil.copy2(restore_dir / "profile" / restored.profile_path.name, restored.profile_path)
    assert load_interest_profile(restored.profile_path).updated == "2026-10-01"
    assert restored.profile_path.read_text(encoding="utf-8") == PROFILE_TEXT


def test_profile_inside_config_dir_is_not_added_twice(conn, tmp_path) -> None:
    config = make_config(tmp_path)  # profile_path 未設定 = <config_dir>/interest-profile.md
    (config.config_dir / "interest-profile.md").write_text(PROFILE_TEXT, encoding="utf-8")

    archive = backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))

    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert "config/interest-profile.md" in names
    assert not [n for n in names if n.split("/")[0] == "profile"]  # config/ と二重に入れない


def test_symlinked_profile_in_config_dir_backs_up_its_content(conn, tmp_path) -> None:
    # 設定ディレクトリの中の symlink が外を指すと config/ にはリンクしか残らないので、中身を入れる。
    # 復旧では、読む場所(未設定なら復旧で使う設定ディレクトリの interest-profile.md)の
    # 切れたリンクを profile/ のファイルで置き換えれば読める(設計 05 §5)
    target = tmp_path / "vault" / "real-profile.md"
    target.parent.mkdir()
    target.write_text(PROFILE_TEXT, encoding="utf-8")
    config = make_config(tmp_path)
    (config.config_dir / "interest-profile.md").symlink_to(target)

    archive = backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))
    target.unlink()  # リンクの先を失った

    restore_dir = tmp_path / "restore"
    with tarfile.open(archive) as tar:
        member = tar.getmember("profile/interest-profile.md")  # 読む名前で入る
        assert member.isfile()
        tar.extractall(path=restore_dir, filter="tar")  # config/ の絶対 path のリンクも戻す
    restored = load_config(restore_dir / "config")  # 元と別の設定ディレクトリ(--config-dir)
    assert restored.profile_path.is_symlink()
    restored.profile_path.unlink()
    shutil.copy2(restore_dir / "profile" / "interest-profile.md", restored.profile_path)
    assert load_interest_profile(restored.profile_path).updated == "2026-10-01"


def test_profile_on_real_side_of_symlinked_config_dir_goes_into_config(conn, tmp_path) -> None:
    # 設定ディレクトリ自体が symlink で、profile_path がリンクの先(実体の側)を指していても、
    # 中身は config/ に入る(GH#279 で config/ に実体の中身が入る)。中として扱い、
    # profile/ に二重に入れない(GH#199)
    real = tmp_path / "conf-real"
    real.mkdir()
    (real / "interest-profile.md").write_text(PROFILE_TEXT, encoding="utf-8")
    (real / "config.toml").write_text(
        f'[analysis]\nprofile_path = "{real / "interest-profile.md"}"\n\n'
        f'[storage]\nbackup_dir = "{tmp_path / "backups"}"\n',
        encoding="utf-8",
    )
    link = tmp_path / "conf-link"
    link.symlink_to(real, target_is_directory=True)
    config = load_config(link)

    archive = backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))

    with tarfile.open(archive) as tar:
        names = tar.getnames()
        member = tar.getmember("config/interest-profile.md")
        assert member.isfile()
        assert tar.extractfile(member).read().decode("utf-8") == PROFILE_TEXT
    assert not [n for n in names if n.split("/")[0] == "profile"]


@pytest.mark.parametrize("kind", ["loop", "dangling"])
def test_unresolvable_profile_symlink_is_skipped_with_warning(conn, tmp_path, caplog, kind) -> None:
    # 循環・リンク切れの symlink のプロファイルは入れずに WARN を残し、DB を含む世代は作る
    # (設定ディレクトリの symlink と同じ扱い。GH#279)。Python 3.12 の resolve() は循環で
    # RuntimeError を出す
    config = make_config(tmp_path)
    link = config.config_dir / "interest-profile.md"
    link.symlink_to(link if kind == "loop" else tmp_path / "missing.md")

    with caplog.at_level(logging.WARNING, logger=logger.name):
        archive = backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))

    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert "intel.db" in names
    assert not [n for n in names if n.split("/")[0] == "profile"]
    assert any(
        r.levelno == logging.WARNING and "profile/" in r.getMessage() for r in caplog.records
    )


def test_outside_profile_is_backed_up_when_config_dir_cannot_be_resolved(conn, tmp_path) -> None:
    # 設定ディレクトリが循環する symlink だと config/ は入らない(WARN。GH#279)。外の
    # プロファイルを比べる先が解決できなくても止めずに profile/ に入れ、DB を含む世代は作る
    loop_a = tmp_path / "loop-a"
    loop_b = tmp_path / "loop-b"
    loop_a.symlink_to(loop_b, target_is_directory=True)
    loop_b.symlink_to(loop_a, target_is_directory=True)
    profile = tmp_path / "vault" / "my-profile.md"
    profile.parent.mkdir()
    profile.write_text(PROFILE_TEXT, encoding="utf-8")
    config = Config(
        config_dir=loop_a,
        analysis=AnalysisConfig(profile_path=str(profile)),
        storage=StorageConfig(backup_dir=str(tmp_path / "backups")),
    )

    archive = backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))

    with tarfile.open(archive) as tar:
        names = tar.getnames()
        assert tar.extractfile("profile/my-profile.md").read().decode("utf-8") == PROFILE_TEXT
    assert "intel.db" in names
    assert not [n for n in names if n.split("/")[0] == "config"]


# --- 同日の再実行での当日世代の置き換え(GH#254) ---

TODAY = "2026-06-17"  # 当日の世代名は暦日で決まるので固定する(GH#210)


def _restore(archive: Path, dest: Path) -> tuple[set[str], str]:
    """アーカイブを展開し、戻した DB の rss ソースの名前と config.toml の中身を返す。"""
    with tarfile.open(archive) as tar:
        tar.extractall(path=dest, filter="data")
    restored = sqlite3.connect(dest / "intel.db")
    try:
        # manual ソースは migration が入れる 1 行なので、テストで足した rss だけを見る
        names = {row[0] for row in restored.execute("SELECT name FROM sources WHERE type = 'rss'")}
    finally:
        restored.close()
    return names, (dest / "config" / "config.toml").read_text(encoding="utf-8")


def test_same_day_rerun_archive_restores_updated_db_and_config(conn, tmp_path, monkeypatch) -> None:
    # 収集や設定の修正のあとに同じ日に再実行したら、当日世代は新しい内容で置き換わり、
    # 2 回目のアーカイブから更新した DB と設定を戻せる(古い世代を残したまま返す回帰を検出する)
    monkeypatch.setattr("app.backup.today_jst", lambda: TODAY)
    config = make_config(tmp_path)
    prompts = make_prompts(tmp_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'before')")
    first = backup_daily(conn, config, logger, prompts_dir=prompts)

    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'after')")
    (config.config_dir / "config.toml").write_text("# config v2\n", encoding="utf-8")
    second = backup_daily(conn, config, logger, prompts_dir=prompts)

    assert first == second == config.backup_dir / "intel-20260617.tar.gz"
    assert sorted(p.name for p in config.backup_dir.iterdir()) == [second.name]
    names, config_text = _restore(second, tmp_path / "restore")
    assert names == {"before", "after"}
    assert config_text == "# config v2\n"


@pytest.mark.parametrize("stage", ["create", "replace"])
def test_same_day_rerun_failure_keeps_previous_archive(conn, tmp_path, monkeypatch, stage) -> None:
    # 同じ日の再実行でアーカイブの作成(容量不足など)や置き換えに失敗しても、当日の旧世代は
    # 戻せるまま残り、一時ファイルは片付き、世代の削除には進まない(先に消してから作る形への
    # 回帰を検出する)
    monkeypatch.setattr("app.backup.today_jst", lambda: TODAY)
    config = make_config(tmp_path)
    prompts = make_prompts(tmp_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'before')")
    archive = backup_daily(conn, config, logger, prompts_dir=prompts)
    previous = archive.read_bytes()
    copy = tmp_path / "intel.db.bak"
    copy.write_bytes(b"migration copy")
    os.utime(copy, ns=(1, 1))
    # 世代の削除まで進めば最古の 06-03 が消える数(当日と合わせて GENERATIONS + 1)にしておく
    for day in range(17 - GENERATIONS, 17):
        (config.backup_dir / f"intel-202606{day:02d}.tar.gz").write_bytes(b"")
    before = sorted(p.name for p in config.backup_dir.iterdir())
    assert len(before) == GENERATIONS + 1

    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'after')")
    (config.config_dir / "config.toml").write_text("# config v2\n", encoding="utf-8")
    injected = OSError(errno.ENOSPC if stage == "create" else errno.EIO, "injected")
    seen: set[str] = set()  # 失敗の時点で置き場にあったファイル

    def fail(*args, **kwargs):
        seen.update(p.name for p in config.backup_dir.iterdir())
        raise injected

    with monkeypatch.context() as m:
        if stage == "create":
            m.setattr(tarfile.TarFile, "add", fail)  # 書いている途中で失敗する
        else:
            m.setattr(os, "replace", fail)  # 書き終えて置き換える時に失敗する
        with pytest.raises(OSError) as excinfo:
            backup_daily(conn, config, logger, prompts_dir=prompts)
    assert excinfo.value is injected

    assert seen - set(before)  # 一時ファイルはあった(片付けの確認が空振りしない)
    # 一時ファイルは残らず、世代も消えない
    assert sorted(p.name for p in config.backup_dir.iterdir()) == before
    assert archive.read_bytes() == previous  # 当日の旧世代はそのまま
    assert copy.read_bytes() == b"migration copy"
    names, config_text = _restore(archive, tmp_path / "restore")
    assert names == {"before"}
    assert config_text == "# config\n"


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_invalid_backup_keeps_all_existing_generations(conn, tmp_path, monkeypatch, damage) -> None:
    monkeypatch.setattr("app.backup.today_jst", lambda: TODAY)
    config = make_config(tmp_path)
    prompts = make_prompts(tmp_path)
    archive = backup_daily(conn, config, logger, prompts_dir=prompts)
    copy = tmp_path / "intel.db.bak"
    copy.write_bytes(b"migration copy")
    os.utime(copy, ns=(1, 1))
    for day in range(17 - GENERATIONS, 17):
        (config.backup_dir / f"intel-202606{day:02d}.tar.gz").write_bytes(f"older-{day}".encode())
    before = {path.name: path.read_bytes() for path in config.backup_dir.iterdir()}
    assert len(before) == GENERATIONS + 1

    original_add = tarfile.TarFile.add

    def damage_snapshot(tar, name, arcname=None, *args, **kwargs):
        if arcname == "intel.db":
            if damage == "corrupt":
                payload = b"not a sqlite database"
                info = tarfile.TarInfo("intel.db")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            return None
        return original_add(tar, name, arcname, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(tarfile.TarFile, "add", damage_snapshot)
        with pytest.raises(Exception, match="intel.db"):
            backup_daily(conn, config, logger, prompts_dir=prompts)

    assert {path.name: path.read_bytes() for path in config.backup_dir.iterdir()} == before
    assert not list(config.backup_dir.glob(".*partial*"))
    assert archive.read_bytes() == before[archive.name]
    assert copy.read_bytes() == b"migration copy"


def test_each_backup_uses_a_distinct_private_partial(conn, tmp_path, monkeypatch) -> None:
    config = make_config(tmp_path)
    prompts = make_prompts(tmp_path)
    partials: list[Path] = []
    replace = os.replace

    def record_replace(src, dst):
        partials.append(Path(src))
        assert Path(src).stat().st_mode & 0o777 == 0o600
        assert Path(src).parent == Path(dst).parent == config.backup_dir
        replace(src, dst)

    monkeypatch.setattr(os, "replace", record_replace)
    backup_daily(conn, config, logger, prompts_dir=prompts)
    backup_daily(conn, config, logger, prompts_dir=prompts)

    assert len(partials) == 2
    assert partials[0] != partials[1]


def test_overlapping_backups_wait_before_archive_replacement(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.backup.today_jst", lambda: TODAY)
    first_config = make_config(tmp_path)
    second_config_dir = tmp_path / "second-conf"
    second_config_dir.mkdir()
    (second_config_dir / "config.toml").write_text("# second\n", encoding="utf-8")
    second_config = Config(
        config_dir=second_config_dir,
        storage=StorageConfig(backup_dir=str(first_config.backup_dir)),
    )
    prompts = make_prompts(tmp_path)
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.close()

    first_writing = threading.Event()
    release_first = threading.Event()
    second_finished = threading.Event()
    second_waiting = threading.Event()
    original_add = tarfile.TarFile.add
    original_flock = fcntl.flock

    def pause_first(tar, name, arcname=None, *args, **kwargs):
        if threading.current_thread().name == "first-backup" and arcname == "intel.db":
            first_writing.set()
            assert release_first.wait(5)
        return original_add(tar, name, arcname, *args, **kwargs)

    def record_lock(fd, operation):
        if threading.current_thread().name == "second-backup":
            second_waiting.set()
        return original_flock(fd, operation)

    def run_backup(config):
        threading.current_thread().name = (
            "first-backup" if config is first_config else "second-backup"
        )
        thread_conn = connect(db_path)
        try:
            return backup_daily(thread_conn, config, logger, prompts_dir=prompts)
        finally:
            thread_conn.close()

    monkeypatch.setattr(tarfile.TarFile, "add", pause_first)
    monkeypatch.setattr(fcntl, "flock", record_lock)
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="backup") as pool:
        try:
            first = pool.submit(run_backup, first_config)
            assert first_writing.wait(5)
            partials = list(first_config.backup_dir.glob(".*partial*"))
            assert len(partials) == 1
            second = pool.submit(run_backup, second_config)
            second.add_done_callback(lambda _: second_finished.set())
            assert second_waiting.wait(5)
            assert not second_finished.wait(0.3)
            assert not (first_config.backup_dir / "intel-20260617.tar.gz").exists()
        finally:
            release_first.set()
        assert first.result(timeout=5) == second.result(timeout=5)

    with tarfile.open(first_config.backup_dir / "intel-20260617.tar.gz") as tar:
        assert tar.extractfile("config/config.toml").read() == b"# second\n"


def test_failed_backup_only_removes_its_own_partial(conn, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.backup.today_jst", lambda: TODAY)
    config = make_config(tmp_path)
    prompts = make_prompts(tmp_path)
    archive = backup_daily(conn, config, logger, prompts_dir=prompts)
    previous = archive.read_bytes()
    other_partial = config.backup_dir / ".intel-20260617.tar.gz.partial.other"
    original_add = tarfile.TarFile.add

    def fail_after_other_partial(tar, name, arcname=None, *args, **kwargs):
        if arcname == "intel.db":
            other_partial.write_bytes(b"another execution")
            raise OSError(errno.ENOSPC, "injected")
        return original_add(tar, name, arcname, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(tarfile.TarFile, "add", fail_after_other_partial)
        with pytest.raises(OSError):
            backup_daily(conn, config, logger, prompts_dir=prompts)

    assert other_partial.read_bytes() == b"another execution"
    assert archive.read_bytes() == previous
    assert list(config.backup_dir.glob(".*partial*")) == [other_partial]


def test_backup_removes_stale_partials_while_locked(conn, tmp_path, monkeypatch) -> None:
    config = make_config(tmp_path)
    config.backup_dir.mkdir()
    stale = config.backup_dir / ".intel-20260616.tar.gz.partial.crashed"
    stale.write_bytes(b"unfinished")
    legacy_stale = config.backup_dir / ".intel-20260615.tar.gz.partial"
    legacy_stale.write_bytes(b"old unfinished")
    unrelated = config.backup_dir / ".intel-manual.tar.gz.partial.crashed"
    unrelated.write_bytes(b"keep")
    original_add = tarfile.TarFile.add

    def check_stale_removed(tar, name, arcname=None, *args, **kwargs):
        if arcname == "intel.db":
            assert not stale.exists()
            assert not legacy_stale.exists()
            assert unrelated.exists()
        return original_add(tar, name, arcname, *args, **kwargs)

    monkeypatch.setattr(tarfile.TarFile, "add", check_stale_removed)
    backup_daily(conn, config, logger, prompts_dir=make_prompts(tmp_path))

    assert not stale.exists()
    assert not legacy_stale.exists()
    assert unrelated.read_bytes() == b"keep"


# --- 成功した時刻の記録(GH#751) ---

LAST_OK = datetime(2026, 10, 18, 21, 50, tzinfo=UTC)  # 2026-10-19 06:50 JST


def test_recorded_backup_turns_stale_after_48_hours(conn) -> None:
    record_backup_ok(conn, logger, now=LAST_OK)
    assert get_state(conn, STATE_LAST_OK_AT) == "2026-10-18T21:50:00Z"

    limit = LAST_OK + timedelta(hours=48)
    assert stale_backup_since(conn, limit) is None
    assert stale_backup_since(conn, limit + timedelta(seconds=1)) == "2026-10-19 06:50"

    record_backup_ok(conn, logger, now=limit)  # 次の成功で数え直す
    assert stale_backup_since(conn, limit + timedelta(seconds=1)) is None


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "壊れた値",
        "2026-10-01T00:00:00",  # タイムゾーンが無い
        "0001-01-01T00:00:00+14:00",  # JST に直せない
        "2099-01-01T00:00:00Z",  # 時計が戻った
        b"\xff",  # 文字として読めない
    ],
)
def test_missing_or_broken_record_is_not_stale(conn, value: str | bytes | None) -> None:
    if value is not None:
        conn.execute(
            "INSERT INTO telegram_state (key, value) VALUES (?, CAST(? AS TEXT))",
            (STATE_LAST_OK_AT, value),
        )
    assert stale_backup_since(conn, LAST_OK + timedelta(days=30)) is None


def test_record_failure_is_only_logged(conn, caplog) -> None:
    conn.execute("DROP TABLE telegram_state")
    with caplog.at_level(logging.WARNING):
        record_backup_ok(conn, logger, run_id="01RUNID")
    (record,) = caplog.records
    assert "バックアップが成功した時刻を残せない: OperationalError" in record.getMessage()
    assert (record.run_id, record.stage) == ("01RUNID", "backup")
