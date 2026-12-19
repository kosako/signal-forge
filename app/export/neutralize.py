"""vault に書く untrusted な Markdown から、ノートを開いた時点の外部への読み込みを除く(GH#377)。

LLM の出力と記事の抽出本文は untrusted のデータで、画像の埋め込みや生の HTML を含みうる。
Obsidian はノートを開くだけで、それらの参照先(外部のホスト)を読みに行く。そこで vault に
書く前に、次のように直す(設計 04 §7・06 §4):

- 画像の埋め込みは、`!` を `\\!` にしてふつうのリンクとして見せる(参照形式 `![alt][ref]` も
  同じ)。宛先は 1 文字も書き換えない。開いただけでは読みに行かず、押せば開ける
- 埋め込みのまま残すのは、vault の中を指すと形から決まるものだけ。1 行の中の `![alt](宛先)` で、
  宛先が `<>` もスキームも無い相対パス(先頭が `/`・`\\` でなく、空白・`\\`・`:`・`&`・括弧・角括弧・
  バッククォートを含まない)、代替テキストに角括弧・バッククォート・`\\`・`<` が無く、タイトルが
  無いもの。`![[ノート]]` は、中身が URL の形(`:`・`//`・`\\` を含む)のときと、直後に `(`・`[`・
  `!` が続いてふつうの画像と読まれうるとき以外は残す
- 生の HTML のタグ・コメント・宣言・処理命令の始まりの `<` を `&lt;` にする。表示は同じ文字の
  まま、描画されない。`<https://…>` とメールアドレスの自動リンクは残す
- リンク `[text](url)`、裸の URL、自動リンクは変えない(押すまで読みに行かない)。宛先を `<…>` で
  囲んだリンクのようにまれな形は、`<` を escape するので文字として見えることがある
- コード(フェンスとインラインのコード)の中は HTML として描画されないので触らない。ただし
  コードかどうかの解釈が揺れうる形(字下げや入れ子のフェンス、閉じていないフェンス、表・数式・
  脚注・リンクの宛先と同じ段落のインラインのコードなど)は守らずに直す。そのときコードの中の表示が
  `&lt;` などになるだけで、読み込みは起きない

埋め込みも HTML も含まない入力は、改行の形(`\\r\\n` は `\\n` に揃える)を除いてそのまま返す。
同じ入力に 2 回かけても結果は変わらない。
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

_ASCII_PUNCT = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")

# `<` の後ろがこれなら、HTML のタグ・閉じタグ・コメント・宣言・処理命令の始まり
_TAG_START = re.compile(r"<[A-Za-z/!?]")
# 自動リンク(URL とメールアドレス。CommonMark の形)。リンクになるだけで読み込みは起きない
_AUTOLINK = re.compile(
    r"<(?:[A-Za-z][A-Za-z0-9+.\-]{1,31}:[^<>\x00-\x20]*"
    r"|[A-Za-z0-9.!#$%&'*+/=?^_`{|}~\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)*)>"
)
# 埋め込みのまま残す、vault の中の添付の画像の形(単純で解釈の揺れの無いものだけ)。宛先は
# スキームの `:`・先頭の `/`(`//` を含む)・`\`・実体参照の `&`・空白・括弧を含まない相対パス
_LOCAL_IMAGE = re.compile(r"!\[[^\[\]`\\<\n]*\]\([\w.~%+\-][\w.~/%+\-]*\)")
# `![[…]]` の直後が `(` / `[` なら、CommonMark では角括弧入りの代替テキストの画像になる。
# 直後の `![` と並ぶ形も、念のため残さない
_WIKI_EMBED = re.compile(r"!\[\[([^\[\]\n]*)\]\](?![(\[!])")
_URL_LIKE = re.compile(r":|//|\\")

# 行頭に並ぶコンテナの記号。字下げ、引用と callout の `>`、リストの記号(後ろに空白の無い形も
# 含む)、タスクのチェックボックス(`[ ]`・`[x]` など)、脚注の定義(`[^x]:`)と、それらの入れ子。
# 字下げには全角空白などの Unicode の空白も含める(CodeMirror 5 の markdown mode は JS の \s を
# 字下げとして読み飛ばすので、Python の \s に U+FEFF と U+180E を足す)
_CONTAINER = re.compile(r"(?:[\s\ufeff\u180e>*+\-.)\d]|\[\^[^\]\n]*\]:|\[[^\]\n]?\])*")
# フェンスの行の形(行頭のコンテナの記号の後ろに ``` / ~~~)。これに当たる行が解釈の揺れの無い
# 組になっていないときは、フェンスの中を守らない
_FENCE_LIKE = re.compile(_CONTAINER.pattern + r"(?:`{3,}|~{3,})")
# CommonMark は改行とみなさないが、JS の正規表現の m フラグは行頭とみなす文字
_EXTRA_LINE_BREAKS = "\u2028\u2029"
_FENCE_OPEN = re.compile(r"(`{3,}|~{3,})(.*)")
_BACKTICK_RUN = re.compile(r"`+")
# 同じまとまり(_neutralize_block)にあると、インラインのコードの区切りの解釈がコードの外の
# 規則に左右されうる形
# (リンク・参照の定義の宛先、wikilink、脚注の参照 `[^…]`・インラインの脚注 `^[…]`、表の区切り、
# 数式、Obsidian のコメント。脚注のラベルはインラインのコードより先に読まれうる)
_SPAN_AMBIGUOUS = re.compile(r"\]\(|\]:|\[\[|\[\^|\^\[|\||\$|%%")


# ノートの先頭の frontmatter(render_frontmatter の出力。値の中の改行の後ろは字下げされるので、
# 最初の `\n---\n` が終わり)
_FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)


def neutralize_note(content: str) -> str:
    """ノート全体のうち、先頭の frontmatter を除いた本文を neutralize_markdown で直す。

    frontmatter は YAML シリアライザの出力で、値は描画されないので触らない。frontmatter が
    無ければ全体を直す。neutralize_markdown は 2 回かけても変わらないので、組み立てのときに
    直した本文にもう一度かけてよい。
    """
    m = _FRONT_MATTER.match(content)
    head = m[0] if m else ""
    return head + neutralize_markdown(content[len(head) :])


def neutralize_markdown(text: str) -> str:
    """untrusted な Markdown の画像の埋め込みと生の HTML を、読み込みの起きない形に直す。"""
    if "\r" in text:  # CommonMark は \r も改行とみなす。行の区切りを揃えてから見る
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    # Obsidian の数式・コメントのブロックの中ではフェンスの解釈が変わりうるので守らない。
    # U+2028・U+2029 を行の区切りとみなす読み方では行が合わないので、それを含む文も守らない
    unstable = "$$" in text or "%%" in text or any(ch in text for ch in _EXTRA_LINE_BREAKS)
    in_fence = [False] * len(lines) if unstable else _fenced_lines(lines)
    out: list[str] = []
    block: list[str] = []  # 空行・フェンスで区切った行のまとまり(段落はこの中に収まる)
    for index, line in enumerate(lines):
        if in_fence[index] or line.strip(" \t") == "":
            # フェンスの中と空行(全角空白だけの行は段落の続きなので含めない)はそのまま
            out.extend(_neutralize_block(block))
            block = []
            out.append(line)
        else:
            block.append(line)
    out.extend(_neutralize_block(block))
    return "\n".join(out)


def _neutralize_block(block: list[str]) -> list[str]:
    """空行・フェンスの間の行を直す。

    インラインのコードを守るのは、まとまりのどの行も、バッククォートの組が行の中で閉じ、
    区切りの解釈を揺らす形を含まないときだけ。コードの区切りは段落の前後の行の内容にも
    左右されうる(前の行から続くコード・表のセル・リンクの宛先など)ため、1 行でも外れれば
    まとまり全体でコードを守らない。引用のあるまとまりで 2 つ以上のバッククォートの並びがある
    ときも守らない(_quoted_long_run)。
    """
    spans = [_code_spans(line) for line in block]
    clean = not _quoted_long_run(block) and all(
        line_spans is not None
        and _SPAN_AMBIGUOUS.search(line) is None
        and _AUTOLINK.search(line) is None
        for line, line_spans in zip(block, spans, strict=True)
    )
    return [
        _neutralize_line(line, (line_spans or []) if clean else [])
        for line, line_spans in zip(block, spans, strict=True)
    ]


def _quoted_long_run(block: list[str]) -> bool:
    """引用の記号のある行を含むまとまりに、2 つ以上のバッククォートの並びがあるか。

    CodeMirror 5 の markdown mode は、引用の段落(空行まで続く)の中では、1 つの並びでしか
    インラインのコードを開かない。CommonMark が 2 つ以上の並びで開くコードの中身を、地の文として
    読むので、その中の HTML を残すと描画されうる。
    """
    if not any(">" in line[: _CONTAINER.match(line).end()] for line in block):
        return False
    return any(len(m[0]) >= 2 for line in block for m in _BACKTICK_RUN.finditer(line))


def _fenced_lines(lines: list[str]) -> list[bool]:
    """コードのフェンスの中(区切りの行を含む)の行に True を立てる。

    守るのは、行頭(字下げなし)の ``` / ~~~ で開き、同じ文字・同じ長さだけの行(後ろに半角の
    空白だけを許す)で閉じる組が、ほかのフェンスの形の行を挟まずに並ぶときだけ。字下げ・引用・
    リスト・タスク・脚注の定義の中のフェンス、閉じていないフェンス、中にフェンスの形の行を含む
    ものが 1 つでもあれば、どれも守らない(どこがコードかの解釈が描画側とずれると、コードと
    見なして残した HTML が描画されうるため)。CommonMark と CodeMirror 5 の markdown mode で
    読み方が違う形も守らない。全角空白などの Unicode の空白に続く並びはフェンスの形の行として
    数え、後ろにタブのある閉じは閉じとみなさない。中身の行が、開きと同じ文字で開きの長さ以上の
    並び(と半角の空白)で終わるときも守らない。言語の色付けのある CodeMirror 5 は、行の途中の
    並びでもフェンスを閉じるため。
    """
    none = [False] * len(lines)
    flags = list(none)
    opener: tuple[int, str] | None = None  # (行, 閉じの形)
    for index, line in enumerate(lines):
        if not _FENCE_LIKE.match(line):
            if opener is not None and line.rstrip(" ").endswith(opener[1]):
                return none
            continue
        if opener is None:
            m = _FENCE_OPEN.fullmatch(line)
            if m is None or (m[1][0] == "`" and "`" in m[2]):
                return none
            opener = (index, m[1])
            continue
        start, closer = opener
        if line.rstrip(" ") != closer:
            return none
        for k in range(start, index + 1):
            flags[k] = True
        opener = None
    return none if opener is not None else flags


def _code_spans(line: str) -> list[tuple[int, int]] | None:
    """行の中のインラインのコードの範囲。バッククォートの組が行の中で閉じなければ None。"""
    spans = []
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and i + 1 < len(line) and line[i + 1] in _ASCII_PUNCT:
            i += 2  # エスケープしたバッククォートはコードを開かない
            continue
        if ch != "`":
            i += 1
            continue
        run = _BACKTICK_RUN.match(line, i).end() - i
        close = next(
            (m.start() for m in _BACKTICK_RUN.finditer(line, i + run) if len(m[0]) == run),
            None,
        )
        if close is None:
            return None
        spans.append((i, close + run))
        i = close + run
    return spans


