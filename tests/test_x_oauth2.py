import base64
import hashlib
import os
import socket
import stat
import threading
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import pytest

from app.connectors import x_oauth2
from app.connectors.x_oauth2 import (
    OAUTH2_SCOPES,
    TOKEN_URL,
    USERS_ME_URL,
    CallbackServer,
    XOAuth2Error,
    XOAuth2Session,
    XOAuth2Token,
    build_authorize_url,
    exchange_code,
    fetch_me,
    generate_pkce,
    load_token,
    refresh_token_grant,
    run_authorization_flow,
    save_token,
    token_path,
)
from app.http import MAX_RESPONSE_BYTES

NOW = datetime(2026, 7, 13, 12, 0, 0, tzinfo=UTC)


def make_token(expires_at: str = "2026-07-13T14:00:00Z") -> XOAuth2Token:
    return XOAuth2Token(
        access_token="at-1",
        refresh_token="rt-1",
        expires_at=expires_at,
        scope=" ".join(OAUTH2_SCOPES),
    )


def token_response(n: int) -> dict:
    return {
        "access_token": f"at-{n}",
        "refresh_token": f"rt-{n}",
        "expires_in": 7200,
        "scope": " ".join(OAUTH2_SCOPES),
        "token_type": "bearer",
    }


# --- PKCE / 認可 URL ---


def test_pkce_challenge_is_s256_of_verifier() -> None:
    verifier, challenge = generate_pkce()
    assert 43 <= len(verifier) <= 128  # RFC 7636 の値域
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    assert challenge == expected
    assert "=" not in challenge  # padding なし(base64url)


def test_authorize_url_contains_required_params() -> None:
    url = build_authorize_url("cid", "http://127.0.0.1:8791/callback", "st", "ch")
    parsed = urlsplit(url)
    params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    assert parsed.scheme == "https"
    assert params["response_type"] == "code"
    assert params["client_id"] == "cid"
    assert params["redirect_uri"] == "http://127.0.0.1:8791/callback"
    assert params["state"] == "st"
    assert params["code_challenge"] == "ch"
    assert params["code_challenge_method"] == "S256"
    # 取込に必要な全 scope + refresh 用 offline.access(2h 失効のため無人 run に必須)
    assert set(params["scope"].split()) == set(OAUTH2_SCOPES)


# --- token の永続化 ---


