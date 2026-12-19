"""vault に書く文から、外部への読み込みと、プラグインによるコードの実行を除く(GH#377・GH#384)。

LLM の出力と記事の抽出本文は untrusted のデータで、画像の埋め込みや生の HTML を含みうる。
Obsidian はノートを開くだけで、それらの参照先(外部のホスト)を読みに行く。コミュニティの
プラグインには、決まった言語名のコードブロックや、決まった接頭辞で始まるコードを、ノートを
開いたときに実行・描画するものがある(Dataview など)。そこで vault に書く前に、次のように直す
(設計 04 §7・06 §4):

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
- GH#377 の直しは、コードの中(フェンスとインラインのコード)を触らない。HTML として描画されない
  ため。ただしコードかどうかの解釈が揺れうる形(字下げや入れ子のフェンス、閉じていないフェンス、
  表・数式・脚注・リンクの宛先と同じ段落のインラインのコードなど)は守らずに直す。そのときコードの
  中の表示が `&lt;` などになるだけで、読み込みは起きない
- コードブロックの言語名の欄は、許可の一覧(_CODE_LANGUAGES)の 1 語にする(規則 A)。一覧に無い
  言語名は目印の語 `untrusted` に置き換え、一覧にある言語名は小文字にして属性を捨てる。並びの
  文字と長さは変えないので、開き・閉じ・ただの文字の区別は変わらない
- コードの始まりになりうる位置(行頭とコンテナの記号・見出しの `#` の後ろ、バッククォートの並びの
  後ろ)が Dataview の接頭辞(`=`・`$=`)で始まれば、前に `\\` を入れる(規則 B)。コードの中では
  `\\` が見えて接頭辞で始まらなくなる。地の文では escape なので表示は同じだが、`$$` の数式の中では
  `\\=` が TeX の命令として読まれ、表示が変わりうる。解釈の揺れの無い組のフェンスの中は、中身の
  最初の空白だけでない行だけを直す。CodeMirror 5 の markdown mode が、閉じないインラインのコードを
  次の行へ続けて行頭の記法の後ろから再開する形は追わない(設計 04 §7 の残る危険)
- GH#384 の直しは、GH#377 がコードとみなして守る範囲を広げない。組とみなすかは、GH#377 と同じ
  判定(_fence_pairs)でノート全体について決め、直す前と後の文の両方で同じ組になるときだけ
  信じる。インラインのコードも、直す前と後の行の両方で守れるまとまりでだけ守る。CommonMark と
  CodeMirror 5 の markdown mode で読み方が違う形(全角空白などの字下げの後ろの並び、閉じの後ろの
  タブ、中身の行の終わりの並び、タスクや脚注の定義の中のフェンス)と、`$$`・`%%`・U+2028・
  U+2029 を含む文では、どのフェンスも組とみなさない。引用のあるまとまりで 2 つ以上の
  バッククォートの並びがあるときは、インラインのコードも守らない。前に置く文でどこがコードかが
  変わりうるとき(Items・Daily の GENERATED)は、trust_code=False で組もインラインのコードも
  信じずに直す

Dataview の接頭辞(inlineQueryPrefix・inlineJsQueryPrefix)や DataviewJS の言語名
(dataviewJsKeyword)を設定で変えたら、_INLINE_QUERY_PREFIXES と _CODE_LANGUAGES を合わせる。
一覧の名前を DataviewJS の言語名にしない。

埋め込み、生の HTML、一覧の小文字の 1 語そのもの(前後の空白なし)でも空でもない言語名の欄、
コードの始まりになりうる位置の `=`・`$=` のどれも含まない入力は、改行の形(`\\r\\n` と
`\\r` は `\\n` に揃える)を除いてそのまま返す。
trust_code=False では、コードの中にあるタグの形も生の HTML として扱う。同じ入力に同じ指定で 2 回
かけても結果は変わらない。
"""

from __future__ import annotations

import heapq
import re
from collections.abc import Iterable
from typing import Literal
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

# JS の trim が外す文字をすべて含む文字クラスの中身(Python の \s に U+FEFF と U+180E を足す)。
# JS の正規表現の \s もすべて含む
_TRIM_CHARS = r"\s\ufeff\u180e"
# CommonMark は改行とみなさないが、JS の正規表現の m フラグは行頭とみなす文字
_EXTRA_LINE_BREAKS = "\u2028\u2029"

