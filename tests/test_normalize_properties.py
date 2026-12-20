"""normalize_url(u1)の性質の test(GH#682)。

例を書く test(tests/test_normalize.py)に加える。入力は Hypothesis が作る。
同じキーにする書き換えは、設計 01 §4 の「同じキーになる書き換え」に従う。
違うキーのまま残す書き換えは、同じ節の「別のキーのまま残す」違いと、u1 の手順が消さない違い
(既定でないポート、path の中身、トラッキング系でないパラメータ)に従う(GH#688)。
見つかった反例は、例を書く test として tests/test_normalize.py に残す。
"""

from __future__ import annotations

import ipaddress
import re
import string
from dataclasses import dataclass, replace
from urllib.parse import quote, urlsplit

from hypothesis import given, settings
from hypothesis import strategies as st

from app.normalize import X_HOSTS, UrlError, normalize_url

# runner の混み具合で 1 件の時間が延びても落ちないよう、時間の上限は外す。CI では Hypothesis の
# 組み込みの ci profile が効き(環境変数 CI で判定)、入力を毎回同じにする(derandomize)ので、
# 関係の無い PR の CI で新しい反例が出て落ちることはない。手元では走らせるたびに入力が変わる
_SETTINGS = settings(deadline=None)

# 設計 01 §4 の手順 5 の一覧(code の定数は読まず、決まりの文から写す)
_TRACKING_KEYS = (
    "fbclid",
    "gclid",
    "yclid",
    "igshid",
    "mc_cid",
    "mc_eid",
    "ref",
    "ref_src",
    "s",
    "t",
)
_DEFAULT_PORTS = {"http": 80, "https": 443}
_SCHEMES = ("http://", "https://", "HTTPS://", "hTtP://")


@dataclass(frozen=True)
class _Url:
    """組み立てる前の URL。host は小文字、path は "" か "/" で始まる。"""

    scheme: str
    host: str
    port: int | None
    path: str
    query: tuple[tuple[str, str], ...]
    fragment: str | None = None
    lead: str = ""
    trail: str = ""

    def render(self) -> str:
        netloc = self.host if self.port is None else f"{self.host}:{self.port}"
        url = f"{self.scheme}://{netloc}{self.path}"
        if self.query:
            url += "?" + "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in self.query)
        if self.fragment is not None:
            url += "#" + self.fragment
        return f"{self.lead}{url}{self.trail}"


_label = st.text(alphabet=string.ascii_lowercase + string.digits, min_size=1, max_size=10)


def _join_domain(labels: list[str], tld: str) -> str:
    return ".".join([*labels, tld])


def _join_path(segments: list[str], trailing_slash: bool) -> str:
    return "/" + "/".join(segments) + ("/" if trailing_slash else "")


def _x_status(name: str, kind: str, status_id: int, rest: str) -> str:
    return f"/{name}/{kind}/{status_id}{rest}"


_domain = st.builds(
    _join_domain,
    st.lists(_label, min_size=1, max_size=3),
    st.text(alphabet=string.ascii_lowercase, min_size=2, max_size=6),
)
_ipv4 = st.ip_addresses(v=4).map(str)
_ipv6 = st.ip_addresses(v=6).map(lambda ip: f"[{ip}]")
_host = st.one_of(_domain, _domain, _ipv4, _ipv6, st.sampled_from(sorted(X_HOSTS)))

_segment = st.text(alphabet=string.ascii_letters + string.digits + "-._~", min_size=1, max_size=8)
_path = st.one_of(
    st.sampled_from(["", "/"]),
    st.builds(
        _join_path,
        st.lists(_segment, min_size=1, max_size=4),
        st.booleans(),
    ),
)
_x_status_path = st.builds(
    _x_status,
    st.text(alphabet=string.ascii_letters + string.digits + "_", min_size=1, max_size=15),
    st.sampled_from(["status", "statuses"]),
    st.integers(min_value=1, max_value=10**19),
    st.sampled_from(["", "/", "/photo/1"]),
)

# クエリのキーと値は、percent-encoding で書ける文字なら何でもよい(サロゲートは UTF-8 にできない)
_char = st.characters(exclude_categories=("Cs",))
_query_text = st.text(_char, max_size=6)
_query = st.lists(
    st.tuples(st.text(_char, min_size=1, max_size=6), _query_text),
    max_size=4,
).map(tuple)