def _neutralize_line(line: str, protected: list[tuple[int, int]]) -> str:
    parts = []
    pos = 0
    for start, end in protected:
        parts.append(_neutralize_inline(line[pos:start]))
        parts.append(line[start:end])  # インラインのコードの中は描画されないのでそのまま
        pos = end
    parts.append(_neutralize_inline(line[pos:]))
    return "".join(parts)


def _neutralize_inline(text: str) -> str:
    out = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text) and text[i + 1] in _ASCII_PUNCT:
            if _TAG_START.match(text, i + 1):
                out.append("&lt;")  # `\<` と表示は同じ。バックスラッシュの解釈に頼らない
            else:
                out.append(text[i : i + 2])
            i += 2
            continue
        if ch == "!" and text.startswith("[", i + 1):
            replaced, i = _neutralize_image(text, i)
            out.append(replaced)
            continue
        if ch == "<":
            m = _AUTOLINK.match(text, i)
            if m is not None:
                out.append(m[0])
                i = m.end()
                continue
            if _TAG_START.match(text, i):
                out.append("&lt;")
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _neutralize_image(text: str, i: int) -> tuple[str, int]:
    """`![` で始まる位置を直し、(出力, 次に読む位置)を返す。宛先は書き換えない。"""
    if text.startswith("[[", i + 1):
        m = _WIKI_EMBED.match(text, i)
        if m is not None and _URL_LIKE.search(m[1]) is None:
            return "!", i + 1  # vault の中のノート・添付の埋め込みは残す
        return "\\!", i + 1
    m = _LOCAL_IMAGE.match(text, i)
    if m is not None:
        return m[0], m.end()  # vault の中の添付は外部を読まない
    # それ以外は `!` を escape して、ふつうのリンク(と文字)として見せる。続く `[…](…)` は
    # 呼び出し側がそのまま読み進める
    return "\\!", i + 1


