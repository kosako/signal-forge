"""vault に書く untrusted な Markdown の埋め込みと生の HTML(GH#377)と、プラグインに実行されうる
コード(GH#384)を直す。性質の test は tests/test_neutralize_properties.py にある。
"""

import time

import pytest
from markdown_it import MarkdownIt

from app.export.neutralize import (
    _unclosed_runs,
    neutralize_markdown,
    neutralize_note,
    neutralize_untrusted_links,
    source_urls,
)


def test_untrusted_links_only_keep_source_urls_and_are_idempotent() -> None:
    allowed = {"https://Example.com/path/", "https://source.example/article"}
    source = (
        "[残る](HTTPS://EXAMPLE.COM/path) [外す](https://other.example/) "
        "![画像](https://other.example/p.png) \\![画像2](https://other.example/q.png)\n"
        "https://other.example/raw <https://other.example/auto> "
        "<https://source.example/article>\n"
        "[bad]: https://other.example/ref\n"
        "[good]: https://source.example/article\n"
        "[unsafe](javascript:alert) [empty]() <obsidian://open> file://private/note\n"
        "[[Vault Note]] `https://other.example/code`\n"
        "```md\n[code](https://other.example/code)\n```"
    )
    result = neutralize_untrusted_links(source, allowed)
    assert "[残る](HTTPS://EXAMPLE.COM/path)" in result
    assert "<https://source.example/article>" in result
    assert "[外す](" not in result and "外す" in result
    assert "![画像](" not in result and "\\![画像2](" not in result
    assert "`https://other.example/raw`" in result
    assert "`https://other.example/auto`" in result
    assert "[bad]:" not in result and "`https://other.example/ref`" in result
    assert "[good]: https://source.example/article" in result
    assert "[unsafe](" not in result and "<obsidian://open>" not in result
    assert "[empty](" not in result and "empty" in result
    assert "`file://private/note`" in result
    assert "[[Vault Note]]" in result and "`https://other.example/code`" in result
    assert "[code](https://other.example/code)" in result
    assert neutralize_untrusted_links(result, allowed) == result
    assert neutralize_untrusted_links(
        neutralize_markdown(result), allowed
    ) == neutralize_markdown(result)
    combined = neutralize_untrusted_links(neutralize_markdown(source), allowed)
    assert neutralize_untrusted_links(neutralize_markdown(combined), allowed) == combined


def test_untrusted_links_require_exact_path_and_http_scheme() -> None:
    allowed = {"https://example.com/Path", "file://private/note"}
    source = (
        "[same](https://EXAMPLE.com/Path/) [different](https://example.com/path) "
        "[file](file://private/note) ![local](attachments/a.png)"
    )
    result = neutralize_untrusted_links(source, allowed)
    assert "[same](https://EXAMPLE.com/Path/)" in result
    assert "[different](" not in result and "[file](" not in result
    assert "![local](" not in result


def test_untrusted_bare_url_stops_before_quote() -> None:
    source = '<img src="https://bad.example/p.png">'
    result = neutralize_untrusted_links(source, set())
    # リンクの直しの前後に neutralize_markdown をかけるので、生の HTML の `<` も直る(GH#384)
    assert result == '&lt;img src="`https://bad.example/p.png`">'
    assert neutralize_untrusted_links(result, set()) == result


def test_untrusted_email_autolink_is_not_clickable() -> None:
    source = "Contact <me@bad.example>"
    result = neutralize_untrusted_links(source, set())
    assert result == "Contact `me@bad.example`"
    assert neutralize_untrusted_links(result, set()) == result


@pytest.mark.parametrize("prefix", ["> ", "> > ", "- ", "> - ", "1. "])
def test_untrusted_reference_in_quote_or_list_loses_definition(prefix: str) -> None:
    source = f"{prefix}[r]: https://bad.example/ref"
    result = neutralize_untrusted_links(source, set())
    assert result == f"{prefix}[r] `https://bad.example/ref`"
    assert neutralize_untrusted_links(result, set()) == result


def test_untrusted_url_with_ambiguous_code_delimiters_is_idempotent() -> None:
    source = "``a` https://bad.example/amb"
    result = neutralize_untrusted_links(source, set())
    # 閉じない並びを先に文字にしてから(規則 C。GH#384)、URL をコードで包む
    assert result == "\\`\\`a\\` `https://bad.example/amb`"
    assert neutralize_untrusted_links(result, set()) == result


def test_source_urls_trim_sentence_punctuation() -> None:
    assert source_urls(
        "See (https://example.com/a). And [b](https://example.com/b) "
        "plus https://example.com/a_(b)."
    ) == {
        "https://example.com/a", "https://example.com/b", "https://example.com/a_(b)"
    }

# --- 画像の埋め込み ---


