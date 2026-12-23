"""動いている poller の版の記録と照合(GH#749)。"""

import json
import logging
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.db import apply_migrations, connect
from app.delivery import poller_version
from app.delivery.poller_version import (
    POLLER_START_KEY,
    PollerStart,
    code_fingerprint,
    current_start,
    outdated_since,
    record_start,
)
from app.delivery.state import get_state, set_state

logger = logging.getLogger("test.poller_version")
STARTED_AT = datetime(2026, 12, 23, 5, 52, tzinfo=UTC)


@pytest.fixture
def conn(tmp_path: Path):
    db_path = tmp_path / "intel.db"
    c = connect(db_path)
    apply_migrations(c, db_path)
    yield c
    c.close()


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    for name, content in {
        "app/a.py": "A = 1\n",
        "app/delivery/b.py": "B = 1\n",
        "migrations/001_a.sql": "SELECT 1;\n",
        "uv.lock": "version = 1\n",
        "README.md": "文書\n",
        "prompts/p.md": "prompt\n",
        "tests/test_a.py": "def test(): ...\n",
    }.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content, encoding="utf-8")
    monkeypatch.setattr(poller_version, "REPO_DIR", root)
    return root


def running(checkout: Path) -> PollerStart:
    return PollerStart(STARTED_AT, checkout, code_fingerprint(checkout))


@pytest.mark.parametrize(
    "name", ["app/a.py", "app/delivery/b.py", "app/new.py", "migrations/001_a.sql", "uv.lock"]
)
def test_fingerprint_changes_with_files_the_poller_keeps(checkout: Path, name: str) -> None:
    before = code_fingerprint(checkout)
    with (checkout / name).open("a", encoding="utf-8") as f:
        f.write("# 変更\n")
    assert code_fingerprint(checkout) != before


def test_fingerprint_changes_when_a_file_is_moved(checkout: Path) -> None:
    before = code_fingerprint(checkout)
    (checkout / "app" / "a.py").rename(checkout / "app" / "c.py")
    assert code_fingerprint(checkout) != before


@pytest.mark.parametrize("name", ["README.md", "prompts/p.md", "tests/test_a.py", "app/a.pyc"])
def test_fingerprint_ignores_files_that_need_no_restart(checkout: Path, name: str) -> None:
    before = code_fingerprint(checkout)
    with (checkout / name).open("a", encoding="utf-8") as f:
        f.write("# 変更\n")
    assert code_fingerprint(checkout) == before


def test_real_checkout_has_a_fingerprint() -> None:
    start = current_start()
    assert start.code is not None and start.code == code_fingerprint(start.repo_dir)
    assert (start.repo_dir / "app" / "delivery" / "poller.py").is_file()


def test_update_without_restart_is_detected_until_restart(conn, checkout: Path) -> None:
    record_start(conn, running(checkout), logger)
    assert outdated_since(conn) is None
    (checkout / "README.md").write_text("文書だけの更新\n", encoding="utf-8")
    assert outdated_since(conn) is None

    (checkout / "app" / "a.py").write_text("A = 2\n", encoding="utf-8")
    assert outdated_since(conn) == "12-23 14:52"  # 動いている poller の起動の日時(JST)

    record_start(conn, running(checkout), logger)  # 入れ直した
    assert outdated_since(conn) is None


def test_other_checkout_is_not_compared(conn, checkout: Path, tmp_path: Path) -> None:
    # 開発用の worktree から動かした doctor は、本番の poller の版を判定しない
    other = tmp_path / "other"
    other.mkdir()
    record_start(conn, PollerStart(STARTED_AT, other, "別の版"), logger)
    assert outdated_since(conn) is None
    record_start(conn, PollerStart(STARTED_AT, tmp_path / "移した後", "別の版"), logger)
    assert outdated_since(conn) is None
    # 同じ場所なら、path の書き方が違っても比べる
    link = tmp_path / "link"
    link.symlink_to(checkout)
    record_start(conn, PollerStart(STARTED_AT, link, "別の版"), logger)
    assert outdated_since(conn) is not None


@pytest.mark.parametrize(
    "recorded",
    [
        None,
        "",
        "[]",
        "{}",
        '{"started_at": "いつか", "repo_dir": "REPO", "code": "x"}',
        '{"started_at": null, "repo_dir": "REPO", "code": "x"}',
        '{"started_at": "2026-12-23T05:52:00+00:00", "repo_dir": null, "code": "x"}',
        '{"started_at": "2026-12-23T05:52:00+00:00", "repo_dir": "REPO"}',
    ],
)
def test_missing_or_broken_record_is_not_judged(conn, checkout: Path, recorded) -> None:
    if recorded is not None:
        set_state(conn, POLLER_START_KEY, recorded.replace("REPO", str(checkout)))
    assert outdated_since(conn) is None


def test_unreadable_code_is_not_judged(conn, checkout: Path) -> None:
    record_start(conn, running(checkout), logger)
    (checkout / "uv.lock").unlink()  # pull の途中など
    assert code_fingerprint(checkout) is None
    assert outdated_since(conn) is None

    # 起動時に計算できなかった poller も、前の poller の記録は残さない
    record_start(conn, running(checkout), logger)
    (checkout / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    assert json.loads(get_state(conn, POLLER_START_KEY))["code"] is None
    assert outdated_since(conn) is None


def test_record_waits_out_a_lock_but_not_a_broken_db(conn, checkout: Path, monkeypatch) -> None:
    def fail(message: str):
        def set_state(*_args) -> None:
            raise sqlite3.OperationalError(message)

        return set_state

    monkeypatch.setattr(poller_version, "set_state", fail("database is locked"))
    assert record_start(conn, running(checkout), logger) is False
    monkeypatch.setattr(poller_version, "set_state", fail("no such table: telegram_state"))
    with pytest.raises(sqlite3.OperationalError):
        record_start(conn, running(checkout), logger)


@pytest.mark.skipif(os.geteuid() == 0, reason="root は権限で止まらない")
def test_file_without_permission_gives_no_fingerprint(checkout: Path) -> None:
    path = checkout / "app" / "a.py"
    path.chmod(0)
    try:
        assert code_fingerprint(checkout) is None
    finally:
        path.chmod(0o600)
