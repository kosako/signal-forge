import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import conftest
import httpcore
import httpx
import pytest
from conftest import _is_loopback_host

from app.config import DEFAULT_CONFIG_DIR, Config
from app.db import connect
from app.logs import DEFAULT_LOG_DIR


@pytest.mark.parametrize("host", ["127.0.0.1", "127.8.9.10", "::1", "localhost"])
def test_loopback_hosts_are_allowed(host: str) -> None:
    assert _is_loopback_host(host)


@pytest.mark.parametrize(
    "host", ["example.invalid", "api.anthropic.com", "192.0.2.1", "::2", "local.test"]
)
def test_external_hosts_are_blocked(host: str) -> None:
    assert not _is_loopback_host(host)


def test_default_transport_rejects_external_host_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_connection(*args: object, **kwargs: object) -> None:
        raise AssertionError("接続処理を試みた")

    monkeypatch.setattr(httpcore.ConnectionPool, "handle_request", unexpected_connection)
    with (
        httpx.Client(trust_env=False) as client,
        pytest.raises(AssertionError, match="外部へ実 HTTP を送信しない.*example.invalid"),
    ):
        client.get("https://example.invalid/")


def test_mock_transport_can_handle_external_host() -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200))) as client:
        assert client.get("https://example.invalid/").status_code == 200


def test_default_places_are_outside_the_real_home(tmp_path: Path) -> None:
    config = Config(config_dir=tmp_path)
    places = [DEFAULT_CONFIG_DIR, DEFAULT_LOG_DIR, config.db_path, config.backup_dir]
    assert Path.home() != conftest.REAL_HOME
    assert [place for place in places if not place.is_relative_to(Path.home())] == []


def test_default_places_do_not_follow_a_later_home(tmp_path: Path) -> None:
    # 自分用の HOME に差し替える test が先に動いても、既定の置き場は共通の一時 HOME のまま
    tests = Path(__file__).parent
    script = """
import os
import conftest
os.environ["HOME"] = "/elsewhere"
from app.config import DEFAULT_CONFIG_DIR
from app.logs import DEFAULT_LOG_DIR
for place in (DEFAULT_CONFIG_DIR, DEFAULT_LOG_DIR):
    assert place.is_relative_to(conftest._test_home.name), place
"""
    subprocess.run(
        [sys.executable, "-c", script],
        env={"HOME": str(tmp_path), "PYTHONPATH": f"{tests.parent}{os.pathsep}{tests}"},
        check=True,
    )


@pytest.fixture
def protected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """本物の置き場の代わり。守りが壊れていても、本物には触れない。"""
    place = tmp_path / "protected #1"
    place.mkdir()
    (place / "intel.db").write_bytes(b"")
    (tmp_path / "link").symlink_to(place)
    (tmp_path / "outside.md").touch()
    (place / "profile.md").symlink_to(tmp_path / "outside.md")
    (place / "elsewhere").symlink_to(tmp_path)
    monkeypatch.setattr(conftest, "_PROTECTED", {str(place), os.path.realpath(place)})
    return place


@pytest.mark.parametrize(
    "touch",
    [
        lambda place: (place / "intel.db").read_text(encoding="utf-8"),
        lambda place: sqlite3.connect(place / "intel.db"),
        lambda place: sqlite3.connect(f"{(place / 'intel.db').as_uri()}?mode=ro", uri=True),
        lambda place: connect(Path(os.path.relpath(place / "intel.db"))),
        lambda place: (place.parent / "link" / "intel.db").write_text("x", encoding="utf-8"),
        lambda place: (place / "profile.md").read_text(encoding="utf-8"),  # 外を指す link
        lambda place: (place / "elsewhere" / "outside.md").read_text(encoding="utf-8"),
        lambda place: (place / "profile.md").unlink(),
        lambda place: (place / "logs").mkdir(),
        lambda place: os.listdir(place),
        lambda place: os.listdir(place.parent / "link"),
        lambda place: os.replace(place.parent / "missing", place / "intel.db"),
        lambda place: os.remove(os.fsencode(place / "intel.db")),
    ],
)
def test_touching_a_protected_place_is_refused(protected: Path, touch) -> None:
    with pytest.raises(AssertionError, match="本物の HOME を開かない"):
        touch(protected)
    assert len(conftest._touched) == 1
    conftest._touched.clear()


def test_places_next_to_a_protected_place_are_allowed(protected: Path) -> None:
    beside = Path(f"{protected}.md")
    beside.write_text("x", encoding="utf-8")
    assert sorted(os.listdir(protected.parent))[-1] == beside.name


@pytest.mark.parametrize("when", ["collection", "setup", "teardown"])
def test_swallowed_touch_outside_a_test_fails_the_session(tmp_path: Path, when: str) -> None:
    # test の外で触り、例外が握られても、pytest が失敗で終わる。HOME を一時の場所にして動かすので、
    # 本物の置き場は使わない
    (tmp_path / "test_inner.py").write_text(
        f"""
import contextlib
import pytest
from conftest import REAL_HOME

def touch(now):
    if now == "{when}":
        with contextlib.suppress(AssertionError):
            (REAL_HOME / ".config/intel/config.toml").read_text()

touch("collection")

@pytest.fixture(scope="module", autouse=True)
def around():
    touch("setup")
    yield
    touch("teardown")

def test_nothing():
    pass
""",
        encoding="utf-8",
    )
    tests = Path(__file__).parent
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "conftest", "test_inner.py"],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path / "home"),
            "PYTHONPATH": f"{tests.parent}{os.pathsep}{tests}",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert ".config/intel/config.toml" in result.stdout
