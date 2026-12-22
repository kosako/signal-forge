import pytest

from app.normalize import (
    InvalidUrlError,
    UnsupportedSchemeError,
    content_hash,
    is_dedup_eligible,
    is_x_url,
    normalize_text_for_hash,
    normalize_url,
)

# --- normalize_url (u1) ---


def test_scheme_allowlist_rejects_javascript() -> None:
    with pytest.raises(UnsupportedSchemeError):
        normalize_url("javascript:alert(1)")


def test_scheme_allowlist_rejects_ftp() -> None:
    with pytest.raises(UnsupportedSchemeError):
        normalize_url("ftp://example.com/file")


@pytest.mark.parametrize(
    "url",
    [
        "https://alice:secret@example.com/a",
        # user 名だけ、password だけの形も userinfo(GH#688)
        "https://alice@example.com/a",
        "https://:secret@example.com/a",
        "https://alice:@example.com/a",
    ],
)
def test_userinfo_url_rejected(url: str) -> None:
    # 無言で落とすと誤 dedup、保持すると credential 漏えいのため reject
    with pytest.raises(InvalidUrlError, match="userinfo"):
        normalize_url(url)


def test_invalid_port_rejected_as_url_error() -> None:
    with pytest.raises(InvalidUrlError, match="ポート"):
        normalize_url("https://example.com:bad/a")


@pytest.mark.parametrize(
    "url",
    [
        "http://[::1",  # IPv6 の括弧が閉じていない
        "https://example.com]/a",  # 括弧の不整合
        "http://[abc]/x",  # 括弧の中が IP でない
        "http://[fe80::1%]/a",  # zone id が不正
        "https://ex\uff03ample.com/a",  # NFKC で不正になる netloc
    ],
)
def test_unsplittable_url_rejected_as_url_error(url) -> None:
    # urlsplit の ValueError を UrlError 系にそろえる(collect がアイテムごとに隔離できる。GH#186)
    with pytest.raises(InvalidUrlError, match="分解できない"):
        normalize_url(url)


def test_lowercases_scheme_and_host_only() -> None:
    assert normalize_url("HTTPS://Example.COM/Path/File") == "https://example.com/Path/File"


def test_removes_default_port_keeps_custom() -> None:
    assert normalize_url("https://example.com:443/a") == "https://example.com/a"
    assert normalize_url("http://example.com:80/a") == "http://example.com/a"
    assert normalize_url("http://example.com:8080/a") == "http://example.com:8080/a"
    # 既定のポートは scheme ごとに決まる。https の 80 と http の 443 は既定でない(GH#688)
    assert normalize_url("https://example.com:8443/a") == "https://example.com:8443/a"
    assert normalize_url("https://example.com:80/a") == "https://example.com:80/a"
    assert normalize_url("http://example.com:443/a") == "http://example.com:443/a"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://[2001:db8::1]/a", "http://[2001:db8::1]/a"),
        ("http://[2001:db8::1]:8080/a", "http://[2001:db8::1]:8080/a"),
        ("http://[2001:db8::1]:80/a", "http://[2001:db8::1]/a"),
        ("https://[2001:db8::1]:443/a", "https://[2001:db8::1]/a"),
        ("http://[2001:DB8::A]/a", "http://[2001:db8::a]/a"),
    ],
)
def test_ipv6_host_keeps_brackets(url: str, expected: str) -> None:
    assert normalize_url(url) == expected


def test_ipv6_invalid_port_rejected_as_url_error() -> None:
    with pytest.raises(InvalidUrlError, match="ポート"):
        normalize_url("http://[2001:db8::1]:bad/a")


def test_ipv4_host_output_unchanged() -> None:
    assert normalize_url("http://192.0.2.1:8080/a") == "http://192.0.2.1:8080/a"


def test_does_not_upgrade_http_to_https() -> None:
    assert normalize_url("http://example.com/a") == "http://example.com/a"


def test_twitter_hosts_unified_to_x() -> None:
    assert (
        normalize_url("https://mobile.twitter.com/someone/lists") == "https://x.com/someone/lists"
    )