@pytest.mark.parametrize(
    "source",
    [
        "![図](https://e.example/a.png)",
        "![](http://e.example/a.png)",
        '![図](https://e.example/a.png "題")',
        "![図](//e.example/a.png)",
        "![図](/abs/a.png)",
        "![図](https://e.example/a_(1).png)",
        "![図](data:image/png;base64,AAAA)",
        "![図](file:///tmp/a.png)",
        # 宛先に実体参照(`&#58;` = `:`)があっても vault の中とはみなさない
        "![図](https&#58;//e.example/a.png)",
        "![図](\\\\host/a.png)",
        "![図](a\\_b.png)",
        "![図](a b.png)",
        "![図](a_(1).png)",  # 括弧のある宛先は vault の中でも残さない
        '![図](a.png "題")',  # タイトルつき
        "![図 `x`](a.png)",  # 代替テキストにバッククォート
        "![図](https://e.example/a.png",  # 閉じていない(抜粋の切り詰めなど)
        "![[図]](https://e.example/a.png)",
    ],
)
def test_image_becomes_link_with_destination_unchanged(source) -> None:
    # `!` を escape するだけ。宛先は 1 文字も書き換えない(ふつうのリンクとして押せる)
    assert neutralize_markdown(source) == "\\" + source


def test_image_in_sentence_and_reference_style() -> None:
    assert neutralize_markdown("前 ![a](https://e.example/1.png) 後") == (
        "前 \\![a](https://e.example/1.png) 後"
    )
    source = "![図][ref] と ![ref]\n\n[ref]: https://e.example/a.png"
    # 参照形式もふつうのリンクとして残る(定義は変えない)
    assert neutralize_markdown(source) == (
        "\\![図][ref] と \\![ref]\n\n[ref]: https://e.example/a.png"
    )


def test_image_over_lines_is_escaped() -> None:
    assert neutralize_markdown("![図\n](https://e.example/a.png)") == (
        "\\![図\n](https://e.example/a.png)"
    )


@pytest.mark.parametrize(
    "source",
    [
        "![図](attachments/a.png)",
        "![図](a%20b.png)",
        "![図](./a.png)",
        "![](添付/画像.png)",
        "![[ノート]]",
        "![[画像.png|200]]",
        "![[ノート#見出し]]",
    ],
)
def test_vault_local_embed_is_kept(source) -> None:
    assert neutralize_markdown(source) == source


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # `<>` の宛先は単純な形ではないので埋め込みにしない。`<` は escape する
        ("![図](<attachments/a.png>)", "\\![図](&lt;attachments/a.png>)"),
        ("![図](<https://e.example/a b.png>)", "\\![図](&lt;https://e.example/a b.png>)"),
        # 二重の括弧(PR #378 のレビュー)。2 回かけても同じ形のまま
        ("![図](<a((1)).png>)", "\\![図](&lt;a((1)).png>)"),
        ("![図](a((1)).png)", "\\![図](a((1)).png)"),
    ],
)
def test_angle_form_image_is_not_embedded_and_stable(source, expected) -> None:
    out = neutralize_markdown(source)
    assert out == expected
    assert neutralize_markdown(out) == out


@pytest.mark.parametrize(
    "source", ["![[https://e.example/a.png]]", "![[//e.example/a.png]]", "![[C:\\a.png]]"]
)
def test_wiki_embed_with_url_is_escaped(source) -> None:
    assert neutralize_markdown(source) == "\\" + source


def test_bang_before_image_does_not_make_new_embed() -> None:
    out = neutralize_markdown("!![a](https://e.example/x.png) ![[a]]![b](https://e.example/y.png)")
    assert out == "!\\![a](https://e.example/x.png) \\![[a]]\\![b](https://e.example/y.png)"
    assert neutralize_markdown(out) == out


def test_html_in_image_alt_and_title_is_escaped() -> None:
    out = neutralize_markdown('![<b>x</b>](https://e.example/a.png "<i>t</i>")')
    assert out == '\\![&lt;b>x&lt;/b>](https://e.example/a.png "&lt;i>t&lt;/i>")'
    assert neutralize_markdown("![<b>x</b>](a.png)") == "\\![&lt;b>x&lt;/b>](a.png)"


# --- 生の HTML ---


@pytest.mark.parametrize(
    "tag",
    [
        '<img src="https://e.example/a.png">',
        '<iframe src="https://e.example/"></iframe>',
        '<video src="https://e.example/v.mp4" autoplay></video>',
        '<audio src="https://e.example/a.mp3"></audio>',
        '<object data="https://e.example/o"></object>',
        '<embed src="https://e.example/e">',
        '<link rel="stylesheet" href="https://e.example/s.css">',
        "<style>body{background:url(https://e.example/b.png)}</style>",
        '<svg><image href="https://e.example/a.png"/></svg>',
        '<IMG SRC="https://e.example/a.png">',
        '<picture><source srcset="https://e.example/a.webp"></picture>',
        "<!-- comment -->",
        "<!DOCTYPE html>",
        "<?xml version='1.0'?>",
    ],
)
def test_html_tags_are_escaped(tag) -> None:
    out = neutralize_markdown(f"本文 {tag} 続き\n\n{tag}")
    assert "<" not in out
    assert out == f"本文 {tag} 続き\n\n{tag}".replace("<", "&lt;")


