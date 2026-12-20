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
from collections.abc import Iterable, Iterator
from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token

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
#
# 形で読む直し(_filter_lines)を先にかけ、その結果を CommonMark の parser(markdown-it-py)で
# 読んで確かめる(GH#701)。許していない URL がクリックできるまま残ったまとまりは、`[` と `<` を
# 文字参照にし、URL の `://` を崩す(_disarm)。形で読む直しがコードやリンクの範囲を読み違えても、
# 確かめで捕まえるので、描画の結果に許していないリンクは残らない
_SOURCE_URL = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
# リンクの宛先。`<…>` か、escape・1 段の括弧・括弧と空白以外の字の並び。並びは戻らずに読む
# (読み方が何通りもあると、一致しない行で時間が指数で伸びる)
_LINK_URL_ANGLE = re.compile(r"<[^>\n]+>")
_LINK_URL_PLAIN = re.compile(r"(?:\\.|\([^()]*\)|[^)\s])*+")
_WIKILINK = re.compile(r"!?\[\[[^\[\]\n]*\]\]")
# リンクの定義。行頭のコンテナの記号も、戻らずに読む
_REFERENCE = re.compile(
    r"^(?P<prefix> {0,3}(?:(?:> ?|[-+*] |\d+[.)] ) {0,3})*+)"
    r"\[(?P<label>[^\]\n]+)\]:\s*(?P<url><[^>\n]+>|\S+)(?P<suffix>.*)$"
)
# 裸の URL。スキームの長さを 32 文字までに限り、探す時間を入力の長さに比例させる(GH#701)
_BARE_URL = re.compile(r"(?<![\w/])[A-Za-z][A-Za-z0-9+.-]{0,31}://[^\s<>\"'`]+")
# 描画した文の中で URL として読まれうる並びの、スキームの字と、`://` の後ろの続き(_text_urls)
_SCHEME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+.-")
_URL_TAIL = re.compile(r"[^\s<>\"'`]+")
_URL_END_PUNCT = ".,;:!?)}]。、」』】"
_URL_PAIRS = {")": "(", "]": "[", "}": "{"}
_LINK_FENCE = re.compile(r"^ {0,3}(?P<marks>`{3,}|~{3,})(?P<info>.*)$")
# 確かめで残りが見つかったときに、まとまりごとに _disarm をかけ直す回数。超えたら全体にかける
_DISARM_ROUNDS = 3
# 確かめる入力の長さの上限。markdown-it-py は段落の文を 1 字ずつつなぐので、リンクやコードに
# ならない記号の続く長い段落では、時間が段落の長さの 2 乗で伸びる。上限を超える入力は確かめず、
# 全体を直す(ノートは長くても数万字。対訳の元の本文は 24,000 字まで)
_VERIFY_MAX_CHARS = 100_000
# URL を包む区切りの長さの上限。まとまりの並びがこれ以上長いと、URL ごとに長い区切りを足して
# 出力が入力の長さの 2 乗で伸びうるので、包まずに _disarm に任せる
_MAX_WRAP_FENCE = 8

_UrlKey = tuple[str, str, str, str, str, str]


def _link_parser(*, table: bool, every_scheme: bool) -> MarkdownIt:
    """リンクの確かめに使う CommonMark の parser(GH#701)。

    escape と文字参照で区切られた文は、つなげずに別の token のまま見る(text_join を外す)。
    markdown-it の linkify も、Obsidian の裸の URL の読み方も、区切られた文を 1 つの URL として
    読まないため。every_scheme なら、宛先のスキームでリンクを捨てる判定(validateLink)を外し、
    `javascript:` などの宛先もリンクとして数える(描画側によってはリンクになる)。
    """
    parser = MarkdownIt("commonmark").disable("text_join")
    if table:
        parser.enable("table")  # Obsidian は表を描画する。表のときだけ読み方の変わる行がある
    if every_scheme:
        parser.validateLink = lambda url: True  # type: ignore[method-assign]
    return parser


# 表を読む・読まない、スキームの判定を外す・外さないの 4 通りで確かめる。判定を外すと、`file:`
# などを宛先にしたリンクの定義が定義として読まれ、題の中の自動リンクが隠れる。外さない parser は
# その行を段落として読み、自動リンクを見つける
_LINK_PARSERS = tuple(
    _link_parser(table=table, every_scheme=every_scheme)
    for table in (False, True)
    for every_scheme in (False, True)
)


