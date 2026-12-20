import contextlib
import gzip
import select
import socket
import ssl
import threading
import time
import tracemalloc
import zlib
from types import SimpleNamespace

import httpx
import pytest

import app.http
from app.connectors.base import FatalError, RetryableError
from app.http import (
    FETCH_DEADLINE_S,
    MAX_RESPONSE_BYTES,
    MAX_RETRY_AFTER_S,
    READ_TIMEOUT_S,
    USER_AGENT,
    FetchDeadlineError,
    HttpClient,
    ResponseTooLargeError,
    SsrfBlockedError,
    UnfollowableUrlError,
    is_slow_host,
    request_bounded,
)

PUBLIC = {"example.com": ["93.184.216.34"], "cdn.example": ["93.184.216.35"]}


class FakeClock:
    """取得の期限の検査用の時計。待ちと、テストが決めた応答の所要時間で進む(GH#203)。"""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class ChunkStream(httpx.SyncByteStream):
    """本文を chunk ごとに返す応答。count が None なら終わらない。受信のたびに on_chunk を呼ぶ。

    応答が閉じられたかを closed に記録する(未読の応答の解放の検査用。GH#328)。
    """

    def __init__(self, chunk: bytes, count: int | None = None, on_chunk=None) -> None:
        self.chunk = chunk
        self.count = count
        self.on_chunk = on_chunk
        self.sent = 0
        self.closed = False

    def __iter__(self):
        while self.count is None or self.sent < self.count:
            self.sent += 1
            if self.on_chunk is not None:
                self.on_chunk()
            yield self.chunk

    def close(self) -> None:
        self.closed = True


def make_client(handler, hosts=None, sleeps=None, clock=None):
    hosts = {**PUBLIC, **(hosts or {})}

    def resolve(host: str) -> list[str]:
        if host not in hosts:
            raise OSError(f"unknown host {host}")
        return hosts[host]

    if clock is not None:
        return HttpClient(
            transport=httpx.MockTransport(handler),
            resolve_host=resolve,
            sleep=clock.sleep,
            clock=clock,
        )
    return HttpClient(
        transport=httpx.MockTransport(handler),
        resolve_host=resolve,
        sleep=(sleeps.append if sleeps is not None else lambda _s: None),
    )


def test_simple_get() -> None:
    client = make_client(lambda request: httpx.Response(200, text="ok"))
    fetched = client.get("https://example.com/feed")
    assert fetched.response.status_code == 200
    assert fetched.final_url == "https://example.com/feed"
    assert fetched.permanently_moved is False


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "192.168.1.1",
        "169.254.1.1",
        "100.64.0.1",  # shared address space(CGNAT)。ブラックリスト方式では素通りする帯
        "224.0.0.1",  # multicast
        "0.0.0.0",
        "::1",
        "fe80::1",
    ],
)
def test_ssrf_blocked_addresses(address: str) -> None:
    client = make_client(lambda request: httpx.Response(200), hosts={"evil.example": [address]})
    with pytest.raises(SsrfBlockedError):
        client.get("https://evil.example/")


def test_redirect_hop_is_rechecked() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("host", "").startswith("example.com"):
            return httpx.Response(302, headers={"location": "http://internal.example/admin"})
        return httpx.Response(200)

    client = make_client(handler, hosts={"internal.example": ["192.168.0.10"]})
    with pytest.raises(SsrfBlockedError):
        client.get("https://example.com/short")


def test_allow_url_refuses_a_redirect_hop_before_sending_it() -> None:
    # 今すぐの深掘りの取り直し(GH#446): X の投稿へ転送されたら、そのホップは送らない
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("host", ""))
        return httpx.Response(302, headers={"location": "https://x.com/i/web/status/1"})

    client = make_client(handler, hosts={"x.com": ["93.184.216.35"]})
    allow = lambda url: "x.com" not in url  # noqa: E731
    with pytest.raises(FatalError, match="取りに行かない URL"):
        client.get("https://example.com/article", allow_url=allow)
    assert sent == ["example.com"]
    with pytest.raises(FatalError, match="取りに行かない URL"):
        client.get("https://x.com/i/web/status/2", allow_url=allow)
    assert sent == ["example.com"]  # 最初の URL も送る前に確かめる


def test_redirect_followed_and_permanent_flagged() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("host", "").startswith("example.com"):
            return httpx.Response(301, headers={"location": "https://cdn.example/new"})
        return httpx.Response(200, text="moved")

    fetched = make_client(handler).get("https://example.com/old")
    assert fetched.final_url == "https://cdn.example/new"
    assert fetched.permanently_moved is True


def test_redirect_location_is_stripped() -> None:
    # Location の前後の空白は外して追う(空白だけなら Location が無いのと同じ。GH#691)
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("host", "").startswith("example.com"):
            return httpx.Response(302, headers={"location": " https://cdn.example/new "})
        return httpx.Response(200)

    fetched = make_client(handler).get("https://example.com/old")
    assert fetched.final_url == "https://cdn.example/new"


# RFC 3986 §5.4 の例(base は http://a/b/c/d;p?q)。厳密な手順なので "http:g" は "http:g" のまま
RFC3986_EXAMPLES = [
    ("g:h", "g:h"),
    ("g", "http://a/b/c/g"),
    ("./g", "http://a/b/c/g"),
    ("g/", "http://a/b/c/g/"),
    ("/g", "http://a/g"),
    ("//g", "http://g"),
    ("?y", "http://a/b/c/d;p?y"),
    ("g?y", "http://a/b/c/g?y"),
    ("#s", "http://a/b/c/d;p?q#s"),
    ("g#s", "http://a/b/c/g#s"),
    ("g?y#s", "http://a/b/c/g?y#s"),
    (";x", "http://a/b/c/;x"),
    ("g;x", "http://a/b/c/g;x"),
    ("g;x?y#s", "http://a/b/c/g;x?y#s"),
    ("", "http://a/b/c/d;p?q"),
    (".", "http://a/b/c/"),
    ("./", "http://a/b/c/"),
    ("..", "http://a/b/"),
    ("../", "http://a/b/"),
    ("../g", "http://a/b/g"),
    ("../..", "http://a/"),
    ("../../", "http://a/"),
    ("../../g", "http://a/g"),
    ("../../../g", "http://a/g"),
    ("../../../../g", "http://a/g"),
    ("/./g", "http://a/g"),
    ("/../g", "http://a/g"),
    ("g.", "http://a/b/c/g."),
    (".g", "http://a/b/c/.g"),
    ("g..", "http://a/b/c/g.."),
    ("..g", "http://a/b/c/..g"),
    ("./../g", "http://a/b/g"),
    ("./g/.", "http://a/b/c/g/"),
    ("g/./h", "http://a/b/c/g/h"),
    ("g/../h", "http://a/b/c/h"),
    ("g;x=1/./y", "http://a/b/c/g;x=1/y"),
    ("g;x=1/../y", "http://a/b/c/y"),
    ("g?y/./x", "http://a/b/c/g?y/./x"),
    ("g?y/../x", "http://a/b/c/g?y/../x"),
    ("g#s/./x", "http://a/b/c/g#s/./x"),
    ("g#s/../x", "http://a/b/c/g#s/../x"),
    ("http:g", "http:g"),
    # urljoin と食い違う形(GH#691 の review)
    ("?", "http://a/b/c/d;p?"),
    ("g//h", "http://a/b/c/g//h"),
    ("https:/g", "https:/g"),
    ("///g", "http:///g"),
    # scheme があって authority の無い参照は path を整理しない(`//` で始まり host に見えるため)
    ("https:/.//cdn.example/a", "https:/.//cdn.example/a"),
]