def test_backslash_escaped_tag_becomes_entity() -> None:
    # `\<` も表示は同じ `<`。バックスラッシュの解釈に頼らない
    assert neutralize_markdown("\\<img src=x>") == "&lt;img src=x>"


def test_html_in_blockquote_list_and_link_text_is_escaped() -> None:
    source = (
        "> [!quote]- 原文\n> <img src=https://e.example/a.png>\n"
        "- <iframe src=https://e.example/>\n[<b>x</b>](https://e.example/)"
    )
    out = neutralize_markdown(source)
    assert "<" not in out
    assert "[&lt;b>x&lt;/b>](https://e.example/)" in out


@pytest.mark.parametrize(
    "source",
    [
        "a < b と 1<2、<3",
        "<https://e.example/path?q=1>",
        "<mail@e.example>",
        "[リンク](https://e.example/a.png)",
        '[リンク](https://e.example/ "題")',
        "裸の URL https://e.example/a.png も そのまま",
        "**太字** と _斜体_ と `コード`",
        "> [!note] callout\n> 本文",
        "[[wikilink]] と [[ノート|別名]]",
        "- 一覧\n- [ ] タスク\n\n| a | b |\n|---|---|\n| 1 | 2 |",
        "\\[角括弧\\] と \\\\ と &amp; と &lt;b&gt;",
        "",
    ],
)
def test_text_without_embeds_or_html_is_unchanged(source) -> None:
    assert neutralize_markdown(source) == source


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # 宛先は書き換えない。`<…>` の形はまれなので、`<` を escape して文字として見せる
        ("[a](<x.md>)", "[a](&lt;x.md>)"),
        ("[a](<x\\_y.md>)", "[a](&lt;x\\_y.md>)"),  # バックスラッシュも変えない
        ("[a]( <note.md>)", "[a]( &lt;note.md>)"),  # `(` の後ろの空白
        ("[a](<x(1).md>)", "[a](&lt;x(1).md>)"),
        # タグの形でない `<` と自動リンクの形は、宛先でもそのまま
        ("[a](<1.md>)", "[a](<1.md>)"),
        ("[a](<https://e.example/a>)", "[a](<https://e.example/a>)"),
    ],
)
def test_angle_link_destination_is_not_rewritten(source, expected) -> None:
    out = neutralize_markdown(source)
    assert out == expected
    assert "%" not in out
    assert neutralize_markdown(out) == out


# --- コード(描画されない場所は触らない) ---


def test_fenced_code_is_kept() -> None:
    source = (
        "前 <img src=x>\n\n```html\n<img src=\"https://e.example/a.png\">\n"
        "![x](https://e.example/a.png)\n```\n\n~~~\n<iframe>\n~~~\n後 <img src=y>"
    )
    out = neutralize_markdown(source)
    # 言語名は GH#384 で目印の語に変わる。中身は GH#377 の直しでは触らない
    assert (
        '```untrusted\n<img src="https://e.example/a.png">\n![x](https://e.example/a.png)\n```'
        in out
    )
    assert "~~~\n<iframe>\n~~~" in out
    assert out.startswith("前 &lt;img src=x>")
    assert out.endswith("後 &lt;img src=y>")


@pytest.mark.parametrize(
    "source",
    [
        "```\n<img src=x>",  # 閉じていない
        "   ```\n<img src=x>\n```\n<img src=y>\n```",  # 字下げのフェンス
        "1. a\n   ```\n<img src=x>\n```",  # リストの中のフェンス
        "> ```\n<img src=x>\n> ```",  # 引用の中のフェンス
        "````\n```\n<img src=x>\n````",  # 中にフェンスの形の行
        "```\n<img src=x>\n````",  # 閉じの長さが違う
        "```\n<img src=x>\n~~~",
        "$$\n```\n$$\n<img src=x>\n```",  # 数式のブロック
        "%%\n```\n%%\n<img src=x>\n```",  # Obsidian のコメント
        "```a```\n<img src=x>\n```",  # 情報文字列にバッククォート(フェンスではない)
        "```\r<img src=x>\r```\r<img src=y>\r```",  # \r だけの改行
    ],
)
def test_ambiguous_fences_are_not_trusted(source) -> None:
    out = neutralize_markdown(source)
    assert "<img" not in out


def test_inline_code_is_kept() -> None:
    source = "タグ `<img src=x>` と ``a ` <iframe> `` は <b>本文</b>"
    out = neutralize_markdown(source)
    assert out == "タグ `<img src=x>` と ``a ` <iframe> `` は &lt;b>本文&lt;/b>"


