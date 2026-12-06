import httpcore
import httpx
import pytest
from conftest import _is_loopback_host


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