def test_token_save_load_roundtrip_with_0600(tmp_path: Path) -> None:
    token = make_token()
    save_token(tmp_path, token)
    path = token_path(tmp_path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_token(tmp_path) == token
    assert not list(tmp_path.glob("*.tmp"))  # 一時ファイルを残さない


def test_load_token_absent_returns_none(tmp_path: Path) -> None:
    assert load_token(tmp_path) is None


def test_load_token_corrupted_fails_fast(tmp_path: Path) -> None:
    token_path(tmp_path).write_text('{"access_token": "at"}', encoding="utf-8")  # キー欠落
    token_path(tmp_path).chmod(0o600)
    with pytest.raises(XOAuth2Error, match="壊れている"):
        load_token(tmp_path)


def test_load_token_semantic_corruption_fails_fast(tmp_path: Path) -> None:
    save_token(tmp_path, make_token(expires_at="not-a-date"))
    with pytest.raises(XOAuth2Error, match="壊れている"):
        load_token(tmp_path)


def test_load_token_rejects_loose_permissions(tmp_path: Path) -> None:
    save_token(tmp_path, make_token())
    token_path(tmp_path).chmod(0o644)
    with pytest.raises(XOAuth2Error, match="パーミッション"):
        load_token(tmp_path)


def test_load_token_rejects_symlink(tmp_path: Path) -> None:
    real = tmp_path / "elsewhere.json"
    real.write_text("{}", encoding="utf-8")
    token_path(tmp_path).symlink_to(real)
    with pytest.raises(XOAuth2Error, match="symlink"):
        load_token(tmp_path)


def test_load_token_rejects_naive_expires_at_and_missing_scope(tmp_path: Path) -> None:
    # naive 日時は失効判定の aware 比較で TypeError になる前に load で拒否する
    save_token(tmp_path, make_token(expires_at="2026-07-13T14:00:00"))
    with pytest.raises(XOAuth2Error, match="壊れている"):
        load_token(tmp_path)
    # 必要 scope を欠く保存済み token も再認可へ誘導(S1b の取込だけが失敗する事故防止)
    save_token(
        tmp_path,
        XOAuth2Token(
            access_token="at",
            refresh_token="rt",
            expires_at="2026-07-13T14:00:00Z",
            scope="users.read offline.access",
        ),
    )
    with pytest.raises(XOAuth2Error, match="壊れている"):
        load_token(tmp_path)


# --- token エンドポイント ---


def capture_transport(captured: list[httpx.Request], response_body: dict, status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(status, json=response_body)

    return httpx.MockTransport(handler)


def test_exchange_code_public_client_sends_client_id_in_body() -> None:
    captured: list[httpx.Request] = []
    client = httpx.Client(transport=capture_transport(captured, token_response(1)))
    token = exchange_code(
        client,
        client_id="cid",
        client_secret=None,
        code="the-code",
        redirect_uri="http://127.0.0.1:8791/callback",
        code_verifier="the-verifier",
    )
    assert token.access_token == "at-1" and token.refresh_token == "rt-1"
    request = captured[0]
    assert str(request.url) == TOKEN_URL
    form = dict(parse_qsl(request.content.decode()))
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == "the-code"
    assert form["code_verifier"] == "the-verifier"
    assert form["client_id"] == "cid"  # public client は body
    assert "Authorization" not in request.headers


def test_exchange_code_confidential_client_uses_basic_auth() -> None:
    captured: list[httpx.Request] = []
    client = httpx.Client(transport=capture_transport(captured, token_response(1)))
    exchange_code(
        client,
        client_id="cid",
        client_secret="sec",
        code="c",
        redirect_uri="r",
        code_verifier="v",
    )
    request = captured[0]
    basic = base64.b64encode(b"cid:sec").decode()
    assert request.headers["Authorization"] == f"Basic {basic}"
    form = dict(parse_qsl(request.content.decode()))
    assert "client_id" not in form  # confidential は Basic のみ


def test_missing_refresh_token_in_response_rejected() -> None:
    body = {"access_token": "at", "expires_in": 7200}  # offline.access 欠落の応答
    client = httpx.Client(transport=capture_transport([], body))
    with pytest.raises(XOAuth2Error, match="offline.access"):
        refresh_token_grant(
            client,
            client_id="cid",
            client_secret=None,
            refresh_token="rt",
            fallback_scope=" ".join(OAUTH2_SCOPES),
        )


def test_scope_shrink_rejected_without_leaking(tmp_path: Path) -> None:
    # scope 縮小を「認可完了」で保存しない(S1b の取込だけが後で失敗する事故防止)
    body = {**token_response(1), "scope": "users.read offline.access"}
    client = httpx.Client(transport=capture_transport([], body))
    with pytest.raises(XOAuth2Error, match="bookmark.read"):
        exchange_code(
            client,
            client_id="cid",
            client_secret=None,
            code="c",
            redirect_uri="r",
            code_verifier="v",
        )


def test_refresh_response_without_scope_keeps_stored_scope() -> None:
    body = {k: v for k, v in token_response(2).items() if k != "scope"}
    client = httpx.Client(transport=capture_transport([], body))
    token = refresh_token_grant(
        client,
        client_id="cid",
        client_secret=None,
        refresh_token="rt",
        fallback_scope=" ".join(OAUTH2_SCOPES),
    )
    assert token.scope == " ".join(OAUTH2_SCOPES)  # 省略時は検証済みの値を維持


def test_error_body_not_reflected_in_exception() -> None:
    # エラー本文は untrusted(gateway が要求内容を任意フィールドに反射しうる)。
    # 既知の OAuth error code の allowlist 一致以外は固定文言(error 欄自体の反射も遮断)
    sentinel = "SECRET-REFRESH-TOKEN-VALUE"
    for body in (
        {"error": "invalid_grant", "error_description": f"bad token {sentinel}"},
        {"error": sentinel},  # error 欄そのものに反射されるケース
        {"title": sentinel},
    ):
        client = httpx.Client(transport=capture_transport([], body, status=400))
        with pytest.raises(XOAuth2Error) as exc_info:
            exchange_code(
                client,
                client_id="cid",
                client_secret=None,
                code="c",
                redirect_uri="r",
                code_verifier="v",
            )
        assert sentinel not in str(exc_info.value)
    # allowlist 一致は code を表示する(診断可能性は保つ)
    client = httpx.Client(transport=capture_transport([], {"error": "invalid_grant"}, status=400))
    with pytest.raises(XOAuth2Error, match="invalid_grant"):
        exchange_code(
            client,
            client_id="cid",
            client_secret=None,
            code="c",
            redirect_uri="r",
            code_verifier="v",
        )


def test_token_endpoint_error_surfaces_status() -> None:
    client = httpx.Client(transport=capture_transport([], {"error": "invalid_request"}, status=400))
    with pytest.raises(XOAuth2Error, match="400"):
        exchange_code(
            client,
            client_id="cid",
            client_secret=None,
            code="c",
            redirect_uri="r",
            code_verifier="v",
        )


def test_token_endpoint_transport_error_is_classified_without_chaining() -> None:
    # GH#330: token エンドポイントの通信の失敗も XOAuth2Error にする(素の httpx の例外は取込の
    # kind 単位の隔離を抜ける)。要求は資格情報を持つので、元の例外の文はつながない
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("secret-in-transport-message", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(XOAuth2Error, match="ReadTimeout") as caught:
        refresh_token_grant(
            client,
            client_id="cid",
            client_secret="cs",
            refresh_token="rt",
            fallback_scope=" ".join(OAUTH2_SCOPES),
        )
    assert "secret-in-transport-message" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__  # traceback に元の例外を出さない


def test_session_refresh_transport_error_guides_reauth(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"data": {"username": "kosako"}})

    token = make_token(expires_at="2026-07-13T11:00:00Z")  # 失効済み
    session = make_session(tmp_path, httpx.MockTransport(handler), token)
    with pytest.raises(XOAuth2Error, match="refresh 失敗.*ConnectError"):
        session.get(USERS_ME_URL)


# --- セッション(refresh・リトライ) ---


def make_session(tmp_path: Path, transport: httpx.MockTransport, token: XOAuth2Token):
    return XOAuth2Session(
        client=httpx.Client(transport=transport),
        config_dir=tmp_path,
        client_id="cid",
        client_secret=None,
        token=token,
        sleep=lambda _s: None,
        now=lambda: NOW,
    )


@pytest.mark.parametrize("slow", [False, True])
@pytest.mark.parametrize("token_request", [False, True])
def test_oauth2_direct_responses_stop_at_bounds(
    tmp_path: Path, slow: bool, token_request: bool
) -> None:
    now = [0.0]
    calls = []

    class UnendingStream(httpx.SyncByteStream):
        sent = 0

        def __iter__(self):
            while True:
                self.sent += 1
                if slow:
                    now[0] += 25
                yield b"x" if slow else bytes(1024 * 1024)

    stream = UnendingStream()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, stream=stream)

    transport = httpx.MockTransport(handler)
    if token_request:
        with httpx.Client(transport=transport) as client, pytest.raises(XOAuth2Error) as excinfo:
            refresh_token_grant(
                client,
                client_id="cid",
                client_secret=None,
                refresh_token="rt-1",
                fallback_scope=" ".join(OAUTH2_SCOPES),
                clock=lambda: now[0],
            )
    else:
        session = XOAuth2Session(
            client=httpx.Client(transport=transport),
            config_dir=tmp_path,
            client_id="cid",
            client_secret=None,
            token=make_token(),
            now=lambda: NOW,
            clock=lambda: now[0],
            sleep=lambda _s: None,
        )
        with pytest.raises(XOAuth2Error) as excinfo:
            session.get(USERS_ME_URL)
    expected = "FetchDeadlineError" if slow else "ResponseTooLargeError"
    assert expected in str(excinfo.value)
    assert stream.sent == (3 if slow else MAX_RESPONSE_BYTES // (1024 * 1024) + 1)
    assert len(calls) == 1


def test_session_refreshes_before_expiry_and_persists_rotation(tmp_path: Path) -> None:
    save_token(tmp_path, make_token())
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            calls.append("refresh")
            return httpx.Response(200, json=token_response(2))
        calls.append(request.headers["Authorization"])
        return httpx.Response(200, json={"data": {"username": "kosako"}})

    # 失効 2 分前(margin 5 分の内側)→ 先回り refresh が走る
    token = make_token(expires_at="2026-07-13T12:02:00Z")
    session = make_session(tmp_path, httpx.MockTransport(handler), token)
    assert fetch_me(session) == "kosako"
    assert calls == ["refresh", "Bearer at-2"]
    assert load_token(tmp_path).refresh_token == "rt-2"  # ローテーションを永続化


def test_session_retries_after_401_with_single_refresh(tmp_path: Path) -> None:
    save_token(tmp_path, make_token())
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            calls.append("refresh")
            return httpx.Response(200, json=token_response(2))
        calls.append("get")
        if len([c for c in calls if c == "get"]) == 1:
            return httpx.Response(401)  # margin 外でも失効しうる
        return httpx.Response(200, json={"data": {"username": "kosako"}})

    session = make_session(tmp_path, httpx.MockTransport(handler), make_token())
    assert fetch_me(session) == "kosako"
    assert calls == ["get", "refresh", "get"]


def test_session_refresh_failure_guides_reauth(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    token = make_token(expires_at="2026-07-13T11:00:00Z")  # 失効済み
    session = make_session(tmp_path, httpx.MockTransport(handler), token)
    with pytest.raises(XOAuth2Error, match="x-auth で再認可"):
        session.get(USERS_ME_URL)


def test_session_returns_429_without_retry(tmp_path: Path) -> None:
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(429)

    session = make_session(tmp_path, httpx.MockTransport(handler), make_token())
    assert session.get(USERS_ME_URL).status_code == 429
    assert len(attempts) == 1  # rate limit は待たず打ち切る(設計 02 §2 と同方針)


def test_session_retries_5xx_then_returns(tmp_path: Path) -> None:
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(500 if len(attempts) == 1 else 200, json={"data": {}})

    session = make_session(tmp_path, httpx.MockTransport(handler), make_token())
    assert session.get(USERS_ME_URL).status_code == 200
    assert len(attempts) == 2


def test_session_401_on_last_retry_attempt_still_refreshes_and_resends(tmp_path: Path) -> None:
    # 500→500→401(リトライ予算の最終試行で 401)でも refresh + 再送が走る(SF81-003)
    save_token(tmp_path, make_token())
    statuses = [500, 500, 401]
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            calls.append("refresh")
            return httpx.Response(200, json=token_response(2))
        calls.append("get")
        if statuses:
            return httpx.Response(statuses.pop(0))
        return httpx.Response(200, json={"data": {"username": "kosako"}})

    session = make_session(tmp_path, httpx.MockTransport(handler), make_token())
    assert fetch_me(session) == "kosako"
    assert calls == ["get", "get", "get", "refresh", "get"]


def test_session_401_after_refresh_returns_401_without_loop(tmp_path: Path) -> None:
    save_token(tmp_path, make_token())
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            calls.append("refresh")
            return httpx.Response(200, json=token_response(2))
        calls.append("get")
        return httpx.Response(401)

    session = make_session(tmp_path, httpx.MockTransport(handler), make_token())
    assert session.get(USERS_ME_URL).status_code == 401  # 恒久 401 はそのまま返す
    assert calls == ["get", "refresh", "get"]  # refresh は1回だけ(ループしない)


def test_refresh_adopts_token_rotated_by_other_process(tmp_path: Path) -> None:
    # 他プロセス(朝バッチ ⟷ doctor)が先に refresh 済みなら、使用済み refresh token を
    # 再送して invalid_grant にせず、ディスクの新 token を採用する(SF81-002)
    rotated = XOAuth2Token(
        access_token="at-2",
        refresh_token="rt-2",
        expires_at="2026-07-13T14:00:00Z",
        scope=" ".join(OAUTH2_SCOPES),
    )
    save_token(tmp_path, rotated)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            calls.append("refresh")  # 呼ばれてはいけない
            return httpx.Response(400, json={"error": "invalid_grant"})
        calls.append(request.headers["Authorization"])
        return httpx.Response(200, json={"data": {"username": "kosako"}})

    stale = make_token(expires_at="2026-07-13T11:00:00Z")  # 失効済みの旧 token(rt-1)
    session = make_session(tmp_path, httpx.MockTransport(handler), stale)
    assert fetch_me(session) == "kosako"
    assert calls == ["Bearer at-2"]  # ネットワーク refresh なしで新 token を採用


def test_refresh_adopts_rotated_expiring_token_and_refreshes_with_it(tmp_path: Path) -> None:
    # 他プロセスの新 token 自体も失効間近なら、旧(使用済み)でなく新 refresh token で
    # refresh を続行する(旧を再送すると invalid_grant で認可を失う)
    rotated_expiring = XOAuth2Token(
        access_token="at-2",
        refresh_token="rt-2",
        expires_at="2026-07-13T12:01:00Z",
        scope=" ".join(OAUTH2_SCOPES),  # margin 内
    )
    save_token(tmp_path, rotated_expiring)
    sent_refresh_tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            form = dict(parse_qsl(request.content.decode()))
            sent_refresh_tokens.append(form["refresh_token"])
            return httpx.Response(200, json=token_response(3))
        return httpx.Response(200, json={"data": {"username": "kosako"}})

    stale = make_token(expires_at="2026-07-13T11:00:00Z")  # 失効済みの旧 token(rt-1)
    session = make_session(tmp_path, httpx.MockTransport(handler), stale)
    assert fetch_me(session) == "kosako"
    assert sent_refresh_tokens == ["rt-2"]  # 使用済みの rt-1 を再送しない
    assert load_token(tmp_path).refresh_token == "rt-3"


def test_token_lock_is_exclusive_and_released(tmp_path: Path) -> None:
    import fcntl

    from app.connectors.x_oauth2 import LOCK_FILENAME, _token_lock

    lock_file = tmp_path / LOCK_FILENAME
    with _token_lock(tmp_path):
        fd = os.open(lock_file, os.O_WRONLY)
        with pytest.raises(BlockingIOError):  # 保持中は他者が取れない(排他)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.close(fd)
    fd = os.open(lock_file, os.O_WRONLY)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # 解放後は取れる
    os.close(fd)


def test_refresh_failure_releases_lock_for_next_attempt(tmp_path: Path) -> None:
    statuses = [400]  # 初回 refresh は失敗、次回は成功

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            if statuses:
                return httpx.Response(statuses.pop(0), json={"error": "server_error"})
            return httpx.Response(200, json=token_response(2))
        return httpx.Response(200, json={"data": {"username": "kosako"}})

    expired = make_token(expires_at="2026-07-13T11:00:00Z")
    session = make_session(tmp_path, httpx.MockTransport(handler), expired)
    with pytest.raises(XOAuth2Error, match="再認可"):
        session.get(USERS_ME_URL)
    assert fetch_me(session) == "kosako"  # 失敗後もロックが解放されており続行できる


def test_session_load_without_token_guides_auth(tmp_path: Path) -> None:
    with pytest.raises(XOAuth2Error, match="x-auth"):
        XOAuth2Session.load(
            client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))),
            config_dir=tmp_path,
            client_id="cid",
            client_secret=None,
        )


