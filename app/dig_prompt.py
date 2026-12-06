"""深掘りの LLM 入力と、その構造化ドラフト。"""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from app.analysis.profile import load_interest_profile
from app.config import Config
from app.dig import DigCandidate
from app.language import looks_japanese
from app.prompting import fill_template, load_writing_guide, sanitize, sanitize_body

# 解説とその直しには書き方の手引きを入れる(GH#381)。直しは解説の入力を含む。
_PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

PROMPT_VERSION = "dig-v003"  # 原文からの引用(quotes)を足した(GH#394)

# 自動選出(観点なし)の調査ブリーフ(設計 06 §4)
AUTO_BRIEF = "私の文脈(関心プロファイル)との接点を軸に、主張と根拠の強さを検証しながら読む"

# ドラフトの見出しとカードの表示が共有する上限
_CARD_TITLE_MAX = 200

_TWEET_QUOTES_MAX = 1  # X の投稿は必要最小限の抜粋だけ(本文非保持 = GH#2)

# ツイート URL(リンクなし 🔖 の canonical)。本文非保持ポリシー(GH#2)の対象判定
_TWEET_HOSTS = frozenset({"x.com", "twitter.com", "mobile.twitter.com"})


class DigQuote(BaseModel):
    """原文からの引用 1 件(GH#394)。

    欄の形だけを決め、中身の確かめ(本文にあるか・数・長さ)は _verified_quotes が行う。1 件の
    不備で解説のドラフト全体を捨てない(引用は上乗せ)ため、空の値もここでは通す。
    """

    original: str  # 本文の文を一字一句そのまま(本文にあるかを確かめる用)
    ja: str  # 日本語以外の元記事のときの和訳(カードとノートにはこれだけを載せる)。日本語なら空
    why: str  # なぜ気になるか・何の役に立つかの一言


class DigDraft(BaseModel):
    """解説ノート + カードの構造化出力(prompts/dig-v003.md)。"""

    title_ja: str = Field(min_length=1, max_length=_CARD_TITLE_MAX)
    writer_stance: str = Field(min_length=1)
    for_you: str = Field(min_length=1)
    for_world: str = Field(min_length=1)
    note_markdown: str = Field(min_length=1)
    # 欄が無い出力も通す(引用は 0 個でよい。直しの出力が欄ごと落としても、ドラフトは捨てない)
    quotes: list[DigQuote] = Field(default_factory=list)


def build_dig_prompt(
    config: Config, candidate: DigCandidate, source_note_name: str | None
) -> str:
    nonce = secrets.token_hex(4)
    template = (_PROMPTS_DIR / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
    profile = load_interest_profile(config.profile_path).body

    if candidate.angle:
        brief = (
            f"指定観点: {sanitize(candidate.angle, 500, nonce)}\n"
            "この観点への答えを最優先の問いとして読む。"
        )
    else:
        brief = f"観点指定なし(自動選出)。{AUTO_BRIEF}。"

    meta_lines = _item_meta_lines(candidate, nonce)
    if candidate.summary:
        meta_lines.append(f"- 既存分析の要約: {sanitize(candidate.summary, 300, nonce)}")
    body = _prompt_body(config, candidate, nonce)

    if source_note_name is not None:
        source_note_link = f"原文/対訳ノート `[[{source_note_name}]]` への wikilink"
    else:
        source_note_link = "原典 URL(原文/対訳ノートは無し)"
    if _is_tweet_url(candidate.canonical_url):
        quote_policy = (
            "引用の制約: この本文は X ポストであり、全文の再掲・長い引用をしない"
            "(必要最小限の抜粋のみ。保存ポリシー上の制約)。"
        )
    else:
        quote_policy = "引用は必要な範囲で可(出典を明示)。"
    # 原文からの引用(quotes)の規則(GH#394)。数と長さの上限は _verified_quotes でも守らせる
    if _is_tweet_url(candidate.canonical_url):
        quote_limit = (
            f"この本文は X ポストなので、選ぶのは {_TWEET_QUOTES_MAX} 個まで、ポストの一部の"
            "短い抜粋だけにする(全文や大半を写さない)。"
        )
    else:
        quote_limit = ""
    if _is_japanese_source(candidate):
        quote_ja_rule = "元記事は日本語なので、空文字にする(original をそのまま載せる)。"
    else:
        quote_ja_rule = (
            "original の日本語訳。カードとノートには和訳だけを載せるので、原文を読まなくても"
            "意味が通る自然な日本語にする。訳に推測を足さない。"
        )

    return fill_template(
        template,
        {
            "writing_guide": load_writing_guide(),  # 信頼される側(囲みの外。GH#381)
            "brief": brief,
            "interest_profile": profile,
            "meta": "\n".join(meta_lines),
            "body": body,
            "source_note_link": source_note_link,
            "quote_policy": quote_policy,
            "quote_limit": quote_limit,
            "quote_ja_rule": quote_ja_rule,
            "schema": json.dumps(DigDraft.model_json_schema(), ensure_ascii=False),
            "nonce": nonce,
        },
    )


def _item_meta_lines(candidate: DigCandidate, nonce: str) -> list[str]:
    return [
        f"- title: {sanitize(candidate.title, 300, nonce) or '(なし)'}",
        f"- author: {sanitize(candidate.author, 100, nonce) or '(不明)'}",
        f"- published_at: {sanitize(candidate.published_at, 30, nonce) or '(不明)'}",
        f"- url: {sanitize(candidate.canonical_url, 500, nonce)}",
    ]


def _prompt_body(config: Config, candidate: DigCandidate, nonce: str) -> str:
    """解説の生成とレビューに渡す本文(同じ切り詰め。書き手と査読者が同じ範囲を読む)。

    元の本文を先に切り詰めてから除去する。LLM に渡す範囲が元の本文の先頭 body_max_chars 字に
    決まり、引用の照合(_verified_quotes)が同じ範囲を元の本文で見られる(GH#394。除去してから
    切ると、除去で縮んだ分だけ範囲が元の本文の先へずれ、その量は除去の位置で変わる)。
    """
    body = candidate.body or ""
    limit = config.dig.body_max_chars
    if len(body) > limit:
        return sanitize_body(body[:limit], nonce) + "\n(…以降は長さ上限で切り詰め)"
    return sanitize_body(body, nonce)


def _is_tweet_url(url: str) -> bool:
    # canonical_url の正規化(01 §4)が www.x.com を x.com に寄せるのは GH#232 からで、
    # それより前の行は www つきのまま残るため、ここで剥がしてから判定する(www.x.com が
    # ポリシー判定をすり抜けて本文が恒久保存される穴。Codex P1)
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return host in _TWEET_HOSTS


def _is_japanese_source(candidate: DigCandidate) -> bool:
    """原文ノート(日本語)か対訳ノート(日本語以外)か(設計 06 §5.2)。

    documents.language は抽出で書いておらず(既存の行もすべて NULL)、NULL を日本語以外と
    扱うと日本語の記事まで対訳(LLM)に回る(GH#173)。値があればそれに従い、無ければ本文から
    判定する。
    """
    if candidate.language is not None:
        return candidate.language == "ja"
    return looks_japanese(candidate.body or "")
