"""intel run の起動の失敗の知らせ(GH#751)。"""

from __future__ import annotations

import io
import sqlite3
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from app import logs, run
from app.cli import app
from app.config import load_config
from app.db import MigrationError, apply_migrations, connect
from app.delivery.telegram import DeliveryError


class FakeApi:
    def __init__(self, error: Exception | None = None) -> None:
        self.sent: list[tuple[int, str]] = []
        self.error = error

    def send_message(self, chat_id: int, text: str) -> int:
        if self.error is not None:
            raise self.error
        self.sent.append((chat_id, text))
        return 1


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeApi:
    write_config(tmp_path, "[telegram]\nowner_user_id = 1\nowner_chat_id = 10\n")
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=test-token\n", encoding="utf-8")
    env.chmod(0o600)
    monkeypatch.setattr(logs, "DEFAULT_LOG_DIR", tmp_path / "logs")
    # migration の適用の前に、HOME の下の plist と既定の設定を読む(GH#745)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    fake = FakeApi()
    monkeypatch.setattr(run, "create_api", lambda env: fake)
    return fake


@pytest.fixture
def pipeline(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """段を動かした回数。朝の知らせは、この test の対象でないので外す。"""
    ran: list[str] = []

    def spy(*args: object, **kwargs: object) -> run.RunFailures:
        ran.append("run")
        return run.RunFailures()

    monkeypatch.setattr(run, "run_pipeline", spy)
    for name in ("notify_llm_fallback", "notify_analysis_review", "notify_poller_liveness"):
        monkeypatch.setattr(run, name, lambda *args, **kwargs: None)
    return ran


def write_config(tmp_path: Path, telegram: str) -> None:
    text = f'[storage]\ndb_path = "{tmp_path}/intel.db"\n{telegram}'
    (tmp_path / "config.toml").write_text(text, encoding="utf-8")


def start(tmp_path: Path) -> Result:
    return CliRunner().invoke(app, ["run", "--config-dir", str(tmp_path)])


def break_header(tmp_path: Path) -> None:
    (tmp_path / "intel.db").write_bytes(b"broken" * 1000)


def add_unknown_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute("INSERT INTO schema_migrations (version, filename) VALUES (999, '999_gone.sql')")
    conn.close()


def block_log_dir(tmp_path: Path) -> None:
    (tmp_path / "logs").write_text("", encoding="utf-8")


@pytest.mark.parametrize(
    ("breaks", "error"),
    [
        (break_header, sqlite3.DatabaseError),
        (add_unknown_migration, MigrationError),
        (block_log_dir, FileExistsError),
    ],
    ids=["DB", "migration", "log"],
)
def test_startup_failure_is_told_once_by_type_name(
    tmp_path: Path, api: FakeApi, pipeline: list[str], breaks, error: type[Exception]
) -> None:
    breaks(tmp_path)
    result = start(tmp_path)

    assert result.exit_code == 1
    assert (
        type(result.exception) is error
    )  # 元の例外のまま落ちる(launchd のログに traceback が残る)
    assert pipeline == []
    ((chat_id, text),) = api.sent
    assert chat_id == 10
    assert f"段: 起動 / 例外: {error.__name__}" in text
    assert "runbook §22" in text
    # 例外の文は載せない。手元の path や file の名前が入りうる
    assert str(result.exception) not in text
    assert str(tmp_path) not in text and "999_gone" not in text


def test_normal_start_tells_nothing(tmp_path: Path, api: FakeApi, pipeline: list[str]) -> None:
    result = start(tmp_path)
    assert result.exit_code == 0, result.output
    assert pipeline == ["run"]
    assert api.sent == []


def test_failure_after_startup_is_not_told_as_startup(
    tmp_path: Path, api: FakeApi, pipeline: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 段の失敗は、今までどおり段の失敗の通知が知らせる
    from app.delivery import surveys, telegram

    monkeypatch.setattr(run, "run_pipeline", lambda *args, **kwargs: run.RunFailures(["backup"]))
    monkeypatch.setattr(telegram, "create_api", lambda env: api)
    told: list[list[str]] = []
    monkeypatch.setattr(
        surveys,
        "notify_run_failure",
        lambda conn, config, api, failures, *a, **k: told.append(failures),
    )
    assert start(tmp_path).exit_code == 1
    assert told == [["backup"]]
    assert api.sent == []


def test_send_failure_keeps_original_error(
    tmp_path: Path, api: FakeApi, pipeline: list[str]
) -> None:
    break_header(tmp_path)
    api.error = DeliveryError("Telegram に届かない")
    result = start(tmp_path)
    assert result.exit_code == 1
    assert type(result.exception) is sqlite3.DatabaseError
    assert "起動の失敗を知らせられない: DeliveryError: Telegram に届かない" in result.stderr


class FullDisk(io.StringIO):
    def write(self, s: str) -> int:
        raise OSError(28, "No space left on device")


def closed_stream() -> io.StringIO:
    stream = io.StringIO()
    stream.close()
    return stream


@pytest.mark.parametrize("stream", [FullDisk(), closed_stream()], ids=["空き容量なし", "閉じた"])
def test_send_failure_without_writable_stderr_does_not_raise(
    tmp_path: Path, api: FakeApi, monkeypatch: pytest.MonkeyPatch, stream: io.StringIO
) -> None:
    # 送信の失敗を書けなくても、元の例外を投げ直すところまで進む
    api.error = DeliveryError("Telegram に届かない")
    monkeypatch.setattr(sys, "stderr", stream)
    run.notify_startup_failure(load_config(tmp_path), {"TELEGRAM_BOT_TOKEN": "t"}, OSError("元"))


@pytest.mark.parametrize("token", [True, False], ids=["chat_id なし", "未設定"])
def test_startup_failure_without_destination_keeps_original_error(
    tmp_path: Path, api: FakeApi, pipeline: list[str], token: bool
) -> None:
    write_config(tmp_path, "")
    if not token:
        (tmp_path / ".env").unlink()
    break_header(tmp_path)
    result = start(tmp_path)
    assert type(result.exception) is sqlite3.DatabaseError
    assert api.sent == []