def test_inline_code_on_several_lines_of_a_paragraph() -> None:
    source = "1 行目 `<a>`\n2 行目 `<b>`\n\n次の段落 `<c>`"
    assert neutralize_markdown(source) == source


@pytest.mark.parametrize(
    "source",
    [
        "\\`<img src=x>`",  # escape したバッククォートはコードを開かない
        "| `a | <img src=x> | b` |",  # 表のセルの区切り
        "[a](x`y) <img src=x> `",  # リンクの宛先のバッククォート
        "[a](\nx`y) <img src=x> `",
        "<https://e.example/`> <img src=x> `",  # 自動リンクの中のバッククォート
        "[[a`b]] <img src=x> `",
        "$`$ <img src=x> $`$",
    ],
)
def test_ambiguous_inline_code_is_not_trusted(source) -> None:
    out = neutralize_markdown(source)
    assert "<img" not in out


@pytest.mark.parametrize(
    "source",
    [
        '[^a`b] <img src="https://e.example/p.png"> `\n\n[^a`b]: 注',
        "本文[^`x] <iframe src=https://e.example/> `",
    ],
)
def test_footnote_label_does_not_protect_inline_code(source) -> None:
    # 脚注の参照のラベルはインラインのコードより先に読まれうる(コードと見なさない)
    out = neutralize_markdown(source)
    assert "<img" not in out and "<iframe" not in out


def _raw_html(out: str) -> list[str]:
    """CommonMark の見方で、コードの外に残った生の HTML。"""
    found = []
    stack = list(MarkdownIt("commonmark").parse(out))
    while stack:
        token = stack.pop()
        stack.extend(token.children or [])
        if token.type.startswith("html"):
            found.append(token.content)
    return found


@pytest.mark.parametrize(
    "source",
    [
        "`a\nb` <img src=x> `c`",  # 前の行から続くコード
        "# `a\nb` <img src=x> `c`",
        "``a` <img src=x> `",  # 長さの合わない組
        "`a\n\u3000\nb` <img src=x> `c`",  # 全角空白だけの行は空行でない(段落が続く)
    ],
)
def test_code_continuing_to_next_line_is_closed_per_line(source) -> None:
    # 行の中で閉じない並びは文字になり(規則 C。GH#384)、コードは行の中で閉じる。どこがコードかが
    # 行ごとに決まるので、残ったタグはコードの中にあり、描画されない
    out = neutralize_markdown(source)
    assert all(_unclosed_runs(line, single_only=False) == [] for line in out.split("\n"))
    assert _raw_html(out) == []
    assert neutralize_markdown(out) == out


# GH#700 の回帰 test(GH#377 の判定を、CodeMirror 5 と読み方が合わない形では信じない)


@pytest.mark.parametrize(
    "source",
    [
        # 閉じの後ろのタブ。CommonMark では閉じだが、CodeMirror 5 の markdown mode では閉じに
        # ならない
        "```\na\n```\t\n```\n<img src=x>\n```",
        # 全角空白・NBSP の後ろの並び。CodeMirror 5 は字下げとして読み飛ばし、閉じや開きにする
        "```\na\n\u3000```\n<img src=x>\n```",
        "```\na\n\u00a0```\n<img src=x>\n```",
        "\u3000```\n```\n<img src=x>\n```",
        # 中身の行の終わりの並び。言語の色付けのある CodeMirror 5 は、行の途中でも閉じる
        "```python\nfoo```\n<img src=x>\n```",
        "~~~python\nfoo ~~~  \n<img src=x>\n~~~",
        # タスクと脚注の定義に続くフェンスも、組にならないフェンスの形の行として数える
        "- [ ] ```js\nx\n```\n<img src=x>\n```",
        "[^1]: ```js\nx\n```\n<img src=x>\n```",
        # 区切りの後ろに隠した閉じ。区切りを改行とみなす読み方では、次の行がフェンスの外に出る
        "```python\nx\u2028```\n<img src=x>\n```",
    ],
)
def test_gh700_fences_read_differently_by_editor_are_not_trusted(source) -> None:
    out = neutralize_markdown(source)
    assert "&lt;img src=x>" in out
    assert neutralize_markdown(out) == out


@pytest.mark.parametrize("separator", ["\u2028", "\u2029"])
def test_gh700_fence_in_note_with_line_separator_is_not_trusted(separator) -> None:
    # 区切りの文字を改行とみなす読み方では、行が合わない。フェンスとは別の段落にあっても、
    # ノートのフェンスを組とみなさない
    out = neutralize_markdown(f"a{separator}b\n\n```\n<img src=x>\n```")
    assert "&lt;img src=x>" in out
    assert neutralize_markdown(out) == out


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # 引用の中の CodeMirror 5 は、2 つ以上の並びでコードを開かず、中身を地の文として読む
        ("> ``<img src=x>``", "> ``&lt;img src=x>``"),
        ("> a\n``<img src=x>``", "> a\n``&lt;img src=x>``"),  # 空行まで引用の段落が続く
        ("> `<img src=x>`", "> `<img src=x>`"),  # 1 つの並びのコードは守る
        ("> a\n\n``<img src=x>``", "> a\n\n``<img src=x>``"),  # 空行の後ろは引用の外
    ],
)
def test_gh700_html_in_quoted_multi_backtick_code_is_escaped(source, expected) -> None:
    assert neutralize_markdown(source) == expected


