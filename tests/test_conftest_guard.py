import os
import sqlite3
from pathlib import Path

import conftest
import httpcore
import httpx
import pytest
from conftest import _is_loopback_host

from app.config import DEFAULT_CONFIG_DIR, Config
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


@pytest.mark.parametrize(
    "touch",
    [
        lambda home: (home / ".config/intel/config.toml").read_text(encoding="utf-8"),
        lambda home: sqlite3.connect(home / ".local/share/intel/intel.db"),
        lambda home: sqlite3.connect(f"file:{home}/.local/share/intel/intel.db?mode=ro", uri=True),
        lambda home: (home / ".local/state/intel/logs").mkdir(),
        lambda home: os.listdir(home / "Backups/intel"),
        lambda home: os.replace("missing", home / "Library/LaunchAgents/x.plist"),
        lambda home: os.remove(os.fsencode(home / ".codex/x")),
    ],
)
def test_touching_the_real_home_is_refused(touch) -> None:
    with pytest.raises(AssertionError, match="本物の HOME を開かない"):
        touch(conftest.REAL_HOME)
    assert len(conftest._touched) == 1
    conftest._touched.clear()