# --- callback サーバ ---


def hit(url: str) -> httpx.Response:
    # 実行環境の proxy 設定(HTTP_PROXY 等)を使わず、loopback の callback へ直接つなぐ(GH#258)
    with httpx.Client(trust_env=False) as client:
        return client.get(url, timeout=5)


@contextmanager
def running_callback(server: CallbackServer, results: dict, timeout_s: int = 10):
    """待ち受けを別のスレッドで動かす。test が途中で失敗しても、終わりを待ってから抜ける。"""

    def target() -> None:
        try:
            results["code"] = server.wait_for_code(timeout_s)
        except XOAuth2Error as e:
            results["error"] = str(e)

    thread = threading.Thread(target=target)
    thread.start()
    try:
        yield thread
    finally:
        thread.join(timeout=timeout_s + 10)


def test_callback_server_returns_code_and_ignores_other_paths() -> None:
    server = CallbackServer(0, "st")  # テストは空きポート(実フローは config の固定ポート)
    results: dict = {}
    with running_callback(server, results):
        hit(f"http://127.0.0.1:{server.port}/favicon.ico")  # ブラウザのノイズは無視
        response = hit(f"http://127.0.0.1:{server.port}/callback?code=abc&state=st")
    assert results["code"] == "abc"
    assert response.status_code == 200