@pytest.mark.parametrize(("reference", "expected"), RFC3986_EXAMPLES)
def test_location_is_resolved_by_rfc3986(reference: str, expected: str) -> None:
    assert app.http._resolve_reference("http://a/b/c/d;p?q", reference) == expected


def test_resolve_reference_against_base_without_path() -> None:
    assert app.http._resolve_reference("https://example.com", "g") == "https://example.com/g"


@pytest.mark.parametrize(
    ("location", "raw_path"),
    [("?", b"/a/b?"), (";", b"/a/;"), ("next//part", b"/a/next//part")],
)
def test_redirect_target_keeps_form_of_reference(location: str, raw_path: bytes) -> None:
    # 明示された空のクエリ・`;`・空の区切りを保って送る。urljoin は元の URL に戻すか詰めて、
    # 正当な転送をループと取り違えていた(GH#691 の review)
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path)
        if len(seen) == 1:
            return httpx.Response(302, headers={"location": location})
        return httpx.Response(200)

    fetched = make_client(handler).get("http://example.com/a/b?q=1")
    assert seen == [b"/a/b?q=1", raw_path]
    assert fetched.final_url == "http://example.com" + raw_path.decode()


def test_redirect_loop_fails() -> None:
    # ループは送り直しても同じなので、追えない転送先として扱う(GH#691)
    handler = lambda request: httpx.Response(302, headers={"location": "https://example.com/a"})  # noqa: E731
    with pytest.raises(UnfollowableUrlError, match="リダイレクト"):
        make_client(handler).get("https://example.com/a")


# 取りに行けない形の転送先(GH#691)。どれも送り直しても同じなので、リトライせずに
# UnfollowableUrlError にする。値は Location の値と、文言に出る理由
UNFOLLOWABLE_LOCATIONS = [
    pytest.param("https://:8080/a?token=secret", "host が無い", id="port-only"),
    pytest.param("https://:bad/a?token=secret", "httpx が URL として受けない", id="bad-port-only"),
    pytest.param("https:///a?token=secret", "host が無い", id="empty-authority"),
    pytest.param("https://", "host が無い", id="scheme-only"),
    pytest.param("///a?token=secret", "host が無い", id="network-path-empty"),
    # scheme が同じでも、urljoin に元の host を補わせない
    pytest.param("https:/a?token=secret", "host が無い", id="scheme-no-authority"),
    pytest.param("https:a?token=secret", "host が無い", id="scheme-relative-path"),
    # urljoin はタブを除いて example.test に変える。httpx は受けない
    pytest.param("https://exa\tmple.test/a?token=secret", "httpx が URL として受けない", id="tab"),
    # 前後から除くのはスペースとタブだけ。ほかの制御文字は残して止める
    pytest.param("\x1d/a?token=secret", "httpx が URL として受けない", id="leading-control"),
    pytest.param("/a?token=secret\x1c", "httpx が URL として受けない", id="trailing-control"),
    # `/./` を取り除くと path が `//cdn.example/a` で始まり、host に見えてしまう形
    pytest.param("https:/.//cdn.example/a?token=secret", "host が無い", id="dot-then-authority"),
    # `..` がタブを含む区切りを消す形。結合の前に参照そのものを httpx で見る
    pytest.param(
        "https://cdn.example/bad\tpart/../a?token=secret",
        "httpx が URL として受けない",
        id="tab-removed-by-dots",
    ),
    pytest.param("javascript:alert('secret')", "http/https でない", id="javascript"),
    pytest.param("ftp://cdn.example/a?token=secret", "http/https でない", id="ftp"),
    pytest.param("https://[]/a?token=secret", "httpx が URL として受けない", id="empty-brackets"),
    pytest.param("https://[v1.x]/a?token=secret", "httpx が URL として受けない", id="ipvfuture"),
    pytest.param(
        "https://example.com:bad/a?token=secret", "httpx が URL として受けない", id="bad-port"
    ),
    pytest.param("https://example.com:99999/a?token=secret", "ポートが不正", id="port-range"),
    pytest.param("//example.com:-1/a?token=secret", "ポートが不正", id="negative-port"),
    pytest.param("https://example.com:0/a?token=secret", "ポートが不正", id="port-zero"),
    pytest.param("a" * 65530 + "?token=secret", "httpx が URL として受けない", id="too-long"),
    pytest.param("", "Location が無い", id="empty"),
    pytest.param("   ", "Location が無い", id="blank"),
]


@pytest.mark.parametrize(("location", "reason"), UNFOLLOWABLE_LOCATIONS)
def test_unfollowable_redirect_target_fails_without_retry(location: str, reason: str) -> None:
    sent: list[str] = []
    resolved: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["host"])
        return httpx.Response(302, headers={"location": location})

    def resolve(host: str) -> list[str]:
        resolved.append(host)
        return PUBLIC.get(host, ["93.184.216.36"])

    client = HttpClient(
        transport=httpx.MockTransport(handler), resolve_host=resolve, sleep=lambda _s: None
    )
    with pytest.raises(UnfollowableUrlError) as excinfo:
        client.get("https://example.com/short")
    assert sent == ["example.com"]  # 転送先へは送らず、最初の URL も送り直さない
    assert resolved == ["example.com"]  # 転送先の名前解決もしない
    message = str(excinfo.value)
    assert message.startswith(f"1 回目の転送先を取りに行けない({reason}")
    assert message.endswith(": https://example.com/short")
    assert "secret" not in message  # 転送先の URL は文言に入れない


def test_redirect_body_is_not_read_before_checking_target() -> None:
    # 転送の応答の本文は読まない。本文の検査(符号化)の失敗で、中継先の URL を含む文言にしない
    redirect_body = ChunkStream(b"x" * 1024, count=None)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "example.com":
            return httpx.Response(
                302, headers={"location": "https://user:pw@cdn.example/a?token=secret"}
            )
        return httpx.Response(
            302,
            headers={"location": "https://example.com:bad/a", "content-encoding": "br"},
            stream=redirect_body,
        )

    with pytest.raises(UnfollowableUrlError) as excinfo:
        make_client(handler).get("https://example.com/feed")
    message = str(excinfo.value)
    assert message.startswith("2 回目の転送先を取りに行けない(")
    assert "secret" not in message and "pw" not in message
    assert redirect_body.sent == 0
    assert redirect_body.closed