# 行頭に並ぶコンテナの記号。字下げ、引用と callout の `>`、リストの記号(後ろに空白の無い形も
# 含む)、タスクのチェックボックス(`[ ]`・`[x]` など)、脚注の定義(`[^x]:`)と、それらの入れ子。
# 字下げには全角空白などの Unicode の空白も含める(CodeMirror 5 の markdown mode は JS の \s を
# 字下げとして読み飛ばす)
_CONTAINER_PATTERN = r"(?:[{chars}>*+\-.)\d]|\[\^[^\]\n]*\]:|\[[^\]\n]?\])*"
_CONTAINER = re.compile(_CONTAINER_PATTERN.format(chars=_TRIM_CHARS))
# フェンスの行の形(行頭のコンテナの記号の後ろに ``` / ~~~。規則 A と同じコンテナの判定)。
# これに当たる行が解釈の揺れの無い組になっていないときは、フェンスの中を守らない
_FENCE_LIKE = re.compile(_CONTAINER_PATTERN.format(chars=_TRIM_CHARS) + r"(?:`{3,}|~{3,})")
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


def neutralize_markdown(text: str, *, trust_code: bool = True) -> str:
    """untrusted な Markdown の画像の埋め込みと生の HTML を、読み込みの起きない形に直す。

    プラグインに実行されうるコード(許可の一覧に無い言語名のコードブロックと、コードの始まりに
    なりうる位置の `=`・`$=`)も直す(GH#384)。

    trust_code=False は、文の前に何が置かれるかを決められないとき(本人の文の後ろに置く Items・
    Daily の GENERATED の領域)に使う。前に閉じていないフェンスや HTML のブロックがあると、どこが
    コードかが文だけで決めたものとずれる。そこでフェンスの組もインラインのコードも信じず、コードの
    中も地の文と同じに直す(規則 B はどの行も "all"、GH#377 の直しはコードの中も直す)。
    """
    if "\r" in text:  # CommonMark は \r も改行とみなす。行の区切りを揃えてから見る
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    # GH#384 の直しは言語名の欄の残り(`$$`・`%%`・`<` などを含みうる)を捨てるので、先にかけて、
    # GH#377 の判定(フェンスの組・インラインのコード)は直した後の文に対して行う。組を信じるのは、
    # 直す前の文でも同じ組になるときだけ(欄を捨てたことで、組を信じない条件が消えないように)
    original = text
    text = _disarm_plugin_code(text, trust_code=trust_code)
    lines = text.split("\n")
    origins = original.split("\n")  # 直しは行の数を変えない
    pairs = _trusted_pairs(original, text) if trust_code else []
    in_fence = _pair_flags(pairs, len(lines))
    out: list[str] = []
    block: list[str] = []  # 空行・フェンスで区切った行のまとまり(段落はこの中に収まる)
    start = 0  # block の最初の行の番号
    for index, line in enumerate(lines):
        if in_fence[index] or line.strip(" \t") == "":
            # フェンスの中と空行(全角空白だけの行は段落の続きなので含めない)はそのまま
            out.extend(_neutralize_block(block, origins[start:index], trust_code=trust_code))
            block = []
            start = index + 1
            out.append(line)
        else:
            block.append(line)
    out.extend(_neutralize_block(block, origins[start:], trust_code=trust_code))
    return "\n".join(out)


def _neutralize_block(block: list[str], origins: list[str], *, trust_code: bool) -> list[str]:
    """空行・フェンスの間の行を直す。

    インラインのコードを守るのは、まとまりのどの行も、バッククォートの組が行の中で閉じ、
    区切りの解釈を揺らす形を含まないときだけ。コードの区切りは段落の前後の行の内容にも
    左右されうる(前の行から続くコード・表のセル・リンクの宛先など)ため、1 行でも外れれば
    まとまり全体でコードを守らない。trust_code=False では、どのまとまりでもコードの中まで直す。
    引用のあるまとまりで 2 つ以上のバッククォートの並びがあるときも守らない(_quoted_long_run)。
    origins は GH#384 の直しの前の同じ行で、同じ条件で守れないときも守らない。GH#384 の直し
    (規則 A)は言語名の欄の記号(`$` など)を捨てるので、直した後の行だけを見ると、直す前には
    守らなかったコードを守ることがあるため(GH#384 の直しは、守る範囲を狭めるだけにする)。
    """
    spans = [_code_spans(line) for line in block]
    clean = trust_code and _protectable(block) and _protectable(origins)
    return [
        _neutralize_line(line, (line_spans or []) if clean else [])
        for line, line_spans in zip(block, spans, strict=True)
    ]


