"""動いている poller の版の記録と照合(GH#749)。"""

import fcntl
import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.delivery import poller_version
from app.delivery.poller_version import (
    PollerStart,
    code_fingerprint,
    current_start,
    may_run_other_code,
    outdated_since,
    poller_lock_path,
    record_start,
)

OTHER_CODE = "0" * 64  # 形は正しい、別の版の指紋
STARTED_AT = datetime(2026, 12, 23, 5, 52, tzinfo=UTC)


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


def record(db_path: Path, repo_dir: Path, code: str | None) -> None:
    with poller_lock_path(db_path).open("a+", encoding="utf-8") as lock:
        record_start(lock, db_path, PollerStart(STARTED_AT, repo_dir, code))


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


def test_update_without_restart_is_detected_until_restart(checkout: Path, tmp_path: Path) -> None:
    db_path = tmp_path / "intel.db"
    record(db_path, checkout, code_fingerprint(checkout))
    assert outdated_since(db_path) is None
    (checkout / "README.md").write_text("文書だけの更新\n", encoding="utf-8")
    assert outdated_since(db_path) is None

    (checkout / "app" / "a.py").write_text("A = 2\n", encoding="utf-8")
    assert outdated_since(db_path) == "12-23 14:52"  # 動いている poller の起動の日時(JST)

    record(db_path, checkout, code_fingerprint(checkout))  # 入れ直した
    assert outdated_since(db_path) is None


def test_other_checkout_is_not_compared(checkout: Path, tmp_path: Path) -> None:
    # 開発用の worktree から動かした doctor は、本番の poller の版を判定しない
    db_path = tmp_path / "intel.db"
    other = tmp_path / "other"
    other.mkdir()
    record(db_path, other, OTHER_CODE)
    assert outdated_since(db_path) is None
    record(db_path, tmp_path / "移した後", OTHER_CODE)
    assert outdated_since(db_path) is None
    # 同じ場所なら、path の書き方が違っても比べる
    link = tmp_path / "link"
    link.symlink_to(checkout)
    record(db_path, link, OTHER_CODE)
    assert outdated_since(db_path) is not None


START = '"started_at": "2026-12-23T05:52:00+00:00"'


@pytest.mark.parametrize(
    "recorded",
    [
        None,
        b"",  # この版より前の poller と、書く直前
        b"[]",
        b"{}",
        b"\xff\xfe",
        b'{"started_at": "x", "repo_dir": "REPO", "code": "x"}',
        b'{"started_at": null, "repo_dir": "REPO", "code": "x"}',
        f'{{{START}, "repo_dir": null, "code": "x"}}'.encode(),
        f'{{{START}, "repo_dir": "REPO"}}'.encode(),
        f'{{{START}, "repo_dir": "REPO", "code": []}}'.encode(),
        f'{{{START}, "repo_dir": "REPO", "code": ""}}'.encode(),
        f'{{{START}, "repo_dir": "REPO", "code": {"1" * 64}}}'.encode(),
        f'{{{START}, "repo_dir": "REPO", "code": "x"'.encode(),  # 書いている途中
    ],
)
def test_missing_or_broken_record_is_not_judged(checkout: Path, tmp_path: Path, recorded) -> None:
    db_path = tmp_path / "intel.db"
    if recorded is not None:
        content = recorded.replace(b"REPO", str(checkout).encode())
        poller_lock_path(db_path).write_bytes(content)
    assert outdated_since(db_path) is None