def source_urls(text: str) -> set[str]:
    """抽出本文に書かれた http(s) URL を集める。末尾の句読点は本文の字として扱う。"""
    return {_trim_url(match[0]) for match in _SOURCE_URL.finditer(text)}


def _trim_url(url: str) -> str:
    """末尾の句読点を外す。閉じの括弧は、開きの括弧の数より多いときだけ外す。"""
    closing_counts = {closing: url.count(closing) for closing in _URL_PAIRS}
    opening_counts = {opening: url.count(opening) for opening in _URL_PAIRS.values()}
    end = len(url)
    while end and url[end - 1] in _URL_END_PUNCT:
        closing = url[end - 1]
        opening = _URL_PAIRS.get(closing)
        if opening and opening_counts[opening] >= closing_counts[closing]:
            break
        if opening:
            closing_counts[closing] -= 1
        end -= 1
    return url[:end]


def _url_key(url: str) -> _UrlKey | None:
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


def _allowed_keys(allowed_urls: set[str]) -> set[_UrlKey]:
    """許す URL の照合キー。parser が宛先を書き直した形(percent-encoding など)も許す。"""
    keys = set()
    for url in allowed_urls:
        for form in (url, _LINK_PARSERS[0].normalizeLink(url)):
            if (key := _url_key(form)) is not None:
                keys.add(key)
    return keys


def _allowed(url: str, keys: set[_UrlKey]) -> bool:
    return _url_key(url.removeprefix("<").removesuffix(">")) in keys


def neutralize_untrusted_links(text: str, allowed_urls: set[str]) -> str:
    """許した URL 以外の Markdown リンク・自動リンク・裸の URL を、クリックできない文字にする。

    先に neutralize_markdown をかける(公開の直前に neutralize_note がもう一度かかっても変わらない
    形にするため)。CommonMark で読んで、許していない URL がクリックできる所が無ければ、そのまま
    返す。あればその行に形で読む直しをかけ、まだ残ったまとまりには _disarm をかける。どの結果も
    確かめを通ったもの(か、`[`・`<`・`://` を残さない形)なので、同じ入力に 2 回かけても結果は
    変わらない。
    確かめる前の文が _VERIFY_MAX_CHARS を超えたら(直して長くなったときを含む)、確かめずに
    全体に _disarm をかける。
    """
    keys = _allowed_keys(allowed_urls)
    result = neutralize_markdown(text)
    # 確かめるのは、元の文・形で読む直しの後・_disarm をかけるたびの後
    for attempt in range(_DISARM_ROUNDS + 2):
        if len(result) > _VERIFY_MAX_CHARS:
            break
        unsafe = _unsafe_lines(result, keys)
        if not unsafe:
            return result
        if attempt == 0:
            result = neutralize_markdown(_filter_lines(result, keys, unsafe))
        elif attempt <= _DISARM_ROUNDS:
            result = neutralize_markdown(_disarm(result, unsafe, keys))
    # まとまりを直すと段落のつながりが変わり、別のまとまりにリンクが現れることがある。回数を
    # 超えたら全体を直す。`[` と `<` と `://` が 1 つも残らないので、リンクは残らない。結果を
    # もう一度渡しても、長さは上限を超えたまま(か、確かめを通る形)なので変わらない
    every = range(result.count("\n") + 1)
    return neutralize_markdown(_disarm(result, every, keys, every_url=True))


def _unsafe_lines(text: str, keys: set[_UrlKey]) -> set[int]:
    """CommonMark で読んだとき、許していない URL がクリックできるまとまりの行の番号。

    リンク・自動リンク・画像の宛先と、コードとリンクの外の文にある URL(Obsidian は裸の URL も
    リンクにする)を見る。表を読む parser と読まない parser の両方で確かめる。
    """
    unsafe: set[int] = set()
    every = range(text.count("\n") + 1)
    for parser in _LINK_PARSERS:
        lines = every
        for token in parser.parse(text):
            if token.map is not None:
                lines = range(*token.map)
            if token.type == "html_block":
                if _has_untrusted_url(token.content, keys):
                    unsafe.update(lines)
            elif token.type == "inline" and _inline_unsafe(token.children or [], keys):
                unsafe.update(lines)
    return unsafe


def _inline_unsafe(tokens: list[Token], keys: set[_UrlKey]) -> bool:
    depth = 0  # リンクの中の文は、それ自体はリンクにならない
    for token in tokens:
        if token.type == "link_open":
            depth += 1
            if _url_key(str(token.attrs.get("href", ""))) not in keys:
                return True
        elif token.type == "link_close":
            depth -= 1
        elif token.type == "image":
            if _url_key(str(token.attrs.get("src", ""))) not in keys:
                return True
        elif (
            depth == 0
            and token.type in ("text", "html_inline")
            and _has_untrusted_url(token.content, keys)
        ):
            return True
    return False