def _protectable(lines: list[str]) -> bool:
    """まとまりのインラインのコードを、GH#377 の直しで守ってよいか。

    どの行もバッククォートの組が行の中で閉じ、区切りの解釈を揺らす形(_SPAN_AMBIGUOUS・自動リンク)を
    含まず、引用の中の 2 つ以上の並び(_quoted_long_run)が無いときだけ。
    """
    return not _quoted_long_run(lines) and all(
        _code_spans(line) is not None
        and _SPAN_AMBIGUOUS.search(line) is None
        and _AUTOLINK.search(line) is None
        for line in lines
    )


def _quoted_long_run(block: list[str]) -> bool:
    """引用の記号のある行を含むまとまりに、2 つ以上のバッククォートの並びがあるか。

    CodeMirror 5 の markdown mode は、引用の段落(空行まで続く)の中では、1 つの並びでしか
    インラインのコードを開かない。CommonMark が 2 つ以上の並びで開くコードの中身を、地の文として
    読むので、その中の HTML を残すと描画されうる。
    """
    if not any(">" in line[: _CONTAINER.match(line).end()] for line in block):
        return False
    return any(len(m[0]) >= 2 for line in block for m in _BACKTICK_RUN.finditer(line))


def _trusted_pairs(before: str, after: str) -> list[tuple[int, int]]:
    """直す前と後の文の両方で同じになる、解釈の揺れの無い組(_stable_fence_pairs)。

    直しは言語名の欄の残りを捨てる。そこにあった `$$`・`%%` などで組を信じなかった文を、直した
    後に信じることのないよう、直す前の文でも判定する。行の数は直しの前後で変わらない。
    """
    pairs = _stable_fence_pairs(before)
    return pairs if pairs and _stable_fence_pairs(after) == pairs else []


def _stable_fence_pairs(text: str) -> list[tuple[int, int]]:
    """`\\n` で分けた行で、解釈の揺れの無いフェンスの組(_fence_pairs)を返す。

    Obsidian の数式・コメントのブロックの中ではフェンスの解釈が変わりうるので、`$$`・`%%` を
    含む文では組を信じない。`\\r` を含む文も、`\\n` だけで分けた行が描画側の行と合わないので
    信じない。U+2028・U+2029 を含む文も、行の区切りとみなす見方では行が合わないので信じない
    (規則 A と B がこの見方に備えても、組の中身の行を直さないと、区切りの後ろに隠した閉じの
    並びで備えが外れるため)。
    """
    if "\r" in text or "$$" in text or "%%" in text:
        return []
    if any(ch in text for ch in _EXTRA_LINE_BREAKS):
        return []
    return _fence_pairs(text.split("\n"))


def _fenced_lines(lines: list[str]) -> list[bool]:
    """コードのフェンスの中(区切りの行を含む)の行に True を立てる(_fence_pairs の組の範囲)。"""
    return _pair_flags(_fence_pairs(lines), len(lines))


def _pair_flags(pairs: list[tuple[int, int]], count: int) -> list[bool]:
    """組の開きの行から閉じの行まで(両端を含む)に True を立てる。"""
    flags = [False] * count
    for start, end in pairs:
        flags[start : end + 1] = [True] * (end + 1 - start)
    return flags