def test_x_status_rebuilt_to_id_form() -> None:
    for url in (
        "https://twitter.com/someuser/status/12345",
        "https://x.com/Another_User/statuses/12345?s=20&t=abc",
        "https://x.com/i/web/status/12345",
    ):
        assert normalize_url(url) == "https://x.com/i/web/status/12345"


def test_www_x_hosts_unified_like_internal_link_hosts() -> None:
    # ブックマークの内部リンクの判定と同じ別名を x.com に寄せる(GH#232)
    for url in (
        "https://www.x.com/someone/status/12345",
        "https://www.twitter.com/someone/status/12345",
        "https://mobile.twitter.com/someone/status/12345",
    ):
        assert normalize_url(url) == "https://x.com/i/web/status/12345"
    assert normalize_url("https://www.x.com/someone/lists") == "https://x.com/someone/lists"


def test_x_hosts_with_custom_port_not_unified() -> None:
    # 既定でないポートの URL は X の page を指さないので、x.com に寄せない(GH#682 の反例)
    assert (
        normalize_url("http://mobile.twitter.com:8080/someone/status/1")
        == "http://mobile.twitter.com:8080/someone/status/1"
    )
    assert normalize_url("https://twitter.com:443/someone/status/1") == (
        "https://x.com/i/web/status/1"
    )


def test_fragment_removed() -> None:
    assert normalize_url("https://example.com/a#section") == "https://example.com/a"


def test_tracking_params_removed_and_rest_sorted() -> None:
    url = "https://example.com/a?utm_source=x&b=2&fbclid=f&a=1&ref=top"
    assert normalize_url(url) == "https://example.com/a?a=1&b=2"


def test_repeated_query_keys_sorted_by_value() -> None:
    # 同じキーが複数あれば値の昇順(設計 01 §4 の手順 5)
    assert normalize_url("https://example.com/a?k=2&k=1") == "https://example.com/a?k=1&k=2"


def test_blank_query_values_kept() -> None:
    assert normalize_url("https://example.com/a?q=") == "https://example.com/a?q="


def test_trailing_slash_removed_except_root() -> None:
    assert normalize_url("https://example.com/a/b/") == "https://example.com/a/b"
    assert normalize_url("https://example.com/") == "https://example.com/"
    # 除くのは末尾の / だけで、その前の文字は残す(GH#688)
    assert normalize_url("https://example.com/a/X/") == "https://example.com/a/X"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.com", "https://example.com/"),
        ("https://example.com//", "https://example.com/"),
        ("https://example.com?a=1", "https://example.com/?a=1"),
        ("https://twitter.com", "https://x.com/"),
    ],
)
def test_empty_path_becomes_root(url: str, expected: str) -> None:
    # path が無い URL と / だけの URL は同じキー(GH#682。性質の test の反例)
    assert normalize_url(url) == expected


def test_short_url_resolved_via_injected_resolver() -> None:
    resolved = normalize_url(
        "https://t.co/AbC123",
        resolve_short=lambda url: "https://example.com/Long/?utm_source=x",
    )
    assert resolved == "https://example.com/Long"


def test_short_url_resolver_gets_stripped_input() -> None:
    # resolver には、前後の空白を除いた入力の URL を 1 回だけ渡す(GH#688)
    calls: list[str] = []

    def resolver(url: str) -> str:
        calls.append(url)
        return "https://example.com/a"

    resolved = normalize_url("  https://t.co/AbC123\n", resolve_short=resolver)
    assert resolved == "https://example.com/a"
    assert calls == ["https://t.co/AbC123"]


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("http://example.com/a", "http://example.com/a"),
        ("HTTP://Example.com/a", "http://example.com/a"),
    ],
)
def test_short_url_resolving_to_http_kept(target: str, expected: str) -> None:
    # 解決先も入力と同じく http を許し、https に書き換えない(GH#688)
    assert normalize_url("https://t.co/x", resolve_short=lambda _: target) == expected


def test_non_short_host_not_resolved() -> None:
    def explode(url: str) -> str:
        raise AssertionError("resolver must not be called")

    assert normalize_url("https://example.com/a", resolve_short=explode) == "https://example.com/a"


def test_short_url_resolving_to_bad_scheme_rejected() -> None:
    with pytest.raises(UnsupportedSchemeError):
        normalize_url("https://t.co/x", resolve_short=lambda _: "javascript:alert(1)")