def test_redirect_with_unbounded_encoding_is_followed_without_reading_body() -> None:
    redirect_body = ChunkStream(b"x" * 1024, count=None)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "example.com":
            return httpx.Response(
                301,
                headers={"location": "https://cdn.example/new", "content-encoding": "br"},
                stream=redirect_body,
            )
        return httpx.Response(200, text="moved")

    fetched = make_client(handler).get("https://example.com/old")
    assert fetched.final_url == "https://cdn.example/new"
    assert fetched.response.text == "moved"
    assert redirect_body.sent == 0


def test_redirect_without_location_or_with_several_fails_without_retry() -> None:
    responses = iter(
        [
            httpx.Response(302),
            httpx.Response(
                302, headers=[("location", "https://cdn.example/a"), ("location", "/b")]
            ),
        ]
    )
    client = make_client(lambda request: next(responses))
    for _ in range(2):
        with pytest.raises(UnfollowableUrlError, match="Location が無いか複数"):
            client.get("https://example.com/short")


def test_unfollowable_first_url_fails_before_resolving_host() -> None:
    resolved: list[str] = []

    def resolve(host: str) -> list[str]:
        resolved.append(host)
        return ["93.184.216.34"]

    client = HttpClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        resolve_host=resolve,
        sleep=lambda _s: None,
    )
    with pytest.raises(UnfollowableUrlError, match=r"^URL を取りに行けない\(http/https でない"):
        client.get("ftp://cdn.example/a")
    with pytest.raises(UnfollowableUrlError, match="httpx が URL として受けない"):
        client.get("https://[v1.x]/a")
    assert resolved == []  # 名前解決の失敗(リトライの対象)にしない


def test_pinned_url_rejected_by_httpx_fails_without_retry() -> None:
    # 接続先の IP に書き換えると長さの上限を超える URL。書き換える前の形では受けられる
    url = "https://a.example/" + "a" * (65536 - len("https://a.example/"))
    sent: list[httpx.Request] = []
    client = make_client(
        lambda request: sent.append(request) or httpx.Response(200),
        hosts={"a.example": ["2606:2800:220:1:248:1893:25c8:1946"]},
    )
    with pytest.raises(UnfollowableUrlError, match="httpx が URL として受けない"):
        client.get(url)
    assert sent == []


def test_location_of_other_responses_is_kept() -> None:
    # Location を移すのは転送の応答だけ(GH#691)
    handler = lambda request: httpx.Response(201, headers={"location": "https://cdn.example/a"})  # noqa: E731
    fetched = make_client(handler).get("https://example.com/new")
    assert fetched.response.headers["location"] == "https://cdn.example/a"


def test_retry_on_500_then_success() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(500) if len(calls) == 1 else httpx.Response(200)

    sleeps: list[float] = []
    fetched = make_client(handler, sleeps=sleeps).get("https://example.com/")
    assert fetched.response.status_code == 200
    assert len(calls) == 2
    assert 1.0 <= sleeps[0] < 2.0  # バックオフ1回目 = 1s + jitter


def test_retries_exhausted_raises_retryable() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503)

    with pytest.raises(RetryableError, match="リトライ上限"):
        make_client(handler, sleeps=[]).get("https://example.com/")
    assert len(calls) == 3  # 初回 + 2回


def test_permanent_4xx_not_retried() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(404)

    fetched = make_client(handler).get("https://example.com/")
    assert fetched.response.status_code == 404  # 業務分類は呼び出し側
    assert len(calls) == 1


def test_429_respects_retry_after() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "7"})
        return httpx.Response(200)

    sleeps: list[float] = []
    fetched = make_client(handler, sleeps=sleeps).get("https://example.com/")
    assert fetched.response.status_code == 200
    assert sleeps == [7]  # Retry-After 優先。追加バックオフを重ねない


@pytest.mark.parametrize("status", [429, 503])
def test_no_retries_sends_once_and_fails_without_waiting(status) -> None:
    # GH#415: 短い間隔の試し直しを断る先(GDELT)は retries=0 で 1 回だけ送る
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(status, headers={"retry-after": "1"})

    sleeps: list[float] = []
    with pytest.raises(app.http.RetryableError, match=r"リトライ上限\(0回\)"):
        make_client(handler, sleeps=sleeps).get("https://example.com/", retries=0)
    assert calls == [1] and sleeps == []


@pytest.mark.parametrize("retries", [-1, app.http.MAX_RETRIES + 1])
def test_retries_out_of_range_is_rejected(retries) -> None:
    with pytest.raises(ValueError):
        make_client(lambda r: httpx.Response(200)).get("https://example.com/", retries=retries)


def test_429_retry_after_at_cap_is_waited() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": str(MAX_RETRY_AFTER_S)})
        return httpx.Response(200)

    clock = FakeClock()
    fetched = make_client(handler, clock=clock).get("https://example.com/")
    assert fetched.response.status_code == 200
    assert clock.sleeps == [MAX_RETRY_AFTER_S]  # 上限ちょうどは待つ


def test_429_long_retry_after_fails_without_waiting() -> None:
    # 長い Retry-After をそのまま待つと朝バッチが止まる。待たずにそのソース・記事の失敗にする
    # (GH#203)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429, headers={"retry-after": str(MAX_RETRY_AFTER_S + 1)})

    clock = FakeClock()
    with pytest.raises(RetryableError, match="Retry-After") as excinfo:
        make_client(handler, clock=clock).get("https://example.com/")
    assert not isinstance(excinfo.value, FetchDeadlineError)
    assert clock.sleeps == []
    assert len(calls) == 1


def test_429_retry_after_beyond_deadline_fails_without_waiting() -> None:
    # 上限内の Retry-After でも、待つと期限までに試す時間が残らないなら待たない(GH#203)
    calls = []
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        clock.now += FETCH_DEADLINE_S - MAX_RETRY_AFTER_S  # 応答に時間がかかった
        return httpx.Response(429, headers={"retry-after": str(MAX_RETRY_AFTER_S)})

    with pytest.raises(FetchDeadlineError, match="期限"):
        make_client(handler, clock=clock).get("https://example.com/")
    assert clock.sleeps == []
    assert len(calls) == 1


def test_backoff_beyond_deadline_is_not_slept() -> None:
    # 試行ごとに 29s かかる 5xx。2 回目の後のバックオフ(4s+)で期限を越えるので待たない(GH#203)
    calls = []
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        clock.now += 29
        return httpx.Response(503)

    with pytest.raises(FetchDeadlineError, match="期限"):
        make_client(handler, clock=clock).get("https://example.com/")
    assert len(calls) == 2
    assert len(clock.sleeps) == 1
    assert clock.now < FETCH_DEADLINE_S