def _fence_pairs(lines: list[str]) -> list[tuple[int, int]]:
    """コードのフェンスの組を (開きの行, 閉じの行) で返す。解釈が揺れうるときは空を返す。

    組とみなすのは、行頭(字下げなし)の ``` / ~~~ で開き、同じ文字・同じ長さだけの行(後ろに
    半角の空白だけを許す)で閉じる組が、ほかのフェンスの形の行を挟まずに並ぶときだけ。字下げ・
    引用・リストの中のフェンス、閉じていないフェンス、中にフェンスの形の行を含むものが 1 つでも
    あれば、どれも組とみなさない(どこがコードかの解釈が描画側とずれると、コードと見なして残した
    HTML が描画されうるため)。全角空白などの Unicode の空白に続く並びと、後ろにタブのある閉じは、
    CommonMark と CodeMirror 5 の markdown mode で読み方が違うので、フェンスの形の行として扱い、
    組とみなさない。中身の行が、開きと同じ文字で開きの長さ以上の並び(と半角の空白)で終わるときも
    組とみなさない。言語の色付けのある CodeMirror 5 は、行の途中の並びでもフェンスを閉じるため。
    """
    pairs: list[tuple[int, int]] = []
    opener: tuple[int, str] | None = None  # (行, 閉じの形)
    for index, line in enumerate(lines):
        if not _FENCE_LIKE.match(line):
            if opener is not None and line.rstrip(" ").endswith(opener[1]):
                return []
            continue
        if opener is None:
            m = _FENCE_OPEN.fullmatch(line)
            if m is None or (m[1][0] == "`" and "`" in m[2]):
                return []
            opener = (index, m[1])
            continue
        start, closer = opener
        if line.rstrip(" ") != closer:
            return []
        pairs.append((start, index))
        opener = None
    return [] if opener is not None else pairs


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


# --- プラグインに実行されうるコード(GH#384) ---

# 一覧に無い言語名の代わりに書く目印の語
_UNTRUSTED_LANGUAGE = "untrusted"
# 許可の一覧。コードブロックの言語名として残す名前(設計 04 §7)。技術記事でよく出る言語・
# 設定・データの名前のうち、Obsidian(Electron)の中でそのまま動く・描画される・適用される
# 種類でないものだけを置く。JS・TS(DataviewJS の言語名にされやすい)、HTML・SVG・CSS、
# Markdown、CSV、Obsidian の core が使う mermaid・query・base・math などは入れない。外した言語は
# 色付けを失うだけで、中身はコードのまま見える
_CODE_LANGUAGES = frozenset(
    {
        _UNTRUSTED_LANGUAGE, "text", "txt", "plain", "plaintext",
        "sh", "bash", "zsh", "shell", "console", "powershell", "ps1", "bat", "cmd",
        "python", "py", "ruby", "rb", "go", "golang", "rust", "rs", "java", "kotlin", "kt",
        "swift",
        "c", "h", "cpp", "cxx", "cc", "hpp", "c++", "csharp", "cs", "c#", "fsharp",
        "php", "perl", "lua", "r", "scala", "haskell", "hs", "elixir", "erlang", "dart",
        "julia", "zig", "ocaml", "clojure", "groovy", "objectivec", "objc",
        "sql", "graphql", "json", "jsonc", "yaml", "yml", "toml", "ini", "dotenv",
        "diff", "patch", "dockerfile", "makefile", "cmake", "nginx", "hcl", "terraform",
        "proto", "protobuf", "nix", "regex", "log",
    }
)
# Dataview がインラインのコードをクエリとして読む接頭辞(既定の inlineJsQueryPrefix と
# inlineQueryPrefix)。設定で変えたら合わせる
_INLINE_QUERY_PREFIXES = ("$=", "=")
_TRIM = re.compile(rf"[{_TRIM_CHARS}]*")
# 規則 B の行頭の候補で飛ばす記号。コンテナの記号に、見出しの `#` を足す。CodeMirror 5 の
# markdown mode は、前の行から続くインラインのコードの中でも見出しの `#` を読み、その後ろから
# コードの中身を始めるため。規則 A では足さない(見出しの後ろの並びはフェンスにならない)
_QUERY_LINE_LEAD = re.compile(_CONTAINER_PATTERN.format(chars=_TRIM_CHARS + "#"))
_FENCE_RUN = re.compile(r"(`{3,}|~{3,})(.*)", re.DOTALL)
_EXTRA_LINE_BREAK = re.compile(f"([{_EXTRA_LINE_BREAKS}])")
_LINE_BREAK = re.compile(r"(\r\n|\r|\n)")

# 規則 B をかける範囲。"all" は候補の位置のすべて、"first" は解釈の揺れの無い組のフェンスの
# 中身の最初の行、"none" はその組の中身のほかの行
_Scope = Literal["all", "first", "none"]