@st.composite
def _urls(draw: st.DrawFn) -> _Url:
    host = draw(_host)
    scheme = draw(st.sampled_from(["http", "https"]))
    port = draw(
        st.none()
        | st.integers(min_value=1, max_value=65535).filter(lambda p: p != _DEFAULT_PORTS[scheme])
    )
    path = draw(_x_status_path if host in X_HOSTS and draw(st.booleans()) else _path)
    return _Url(scheme=scheme, host=host, port=port, path=path, query=draw(_query))


# --- 同じキーになる書き換え(設計 01 §4)。u1 は、どれも同じ page を指す URL とみなす ---


def _mixed_case(draw: st.DrawFn, text: str) -> str:
    flags = draw(st.lists(st.booleans(), min_size=len(text), max_size=len(text)))
    return "".join(c.upper() if f else c for c, f in zip(text, flags, strict=True))


def _rewrite_scheme_case(draw: st.DrawFn, url: _Url) -> _Url:
    return replace(url, scheme=_mixed_case(draw, url.scheme))


def _rewrite_host_case(draw: st.DrawFn, url: _Url) -> _Url:
    return replace(url, host=_mixed_case(draw, url.host))


def _rewrite_default_port(draw: st.DrawFn, url: _Url) -> _Url:
    if url.port is not None:
        return url
    return replace(url, port=_DEFAULT_PORTS[url.scheme.lower()])


def _rewrite_fragment(draw: st.DrawFn, url: _Url) -> _Url:
    fragment = draw(st.text(alphabet=string.ascii_letters + string.digits + "-._~!$&'()*+,;=:@/?"))
    return replace(url, fragment=fragment)


def _rewrite_tracking(draw: st.DrawFn, url: _Url) -> _Url:
    added = draw(
        st.lists(
            st.tuples(
                st.sampled_from(_TRACKING_KEYS) | _label.map(lambda s: f"utm_{s}"), _query_text
            ),
            min_size=1,
            max_size=3,
        )
    )
    query = list(url.query)
    for pair in added:
        query.insert(draw(st.integers(min_value=0, max_value=len(query))), pair)
    return replace(url, query=tuple(query))


def _rewrite_query_order(draw: st.DrawFn, url: _Url) -> _Url:
    return replace(url, query=tuple(draw(st.permutations(url.query))))


def _rewrite_trailing_slash(draw: st.DrawFn, url: _Url) -> _Url:
    if url.path in ("", "/"):
        # path が無い URL、/ だけの URL、/ が続くだけの URL は同じキー(GH#682)
        return replace(url, path=draw(st.sampled_from(["", "/", "//", "///"])))
    return replace(url, path=url.path.rstrip("/") + "/" * draw(st.integers(1, 3)))


def _rewrite_whitespace(draw: st.DrawFn, url: _Url) -> _Url:
    space = st.text(alphabet=" \t\n", min_size=1, max_size=3)
    return replace(url, lead=draw(space), trail=draw(space))


def _rewrite_x_host(draw: st.DrawFn, url: _Url) -> _Url:
    # 既定でないポートを付けた URL は X の page を指さないので、x.com に統一しない
    if url.host not in X_HOSTS or url.port is not None:
        return url
    return replace(url, host=draw(st.sampled_from(sorted(X_HOSTS))))


_REWRITES = (
    _rewrite_scheme_case,
    _rewrite_host_case,
    _rewrite_default_port,
    _rewrite_fragment,
    _rewrite_tracking,
    _rewrite_query_order,
    _rewrite_trailing_slash,
    _rewrite_whitespace,
    _rewrite_x_host,
)


@_SETTINGS
@given(url=_urls(), data=st.data())
def test_same_page_rewrites_give_same_key(url: _Url, data: st.DataObject) -> None:
    # 使う場面 1: u1 が同じ page とみなす 2 つの URL は、同じキーになる
    rewritten = url
    for rewrite in data.draw(st.lists(st.sampled_from(_REWRITES), min_size=1, unique=True)):
        rewritten = rewrite(data.draw, rewritten)
    assert normalize_url(rewritten.render()) == normalize_url(url.render())


# --- 違うキーのまま残す書き換え(設計 01 §4、GH#688)。u1 は、どれも別の page とみなす ---
# 書き換えは、元の URL とそのキーを受け取り、当てはまらないときは None を返す。
# X ポストは手順 3 で id だけのキーに組み立てるので、scheme・path・クエリの違いが消える。
# 元のキーが X ポストでなければ、書き換えた URL が X ポストになってもキーは変わる。
# X のホストの別名を x.com に統一するのは、既定でないポートが無いときだけ。

# 設計 01 §4 の手順 3 の形(https://x.com/i/web/status/{id}。id は数字)
_X_STATUS_KEY = re.compile(r"https://x\.com/i/web/status/\d+")