def test_callback_server_ignores_forged_state_and_accepts_valid_one() -> None:
    # 偽 callback(state 不一致)は 400 で無視し、フローを中断・確定させない(SF81-007)
    server = CallbackServer(0, "expected")
    results: dict = {}
    with running_callback(server, results):
        forged = hit(f"http://127.0.0.1:{server.port}/callback?code=evil&state=forged")
        denial = hit(f"http://127.0.0.1:{server.port}/callback?error=denied&state=forged")
        response = hit(f"http://127.0.0.1:{server.port}/callback?code=abc&state=expected")
    assert forged.status_code == 400 and denial.status_code == 400
    assert response.status_code == 200
    assert results["code"] == "abc"  # 偽 code は採用されない


def test_callback_server_surfaces_denial_with_valid_state() -> None:
    server = CallbackServer(0, "st")
    results: dict = {}
    with running_callback(server, results):
        hit(f"http://127.0.0.1:{server.port}/callback?error=access_denied&state=st")
    assert "拒否" in results["error"]


def test_browser_gets_the_answer_before_the_flow_goes_on() -> None:
    server = CallbackServer(0, "st")
    with socket.create_connection(("127.0.0.1", server.port)) as browser:
        browser.sendall(b"GET /callback?code=abc&state=st HTTP/1.0\r\n\r\n")
        assert server.wait_for_code(timeout_s=10) == "abc"
        browser.settimeout(0.05)
        assert b" 200 " in browser.recv(100)