def _disarm_plugin_code(text: str, *, trust_code: bool = True) -> str:
    """プラグインがノートを開いたときに実行・描画しうるコードを、ただのコードに直す(GH#384)。

    言語名の欄を許可の一覧の 1 語にし(規則 A。_disarm_fence_info)、コードの始まりになりうる
    位置にある Dataview の接頭辞の前に `\\` を入れる(規則 B。_escape_query_prefixes)。直す前と
    後の文の両方で解釈の揺れの無い組のフェンス(_trusted_pairs)の中は、中身の最初の空白だけで
    ない行だけに規則 B をかける。Dataview はコードの文字を trim してから接頭辞を見るので、ほかの
    行はコードの始まりにならない。trust_code=False なら組を信じず、どの行にも規則 B をかける
    (neutralize_markdown を参照)。改行の形(`\\r\\n`・`\\r`・`\\n`)と数は変えない。

    2 回かけても結果は同じ。規則 A の後の欄は一覧の 1 語か空になる。U+2028・U+2029 で分けた区間に
    目印の語を足したときは、その区間の欄で最初の語が `untrusted` になる。規則 B の後は、候補の
    位置の文字が `\\` になる。規則 A と B は、バッククォート・チルダ・`<`・`!`・`$`・`%` を
    足さない。規則 A は欄の残りを捨てるので、そこにあった `$$`・`%%`・`<`・バッククォートが
    消えることはある。`$$`・`%%` を含まない文では、_fenced_lines の結果は直しの前後で同じ。
    """
    parts = _LINE_BREAK.split(text)  # 行と区切りが交互に並ぶ(偶数の位置が行)
    parts[::2] = [_disarm_fence_info(line) for line in parts[::2]]
    lines = parts[::2]
    scopes: list[_Scope] = ["all"] * len(lines)
    pairs = _trusted_pairs(text, "".join(parts)) if trust_code else []
    for start, end in pairs:
        body = range(start + 1, end)
        first = next((k for k in body if _TRIM.fullmatch(lines[k]) is None), None)
        for k in body:
            scopes[k] = "first" if k == first else "none"
    parts[::2] = [
        _escape_query_prefixes(line, scope) for line, scope in zip(lines, scopes, strict=True)
    ]
    return "".join(parts)


def _disarm_fence_info(line: str) -> str:
    """フェンスの形をした行で、言語名の欄を許可の一覧の 1 語か目印の語にする(規則 A)。

    欄全体を 1 語に置き換えるので、描画側が欄から言語名を取る規則(最初の語か、大小文字を区別
    するか、実体参照を解くか)に依らない。欄の残り(`title=…`・`{…}`、U+2028 の後ろなど)は捨て、
    並びの前の文字はそのまま残す。置き換えない行と、置き換えた行の残す頭の部分(コンテナの記号と
    並び。脚注のラベルなどに区切りを含みうる)は、U+2028・U+2029 も行の区切りとみなす見方に備えて
    区間ごとに見る(_disarm_segments)。
    """
    m = _fence_info(line)
    if m is not None:
        first = m[2].split()[0]
        word = first.lower() if _is_code_language(first) else _UNTRUSTED_LANGUAGE
        return _disarm_segments(line[: m.start(2)]) + word
    return _disarm_segments(line)


def _disarm_segments(text: str) -> str:
    """U+2028・U+2029 で分けた区間ごとに、フェンスの形の区間の欄の頭に目印の語を足す(規則 A)。

    欄の最初の語が一覧に無ければ、並びの直後に `untrusted ` を足す。文字は消さない(CommonMark では
    この行は段落の文字として見えるため)。
    """
    pieces = _EXTRA_LINE_BREAK.split(text)  # 区間と区切りが交互に並ぶ
    for k in range(0, len(pieces), 2):
        m = _fence_info(pieces[k])
        if m is not None and not _is_code_language(m[2].split()[0]):
            piece = pieces[k]
            pieces[k] = f"{piece[: m.start(2)]}{_UNTRUSTED_LANGUAGE} {piece[m.start(2) :]}"
    return "".join(pieces)