# --- プラグインに実行されうるコード(GH#384) ---


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("```dataviewjs\ndv.x()\n```", "```untrusted\ndv.x()\n```"),
        ("```dataview\nLIST\n```", "```untrusted\nLIST\n```"),
        # 組にならないフェンスは、バッククォートの並びがチルダになる
        ("   ```DataviewJS\nx\n```", "   ~~~untrusted\nx\n~~~"),  # 大小文字と字下げ
        ("> ```{dataviewjs}\n> x\n> ```", "> ~~~untrusted\n> x\n> ~~~"),  # 引用・callout と {}
        (  # リストの中の深い字下げ
            "- a\n\n      ```dataview\n      LIST\n      ```",
            "- a\n\n      ~~~untrusted\n      LIST\n      ~~~",
        ),
        ("```&#100;ataviewjs\nx\n```", "```untrusted\nx\n```"),  # 実体参照
        # Obsidian の core が描画やクエリに使う言語名
        ("~~~mermaid\ngraph TD\n~~~", "~~~untrusted\ngraph TD\n~~~"),
        ("```base\nviews: []\n```", "```untrusted\nviews: []\n```"),
        ("```query\ntag:#a\n```", "```untrusted\ntag:#a\n```"),
        # 中の HTML は GH#377 のとおり残る
        ("```html\n<img src=x>\n```", "```untrusted\n<img src=x>\n```"),
        ("[^1]: ```dataviewjs", "[^1]: ~~~untrusted"),  # 脚注の定義
        ("- [ ] ```dataviewjs", "- [ ] ~~~untrusted"),  # タスク
        # 一覧にある言語名は小文字の 1 語にし、属性を捨てる
        ("``` Python\nx\n```", "```python\nx\n```"),
        ("```python title=a.py\nx\n```", "```python\nx\n```"),
        # CommonMark では U+2028 は改行でないので、欄の残りとして捨てる
        ("```\u2028dataviewjs\nx\n```", "~~~untrusted\nx\n~~~"),
        # U+2028 を行の区切りとみなす見方への備え。文字は残し、並びの直後に目印の語を足す
        # 閉じない並びは規則 C で文字になる
        ("text\u2028```dataviewjs", "text\u2028\\`\\`\\`untrusted dataviewjs"),
        ("```dataviewjs\r\nx\r\n```", "```untrusted\nx\n```"),
    ],
)
def test_untrusted_code_language_is_replaced(source, expected) -> None:
    out = neutralize_markdown(source)
    assert out == expected
    assert neutralize_markdown(out) == out


@pytest.mark.parametrize(
    "language",
    [
        # Electron で動く言語と、DataviewJS の言語名にされやすい名前
        "js", "JavaScript", "jsx", "mjs", "cjs", "ts", "typescript", "tsx",
        # 描画や適用がされうるもの
        "html", "htm", "xml", "svg", "xhtml", "css", "scss", "less",
        # 中身を Markdown や表として描画しうるもの
        "md", "markdown", "mdx", "csv", "tsv",
        # Obsidian の core とプラグインが使うもの、知らない名前
        "mermaid", "query", "base", "math", "latex", "tex", "dataview", "dataviewjs",
        "some-plugin",
    ],
)
def test_language_outside_allow_list_becomes_marker(language) -> None:
    assert neutralize_markdown(f"```{language}\nx\n```") == "```untrusted\nx\n```"