def test_idle_connection_does_not_block_the_callback() -> None:
    # つながったまま何も送らない接続が先にあっても、後から来た callback を受け取る(GH#862)
    server = CallbackServer(0, "st")
    results: dict = {}
    idle = socket.create_connection(("127.0.0.1", server.port))
    with idle, running_callback(server, results) as thread:
        response = hit(f"http://127.0.0.1:{server.port}/callback?code=abc&state=st")
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert (response.status_code, results) == (200, {"code": "abc"})


def test_idle_connection_is_closed(monkeypatch) -> None:
    monkeypatch.setattr(x_oauth2, "CALLBACK_READ_TIMEOUT_S", 0.2)
    server = CallbackServer(0, "st")
    idle = socket.create_connection(("127.0.0.1", server.port))
    with idle, running_callback(server, {}, timeout_s=1):
        idle.settimeout(5)
        assert idle.recv(1) == b""


@pytest.mark.parametrize("deadline_passes", [False, True])
def test_first_valid_callback_decides_even_while_it_is_answered(
    monkeypatch, deadline_passes
) -> None:
    # 拒否への応答を書いている間に成功が届いても、全体の期限になっても、先に届いた拒否のままにする
    answering, go_on = threading.Event(), threading.Event()
    send_response = BaseHTTPRequestHandler.send_response

    def slow_denial(self, *args) -> None:
        if "error=" in self.path:
            answering.set()
            go_on.wait(timeout=30)  # 下の待ち時間より長くする
        send_response(self, *args)

    monkeypatch.setattr(BaseHTTPRequestHandler, "send_response", slow_denial)
    server = CallbackServer(0, "st")
    results: dict = {}
    url = f"http://127.0.0.1:{server.port}/callback?state=st"
    denial = threading.Thread(target=hit, args=(f"{url}&error=access_denied",))
    with running_callback(server, results, timeout_s=3 if deadline_passes else 15) as thread:
        denial.start()
        try:
            assert answering.wait(timeout=10)
            assert hit(f"{url}&code=abc").status_code == 200
            # 期限までは、先に届いた方の応答を書き終えるのを待つ
            thread.join(timeout=10 if deadline_passes else 1)
            assert thread.is_alive() is not deadline_passes
        finally:
            go_on.set()
            denial.join(timeout=10)
    assert "拒否" in results["error"] and "code" not in results


