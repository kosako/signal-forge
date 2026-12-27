"""DB に書く処理が動いている間の共有ロック(app.db_lock。GH#768。設計 05 §1.4)。"""

from __future__ import annotations

import ast
import contextlib
import inspect
import logging
import sqlite3
import textwrap
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app import cli, run
from app.config import Config, StorageConfig, TelegramConfig
from app.db import apply_migrations, connect
from app.db_lock import db_alone, db_in_use
from app.delivery import poller

# DB に書かないか、command の間ずっとは持たないもの。ほかの command は _open_db で開く
WITHOUT_LOCK = {
    "x-auth": "DB を開かない",
    "x-insights": "読み取り専用",
    "kept": "読み取り専用",
    "withdraw": "読み取り専用",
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


def test_work_waits_until_the_db_is_released(conn, db_path) -> None:
    started = threading.Event()

    def work() -> None:
        with contextlib.closing(connect(db_path)) as own, db_in_use(own):
            started.set()

    thread = threading.Thread(target=work)
    with db_alone(conn) as alone:
        assert alone
        thread.start()
        assert not started.wait(0.2)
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
    assert seen == {"タイマー": False, "受信の待ち": True, "update": False}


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