def test_only_a_running_poller_with_the_same_code_is_trusted(checkout: Path, tmp_path) -> None:
    """文を消す前の確認。動いている poller の版を判定できないときも、違うものとして扱う。"""
    db_path = tmp_path / "intel.db"
    assert not may_run_other_code(db_path)  # 動かしたことが無い
    record(db_path, checkout, OTHER_CODE)
    assert not may_run_other_code(db_path)  # 止まっている

    with poller_lock_path(db_path).open("rb") as running:
        fcntl.flock(running, fcntl.LOCK_EX)
        assert may_run_other_code(db_path)
        record(db_path, checkout, code_fingerprint(checkout))
        assert not may_run_other_code(db_path)
        record(db_path, tmp_path, code_fingerprint(checkout))  # 別の checkout
        assert may_run_other_code(db_path)
        poller_lock_path(db_path).write_bytes(b"")  # 版を記録する前の版と、起動の直後
        assert may_run_other_code(db_path)
        record(db_path, checkout, code_fingerprint(checkout))
        (checkout / "uv.lock").unlink()  # 今の checkout の指紋を計算できない
        assert may_run_other_code(db_path)


def test_unreadable_code_is_not_judged(checkout: Path, tmp_path: Path) -> None:
    db_path = tmp_path / "intel.db"
    record(db_path, checkout, code_fingerprint(checkout))
    (checkout / "uv.lock").unlink()  # pull の途中など
    assert code_fingerprint(checkout) is None
    assert outdated_since(db_path) is None

    # 起動時に計算できなかった poller も、前の poller の記録は残さない
    record(db_path, checkout, code_fingerprint(checkout))
    (checkout / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    assert json.loads(poller_lock_path(db_path).read_text(encoding="utf-8"))["code"] is None
    assert outdated_since(db_path) is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root は権限で止まらない")
@pytest.mark.parametrize("name", ["app/a.py", "app/delivery", "app", "migrations"])
def test_fingerprint_is_not_made_from_a_part_of_the_code(checkout: Path, name: str) -> None:
    path = checkout / name
    mode = path.stat().st_mode
    path.chmod(0)
    try:
        assert code_fingerprint(checkout) is None
    finally:
        path.chmod(mode)


@pytest.mark.parametrize("make", [os.symlink, os.link])
@pytest.mark.parametrize(
    "target, content",
    [
        ("intel.db", b"SQLite format 3\0"),
        ("intel.db.bak", b"SQLite format 3\0"),
        ("other.json", b'{"msg": "keep"}'),
    ],
)
def test_linked_lock_file_is_neither_overwritten_nor_read(
    checkout: Path, tmp_path: Path, make, target, content
) -> None:
    db_path = tmp_path / "intel.db"
    linked = tmp_path / target
    linked.write_bytes(content)
    make(linked, poller_lock_path(db_path))
    with pytest.raises(OSError, match="DB かほかのファイルを指している"):
        record(db_path, checkout, OTHER_CODE)
    assert linked.read_bytes() == content


@pytest.mark.parametrize("content", [b"SQLite format 3\0", b""])
def test_database_named_as_the_lock_file_is_not_overwritten(
    checkout: Path, tmp_path: Path, content
) -> None:
    db_path = tmp_path / "poller.lock"  # 設定の db_path の誤り
    db_path.write_bytes(content)
    with pytest.raises(OSError, match="DB かほかのファイルを指している"):
        record(db_path, checkout, OTHER_CODE)
    assert db_path.read_bytes() == content


def test_record_behind_a_link_is_not_judged(checkout: Path, tmp_path: Path) -> None:
    db_path = tmp_path / "intel.db"
    record(db_path, checkout, OTHER_CODE)
    assert outdated_since(db_path) is not None
    moved = poller_lock_path(db_path).rename(tmp_path / "moved")
    poller_lock_path(db_path).symlink_to(moved)
    assert outdated_since(db_path) is None


def test_fifo_does_not_block_the_check(checkout: Path, tmp_path: Path) -> None:
    db_path = tmp_path / "intel.db"
    os.mkfifo(poller_lock_path(db_path))
    results = []

    def check() -> None:
        results.append(outdated_since(db_path))
        results.append(may_run_other_code(db_path))

    thread = threading.Thread(target=check, daemon=True)
    thread.start()
    thread.join(timeout=5)
    assert results == [None, True]