@pytest.mark.parametrize("sent", [b"", b"GET /callback?code=abc&state=st HTTP/1.1\r\nA: "])
def test_unfinished_connection_does_not_extend_the_deadline(monkeypatch, sent) -> None:
    # 接続の期限は、下の待ち時間より長くする(接続が切れて終わるのを、期限どおりと取り違えない)
    monkeypatch.setattr(x_oauth2, "CALLBACK_READ_TIMEOUT_S", 30)
    server = CallbackServer(0, "st")
    results: dict = {}
    unfinished = socket.create_connection(("127.0.0.1", server.port))
    with unfinished, running_callback(server, results, timeout_s=1) as thread:
        unfinished.sendall(sent)
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert "受信できなかった" in results["error"]


# --- 認可フロー一気通貫(ブラウザの代わりに直接 callback を叩く) ---


def test_run_authorization_flow_end_to_end(tmp_path: Path) -> None:
    captured: list[httpx.Request] = []
    client = httpx.Client(transport=capture_transport(captured, token_response(1)))
    echoed: list[str] = []

    def fake_browser(url: str) -> None:
        params = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        # 別スレッドから、ユーザーの認可完了(redirect)を模す
        threading.Thread(
            target=lambda: hit(f"{params['redirect_uri']}?code=ok&state={params['state']}")
        ).start()

    token = run_authorization_flow(
        client,
        config_dir=tmp_path,
        client_id="cid",
        client_secret=None,
        callback_port=0,
        echo=echoed.append,
        open_browser=fake_browser,
        timeout_s=10,
    )
    assert token.access_token == "at-1"
    assert load_token(tmp_path) == token  # 保存済み
    form = dict(parse_qsl(captured[0].content.decode()))
    assert form["code"] == "ok"
    assert len(form["code_verifier"]) >= 43  # PKCE verifier が交換に使われている