def _text_urls(text: str) -> Iterator[tuple[int, int, str]]:
    """文の中の `スキーム://…` を、(始まり, 終わり, URL) で返す。

    スキームは `://` の直前のスキームの字の並び全体(英字で始まる所から)で、長さは限らない。
    1 つの URL の中にある `://`(Web アーカイブの URL など)は、その URL の一部として読み飛ばす
    (裸の URL をリンクにする描画側も、左から 1 つのリンクにする)。どの字も 1 回ずつしか読まない。
    """
    covered = 0  # ここより前の `://` は、前の URL の中
    colon = text.find("://")
    while colon >= 0:
        if colon >= covered:
            start = colon
            while start > 0 and text[start - 1] in _SCHEME_CHARS:
                start -= 1
            while start < colon and not text[start].isalpha():
                start += 1
            # スキームが無ければ続きを読まない(`://` が並ぶと、続きを何度も読み直すため)
            tail = _URL_TAIL.match(text, colon + 3) if start < colon else None
            if tail is not None:
                yield start, tail.end(), text[start : tail.end()]
                covered = tail.end()
        colon = text.find("://", colon + 1)


def _has_untrusted_url(text: str, keys: set[_UrlKey]) -> bool:
    return any(_url_key(_trim_url(url)) not in keys for _, _, url in _text_urls(text))


def _disarm(text: str, lines: Iterable[int], keys: set[_UrlKey], *, every_url: bool = False) -> str:
    """行の `[` と `<` を文字参照にし、URL の `://` を崩す。

    どこがコードかを読まずにリンクを消す。文字参照はリンクや自動リンクの始まりにならず、
    `://` を崩した URL は Obsidian も markdown-it も URL として読まない。描画では元の字に
    見えるが、コードの中だと `&#91;` などが見える。every_url なら、許した URL も崩す。
    """
    rows = text.split("\n")
    for index in lines:
        row = rows[index]
        if every_url:
            row = row.replace("://", "&#58;//")
        else:
            pieces = []
            pos = 0
            for start, end, url in _text_urls(row):
                if _url_key(_trim_url(url)) not in keys:
                    pieces += [row[pos:start], url.replace("://", "&#58;//")]
                    pos = end
            row = "".join([*pieces, row[pos:]])
        rows[index] = row.replace("[", "&#91;").replace("<", "&lt;")
    return "\n".join(rows)


def _filter_lines(text: str, keys: set[_UrlKey], targets: set[int]) -> str:
    """形で読む直し。targets の行の、許していないリンクを文字に、URL をインラインのコードにする。

    確かめで残りが見つかった行だけを直し、ほかの行(脚注やコードの見た目)は変えない。
    """
    lines = text.split("\n")
    fenced = _link_fenced_lines(lines)
    fences = _wrap_fences(lines, fenced)
    result: list[str] = []
    rows = zip(lines, fenced, fences, strict=True)
    for index, (line, in_fence, fence) in enumerate(rows):
        if in_fence or index not in targets:
            result.append(line)
            continue
        spans = _code_spans(line) or []
        parts: list[str] = []
        pos = 0
        for start, end in [*spans, (len(line), len(line))]:
            segment = line[pos:start]
            filtered = _filter_links(
                segment,
                keys,
                fence,
                line[pos - 1 : pos],
                line[start : start + 1],
                line_start=pos == 0,
            )
            # 直した所の前後で、バッククォートの並びがつながらないようにする(元の文では、コードの
            # 区切りと隣の部分の字がともにバッククォートになることはない)
            _join(parts, filtered, made=filtered != segment)
            _join(parts, line[start:end], made=filtered != segment)
            pos = end
        result.append("".join(parts))
    return "\n".join(result)