def test_request_timeout_shrinks_to_remaining_time() -> None:
    # 1 回の接続・受信の待ちも期限の残りで縮める。read 30s を毎回待たせて期限を越えない(GH#203)
    clock = FakeClock()
    timeouts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"])
        if request.headers["host"] == "example.com":
            clock.now += FETCH_DEADLINE_S - 5
            return httpx.Response(302, headers={"location": "https://cdn.example/new"})
        return httpx.Response(200)

    make_client(handler, clock=clock).get("https://example.com/old")
    assert timeouts[0]["read"] == READ_TIMEOUT_S
    assert timeouts[1] == {"connect": 5, "read": 5, "write": 5, "pool": 5}


def test_deadline_stops_redirect_chain() -> None:
    # リダイレクトの追跡も期限に含める。期限を過ぎたら次のホップへ接続しない(GH#203)
    clock = FakeClock()
    hosts: list[str] = []
    resolved: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.headers["host"])
        clock.now += FETCH_DEADLINE_S + 1
        return httpx.Response(302, headers={"location": "https://cdn.example/new"})

    def resolve(host: str) -> list[str]:
        resolved.append(host)
        return PUBLIC[host]

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        resolve_host=resolve,
        sleep=clock.sleep,
        clock=clock,
    )
    with pytest.raises(FetchDeadlineError, match="cdn.example"):
        client.get("https://example.com/old")
    assert hosts == ["example.com"]  # 期限の超過はリトライしない
    assert resolved == ["example.com"]  # 次のホップの名前解決もしない


# 転送先の URL(userinfo とクエリの値を含む)。例外の文言には回数と host だけを入れる(GH#693)
SECRET_HOP = "https://user:pw@cdn.example/private/path?token=secret"


def assert_hop_hidden(message: str, original: str) -> None:
    assert f"{original} の 1 回目の転送先 cdn.example" in message
    for part in ("user", "pw", "private", "token", "secret"):
        assert part not in message


@pytest.mark.parametrize("where", ["resolve", "connect", "guard", "guard-transport-error"])
def test_deadline_on_redirect_hop_names_only_hop_and_host(where: str, monkeypatch) -> None:
    # 転送先のどこで期限を過ぎても、文言には回数と host だけを入れる
    clock = FakeClock()

    class ExpiredOnHop(app.http._DeadlineGuard):
        """転送先(残りを少しにしたホップ)の期限の守りだけ、作った時点で接続を切った扱いにする。

        実時間のタイマーを待つと、スレッドの順番で結果が変わるため。
        """

        def __init__(self, seconds: float) -> None:
            super().__init__(seconds)
            if seconds < 1:
                self._expire()

    if where.startswith("guard"):
        monkeypatch.setattr(app.http, "_DeadlineGuard", ExpiredOnHop)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "example.com":
            if where == "resolve":  # 転送先の名前解決の前に期限を過ぎる
                clock.now += FETCH_DEADLINE_S + 1
            return httpx.Response(302, headers={"location": SECRET_HOP})
        if where == "guard-transport-error":
            raise httpx.ReadError("connection cut")
        return httpx.Response(200)

    def resolve(host: str) -> list[str]:
        if host == "cdn.example" and where == "connect":  # 名前解決の後、接続の前に過ぎる
            clock.now += FETCH_DEADLINE_S + 1
        elif host == "cdn.example" and where.startswith("guard"):  # 残りを少しにして守りに切らせる
            clock.now = FETCH_DEADLINE_S - 0.05
        return PUBLIC[host]

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        resolve_host=resolve,
        sleep=clock.sleep,
        clock=clock,
    )
    with pytest.raises(FetchDeadlineError) as excinfo:
        client.get("https://example.com/old")
    assert_hop_hidden(str(excinfo.value), "https://example.com/old")


def test_deadline_while_reading_redirected_body_names_only_hop_and_host() -> None:
    clock = FakeClock()

    def on_chunk() -> None:
        clock.now += FETCH_DEADLINE_S

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "example.com":
            return httpx.Response(302, headers={"location": SECRET_HOP})
        return httpx.Response(200, stream=ChunkStream(b"x", count=3, on_chunk=on_chunk))

    with pytest.raises(FetchDeadlineError) as excinfo:
        make_client(handler, clock=clock).get("https://example.com/old")
    assert_hop_hidden(str(excinfo.value), "https://example.com/old")


def _gzip_bomb() -> bytes:
    compressor = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    return compressor.compress(bytes(MAX_RESPONSE_BYTES + 1024)) + compressor.flush()


@pytest.mark.parametrize(
    ("final", "error"),
    [
        # 受信量(展開前)の上限
        (
            lambda: httpx.Response(200, stream=ChunkStream(b"x" * 1024 * 1024, count=None)),
            ResponseTooLargeError,
        ),
        # 展開後の本文の上限
        (
            lambda: httpx.Response(200, content=_gzip_bomb(), headers={"content-encoding": "gzip"}),
            ResponseTooLargeError,
        ),
        # 展開比を抑えられない符号化
        (lambda: httpx.Response(200, headers={"content-encoding": "br"}), FatalError),
    ],
    ids=["received", "decoded", "encoding"],
)
def test_body_check_on_redirected_response_names_only_hop_and_host(final, error) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "example.com":
            return httpx.Response(302, headers={"location": SECRET_HOP})
        return final()

    with pytest.raises(error) as excinfo:
        make_client(handler).get("https://example.com/old")
    assert_hop_hidden(str(excinfo.value), "https://example.com/old")


def test_allow_url_refusing_redirect_hop_names_only_hop_and_host() -> None:
    handler = lambda request: httpx.Response(302, headers={"location": SECRET_HOP})  # noqa: E731
    with pytest.raises(FatalError, match="取りに行かない URL") as excinfo:
        make_client(handler).get("https://example.com/old", allow_url=lambda u: "cdn" not in u)
    assert_hop_hidden(str(excinfo.value), "https://example.com/old")


def test_first_url_is_named_as_given_in_deadline_message() -> None:
    # 最初の URL(転送の前)で止まったときは、呼び出し側が渡した URL をそのまま入れる
    clock = FakeClock()

    def on_chunk() -> None:
        clock.now += FETCH_DEADLINE_S

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=ChunkStream(b"x", count=3, on_chunk=on_chunk))

    with pytest.raises(FetchDeadlineError) as excinfo:
        make_client(handler, clock=clock).get("https://example.com/feed?q=1")
    assert str(excinfo.value).endswith(": https://example.com/feed?q=1")


def test_deadline_message_keeps_dns_failure_host() -> None:
    # 期限で打ち切ったときも、DNS で失敗したホストを文言に残す(GH#188 の契約。GH#203)
    clock = FakeClock()

    def resolve(host: str) -> list[str]:
        clock.now += FETCH_DEADLINE_S / 2  # 名前解決に時間がかかった
        raise OSError("temporary failure in name resolution")

    client = HttpClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        resolve_host=resolve,
        sleep=clock.sleep,
        clock=clock,
    )
    with pytest.raises(FetchDeadlineError) as excinfo:
        client.get("https://slow-dns.example/")
    assert "DNS 解決失敗: slow-dns.example" in str(excinfo.value)