# --- 再認可と並行する refresh(GH#233) ---


def approve_in_browser(before_redirect: Callable[[], None] = lambda: None):
    """open_browser の代わり。別スレッドで before_redirect のあと、認可完了の redirect を模す。"""

    def fake_browser(url: str) -> None:
        params = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}

        def user_approves() -> None:
            before_redirect()
            hit(f"{params['redirect_uri']}?code=ok&state={params['state']}")

        threading.Thread(target=user_approves).start()

    return fake_browser


def test_reauth_during_inflight_refresh_leaves_reauth_token_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 朝バッチ・doctor の refresh が token エンドポイントとの往復中(ロック保持中)に x-auth の
    # callback が届いても、再認可の交換・保存は refresh の保存の後に行う。最後に残る token は
    # 再認可のもの(古い認可の refresh の結果で上書きされない)。
    # GH#344: refresh を止めたまま、再認可が自分の fd の flock で実際に阻まれたことを確かめてから
    # refresh を進める(再認可がロックを取らずに交換へ進む回帰も、同じ合図で拾って落とす)
    import fcntl

    from app.connectors.x_oauth2 import LOCK_FILENAME

    save_token(tmp_path, make_token())  # 古い認可の token(rt-1)
    order: list[str] = []  # token エンドポイントが応答した順
    errors: list[BaseException] = []
    reauth_events: list[str] = []
    refresh_in_flight = threading.Event()
    release_refresh = threading.Event()
    reauth_progressed = threading.Event()  # 再認可が flock で阻まれた・交換に進んだ・終わった
    real_flock = fcntl.flock

    def batch_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            refresh_in_flight.set()
            # 往復の途中で止める。待ちが切れたら refresh を失敗させ、errors でテストを落とす
            # (切れたまま進むと、再認可が始まる前に refresh の保存が終わり順序を確かめられない)
            assert release_refresh.wait(timeout=10), "refresh の解放待ちが切れた"
            order.append("refresh")
            return httpx.Response(200, json=token_response(2))
        return httpx.Response(200, json={"data": {"username": "kosako"}})

    def reauth_handler(request: httpx.Request) -> httpx.Response:
        if not release_refresh.is_set():
            reauth_events.append("exchange")  # ロックを素通りした(refresh はまだ往復の途中)
            reauth_progressed.set()
        order.append("reauth")
        return httpx.Response(200, json=token_response(9))  # 再認可の token(rt-9)

    def observed_flock(fd: int, operation: int) -> None:
        if threading.current_thread().name != "reauth" or operation != fcntl.LOCK_EX:
            real_flock(fd, operation)
            return
        # 再認可が使う fd そのもので、先に非ブロッキングで試す。阻まれたら、ここからの
        # ブロッキングの取得は refresh の解放まで返らない(refresh は合図の後まで止まっている)
        try:
            real_flock(fd, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            reauth_events.append("blocked")
            reauth_progressed.set()
            real_flock(fd, operation)
        else:
            reauth_events.append("acquired")  # refresh がロックを持っていない
            reauth_progressed.set()

    monkeypatch.setattr(fcntl, "flock", observed_flock)
    expired = make_token(expires_at="2026-07-13T11:00:00Z")
    session = make_session(tmp_path, httpx.MockTransport(batch_handler), expired)

    def batch() -> None:
        try:
            fetch_me(session)  # 失効済み → refresh
        except BaseException as e:
            errors.append(e)

    def reauth() -> None:
        try:
            with httpx.Client(transport=httpx.MockTransport(reauth_handler)) as client:
                run_authorization_flow(
                    client,
                    config_dir=tmp_path,
                    client_id="cid",
                    client_secret=None,
                    callback_port=0,
                    echo=lambda _s: None,
                    open_browser=approve_in_browser(),
                    timeout_s=10,
                )
        except BaseException as e:
            errors.append(e)
        finally:
            reauth_progressed.set()  # 失敗で抜けても本体を待たせない(events で落ちる)

    batch_thread = threading.Thread(target=batch)
    reauth_thread = threading.Thread(target=reauth, name="reauth")
    batch_thread.start()
    try:
        assert refresh_in_flight.wait(timeout=10)
        # refresh が往復の途中にいる間、別の fd からはロックを取れない(実際に排他している)
        assert _token_lock_is_held(tmp_path / LOCK_FILENAME, real_flock)
        reauth_thread.start()
        assert reauth_progressed.wait(timeout=10)
        assert reauth_events == ["blocked"]  # refresh を進める前に、再認可は flock で待っている
    finally:
        release_refresh.set()
        batch_thread.join(timeout=10)
        if reauth_thread.ident is not None:  # 起動前のスレッドは join できない
            reauth_thread.join(timeout=10)
    assert not batch_thread.is_alive() and not reauth_thread.is_alive()
    assert errors == []
    assert reauth_events == ["blocked"]
    assert order == ["refresh", "reauth"]  # 交換は refresh の往復と保存が終わってから
    assert load_token(tmp_path).refresh_token == "rt-9"  # 再認可の token が残る
    assert not _token_lock_is_held(tmp_path / LOCK_FILENAME, real_flock)


def _token_lock_is_held(lock_path: Path, flock: Callable[[int, int], None]) -> bool:
    """独立した fd で非ブロッキングの排他ロックを試し、他が持っているかを返す(取れたらすぐ放す)。"""
    import fcntl

    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)  # close で flock は解放される
    return False


