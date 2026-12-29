"""SSRF ガード付き共通 HTTP クライアント(設計 05 §8)。

外向き HTTP の全経路(RSS 取得・本文抽出・短縮 URL 展開)はここを通す:
- timeout: connect 10s / read 30s。加えて get 1 回の全体(名前解決・接続・受信・リダイレクト・
  リトライ・待機を含む)に期限 60s を付ける(GH#203)
- リトライ: 2回・指数バックオフ(1s→4s)+ jitter。429 は Retry-After 尊重(30s まで。より長い
  待ちを求められたら待たずに失敗)。恒久 4xx はリトライしない(ステータスの業務分類は呼び出し側)。
  試し直しを断る先(GDELT。GH#415)は get(retries=0) で 1 回だけ送る
- 本文はストリーミングで受け、受信量(展開前)か展開後が 10 MiB を超えたら読むのをやめて失敗に
  する。展開は少しずつ行い、上限の検査の前に巨大に展開しない(GH#203)。短縮 URL の展開は
  転送を各ホップのヘッダで判定し、本文は読まない(GH#328)。転送の応答(3xx)の本文は get でも
  読まない(転送先しか使わない。GH#691)
- SSRF ガード: DNS 解決後の接続先 IP が global でなければ拒否(is_global を基本にした
  allowlist 方式。private/loopback/link-local に加え shared address space 100.64.0.0/10 等
  のブラックリスト漏れも遮断)。リダイレクトは自動追跡せず各ホップで再検査する。
  接続は**検証済み IP にピン留め**する(URL ホストを IP に書き換え、Host ヘッダ+SNI で
  元ホスト名を維持)。検証と接続で DNS を別々に引くと、attacker 制御の DNS が
  1回目 public・2回目 private を返す rebinding で検査を回避できるため
- 取りに行けない形の URL と転送先(host が無い・http/https でない・ポートが不正・httpx が URL と
  して受けない・Location が無いか複数・転送の回数の超過)は、送らずに UnfollowableUrlError
  (FatalError)にし、リトライしない。送り直しても同じ結果になるため(GH#691)
"""

from __future__ import annotations

import contextlib
import ipaddress
import random
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from app.connectors.base import FatalError, RetryableError

CONNECT_TIMEOUT_S = 10
READ_TIMEOUT_S = 30
MAX_RETRIES = 2  # 初回 + リトライ2回
BACKOFF_S = (1.0, 4.0)
MAX_REDIRECTS = 5
USER_AGENT = "intel/0.1 (personal digest bot)"
# 接続先の応答で収集の資源を占有されないための上限(GH#203)。RSS・本文の HTML とも普通は
# 数 MB に収まるので、展開後の本文は 10 MiB まで。1 回の get の全体の期限は、read timeout の
# 2 回分とバックオフが収まる 60s。Retry-After は期限の中で 1 回待てる 30s まで
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
FETCH_DEADLINE_S = 60
MAX_RETRY_AFTER_S = 30
# 展開器へ渡す受信データの 1 回分。gzip / deflate の展開比は最大でも約 1032 倍なので、上限の
# 検査の前に 1 回で展開される量は 1 MiB 程度に収まる(GH#203)
_RAW_SLICE_BYTES = 1024
_HEAD_BYTES = 200  # 上限を超えた応答で、例外に残す本文の先頭
# 展開比を抑えられる符号化だけを求める。httpx の既定は br / zstd の展開器を入れると求める
# 符号化に加えるため、明示して固定する(GH#203)
_ACCEPT_ENCODING = "gzip, deflate"
# client の header。Accept と Connection の値は httpx の既定のまま、順も既定と同じにする。httpx は
# client に渡した名前を既定の位置から外して後ろに足し直すので、4 つとも既定の順で渡す。
# Accept-Encoding が User-Agent の後ろに来ると、Reddit は bot と見て 403 を返す(GH#424)
_CLIENT_HEADERS = (
    ("Accept", "*/*"),
    ("Accept-Encoding", _ACCEPT_ENCODING),
    ("Connection", "keep-alive"),
    ("User-Agent", USER_AGENT),
)
_EXPANDING_CODINGS = frozenset({"gzip", "deflate", "br", "zstd"})  # httpx が展開しうる符号化
# 名乗らない取得を時計の 1 分に 1 回までしか受けない domain と、続けて送るときに空ける秒数
# (GH#424)。Reddit は 1 回で x-ratelimit-remaining が 0 になり、毎分 0 秒に戻る。同じ HttpClient
# (朝バッチの 1 回)で送るときは、前に送った取得の終わりからこの秒数を空ける。転送先のホップと
# リトライも 1 回に数え、subdomain も同じ枠に数える。待った分は取得の全体の期限
# (FETCH_DEADLINE_S)を後ろへずらす
_SLOW_DOMAINS = {"reddit.com": 61.0}
# 期限で見捨てた名前解決のスレッドは止められないので、同時に走る数に上限を付ける。収集と本文
# 抽出は直列に取得するので、ふだん走るのは 1 本。埋まっていれば新しく作らずに失敗にする(GH#203)
_MAX_RESOLVER_THREADS = 4
_resolver_slots = threading.BoundedSemaphore(_MAX_RESOLVER_THREADS)

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_PERMANENT_REDIRECTS = frozenset({301, 308})
# 転送の応答から外した Location の値を、転送の追跡へ渡す extensions の鍵(_hold_location)
_HELD_LOCATION = "intel.location"
# RFC 3986 の付録 B の正規表現。参照を scheme・authority・path・query・fragment に分ける。無い部分は
# None、空の部分は "" になるので、明示された空のクエリ(`?`)を見分けられる(_resolve_reference)
_URI_REFERENCE = re.compile(
    r"(?:([^:/?#]+):)?(?://([^/?#]*))?([^?#]*)(?:\?([^#]*))?(?:#(.*))?", re.DOTALL
)