def test_oversized_body_stops_reading_and_is_not_retried() -> None:
    # 本文はストリーミングで受け、上限を超えた時点で読むのをやめる(GH#203)
    calls = []
    stream = ChunkStream(b"x" * (1024 * 1024), count=2 * MAX_RESPONSE_BYTES // (1024 * 1024))

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, stream=stream)

    with pytest.raises(ResponseTooLargeError, match="上限"):
        make_client(handler, sleeps=[]).get("https://example.com/huge")
    assert stream.sent == MAX_RESPONSE_BYTES // (1024 * 1024) + 1  # 超えた chunk で止まる
    assert len(calls) == 1  # 読み直しても同じなのでリトライしない
    assert issubclass(ResponseTooLargeError, FatalError)  # 呼び出し側の失敗の扱いに乗る


def test_body_at_limit_is_returned() -> None:
    body = b"x" * MAX_RESPONSE_BYTES
    fetched = make_client(lambda request: httpx.Response(200, content=body)).get(
        "https://example.com/big"
    )
    assert fetched.response.content == body


def test_compressed_body_is_limited_while_decoding() -> None:
    # 小さく圧縮した巨大な本文も展開後のバイト数で止める。1 回の受信分(ここでは約 100 KB)を
    # 一度に展開すると 100 MiB になるので、少しずつ展開してメモリを使い切らないこと(GH#203)
    compressor = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    block = bytes(1024 * 1024)
    bomb = b"".join(compressor.compress(block) for _ in range(100)) + compressor.flush()
    assert len(bomb) < 200 * 1024

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(bomb)
        )

    client = make_client(handler)
    tracemalloc.start()
    try:
        with pytest.raises(ResponseTooLargeError):
            client.get("https://example.com/bomb")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < MAX_RESPONSE_BYTES * 3


def test_direct_api_helper_limits_gzip_while_decoding() -> None:
    compressor = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    bomb = compressor.compress(bytes(100 * 1024 * 1024)) + compressor.flush()
    assert len(bomb) < 200 * 1024

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "gzip, deflate"
        return httpx.Response(
            200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(bomb)
        )

    transport = httpx.MockTransport(handler)
    tracemalloc.start()
    try:
        with httpx.Client(transport=transport) as client, pytest.raises(ResponseTooLargeError):
            request_bounded(
                client, "GET", "https://api.example/test", deadline_s=60, clock=time.monotonic
            )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < MAX_RESPONSE_BYTES * 3


@pytest.mark.parametrize(
    "headers", [None, {"Connection": "keep-alive"}, {"connection": "keep-alive"}]
)
def test_direct_api_helper_closes_connection(headers: dict[str, str] | None) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["connection"] == "close"
        return httpx.Response(200, text="ok")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        response = request_bounded(
            client,
            "GET",
            "https://api.example/test",
            deadline_s=60,
            clock=time.monotonic,
            headers=headers,
        )
    assert response.text == "ok"


def test_direct_api_helper_cuts_slow_headers_on_next_request() -> None:
    server = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()
    accepted: list[socket.socket] = []

    def run() -> None:
        connections: list[socket.socket] = []
        buffers: dict[socket.socket, bytes] = {}
        requests = 0
        try:
            with server:
                while not stop.is_set() and requests < 2:
                    readable, _, _ = select.select([server, *connections], [], [], 0.1)
                    for sock in readable:
                        if sock is server:
                            conn, _ = server.accept()
                            accepted.append(conn)
                            connections.append(conn)
                            buffers[conn] = b""
                            continue
                        data = sock.recv(65536)
                        if not data:
                            connections.remove(sock)
                            buffers.pop(sock)
                            sock.close()
                            continue
                        buffers[sock] += data
                        if b"\r\n\r\n" not in buffers[sock]:
                            continue
                        requests += 1
                        if requests == 1:
                            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                        else:
                            sock.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                            for _ in range(100):
                                if stop.wait(0.05):
                                    break
                                with contextlib.suppress(OSError):
                                    sock.sendall(b"a")
        finally:
            for conn in accepted:
                conn.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        with httpx.Client(timeout=8, trust_env=False) as client:
            url = f"http://127.0.0.1:{server.getsockname()[1]}/test"
            first = request_bounded(client, "GET", url, deadline_s=1.0, clock=time.monotonic)
            assert first.text == "ok"
            started = time.monotonic()
            with pytest.raises(FetchDeadlineError):
                request_bounded(client, "GET", url, deadline_s=1.0, clock=time.monotonic)
            assert time.monotonic() - started < 3.0
        assert len(accepted) == 2
    finally:
        stop.set()
        thread.join(timeout=2)
    assert not thread.is_alive()


def test_deadline_guard_attaches_tls_socket_and_shuts_it_down() -> None:
    raw, peer = socket.socketpair()
    tls = ssl.create_default_context().wrap_socket(
        raw, server_hostname="x", do_handshake_on_connect=False
    )
    guard = app.http._DeadlineGuard(60)
    try:
        peer.settimeout(1)
        stream = SimpleNamespace(get_extra_info=lambda key: tls if key == "socket" else None)
        response = httpx.Response(200, extensions={"network_stream": stream})
        guard.attach_response(response)
        guard._expire()
        assert peer.recv(1) == b""
    finally:
        guard.close()
        tls.close()
        peer.close()


def test_deadline_guard_ignores_closed_response_socket() -> None:
    raw, peer = socket.socketpair()
    raw.close()
    guard = app.http._DeadlineGuard(60)
    try:
        stream = SimpleNamespace(get_extra_info=lambda key: raw)
        guard.attach_response(httpx.Response(200, extensions={"network_stream": stream}))
    finally:
        guard.close()
        peer.close()


def test_data_after_compressed_end_is_limited() -> None:
    # 展開器は gzip の終わりの後ろに届いたデータを、出力なしで内部にためる。展開後のバイト数は
    # 増えないので、展開の前の受信量も上限で止める(GH#203)
    head = gzip.compress(b"<rss/>")
    trailing = ChunkStream(bytes(1024 * 1024), count=2 * MAX_RESPONSE_BYTES // (1024 * 1024))

    class GzipThenTrailing(httpx.SyncByteStream):
        def __iter__(self):
            yield head
            yield from trailing

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-encoding": "gzip"}, stream=GzipThenTrailing())

    with pytest.raises(ResponseTooLargeError, match="上限"):
        make_client(handler).get("https://example.com/trailing")
    # gzip の分があるので、後ろのデータの 10 MiB 目で上限を超えて読むのをやめる
    assert trailing.sent == MAX_RESPONSE_BYTES // (1024 * 1024)


@pytest.mark.parametrize("encoding", ["gzip, gzip", "deflate, gzip", "br", "zstd"])
def test_unboundable_content_encoding_is_rejected(encoding: str) -> None:
    # 重ねた符号化は 1 段目の展開分をまとめて次の段で展開し、br / zstd は展開比が大きい。
    # 展開後の大きさを抑えられないので、展開せずにそのソース・記事の失敗にする(GH#203)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(
            200, headers={"content-encoding": encoding}, stream=httpx.ByteStream(b"\x1f\x8b")
        )

    with pytest.raises(FatalError, match="Content-Encoding"):
        make_client(handler).get("https://example.com/bomb")
    assert len(calls) == 1