def test_reauth_does_not_hold_lock_while_waiting_for_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 本人がブラウザで認可している間はロックを持たない(その間の refresh を止めない)
    import fcntl

    from app.connectors.x_oauth2 import LOCK_FILENAME

    waiting = threading.Event()  # 認可側が callback 待ちに入った
    real_wait = CallbackServer.wait_for_code

    def observed_wait(self: CallbackServer, timeout_s: int) -> str:
        waiting.set()
        return real_wait(self, timeout_s)

    monkeypatch.setattr(CallbackServer, "wait_for_code", observed_wait)
    lock_state: list[str] = []

    def try_lock() -> None:
        # callback 待ちに入ってから確かめる(待ちに入る前にロックを取る回帰も見逃さない)
        if not waiting.wait(timeout=10):
            lock_state.append("unsynced")
            return
        fd = os.open(tmp_path / LOCK_FILENAME, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_state.append("free")
        except BlockingIOError:
            lock_state.append("held")
        finally:
            os.close(fd)

    with httpx.Client(transport=capture_transport([], token_response(1))) as client:
        token = run_authorization_flow(
            client,
            config_dir=tmp_path,
            client_id="cid",
            client_secret=None,
            callback_port=0,
            echo=lambda _s: None,
            open_browser=approve_in_browser(before_redirect=try_lock),
            timeout_s=10,
        )
    assert lock_state == ["free"]
    assert load_token(tmp_path) == token
