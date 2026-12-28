"""DB に書く処理が動いている間の共有ロック(app.db_lock。GH#768。設計 05 §1.4)。"""

from __future__ import annotations

import ast
import contextlib
import fcntl
import inspect
import logging
import sqlite3
import textwrap
import threading
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app import cli, run
from app.config import Config, StorageConfig, TelegramConfig
from app.db import apply_migrations, connect
from app.db_lock import db_alone, db_in_use
from app.delivery import poller
from app.delivery.surveys import timer_failures
from app.jst import JST

# DB に書かないか、command の間ずっとは持たないもの。ほかの command は _open_db で開く
WITHOUT_LOCK = {
    "x-auth": "DB を開かない",
    "x-insights": "読み取り専用",
    "kept": "読み取り専用",
    "withdraw": "読み取り専用。--write は、ほかの処理が無いことを確認する排他のロックを取る",
    "list": "読み取り専用",
    "get": "読み取り専用",
    "poll": "update 1 件とタイマー 1 周ごとに持つ",
}


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "intel.db"


@pytest.fixture
def conn(db_path: Path) -> sqlite3.Connection:
    conn = connect(db_path)
    yield conn
    conn.close()


@pytest.fixture
def other(conn, db_path: Path) -> sqlite3.Connection:
    other = connect(db_path)
    yield other
    other.close()


def is_alone(conn: sqlite3.Connection) -> bool:
    with db_alone(conn) as alone:
        return alone


def test_db_is_not_alone_while_any_work_is_running(conn, other) -> None:
    with db_in_use(conn):
        with db_in_use(other):
            assert not is_alone(other)
        assert not is_alone(other)
    assert is_alone(other)


def test_work_waits_until_the_db_is_released(conn, db_path, monkeypatch) -> None:
    blocked, started = threading.Event(), threading.Event()
    real_flock = fcntl.flock

    def observed_flock(fd: int, operation: int) -> None:
        """処理が使う fd で先に待たずに試し、阻まれたことを知らせてから、頼まれたとおりに取る。"""
        if operation == fcntl.LOCK_SH:
            try:
                real_flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                blocked.set()
        real_flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", observed_flock)

    def work() -> None:
        with contextlib.closing(connect(db_path)) as own, db_in_use(own):
            started.set()

    thread = threading.Thread(target=work)
    with db_alone(conn) as alone:
        assert alone
        thread.start()
        assert blocked.wait(5)
        assert not started.is_set()
    assert started.wait(5)
    thread.join()


def test_db_in_memory_has_no_lock() -> None:
    memory = sqlite3.connect(":memory:")
    with db_in_use(memory):
        assert is_alone(memory)
    memory.close()


def calls(function) -> set[str]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    return {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }


def test_every_command_that_writes_to_the_db_holds_the_lock() -> None:
    """command を足したら、_open_db で開くか、上の表に理由を書く。"""
    commands = {
        command.name or command.callback.__name__: calls(command.callback)
        for app in (cli.app, cli.reader_app)
        for command in app.registered_commands
    }
    assert {name for name, called in commands.items() if "_open_db" not in called} == set(
        WITHOUT_LOCK
    )
    assert [name for name, called in commands.items() if "connect" in called] == ["poll"]


@pytest.mark.parametrize("error", [None, RuntimeError("段の失敗")])
def test_command_holds_the_lock_until_it_ends(tmp_path, other, monkeypatch, error) -> None:
    seen = []

    def stage(*args, **kwargs) -> bool:
        seen.append(is_alone(other))
        if error is not None:
            raise error
        return True

    (tmp_path / "config.toml").write_text(f'[storage]\ndb_path = "{tmp_path / "intel.db"}"\n')
    monkeypatch.setattr(run, "dig_stage", stage)
    result = CliRunner().invoke(cli.app, ["dig", "--config-dir", str(tmp_path)])
    assert result.exception is error
    assert seen == [False]
    assert is_alone(other)


def test_poller_holds_the_lock_only_while_it_works(tmp_path, conn, other, monkeypatch) -> None:
    seen = {}

    def work(name: str):
        return lambda *args, **kwargs: seen.setdefault(name, is_alone(other))

    class Api:
        def get_updates(self, offset: int | None, *, timeout: int = 0) -> list[dict]:
            work("受信の待ち")()
            return [{"update_id": 1}]

    monkeypatch.setattr(poller, "run_due_timers", work("タイマー"))
    monkeypatch.setattr(poller, "handle_update", work("update"))
    monkeypatch.setattr(poller, "_save_offset", work("offset の保存"))
    apply_migrations(conn, tmp_path / "intel.db")
    config = Config(
        config_dir=tmp_path,
        storage=StorageConfig(db_path=str(tmp_path / "intel.db")),
        telegram=TelegramConfig(owner_user_id=1, owner_chat_id=1),
    )
    stops = iter([False, True])
    poller.run_poller(
        conn, config, Api(), logging.getLogger("test"), should_stop=lambda: next(stops)
    )
    assert seen == {"タイマー": False, "受信の待ち": True, "update": False, "offset の保存": False}
    assert is_alone(other)


def test_timers_are_recorded_as_failed_when_the_lock_cannot_be_opened(
    tmp_path, conn, monkeypatch, caplog
) -> None:
    """受信は続け、朝の知らせと doctor が読む記録に残す。"""

    def fail(conn: sqlite3.Connection) -> None:
        raise OSError("ロックの file を開けない")

    apply_migrations(conn, tmp_path / "intel.db")
    monkeypatch.setattr(poller, "db_in_use", fail)
    monkeypatch.setattr(poller, "run_due_timers", lambda *a, **k: pytest.fail("ロック無しで動いた"))
    now = datetime(2026, 12, 27, 7, tzinfo=JST)
    logger = logging.getLogger("test")
    assert not poller._run_timers(conn, Config(config_dir=tmp_path), None, logger, now)
    assert timer_failures(conn) == {"DB の共有ロック": now}
    assert "OSError" in caplog.text


def test_update_is_kept_when_the_lock_cannot_be_opened(tmp_path, conn, monkeypatch) -> None:
    """update を失敗として進めず、再起動の後に再配達される。"""

    class Api:
        def get_updates(self, offset: int | None) -> list[dict]:
            return [{"update_id": 1}]

    def fail(conn: sqlite3.Connection) -> None:
        raise OSError("ロックの file を開けない")

    apply_migrations(conn, tmp_path / "intel.db")
    before = list(conn.iterdump())
    monkeypatch.setattr(poller, "db_in_use", fail)
    with pytest.raises(OSError, match="開けない"):
        poller.poll_once(conn, Config(config_dir=tmp_path), Api(), logging.getLogger("test"))
    assert list(conn.iterdump()) == before
