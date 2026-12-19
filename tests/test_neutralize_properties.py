"""プラグインに実行されうるコードを直す neutralize の性質の test(GH#384)。

例を書く test(tests/test_neutralize.py)に加える。入力は Hypothesis が記号と語を並べて作る。
どこがコードかは markdown-it-py を CommonMark の目安にして読む(Obsidian の parser とは別物)。
許可の一覧(_CODE_LANGUAGES)と、GH#377 の判定(_fenced_lines)を見るため、private な名前も
import する。見つかった反例は、例を書く test として tests/test_neutralize.py に残す。
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from unittest import mock

from hypothesis import assume, given, settings
from hypothesis import strategies as st
from markdown_it import MarkdownIt
from markdown_it.token import Token

from app.export import neutralize
from app.export.neutralize import (
    _AUTOLINK,
    _CODE_LANGUAGES,
    _CONTAINER,
    _LINE_BREAK,
    _disarm_plugin_code,
    _fenced_lines,
    _may_be_fence,
    _unclosed_runs,
    neutralize_markdown,
    neutralize_note,
    neutralize_untrusted_links,
)

# runner の混み具合で 1 件の時間が延びても落ちないよう、時間の上限は外す。CI では Hypothesis の
# 組み込みの ci profile が効き(環境変数 CI で判定)、入力を毎回同じにする(derandomize)
_SETTINGS = settings(deadline=None)

# JS の String.prototype.trim が外す文字(ECMAScript の WhiteSpace と LineTerminator)。
# Dataview は、コードの文字をこれで trim してから接頭辞を見る
_JS_TRIM = (
    "\t\v\f\ufeff \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009"
    "\u200a\u202f\u205f\u3000\n\r\u2028\u2029"
)
# Dataview の既定の接頭辞(inlineQueryPrefix・inlineJsQueryPrefix)
_QUERY_PREFIXES = ("=", "$=")
_PARSERS = (MarkdownIt("commonmark"), MarkdownIt("commonmark").enable("table"))

_SYMBOLS = [
    *"`~=$>-*+1.)[^]:\\{}&#;",
    " ", "\t", "\n", "\r", "\v", "\x85", "\xa0", "\u2028", "\u2029", "\ufeff", "\u3000",
]
_WORDS = [
    "a", "x", "dataviewjs", "dataview", "python", "Python", "mermaid", "untrusted",
    "```", "~~~", "$$", "%%", "<img src=x>", "![a](https://e.example/a.png)", "[r]: ",
    "https://bad.example/", "[](https://bad.example/)", "<=x@a.b>", "    ", "\n\n",
    "```python\n", "\n```\n", "[^1]: ", "- [ ] ",
]
_texts = st.lists(st.sampled_from(_SYMBOLS + _WORDS), max_size=40).map("".join)
# `$$`・`%%` を含まない文(GH#377 の判定がフェンスの組を信じる文)
_texts_without_math = st.lists(
    st.sampled_from([t for t in _SYMBOLS + _WORDS if "$" not in t and "%" not in t]),
    max_size=40,
).map("".join)


def _tokens(text: str) -> Iterator[Token]:
    for parser in _PARSERS:
        stack = list(parser.parse(text))
        while stack:
            token = stack.pop()
            yield token
            stack.extend(token.children or [])


def _violations(text: str) -> list[str]:
    """許可の一覧に無い言語名のフェンスと、Dataview の接頭辞で始まるコード。"""
    found = []
    for token in _tokens(text):
        if token.type == "fence":
            info = token.info.strip()
            if info and info not in _CODE_LANGUAGES:
                found.append(f"言語名の欄 {info!r}")
        if token.type in ("fence", "code_block", "code_inline") and token.content.lstrip(
            _JS_TRIM
        ).startswith(_QUERY_PREFIXES):
            found.append(f"{token.type} の先頭 {token.content[:20]!r}")
    # U+2028・U+2029 を行の区切りとみなす見方。区間に足した目印の語の後ろに元の語が残るので、
    # 最初の語だけを見る
    broken = text.replace("\u2028", "\n").replace("\u2029", "\n")
    if broken != text:
        for token in _tokens(broken):
            words = token.info.split() if token.type == "fence" else []
            if words and words[0].lower() not in _CODE_LANGUAGES:
                found.append(f"区切りの見方の言語名 {words[0]!r}")
    return found


@_SETTINGS
@given(text=_texts)
def test_applying_twice_changes_nothing(text: str) -> None:
    once = neutralize_markdown(text)
    assert neutralize_markdown(once) == once


@_SETTINGS
@given(text=_texts)
def test_no_plugin_code_is_left(text: str) -> None:
    # neutralize_markdown、組み立て(neutralize_untrusted_links)、公開の直前の直し
    # (neutralize_note)の、どの段の文にも残らない
    markdown = neutralize_markdown(text)
    linked = neutralize_untrusted_links(text, set())
    for out in (markdown, linked, neutralize_note(linked)):
        assert _violations(out) == [], out


# Items・Daily の GENERATED の前に本人が置きうる、閉じていないブロック(と、何も置かないとき)
_PRECEDING = ["", "```\n", "~~~\n", "<details>\n", "<div>\n", "> ```\n", "    a\n"]
_TAG_START = re.compile(r"<[A-Za-z/!?]")


@_SETTINGS
@given(text=_texts, preceding=st.sampled_from(_PRECEDING))
def test_untrusted_code_mode_is_safe_after_any_preceding_text(text: str, preceding: str) -> None:
    # trust_code=False の出力は、前に何を置いても、プラグインのコードと生の HTML を残さない
    out = neutralize_markdown(text, trust_code=False)
    assert neutralize_markdown(out, trust_code=False) == out
    raw = [m[0] for m in _TAG_START.finditer(out) if _AUTOLINK.match(out, m.start()) is None]
    assert raw == [], out
    note = f"{preceding}<!-- GENERATED:BEGIN -->\n{out}\n<!-- GENERATED:END -->"
    assert _violations(note) == [], note


_LANGUAGES = sorted(_CODE_LANGUAGES)
_mixed_case_languages = st.sampled_from(_LANGUAGES).flatmap(
    lambda word: st.tuples(*(st.sampled_from([ch, ch.upper()]) for ch in word)).map("".join)
)
_BODY_PIECES = [
    *"ab =$+-><`~[]", " ", "\t", "\u3000", "\ufeff", "x = 1", "= y", "$= z", "  = w", "> =",
    "1. =", "- [ ] =",
]
# フェンスの形の行(コンテナの記号の後ろに ``` / ~~~)は、組を閉じたり規則 A で変わったりするので
# 除く。行の終わりが ``` の行も、CodeMirror 5 がフェンスを閉じうるので組を信じなくなるので除く
_body_lines = (
    st.lists(st.sampled_from(_BODY_PIECES), max_size=8)
    .map("".join)
    .filter(lambda line: not line[_CONTAINER.match(line).end() :].startswith(("```", "~~~")))
    .filter(lambda line: not line.rstrip(" ").endswith("```"))
)


@_SETTINGS
@given(language=_mixed_case_languages, body=st.lists(_body_lines, max_size=6))
def test_allowed_language_block_keeps_body(language: str, body: list[str]) -> None:
    source = "\n".join([f"```{language}", *body, "```"])
    assume("$$" not in source and "%%" not in source)
    out = neutralize_markdown(source).split("\n")
    assert out[0] == f"```{language.lower()}"
    assert out[-1] == "```"
    # 中身は元のまま。例外は、空白だけでない最初の行が接頭辞で始まるときの `\` の 1 文字だけ
    expected = list(body)
    first = next((k for k, line in enumerate(body) if line.strip(_JS_TRIM)), None)
    if first is not None:
        head = body[first].lstrip(_JS_TRIM)
        if head.startswith(_QUERY_PREFIXES):
            expected[first] = body[first][: len(body[first]) - len(head)] + "\\" + head
    assert out[1:-1] == expected


@_SETTINGS
@given(text=_texts)
def test_line_count_is_kept(text: str) -> None:
    # neutralize_markdown は `\r\n`・`\r` を `\n` に揃える。揃えた後の行の数は変えない
    text = text.replace("\r", "")
    assert neutralize_markdown(text).count("\n") == text.count("\n")


@_SETTINGS
@given(text=_texts)
def test_disarming_keeps_line_breaks(text: str) -> None:
    # GH#384 の直し(_disarm_plugin_code)は、改行の形(`\r\n`・`\r`・`\n`)と並びを変えない
    assert _LINE_BREAK.findall(_disarm_plugin_code(text)) == _LINE_BREAK.findall(text)


@_SETTINGS
@given(text=_texts)
def test_inline_code_closes_within_each_line(text: str) -> None:
    # コードを信じない直しでは、どの行もインラインのコードが行の中で閉じる(規則 C)。フェンスの
    # 形の行はチルダの並びになり、バッククォートでフェンスを開く行は残らない。CodeMirror 5 が
    # 閉じないコードを次の行へ続けて、行頭の記法の後ろで再開することがないように
    out = neutralize_markdown(text, trust_code=False)
    for line in out.split("\n"):
        assert _unclosed_runs(line, single_only=False) == [], line
        if _may_be_fence(line):
            assert line[_CONTAINER.match(line).end()] == "~", line


_LINK_WORDS = [
    "https://bad.example/a", "<https://bad.example/b>", "[t](https://bad.example/c)",
    "<me@bad.example>", "[x]: ", "[", "](", "\\", "`", '"t"', "> ", "# ",
]
_link_texts = st.lists(st.sampled_from(_SYMBOLS + _WORDS + _LINK_WORDS), max_size=40).map("".join)


@_SETTINGS
@given(text=_link_texts)
def test_link_neutralizing_survives_publish(text: str) -> None:
    # 組み立ての本文(neutralize_untrusted_links の戻り値)に frontmatter を付けたノートは、公開の
    # 直前の直し(neutralize_note)で変わらない
    built = neutralize_untrusted_links(text, set())
    head = "---\ntitle: a\n---\n"
    assert neutralize_note(head + built) == head + built


_TAG_NAME = re.compile(r"<([A-Za-z/!?][A-Za-z]*)")


def _commonmark_tokens(text: str) -> Iterator[Token]:
    stack = list(MarkdownIt("commonmark").parse(text))
    while stack:
        token = stack.pop()
        yield token
        stack.extend(token.children or [])


def _raw_tags(text: str) -> Counter[str]:
    """CommonMark の見方で、コードの外に残った生の HTML のタグの名前。"""
    return Counter(
        name
        for token in _commonmark_tokens(text)
        if token.type.startswith("html")
        for name in _TAG_NAME.findall(token.content)
    )


def _link_targets(text: str) -> Counter[str]:
    """CommonMark の見方で描画されるリンクと画像の宛先。"""
    return Counter(
        str(token.attrGet("href") or token.attrGet("src"))
        for token in _commonmark_tokens(text)
        if token.type in ("link_open", "image")
    )


def _without_plugin_disarming() -> mock._patch:  # type: ignore[type-arg]
    """GH#384 の直し(_disarm_plugin_code)を外した版にする。比べる相手(oracle)に使う。"""
    return mock.patch.object(neutralize, "_disarm_plugin_code", lambda text, **_: text)