@pytest.mark.parametrize(
    "source",
    [
        "```python\nx = 1\n```",
        "```\ncode\n```",
        "```\n$ npm install\n```",
        "```pip install x``` で入る",  # 行頭のインラインのコード(フェンスではない)
        "a ```dataviewjs x ```",  # 行頭でない並び
        "`$HOME` と `a = b`",
        # 解釈の揺れの無い組のフェンスの中は、中身の最初の行だけを見る
        "```haskell\nf x\n  = x + 1\n```",
        "```python\n+= 2\n```",  # 最初の行でも、空白の後が接頭辞でなければそのまま
    ],
)
def test_code_without_plugin_triggers_is_unchanged(source) -> None:
    assert neutralize_markdown(source) == source


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("`= this.file.name`", "`\\= this.file.name`"),
        ("` $= dv.x()`", "` \\$= dv.x()`"),
        ("`` = a ``", "`` \\= a ``"),
        ("| `=SUM(A1:A3)` | b |", "| `\\=SUM(A1:A3)` | b |"),
        ("`a`= b", "`a`\\= b"),  # 閉じの後ろ。地の文の `\=` は `=` と表示は同じ
        ("`==`", "`\\==`"),
    ],
)
def test_inline_code_query_prefix_is_escaped(source, expected) -> None:
    out = neutralize_markdown(source)
    assert out == expected
    assert neutralize_markdown(out) == out


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # 組のフェンスの中は、空行に続く最初の行だけ
        ("```text\n\n= this.file.name\n= b\n```", "```text\n\n\\= this.file.name\n= b\n```"),
        ("    $= dv.x()", "    \\$= dv.x()"),  # 字下げのコードブロック
        # 前の行から続くコード。閉じない並びは規則 C で文字になる
        ("a `\n= this.file.name`", "a \\`\n\\= this.file.name\\`"),
        # 数式のブロックがあるので組を信じず、どの行も直す
        ("$$\nx\n$$\n```python\n= a\n= b\n```", "$$\nx\n$$\n~~~python\n\\= a\n\\= b\n~~~"),
    ],
)
def test_code_block_query_prefix_is_escaped(source, expected) -> None:
    out = neutralize_markdown(source)
    assert out == expected
    assert neutralize_markdown(out) == out


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Title\n===", "Title\n\\==="),  # setext の見出しは段落になる
        ("==重要== です", "\\==重要== です"),  # 行頭のハイライトは記号のまま見える
    ],
)
def test_line_start_equals_is_escaped_as_accepted_cost(source, expected) -> None:
    # コードの始まりになりうる位置かどうかを、描画側の解釈に頼って決めない代償
    assert neutralize_markdown(source) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("[a]: =this.file.name", "[a] `\\=this.file.name`"),
        ("<=x@a.example>", "`\\=x@a.example`"),
        # 行頭でない並びは、リンクの直しの前に規則 C で文字になる
        ("[](https://bad.example/)```dataviewjs\ncode\n```", "\\`\\`\\`dataviewjs\ncode\n~~~"),
    ],
)
def test_link_neutralizing_does_not_leave_plugin_code(source, expected) -> None:
    # リンクの直しは、接頭辞で始まるコードや新しいフェンスの行を作りうるので、直しをかけ直す
    out = neutralize_untrusted_links(source, set())
    assert out == expected
    assert neutralize_markdown(out) == out  # 公開の直前の直しで本文が変わらない
    assert neutralize_untrusted_links(out, set()) == out


def test_neutralize_note_disarms_plugin_code_in_body_only() -> None:
    head = '---\ncode: "```dataviewjs"\nquery: "`= this.file.name`"\n---\n'
    body = "\n```dataviewjs\ndv.x()\n```\n`= this.file.name`\n"
    assert neutralize_note(head + body) == (
        head + "\n```untrusted\ndv.x()\n```\n`\\= this.file.name`\n"
    )


@pytest.mark.parametrize(
    "source",
    [
        # 閉じの後ろのタブ。CommonMark では閉じだが、CodeMirror 5 の markdown mode では
        # 閉じにならない
        "```python\na\n```\t\n```\n`= this.file.name`\n```",
        # 全角空白・NBSP の後ろの並び。CodeMirror 5 は字下げとして読み飛ばし、閉じや開きにする
        "```\na\n\u3000```\n`= this.file.name`\n```",
        "```\na\n\u00a0```\n`= this.file.name`\n```",
        "\u3000```\n```\n`= this.file.name`\n```",
        # 区切りの後ろに隠した閉じ。区切りを改行とみなす見方では、次の行がフェンスの外に出る
        "```python\nx\u2028```\n`= this.file.name`\n```",
    ],
)
def test_fences_read_differently_by_editor_are_not_trusted(source) -> None:
    # 組とみなさないので、組の中身の 2 行目以降も直す
    out = neutralize_markdown(source)
    assert "`\\= this.file.name`" in out
    assert neutralize_markdown(out) == out


def test_html_in_fence_read_differently_by_editor_is_escaped() -> None:
    # GH#377 の直しも同じ判定を使うので、コードとみなして HTML を残すことはしない
    out = neutralize_markdown("```\na\n\u3000```\n<img src=https://e.example/x.png>\n```")
    assert "&lt;img src=https://e.example/x.png>" in out


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # 閉じていない並びから続くインラインのコードは、CodeMirror 5 では見出しの `#` の
        # 後ろから始まる
        ("a `\n# = this.file.name`", "a \\`\n# \\= this.file.name\\`"),
        ("a `\n\n## $= dv.x()`", "a \\`\n\n## \\$= dv.x()\\`"),
        ("> ### = a", "> ### \\= a"),  # 地の文の `\=` は `=` と表示は同じ
    ],
)
def test_query_prefix_after_heading_mark_is_escaped(source, expected) -> None:
    out = neutralize_markdown(source)
    assert out == expected
    assert neutralize_markdown(out) == out