def test_unknown_content_encoding_passes_through() -> None:
    # httpx が展開しない誤った値(実在のサーバが送ることがある)は、従来どおり本文をそのまま返す
    fetched = make_client(
        lambda request: httpx.Response(
            200, headers={"content-encoding": "utf-8"}, content=b"<rss/>"
        )
    ).get("https://example.com/feed")
    assert fetched.response.content == b"<rss/>"


def test_accept_encoding_is_limited_to_gzip_and_deflate(monkeypatch) -> None:
    # httpx は br / zstd の展開器を入れると求める符号化に加える。入れた環境でも、上で受けない
    # 符号化を求めない(GH#203)
    monkeypatch.setattr(httpx._client, "ACCEPT_ENCODING", "gzip, deflate, br, zstd")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    make_client(handler).get("https://example.com/")
    assert seen[0].headers["accept-encoding"] == "gzip, deflate"


def test_slow_domain_waits_between_requests() -> None:
    # Reddit は名乗らない取得を時計の 1 分に 1 回しか受けない(GH#424)。前の取得の終わりから
    # 61 秒を空ける。subdomain も同じ枠に数え、ほかの host は待たない
    clock = FakeClock()
    seen: list[tuple[str, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.headers["host"], clock.now))
        if request.url.path == "/fail":
            raise httpx.ConnectError("接続できない")
        return httpx.Response(200)

    reddit = {"www.reddit.com": ["151.101.1.140"], "old.reddit.com": ["151.101.1.140"]}
    client = make_client(handler, hosts=reddit, clock=clock)
    client.get("https://www.reddit.com/r/a/top/.rss")
    clock.now += 10
    client.get("https://example.com/")
    client.get("https://old.reddit.com/r/b/top/.rss")
    with pytest.raises(RetryableError):
        client.get("https://www.reddit.com/fail", retries=0)
    client.get("https://www.reddit.com/r/c/top/.rss")  # 失敗した取得の後も空ける
    clock.now += 100
    client.get("https://www.reddit.com/r/d/top/.rss")  # 間が空いていれば待たない

    assert seen == [
        ("www.reddit.com", 0.0),
        ("example.com", 10.0),
        ("old.reddit.com", 61.0),
        ("www.reddit.com", 122.0),
        ("www.reddit.com", 183.0),
        ("www.reddit.com", 283.0),
    ]
    assert clock.sleeps == [51.0, 61.0, 61.0]


def test_slow_domain_paces_retries_outside_the_deadline(monkeypatch) -> None:
    # リトライも 1 回に数えて 61 秒空ける。待った分は取得の期限(60 秒)を後ろへずらすので、
    # 期限の切れにならない(GH#424)
    monkeypatch.setattr(app.http.random, "random", lambda: 0.0)
    clock = FakeClock()
    seen: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(clock.now)
        return httpx.Response(200 if request.url.path == "/ok" else 500)

    client = make_client(handler, hosts={"www.reddit.com": ["151.101.1.140"]}, clock=clock)
    client.get("https://www.reddit.com/ok")
    with pytest.raises(RetryableError, match="リトライ上限"):
        client.get("https://www.reddit.com/r/a/top/.rss")  # 既定の retries=2

    assert seen == [0.0, 61.0, 122.0, 183.0]
    # 1 回目の前に 61 秒、リトライの前は通常のバックオフ(1 秒・4 秒)の残りを待つ
    assert clock.sleeps == [61.0, 1.0, 60.0, 4.0, 57.0]


def test_slow_domain_paces_redirect_hops() -> None:
    # 短縮 URL などの転送先が Reddit でも、そのホップを 1 回に数えて間を空ける(GH#424)
    clock = FakeClock()
    seen: list[tuple[str, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.headers["host"], clock.now))
        if request.headers["host"] == "cdn.example":
            return httpx.Response(
                301, headers={"location": "https://www.reddit.com/r/a/comments/1/"}
            )
        return httpx.Response(200)

    client = make_client(handler, hosts={"www.reddit.com": ["151.101.1.140"]}, clock=clock)
    client.get("https://www.reddit.com/r/b/top/.rss")
    resolved = client.resolve_short_url("https://cdn.example/s")
    client.get("https://www.reddit.com/r/c/top/.rss")

    assert resolved == "https://www.reddit.com/r/a/comments/1/"
    assert seen == [
        ("www.reddit.com", 0.0),
        ("cdn.example", 0.0),
        ("www.reddit.com", 61.0),  # 期限(60 秒)より長く待っても、期限の切れにならない
        ("www.reddit.com", 122.0),
    ]


def test_is_slow_host_matches_the_domain_and_subdomains() -> None:
    assert is_slow_host("https://www.reddit.com/r/a/")
    assert is_slow_host("https://reddit.com/r/a/")
    assert not is_slow_host("https://notreddit.com/r/a/")
    assert not is_slow_host("https://i.redd.it/x.png")
    assert not is_slow_host("http://[::1")  # 分解できない URL は取得の側で失敗にする


def test_client_headers_keep_the_usual_order() -> None:
    # Accept-Encoding を User-Agent の後ろに送ると、Reddit は bot と見て 403 を返す(GH#424)。
    # Host は IP の pin で最後に付く(Host の位置は結果に関係しなかった)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    make_client(handler).get("https://example.com/feed")
    assert [(k.decode().lower(), v.decode()) for k, v in seen[0].headers.raw] == [
        ("accept", "*/*"),
        ("accept-encoding", "gzip, deflate"),
        ("connection", "keep-alive"),
        ("user-agent", USER_AGENT),
        ("host", "example.com"),
    ]


def test_compressed_body_within_limit_is_decoded() -> None:
    # ストリーミングで読んだ本文も、従来どおり展開した content / text として返す
    body = "本文".encode() * 1000

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-encoding": "gzip", "content-type": "text/html; charset=utf-8"},
            stream=httpx.ByteStream(gzip.compress(body)),
        )

    fetched = make_client(handler).get("https://example.com/gz")
    assert fetched.response.content == body
    assert fetched.response.text == "本文" * 1000


