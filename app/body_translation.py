"""本文の対訳を作る(GH#105・GH#708。設計 06 §5.2)。

深掘り(app.deepdive。ノートの対訳とカードの 🇯🇵 和訳)と、記事の和訳(app.item_translation)が使う。
LLM には段落の番号と訳文だけを返させ、原文の折りたたみは入力の段落から作る。
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from pydantic import BaseModel, Field, model_validator

from app.analysis.llm import LLMEngine, complete_with_retry
from app.config import Config
from app.delivery.telegram import TRANSLATION_TRUNCATED_NOTE
from app.prompting import fill_template, sanitize_body

TRANSLATE_PROMPT_VERSION = "dig-translate-v002"
_PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

# 対訳は 1 チャンクずつ生成する(1 呼び出しの出力を有界に保つ。段落境界で分割)。
# 出力は原文の再掲(callout の引用記法つき)と訳文の両方を含み、入力のチャンクに訳文の分が
# 足される。どのチャンクもこの上限を超えないようにして出力の量を抑える(超える段落は追加で
# 分ける。GH#237)
_TRANSLATE_CHUNK_CHARS = 6_000
# 上限を超える段落を分ける境界(粗い順。GH#237): 改行 → 文の終わり → 語の切れ目(空白)。
# どれでも上限に収まらない片は文字数で切る。境界の字は前の片の末尾に残す
_OVERSIZED_BOUNDARIES = (
    re.compile(r"\n"),
    re.compile(r"[。．！？]+[」』）)]*|[.!?]+[\"'”’)\]]*\s+"),
    re.compile(r"\s+"),
)
# 対訳の effort は low 固定(翻訳は推論負荷が低く、時間コストだけが増える)
_TRANSLATE_EFFORT = "low"


class TranslationSection(BaseModel):
    """対訳の 1 節(prompts/dig-translate-v002.md)。原文は返させず、段落の番号と訳文だけ(GH#708)。"""

    paragraphs: list[int] = Field(min_length=1)  # 節に入る原文の段落の番号(1 始まり)
    heading: str = Field(max_length=200)  # 節の見出しの訳(無ければ空文字)
    translation: str  # 節の訳文(原文は書き写さない。見出しだけの節では空文字)

    @model_validator(mode="after")
    def _heading_or_translation(self) -> TranslationSection:
        # 見出しだけの節(チャンクの境目で見出しの段落が 1 つだけ残ったときなど)は許し、
        # 見出しも訳文も空白だけの節は許さない
        if not self.heading.strip() and not self.translation.strip():
            raise ValueError("見出しか訳文のどちらかが要る")
        return self


class TranslationChunk(BaseModel):
    """対訳チャンクの構造化出力(prompts/dig-translate-v002.md)。"""

    sections: list[TranslationSection] = Field(min_length=1)


class TranslatedBody(NamedTuple):
    """対訳の生成結果。markdown はノートに書く対訳(原文の折りたたみを含む)、japanese は原文の
    折りたたみを除いた訳文で、カードの 🇯🇵 和訳で送る(GH#708。訳文が無ければ空)。"""

    markdown: str
    japanese: str


def translate_body(
    config: Config, engine_factory: Callable[[str], LLMEngine], body: str
) -> TranslatedBody:
    """本文を段落境界(上限を超える段落は改行・文の境界など)でチャンク化し、対訳 markdown を
    順に生成して連結する。LLM には段落の番号と訳文だけを返させ、原文の折りたたみは入力から
    作る(GH#708)。訳文だけの文(カードの 🇯🇵 和訳)も同じ結果から作る。"""
    engine = engine_factory(_TRANSLATE_EFFORT)
    truncated = len(body) > config.dig.translation_max_chars
    if truncated:
        body = body[: config.dig.translation_max_chars]
    chunks = _split_paragraphs(body, _TRANSLATE_CHUNK_CHARS)
    template = (_PROMPTS_DIR / f"{TRANSLATE_PROMPT_VERSION}.md").read_text(encoding="utf-8")
    parts: list[str] = []
    japanese: list[str] = []
    for index, chunk in enumerate(chunks, start=1):
        nonce = secrets.token_hex(4)
        units, joiner = _source_units(chunk)
        prompt = fill_template(
            template,
            {
                "part": f"{index}/{len(chunks)}",
                "chunk": "\n\n".join(
                    f"[P{number}] {sanitize_body(unit, nonce)}"
                    for number, unit in enumerate(units, start=1)
                ),
                "schema": json.dumps(TranslationChunk.model_json_schema(), ensure_ascii=False),
                "nonce": nonce,
            },
        )
        result = complete_with_retry(
            engine, prompt, TranslationChunk, timeout_s=config.dig.timeout_s
        )
        markdown, text = _translation_chunk_markdown(units, joiner, result, index, len(chunks))
        parts.append(markdown)
        if text:
            japanese.append(text)
    markdown = "\n\n".join(parts)
    if truncated:
        markdown += f"\n\n{_TRANSLATION_TRUNCATED}\n"
        if japanese:  # 訳文が無ければ和訳も無い(注記だけを送らない)
            japanese.append(TRANSLATION_TRUNCATED_NOTE)
    return TranslatedBody(markdown, "\n\n".join(japanese))


# 対訳を長さの上限で打ち切ったときの注記(ノートの callout)。和訳で送るときの文は
# TRANSLATION_TRUNCATED_NOTE(送るときに最後の 1 通に必ず載せる。GH#708)。原文の折りたたみの
# 見出しは _TRANSLATION_SOURCE_CALLOUT
_TRANSLATION_TRUNCATED = "> [!warning] 長さ上限により以降の対訳は打ち切り(原典 URL を参照)"
_TRANSLATION_SOURCE_CALLOUT = "> [!quote]- 原文(英語)"


def _source_units(chunk: str) -> tuple[list[str], str]:
    """対訳の入力チャンクを、番号を付けて LLM に渡す段落に分ける。段落と、折りたたみに戻すときの
    つなぎ(空行か改行)を返す。空行の無い本文(抽出本文に多い。GH#237)は行ごとに分ける。"""
    units = [unit.strip("\n") for unit in re.split(r"\n[ \t]*\n", chunk) if unit.strip()]
    joiner = "\n\n"
    if len(units) == 1 and "\n" in units[0]:
        units = [line for line in units[0].split("\n") if line.strip()]
        joiner = "\n"
    return (units or [chunk]), joiner


def _source_callout(texts: list[str], joiner: str) -> str:
    """原文の折りたたみ(入力の段落から作る。LLM の出力は使わない)。"""
    return f"{_TRANSLATION_SOURCE_CALLOUT}\n" + "\n".join(
        f"> {line}" for line in joiner.join(texts).split("\n")
    )


def _translation_chunk_markdown(
    units: list[str], joiner: str, result: TranslationChunk, index: int, total: int
) -> tuple[str, str]:
    """1 チャンクの対訳 markdown(ノート)と、訳文だけの文(カードの 🇯🇵 和訳)を作る(GH#708)。

    節ごとに「見出しの訳 → その節の原文の折りたたみ → 訳文」を並べる(設計 06 §5.2 の形)。原文は
    入力の段落から作り、LLM に書き写させない。節の段落の番号が、全段落をちょうど 1 回ずつ順に
    並べたものでなければ(抜け・重なり・順序の乱れ)、原文の折りたたみをチャンクの頭に 1 つに
    まとめ、その後に訳文を並べる(原文は欠けず、訳文と混ざらない)。
    """
    sections = [
        (" ".join(section.heading.split()), section.translation.strip(), section.paragraphs)
        for section in result.sections
    ]
    japanese = "\n\n".join(
        part
        for heading, text, _ in sections
        for part in (f"## {heading}" if heading else "", text)
        if part
    )
    order = [number for _, _, numbers in sections for number in numbers]
    if order != list(range(1, len(units) + 1)):
        logging.getLogger("intel").info(
            "対訳の段落の番号が原文と合わないので、原文の折りたたみを 1 つにまとめた: chunk=%d/%d",
            index,
            total,
            extra={"stage": "dig"},
        )
        return f"{_source_callout(units, joiner)}\n\n{japanese}", japanese
    parts = []
    for heading, text, numbers in sections:
        source = _source_callout([units[number - 1] for number in numbers], joiner)
        parts.append(
            "\n\n".join(part for part in (f"## {heading}" if heading else "", source, text) if part)
        )
    return "\n\n".join(parts), japanese


def _split_paragraphs(text: str, chunk_chars: int) -> list[str]:
    """空行(段落)境界で貪欲にまとめる。

    上限を超える段落は前後の段落とまとめず、改行・文の境界などで上限以内に分ける(GH#237。
    抽出本文は空行を持たないことが多く、本文全体が 1 段落になりうる)。
    """
    paragraphs = re.split(r"\n\s*\n", text)
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        if len(paragraph) > chunk_chars:
            if current.strip():
                chunks.append(current)
            current = ""
            parts = _split_oversized(paragraph, chunk_chars)
            chunks.extend(part for part in parts if part.strip())  # 空白だけの片は送らない
            continue
        if current and len(current) + len(paragraph) + 2 > chunk_chars:
            chunks.append(current)
            current = paragraph
        else:
            current = f"{current}\n\n{paragraph}" if current else paragraph
    if current.strip():
        chunks.append(current)
    return chunks or [text]


def _split_oversized(text: str, chunk_chars: int, level: int = 0) -> list[str]:
    """上限を超える段落を粗い境界から順に分け、上限以内の片に貪欲にまとめる(GH#237)。

    片をつなぐと元の段落に戻る(境界の字は前の片の末尾に残す)。どの境界でも上限に
    収まらない片は文字数で切る。
    """
    if len(text) <= chunk_chars:
        return [text]
    if level == len(_OVERSIZED_BOUNDARIES):
        return [text[i : i + chunk_chars] for i in range(0, len(text), chunk_chars)]
    cuts = [m.end() for m in _OVERSIZED_BOUNDARIES[level].finditer(text)]
    starts = [0, *cuts]
    ends = [*cuts, len(text)]
    chunks: list[str] = []
    current = ""
    for start, end in zip(starts, ends, strict=True):
        if end == start:  # 末尾が境界の字で終わるときの空の片
            continue
        for part in _split_oversized(text[start:end], chunk_chars, level + 1):
            if current and len(current) + len(part) > chunk_chars:
                chunks.append(current)
                current = part
            else:
                current += part
    if current:
        chunks.append(current)
    return chunks