def test_untrusted_code_mode_fixes_inside_code() -> None:
    # 前に置く文でどこがコードかが変わりうるとき(Items・Daily の GENERATED)は、組のフェンスも
    # インラインのコードも信じずに直す
    source = "```python\n= a\n= b\n```\n\n`<img src=x>` `= c`"
    out = neutralize_markdown(source, trust_code=False)
    # 組を信じないので、フェンスはチルダになる
    assert out == "~~~python\n\\= a\n\\= b\n~~~\n\n`&lt;img src=x>` `\\= c`"
    assert neutralize_markdown(out, trust_code=False) == out
    # 既定では組の中身の 2 行目以降と、インラインのコードの中の HTML を残す
    assert neutralize_markdown(source) == "```python\n\\= a\n= b\n```\n\n`<img src=x>` `\\= c`"


@pytest.mark.parametrize(
    "source",
    [
        "本文\n" + "\u2028 " * 32000,
        "\u2028 [^" * 48000,
        "\u2029>" * 32000,
    ],
)
def test_many_line_separators_do_not_slow_down(source) -> None:
    # 区切りの直後から記号を読む範囲を、次の区切りまでに限る。行の終わりまで読むと、1 つ目の
    # 入力で数十秒かかっていた。runner の混み具合で揺れないよう、上限は大きく取る
    start = time.perf_counter()
    neutralize_note(source)
    assert time.perf_counter() - start < 5


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("a `b", "a \\`b"),
        ("``a` b", "\\`\\`a\\` b"),  # 開きを文字にした後ろの並びも、閉じなければ文字にする
        ("\\`x", "\\`x"),  # escape 済み
        ("`x` y", "`x` y"),  # 行の中で閉じるコードは変えない
        ("# ```dataviewjs の使い方", "# \\`\\`\\`dataviewjs の使い方"),
        # 引用の中の CodeMirror 5 は 1 つの並びでしかコードを開かないので、その数え方で閉じない
        # ときは、行のバッククォートをすべて文字にする
        ("> ``a`b``", "> \\`\\`a\\`b\\`\\`"),
        ("```pip install x``` で入る", "```pip install x``` で入る"),  # 行頭のコードは閉じている
        ("- ```js", "- ~~~untrusted"),  # フェンスとして読まれうる行はチルダにする
    ],
)
def test_unclosed_backtick_run_becomes_literal(source, expected) -> None:
    out = neutralize_markdown(source)
    assert out == expected
    assert neutralize_markdown(out) == out


@pytest.mark.parametrize(
    "source",
    [
        # 組にならないフェンスの形の行から、CodeMirror 5 がインラインのコードを開いて次の行へ
        # 続けると、行頭の記法(リンクの定義など)の後ろからコードの中身を再開する。チルダの並びは
        # インラインのコードを開かないので、続くコードが無くなる
        'text\n    ```\n[x]: u "t"$= dv.x()\n```',
        "text\n    ```\n[x]: u\nQabcQ= a\n```",
        "a\n- ```js\n= x\n```",
    ],
)
def test_fence_like_line_outside_pairs_becomes_tilde_fence(source) -> None:
    out = neutralize_markdown(source)
    assert "`" not in out
    assert "~~~" in out
    assert neutralize_markdown(out) == out


@pytest.mark.parametrize(
    "source",
    [
        # 言語の色付けのある CodeMirror 5 は、中身の行の終わりの並びでもフェンスを閉じる
        "```python\nfoo```\n<img src=x>\n`= a`\n```",
        "~~~python\nfoo ~~~  \n<img src=x>\n`= a`\n~~~",
        # 欄に `%%` があると、直す前の文は組を信じない。欄を捨てた後も信じない
        "```python %%\n<img src=x>\n`= a`\n```",
        # タスクと脚注の定義の中のフェンスも、組にならないフェンスの形の行として数える
        "- [ ] ```js\nx\n```\n<img src=x>\n`= a`\n```",
        "[^1]: ```js\nx\n```\n<img src=x>\n`= a`\n```",
    ],
)
def test_fences_that_may_close_early_are_not_trusted(source) -> None:
    out = neutralize_markdown(source)
    assert "&lt;img src=x>" in out
    assert "`\\= a`" in out
    assert neutralize_markdown(out) == out


@pytest.mark.parametrize(
    "source",
    [
        # 規則 C が閉じない並びを文字にすると、直した後の行では残りの並びが組になる。直す前に
        # 並びが閉じない行のコードは、GH#377 でも信じない(GH#384 の直しは守る範囲を狭めるだけ)
        "[x][a`b] <img src=x> `c`",
        "$`$ <img src=x> $`$ `",
        "a `b\n<img src=x> `c`",
    ],
)
def test_code_closed_by_rule_c_is_not_trusted(source) -> None:
    out = neutralize_markdown(source)
    assert "&lt;img src=x>" in out
    assert neutralize_markdown(out) == out