def test_slow_body_stops_at_deadline() -> None:
    # 少しずつ送り続ける応答は read timeout では切れない。受信のたびに期限を見る(GH#203)。
    # 実際の接続は期限に切るので受信の途中で止まる(下の実ソケットのテスト)。ここでは
    # 受信の後の検査を見るため、chunk の到着で時計を進める
    clock = FakeClock()
    calls = []

    def advance() -> None:
        clock.now += READ_TIMEOUT_S - 5  # read timeout の内側で 1 chunk ずつ届く

    stream = ChunkStream(b"x", count=10, on_chunk=advance)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, stream=stream)

    with pytest.raises(FetchDeadlineError, match="期限"):
        make_client(handler, clock=clock).get("https://example.com/slow")
    assert stream.sent == 3  # 25s・50s・75s。期限 60s を越えた chunk で止まる
    assert len(calls) == 1  # 期限の超過はリトライしない
    assert clock.sleeps == []


def serve_once(respond) -> int:
    """127.0.0.1 で 1 回だけ応答する TCP サーバ。respond(conn) が応答を書く。port を返す。"""
    server = socket.create_server(("127.0.0.1", 0))

    def run() -> None:
        with server:
            conn, _ = server.accept()
            with conn, contextlib.suppress(OSError):  # クライアントが接続を切った
                conn.recv(65536)  # リクエスト
                respond(conn)

    threading.Thread(target=run, daemon=True).start()
    return server.getsockname()[1]


def make_local_client(monkeypatch, deadline_s: float) -> HttpClient:
    # 実 transport で検査する。SSRF ガードは loopback を拒むので、接続先の検証だけを差し替える
    monkeypatch.setattr(app.http, "FETCH_DEADLINE_S", deadline_s)
    client = HttpClient(sleep=lambda _s: None)
    monkeypatch.setattr(client, "_check_target", lambda url, deadline, label: "127.0.0.1")
    return client


def test_slow_headers_are_cut_at_deadline(monkeypatch) -> None:
    # ヘッダを少しずつ送り続ける相手は read timeout では切れない。期限に接続を切る(GH#203)
    def respond(conn: socket.socket) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
        for _ in range(60):  # 0.1s ごとに 1 バイト。切られなければ 6s 続く
            conn.sendall(b"a")
            time.sleep(0.1)

    port = serve_once(respond)
    client = make_local_client(monkeypatch, 1.0)
    started = time.monotonic()
    with pytest.raises(FetchDeadlineError, match="を超過"):  # リトライの失敗にしない
        client.get(f"http://local.example:{port}/feed")
    assert time.monotonic() - started < 3.0


def test_body_cut_at_deadline_is_not_taken_as_complete(monkeypatch) -> None:
    # 接続を閉じて終わる本文(Content-Length なし)を期限で切ったとき、切った接続の終わりを
    # 本文の終わりと取り違えて途中までの本文を返さない(GH#203)
    def respond(conn: socket.socket) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\npartial")
        time.sleep(0.3)
        conn.sendall(b"-more")
        time.sleep(3)  # 止まる。read timeout(期限の残り)より先に期限が来る

    port = serve_once(respond)
    client = make_local_client(monkeypatch, 1.0)
    with pytest.raises(FetchDeadlineError, match="期限"):
        client.get(f"http://local.example:{port}/article")


def test_slow_name_resolution_is_abandoned_at_deadline(monkeypatch) -> None:
    # 名前解決が返らなくても期限で待つのをやめる。失敗したホストは文言に残す(GH#188・GH#203)
    monkeypatch.setattr(app.http, "FETCH_DEADLINE_S", 0.5)
    release = threading.Event()

    def resolve(host: str) -> list[str]:
        release.wait(5)  # 応答しない resolver
        raise OSError("timed out")

    client = HttpClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        resolve_host=resolve,
        sleep=lambda _s: None,
    )
    started = time.monotonic()
    try:
        with pytest.raises(FetchDeadlineError, match="slow-dns.example"):
            client.get("https://slow-dns.example/")
        assert time.monotonic() - started < 2.0
    finally:
        release.set()


def test_stalled_name_resolutions_do_not_pile_up(monkeypatch) -> None:
    # 期限で見捨てた名前解決のスレッドは止められない。返らない名前解決が続いても、スレッドを
    # 上限より増やさず、埋まっている間は待たずに名前解決の失敗にする(GH#188・GH#203)
    monkeypatch.setattr(app.http, "FETCH_DEADLINE_S", 0.2)
    monkeypatch.setattr(app.http, "_resolver_slots", threading.BoundedSemaphore(2))
    release = threading.Event()
    stalled: list[str] = []

    def resolve(host: str) -> list[str]:
        if host in PUBLIC:
            return PUBLIC[host]
        stalled.append(host)
        release.wait(10)  # 応答しない resolver
        raise OSError("timed out")

    client = HttpClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        resolve_host=resolve,
        sleep=lambda _s: None,
    )
    try:
        for _ in range(2):  # 期限で見捨てたスレッドが上限の 2 本まで残る
            with pytest.raises(FetchDeadlineError, match="名前解決が終わらない"):
                client.get("https://slow-dns.example/")
        monkeypatch.setattr(app.http, "FETCH_DEADLINE_S", 60)
        started = time.monotonic()
        with pytest.raises(RetryableError, match="リトライ上限") as excinfo:
            client.get("https://slow-dns.example/")
        assert time.monotonic() - started < 2.0  # 名前解決を待たない
        assert "DNS 解決失敗: slow-dns.example" in str(excinfo.value)  # GH#188 の文言
        assert len(stalled) == 2  # GH#188 の再試行でもスレッドは増えない
    finally:
        release.set()
    for worker in threading.enumerate():
        if worker.name == "resolve-host":
            worker.join(10)
    # 止まっていた名前解決が終われば、また引ける
    assert client.get("https://example.com/").response.status_code == 200


def test_resolver_slot_is_returned_when_thread_cannot_start(monkeypatch) -> None:
    # 名前解決のスレッドを作れなかったときも枠を返す。返さないと枠が尽き、以後ずっと引けない
    monkeypatch.setattr(app.http, "_resolver_slots", threading.BoundedSemaphore(1))
    client = make_client(lambda request: httpx.Response(200))

    def cannot_start(self) -> None:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "start", cannot_start)
        with pytest.raises(RuntimeError):
            client.get("https://example.com/")
    assert client.get("https://example.com/").response.status_code == 200


@pytest.mark.parametrize("empty_result", [False, True])
def test_transient_dns_failure_then_success(empty_result: bool) -> None:
    # 最初の名前解決だけが失敗し、次で回復する(スリープ復帰直後など。GH#188)
    resolved: list[str] = []

    def resolve(host: str) -> list[str]:
        resolved.append(host)
        if len(resolved) == 1:
            if empty_result:
                return []  # 解決結果が空
            raise OSError("temporary failure in name resolution")
        return PUBLIC[host]

    sleeps: list[float] = []
    client = HttpClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        resolve_host=resolve,
        sleep=sleeps.append,
    )
    fetched = client.get("https://example.com/")
    assert fetched.response.status_code == 200
    assert resolved == ["example.com", "example.com"]
    assert len(sleeps) == 1
    assert 1.0 <= sleeps[0] < 2.0  # 他の一時失敗と同じバックオフ1回目 = 1s + jitter