class SsrfBlockedError(FatalError):
    """接続先が global でないアドレス(is_global allowlist 方式。設計 05 §8)。"""


class DnsResolutionError(RetryableError):
    """名前解決の失敗(解決できない・結果が空)。一時的な失敗として再試行する(GH#188)。"""


class ResponseTooLargeError(FatalError):
    """応答の本文(展開後)が上限を超えた。読み直しても同じなので再試行しない(GH#203)。

    head は、上限に達するまでに読めた本文の先頭(1 字も読めていなければ空)。ログや文言には出さない。
    """

    head: bytes = b""


class FetchDeadlineError(RetryableError):
    """リダイレクト・リトライ・待機を含む取得の全体の期限を超えた。再試行しない(GH#203)。"""


class UnfollowableUrlError(FatalError):
    """URL か転送先が取りに行けない形。送り直しても同じなので再試行しない(GH#691)。

    host が無い・http/https でない・ポートが不正・httpx が URL として受けない・Location が無いか
    複数・転送の回数の超過のどれか。文言には呼び出し側が渡した URL だけを入れ、転送先の URL は
    入れない(転送先の userinfo やクエリの値が、ログ・sources.last_error・週次の通知に残るため)。
    """


@dataclass(frozen=True)
class FetchedResponse:
    response: httpx.Response
    final_url: str  # リダイレクト追跡後の URL
    permanently_moved: bool  # 301/308 を経由した(RSS の警告表示用。設計 02 §3)


class _Deadline:
    """取得 1 回の全体の期限(GH#203)。

    1 分に 1 回の host の間隔を待った分だけ後ろへずらす(GH#424)。
    """

    def __init__(self, at: float) -> None:
        self.at = at

    def extend(self, seconds: float) -> None:
        self.at += seconds


def _slow_domain(url: str) -> str | None:
    """URL の host が _SLOW_DOMAINS のどれか(subdomain を含む)なら、その domain。"""
    try:
        host = (urlsplit(url).hostname or "").rstrip(".")
    except ValueError:  # 分解できない URL は、取得の側が接続先の検査で失敗にする
        return None
    for domain in _SLOW_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return domain
    return None


def is_slow_host(url: str) -> bool:
    """名乗らない取得を 1 分に 1 回しか受けない host か(GH#424)。

    本文抽出は、この host のページを記事ごとに取りに行かない(フィードの中身だけを使う)。
    """
    return _slow_domain(url) is not None


def _url_problem(url: str) -> str | None:
    """取りに行けない形の URL なら、その理由。取りに行ける形なら None(GH#691)。

    名前解決の前に見る。括弧の中が IPv6 でない host(`[v1.x]`)や制御文字を含む host は、
    httpx が URL として受けないので、名前解決の失敗(再試行の対象)にする前にここで止める。
    """
    try:
        split = urlsplit(url)
    except ValueError:
        return "分解できない"
    if split.scheme.lower() not in ("http", "https"):
        return "http/https でない"
    if not split.hostname:
        return "host が無い"
    try:
        port = split.port
    except ValueError:
        return "ポートが不正"
    if port == 0:
        return "ポートが不正"
    try:
        httpx.URL(url)
    except httpx.InvalidURL:
        return "httpx が URL として受けない"
    return None