def _is_x_status_key(key: str) -> bool:
    return _X_STATUS_KEY.fullmatch(key) is not None


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _differ_scheme(draw: st.DrawFn, url: _Url, key: str) -> _Url | None:
    if _is_x_status_key(key):
        return None
    return replace(url, scheme="https" if url.scheme == "http" else "http")


def _differ_path_case(draw: st.DrawFn, url: _Url, key: str) -> _Url | None:
    if _is_x_status_key(key) or url.path.swapcase() == url.path:
        return None
    return replace(url, path=url.path.swapcase())


def _differ_www(draw: st.DrawFn, url: _Url, key: str) -> _Url | None:
    if _is_ip(url.host):
        return None
    host = url.host.removeprefix("www.") if url.host.startswith("www.") else f"www.{url.host}"
    # 生成する URL は既定のポートを書かないので、ポートが無ければ X のホストの別名は統一される
    if url.port is None and (url.host in X_HOSTS or host in X_HOSTS):
        return None
    return replace(url, host=host)


def _differ_port(draw: st.DrawFn, url: _Url, key: str) -> _Url | None:
    # 既定でないポートを付ける、または外す。X のホストでも、ポートの有無でキーが変わる
    if url.port is not None:
        return replace(url, port=None)
    default = _DEFAULT_PORTS[url.scheme]
    return replace(url, port=draw(st.integers(1, 65535).filter(lambda p: p != default)))


def _differ_path(draw: st.DrawFn, url: _Url, key: str) -> _Url | None:
    # 末尾に segment を足す。足した後の末尾の / の有無は、どちらでもよい
    if _is_x_status_key(key):
        return None
    path = url.path.rstrip("/") + "/" + draw(_segment) + ("/" if draw(st.booleans()) else "")
    return replace(url, path=path)


def _differ_query(draw: st.DrawFn, url: _Url, key: str) -> _Url | None:
    if _is_x_status_key(key):
        return None
    name = draw(
        st.text(_char, min_size=1, max_size=6).filter(
            lambda k: k not in _TRACKING_KEYS and not k.startswith("utm_")
        )
    )
    query = list(url.query)
    query.insert(draw(st.integers(min_value=0, max_value=len(query))), (name, draw(_query_text)))
    return replace(url, query=tuple(query))


_DIFFERENT_PAGE_REWRITES = (
    _differ_scheme,
    _differ_path_case,
    _differ_www,
    _differ_port,
    _differ_path,
    _differ_query,
)


@_SETTINGS
@given(url=_urls(), data=st.data())
def test_different_page_rewrites_give_different_key(url: _Url, data: st.DataObject) -> None:
    # 同じ page を同じキーにする向きだけでは、別の page まで 1 つのキーにまとめる誤りを
    # 見つけられない。u1 が別の page とみなす 2 つの URL は、違うキーになる
    key = normalize_url(url.render())
    # ポートの書き換えはどの URL にも当てはまるので、どの順でも 1 つは選ばれる
    for rewrite in data.draw(st.permutations(_DIFFERENT_PAGE_REWRITES)):
        rewritten = rewrite(data.draw, url, key)
        if rewritten is not None:
            break
    assert normalize_url(rewritten.render()) != key


# 何でもよい文字列だけでは分解の先に届きにくいので、scheme を付けた文字列も作る
_texts = st.text() | st.builds(str.__add__, st.sampled_from(_SCHEMES), st.text())


@_SETTINGS
@given(url=st.one_of(_urls().map(_Url.render), _texts))
def test_key_is_already_normalized(url: str) -> None:
    # キーは元の URL を u1 の決まりで書き直したものなので、もう一度正規化しても同じキーになる
    try:
        key = normalize_url(url)
    except UrlError:
        return
    assert normalize_url(key) == key


def _key_or_url_error(url: str, **kwargs) -> None:
    try:
        result = normalize_url(url, **kwargs)
    except UrlError:
        return
    assert isinstance(result, str)
    # キーは必ず host を持つ。host の無い URL は UrlError にする(GH#687)
    assert urlsplit(result).hostname


@_SETTINGS
@given(text=_texts)
def test_any_text_gives_key_or_url_error(text: str) -> None:
    # 使う場面 2: どんな文字列でも、キーを返すか、URL の error だけを出す
    _key_or_url_error(text)


@_SETTINGS
@given(target=_texts)
def test_any_short_url_target_gives_key_or_url_error(target: str) -> None:
    # 短縮 URL の解決先も外から来る文字列(転送先の Location)
    _key_or_url_error("https://bit.ly/abc", resolve_short=lambda _url: target)