# LLM の本文に足されたリンクを、材料に実在する URL だけに制限する(GH#635)。
_SOURCE_URL = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_LINK = re.compile(
    r"(?P<image>\\?!)?\[(?P<label>(?:\\.|[^\\\]\n])*)\]"
    r"\(\s*(?P<url><[^>\n]+>|(?:\\.|\([^()]*\)|[^)\s])*)"
    r"(?:\s+[^)\n]*)?\s*\)"
)
_WIKILINK = re.compile(r"!?\[\[[^\[\]\n]*\]\]")
_REFERENCE = re.compile(
    r"^(?P<prefix> {0,3}(?:(?:> ?|[-+*] |\d+[.)] ) {0,3})*)"
    r"\[(?P<label>[^\]\n]+)\]:\s*(?P<url><[^>\n]+>|\S+)(?P<suffix>.*)$"
)
_BARE_URL = re.compile(r"(?<![\w/])[A-Za-z][A-Za-z0-9+.-]*://[^\s<>\"'`]+")
_URL_END_PUNCT = ".,;:!?)}]。、」』】"
_LINK_FENCE = re.compile(r"^ {0,3}(?P<marks>`{3,}|~{3,})(?P<info>.*)$")


def source_urls(text: str) -> set[str]:
    """抽出本文に書かれた http(s) URL を集める。末尾の句読点は本文の字として扱う。"""
    return {_trim_url(match[0]) for match in _SOURCE_URL.finditer(text)}


