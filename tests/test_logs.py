import json
import logging
import os
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

import pytest

from app import logs
from app.logs import BACKUP_DAYS, setup_logging, stage_logger


def read_lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_json_lines_format_with_context(tmp_path: Path) -> None:
    logger = setup_logging(tmp_path, "morning.log")
    log = stage_logger(logger, run_id="01TEST", stage="collect", source_id=3)
    log.info("fetched", extra={"extra": {"items": 12}})
    logging.shutdown()

    (line,) = read_lines(tmp_path / "morning.log")
    assert line["level"] == "INFO"
    assert line["run_id"] == "01TEST"
    assert line["stage"] == "collect"
    assert line["source_id"] == 3
    assert line["item_id"] is None
    assert line["msg"] == "fetched"
    assert line["extra"] == {"items": 12}
    assert "T" in line["ts"]  # ISO 8601


def test_rotation_is_daily_14_generations(tmp_path: Path) -> None:
    logger = setup_logging(tmp_path, "morning.log")
    (handler,) = logger.handlers
    assert isinstance(handler, TimedRotatingFileHandler)
    assert handler.when == "MIDNIGHT"
    assert handler.backupCount == BACKUP_DAYS == 14


def test_setup_twice_does_not_duplicate_handlers(tmp_path: Path) -> None:
    setup_logging(tmp_path, "morning.log")
    logger = setup_logging(tmp_path, "morning.log")
    assert len(logger.handlers) == 1
    logger.info("once")
    logging.shutdown()
    assert len(read_lines(tmp_path / "morning.log")) == 1


def test_log_directory_file_and_rotation_are_private(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    logger = setup_logging(log_dir, "morning.log")
    logger.info("before")
    (handler,) = logger.handlers
    assert log_dir.stat().st_mode & 0o777 == 0o700
    assert (log_dir / "morning.log").stat().st_mode & 0o777 == 0o600
    handler.doRollover()
    logger.info("after")
    rotated = list(log_dir.glob("morning.log.*"))
    assert len(rotated) == 1
    assert rotated[0].stat().st_mode & 0o777 == 0o600
    assert (log_dir / "morning.log").stat().st_mode & 0o777 == 0o600
    logging.shutdown()


def test_setup_restricts_existing_log_directory_and_file(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir(mode=0o755)
    log_file = log_dir / "morning.log"
    log_file.write_text("old\n", encoding="utf-8")
    log_file.chmod(0o644)
    logger = setup_logging(log_dir, "morning.log")
    logger.info("new")
    assert log_dir.stat().st_mode & 0o777 == 0o700
    assert log_file.stat().st_mode & 0o777 == 0o600
    logging.shutdown()


def test_logging_continues_when_chmod_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "morning.log"
    log_file.touch(mode=0o644)

    def deny_chmod(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("chmod denied")

    monkeypatch.setattr(os, "chmod", deny_chmod)
    logger = setup_logging(log_dir, "morning.log")
    logger.info("still works")
    logging.shutdown()
    assert read_lines(log_file)[-1]["msg"] == "still works"


def test_oversized_launchd_log_replaces_previous_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logs, "MAX_LAUNCHD_LOG_BYTES", 8)
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_dir.chmod(0o755)
    current = log_dir / "poller-launchd.log"
    previous = log_dir / "poller-launchd.log.1"
    current.write_text("new output", encoding="utf-8")
    current.chmod(0o644)
    previous.write_text("old output", encoding="utf-8")

    logs.rotate_launchd_log(log_dir, "poller-launchd.log")

    assert not current.exists()
    assert previous.read_text(encoding="utf-8") == "new output"
    assert previous.stat().st_mode & 0o777 == 0o600
    assert log_dir.stat().st_mode & 0o777 == 0o700


def test_launchd_log_at_limit_is_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logs, "MAX_LAUNCHD_LOG_BYTES", 8)
    current = tmp_path / "morning-launchd.log"
    previous = tmp_path / "morning-launchd.log.1"
    current.write_bytes(b"12345678")
    previous.write_bytes(b"previous")

    logs.rotate_launchd_log(tmp_path, "morning-launchd.log")

    assert current.read_bytes() == b"12345678"
    assert previous.read_bytes() == b"previous"


def test_launchd_log_rotation_failure_does_not_stop_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logs, "MAX_LAUNCHD_LOG_BYTES", 8)
    current = tmp_path / "poller-launchd.log"
    previous = tmp_path / "poller-launchd.log.1"
    current.write_text("new output", encoding="utf-8")
    previous.write_text("old output", encoding="utf-8")

    def deny_replace(self: Path, target: Path) -> None:
        raise PermissionError("rename denied")

    monkeypatch.setattr(Path, "replace", deny_replace)
    logs.rotate_launchd_log(tmp_path, "poller-launchd.log")

    assert current.read_text(encoding="utf-8") == "new output"
    assert previous.read_text(encoding="utf-8") == "old output"