def _wrap_fences(lines: list[str], fenced: list[bool]) -> list[int]:
    """URL を包むインラインのコードの区切りの長さ(行ごと)。

    空行とフェンスで区切ったまとまりの、どの行のバッククォートの並びも行の中で組になるなら 1。
    組は左から同じ長さの並びと作られるので、包んだ区切りは自分どうしで組になる。組にならない並びが
    あれば、まとまりのどの並びよりも 1 つ長くする。インラインのコードは同じ長さの並びとしか組に
    ならないので、組にならない並びが、包んだ区切りと組になってコードの範囲を変えることはない。
    その長さが _MAX_WRAP_FENCE を超えるまとまりは 0(包まない。確かめで残りを見つけ、_disarm
    で直す)。
    """
    fences = [1] * len(lines)
    start = 0
    for index in range(len(lines) + 1):
        if index < len(lines) and not fenced[index] and lines[index].strip(" \t"):
            continue
        block = range(start, index)
        if any(_code_spans(lines[k]) is None for k in block):
            longest = max(len(m[0]) for k in block for m in _BACKTICK_RUN.finditer(lines[k]))
            for k in block:
                fences[k] = longest + 1 if longest < _MAX_WRAP_FENCE else 0
        start = index + 1
    return fences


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


def _filter_links(
    text: str,
    keys: set[_UrlKey],
    fence: int = 1,
    before: str = "",
    after: str = "",
    *,
    line_start: bool = False,
) -> str:
    """許していないリンクを label の文字に、URL をインラインのコードにする。

    before・after は text の前後の字(インラインのコードの区切りと隣り合うかを見る)。リンクの
    定義として読むのは、text が行の先頭から始まるとき(line_start)だけ。fence が 0 なら URL は
    包まずに残す(確かめで見つけ、_disarm で直す)。
    """
    reference = _REFERENCE.fullmatch(text) if line_start and fence else None
    if (
        reference is not None
        and not reference["label"].startswith("^")  # Obsidian の脚注の定義はそのまま
        and not _allowed(reference["url"], keys)
    ):
        suffix = _filter_links(reference["suffix"], keys, fence, reference["url"][-1:], after)
        code = _as_code(reference["url"], fence, " ", suffix[:1] or after)
        return f"{reference['prefix']}[{reference['label']}] {code}{suffix}"
    links = _LinkScanner(text) if "](" in text else None
    out: list[str] = []
    made = False  # 直前に足したのが、直して作った字か
    pos = 0
    while pos < len(text):
        ch = text[pos]
        piece, changed, step = ch, False, 1
        if (
            ch == "\\"
            and text[pos + 1 : pos + 2] in _ASCII_PUNCT
            and not text.startswith("\\![", pos)
        ):
            # `\` と記号の組は escape(`\[` はリンクを始めず、`\\` の後ろの字は escape されない)。
            # `\![` は、escape した `!` の後ろのリンク(画像を直した形)として下で読む
            piece, step = text[pos : pos + 2], 2
        elif ch in "[!\\":
            wiki = _WIKILINK.match(text, pos)
            link = None if wiki is not None or links is None else links.match(pos)
            if wiki is not None:
                piece, step = wiki[0], len(wiki[0])
            elif link is not None:
                end, label, url = link
                if _allowed(url, keys):
                    piece = text[pos:end]
                else:
                    last = out[-1][-1] if out else before
                    piece = _filter_links(label, keys, fence, last, _char(text, end, after))
                    changed = True
                step = end - pos
        elif ch == "<" and (auto := _AUTOLINK.match(text, pos)) is not None:
            url = auto[0][1:-1]
            piece, step = auto[0], len(auto[0])
            if fence and not _allowed(url, keys):
                last = out[-1][-1] if out else before
                piece = _as_code(url, fence, last, _char(text, auto.end(), after))
                changed = True
        elif ch.isascii() and ch.isalpha() and (bare := _BARE_URL.match(text, pos)) is not None:
            url = _trim_url(bare[0])
            piece, step = url, len(url)
            already_wrapped = (
                pos > 0
                and text[pos - 1] == "`"
                and bare.end() < len(text)
                and text[bare.end()] == "`"
            )
            if fence and not already_wrapped and not _allowed(url, keys):
                last = out[-1][-1] if out else before
                piece = _as_code(url, fence, last, _char(text, pos + len(url), after))
                changed = True
        if _join(out, piece, made=made or changed):
            made = changed
        elif changed:
            made = True  # 消した所は、次に足す字と隣り合う
        pos += step
    return "".join(out)


def _join(out: list[str], piece: str, *, made: bool) -> bool:
    """out に piece を足す。空なら足さない(out の最後の字を定数時間で読めるように)。

    made(直して作った字と隣り合う)なら、out の最後と piece の最初がともにバッククォートのとき、
    間に空白を挟む。並びがつながると、インラインのコードの区切りが変わる。足したら True。
    """
    if not piece:
        return False
    if made and out and out[-1].endswith("`") and piece.startswith("`"):
        out.append(" ")
    out.append(piece)
    return True