def test_link_in_line_closed_by_rule_c_is_removed() -> None:
    # 直す前に並びが閉じない行は、リンクの直しでもコードを信じない。宛先の中のバッククォートが
    # 後ろの並びと組になって、許していないリンクをコードとみなすことがないように
    out = neutralize_untrusted_links("[a](x`y) [b](https://bad.example/) ` `", set())
    assert out == "a b \\` \\`"
    assert "https://bad.example/" not in out


def test_html_in_multi_backtick_code_in_quote_is_escaped() -> None:
    # 引用の中の CodeMirror 5 は、2 つ以上の並びでコードを開かず、中身を地の文として読む
    assert neutralize_markdown("> ``<img src=x>``") == "> ``&lt;img src=x>``"
    assert neutralize_markdown("> `<img src=x>`") == "> `<img src=x>`"  # 1 つの並びは守る


def test_link_neutralizing_matches_publish_time_neutralizing() -> None:
    # リンクを外すと新しいフェンスの行ができ、ほかの組を信じる判定が変わる。台帳の本文は、
    # 公開の直前の直し(neutralize_note)で変わらない
    head = "---\ntitle: a\n---\n"
    source = "\n```\n<img src=x>\n```\n[](https://bad.example/)```\n"
    body = neutralize_untrusted_links(source, set())
    assert neutralize_note(head + body) == head + body


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # 包んだコードは、隣のバッククォートや `\` と並べない
        ("`x`https://bad.example/y`z`", "`x` `https://bad.example/y` `z`"),
        # escape したバッククォートの隣の URL も包む
        ("\\`https://bad.example/x\\`", "\\` `https://bad.example/x\\` \\`"),
        # 直す前に並びが閉じない行はコードを信じず、バッククォートを文字にしてから URL を包む
        ("`a` `https://bad.example/c` x`", "\\`a\\` \\` `https://bad.example/c\\` ` x\\`"),
    ],
)
def test_untrusted_url_stays_in_its_own_code(source, expected) -> None:
    result = neutralize_untrusted_links(source, set())
    assert result == expected
    assert neutralize_untrusted_links(result, set()) == result


@pytest.mark.parametrize(
    "source",
    [
        "".join("`" * (k % 50 + 1) + "a" for k in range(20000)),  # 長さの違う並び
        "` " * 50000,
        "> ``a`" * 20000,
        "[x]: u " * 30000,
        "[](https://bad.example/)" * 5000 + "[x]: https://bad.example/",
    ],
)
def test_many_backtick_runs_and_links_do_not_slow_down(source) -> None:
    # 閉じを長さごとの位置の列で探し、候補を並べ替えずに合わせる。runner の混み具合で揺れない
    # よう、上限は大きく取る
    start = time.perf_counter()
    neutralize_note(neutralize_untrusted_links(source, set()))
    assert time.perf_counter() - start < 5


# --- 冪等・改行 ---


IDEMPOTENT_SAMPLES = [
    "![図](https://e.example/a.png) <img src=x> `<b>` ![r][ref] ![[https://e.example/x]]",
    "```\n<img>\n```\n<img>\n![a](<https://e.example/a b>)",
    "\\<img> [a](<b c>) ![a](a.png) [![a](https://e.example/i.png)](https://e.example/)",
    "`a\nb` <img src=x> `c`",
    "```dataviewjs\n= x\n```\n`$= y` ~~~mermaid\n~~~Mermaid title=a\n<b>\n~~~",
    "text\u2028```dataviewjs\u2029`= a` > ```{dataviewjs} $$\n= b",
    "- [ ] ```Python title=a.py\n\n  = c\n- [ ] ```\n[^1]: ```dataviewjs",
    "[](https://bad.example/)```dataviewjs\n%%\n```\n    $= d",
    "```\na\n\u3000```\n`= b`\n```\t\na `\n# = c`",
]


@pytest.mark.parametrize("source", IDEMPOTENT_SAMPLES)
def test_applying_twice_changes_nothing(source) -> None:
    once = neutralize_markdown(source)
    assert neutralize_markdown(once) == once


def test_crlf_is_normalized_and_kept_as_lines() -> None:
    assert neutralize_markdown("a\r\nb <i>\r\n") == "a\nb &lt;i>\n"


def test_neutralize_note_keeps_frontmatter_and_fixes_body() -> None:
    note = '---\ntitle: "<b>題</b>"\nurl: https://e.example/\n---\n\n![図](https://e.example/a.png)\n'
    assert neutralize_note(note) == (
        '---\ntitle: "<b>題</b>"\nurl: https://e.example/\n---\n\n'
        "\\![図](https://e.example/a.png)\n"
    )
    assert neutralize_note(neutralize_note(note)) == neutralize_note(note)
    # frontmatter の無いノートは全体を直す
    assert neutralize_note("<img src=x>") == "&lt;img src=x>"