def test_persistent_dns_failure_exhausts_retries() -> None:
    resolved: list[str] = []

    def resolve(host: str) -> list[str]:
        resolved.append(host)
        raise OSError(f"unknown host {host}")

    sleeps: list[float] = []
    client = HttpClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        resolve_host=resolve,
        sleep=sleeps.append,
    )
    with pytest.raises(RetryableError, match="リトライ上限") as excinfo:
        client.get("https://nxdomain.example/")
    assert len(resolved) == 3  # 初回 + 2回(他の一時失敗と同じ回数)
    assert len(sleeps) == 2
    assert 1.0 <= sleeps[0] < 2.0
    assert 4.0 <= sleeps[1] < 5.0  # 1s→4s + jitter
    # 呼び出し側は例外の型と文字列だけを記録するため、DNS の原因を文言に残す
    assert "DNS 解決失敗: nxdomain.example" in str(excinfo.value)


def test_dns_failure_on_redirect_hop_names_failed_host() -> None:
    # 記録される文字列に元 URL しか無いと、どのホップのホストが引けなかったか分からない
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["host"])
        return httpx.Response(302, headers={"location": "https://gone.example/a"})

    with pytest.raises(RetryableError, match="リトライ上限") as excinfo:
        make_client(handler, sleeps=[]).get("https://example.com/short")
    assert calls == ["example.com"] * 3  # 試行ごとに元 URL からたどり直す
    assert "DNS 解決失敗: gone.example" in str(excinfo.value)


def test_resolve_short_url_returns_final() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("host", "").startswith("example.com"):
            return httpx.Response(301, headers={"location": "https://cdn.example/article"})
        return httpx.Response(200)

    assert (
        make_client(handler).resolve_short_url("https://example.com/x")
        == "https://cdn.example/article"
    )


def test_resolve_short_url_unfollowable_target_is_value_error() -> None:
    # 正規化は resolver の ValueError をその記事だけの error にする(GH#186・#691)
    handler = lambda request: httpx.Response(301, headers={"location": "ftp://cdn.example/a"})  # noqa: E731
    with pytest.raises(ValueError, match="1 回目の転送先を取りに行けない") as excinfo:
        make_client(handler).resolve_short_url("https://example.com/x")
    assert not isinstance(excinfo.value, FatalError)


def test_resolve_short_url_does_not_read_bodies() -> None:
    # 転送はヘッダで判定し、転送の応答・転送先の本文は読まずに閉じる。転送先が上限を超える
    # PDF などでも URL は解決できる(GH#328)
    redirect_body = ChunkStream(b"x" * (1024 * 1024), count=None)
    final_body = ChunkStream(b"x" * (1024 * 1024), count=None)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("host", "").startswith("example.com"):
            return httpx.Response(
                301, headers={"location": "https://cdn.example/big.pdf"}, stream=redirect_body
            )
        return httpx.Response(200, stream=final_body)

    assert (
        make_client(handler).resolve_short_url("https://example.com/x")
        == "https://cdn.example/big.pdf"
    )
    assert redirect_body.sent == 0
    assert final_body.sent == 0
    assert redirect_body.closed  # 未読の応答も接続ごと解放する
    assert final_body.closed


def test_resolve_short_url_rechecks_each_hop() -> None:
    # 本文を読まなくても、各ホップの接続先の検証は get と同じに行う。拒んだときも、直前の
    # 転送の応答は読まずに閉じてある(GH#328)
    redirect_body = ChunkStream(b"x" * (1024 * 1024), count=None)
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.headers["host"])
        return httpx.Response(
            302, headers={"location": "http://internal.example/admin"}, stream=redirect_body
        )

    client = make_client(handler, hosts={"internal.example": ["192.168.0.10"]})
    with pytest.raises(SsrfBlockedError):
        client.resolve_short_url("https://example.com/short")
    assert requested == ["example.com"]  # 拒んだ転送先へは接続しない
    assert redirect_body.sent == 0
    assert redirect_body.closed


def test_connection_pinned_to_validated_ip() -> None:
    # DNS rebinding 対策: 実接続は検証済み IP 宛て、Host ヘッダ+SNI は元ホスト名
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    make_client(handler).get("https://example.com/feed?q=1")

    request = seen[0]
    assert request.url.host == "93.184.216.34"  # 検証した IP に接続
    assert request.url.path == "/feed"
    assert request.url.query == b"q=1"
    assert request.headers["host"] == "example.com"
    assert request.extensions.get("sni_hostname") == "example.com"


def test_pinned_host_header_keeps_nondefault_port() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    make_client(handler).get("http://example.com:8080/x")
    assert seen[0].url.host == "93.184.216.34"
    assert seen[0].url.port == 8080
    assert seen[0].headers["host"] == "example.com:8080"
    assert "sni_hostname" not in seen[0].extensions  # http は SNI 不要


def test_pinned_ipv6_is_bracketed() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    make_client(handler, hosts={"v6.example": ["2606:2800:220:1:248:1893:25c8:1946"]}).get(
        "https://v6.example/a"
    )
    assert seen[0].url.host == "2606:2800:220:1:248:1893:25c8:1946"
    assert seen[0].headers["host"] == "v6.example"


def test_redirect_hops_are_each_pinned() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.headers.get("host", "").startswith("example.com"):
            return httpx.Response(302, headers={"location": "https://cdn.example/new"})
        return httpx.Response(200)

    make_client(handler).get("https://example.com/old")
    assert [r.url.host for r in seen] == ["93.184.216.34", "93.184.216.35"]
    assert [r.headers["host"] for r in seen] == ["example.com", "cdn.example"]


def test_invalid_port_is_fatal() -> None:
    with pytest.raises(FatalError, match="ポート"):
        make_client(lambda request: httpx.Response(200)).get("https://example.com:99999/")


def test_cookies_do_not_leak_across_hosts_pinned_to_same_ip() -> None:
    # 同一 IP に pin された別ホストへ cookie が流れない(cross-origin 状態共有の遮断)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.headers["host"] == "a.example":
            return httpx.Response(200, headers={"set-cookie": "session=secret"})
        return httpx.Response(200)

    client = make_client(
        handler, hosts={"a.example": ["93.184.216.34"], "b.example": ["93.184.216.34"]}
    )
    client.get("https://a.example/login")
    client.get("https://b.example/feed")
    client.get("https://a.example/again")  # 同一ホストの再訪でも毎回破棄

    assert all("cookie" not in request.headers for request in seen)


def test_keepalive_disabled_for_pinned_connections() -> None:
    # 接続プールのキーは IP origin になるため keep-alive を切る(TLS/SNI 再利用の防止)。
    # httpx は Limits を公開属性に持たないため、実 transport のプール設定で検証する
    pool = HttpClient()._client._transport._pool
    assert pool._max_keepalive_connections == 0