class _LinkScanner:
    """1 行の中の `[label](url …)`(前に `!`・`\\!`)を、行の長さに比例する時間で読む。

    label は最初の escape されていない `]` まで(前もって全位置について求める)。宛先は `](` の
    位置ごとに 1 回だけ読み、戻らない。閉じの `)` が無くて失敗した宛先の範囲から始まる別の宛先は
    読まない。そこにリンクがあっても、確かめ(_unsafe_lines)が捕まえる。
    """

    def __init__(self, text: str) -> None:
        self.text = text
        n = len(text)
        # label_end[p]: p から読んだ label を閉じる `]` の位置(無ければ -1)
        self.label_end = [-1] * (n + 2)
        for p in range(n - 1, -1, -1):
            ch = text[p]
            if ch == "]":
                self.label_end[p] = p
            elif ch == "\\":
                # `\` は次の字と組になる(改行とは組にならず、そこで label が切れる)
                escaped = p + 1 < n and text[p + 1] != "\n"
                self.label_end[p] = self.label_end[p + 2] if escaped else -1
            elif ch != "\n":
                self.label_end[p] = self.label_end[p + 1]
        # next_close[p]・next_gt[p]: p 以降で最初の `)`・`>` の位置(無ければ -1)
        self.next_close = [-1] * (n + 1)
        self.next_gt = [-1] * (n + 1)
        for p in range(n - 1, -1, -1):
            self.next_close[p] = p if text[p] == ")" else self.next_close[p + 1]
            self.next_gt[p] = p if text[p] == ">" else self.next_gt[p + 1]
        self.destinations: dict[int, tuple[int, str] | None] = {}  # `](` の位置 → 宛先
        self.failed_until = 0  # ここより前から始まる宛先は読まない

    def match(self, pos: int) -> tuple[int, str, str] | None:
        """(終わりの位置, label, 宛先) か None。"""
        text = self.text
        if text.startswith("\\!", pos):
            pos += 2
        elif text.startswith("!", pos):
            pos += 1
        if not text.startswith("[", pos):
            return None
        close = self.label_end[pos + 1]
        if close < 0 or not text.startswith("](", close):
            return None
        if close not in self.destinations:
            self.destinations[close] = self._destination(close + 2)
        found = self.destinations[close]
        if found is None:
            return None
        end, url = found
        return end, text[pos + 1 : close], url

    def _destination(self, start: int) -> tuple[int, str] | None:
        """`(` の次から宛先と後ろを読み、(閉じの `)` の次の位置, 宛先) を返す。"""
        text = self.text
        while start < len(text) and text[start].isspace():
            start += 1
        if start < self.failed_until:
            return None
        if text.startswith("<", start):
            gt = self.next_gt[start + 1]
            if gt > start + 1 and (end := self._close(gt + 1)) is not None:
                return end, text[start : gt + 1]
        plain = _LINK_URL_PLAIN.match(text, start)
        assert plain is not None  # 空の並びにも一致する
        if (end := self._close(plain.end())) is not None:
            return end, plain[0]
        self.failed_until = max(self.failed_until, plain.end())
        return None

    def _close(self, at: int) -> int | None:
        """宛先の後ろ(空白と題)を読み、閉じの `)` の次の位置を返す。"""
        text = self.text
        if at < len(text) and text[at] == ")":
            return at + 1
        if at < len(text) and text[at].isspace() and (close := self.next_close[at]) >= 0:
            return close + 1
        return None


def _char(text: str, index: int, outside: str) -> str:
    """text の index の字。範囲の外なら outside(text の後ろの字)。"""
    return text[index] if index < len(text) else outside


def _as_code(url: str, fence: int = 1, before: str = "", after: str = "") -> str:
    """URL をインラインのコードにする。

    区切りの長さは fence(まとまりのどの並びよりも長い)と、URL の中の並びより長いものの大きい方。
    前の字がバッククォートか `\\`(区切りの最初の字を escape する)なら前に、後ろの字が
    バッククォートなら後ろに、空白を挟む。区切りの並びが伸びて組にならなくなるのを防ぐ。
    """
    longest = max((len(match[0]) for match in _BACKTICK_RUN.finditer(url)), default=0)
    marks = "`" * max(fence, longest + 1)
    content = f" {url} " if url.startswith("`") or url.endswith("`") else url
    lead = " " if before in ("`", "\\") else ""
    trail = " " if after == "`" else ""
    return f"{lead}{marks}{content}{marks}{trail}"
