"""リンクの直し(neutralize_untrusted_links)の例と性質の test(GH#635・GH#701)。

許していない URL がクリックできるかは、実装の確かめ(_unsafe_lines)とは別の読み方で見る。
リンクと画像の宛先は、markdown-it-py で HTML に描画して <a href>・<img src> を読む。裸の URL は、
escape と文字参照で区切った文をつなげない token の文で見る(Obsidian も markdown-it の linkify も、
区切られた文を 1 つの URL として読まない)。合格の線は CommonMark で、CodeMirror 5 だけが読む形は
対象にしない(GH#699 で決めた線)。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from html.parser import HTMLParser

import pytest
from hypothesis import event, given, settings
from hypothesis import strategies as st
from markdown_it import MarkdownIt

from app.export import neutralize
from app.export.neutralize import neutralize_markdown, neutralize_untrusted_links

# runner の混み具合で 1 件の時間が延びても落ちないよう、時間の上限は外す
_SETTINGS = settings(deadline=None)
_ALLOWED = frozenset({"https://ok.example/", "https://ok.example/a_(b)"})


def _parser(*, table: bool, every_scheme: bool) -> MarkdownIt:
    parser = MarkdownIt("commonmark").disable("text_join")
    if table:
        parser.enable("table")
    if every_scheme:  # `javascript:` などの宛先もリンクとして描画する
        parser.validateLink = lambda url: True  # type: ignore[method-assign]
    return parser


# 標準の設定と、スキームの判定を外した設定の両方で描画する(判定によってリンクの定義の読み方が
# 変わり、片方でしかリンクにならない形がある)
_PARSERS = tuple(
    _parser(table=table, every_scheme=every_scheme)
    for table in (False, True)
    for every_scheme in (False, True)
)
_SCHEME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-")
_URL_TAIL = re.compile(r"[^\s<>\"'`]+")
_URL_START = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://")


class _Targets(HTMLParser):
    """描画した HTML の <a href> と <img src>。"""

    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "a":
            self.urls.append(values.get("href") or "")
        elif tag == "img":
            self.urls.append(values.get("src") or "")


def _keys(allowed: Iterable[str]) -> set[tuple[str, ...]]:
    keys = set()
    for url in allowed:
        for form in (url, _PARSERS[0].normalizeLink(url)):
            if (key := neutralize._url_key(form)) is not None:
                keys.add(key)
    return keys


def _bare(text: str, keys: set[tuple[str, ...]]) -> list[str]:
    """文の中の `スキーム://…` のうち、許していないもの。

    スキームは `://` の前のスキームの字の並び全体(長さは限らない)。URL は空白などで区切られる
    並びの左から読み、URL の中の `://` は、その URL の一部とする(裸の URL を左から 1 つの
    リンクにする描画側に合わせる)。
    """
    found = []
    pos = 0
    while (colon := text.find("://", pos)) >= 0:
        start = colon
        while start > 0 and text[start - 1] in _SCHEME_CHARS:
            start -= 1
        head = _URL_START.search(text, start, colon + 3)  # スキームは英字で始まる
        tail = _URL_TAIL.match(text, colon + 3) if head is not None else None
        if head is None or tail is None:
            pos = colon + 1
            continue
        url = text[head.start() : tail.end()]
        if neutralize._url_key(neutralize._trim_url(url)) not in keys:
            found.append(url)
        pos = tail.end()
    return found


def clickable(text: str, allowed: Iterable[str] = ()) -> list[str]:
    """CommonMark で描画したとき、許していない URL がクリックできる所(宛先か URL の並び)。"""
    keys = _keys(allowed)
    found: list[str] = []
    for parser in _PARSERS:
        targets = _Targets()
        targets.feed(parser.render(text))
        found += [url for url in targets.urls if neutralize._url_key(url) not in keys]
        for token in parser.parse(text):
            if token.type == "html_block":
                found += _bare(token.content, keys)
            depth = 0  # リンクの中の文は、それ自体はリンクにならない
            for child in token.children or []:
                if child.type == "link_open":
                    depth += 1
                elif child.type == "link_close":
                    depth -= 1
                elif depth == 0 and child.type in ("text", "html_inline"):
                    found += _bare(child.content, keys)
    return found


def _check(source: str, allowed: Iterable[str] = ()) -> str:
    result = neutralize_untrusted_links(source, set(allowed))
    assert clickable(result, allowed) == []
    assert neutralize_untrusted_links(result, set(allowed)) == result
    assert neutralize_markdown(result) == result
    return result


# --- 例(GH#701 に挙げた種類) ---


def test_link_after_code_span_across_lines_is_not_clickable() -> None:
    # 2 行目だけを見ると閉じたコードに見えるが、CommonMark は行をまたいで組にする
    _check("`\n` [x](https://bad.example/) `")


def test_link_split_across_lines_is_not_clickable() -> None:
    _check("[x](\nhttps://bad.example/)")


def test_nested_links_are_not_clickable() -> None:
    result = _check("[a [b](https://bad.example/) c](https://bad.example/2)")
    assert "a" in result and "b" in result and "c" in result


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # 区切りの最初の字を escape しないよう、`\` の後ろに空白を挟む
        ("x\\https://bad.example/ y", "x\\ `https://bad.example/` y"),
        # 隣のバッククォートと並びがつながらないよう、空白を挟む。組にならない並びがあるので、
        # 区切りはどの並びよりも長くする
        ("``https://bad.example/", "`` ```https://bad.example/```"),
        ("https://bad.example/``", "```https://bad.example/``` ``"),
        ("``a` https://bad.example/", "``a` ```https://bad.example/```"),
        ("a ` b https://bad.example/", "a ` b ``https://bad.example/``"),
        # 並びがどれも組になるまとまりでは、区切りは 1 つのまま
        ("`code`https://bad.example/", "`code` `https://bad.example/`"),
        ("`code` https://bad.example/", "`code` `https://bad.example/`"),
    ],
)
def test_url_next_to_backtick_or_backslash_is_wrapped(source: str, expected: str) -> None:
    assert _check(source) == expected


def test_footnote_definition_is_kept() -> None:
    # Obsidian の脚注の定義(label が ^ で始まる)は、リンクの定義として書き換えない
    assert _check("[^1]: 根拠は弱い [t](https://bad.example/)") == "[^1]: 根拠は弱い t"


def test_only_lines_with_clickable_urls_change() -> None:
    source = (
        "## 見出し `code`\n\n[^1]: 脚注 https://ok.example/\n\n"
        "[r]: 説明 の語\n\n本文 [t](https://bad.example/) と `x`"
    )
    assert _check(source, _ALLOWED) == source.replace("[t](https://bad.example/)", "t")


def test_reference_definition_label_and_suffix_are_not_clickable() -> None:
    # 宛先の後ろの文も直す(後ろの文があると定義にならず、段落の文として描画される)
    assert _check("[r]: https://bad.example/ [x](https://bad.example/2)\n\n[r]") == (
        "[r] `https://bad.example/` x\n\n[r]"
    )
    assert _check("[r]: https://bad.example/ https://bad.example/3") == (
        "[r] `https://bad.example/` `https://bad.example/3`"
    )
    _check("[r]:\n  https://bad.example/\n\n[r]")


@pytest.mark.parametrize(
    "source",
    [
        "[t](https://bad.example/\\)",
        "[t](https://bad.example/a\\",
        "\\[t](https://bad.example/)",
        "https://bad.example/\\",
        "[t](<https://bad.example/>)",
        "[t](https://bad.example/%5C)",
        "[[N]](https://bad.example/)",
    ],
)
def test_escapes_and_trailing_backslash_do_not_leave_links(source: str) -> None:
    _check(source)


def test_non_http_and_relative_links_are_not_clickable() -> None:
    _check("[x](javascript:alert(1)) [y](notes/a.md) [z](file:///etc/hosts) <obsidian://open>")


def test_autolink_in_title_of_definition_with_rejected_scheme_is_not_clickable() -> None:
    # 標準の設定の markdown-it は `file:` の宛先の定義を受け付けず、行を段落として読む。題の中の
    # 自動リンクがリンクになる
    _check('[r]: file:note "<https://bad.example/>"')


def test_adjacent_autolinks_are_wrapped_separately() -> None:
    source = "<https://a.example/><https://b.example/>"
    assert _check(source) == "`https://a.example/` `https://b.example/`"


def test_long_backtick_run_does_not_grow_output_quadratically() -> None:
    # まとまりに長いバッククォートの並びがあると、包む区切りを長くせず _disarm に任せる
    n = 256
    source = "x" + "`" * n + " https://bad.example/" * n
    result = _check(source)
    assert len(result) < 3 * len(source)


def test_long_scheme_is_read_whole() -> None:
    # スキームの末尾だけを読むと `https` に見えるが、全体は許していないスキーム
    _check("a" + "1" * 27 + "https://ok.example/", _ALLOWED)


def test_url_inside_allowed_url_is_left_as_is() -> None:
    # 許した URL の中の `://` は、その URL の一部(Web アーカイブの URL など)
    allowed = {"https://archive.example/web/2026/https://other.example/a"}
    source = "保存: https://archive.example/web/2026/https://other.example/a と [t](https://bad.example/)"
    result = _check(source, allowed)
    assert "https://archive.example/web/2026/https://other.example/a" in result


def test_empty_label_between_wrapped_url_and_code_keeps_spans_apart() -> None:
    assert _check("<https://a.example/>[](x)`code`") == "`https://a.example/` `code`"
    assert _check("`a`[](https://bad.example/)`b`") == "`a` `b`"
    # 閉じていないバッククォートのある行(行全体を 1 つの部分として直す)
    assert _check("`a`[](x)`b` `") == "`a` `b` `"


def test_escaped_backslash_is_not_read_as_escaped_image() -> None:
    # `\\` の後ろの `!` は escape されていない。2 本目の `\` を画像と一緒に消すと、残った `\` が
    # 次のコードの区切りを escape する
    assert _check("\\\\![](img.png)`b` `") == "\\\\`b` `"
    # `\[` はリンクを始めない(宛先の URL だけを包む)
    assert _check("\\[t](https://bad.example/)") == "\\[t](`https://bad.example/`)"


def test_output_just_under_verify_limit_is_stable() -> None:
    # 直して上限を超えたら、確かめずに全体を直す(2 回目も同じ結果になる)
    limit = neutralize._VERIFY_MAX_CHARS
    _check("a" * (limit - 23) + "\n\nhttps://bad.example/")


def test_allowed_links_are_left_as_is() -> None:
    source = "[t](https://ok.example/) https://ok.example/ <https://ok.example/> [[ノート]]"
    assert _check(source, _ALLOWED) == source


def test_disarm_breaks_only_untrusted_urls() -> None:
    keys = neutralize._allowed_keys(set(_ALLOWED))
    line = "[t](https://bad.example/) https://ok.example/ <b>"
    result = neutralize._disarm(line, [0], keys)
    assert result == "&#91;t](https&#58;//bad.example/) https://ok.example/ &lt;b>"
    assert clickable(result, _ALLOWED) == []
    assert "https://ok.example/" in result


def test_input_over_verify_limit_is_disarmed_without_parsing() -> None:
    source = "[x](https://bad.example/) " * (neutralize._VERIFY_MAX_CHARS // 26 + 1)
    result = neutralize_untrusted_links(source, set())
    assert "[" not in result and "://" not in result
    assert clickable(result) == []


# --- 性質 ---

_SYMBOLS = [*"`~>-*+1.)[]():\\<>!_|", " ", "\t", "\n", "\n\n", "    "]
_WORDS = [
    "a",
    "https://bad.example/",
    "https://ok.example/",
    "https://ok.example/a_(b)",
    "[t](https://bad.example/)",
    "[t](https://ok.example/)",
    "<https://bad.example/>",
    "<me@bad.example>",
    "[r]: ",
    "[r]",
    "```",
    "~~~",
    "```\n",
    "\n```\n",
    "- ",
    "> ",
    "1. ",
    "[[N]]",
    "![i](https://bad.example/p.png)",
    "](",
    "`https://bad.example/`",
    "\\`",
    "``",
    "javascript:x",
    "$$",
    "%%",
    "&#58;",
    "| a |",
    "\n|---|\n",
    "<img src=x>",
]
_texts = st.lists(st.sampled_from(_SYMBOLS + _WORDS), max_size=40).map("".join)


@_SETTINGS
@given(_texts)
def test_no_untrusted_url_is_clickable_and_result_is_stable(text: str) -> None:
    base = neutralize_markdown(text)
    clean = not clickable(base, _ALLOWED)
    event(f"clickable before the filter: {not clean}")  # 空振りしていないかを統計で見る
    result = neutralize_untrusted_links(base, set(_ALLOWED))
    assert clickable(result, _ALLOWED) == []
    # 公開の直前の neutralize_note でも、もう一度かけても変わらない(GH#384 の直しと組み合わせる)
    assert neutralize_markdown(result) == result
    assert neutralize_untrusted_links(neutralize_markdown(result), set(_ALLOWED)) == result
    if clean:
        assert result == base  # 直す所の無い文は変えない


@_SETTINGS
@given(_texts)
def test_disarm_of_every_line_leaves_no_link(text: str) -> None:
    base = neutralize_markdown(text)
    every = range(base.count("\n") + 1)
    result = neutralize._disarm(base, every, set(), every_url=True)
    assert clickable(result) == []
    assert neutralize_markdown(result) == result


# --- 時間(入力の長さに比例する) ---


def _seconds(run: Callable[[], object]) -> float:
    best = float("inf")
    for _ in range(2):
        start = time.perf_counter()
        run()
        best = min(best, time.perf_counter() - start)
    return best


def test_reference_definition_pattern_does_not_backtrack() -> None:
    # 戻って読み直す作りだと、引用の記号が 4 つ増えるごとに 10 倍以上かかる(26 個で数秒)
    assert _seconds(lambda: neutralize._REFERENCE.fullmatch("> " * 26 + "x")) < 0.5


_BAD = " https://bad.example/"


@pytest.mark.parametrize(
    "make",
    [
        # 許していない URL を足して、形で読む直し(_filter_lines・_LinkScanner)も通す
        *[
            (lambda n, u=unit: u * n + _BAD)
            for unit in [
                "[",
                "[x](",
                "](\\",
                "a-",
                "[x](\\)",
                "\\\\",
                "(x)",
                "<a:",
                "https://a)",
                "[x](a ",
                "![",
                "[r]: https://b.example/ ",
                "[x](< ",
                "[x](a" + _BAD,
            ]
        ],
        # 候補ごとに同じ空白を読み直さない
        lambda n: "[" * n + "](" + " " * n + "x" + _BAD,
        lambda n: "x" + "`" * n + _BAD * n,
        lambda n: "[](x)" * n + _BAD,
        lambda n: "https://a.example/" * n + _BAD,
        lambda n: "://" * n + _BAD,  # スキームの無い `://` の後ろを読み直さない
    ],
)
def test_link_filter_time_grows_linearly(make: Callable[[int], str]) -> None:
    # 大きい方も、直した後まで上限(100,000 字)に収まる回数にし、同じ処理の時間を比べる
    small = _seconds(lambda: neutralize_untrusted_links(make(400), set()))
    large = _seconds(lambda: neutralize_untrusted_links(make(3200), set()))
    assert large < 20 * small + 0.05  # 8 倍の入力。2 乗なら 64 倍になる


@pytest.mark.parametrize(
    "make",
    [
        lambda n: "[" * n + "](" + " " * n + "x" + _BAD,  # 同じ `](` の宛先を候補ごとに読まない
        lambda n: "[x](< " * n + _BAD,  # `<` ごとに行末まで `>` を探さない
        lambda n: "[x](a" * n + _BAD,
        lambda n: "[" * n + _BAD,
        lambda n: "x" + "`" * n + _BAD * n,
        lambda n: "[](x)" * n + _BAD,  # 空の label を出力に足さない
    ],
)
def test_shape_filter_time_grows_linearly(make: Callable[[int], str]) -> None:
    # 全体の時間は parser が大半を占めるので、形で読む直しだけの時間も見る
    keys = neutralize._allowed_keys(set())

    def run(n: int) -> Callable[[], object]:
        text = make(n)
        lines = set(range(text.count("\n") + 1))
        return lambda: neutralize._filter_lines(text, keys, lines)

    small = _seconds(run(500))
    large = _seconds(run(4000))
    assert large < 20 * small + 0.01  # 8 倍の入力。2 乗なら 64 倍になる
