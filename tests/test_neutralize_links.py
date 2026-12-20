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


def _parser(*, table: bool) -> MarkdownIt:
    parser = MarkdownIt("commonmark").disable("text_join")
    if table:
        parser.enable("table")
    parser.validateLink = lambda url: True  # type: ignore[method-assign]
    return parser


_PARSERS = (_parser(table=False), _parser(table=True))
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s<>\"'`]+")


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
    return [
        m[0] for m in _URL.finditer(text)
        if neutralize._url_key(neutralize._trim_url(m[0])) not in keys
    ]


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
    "a", "https://bad.example/", "https://ok.example/", "https://ok.example/a_(b)",
    "[t](https://bad.example/)", "[t](https://ok.example/)", "<https://bad.example/>",
    "<me@bad.example>", "[r]: ", "[r]", "```", "~~~", "```\n", "\n```\n", "- ", "> ", "1. ",
    "[[N]]", "![i](https://bad.example/p.png)", "](", "`https://bad.example/`", "\\`", "``",
    "javascript:x", "$$", "%%", "&#58;", "| a |", "\n|---|\n", "<img src=x>",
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


@pytest.mark.parametrize(
    "unit",
    [
        "[", "[x](", "](\\", "a-", "[x](\\)", "\\\\", "(x)", "<a:", "https://a)", "[x](a ", "![",
        "[r]: https://b.example/ ",
    ],
)
def test_link_filter_time_grows_linearly(unit: str) -> None:
    small = _seconds(lambda: neutralize_untrusted_links(unit * 1000, set()))
    large = _seconds(lambda: neutralize_untrusted_links(unit * 8000, set()))
    assert large < 20 * small + 0.05  # 8 倍の入力。2 乗なら 64 倍になる