def test_short_url_resolving_to_unsplittable_url_rejected() -> None:
    # 解決先も入力 URL と同じく分解の失敗を UrlError 系にそろえる(GH#186)
    with pytest.raises(InvalidUrlError, match="短縮 URL の解決先を分解できない"):
        normalize_url("https://t.co/x", resolve_short=lambda _: "https://[::1/a")


@pytest.mark.parametrize(
    "url",
    [
        "https://",
        "http:///a",
        "https://?x=1",
        "https://#section",
        "https://:8080/a",  # ポートだけで host が無い
        "HTTPS:///A",
    ],
)
def test_hostless_url_rejected(url: str) -> None:
    # host の無い URL は page を指さないので、キーにしない(GH#687。設計 01 §4 の手順 0)
    with pytest.raises(InvalidUrlError, match="host の無い URL"):
        normalize_url(url)


def test_short_url_resolving_to_hostless_url_rejected() -> None:
    with pytest.raises(InvalidUrlError, match="host の無い URL"):
        normalize_url("https://t.co/x", resolve_short=lambda _: "https:///a")


@pytest.mark.parametrize("url", ["https://[v1.x]/a", "https://[v1.[x]/"])
def test_bracketed_non_ipv6_host_rejected(url: str) -> None:
    # urlsplit は IPvFuture を通すが、括弧が外れて別の host と同じキーか、分解し直せない
    # キーになる(GH#687 の review)
    with pytest.raises(InvalidUrlError, match="IPv6 でない"):
        normalize_url(url)


def test_short_url_resolver_value_error_rejected() -> None:
    # 解決の途中で追えない転送先(resolver の ValueError)も UrlError 系にする(GH#186・#691)
    def resolver(url: str) -> str:
        raise ValueError("Invalid IPv6 URL")

    with pytest.raises(InvalidUrlError, match="短縮 URL の転送先を追えない"):
        normalize_url("https://t.co/x", resolve_short=resolver)


# --- content_hash (h1) ---


def test_normalize_text_nfkc_lower_url_removal_whitespace() -> None:
    text = normalize_text_for_hash("ＡＢＣ Title", "本文  https://t.co/abc です\n\n改行")
    assert text == "abc title 本文 です 改行"


def test_normalize_text_treats_none_as_empty() -> None:
    # title か body が無いときは空文字として扱う。X のブックマークは title に None を渡す(GH#688)
    assert normalize_text_for_hash(None, "本文です") == "本文です"
    assert normalize_text_for_hash("Title", None) == "title"


def test_content_hash_has_rule_prefix_and_is_stable() -> None:
    a = content_hash("abc title 本文")
    assert a.startswith("sha256:")
    assert a == content_hash("abc title 本文")
    assert a != content_hash("abc title 本文!")


def test_hash_differs_from_unprefixed_sha256() -> None:
    import hashlib

    text = "same text"
    assert content_hash(text) != f"sha256:{hashlib.sha256(text.encode()).hexdigest()}"


def test_dedup_eligibility_threshold() -> None:
    assert is_dedup_eligible("x" * 20) is True
    assert is_dedup_eligible("x" * 19) is False
    assert is_dedup_eligible(normalize_text_for_hash(None, None)) is False  # manual 相当


# --- is_x_url(本文抽出と今すぐの深掘りの取り直しが X のページを取りに行かない判定。GH#717) ---


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://x.com/i/web/status/1", True),
        ("https://www.x.com/a/status/1", True),
        ("https://twitter.com/a/status/1", True),
        ("https://mobile.twitter.com/a/status/1", True),
        ("http://x.com./i/web/status/1", True),  # 末尾のドット
        ("https://X.COM/i/web/status/1", True),
        ("https://m.twitter.com/a/status/1", True),  # X_HOSTS に無い subdomain
        ("https://mobile.x.com/i/web/status/1", True),
        ("https://notx.com/a", False),  # 名前が似ているだけの別の domain
        ("https://x.com.example.com/a", False),
        ("https://example.com/?u=https://x.com/a", False),  # host でなく query に入っているだけ
        ("http://[::1/a", False),  # 分解できない URL
        ("", False),
    ],
)
def test_is_x_url(url: str, expected: bool) -> None:
    assert is_x_url(url) is expected