@_SETTINGS
@given(text=_texts)
def test_plugin_disarming_does_not_widen_gh377_code(text: str) -> None:
    # GH#384 の直しは、GH#377 がコードとみなして残す HTML を増やさない(守る範囲を狭めるだけ)。
    # GH#384 の直しを外した版が直すタグは、直しのある版でも直す
    for trust_code in (True, False):
        with _without_plugin_disarming():
            base = neutralize.neutralize_markdown(text, trust_code=trust_code)
        full = neutralize.neutralize_markdown(text, trust_code=trust_code)
        assert not _raw_tags(full) - _raw_tags(base), (base, full)


@_SETTINGS
@given(text=_link_texts)
def test_plugin_disarming_does_not_keep_more_links(text: str) -> None:
    # GH#384 の直しは、リンクの直しがコードとみなして残すリンクを増やさない。GH#384 の直しを
    # 外した版が消すリンクは、直しのある版でも消す
    with _without_plugin_disarming():
        base = neutralize.neutralize_untrusted_links(text, set())
    full = neutralize.neutralize_untrusted_links(text, set())
    assert not _link_targets(full) - _link_targets(base), (base, full)


@_SETTINGS
@given(text=_texts_without_math)
def test_disarming_keeps_trusted_gh377_fence_judgement(text: str) -> None:
    # 直す前に組を信じる文では、直した後も同じ組になる。直す前に信じない文は、規則 C で並びが
    # 文字になって組になることがあるが、_trusted_pairs が直す前の文も見るので信じない
    text = text.replace("\r", "")
    before = _fenced_lines(text.split("\n"))
    if any(before):
        assert _fenced_lines(_disarm_plugin_code(text).split("\n")) == before