def _resolve_reference(base: str, reference: str) -> str:
    """Location の参照を、RFC 3986 §5.2 の厳密な手順で base に結合する(GH#691)。

    urllib の urljoin は使わない。scheme が base と同じ参照の host を base の host で補い
    (`https:/a`)、明示された空のクエリ(`?`)を無いものとして base のクエリを残し、`;` の後を
    params として扱い、path の空の区切り(`a//b`)を詰め、タブと改行を除く。どれも転送先を別の
    URL に変える。ここでは文字を変えずにつなぐだけで、取りに行けるかは結合後の URL を
    _url_problem で見る(`https:/a`・`https:///a`・`///a` は host が無い URL になる)。
    scheme があって authority の無い参照は、path を整理せずにそのまま返す。`https:/.//h/a` の
    `/./` を取り除くと path が `//h/a` で始まり、無かった host があるように読めてしまうため。
    """
    base_match = _URI_REFERENCE.fullmatch(base)
    ref_match = _URI_REFERENCE.fullmatch(reference)
    # 付録 B の正規表現はどの文字列にも当たる
    assert base_match is not None and ref_match is not None
    base_scheme, base_authority, base_path, base_query, _ = base_match.groups()
    scheme, authority, path, query, fragment = ref_match.groups()
    if scheme is not None and authority is None:
        return reference
    if scheme is not None:
        path = _remove_dot_segments(path)
    elif authority is not None:
        scheme, path = base_scheme, _remove_dot_segments(path)
    else:
        scheme, authority = base_scheme, base_authority
        if path == "":
            path = base_path
            if query is None:
                query = base_query
        elif path.startswith("/"):
            path = _remove_dot_segments(path)
        elif base_authority is not None and base_path == "":
            path = _remove_dot_segments("/" + path)
        else:
            path = _remove_dot_segments(base_path[: base_path.rfind("/") + 1] + path)
    resolved = f"{scheme}:"
    if authority is not None:
        resolved += f"//{authority}"
    resolved += path
    if query is not None:
        resolved += f"?{query}"
    if fragment is not None:
        resolved += f"#{fragment}"
    return resolved


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 §5.2.4。path の `.` と `..` の区切りを取り除く(空の区切りは残す)。"""
    output: list[str] = []
    while path:
        if path.startswith("../"):
            path = path[3:]
        elif path.startswith(("./", "/./")):
            path = path[2:]
        elif path == "/.":
            path = "/"
        elif path.startswith("/../"):
            path = path[3:]
            if output:
                output.pop()
        elif path == "/..":
            path = "/"
            if output:
                output.pop()
        elif path in (".", ".."):
            path = ""
        else:
            end = path.find("/", 1 if path.startswith("/") else 0)
            end = len(path) if end == -1 else end
            output.append(path[:end])
            path = path[end:]
    return "".join(output)


def _unfollowable(url: str, hop: int, reason: str) -> UnfollowableUrlError:
    """文言は呼び出し側が渡した URL と転送の回数だけにし、転送先の URL は入れない(GH#691)。"""
    where = "URL " if hop == 0 else f"{hop} 回目の転送先"
    return UnfollowableUrlError(f"{where}を取りに行けない({reason}): {url[:80]}")


def _hop_label(url: str, hop: int, current: str) -> str:
    """例外の文言に入れる取得先。最初の URL は呼び出し側が渡したまま、転送先は回数と host だけ。

    転送先の URL の path・クエリ・userinfo を、ログ・sources.last_error・週次の通知に残さない。
    どのホップで止まったかは host で分かる(名前解決の失敗を host で残すのと同じ。GH#188・#693)。
    """
    if hop == 0:
        return url
    return f"{url} の {hop} 回目の転送先 {urlsplit(current).hostname}"


def _hold_location(response: httpx.Response) -> None:
    """転送の応答の Location を httpx に解析させず、転送の追跡(_follow_redirects)へ渡す。

    httpx は follow_redirects=False でも 3xx の Location を解析して次の request を組み立て、
    解析できない値では RemoteProtocolError(通信の失敗としてリトライする)を送出する。追えるかは
    各ホップの検査(_url_problem)で決めるので、ヘッダから外して extensions に移す(GH#691)。
    """
    if response.status_code in _REDIRECT_STATUSES and "location" in response.headers:
        response.extensions[_HELD_LOCATION] = response.headers.get_list("location")
        del response.headers["location"]


def _default_resolve_host(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return [info[4][0] for info in infos]


def _failure_detail(last_error: Exception | None) -> str:
    # DNS で尽きたときは失敗したホストを文言に残す。呼び出し側は例外の型と文字列だけを
    # 記録し、リダイレクト先のホストは元 URL からは分からないため(GH#188)
    return f"({last_error})" if isinstance(last_error, DnsResolutionError) else ""


class _SlicedStream(httpx.SyncByteStream):
    """受信したデータを小さく分けて展開器へ渡し、受信量(展開前)も上限で止める(GH#203)。

    httpx は受信の 1 回分(最大 64 KiB)を出力の上限なしで展開するため、そのままでは小さく
    圧縮した巨大な本文が上限の検査の前にメモリを使い切りうる。また展開器は圧縮データの終わりの
    後ろに届いたデータを、出力なしで内部にためる。展開後のバイト数だけでは止められないので、
    展開器へ渡す前の受信量も数える。
    """

    def __init__(
        self,
        inner: httpx.SyncByteStream,
        label: str | None,
        check_deadline: Callable[[], None] | None,
    ) -> None:
        self._inner = inner
        self._label = label
        self._check_deadline = check_deadline

    def __iter__(self) -> Iterator[bytes]:
        received = 0
        for data in self._inner:
            if self._check_deadline is not None:
                self._check_deadline()
            received += len(data)
            if received > MAX_RESPONSE_BYTES:
                location = f": {self._label}" if self._label is not None else ""
                raise ResponseTooLargeError(
                    f"応答の受信量(展開前)が上限({MAX_RESPONSE_BYTES} バイト)を超える{location}"
                )
            for start in range(0, len(data), _RAW_SLICE_BYTES):
                yield data[start : start + _RAW_SLICE_BYTES]

    def close(self) -> None:
        self._inner.close()


def _shutdown(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):  # すでに閉じた接続
        sock.shutdown(socket.SHUT_RDWR)


class _DeadlineGuard:
    """期限が来たら接続を shutdown し、止まっている受信を終わらせる(GH#203)。

    read timeout は受信のたびに数え直すので、ヘッダや本文を少しずつ送り続ける相手は timeout
    では切れない。httpcore の trace 拡張で接続した socket を受け取って複製しておき、期限に
    shutdown する(TLS に包むと元の socket オブジェクトは切り離されるが、複製は同じ接続を指す)。
    """

    def __init__(self, seconds: float) -> None:
        self.expired = False
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True
        self._timer.start()

    def trace(self, event_name: str, info: dict) -> None:
        if event_name != "connection.connect_tcp.complete":
            return
        sock = info["return_value"].get_extra_info("socket")
        if sock is None:
            return
        with self._lock:
            duplicate = sock.dup()
            self._sockets.append(duplicate)
            if self.expired:
                _shutdown(duplicate)

    def attach_response(self, response: httpx.Response) -> None:
        # TLS で包まれた socket も、ヘッダ後の本文受信を期限で切れるようにする。
        stream = response.extensions.get("network_stream")
        if stream is None:
            return
        try:
            sock = stream.get_extra_info("socket")
        except OSError:
            return
        if sock is None:
            return
        with self._lock:
            try:
                # SSLSocket.dup() は未実装。fd を複製して同じ接続を切れるようにする。
                duplicate = socket.fromfd(sock.fileno(), sock.family, sock.type)
            except OSError:
                return  # 応答取得後に socket が閉じた場合も送信自体は失敗させない
            self._sockets.append(duplicate)
            if self.expired:
                _shutdown(duplicate)

    def _expire(self) -> None:
        with self._lock:
            self.expired = True
            for sock in self._sockets:
                _shutdown(sock)

    def close(self) -> None:
        self._timer.cancel()
        with self._lock:
            for sock in self._sockets:
                sock.close()
            self._sockets.clear()


def read_bounded_body(
    response: httpx.Response,
    check_deadline: Callable[[], None],
    *,
    label: str | None = None,
    strict_deadline: bool = False,
) -> None:
    """受信量と展開後の本文を上限で止め、本文を response に残す。

    label は文言に入れる取得先(_hop_label。転送先は回数と host だけ。GH#693)。
    """
    codings = [
        coding.strip().lower()
        for coding in response.headers.get_list("content-encoding", split_commas=True)
    ]
    expanding = [coding for coding in codings if coding in _EXPANDING_CODINGS]
    location = f": {label}" if label is not None else ""
    if len(expanding) > 1 or not set(expanding) <= {"gzip", "deflate"}:
        raise FatalError(
            f"展開後の大きさを抑えられない Content-Encoding({', '.join(expanding)}){location}"
        )
    response.stream = _SlicedStream(
        response.stream, label, check_deadline if strict_deadline else None
    )
    chunks: list[bytes] = []
    head = bytearray()
    size = 0
    if strict_deadline:
        check_deadline()
    try:
        for chunk in response.iter_bytes():
            size += len(chunk)
            chunks.append(chunk)
            if len(head) < _HEAD_BYTES:
                head += chunk[: _HEAD_BYTES - len(head)]
            if size > MAX_RESPONSE_BYTES:
                raise ResponseTooLargeError(
                    f"応答の本文が上限({MAX_RESPONSE_BYTES} バイト)を超える{location}"
                )
            check_deadline()
    except ResponseTooLargeError as e:
        e.head = bytes(head)
        raise
    if strict_deadline:
        check_deadline()
    # httpx に上限付きで読む公開の口がないため、read() と同様に内容を保持する。
    response._content = b"".join(chunks)


def request_bounded(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    deadline_s: float,
    clock: Callable[[], float],
    headers: dict[str, str] | None = None,
    **kwargs: object,
) -> httpx.Response:
    """固定 API への 1 回の送信を接続から本文の終わりまで制限する。"""
    # 展開率を抑えられる符号化だけを受ける。既定の br/zstd は展開後に大きくなりうる。
    request_headers = httpx.Headers({"Accept-Encoding": _ACCEPT_ENCODING, **(headers or {})})
    # ヘッダ受信中も connect_tcp の trace で得た socket を期限で切るため、
    # 前の送信で使った接続を pool から再利用させない。
    request_headers["Connection"] = "close"
    deadline_at = clock() + deadline_s
    guard = _DeadlineGuard(deadline_s)

    def check_deadline() -> None:
        if guard.expired or clock() >= deadline_at:
            raise FetchDeadlineError(f"応答の期限({deadline_s:g}s)を超過")

    try:
        with client.stream(
            method, url, headers=request_headers, extensions={"trace": guard.trace}, **kwargs
        ) as response:
            guard.attach_response(response)
            read_bounded_body(response, check_deadline, strict_deadline=True)
        check_deadline()
        return response
    except httpx.TransportError:
        if guard.expired or clock() >= deadline_at:
            raise FetchDeadlineError(f"応答の期限({deadline_s:g}s)を超過") from None
        raise
    finally:
        guard.close()


class HttpClient:
    """テストは transport(httpx.MockTransport)と resolve_host を注入する。"""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        resolve_host: Callable[[str], list[str]] = _default_resolve_host,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._resolve_host = resolve_host
        self._sleep = sleep
        self._clock = clock  # 取得の全体の期限の計測用(GH#203)
        self._slow_last_done: dict[str, float] = {}  # _SLOW_DOMAINS の domain → 前の取得の終わり
        self._client = httpx.Client(
            transport=transport,
            follow_redirects=False,  # 各ホップで SSRF 再検査するため手動追跡
            trust_env=False,  # HTTP(S)_PROXY 経由だと検査済み IP と実接続先がずれるため無視
            # IP ピン留めでは接続プールのキーが IP origin になり、同一 IP に pin された
            # 別ホストへ前ホスト向け TLS 接続が再利用されうる(SNI/証明書検証は接続
            # 作成時のみ)。keep-alive を切り、リクエストごとに TLS を張り直す
            limits=httpx.Limits(max_keepalive_connections=0),
            timeout=httpx.Timeout(
                connect=CONNECT_TIMEOUT_S,
                read=READ_TIMEOUT_S,
                write=READ_TIMEOUT_S,
                pool=CONNECT_TIMEOUT_S,
            ),
            headers=_CLIENT_HEADERS,
            event_hooks={"response": [_hold_location]},
        )

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        retries: int = MAX_RETRIES,
        allow_url: Callable[[str], bool] | None = None,
    ) -> FetchedResponse:
        """リトライ+リダイレクト追跡付き GET。

        2xx/3xx 以外もレスポンスとして返す(304 は正常系、4xx の業務分類は呼び出し側。
        リトライ対象は transport エラー・DNS 解決失敗・5xx・429 のみ)。
        本文の上限(ResponseTooLargeError)と全体の期限(FetchDeadlineError)の超過は
        リトライせずに送出する(GH#203)。retries はリトライの回数(0〜MAX_RETRIES。既定は最大)。
        短い間隔の試し直しを断る先(GDELT は 429 の後の試し直しも数えて止める。GH#415)は 0 にする。
        0 なら 1 回だけ送り、transport エラー・429・5xx は待たずに RetryableError で送出する。
        allow_url があれば、最初の URL と転送先のどのホップも、送る前にこれで確かめ、通らなければ
        送らずに FatalError で送出する(今すぐの深掘りの取り直しが、X の投稿などへ転送されたときに
        取りに行かないため。GH#446)。
        URL か転送先が取りに行けない形なら、送らずに UnfollowableUrlError で送出する(GH#691)。
        """
        if not 0 <= retries <= MAX_RETRIES:
            raise ValueError(f"retries は 0〜{MAX_RETRIES}: {retries}")
        return self._fetch(url, headers, read_body=True, retries=retries, allow_url=allow_url)

    def resolve_short_url(self, url: str) -> str:
        """既知短縮 URL の最終 URL 解決(u1 手順1 の resolver。設計 01 §4)。

        転送の判定は各ホップの応答のヘッダだけで行い、本文は読まない(最終の URL しか使わない)。
        転送先が本文の上限を超える PDF などでも、URL は解決できる。各ホップの接続先の検証・
        リトライ・全体の期限は get と同じ(GH#328)。
        URL か転送先が取りに行けない形(UnfollowableUrlError)なら ValueError で送出する。正規化
        (u1 手順1)は resolver の ValueError をその記事だけの error にし、同じソースのほかの記事を
        保存する(GH#186・#691)。通信の失敗・名前解決の失敗・SSRF の検査で止めた転送先は、そのまま
        送出する(次の実行で解決し直す、ソースの失敗)。
        """
        try:
            return self._fetch(url, None, read_body=False).final_url
        except UnfollowableUrlError as e:
            raise ValueError(str(e)) from e

    def _fetch(
        self,
        url: str,
        headers: dict[str, str] | None,
        *,
        read_body: bool,
        retries: int = MAX_RETRIES,
        allow_url: Callable[[str], bool] | None = None,
    ) -> FetchedResponse:
        """get の本体。read_body が偽なら本文を読まずに接続を閉じる(content は読めない)。"""
        deadline = _Deadline(self._clock() + FETCH_DEADLINE_S)
        last_error: Exception | None = None
        for attempt in range(retries + 1):
            try:
                fetched = self._follow_redirects(
                    url, headers, deadline, read_body=read_body, allow_url=allow_url
                )
            except (httpx.TransportError, httpx.TimeoutException, DnsResolutionError) as e:
                # スリープ復帰直後などの一時的な名前解決の失敗も、transport エラーと
                # 同じ回数・バックオフで再試行する(GH#188)
                last_error = e
                self._backoff(attempt, retries, url, deadline, last_error)
                continue
            status = fetched.response.status_code
            if status == 429:
                last_error = RetryableError(f"HTTP 429: {url}")
                # Retry-After 優先(追加バックオフは重ねない)。最終試行後は待たない
                retry_after = fetched.response.headers.get("retry-after")
                if attempt < retries:
                    if retry_after is not None and retry_after.isdigit():
                        if int(retry_after) > MAX_RETRY_AFTER_S:
                            # 求められた間隔より早く試し直しても断られるだけなので、待たずに
                            # このソース・記事の失敗にする(GH#203)
                            raise RetryableError(
                                f"HTTP 429 の Retry-After({retry_after}s)が上限"
                                f"({MAX_RETRY_AFTER_S}s)を超える: {url}"
                            )
                        self._wait(int(retry_after), url, deadline, last_error)
                    else:
                        self._backoff(attempt, retries, url, deadline, last_error)
                continue
            if 500 <= status <= 599:
                last_error = RetryableError(f"HTTP {status}: {url}")
                self._backoff(attempt, retries, url, deadline, last_error)
                continue
            return fetched
        raise RetryableError(
            f"リトライ上限({retries}回)到達: {url}{_failure_detail(last_error)}"
        ) from last_error

    def _backoff(
        self, attempt: int, retries: int, url: str, deadline: _Deadline, last_error: Exception
    ) -> None:
        if attempt < retries:
            self._wait(BACKOFF_S[attempt] + random.random(), url, deadline, last_error)

    def _wait(self, seconds: float, url: str, deadline: _Deadline, last_error: Exception) -> None:
        """リトライ前に待つ。待つと期限までに試す時間が残らないなら待たずに打ち切る(GH#203)。"""
        if seconds >= deadline.at - self._clock():
            raise FetchDeadlineError(
                f"取得の期限({FETCH_DEADLINE_S}s)内にリトライできない: "
                f"{url}{_failure_detail(last_error)}"
            ) from last_error
        self._sleep(seconds)

    def _remaining(self, deadline: _Deadline, label: str) -> float:
        """取得の期限までの残り秒数。過ぎていれば FetchDeadlineError(GH#203)。

        label は文言に入れる取得先(_hop_label)。
        """
        remaining = deadline.at - self._clock()
        if remaining <= 0:
            raise FetchDeadlineError(f"取得の期限({FETCH_DEADLINE_S}s)を超過: {label}")
        return remaining

    def _pace(self, domain: str, deadline: _Deadline) -> None:
        """1 分に 1 回の domain への前の取得の終わりから、間が空くまで待つ(GH#424)。

        待った分は取得の期限を後ろへずらす(期限は相手の応答の遅さを止めるためのもので、
        こちらが間を空ける待ちには当てない)。
        """
        last_done = self._slow_last_done.get(domain)
        if last_done is None:
            return
        remaining = last_done + _SLOW_DOMAINS[domain] - self._clock()
        if remaining > 0:
            self._sleep(remaining)
            deadline.extend(remaining)

    def _follow_redirects(
        self,
        url: str,
        headers: dict[str, str] | None,
        deadline: _Deadline,
        *,
        read_body: bool,
        allow_url: Callable[[str], bool] | None = None,
    ) -> FetchedResponse:
        current = url
        permanently_moved = False
        for hop in range(MAX_REDIRECTS + 1):
            # 取りに行けない形は、名前解決・接続の前に止める(送り直しても同じ。GH#691)
            problem = _url_problem(current)
            if problem is not None:
                raise _unfollowable(url, hop, problem)
            label = _hop_label(url, hop, current)
            if allow_url is not None and not allow_url(current):
                raise FatalError(f"取りに行かない URL への取得・転送: {label}")
            # 1 分に 1 回の host は、転送先のホップもリトライも、送るたびに間を空ける(GH#424)
            domain = _slow_domain(current)
            if domain is not None:
                self._pace(domain, deadline)
            # 期限を過ぎていれば先へ進まない
            pinned_ip = self._check_target(current, deadline, label)
            try:
                response = self._get_pinned(
                    current, pinned_ip, headers, deadline, read_body=read_body, label=label
                )
            except httpx.InvalidURL:
                # 接続先の IP に書き換えた URL を httpx が受けない(長さの上限など)
                raise _unfollowable(url, hop, "httpx が URL として受けない") from None
            finally:
                if domain is not None:  # 失敗した取得も 1 回に数えて、次を空ける
                    self._slow_last_done[domain] = self._clock()
            if response.status_code not in _REDIRECT_STATUSES:
                return FetchedResponse(
                    response=response, final_url=current, permanently_moved=permanently_moved
                )
            locations = response.extensions.get(_HELD_LOCATION, [])
            # 前後から除くのはスペースとタブだけ(HTTP のヘッダの値の前後の空白)。ほかの制御文字は
            # 残して、結合後の URL の検査(httpx)で止める
            location = locations[0].strip(" \t") if len(locations) == 1 else ""
            if not location:
                raise _unfollowable(url, hop + 1, "Location が無いか複数")
            try:
                # 結合の前に参照そのものも見る。path の `..` が、httpx の受けない文字(タブなど)を
                # 含む区切りを消すと、結合後の URL では見分けられない
                httpx.URL(location)
            except httpx.InvalidURL:
                raise _unfollowable(url, hop + 1, "httpx が URL として受けない") from None
            permanently_moved = permanently_moved or (response.status_code in _PERMANENT_REDIRECTS)
            current = _resolve_reference(current, location)
        raise UnfollowableUrlError(
            f"リダイレクトが {MAX_REDIRECTS} 回を超過(ループ疑い): {url[:80]}"
        )

    def _get_pinned(
        self,
        url: str,
        ip: str,
        headers: dict[str, str] | None,
        deadline: _Deadline,
        *,
        read_body: bool,
        label: str,
    ) -> httpx.Response:
        """URL ホストを検証済み IP に書き換えて GET する(DNS rebinding 対策)。

        Host ヘッダと SNI(sni_hostname)に元ホスト名を残すため、サーバ側からは
        通常のリクエストに見える。証明書検証も元ホスト名に対して行われる。
        本文はストリーミングで受け、受信量と期限を検査しながら読む(GH#203)。
        read_body が偽なら本文を読まずに接続を閉じる(短縮 URL の解決。GH#328)。転送の応答
        (3xx)の本文も読まない。転送先しか使わないので、本文の検査(符号化・上限)の失敗で転送先の
        検査より先に止めない(GH#691)。
        label は文言に入れる取得先(_hop_label)。
        """
        split = urlsplit(url)
        host = split.hostname
        if host is None:  # _url_problem・_check_target 通過済みだが契約として明示
            raise UnfollowableUrlError("ホストのない URL")
        ip_literal = f"[{ip}]" if ":" in ip else ip  # IPv6 はブラケット表記
        userinfo = ""
        if split.username is not None:
            userinfo = split.username
            if split.password is not None:
                userinfo += f":{split.password}"
            userinfo += "@"
        try:
            port = split.port
        except ValueError:  # _url_problem 通過済みだが契約として明示
            raise UnfollowableUrlError("ポートが不正な URL") from None
        port_suffix = f":{port}" if port is not None else ""
        # 明示された空のクエリ(`?`)も残す。urlunsplit は空のクエリを落とし、別の URL に送る(GH#691)
        query = f"?{split.query}" if "?" in url.partition("#")[0] else ""
        pinned_url = f"{split.scheme}://{userinfo}{ip_literal}{port_suffix}{split.path}{query}"
        host_header = f"{host}{port_suffix}"
        request_headers = {**(headers or {}), "Host": host_header}
        # 1 回の接続・受信の待ちも期限の残りで縮める。それでも少しずつ送り続ける相手は
        # 切れないので、期限に接続を切る(GH#203)
        remaining = self._remaining(deadline, label)
        timeout = httpx.Timeout(
            connect=min(CONNECT_TIMEOUT_S, remaining),
            read=min(READ_TIMEOUT_S, remaining),
            write=min(READ_TIMEOUT_S, remaining),
            pool=min(CONNECT_TIMEOUT_S, remaining),
        )
        guard = _DeadlineGuard(remaining)
        extensions = {"trace": guard.trace}
        if split.scheme.lower() == "https":
            extensions["sni_hostname"] = host
        try:
            with self._client.stream(
                "GET", pinned_url, headers=request_headers, extensions=extensions, timeout=timeout
            ) as response:
                if read_body and response.status_code not in _REDIRECT_STATUSES:
                    self._read_body(response, label, deadline)
        except httpx.TransportError as e:
            if guard.expired:
                raise FetchDeadlineError(f"取得の期限({FETCH_DEADLINE_S}s)を超過: {label}") from e
            raise
        finally:
            guard.close()
            # cookie jar は IP origin に紐づくため、同一 IP に pin された別ホストへ
            # cookie が流れる。クライアントは cookie を契約に持たない(RSS/本文取得のみ)
            # ので毎リクエスト破棄する
            self._client.cookies.clear()
        if guard.expired:
            # 期限で切った接続の終わりを、接続を閉じて終わる応答の本文の終わりと取り違えない
            raise FetchDeadlineError(f"取得の期限({FETCH_DEADLINE_S}s)を超過: {label}")
        return response

    def _read_body(self, response: httpx.Response, label: str, deadline: _Deadline) -> None:
        """本文を上限と期限を検査しながら読み、response.content で読めるようにする(GH#203)。

        上限は content-encoding(gzip 等)を展開した後のバイト数で数える(小さく圧縮した
        巨大な本文も止める)。展開の前の受信量も同じ上限で止める(_SlicedStream)。展開器には
        受信データを小さく分けて渡し、上限の検査の前に巨大に展開しない。展開比を抑えられない
        符号化(重ねた符号化・br・zstd)は受けない。
        展開後の chunk ごとに期限を見る(止まっている受信は _DeadlineGuard が終わらせる)。
        """
        read_bounded_body(response, lambda: self._remaining(deadline, label), label=label)

    def _check_target(self, url: str, deadline: _Deadline, label: str) -> str:
        """接続先を検証し、接続に使う検証済み IP を返す。label は文言に入れる取得先。"""
        host = urlsplit(url).hostname
        if not host:  # _url_problem 通過済みだが契約として明示
            raise UnfollowableUrlError("ホストのない URL")
        try:
            addresses = self._resolve_within(host, deadline, label)
        except OSError as e:
            raise DnsResolutionError(f"DNS 解決失敗: {host}") from e
        if not addresses:
            raise DnsResolutionError(f"DNS 解決結果が空: {host}")
        for address in addresses:
            ip = ipaddress.ip_address(address)
            # ブラックリスト方式は shared address space(100.64.0.0/10)等が素通りするため、
            # is_global を基本にした allowlist 方式で判定する
            if not ip.is_global or ip.is_multicast:
                raise SsrfBlockedError(
                    f"グローバルでないアドレスへの接続を拒否: {host} -> {address}"
                )
        return addresses[0]

    def _resolve_within(self, host: str, deadline: _Deadline, label: str) -> list[str]:
        """名前解決を期限の残りまでしか待たない(GH#203)。

        getaddrinfo は途中で止められないため別のスレッドで引き、期限が来たら待つのをやめる。
        残ったスレッドは OS の resolver の timeout で終わる(daemon なので終了も妨げない)。
        止まった名前解決が積み上がらないよう、同時に走るスレッドが上限まで埋まっていれば
        新しく作らずに名前解決の失敗にする(GH#188 と同じく再試行するが、スレッドは増えない)。
        """
        outcome: list[list[str] | BaseException] = []
        slots = _resolver_slots

        def resolve() -> None:
            try:
                outcome.append(self._resolve_host(host))
            except BaseException as e:  # 呼び出し元のスレッドで送出し直す
                outcome.append(e)
            finally:
                slots.release()

        remaining = self._remaining(deadline, label)
        if not slots.acquire(blocking=False):
            raise DnsResolutionError(f"DNS 解決失敗: {host}(止まった名前解決が上限まで残っている)")
        worker = threading.Thread(target=resolve, name="resolve-host", daemon=True)
        try:
            worker.start()
        except BaseException:
            slots.release()
            raise
        worker.join(remaining)
        if not outcome:
            raise FetchDeadlineError(
                f"取得の期限({FETCH_DEADLINE_S}s)内に名前解決が終わらない: {host}"
            )
        if isinstance(outcome[0], BaseException):
            raise outcome[0]
        return outcome[0]