def _trim_url(url: str) -> str:
    while url and url[-1] in _URL_END_PUNCT:
        closing = url[-1]
        opening = {')': '(', ']': '[', '}': '{'}.get(closing)
        if opening and url.count(opening) >= url.count(closing):
            break
        url = url[:-1]
    return url


def _url_key(url: str) -> tuple[str, str, str, str, str, str] | None:
    """scheme と host の大小、末尾の slash だけを無視した照合キー。"""
    try:
        parsed = urlsplit(url)
    except ValueError:  # 壊れた IPv6 host など、外部由来の URL は許さない
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    userinfo, sep, hostport = parsed.netloc.rpartition("@")
    return (
        parsed.scheme.lower(),
        userinfo + sep if sep else "",
        hostport.lower(),
        parsed.path.removesuffix("/"),
        parsed.query,
        parsed.fragment,
    )


def _allowed(url: str, keys: set[tuple[str, str, str, str, str, str]]) -> bool:
    return _url_key(url.removeprefix("<").removesuffix(">")) in keys


def neutralize_untrusted_links(text: str, allowed_urls: set[str]) -> str:
    """許した URL 以外の Markdown リンクと自動リンクをクリックできない文字にする。"""
    keys = {key for url in allowed_urls if (key := _url_key(url)) is not None}
    lines = text.split("\n")
    fenced = _link_fenced_lines(lines)
    result: list[str] = []
    for line, in_fence in zip(lines, fenced, strict=True):
        if in_fence:
            result.append(line)
            continue
        spans = _code_spans(line) or []
        parts: list[str] = []
        pos = 0
        for start, end in spans:
            parts.append(_filter_links(line[pos:start], keys))
            parts.append(line[start:end])
            pos = end
        parts.append(_filter_links(line[pos:], keys))
        result.append("".join(parts))
    return "\n".join(result)


def _link_fenced_lines(lines: list[str]) -> list[bool]:
    flags: list[bool] = []
    marker = ""
    length = 0
    for line in lines:
        if marker:
            flags.append(True)
            if re.fullmatch(r" {0,3}" + re.escape(marker) + rf"{{{length},}}[ \t]*", line):
                marker = ""
            continue
        match = _LINK_FENCE.match(line)
        if match is not None and (match["marks"][0] == "~" or "`" not in match["info"]):
            flags.append(True)
            marker = match["marks"][0]
            length = len(match["marks"])
        else:
            flags.append(False)
    return flags


def _filter_links(text: str, keys: set[tuple[str, str, str, str, str, str]]) -> str:
    reference = _REFERENCE.fullmatch(text)
    if reference is not None and not _allowed(reference["url"], keys):
        return (
            f'{reference["prefix"]}[{reference["label"]}] '
            f'{_as_code(reference["url"])}{reference["suffix"]}'
        )
    out: list[str] = []
    pos = 0
    while pos < len(text):
        wiki = _WIKILINK.match(text, pos)
        if wiki is not None:
            out.append(wiki[0])
            pos = wiki.end()
            continue
        link = _LINK.match(text, pos)
        if link is not None:
            out.append(
                link[0] if _allowed(link["url"], keys) else _filter_links(link["label"], keys)
            )
            pos = link.end()
            continue
        auto = _AUTOLINK.match(text, pos)
        if auto is not None:
            url = auto[0][1:-1]
            out.append(auto[0] if _allowed(url, keys) else _as_code(url))
            pos = auto.end()
            continue
        bare = _BARE_URL.match(text, pos)
        if bare is not None:
            url = _trim_url(bare[0])
            already_wrapped = (
                pos > 0 and text[pos - 1] == "`"
                and bare.end() < len(text) and text[bare.end()] == "`"
            )
            out.append(url if already_wrapped or _allowed(url, keys) else _as_code(url))
            pos += len(url)
            continue
        out.append(text[pos])
        pos += 1
    return "".join(out)


def _as_code(url: str) -> str:
    longest = max((len(match[0]) for match in _BACKTICK_RUN.finditer(url)), default=0)
    fence = "`" * (longest + 1)
    content = f" {url} " if url.startswith("`") or url.endswith("`") else url
    return f"{fence}{content}{fence}"