def _fence_info(text: str) -> re.Match[str] | None:
    """行頭からコンテナの記号を飛ばした所のフェンスの並び(1 つ目の組)と欄(2 つ目の組)。

    欄を書き換えない形なら None を返す。欄が空白だけの行は閉じのフェンスになりうる。並びが
    バッククォートで欄にバッククォートがあれば、CommonMark の仕様と CodeMirror 5 の markdown mode
    ではフェンスでなく行頭のインラインのコードになる(その接頭辞は規則 B が受け持つ)。
    """
    m = _FENCE_RUN.match(text, _CONTAINER.match(text).end())
    if m is None or not m[2].strip() or (m[1][0] == "`" and "`" in m[2]):
        return None
    return m


def _is_code_language(word: str) -> bool:
    return word.isascii() and word.lower() in _CODE_LANGUAGES


def _escape_query_prefixes(line: str, scope: _Scope) -> str:
    """コードの始まりになりうる位置が Dataview の接頭辞で始まれば、前に `\\` を入れる(規則 B)。

    Dataview の読む画面は、`pre` の中を含むすべての `code` について、trim した文字が接頭辞で
    始まるかを見る。Live Preview は、インラインのコードの文字を trim せずに見る。どこがコードかの
    解釈に頼らないよう、"all" では次の位置を候補にする。行頭(U+2028・U+2029 の直後を含む)から
    コンテナの記号・見出しの `#`・空白を飛ばした位置と、バッククォートの並び(開きか閉じか、組に
    なるか、escape されているかを問わない)の直後から空白を飛ばした位置。"first" は位置 0 から
    空白だけを飛ばした位置で、組のフェンスの中身はコンテナの記号を持たないので記号は飛ばさない
    (`+= 2` のような行を変えないため)。入れる `\\` の直前は並び・空白・記号のどれかで、`\\` が
    2 つ並ぶことはない。

    位置 0 からは、区切りの文字(U+2028・U+2029)も空白として行の終わりまで記号を読む。区切りの
    直後からは、次の区切りまでの区間の中だけで読む(区切りを改行とみなす見方の 1 行に当たる)。
    区間の外まで読むと、区切りの多い行で時間が行の長さの 2 乗で伸びる。候補は、種類ごとに昇順に
    作って合わせる(並べ替えない)ので、行の長さに対して線形。
    """
    if scope == "none":
        return line
    positions: Iterable[int]
    if scope == "first":
        positions = (_TRIM.match(line).end(),)
    else:
        # 区切りの位置と行の終わり。k 番目の区切りに続く区間は、bounds[k] + 1 から
        # bounds[k + 1] まで
        bounds = [*(i for i, ch in enumerate(line) if ch in _EXTRA_LINE_BREAKS), len(line)]
        # 記号の並びは空白も含むので、並びの終わりの後ろに空白は無い(区間の終わりを除く)。
        # 位置 0 からの候補は区間をまたいで読むので、区間ごとの候補とは別の列にする
        positions = heapq.merge(
            (_QUERY_LINE_LEAD.match(line).end(),),
            (
                _QUERY_LINE_LEAD.match(line, bounds[k] + 1, bounds[k + 1]).end()
                for k in range(len(bounds) - 1)
            ),
            (_TRIM.match(line, m.end()).end() for m in _BACKTICK_RUN.finditer(line)),
        )
    out: list[str] = []
    last = 0
    previous = -1
    for pos in positions:
        if pos == previous:  # 合わせた列は昇順なので、同じ位置は並んで出る
            continue
        previous = pos
        if line.startswith(_INLINE_QUERY_PREFIXES, pos):
            out.append(line[last:pos])
            out.append("\\")
            last = pos
    out.append(line[last:])
    return "".join(out)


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
    """許した URL 以外の Markdown リンクと自動リンクをクリックできない文字にする。

    最後に neutralize_markdown をかけ直す(GH#377・GH#384)。リンクの直しは、接頭辞で始まるコード
    (`=` で始まる宛先をコードにしたものなど)や、新しいフェンスの行(行頭のリンクを外した後ろの
    並び)を作りうる。新しいフェンスの行は、ほかの組を信じる判定も変える。かけ直さないと、
    組み立てで直した本文が公開の直前の直し(neutralize_note)で変わる。neutralize_markdown は
    2 回かけても変わらないので、戻り値は公開の直前の直しで変わらない。
    """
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
    return neutralize_markdown("\n".join(result))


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
