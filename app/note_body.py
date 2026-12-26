"""ノートの本文と、code がその前後に付ける決まった文(GH#765)。

解説・対訳・調査のノートと、議論の返事を作る側と、外のアプリへ本文だけを渡す側
(app/reader_list.py)が、同じ文を使う。片方だけが変わって、枠が本文に残ることを防ぐ。DB に
残した文からも除くので、決まった文を変えるときは、前の文も除けるようにする。LLM 層を読み込まない。

本文の中の記法(折りたたみ・ノートへのリンクなど)は変えない。何が残るかは設計 07 §10。
"""

from __future__ import annotations

import re

# 先頭の frontmatter(app.export.obsidian.render_frontmatter の出力。値の中の改行の後ろは字下げされる
# ので、最初の `\n---\n` が終わり)
_FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)

# 解説のノートの末尾。この下に本人が書き、take が足される
EXPLAINER_TAIL = "\n---\n\n(この下は手書きメモ・take 領域)\n"
# 対訳のノートの先頭の案内(1 行)の始まり
BILINGUAL_LEAD = "> [!info] 全訳(私的利用)。"
# 許していないリンクを見分けきれず、`[` を全部崩した対訳(neutralize_untrusted_links)での形
_BILINGUAL_LEADS = (BILINGUAL_LEAD, BILINGUAL_LEAD.replace("[", "&#91;"))
# 対訳のノートの名前(deepdive._dig_one)。日本語の記事では、同じ位置が「原文」になる
_BILINGUAL_NOTE_NAME = re.compile(r"\d+-\d+-対訳-")
# 調査のノートの材料の節。題は投稿の文でありうるので、ここから後ろは外へ渡さない
MATERIALS_HEADING = "## 材料"
_MATERIALS = re.compile(rf"^{re.escape(MATERIALS_HEADING)}$", re.M)

# 議論(GH#407)の返事の末尾に付ける、Telegram の操作の案内(LLM の出力ではない)
DISCUSSION_FOOTER = (
    "\n\n💬 続けるときはこの返事にリプライ、終えるときは「まとめて」と送ってください"
)


def is_bilingual_note(name: str | None) -> bool:
    """深掘りの source_note_name が対訳のノートか。False は、日本語の記事の原文か、ノート無し。"""
    return _BILINGUAL_NOTE_NAME.match(name or "") is not None


def split_frontmatter(content: str) -> tuple[str, str]:
    """ノートを、先頭の frontmatter と本文に分ける。frontmatter が無ければ ("", 全体)。"""
    m = _FRONT_MATTER.match(content)
    head = m[0] if m else ""
    return head, content[len(head) :]


def explainer_body(content: str) -> str:
    """解説の本文(LLM の本文、原文からの引用、レビューの記録)。"""
    return split_frontmatter(content)[1].removesuffix(EXPLAINER_TAIL).strip("\n")


def bilingual_body(content: str) -> str:
    """対訳の本文(訳文と、原文の折りたたみ)。"""
    body = split_frontmatter(content)[1].strip("\n")
    if body.startswith(_BILINGUAL_LEADS):
        body = body.partition("\n")[2].strip("\n")
    return body


def investigation_body(content: str) -> str | None:
    """調査の本文のうち、材料の節より前。

    節が見つからなければ None。どこから材料の題が始まるのか分からない文は渡さない。
    """
    body = split_frontmatter(content)[1]
    m = _MATERIALS.search(body)
    return body[: m.start()].strip("\n") if m else None
