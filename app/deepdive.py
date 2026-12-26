"""朝の調査段 — 深掘りドラフト生成 + DeepDive ノート + 概要カード(GH#105 / 設計 06 §3〜5)。

実行主体 = 使い捨て `codex exec`(設計 06 §4・§8 の実装時決定):
- 調査段は非対話のドラフト生成であり、analyze 段と同じ隔離レール(network 遮断・
  CODEX_HOME deny-read・書込遮断。Issue #54)をそのまま使う。LLM にはツールを一切
  持たせず、材料(DB の抽出本文)はプロンプトで渡し、vault への書込
  (`SignalForge/DeepDive/` 限定)と Telegram 送信は本モジュール(Python)が行う。
  PROPOSAL §フェーズ2境界の安全条件(read-only 基本・書込先限定・自動実行アクション
  禁止・untrusted 本文起点の実行はツール制限)を構造的に満たす
- app-server は非対話バッチでは利点(会話管理・ツール呼び出し)が使われず、常駐化は
  使い捨て CODEX_HOME の前提を壊す(memories 持ち越し = injection 持続経路)ため不採用

実行制御(設計 06 §3):
- 1 日上限 = config `[dig].daily_cap`(JST 暦日。同日再実行は残枠のみ = 冪等)
- 優先順位: ①リプライ指定(requested_at 新しい順)②自動キューの新しい順 ③その日に配信した
  digest の上位(①②で上限に足りない分だけ。GH#349)。③ はキューに積まずに選び、生成物の記帳と
  同じトランザクションで source = 'digest'・status = 'done' の行を足す
- 材料不足(本文抽出なし・短すぎ)は、自動選出なら skip(未消化一覧には残る)、
  リプライ指定なら段の失敗として loud に報告する(明示依頼を黙って放置しない)。報告は 1 回に
  して指定を外す(朝の深掘りは本文を取り直さないので、毎朝の失敗を続けない。リンク先から
  取り直せる記事は、今すぐの依頼 = 下の `intel dig-now` で掘れる。GH#197・GH#446)。外すのは
  朝バッチが失敗の通知を送れた後(release_material_request。GH#337)
- 同じ台帳を使う実行(朝バッチの dig 段と `intel dig`)は 1 つずつ。候補の選定から公開・送信までを
  ロックで囲み、後から来た方は待たずに何もしない(朝バッチを止めない。GH#196)
- 上限に達していないのに ①〜③ のどれからも選べず、カードも届かない朝は、段の終わりに理由を
  1 通で知らせる(_notify_no_candidates。失敗の通知とは別で、段の失敗にしない。GH#349)
- 今すぐの依頼(GH#388): 未消化一覧のボタンで受け付けた依頼を、poller が起動する
  `intel dig-now`(run_dig_now)が同じ台帳とロックで作る。朝の 1 日の上限には数えない

別系統の AI のレビュー(GH#153。config `[dig].review`): ドラフトを Claude API が元記事と
照らしてレビューし、指摘があれば書き手が 1 回だけ直す(直したあとの再レビューはしない)。
レビューは品質の上乗せなので、失敗しても深掘りは止めない(未レビューのまま届け、ノートと
カードに明示する)。費用は台帳に残し、月(UTC の暦月。doctor #9 の当月と同じ)の上限額に達したら
その月はレビューを省く。Codex が失敗してドラフトを予備の Claude(app/analysis/fallback.py)が
書いた回は、レビュー役と同じ系統で別の AI のレビューにならないので省き、ノートとカードに明示する
(GH#180)。

障害の局所化: item 単位で隔離し、1 件の失敗で他の件・他の段を止めない。失敗が
あれば段としては失敗にする(#74 と同じ「進めるものは進め、止まったことは通知」)。
中断耐性は dig_results(migration 010)への write-ahead で作る: LLM 生成物
(ノート本文・カード文)を先に台帳へ記帳し、ファイル公開(published_at)→
カード送信(message_id)を台帳から再開する。どこで中断しても再実行は同一生成物の
続きだけを行い、ノートとカードの生成元が食い違わない。既存ノートは上書きしない
(_publish_note。公開済みノートに書かれた take を守る)。

ノートの本文(LLM の解説・対訳と、抽出本文の保全コピー)は untrusted なので、外部の画像の
埋め込みをリンクに変え、生の HTML を escape してから台帳に記帳する(開いただけで外部を読みに
行かない。GH#377。app/export/neutralize.py)。公開の直前にも同じ直しをかける(直しより前に記帳
した未公開の本文のため)。frontmatter は YAML シリアライザが作るので対象外。
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Literal, NamedTuple

from pydantic import BaseModel, Field, field_validator, model_validator

from app.analysis.llm import (
    DEFAULT_TIMEOUT_S,
    AnthropicApiEngine,
    LLMEngine,
    LLMError,
    complete_with_retry,
)
from app.config import Config
from app.delivery.state import get_state, set_state
from app.delivery.surveys import has_dig_backlog_message, pending_dig_items
from app.delivery.telegram import (
    TRANSLATION_TRUNCATED_NOTE,
    TelegramApi,
    escape_and_truncate,
    escape_text,
)
from app.dig import (
    DigCandidate,
    claim_now_request,
    close_now_request,
    dug_on,
    has_material,
    has_now_requests,
    has_unsent_cards,
    interrupted_now_requests,
    next_morning_plan,
    refetchable,
    save_refetched_document,
    select_from_queue,
)
from app.dig_prompt import (
    _CARD_TITLE_MAX,
    _PROMPTS_DIR,
    _TWEET_QUOTES_MAX,
    AUTO_BRIEF,
    DigDraft,
    DigQuote,
    _is_japanese_source,
    _item_meta_lines,
    _prompt_body,
    build_dig_prompt,
)
from app.dig_prompt import (
    PROMPT_VERSION as PROMPT_VERSION,
)
from app.dig_publish import (
    DEEPDIVE_FOLDER,
    DigError,
    _db_file,
    _publish_pending_notes,
    _send_pending_cards,
)
from app.dig_publish import (
    _PublishLock as _PublishLock,
)
from app.export.neutralize import neutralize_markdown, neutralize_untrusted_links, source_urls
from app.export.obsidian import FORBIDDEN_IN_SLUG, render_frontmatter
from app.http import HttpClient
from app.investigate import FAILED_NOTICE as _INVESTIGATE_FAILED
from app.investigate import NO_MATERIAL_NOTICE as _INVESTIGATE_NO_MATERIAL
from app.investigate import UNSAVED_NOTICE as _INVESTIGATE_UNSAVED
from app.investigate import (
    NoMaterialError,
    XRead,
    claim_investigation,
    gather_materials,
    generate_investigation,
    interrupted_investigations,
    plan_search,
    record_generated,
    search_news,
    search_x,
)
from app.investigate import close_failed as close_investigation_failed
from app.investigate_ledger import has_unsent_investigations
from app.jst import today_jst
from app.language import detect_language, has_kana
from app.normalize import is_x_url
from app.note_body import BILINGUAL_LEAD, EXPLAINER_TAIL
from app.prompting import fill_template, sanitize, sanitize_body
from app.vault_guard import VaultGuard
from app.withdrawals import is_withdrawn_url

TRANSLATE_PROMPT_VERSION = "dig-translate-v002"
# レビューには手引きを入れない(GH#381)。元記事との食い違いだけを見る役で、文の書き方を指摘の
# 対象にしない(手引きを渡すと、書き方の好みが事実の指摘に混ざりうる)
# 別系統の AI のレビュー(GH#153)。v002 は引用の一言を指摘しないものに足した(GH#394)
REVIEW_PROMPT_VERSION = "dig-review-v002"
REVISE_PROMPT_VERSION = "dig-revise-v002"  # 指摘を受けて書き手が 1 回直す


# 調査段の実行を 1 つに絞るロック(GH#196)。DB の隣の `<DB>.dig.lock`(migrate.lock・
# deliver.lock と同じ名付け)。公開のロックはこの中で取る(入れ子の順はこの 1 通り)
_DIG_LOCK_SUFFIX = ".dig.lock"
# `intel dig-now` を 1 つに絞るロック(GH#388)。プロセスの間ずっと持つ。この中で、作り始めた印の
# 残った依頼を「前の実行が途中で止まった」と見分ける。dig.lock とは別で、生成の間は dig.lock を
# 持たない(朝バッチの dig 段を止めない)
_DIG_NOW_LOCK_SUFFIX = ".dig-now.lock"
# 朝の dig 段と `intel dig` が、`intel dig-now` の短い取り出し・公開・送信の間の dig.lock を
# 待つ上限と確かめる間隔(GH#388)。dig-now は生成の間は dig.lock を持たないので、ふつうは数秒で取れる
_DIG_NOW_YIELD_WAIT_S = 120.0
_DIG_LOCK_POLL_S = 0.5

_REQUESTED_NONE = "(観点指定なし:ブックマーク自動キューからの深掘り)"
_REQUESTED_DIGEST = "(観点指定なし:今日の digest の上位からの深掘り)"  # 設計 06 §3 の ③
_REQUESTED_NOW = "(観点指定なし:今すぐの依頼からの深掘り)"  # GH#388

# 候補の無い朝の知らせ(設計 06 §3。GH#349)。固定の文言だけで、外部由来の本文を入れない。
# 印は telegram_state の日付キー(送れた日の JST 暦日。失敗の通知の印と同じ流儀)
STATE_NO_CANDIDATE_NOTIFIED = "dig_no_candidate_notified_date"
_NO_CANDIDATE_NONE = (
    "🔎 今朝の深掘りはありません。キューにも今日のダイジェストにも、掘れる候補がありませんでした"
)
_NO_CANDIDATE_NO_DIGEST = (
    "🔎 今朝の深掘りはありません。今日のダイジェストが配信されていないため、"
    "上位から選べませんでした"
)
_NO_CANDIDATE_GUIDE = "今夜の一覧が届いたら、そのリプライで指定できます"
_NO_CANDIDATE_NO_LIST_GUIDE = (
    "朝のダイジェストの ⚡ で今すぐ深掘りできます。"
    "🔖 を付けた記事は夜の一覧に載り、リプライで指定できます"
)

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

# カード各欄の上限(合計が Telegram 4096 字を構造的に超えないための予算)。引用(GH#394)の分は
# 2 方面の欄から回した(2026-11 の実物のカードは最大 613 字で、欄の上限は異常な出力を切る安全網)
_CARD_STANCE_MAX = 300
_CARD_FOR_YOU_MAX = 1000
_CARD_FOR_WORLD_MAX = 800
_CARD_QUOTE_MAX = 200
_CARD_QUOTE_WHY_MAX = 100

# 原文からの引用(GH#394)。数の上限と、照合を通す長さの下限(短すぎる写しは、どの本文にも
# 含まれやすく、本文にある文の確かめにならない。照合の形の、空白を除いた字数)
QUOTES_MAX = 3
_QUOTE_MIN_CHARS = 10
_NOTE_QUOTE_MAX = 400  # ノートに出す 1 件の上限(LLM 出力を有界に保つ)
_NOTE_QUOTE_WHY_MAX = 200
# 写しの照合で同じ字とみなすもの。意味の変わらない違いだけに限る(全角の英数字と記号・全角の
# 空白・曲がった引用符。LLM が写すときに変えることがある)。NFKC は使わない: 上付きの数字(10⁶ →
# 106)や丸数字のように意味の違う字までそろえ、載せる写しの側の誤りを通すため
_QUOTE_MATCH_TRANSLATION = str.maketrans(
    {chr(code): chr(code - 0xFEE0) for code in range(0xFF01, 0xFF5F)}
    | {"\u3000": " ", "‘": "'", "’": "'", "“": '"', "”": '"'}
)
# ノートの `## 原文から` を前に置く見出し(先に見つかったもの。プロンプトの節の構成の 4 と 7)
_NOTE_QUOTES_BEFORE = (re.compile(r"^## 根拠の強さ", re.M), re.compile(r"^## ソース", re.M))
# CommonMark が backslash で escape できる ASCII の記号(!"#$%&'()*+,-./:;<=>?@[\]^_`{|}~)
_MARKDOWN_PUNCTUATION = re.compile(r"([!-/:-@\[-`{-~])")
# 写しの全体を囲む引用符の組(LLM が付けがちな括弧。写しのままで本文に無いときだけ 1 組を外して
# 照合し直す。片側だけを外すと「検索」よりも… の「 のように、本文の字を削った形で載る)
_QUOTE_WRAPPERS = (("「", "」"), ("『", "』"), ("“", "”"), ("‘", "’"), ('"', '"'), ("'", "'"))
# 照合の形で空白を外す、日本語の字の隣(和文の折り返しの改行が空白になったもの)。英単語の間の
# 空白は残す(外すと now here と nowhere のように、意味の違う文が一致する)
_CJK_CHAR = r"[\u3000-\u303f\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uff00-\uffef]"
_CJK_CHAR_RE = re.compile(_CJK_CHAR)
_SPACE_NEXT_TO_CJK = re.compile(rf"(?<={_CJK_CHAR}) | (?={_CJK_CHAR})")

# レビューの指摘の上限件数と、ノート・カードに出す各欄の上限(LLM 出力を有界に保つ)
REVIEW_MAX_FINDINGS = 8
_FINDING_LOCATION_MAX = 120
_FINDING_TEXT_MAX = 300
_REVIEW_KIND_LABELS = {
    "unsupported": "元記事に無い",
    "misread": "読み違い",
    "overstated": "言い過ぎ",
    "omission": "抜け",
}
_REVIEW_SEVERITY_MARKS = {"must": "🔴", "should": "🟡"}
# レビュー役のエンジン(run.py / cli.py が create_anthropic_engine で作る Claude API)。ドラフトを
# 同じエンジン(予備の Claude)が書いた回はレビューを省き、この文言を出す(GH#180。固定の文言)
_REVIEWER_ENGINE = AnthropicApiEngine.name
_SAME_FAMILY_NOTICE = "別の AI のレビューなし(下書きが予備の Claude のため)"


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


class ReviewFinding(BaseModel):
    """レビューの指摘 1 件(prompts/dig-review-v001.md)。長さはノート・カードに出すときに切る。"""

    kind: Literal["unsupported", "misread", "overstated", "omission"]
    severity: Literal["must", "should"]
    location: str = Field(min_length=1)
    problem: str = Field(min_length=1)
    fix: str = Field(min_length=1)

    @field_validator("kind", "severity", mode="before")
    @classmethod
    def _normalize_case(cls, value: object) -> object:
        # 列挙値の大文字・小文字の揺れで、課金済みのレビュー全体を捨てない
        return value.strip().lower() if isinstance(value, str) else value


class DigReview(BaseModel):
    """レビューの構造化出力。誤りが無ければ findings は空。"""

    findings: list[ReviewFinding]


@dataclass(frozen=True)
class ReviewOutcome:
    """1 件のレビューの結果(dig_results の review_* 列に記帳する)。"""

    status: str  # clean / revised / revise_failed / failed / skipped(migration 017)
    model: str = ""
    findings: tuple[ReviewFinding, ...] = ()
    cost_usd: float = 0.0
    # skipped のうち、ドラフトを書いたエンジンがレビュー役と同じ(予備の Claude)なので省いた回
    # (GH#180)。台帳の状態は月の上限で省いた回と同じ skipped(migration 017 の CHECK のまま)
    same_family: bool = False


def run_dig_stage(
    conn: sqlite3.Connection,
    config: Config,
    engine_factory: Callable[[str], LLMEngine],  # effort → engine
    api: TelegramApi | None,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    # JST の YYYY-MM-DD(テスト注入用)。上限・同日判定・記帳の dig_date に使う
    today: str | None = None,
    # 別系統の AI のレビュー役(GH#153)。None = レビューしない(config `[dig].review` が off)
    review_engine_factory: Callable[[], LLMEngine] | None = None,
    # ノートの公開の vault へのアクセスの時間の上限(GH#234。None = 既定の上限。テスト注入用)
    vault: VaultGuard | None = None,
) -> bool:
    """調査段の本体。生成(台帳へ write-ahead)→ 未公開ノート書出 → 未送信カード送信。

    3 段はそれぞれ台帳(dig_results)から再開可能で、どこで中断しても再実行は
    同一生成物の続きだけを行う(LLM 再呼び出し・生成物の食い違いを起こさない)。

    候補の選定から公開・送信までは、同じ台帳を使う実行どうしで 1 つに絞る(GH#196)。
    別の実行が進めている間に来たら、待たずに何もしないで False を返す(段の失敗にはしない)。
    重なると、両方が同じ候補を選んで生成し、1 日上限を超え、カードが重複するため。待たない
    のは、生成が分オーダーで続き、朝バッチの purge・backup を遅らせるため(先の実行が同じ
    台帳から生成・公開・送信を終えるので、何もしなくても取りこぼさない)。
    例外は `intel dig-now`(GH#388)が短く持っているときで、取れるまで待つ(_stage_dig_lock)。
    dig-now は朝の候補を選ばないので、何もしないとその日の朝の深掘りが届かない。上限まで待っても
    取れなければ段の失敗にして知らせる。
    """
    with _stage_dig_lock(conn) as lock:
        if lock == "dig_now":
            # 今すぐの深掘りが dig.lock を放さなかった。何もしないと、その日の朝の深掘りが届かない
            raise DigError(
                "今すぐの深掘り(intel dig-now)が調査段のロックを放さなかったので、深掘りを"
                "行わなかった(intel dig で再実行)"
            )
        if lock == "busy":
            logger.warning(
                "dig: 別の実行(朝バッチか intel dig)が調査段を進めているので、この実行では"
                "何もしない(生成・公開・送信はその実行が行う)",
                extra={"run_id": run_id, "stage": "dig"},
            )
            return False
        _run_dig_stage_locked(
            conn,
            config,
            engine_factory,
            api,
            logger,
            run_id,
            today,
            review_engine_factory,
            vault,
        )
    return True


def _run_dig_stage_locked(
    conn: sqlite3.Connection,
    config: Config,
    engine_factory: Callable[[str], LLMEngine],
    api: TelegramApi | None,
    logger: logging.Logger,
    run_id: str | None,
    today: str | None,
    review_engine_factory: Callable[[], LLMEngine] | None,
    vault: VaultGuard | None,
) -> None:
    """run_dig_stage の本体(_dig_lock の中で呼ぶ)。"""
    # 段の初めの実時計の暦日。候補の無い朝の知らせの印を、送れた日へ進めるのに使う(GH#349)。
    # 注入しないときの day も同じ値にする(別々に読むと、その間に 0 時を越えて食い違う)
    started_on = today_jst()
    day = today or started_on
    remaining = config.dig.daily_cap - _digs_on(conn, day)
    failures: list[str] = []
    material_requests: list[DigCandidate] = []
    selected: list[DigCandidate] = []

    if remaining > 0:
        selected, skipped_requested = _select_candidates(conn, config, remaining, day)
        # 材料不足の指定は、ここでは外さない。失敗の通知を送れた後に朝バッチが外す(GH#337)
        material_requests = skipped_requested
        failures.extend(
            f"item {candidate.item_id}: リプライ指定だが本文の抽出材料がない"
            "(失敗の通知を送った後に指定を外す)"
            for candidate in skipped_requested
        )
        for candidate in selected:
            try:
                _dig_one(
                    conn,
                    config,
                    engine_factory,
                    review_engine_factory,
                    candidate,
                    day,
                    logger,
                    run_id,
                )
            except Exception as e:
                # item 単位の隔離。ただし黙らせない(段の失敗に集約 → 失敗通知)
                logger.error(
                    f"deepdive 生成失敗 item={candidate.item_id}: {type(e).__name__}: {e}",
                    extra={"run_id": run_id, "stage": "dig", "item_id": candidate.item_id},
                    exc_info=True,
                )
                failures.append(f"item {candidate.item_id}: {type(e).__name__}")
                if isinstance(e, _ReviewLedgerError):
                    break  # 未記帳の費用があるため、この実行では次のレビューを判定しない
    else:
        logger.info(
            "dig: 本日の上限に到達済み(生成なし)",
            extra={"run_id": run_id, "stage": "dig"},
        )

    # 候補の無い朝(GH#349)。中断した分(未公開・未送信の行)を再開する実行は、送れたかに
    # かかわらず知らせない(届いたカードの直後に「深掘りはありません」と言わない。送れなければ
    # 失敗の通知で知らせ、次の実行が送る。設計 06 §3)。再開の前に台帳を見る。今すぐの依頼を
    # 作っている途中(か、これから作る)ときも、その後にカードが届くので知らせない(GH#388)
    no_candidates = (
        api is not None
        and remaining > 0
        and not selected
        and not has_unsent_cards(conn)
        and not has_now_requests(conn)
    )

    # 未公開ノートの書出(過去の中断分を含む)
    failures.extend(_publish_pending_notes(conn, config, logger, run_id, vault or VaultGuard()))

    # 未送信カード(過去の中断分を含む)の送信。Telegram 未設定なら台帳に残す
    if api is not None:
        failures.extend(_send_pending_cards(conn, config, api, logger, run_id))
    else:
        pending = conn.execute(
            "SELECT count(*) AS n FROM dig_results WHERE message_id IS NULL"
        ).fetchone()["n"]
        if pending:
            logger.warning(
                f"Telegram 未設定のため概要カード {pending} 件は未送信のまま",
                extra={"run_id": run_id, "stage": "dig"},
            )

    # 候補の無い朝の知らせ(GH#349)。材料不足のリプライ指定で段が失敗する朝も、先に送る
    # (失敗の通知とこの知らせの両方が届く。設計 06 §3)
    if no_candidates and api is not None:
        _notify_no_candidates(conn, config, api, logger, run_id, day, started_on)

    if failures:
        raise DigError(
            f"調査段で {len(failures)} 件失敗: " + " / ".join(failures),
            material_requests=material_requests,
        )


def run_dig_now(
    conn: sqlite3.Connection,
    config: Config,
    engine_factory: Callable[[str], LLMEngine],  # effort → engine
    api: TelegramApi | None,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    review_engine_factory: Callable[[], LLMEngine] | None = None,
    vault: VaultGuard | None = None,
    http: HttpClient | None = None,
    x_read: XRead | None = None,
) -> bool:
    """今すぐの依頼(GH#388。設計 06 §3)を受け付けた順に 1 件ずつ作り、ノートの公開とカードの
    送信まで進める。poller が起動する `intel dig-now` が呼ぶ。依頼を作り切ったら True、別の実行に
    阻まれて依頼を残したら False(poller の見回りが後で起動し直す)。

    http は出来事の調査の報道の検索(None なら作る)、x_read は X の反応の検索(None = X を読まない。
    合成点が X の設定とキーを見て渡す。GH#415)。

    朝の調査段と同じ台帳を使い、作った分は朝の 1 日の上限に数えない(dig_results.on_demand)。
    - 実行どうし: `intel dig-now` は自分のロック(`<DB>.dig-now.lock`)で 1 つにする。調査段の
      ロック(dig.lock)は、依頼を取り出す間と、公開・送信の間だけ持ち、生成の間は持たない。
      朝バッチの dig 段がその間に始まっても止めずに済み、朝の選定は取り出した依頼を選ばない
      (app.dig.select_from_queue)。dig.lock が取れなければ、取り出しはこの実行では止めて
      False を返し、公開・送信は dig.lock を持つ実行(朝バッチなど)か、次の実行に任せる
    - 1 回押して 1 回だけ作る。取り出すときに作り始めた印を付け、印の残った依頼(前の実行が
      途中で止まった)は作り直さずに明朝の深掘りへ回して知らせる(LLM を繰り返し呼ばない)
    - 作れなかった依頼(LLM の失敗など)も、明朝の深掘りの ① へ回して知らせ、段の失敗にする
    - 今日もう掘った item は作らずに閉じる(同じ日に 2 回は掘らない。朝の生成中に押されたときの
      取りこぼしで、カードは朝の分が届いている)。本文が消えていたら閉じて知らせる
    - 1 件ごとに公開と送信まで進め、次の依頼で前のカードを待たせない。中断した分(未公開の
      ノート・未送信のカード。朝の分を含む)は、朝の調査段と同じく台帳から再開する
    - 作り終えてノートを保存できなければ、その件を 1 回だけ知らせる(GH#730。_publish_and_send)
    """
    with _db_side_lock(conn, _DIG_NOW_LOCK_SUFFIX) as acquired:
        if not acquired:
            logger.info(
                "dig-now: 別の dig-now が実行中なので何もしない(依頼はその実行が作る)",
                extra={"run_id": run_id, "stage": "dig-now"},
            )
            return False
        return _run_dig_now_locked(
            conn,
            config,
            engine_factory,
            api,
            logger,
            run_id,
            review_engine_factory,
            vault or VaultGuard(),
            http,
            x_read,
        )


def _refetch_body(
    conn: sqlite3.Connection,
    config: Config,
    http: HttpClient,
    candidate: DigCandidate,
    logger: logging.Logger,
    log_extra: dict,
) -> DigCandidate | None:
    """本文が消えた記事の本文を、リンク先から取り直す(GH#446)。取れなければ None。

    取り方は記事の抽出・出来事の調査と同じ(app.extraction.extractor.fetch_article_text。SSRF の
    守り・受信量の上限・文字コードの判定)。材料が足りれば documents に残し(保存の期間は抽出と
    同じ)、本文と取り直した日を入れた候補を返す。ログには失敗の種類だけを書き、本文は書かない。
    """
    from app.extraction.extractor import fetch_article_text

    try:
        # 転送先のどのホップも同じ条件で確かめる(X の投稿や 1 分に 1 回の host へ転送されたら
        # 取りに行かない)
        text = fetch_article_text(http, candidate.canonical_url, allow_url=refetchable)
    except Exception as e:  # 取り直しは付加の手順。失敗しても dig-now 全体は止めない
        logger.warning(f"本文を取り直せなかった: {type(e).__name__}", extra=log_extra)
        return None
    if not has_material(text, config):
        logger.warning("取り直した本文が短すぎるか、取れなかった", extra=log_extra)
        return None
    assert text is not None
    try:
        save_refetched_document(conn, config, candidate.item_id, text)
        conn.commit()
    except sqlite3.Error as e:
        # 残せなかった(ロック競合など)。この依頼は閉じて知らせ、後ろの依頼は続ける
        if conn.in_transaction:
            conn.rollback()
        logger.warning(f"取り直した本文を残せなかった: {type(e).__name__}", extra=log_extra)
        return None
    logger.info("本文をリンク先から取り直した", extra=log_extra)
    # 取り直した日(JST)。取りに行く前の day ではなく、残した後の日付にする(documents の
    # extracted_at と原文ノートの fetched を合わせる)
    return replace(candidate, body=text, fetched_date=today_jst())


# 今すぐの依頼を作れなかったときの知らせ(GH#388)。固定の文言だけにし、外部由来の本文を入れない
_NOW_FAILED = "⚠️ {item_id} の今すぐの深掘りを作れませんでした。明朝の深掘りに回します"
_NOW_NO_BODY = "⚠️ {item_id} は本文が無いため、今すぐの深掘りを作れませんでした"
_NOW_REFETCH_FAILED = (
    "⚠️ {item_id} は本文をリンク先から取り直せなかったため、今すぐの深掘りを作れませんでした"
)
# 作り終えたが、ノートを保存できなかったときの知らせ(GH#730)
_NOW_UNSAVED = (
    "⚠️ {item_id} の深掘りは作り終えましたが、ノートを保存できていません。"
    "保存できればカードが自動で届きます"
)


@dataclass(frozen=True)
class _Made:
    """この実行で作って台帳に記帳した 1 件(ノートを保存できなかったら知らせる相手。GH#730)。"""

    table: Literal["dig_results", "news_investigations"]
    id: int
    unsaved_notice: str


def _run_dig_now_locked(
    conn: sqlite3.Connection,
    config: Config,
    engine_factory: Callable[[str], LLMEngine],
    api: TelegramApi | None,
    logger: logging.Logger,
    run_id: str | None,
    review_engine_factory: Callable[[], LLMEngine] | None,
    vault: VaultGuard,
    http: HttpClient | None = None,
    x_read: XRead | None = None,
) -> bool:
    """run_dig_now の本体(`<DB>.dig-now.lock` の中で呼ぶ)。"""
    failures: list[str] = []
    # dig-now のロックの中なので、作り始めた印の残った依頼を作っている実行は無い
    for item_id, started_at in interrupted_now_requests(conn):
        if close_now_request(conn, item_id, started_at, to_morning=True):
            logger.warning(
                f"前の実行が途中で止まった今すぐの依頼を、明朝の深掘りに回した item={item_id}",
                extra={"run_id": run_id, "stage": "dig-now", "item_id": item_id},
            )
            _notify_now(config, api, logger, run_id, _NOW_FAILED.format(item_id=item_id))
            failures.append(f"item {item_id}: 前の実行が途中で止まった(明朝に回した)")
        else:
            # 作っている間に本人がパスした(依頼は取り消し済み)。作り始めた印だけを消す。残すと、
            # 指定し直しても朝の選定がこの行を選ばない
            close_now_request(conn, item_id, started_at, to_morning=False)
    # 前の実行が公開・送信できなかった分(送信の失敗など)を先に進める。依頼はもう閉じているので、
    # 下のループだけでは進まない。出来事の調査(GH#415)の分も同じ流れで進める
    if has_unsent_cards(conn) or has_unsent_investigations(conn):
        failures.extend(_publish_and_send(conn, config, api, logger, run_id, vault))

    completed = True
    review_ledger_failed = False
    deferred_after_ledger_failure = 0
    while has_now_requests(conn):  # 無ければ dig.lock を取りに行かない(朝の段と競わない)
        with _dig_lock(conn, "dig-now") as acquired:
            if not acquired:
                if review_ledger_failed:
                    # 未記帳のまま poller に残りの依頼を渡さない。朝の段がロックを
                    # 放した後に取り出して閉じる。
                    time.sleep(_DIG_LOCK_POLL_S)
                    continue
                logger.info(
                    "dig-now: 別の実行が調査段を進めているので、残りの依頼は後で作る"
                    "(poller が起動し直す)",
                    extra={"run_id": run_id, "stage": "dig-now"},
                )
                completed = False
                break
            # 取り出しを dig.lock の中で行う。朝の選定の途中や、朝が選んで作っている item を
            # 取り出さない(朝の dig 段は選定から公開・送信まで dig.lock を持つ)
            day = today_jst()  # 1 件ごとの暦日(ノートの名前と、同じ日に 2 回掘らない判定)
            conn.execute("BEGIN IMMEDIATE")
            try:
                candidate = claim_now_request(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            dug_today = (
                candidate is not None
                and not review_ledger_failed
                and dug_on(conn, candidate.item_id, day)
            )
        if candidate is None:
            break
        assert candidate.now_started_at is not None  # claim_now_request が付けた印
        log_extra = {"run_id": run_id, "stage": "dig-now", "item_id": candidate.item_id}
        if review_ledger_failed:
            if close_now_request(
                conn, candidate.item_id, candidate.now_started_at, to_morning=True
            ):
                deferred_after_ledger_failure += 1
                _notify_now(
                    config, api, logger, run_id, _NOW_FAILED.format(item_id=candidate.item_id)
                )
            continue
        if dug_today:
            close_now_request(conn, candidate.item_id, candidate.now_started_at, to_morning=False)
            logger.info("今日もう掘った item の今すぐの依頼を、作らずに閉じた", extra=log_extra)
            continue
        if not has_material(candidate.body, config) and refetchable(candidate.canonical_url):
            # 本文が保存の期間を過ぎて消えた記事は、リンク先から取り直して掘る(GH#446)
            if http is None:
                http = HttpClient()
            refetched = _refetch_body(conn, config, http, candidate, logger, log_extra)
            if refetched is None:
                close_now_request(
                    conn, candidate.item_id, candidate.now_started_at, to_morning=False
                )
                _notify_now(
                    config,
                    api,
                    logger,
                    run_id,
                    _NOW_REFETCH_FAILED.format(item_id=candidate.item_id),
                )
                continue
            candidate = refetched
        if not has_material(candidate.body, config):
            close_now_request(conn, candidate.item_id, candidate.now_started_at, to_morning=False)
            logger.warning("本文が無いため、今すぐの依頼を作らずに閉じた", extra=log_extra)
            _notify_now(config, api, logger, run_id, _NOW_NO_BODY.format(item_id=candidate.item_id))
            continue
        try:
            result_id = _dig_one(
                conn,
                config,
                engine_factory,
                review_engine_factory,
                candidate,
                day,
                logger,
                run_id,
            )
        except Exception as e:
            logger.error(
                f"今すぐの深掘りの生成失敗 item={candidate.item_id}: {type(e).__name__}: {e}",
                extra=log_extra,
                exc_info=True,
            )
            failures.append(f"item {candidate.item_id}: {type(e).__name__}")
            if close_now_request(
                conn, candidate.item_id, candidate.now_started_at, to_morning=True
            ):
                _notify_now(
                    config, api, logger, run_id, _NOW_FAILED.format(item_id=candidate.item_id)
                )
            if isinstance(e, _ReviewLedgerError):
                review_ledger_failed = True
            continue
        made = _Made("dig_results", result_id, _NOW_UNSAVED.format(item_id=candidate.item_id))
        failures.extend(_publish_and_send(conn, config, api, logger, run_id, vault, made=made))

    if review_ledger_failed:
        logger.warning(
            "レビュー費用の記帳に失敗したため、残りの今すぐの依頼を明朝に回した: %d 件",
            deferred_after_ledger_failure,
            extra={"run_id": run_id, "stage": "dig-now"},
        )

    # 出来事の調査(GH#415)。生成の間は dig.lock を持たない(朝の選定と関わらない)
    failures.extend(
        _run_investigations(conn, config, engine_factory, api, logger, run_id, vault, http, x_read)
    )

    if api is None and (has_unsent_cards(conn) or has_unsent_investigations(conn)):
        logger.warning(
            "Telegram 未設定のため、概要カードは未送信のまま",
            extra={"run_id": run_id, "stage": "dig-now"},
        )
    if failures:
        raise DigError(f"今すぐの深掘りで {len(failures)} 件失敗: " + " / ".join(failures))
    return completed


def _run_investigations(
    conn: sqlite3.Connection,
    config: Config,
    engine_factory: Callable[[str], LLMEngine],
    api: TelegramApi | None,
    logger: logging.Logger,
    run_id: str | None,
    vault: VaultGuard,
    http: HttpClient | None = None,
    x_read: XRead | None = None,
) -> list[str]:
    """出来事の調査(GH#415。設計 06 §9)の依頼を受け付けた順に作り、1 件ごとに公開と送信まで進める。

    `<DB>.dig-now.lock` の中で呼ぶ。作り始めた印の残った依頼は前の実行が途中で止まったもので、
    作り直さずに失敗として閉じて知らせる(LLM を繰り返し呼ばない。押し直せば受け付け直す)。
    本文のある材料が無い依頼は、作らずに閉じて知らせる。作れなかった依頼(LLM の失敗など)も
    閉じて知らせ、段の失敗にする。ほかの依頼と深掘りは止めない。報道の検索(GDELT と予備の Google
    ニュース)と X の反応の検索に失敗しても、手元の材料だけで作る(カードとノートにその旨が出る)。
    """
    failures: list[str] = []
    for request in interrupted_investigations(conn):
        close_investigation_failed(conn, request.id, "interrupted")
        logger.warning(
            "前の実行が途中で止まった出来事の調査を、作り直さずに閉じた",
            extra={"run_id": run_id, "stage": "dig-now", "extra": {"investigation": request.id}},
        )
        _notify_now(
            config,
            api,
            logger,
            run_id,
            _INVESTIGATE_FAILED.format(date=request.digest_date, index=request.event_index),
        )
        failures.append(f"investigation {request.id}: 前の実行が途中で止まった")
    while True:
        request = claim_investigation(conn)
        if request is None:
            break
        log_extra = {"run_id": run_id, "stage": "dig-now", "extra": {"investigation": request.id}}
        try:
            materials = gather_materials(conn, request)
            if http is None:
                http = HttpClient()
            plan = plan_search(config, engine_factory, request, materials, x=x_read is not None)
            found, search = search_news(
                config,
                http,
                request,
                materials,
                plan,
                is_withdrawn=partial(is_withdrawn_url, conn),
                logger=logger,
            )
            materials = materials + found
            posts, x = search_x(conn, config, x_read, request, materials, plan, logger=logger)
            materials = materials + posts
            logger.info(
                f"出来事の調査の検索: 報道 {search.status}(足した報道 {search.found} 件)・"
                f"X {x.status}(足した投稿 {x.found} 件)",
                extra=log_extra,
            )
            generated = generate_investigation(
                config, engine_factory, request, materials, search=search, x=x
            )
        except NoMaterialError:
            close_investigation_failed(conn, request.id, "no_material")
            logger.warning(
                "本文のある材料が無いため、出来事の調査を作らずに閉じた", extra=log_extra
            )
            _notify_now(
                config,
                api,
                logger,
                run_id,
                _INVESTIGATE_NO_MATERIAL.format(
                    date=request.digest_date, index=request.event_index
                ),
            )
            continue
        except Exception as e:
            logger.error(
                f"出来事の調査の生成失敗 investigation={request.id}: {type(e).__name__}: {e}",
                extra=log_extra,
                exc_info=True,
            )
            failures.append(f"investigation {request.id}: {type(e).__name__}")
            close_investigation_failed(conn, request.id, type(e).__name__)
            _notify_now(
                config,
                api,
                logger,
                run_id,
                _INVESTIGATE_FAILED.format(date=request.digest_date, index=request.event_index),
            )
            continue
        record_generated(conn, request.id, generated)
        logger.info(f"出来事の調査を作った(材料 {len(materials)} 件)", extra=log_extra)
        made = _Made(
            "news_investigations",
            request.id,
            _INVESTIGATE_UNSAVED.format(date=request.digest_date, index=request.event_index),
        )
        failures.extend(_publish_and_send(conn, config, api, logger, run_id, vault, made=made))
    return failures


def _publish_and_send(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi | None,
    logger: logging.Logger,
    run_id: str | None,
    vault: VaultGuard,
    *,
    made: _Made | None = None,
) -> list[str]:
    """台帳の未公開のノートを公開し、未送信のカードを送る(dig.lock の中で。GH#388)。

    dig.lock が取れなければ何もしない。持っている実行(朝バッチの dig 段・`intel dig`)が、
    段の終わりに同じ台帳から公開・送信する。間に合わなかった分は、poller が送れていない
    カード(作った経路を問わない)を見て `intel dig-now` を起動し直す。

    made = この実行で作ったばかりの件。公開を試みても未公開のままなら、保存できていないことを
    知らせる(GH#730)。生成は 1 件につき 1 回なので、知らせも 1 件につき 1 回になる。渡さない
    呼び出し(前の実行の残りの再開)と、一緒に失敗した残りの件では知らせない。知らせると、保存
    できない間、poller が 10 分おきに起動し直すたびに届くため。
    """
    with _dig_lock(conn, "dig-now") as acquired:
        if not acquired:
            logger.info(
                "dig-now: 別の実行が調査段を進めているので、公開と送信はその実行か次の実行に任せる",
                extra={"run_id": run_id, "stage": "dig-now"},
            )
            return []
        failures = _publish_pending_notes(conn, config, logger, run_id, vault)
        if api is not None:
            failures.extend(_send_pending_cards(conn, config, api, logger, run_id))
    if made is not None and _unpublished(conn, made):
        _notify_now(config, api, logger, run_id, made.unsaved_notice)
    return failures


def _unpublished(conn: sqlite3.Connection, made: _Made) -> bool:
    """その件のノートが未公開のままか(カードの送信だけの失敗は含まない)。"""
    return (
        conn.execute(
            f"SELECT 1 FROM {made.table} WHERE id = ? AND published_at IS NULL", (made.id,)
        ).fetchone()
        is not None
    )


def _notify_now(
    config: Config,
    api: TelegramApi | None,
    logger: logging.Logger,
    run_id: str | None,
    text: str,
) -> None:
    """今すぐの依頼を作れなかった(GH#388)か、ノートを保存できなかった(GH#730)ことを知らせる。

    1 回だけ試み、失敗はログだけ残す(次の実行は知らせ直さない。設計 06 §3)。
    """
    if api is None:
        return
    try:
        api.send_message(config.telegram.owner_chat_id, text)
    except Exception as e:
        logger.error(
            f"今すぐの深掘りの知らせを送れなかった: {type(e).__name__}",
            extra={"run_id": run_id, "stage": "dig-now"},
        )


def _digs_on(conn: sqlite3.Connection, day: str) -> int:
    """選定した JST 暦日に実行済みの件数。

    今すぐの依頼で作った分(on_demand)は数えない。朝の 1 日の上限の外にある(GH#388)。
    """
    return conn.execute(
        "SELECT count(*) AS n FROM dig_results WHERE dig_date = ? AND on_demand = 0",
        (day,),
    ).fetchone()["n"]


def _notify_no_candidates(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    logger: logging.Logger,
    run_id: str | None,
    day: str,
    started_on: str,
) -> None:
    """上限に達していないのに候補を選べなかった朝に、その理由を 1 通で知らせる(設計 06 §3。GH#349)。

    呼ぶのは、この実行が ①〜③ のどれからも選べず、中断した分の再開も無かったときだけ。
    次のときは送らない。
    - その日に送れた印がある(同じ日の再走・`intel dig`)。印は送れてから記録する(失敗の
      通知と同じ。送れなかった日は、次の実行が知らせ直せる)
    - その日に先の実行がカードを送った(「今朝の深掘りはありません」と食い違う)
    知らせの失敗(DB・送信)は段の失敗にせず、ログだけ残す。
    """
    try:
        if get_state(conn, STATE_NO_CANDIDATE_NOTIFIED) == day:
            return
        sent_today = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM dig_results"
            " WHERE date(sent_at, '+9 hours') = ?) AS found",
            (day,),
        ).fetchone()["found"]
        if sent_today:
            return
        reason = _NO_CANDIDATE_NONE if _digest_delivered(conn, day) else _NO_CANDIDATE_NO_DIGEST
        tomorrow = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        backlog = pending_dig_items(conn)
        plan = next_morning_plan(conn, config, tomorrow)
        guide = (
            _NO_CANDIDATE_GUIDE
            if has_dig_backlog_message(backlog, plan)
            else _NO_CANDIDATE_NO_LIST_GUIDE
        )
        api.send_message(config.telegram.owner_chat_id, f"{reason}。\n{guide}")
        # 印は送れた時点の暦日にする。段の初めの day のままだと、23:59 に始めた実行が選定・
        # 公開・送信の間に 0 時を越えたとき、前の日の印になり、その朝の実行がもう 1 通送る。
        # day は注入できる(テスト)ので、段の初め(started_on)から送れるまでに実時計が進んだ
        # 日数だけ day を進める
        elapsed = date.fromisoformat(today_jst()) - date.fromisoformat(started_on)
        set_state(
            conn,
            STATE_NO_CANDIDATE_NOTIFIED,
            (date.fromisoformat(day) + elapsed).isoformat(),
        )
    except Exception as e:
        logger.error(
            f"候補の無い朝の知らせを送れなかった: {type(e).__name__}",
            extra={"run_id": run_id, "stage": "dig"},
        )
        return
    logger.info(
        "dig: 候補が無いので、深掘りが無いことを知らせた",
        extra={"run_id": run_id, "stage": "dig"},
    )


def _digest_delivered(conn: sqlite3.Connection, day: str) -> bool:
    """その日の digest を配信したか(③ の選定 _select_from_digest が digest を見る条件と同じ)。"""
    return (
        conn.execute(
            "SELECT 1 FROM digests WHERE digest_date = ? AND delivery_status = 'sent'",
            (day,),
        ).fetchone()
        is not None
    )


def item_has_material(conn: sqlite3.Connection, config: Config, item_id: int) -> bool:
    """その item の今の documents の本文が、調査段の材料に足りるか(GH#197)。

    本文は保存の期間(既定で RSS 30 日・X 7 日)を過ぎると purge で消え、調べ直しの受け付けでも
    翌朝の深掘りでも取り直さない(抽出の対象は新着 = status 'new' の item だけ)。調べ直しを
    受け付けて翌朝の実行を約束する前に確かめる。
    """
    row = conn.execute(
        "SELECT extracted_text FROM documents WHERE item_id = ?", (item_id,)
    ).fetchone()
    return has_material(row["extracted_text"] if row is not None else None, config)


def _select_candidates(
    conn: sqlite3.Connection, config: Config, limit: int, day: str
) -> tuple[list[DigCandidate], list[DigCandidate]]:
    """優先順に材料十分な candidate を limit 件選ぶ。

    戻り値 = (選定, 材料不足のリプライ指定)。キュー(①②)の規則は夜の未消化一覧の「明朝の
    予定」と共用する(app.dig.select_from_queue。GH#349)。キューで limit に足りなければ、
    足りない分をその日の digest の上位(③)で埋める(_select_from_digest。GH#349)。
    """
    selected, skipped_requested = select_from_queue(conn, config, limit, day)
    if len(selected) < limit:
        selected.extend(_select_from_digest(conn, config, limit - len(selected), day))
    return selected, skipped_requested


def _select_from_digest(
    conn: sqlite3.Connection, config: Config, limit: int, day: str
) -> list[DigCandidate]:
    """その日に配信した digest の上位から、材料十分な item を limit 件選ぶ(設計 06 §3 の ③)。

    見るのは配信済み(delivery_status = 'sent')の digests 行の item_ids(配信順 = ランキングの
    順)だけで、🔖 保存節(bookmark_item_ids)は見ない(X のブックマークは ② の経路にある)。
    除くのは、キューに行がある item(状態を問わない。queued で ② に選ばれなかったものは本文なし、
    passed はパス、done は掘り済み)、台帳に行がある item(掘り済み)、材料不足の item(枠を
    使わずに黙って次へ進む)。digest が無い・配信していない日は選ばない。選ぶ時点ではキューに
    積まない(行は生成物の記帳と同じトランザクションで足す。_record_digest_pick)。
    """
    rows = conn.execute(
        """
        SELECT i.id AS item_id,
               i.title, i.author, i.published_at, i.canonical_url,
               d.extracted_text, d.language,
               date(d.extracted_at, '+9 hours') AS fetched_date,
               a.title_ja, a.summary
        FROM digests g
        JOIN json_each(g.item_ids) AS listed
        JOIN items i ON i.id = listed.value
        LEFT JOIN documents d ON d.item_id = i.id
        LEFT JOIN analyses a ON a.id = (
            SELECT max(id) FROM analyses
            WHERE item_id = i.id AND degraded = 0
        )
        WHERE g.digest_date = ? AND g.delivery_status = 'sent'
          AND NOT EXISTS (SELECT 1 FROM dig_queue q WHERE q.item_id = i.id)
          AND NOT EXISTS (SELECT 1 FROM dig_results r WHERE r.item_id = i.id)
        ORDER BY listed.key
        """,
        (day,),
    ).fetchall()
    selected: list[DigCandidate] = []
    for row in rows:
        if len(selected) >= limit:
            break
        if not has_material(row["extracted_text"], config):
            continue
        selected.append(
            DigCandidate(
                item_id=row["item_id"],
                angle=None,
                requested=False,
                queue_updated_at=None,
                queue_requested_at=None,
                title=row["title"],
                author=row["author"],
                published_at=row["published_at"],
                canonical_url=row["canonical_url"],
                body=row["extracted_text"],
                language=row["language"],
                title_ja=row["title_ja"],
                summary=row["summary"],
                fetched_date=row["fetched_date"],
                from_digest=True,
            )
        )
    return selected


def release_material_request(
    conn: sqlite3.Connection,
    candidate: DigCandidate,
    logger: logging.Logger,
    run_id: str | None,
) -> bool:
    """材料不足のリプライ指定を、知らせた後に自動キューの扱いへ戻す(GH#197)。外せたら True。

    呼ぶのは朝バッチの失敗の通知を送れた後だけ(GH#337)。調査段の中で外すと、通知までの間
    (他の件の深掘り・公開・送信は分オーダー)に止まったとき、指定だけが消えて本人に届かない。
    送れなかった日(今日は通知済み・Telegram 未設定・送信の失敗)は呼ばず、指定のまま残して
    次の朝にもう一度知らせる。送った後・外す前に止まると 1 回多く知らせうる(知らせ漏れは作らない)。

    requested_at を外すだけで、status(queued)・観点・source・受付の順序の印
    (backlog_op_question_id。本人の未消化一覧への操作ではない)は変えない。朝の深掘りは本文を
    取り直さないので、指定のまま残すと毎朝同じ失敗を知らせ続ける。材料不足の自動選出と同じく
    静かに残り、本人が指定し直せばまた 1 回知らせる。選定の後に poller が更新していたら
    (再指定・パス)、本人の操作を優先して変えない(done 化と同じ compare-and-set)。
    DB の失敗は item 単位に閉じ(WARNING を残して False)、他の件の解除を止めない。
    """
    log_extra = {"run_id": run_id, "stage": "dig", "item_id": candidate.item_id}
    try:
        released = (
            conn.execute(
                "UPDATE dig_queue SET requested_at = NULL, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                "WHERE item_id = ? AND status = 'queued' AND updated_at = ? "
                "  AND angle IS ? AND requested_at IS ?",
                (
                    candidate.item_id,
                    candidate.queue_updated_at,
                    candidate.angle,
                    candidate.queue_requested_at,
                ),
            ).rowcount
            == 1
        )
    except sqlite3.Error as e:
        logger.warning(
            f"材料不足の指定を外せなかった item={candidate.item_id}: {type(e).__name__}: {e}"
            "(指定のまま残し、次の朝にもう一度知らせる)",
            extra=log_extra,
        )
        return False
    if released:
        logger.info(
            f"材料不足の指定を外した item={candidate.item_id}(失敗の通知を送った後。"
            "次の朝からは知らせない)",
            extra=log_extra,
        )
    else:
        logger.warning(
            f"材料不足の指定を外さなかった item={candidate.item_id}: 選定の後に本人が操作した"
            "(再指定・パス)。指定が残っていれば次の朝にもう一度知らせる",
            extra=log_extra,
        )
    return released


def _dig_one(
    conn: sqlite3.Connection,
    config: Config,
    engine_factory: Callable[[str], LLMEngine],
    review_engine_factory: Callable[[], LLMEngine] | None,
    candidate: DigCandidate,
    day: str,
    logger: logging.Logger,
    run_id: str | None,
) -> int:
    """1 item の深掘り: LLM 生成 → 生成物を台帳へ write-ahead(短トランザクション)。

    戻り値は記帳した台帳の行(dig_results)の id。

    ファイル公開・カード送信はここでは行わない(_publish_pending_notes /
    _send_pending_cards が台帳から実行する)。生成と公開・送信を分けるのは、
    中断後の再実行が**同一生成物**から続きだけを行うため(ノートとカードの
    生成元が食い違わない。Codex P2)。
    """
    date_prefix = day.replace("-", "")
    slug = _note_slug(candidate)
    note_name = f"{date_prefix}-{candidate.item_id}-{slug}-深掘り"

    # 原文/対訳ノート: ツイート本文のみのアイテムは作らない(X 本文非保持 = GH#2。
    # Web 記事・gist は私的利用の範囲で全文保全・対訳可。設計 06 §5.2)
    is_tweet_body = is_x_url(candidate.canonical_url)
    source_note_name: str | None = None
    source_note_body: str | None = None
    translation_ja: str | None = None  # カードの 🇯🇵 和訳で送る日本語(GH#708)
    # 対訳にした本文の言語。かなが混じるか、決めきれなければ None(外のアプリへ渡さない。GH#765)
    bilingual_language: str | None = None
    if not is_tweet_body:
        if _is_japanese_source(candidate):
            source_note_name = f"{date_prefix}-{candidate.item_id}-原文-{slug}"
            source_note_body = _source_note_ja(candidate, note_name)
        else:
            source_note_name = f"{date_prefix}-{candidate.item_id}-対訳-{slug}"
            source_note_body, translation_ja = _source_note_translated(
                config, engine_factory, candidate, note_name
            )
            if not has_kana(candidate.body):  # 原文を含むので、引用の中の日本語も渡さない
                bilingual_language = detect_language(candidate.body)

    draft, draft_engine = _generate_draft(config, engine_factory, candidate, source_note_name)
    # 引用は本文と照合してから査読に渡す(外す引用を査読させない。GH#394)
    draft = _verified_quotes(config, candidate, draft, logger, run_id)
    review: ReviewOutcome | None = None
    if review_engine_factory is not None:
        draft, review = _review_and_revise(
            conn,
            config,
            engine_factory,
            review_engine_factory,
            candidate,
            source_note_name,
            draft,
            draft_engine,
            logger,
            run_id,
        )
        # 直した版は引用も出し直すので、もう一度照合する(直さなかった版には何もしない)
        draft = _verified_quotes(config, candidate, draft, logger, run_id)
    note_body = _explainer_note(candidate, draft, source_note_name, review)
    # 外のアプリへ渡すために公開の後も残す解説(ADR 0008)。X の投稿では、投稿の文の写しを入れずに組む
    kept_note_body = (
        _explainer_note(candidate, draft, source_note_name, review, excerpts=False)
        if is_tweet_body
        else note_body
    )
    card_text = _card_text(config, candidate, draft, note_name, source_note_name, review)
    card_json = _card_json(draft, excerpts=not is_tweet_body)
    review_findings = None
    if review is not None and review.status in ("clean", "revised", "revise_failed"):
        review_findings = json.dumps(
            [finding.model_dump() for finding in review.findings], ensure_ascii=False
        )

    # 生成は分オーダーだが、記帳は短く(poller と DB を共有するため)。
    # 接続は autocommit のため、台帳とキューの原子性は明示トランザクションで作る
    conn.execute("BEGIN IMMEDIATE")
    try:
        result_id = conn.execute(
            """
            INSERT INTO dig_results
              (item_id, run_id, note_name, source_note_name, angle, card_text,
               card_json, note_markdown, kept_note_markdown, source_note_markdown,
               translation_ja, bilingual_language, review_status, review_findings,
               review_cost_usd, on_demand, dig_date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                candidate.item_id,
                run_id,
                note_name,
                source_note_name,
                candidate.angle,
                card_text,
                card_json,
                note_body,
                kept_note_body,
                source_note_body,
                translation_ja,
                bilingual_language,
                review.status if review is not None else None,
                review_findings,
                review.cost_usd if review is not None else 0.0,
                int(candidate.on_demand),
                day,
            ),
        ).lastrowid
        if candidate.from_digest:
            done = _record_digest_pick(conn, candidate.item_id)
        else:
            # compare-and-set: 生成中(分オーダー)に poller がこの行を更新していたら
            # (再指定 = queued + 新観点 / パス)、done で上書きせずユーザー操作を優先する
            # (新しい依頼は次回実行で掘られる。Codex P1)。生成物の公開・送信は行う。
            # updated_at は秒解像度で同一秒内の更新を見逃すため、status / angle /
            # requested_at の実値も比較する(全て同値の更新は意味的に no-op。Codex P2)。
            # 今すぐの依頼(GH#388)は掘れたので閉じる。依頼の印は updated_at を進めないので、
            # 朝の生成中に押された依頼もここで閉じる(朝のカードで満たされる)
            done = conn.execute(
                "UPDATE dig_queue SET status = 'done', "
                "now_requested_at = NULL, now_started_at = NULL, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                "WHERE item_id = ? AND status = 'queued' AND updated_at = ? "
                "  AND angle IS ? AND requested_at IS ?",
                (
                    candidate.item_id,
                    candidate.queue_updated_at,
                    candidate.angle,
                    candidate.queue_requested_at,
                ),
            ).rowcount
            if candidate.now_started_at is not None and done == 0:
                # 作っている間に本人が指定し直した(観点など)。キューの状態は本人の操作のまま
                # 残し(朝の生成中と同じ)、この依頼だけを閉じる。作り直さない
                close_now_request(
                    conn, candidate.item_id, candidate.now_started_at, to_morning=False
                )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if done == 0:
        logger.info(
            f"生成中にキューが更新されたため状態を保持 item={candidate.item_id}",
            extra={"run_id": run_id, "stage": "dig", "item_id": candidate.item_id},
        )
    logger.info(
        f"deepdive 生成 item={candidate.item_id} note={note_name}",
        extra={"run_id": run_id, "stage": "dig", "item_id": candidate.item_id},
    )
    return result_id


def _record_digest_pick(conn: sqlite3.Connection, item_id: int) -> int:
    """digest の上位から掘った item のキューの行を記帳する(設計 06 §3 の ③)。done にしたら 1。

    _dig_one の記帳のトランザクションの中で呼ぶ。行が無ければ source = 'digest'・status = 'done'
    で足す。ON CONFLICT は item_id の UNIQUE だけに効かせる(INSERT OR IGNORE は CHECK の違反まで
    黙って捨てるので使わない)。生成中に poller などが同じ item の行を作っていたら、本人の明示の
    操作(requested_at のある指定・passed)は変えず、自動投入の行(requested_at の無い queued。
    X のブックマークの取り込み)だけを done にする(掘ったばかりの item を翌朝にまた掘らない)。
    source は先にできた行の値のまま(初回投入の経路で以後不変)。どの場合も生成物は記帳する。
    今すぐの依頼のボタンで足した行(requested_at は付かない。GH#388)も done にし、依頼を閉じる
    (このカードで満たされる)。
    """
    inserted = conn.execute(
        "INSERT INTO dig_queue (item_id, status, source) VALUES (?, 'done', 'digest') "
        "ON CONFLICT(item_id) DO NOTHING",
        (item_id,),
    ).rowcount
    if inserted == 1:
        return 1
    return conn.execute(
        "UPDATE dig_queue SET status = 'done', "
        "now_requested_at = NULL, now_started_at = NULL, "
        "updated_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') "
        "WHERE item_id = ? AND status = 'queued' AND requested_at IS NULL",
        (item_id,),
    ).rowcount


# dig.lock の持ち主の種類(ロックの file に書く。GH#388)
_DigLockHolder = Literal["stage", "dig-now"]


@contextlib.contextmanager
def _dig_lock(conn: sqlite3.Connection, holder: _DigLockHolder = "stage") -> Iterator[bool]:
    """調査段の実行を、同じ台帳を使う実行どうし(朝バッチの dig 段と `intel dig`)で 1 つに絞る
    (GH#196)。取れたら True、別の実行が握っていれば待たずに False。`intel dig-now` は依頼の
    取り出しと、公開・送信の間だけ持つ(GH#388。run_dig_now)。

    holder は持ち主の種類で、持つ間だけロックの file に書く(放す前に消す)。取れなかった朝の
    dig 段が、持ち主が dig-now か朝の段・`intel dig` かを見分けるのに使う(_stage_dig_lock)。

    SQLite のロックは 1 トランザクションの間しか続かず、LLM の待ち(分オーダー)をまたいで
    書き込みのトランザクションを持つと poller の書き込みを止めるので、DB の隣の専用ファイルに
    flock を取る(db.migration_lock と同じ考え方)。公開のロック(_PublishLock)はこの中でだけ
    取る。入れ子の順はこの 1 通りで、こちらは待たないので、見切ったスレッドが公開のロックを
    握ったまま残っていてもデッドロックしない(公開のロックの待ちには上限がある)。メモリ上の
    DB は別の実行と台帳を共有しない。
    """
    with _db_side_lock(conn, _DIG_LOCK_SUFFIX, holder=holder) as acquired:
        yield acquired


def _dig_lock_holder(conn: sqlite3.Connection) -> str:
    """今 dig.lock の file に書かれた持ち主の種類(空 = 持ち主が書く前・放した後・読めない)。"""
    db_file = _db_file(conn)
    if db_file is None:
        return ""
    try:
        return db_file.with_name(db_file.name + _DIG_LOCK_SUFFIX).read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return ""


@contextlib.contextmanager
def _stage_dig_lock(
    conn: sqlite3.Connection,
    *,
    wait_s: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[Literal["acquired", "busy", "dig_now"]]:
    """朝の dig 段と `intel dig` の dig.lock(GH#196・GH#388)。

    - acquired: 取れた
    - busy: 別の朝の dig 段か `intel dig` が持っている(待たない。今までどおり)
    - dig_now: `intel dig-now` が持ったまま、上限(既定 _DIG_NOW_YIELD_WAIT_S)まで待っても
      取れなかった
    dig-now は `<DB>.dig-now.lock` を持つ間だけ dig.lock を持つ(取るのは dig-now.lock の後、放すのは
    前)。そこで先に dig-now.lock を待たずに取ってみる。取れたら dig-now は動いておらず、持つ間は
    始まらないので、そのまま dig.lock が取れなければ持ち主は朝の dig 段か `intel dig` と決まる
    (確かめる間に dig-now が終わっても取り違えない)。dig.lock を取ったら dig-now.lock はすぐ放す
    (dig-now は朝の段の間に起動しても何もせずに終わる)。dig-now.lock が取れなければ dig-now が
    動いている。そのときの dig.lock の持ち主は、ロックの file に書かれた種類で見分ける。朝の段か
    `intel dig` なら待たない(dig-now の生成中に `intel dig` が持っているとき)。dig-now か、書く前・
    放した後(空)なら取れるまで待つ。dig-now は依頼の取り出しと公開・送信の間だけ持ち、生成の
    間は放すので、ふつうは数秒で取れる。
    """
    deadline = clock() + (_DIG_NOW_YIELD_WAIT_S if wait_s is None else wait_s)
    while True:
        with contextlib.ExitStack() as held:
            guard = contextlib.ExitStack()
            no_dig_now = guard.enter_context(_db_side_lock(conn, _DIG_NOW_LOCK_SUFFIX))
            acquired = held.enter_context(_dig_lock(conn))
            guard.close()
            if acquired:
                yield "acquired"
                return
            if no_dig_now or _dig_lock_holder(conn) == "stage":
                yield "busy"
                return
        if clock() >= deadline:
            yield "dig_now"
            return
        sleep(_DIG_LOCK_POLL_S)


@contextlib.contextmanager
def _db_side_lock(
    conn: sqlite3.Connection, suffix: str, *, holder: str | None = None
) -> Iterator[bool]:
    """DB の隣の `<DB><suffix>` に flock を待たずに取る。取れたら True。メモリ上の DB は True。

    holder があれば、持つ間だけその文字列を file に書き、放す前に消す(持ち主の種類。dig.lock)。
    """
    db_file = _db_file(conn)
    if db_file is None:
        yield True
        return
    lock_path = db_file.with_name(db_file.name + suffix)
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        if acquired and holder is not None:
            os.ftruncate(fd, 0)
            os.pwrite(fd, holder.encode("ascii"), 0)
        try:
            yield acquired
        finally:
            if acquired and holder is not None:
                os.ftruncate(fd, 0)
    finally:
        os.close(fd)  # close で flock は解放される


# --- LLM 生成 ---


def _generate_draft(
    config: Config,
    engine_factory: Callable[[str], LLMEngine],
    candidate: DigCandidate,
    source_note_name: str | None,
) -> tuple[DigDraft, str]:
    """解説のドラフトと、それを実際に書いたエンジンの name(GH#180)。

    予備(FallbackEngine)の name は最後に答えたエンジンのもので、呼び出しの直後に読めば
    このドラフトを書いたエンジンになる(Codex が失敗した回は予備の Claude。設計 00 §5)。
    """
    engine = engine_factory(config.dig.reasoning_effort)
    prompt = build_dig_prompt(config, candidate, source_note_name)
    draft = complete_with_retry(engine, prompt, DigDraft, timeout_s=config.dig.timeout_s)
    return draft, engine.name


# --- 原文からの引用(GH#394) ---


def _verified_quotes(
    config: Config,
    candidate: DigCandidate,
    draft: DigDraft,
    logger: logging.Logger,
    run_id: str | None,
) -> DigDraft:
    """ドラフトの引用を、本文にあるものだけに絞る(LLM が作った文を引用として載せない)。

    照合の相手は元の本文の、LLM に渡した範囲(先頭 body_max_chars 字。_prompt_body。切り詰めの注記は
    含めない)。プロンプトに入れる前の除去(sanitize_body)は掛けない: 除去で消えた字を欠いた写しを、
    元の本文と違う形のまま載せないため(外れる側に倒れる)。範囲の直後の字も見て、上限で切れた英単語の
    途中で終わる写しは採らない。
    意味の変わらない違い(空白・全角の英数字・曲がった引用符)だけを同じとみなす(_quote_match_key)。
    写しのままで本文に無ければ、全体を囲む引用符の 1 組だけを外して試す(_matched_original)。
    外すのは、本文に無い・短すぎる・同じ写しの繰り返し・一言が空・日本語以外で和訳が空の引用。
    X の投稿は 1 個までにし、ポストの半分を超える写しは外す(全文の再掲をしない = GH#2)。
    日本語の元記事では ja を空にそろえる(載せるのは原文。_quote_text)。
    """
    if not draft.quotes:
        return draft
    body = candidate.body or ""
    head = body[: config.dig.body_max_chars]
    haystack = _quote_match_key(head)
    # 範囲の直後の字(上限で英単語が切れていれば、その続き)。範囲が空白で終わるなら語は続かない
    tail = "" if head[-1:].isspace() else body[len(head) : len(head) + 1]
    tail = tail.translate(_QUOTE_MATCH_TRANSLATION).strip()
    is_tweet = is_x_url(candidate.canonical_url)
    japanese = _is_japanese_source(candidate)
    limit = _TWEET_QUOTES_MAX if is_tweet else QUOTES_MAX
    kept: list[DigQuote] = []
    seen: set[str] = set()
    for quote in draft.quotes:
        matched = _matched_original(quote.original, haystack, tail)
        ja = "" if japanese else quote.ja.strip()
        if matched is None or not quote.why.strip() or (not japanese and not ja):
            continue
        original, key = matched
        if key in seen or (is_tweet and len(key) * 2 > len(haystack)):
            continue
        seen.add(key)
        kept.append(DigQuote(original=original, ja=ja, why=quote.why.strip()))
        if len(kept) == limit:
            break
    if len(kept) < len(draft.quotes):
        logger.info(
            f"引用 {len(draft.quotes)} 件のうち {len(kept)} 件を載せる"
            f"(本文に無い・上限を超えたなどを外した) item={candidate.item_id}",
            extra={"run_id": run_id, "stage": "dig", "item_id": candidate.item_id},
        )
    return draft.model_copy(update={"quotes": kept})


def _matched_original(original: str, haystack: str, tail: str = "") -> tuple[str, str] | None:
    """本文にある写しの形と、その照合の形。本文に無ければ None。

    まず写しのまま照合し、無ければ全体を囲む引用符の 1 組だけを外して試す(本文の字は削らない)。
    写しの両端が英単語の途中にかかる一致は採らない(_at_word_boundary)。
    """
    text = original.strip()
    candidates = [text]
    for opening, closing in _QUOTE_WRAPPERS:
        if len(text) > 2 and text.startswith(opening) and text.endswith(closing):
            candidates.append(text[len(opening) : -len(closing)].strip())
            break
    for candidate in candidates:
        key = _quote_match_key(candidate)
        if len(key.replace(" ", "")) >= _QUOTE_MIN_CHARS and _at_word_boundary(haystack, key, tail):
            return candidate, key
    return None


def _quote_match_key(text: str) -> str:
    """写しの照合に使う形。全角の英数字と記号・曲がった引用符をそろえ、空白を 1 つにまとめる。

    日本語の字の隣の空白は外す(本文の折り返しの改行や、写すときに入る・消える空白で、本物の
    引用を外さないため)。英単語の間の空白は残す(語の区切りが変わる一致を通さないため)。
    """
    normalized = text.translate(_QUOTE_MATCH_TRANSLATION)
    return _SPACE_NEXT_TO_CJK.sub("", " ".join(normalized.split()))


def _at_word_boundary(haystack: str, needle: str, tail: str = "") -> bool:
    """needle が haystack に、両端で英単語を切らずに現れるか(now が nowhere の頭に一致しない)。

    tail は haystack の直後の元の本文の字(haystack が本文の途中で切ったものなら、その続き)。
    """
    start = haystack.find(needle)
    while start != -1:
        end = start + len(needle)
        before = haystack[start - 1] if start > 0 else ""
        after = haystack[end] if end < len(haystack) else tail
        if not (_in_one_word(before, needle[0]) or _in_one_word(needle[-1], after)):
            return True
        start = haystack.find(needle, start + 1)
    return False


def _in_one_word(left: str, right: str) -> bool:
    """隣り合う 2 字(端なら空)が、1 つの英単語の中で続いているか(日本語の字は語の境目を見ない)。"""
    return all(ch.isalnum() and _CJK_CHAR_RE.match(ch) is None for ch in (left, right))


def _quote_text(quote: DigQuote) -> str:
    """カードとノートに載せる文。日本語以外の元記事は和訳だけ(GH#394 で本人が決めた)。"""
    return quote.ja or quote.original


# --- 別系統の AI のレビュー(GH#153 / 設計 06 §4) ---


class _ReviewLedgerError(Exception):
    """レビュー費用を記帳できず、月の上限を安全に判定できない。"""


class _CostMeter:
    """呼び出しごとに費用を記帳し、生成物に添える額も合算する。

    送った後に応答の usage を受け取れず費用が分からない呼び出し(時間切れ・応答の切断など)は、
    エンジンが残す課金されうる最大の額(`last_cost_bound_usd`)を積む。0 円で数えると、月の
    上限の判定が実際の課金より少なめの累計で行われるため(GH#323。予備の台帳と同じ。GH#241)。
    どちらも無い呼び出し(送っていない・エラーの応答・その属性を持たないエンジン)は 0。
    """

    def __init__(
        self, engine: LLMEngine, conn: sqlite3.Connection, run_id: str | None, item_id: int
    ) -> None:
        self._engine = engine
        self._conn = conn
        self._run_id = run_id
        self._item_id = item_id
        self.name = engine.name
        self.model = str(getattr(engine, "model", engine.name))
        self.cost_usd = 0.0

    def complete_structured[M: BaseModel](
        self, prompt: str, schema: type[M], timeout_s: int = DEFAULT_TIMEOUT_S
    ) -> M:
        ok = False
        try:
            result = self._engine.complete_structured(prompt, schema, timeout_s)
            ok = True
            return result
        finally:
            usage = getattr(self._engine, "last_usage", None)
            if usage is not None:
                call_cost = usage.cost_usd
            else:
                call_cost = getattr(self._engine, "last_cost_bound_usd", None) or 0.0
            begun = False
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                begun = True
                self._conn.execute(
                    "INSERT INTO dig_review_calls (run_id, item_id, model, ok, cost_usd) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (self._run_id, self._item_id, self.model, int(ok), call_cost),
                )
                self._conn.execute("COMMIT")
            except BaseException as e:
                if begun:
                    with contextlib.suppress(sqlite3.Error):
                        self._conn.execute("ROLLBACK")
                if isinstance(e, sqlite3.Error):
                    raise _ReviewLedgerError("レビュー費用の台帳に記帳できなかった") from e
                raise
            self.cost_usd += call_cost


def _review_and_revise(
    conn: sqlite3.Connection,
    config: Config,
    engine_factory: Callable[[str], LLMEngine],
    review_engine_factory: Callable[[], LLMEngine],
    candidate: DigCandidate,
    source_note_name: str | None,
    draft: DigDraft,
    draft_engine: str,
    logger: logging.Logger,
    run_id: str | None,
) -> tuple[DigDraft, ReviewOutcome]:
    """レビュー → 指摘があれば書き手が 1 回だけ直す。戻り値 = (届けるドラフト, 結果)。

    LLM の失敗(LLMError)はここで握り、直す前のドラフトで先へ進む(レビューは上乗せ)。
    それ以外の例外(実装の誤り)は握らず、item の失敗として段に伝える。

    draft_engine はドラフトを実際に書いたエンジンの name。レビュー役と同じなら、同じ系統の
    点検は別の AI のレビューにならないので、呼ばずに省く(GH#180。費用も掛けない)。主は Codex、
    レビュー役は Claude API なので、同じになるのは Codex が失敗して予備の Claude が書いた回。
    月の上限より先に見る(上限に達した月でも、予備が書いたことを出す)。
    """
    extra = {"run_id": run_id, "stage": "dig", "item_id": candidate.item_id}
    if draft_engine == _REVIEWER_ENGINE:
        logger.warning(
            f"レビューを省略: ドラフトを書いたエンジン({draft_engine})がレビュー役と同じ"
            "(予備の Claude が書いたため、別の AI のレビューにならない)"
            f" item={candidate.item_id}",
            extra=extra,
        )
        return draft, ReviewOutcome("skipped", same_family=True)
    cap = config.dig.review_monthly_cap_usd
    spent = _review_cost_this_month(conn)
    if spent >= cap:
        logger.warning(
            f"レビューを省略: 今月のレビュー費用 ${spent:.2f} が上限 ${cap:.2f} に達している",
            extra=extra,
        )
        return draft, ReviewOutcome("skipped")

    meter: _CostMeter | None = None
    try:
        meter = _CostMeter(review_engine_factory(), conn, run_id, candidate.item_id)
        prompt = build_review_prompt(config, candidate, draft)
        review = complete_with_retry(meter, prompt, DigReview, timeout_s=config.dig.timeout_s)
    except LLMError as e:
        logger.warning(
            f"レビュー失敗(未レビューのまま届ける) item={candidate.item_id}: "
            f"{type(e).__name__}: {e}",
            extra=extra,
        )
        if meter is None:
            return draft, ReviewOutcome("failed")
        return draft, ReviewOutcome("failed", meter.model, (), meter.cost_usd)

    findings = tuple(review.findings[:REVIEW_MAX_FINDINGS])
    if len(review.findings) > REVIEW_MAX_FINDINGS:
        logger.warning(
            f"レビューの指摘 {len(review.findings)} 件のうち先頭 {REVIEW_MAX_FINDINGS} 件だけ使う",
            extra=extra,
        )
    if not findings:
        return draft, ReviewOutcome("clean", meter.model, (), meter.cost_usd)
    try:
        revised = _revise_draft(
            config, engine_factory, candidate, source_note_name, draft, findings
        )
    except LLMError as e:
        logger.warning(
            f"指摘を受けた直しに失敗(直す前のまま届ける) item={candidate.item_id}: "
            f"{type(e).__name__}: {e}",
            extra=extra,
        )
        return draft, ReviewOutcome("revise_failed", meter.model, findings, meter.cost_usd)
    logger.info(
        f"レビューの指摘 {len(findings)} 件を受けて 1 回直した item={candidate.item_id}",
        extra=extra,
    )
    return revised, ReviewOutcome("revised", meter.model, findings, meter.cost_usd)


def _review_cost_this_month(conn: sqlite3.Connection) -> float:
    """今の UTC の暦月のレビュー費用の合計。

    月は doctor #9(month_cost_summary)の当月と同じ UTC の暦月にそろえる(上限の判定と
    doctor の表示で同じ額を見る)。JST の朝 9 時前の月初は、まだ前の月として数える。
    """
    month_prefix = datetime.now(UTC).strftime("%Y-%m")
    return conn.execute(
        "SELECT coalesce(sum(cost_usd), 0) AS cost FROM dig_review_calls "
        "WHERE created_at LIKE ? || '%'",
        (month_prefix,),
    ).fetchone()["cost"]


def build_review_prompt(config: Config, candidate: DigCandidate, draft: DigDraft) -> str:
    """査読のプロンプト。関心プロファイルと既存分析の要約は渡さない(元記事との照合だけ)。"""
    nonce = secrets.token_hex(4)
    template = (_PROMPTS_DIR / f"{REVIEW_PROMPT_VERSION}.md").read_text(encoding="utf-8")
    draft_text = (
        "## 概要カード\n"
        f"- 見出し: {draft.title_ja}\n"
        f"- 書き手: {draft.writer_stance}\n"
        f"- あなたにとって: {draft.for_you}\n"
        f"- 世の中にとって: {draft.for_world}\n\n"
        f"{_review_quotes(draft)}"
        "## 解説ノート\n"
        f"{draft.note_markdown}"
    )
    return fill_template(
        template,
        {
            "meta": "\n".join(_item_meta_lines(candidate, nonce)),
            "body": _prompt_body(config, candidate, nonce),
            "draft": sanitize_body(draft_text, nonce),
            "schema": json.dumps(DigReview.model_json_schema(), ensure_ascii=False),
            "max_findings": str(REVIEW_MAX_FINDINGS),
            "nonce": nonce,
        },
    )


def _review_quotes(draft: DigDraft) -> str:
    """査読に渡す引用(GH#394)。カードとノートの両方に載るので 1 つの節にまとめる。

    和訳のあるものは原文も添える(載せるのは和訳だけだが、誤訳を元記事と照らして見つけるため)。
    """
    if not draft.quotes:
        return ""
    lines = ["## 原文から(概要カードと解説ノートの両方に載る)"]
    for index, quote in enumerate(draft.quotes, start=1):
        shown = f"和訳: {quote.ja} / 原文: {quote.original}" if quote.ja else quote.original
        lines.append(f"{index}. {shown} / 一言: {quote.why}")
    return "\n".join(lines) + "\n\n"


def _revise_draft(
    config: Config,
    engine_factory: Callable[[str], LLMEngine],
    candidate: DigCandidate,
    source_note_name: str | None,
    draft: DigDraft,
    findings: tuple[ReviewFinding, ...],
) -> DigDraft:
    """書き手(解説と同じエンジン・effort)が、元の指示 + 前回のドラフト + 指摘で直す。"""
    engine = engine_factory(config.dig.reasoning_effort)
    nonce = secrets.token_hex(4)
    template = (_PROMPTS_DIR / f"{REVISE_PROMPT_VERSION}.md").read_text(encoding="utf-8")
    finding_lines = [
        f"{index}. [{finding.severity} / {finding.kind}] "
        f"場所: {sanitize(finding.location, _FINDING_LOCATION_MAX, nonce)} / "
        f"問題: {sanitize(finding.problem, _FINDING_TEXT_MAX, nonce)} / "
        f"直し方: {sanitize(finding.fix, _FINDING_TEXT_MAX, nonce)}"
        for index, finding in enumerate(findings, start=1)
    ]
    prompt = fill_template(
        template,
        {
            "dig_prompt": build_dig_prompt(config, candidate, source_note_name),
            "draft": sanitize_body(
                json.dumps(draft.model_dump(), ensure_ascii=False, indent=2), nonce
            ),
            "findings": "\n".join(finding_lines),
            "nonce": nonce,
        },
    )
    return complete_with_retry(engine, prompt, DigDraft, timeout_s=config.dig.timeout_s)


def _one_line(value: str, max_length: int) -> str:
    """ノート・カードに出す LLM の文を 1 行にして切り詰める。"""
    flattened = " ".join(value.split())
    if len(flattened) > max_length:
        return flattened[: max_length - 1] + "…"
    return flattened


def _review_callout(review: ReviewOutcome, *, findings: bool = True) -> str:
    """解説ノートの末尾(take 領域の上)に置くレビューの記録(Obsidian の callout)。

    指摘は、読み違いを示すために原文を引くことがある。findings=False なら件数の行だけにする。
    """
    who = f"別 AI のレビュー({review.model})" if review.model else "別 AI のレビュー"
    count = len(review.findings)
    if review.status == "clean":
        return f"> [!note] {who}: 指摘なし\n"
    if review.status == "failed":
        return f"> [!warning] {who}は失敗(未レビューのまま)\n"
    if review.status == "skipped":
        if review.same_family:  # GH#180。失敗と同じ出し方
            return f"> [!warning] {_SAME_FAMILY_NOTICE}\n"
        return "> [!info] 今月のレビュー費用が上限に達したため、レビューなし\n"
    if review.status == "revised":
        head = (
            f"> [!note]- {who}: 指摘 {count} 件 → 書き手が 1 回直した(直した版は再確認していない)"
        )
    else:  # revise_failed
        head = f"> [!warning]- {who}: 指摘 {count} 件(直すのに失敗。本文は直す前のまま)"
    lines = [head]
    for index, finding in enumerate(review.findings if findings else (), start=1):
        lines.append(
            f"> {index}. {_REVIEW_SEVERITY_MARKS[finding.severity]} "
            f"{_REVIEW_KIND_LABELS[finding.kind]} — "
            f"{_one_line(finding.location, _FINDING_LOCATION_MAX)}: "
            f"{_one_line(finding.problem, _FINDING_TEXT_MAX)}"
            f"(直し方: {_one_line(finding.fix, _FINDING_TEXT_MAX)})"
        )
    return "\n".join(lines) + "\n"


def _review_card_line(review: ReviewOutcome) -> str:
    count = len(review.findings)
    if review.status == "clean":
        return "🧪 別 AI のレビュー: 指摘なし"
    if review.status == "revised":
        return (
            f"🧪 別 AI のレビュー: 指摘 {count} 件 → "
            "書き手が 1 回直した版(直しは再確認していません)"
        )
    if review.status == "revise_failed":
        return f"⚠️ 別 AI のレビュー: 指摘 {count} 件(直せていません。ノート末尾を参照)"
    if review.status == "failed":
        return "⚠️ 別 AI のレビューに失敗(未レビュー)"
    if review.same_family:  # skipped(GH#180。失敗と同じ出し方)
        return f"⚠️ {_SAME_FAMILY_NOTICE}"
    return "🧪 今月のレビュー費用が上限に達したため未レビュー"  # skipped


class TranslatedBody(NamedTuple):
    """対訳の生成結果。markdown はノートに書く対訳(原文の折りたたみを含む)、japanese は原文の
    折りたたみを除いた訳文で、カードの 🇯🇵 和訳で送る(GH#708。訳文が無ければ空)。"""

    markdown: str
    japanese: str


def _translate_body(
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


# --- ノート・カードのレンダリング ---


def _requested_without_angle(candidate: DigCandidate) -> str:
    """観点の無い深掘りのノートの requested(どの経路で掘ったか)。"""
    if candidate.on_demand:
        return _REQUESTED_NOW
    if candidate.from_digest:
        return _REQUESTED_DIGEST
    return _REQUESTED_NONE


def _explainer_note(
    candidate: DigCandidate,
    draft: DigDraft,
    source_note_name: str | None,
    review: ReviewOutcome | None = None,
    *,
    excerpts: bool = True,
) -> str:
    """解説ノート(kind: deepdive)。フォーマットの正はデモ実物(設計 06 §0・§5.1)。

    excerpts=False なら、原文の写しが入る所(引用の節と、レビューの指摘の行)を入れない。本文は
    LLM の文なので、短く引いた語句までは見ない(X の投稿では、長い引用と全文の再掲をプロンプトで
    禁じている)。
    """
    frontmatter: dict = {
        "id": candidate.item_id,
        "kind": "deepdive",
        "title": draft.title_ja,
        "url": candidate.canonical_url,
        "author": candidate.author or "",
        "published": candidate.published_at or "",
        "requested": candidate.angle or _requested_without_angle(candidate),
        "status": "take待ち",
    }
    if not candidate.angle:
        frontmatter["auto_brief"] = AUTO_BRIEF
    if source_note_name is not None:
        frontmatter["related"] = f"[[{source_note_name}]]"
    if candidate.previous_note_name is not None:
        # 調べ直しの結果は前回のノートを書き換えず、新しいノートにして前回へつなぐ(GH#137。
        # 公開済みのノートは本人のもの。AI のドラフトを take の付いたノートに混ぜない = ADR 0003)
        frontmatter["previous"] = f"[[{candidate.previous_note_name}]]"
    if review is not None:
        frontmatter["review"] = review.status  # 別 AI のレビューの結果(GH#153)
    body = draft.note_markdown.strip()
    if excerpts:
        body = _with_quotes_section(body, draft)
    review_block = "\n"
    if review is not None:
        review_block = f"\n\n{_review_callout(review, findings=excerpts)}"
    # LLM の本文とレビューの指摘は untrusted。本文の側をまとめて直す(GH#377。テンプレートの
    # 部分は直す対象の形を含まないので変わらない)
    allowed = source_urls(candidate.body or "") | {candidate.canonical_url}
    return render_frontmatter(frontmatter) + neutralize_untrusted_links(
        neutralize_markdown("\n" + body + review_block + EXPLAINER_TAIL),
        allowed,
    )


def _with_quotes_section(note: str, draft: DigDraft) -> str:
    """解説ノートに `## 原文から` の節を入れる(GH#394)。置くのは骨子の後(根拠の強さの前)。

    LLM の見出しが構成どおりでないときは、ソースの節の前、それも無ければ末尾に置く(節が
    見つからないだけで引用を落とさない)。引用と一言は記号ごと文字として見せる(_markdown_literal)。
    """
    if not draft.quotes:
        return note
    parts = ["## 原文から"]
    for quote in draft.quotes:
        text = _markdown_literal(_one_line(_quote_text(quote), _NOTE_QUOTE_MAX))
        why = _markdown_literal(_one_line(quote.why, _NOTE_QUOTE_WHY_MAX))
        parts.append(f"> {text}\n\n→ {why}")
    section = "\n\n".join(parts)
    for heading in _NOTE_QUOTES_BEFORE:
        match = heading.search(note)
        if match is not None:
            return f"{note[: match.start()]}{section}\n\n{note[match.start() :]}"
    return f"{note}\n\n{section}"


def _markdown_literal(text: str) -> str:
    """ASCII の記号をすべて backslash で escape し、Markdown と Obsidian の記法として読ませない。

    引用は原文の写しなので、原文の `![[…]]`(埋め込み)・`%%…%%`(コメント)・強調・リンクなどを
    そのまま文字として見せる(GH#394)。neutralize_markdown は外への読み込みを止めるだけで、
    記法を文字にはしない。backslash で escape した ASCII の記号は、その字として表示される
    (CommonMark)。
    """
    return _MARKDOWN_PUNCTUATION.sub(r"\\\1", text)


def _source_note_ja(candidate: DigCandidate, explainer_note_name: str) -> str:
    """日本語ソースの原文保全ノート(私的利用の全文コピー。設計 06 §5.2)。"""
    frontmatter = {
        "id": candidate.item_id,
        "kind": "deepdive-source",
        "title": f"原文:{candidate.title or '(タイトルなし)'}",
        "url": candidate.canonical_url,
        "author": candidate.author or "",
        "published": candidate.published_at or "",
        "fetched": candidate.fetched_date or "",  # 本文の取得日(GH#239)
        "note": "私的利用のための保全コピー(抽出テキスト)",
    }
    # 抽出本文は untrusted(GH#377)
    return render_frontmatter(frontmatter) + neutralize_markdown(
        f"\n> [!info] 抽出テキストの保全コピーです。解説は [[{explainer_note_name}]] へ。\n\n"
        + (candidate.body or "")
        + "\n"
    )


def _source_note_translated(
    config: Config,
    engine_factory: Callable[[str], LLMEngine],
    candidate: DigCandidate,
    explainer_note_name: str,
) -> tuple[str, str | None]:
    """非日本語ソースの対訳ノート(日本語地の文 + 原文折りたたみ。設計 06 §5.2)と、カードの
    🇯🇵 和訳で送る日本語の文(GH#708。原文の折りたたみを除いた訳文。無ければ None)。"""
    translation, japanese = _translate_body(config, engine_factory, candidate.body or "")
    frontmatter = {
        "id": candidate.item_id,
        "kind": "deepdive-source",
        "title": f"対訳:{candidate.title or '(タイトルなし)'}",
        "url": candidate.canonical_url,
        "author": candidate.author or "",
        "published": candidate.published_at or "",
        "fetched": candidate.fetched_date or "",  # 本文の取得日(GH#239)
        "note": "私的利用のための全訳。日本語が地の文、原文は節ごとの折りたたみ内",
    }
    # 対訳は LLM の出力で、原文の節も含む(GH#377)
    allowed = source_urls(candidate.body or "") | {candidate.canonical_url}
    note = render_frontmatter(frontmatter) + neutralize_untrusted_links(
        neutralize_markdown(
            f"\n{BILINGUAL_LEAD}解説と検証は [[{explainer_note_name}]] へ。"
            "原文は各節の折りたたみを開くと読めます。\n\n" + translation + "\n"
        ),
        allowed,
    )
    return note, japanese or None


def _card_text(
    config: Config,
    candidate: DigCandidate,
    draft: DigDraft,
    note_name: str,
    source_note_name: str | None,
    review: ReviewOutcome | None = None,
) -> str:
    """概要カード v4(設計 06 §5.3)。1 通・分割しない。parse_mode=HTML 前提で escape。"""
    title = escape_and_truncate(draft.title_ja, _CARD_TITLE_MAX)
    original = ""
    if candidate.title and candidate.title.strip() and candidate.title != draft.title_ja:
        original = f"({escape_and_truncate(candidate.title, _CARD_TITLE_MAX)})"
    if candidate.angle:
        label = f"観点「{escape_and_truncate(candidate.angle, 300)}」"
    elif candidate.on_demand:  # GH#388
        label = "⚡ 今すぐの依頼・観点なし"
    elif candidate.requested:
        label = "リプライ指定・観点なし"
    elif candidate.from_digest:  # 設計 06 §3 の ③(GH#349)
        label = "🤖 自動選出(今日の digest の上位)・観点なし"
    else:
        label = "🤖 自動選出(🔖新着)・観点なし"
    suffix = ""
    if source_note_name is not None:
        suffix = "(対訳あり)" if "対訳" in source_note_name else "(原文ノートあり)"
    # note_name はタイトル由来 slug を含み `&` 等が残る(FORBIDDEN_IN_SLUG の対象外)。
    # parse_mode=HTML で送るため未エスケープだと送信自体が 400 で恒久失敗する(Codex P1)
    note_path = escape_text(f"{config.obsidian.folder}/{DEEPDIVE_FOLDER}/{note_name}.md")
    note_line = f"📄 ノート: {note_path}{suffix}"
    if review is not None:  # 別 AI のレビューの結果(GH#153。固定の文言だけ)
        note_line = f"{_review_card_line(review)}\n{note_line}"
    if config.dig.answer_daily_cap > 0:  # 質問への返事(GH#126)
        guide = "💬 リプライで質問すると答えます。感想・結論は take として記録します"
    else:
        # 返事をしない設定では LLM が分けないので、take としては記録しない(GH#106)
        guide = "💬 リプライは感想として記録されます"
    return (
        f"🔎 深掘り #{candidate.item_id}「{title}」{original}\n"
        f"✍️ 書き手: {escape_and_truncate(draft.writer_stance, _CARD_STANCE_MAX)}\n"
        f"{label}\n"
        "\n"
        "あなたにとって\n"
        f"{escape_and_truncate(draft.for_you, _CARD_FOR_YOU_MAX)}\n"
        "\n"
        "世の中にとって\n"
        f"{escape_and_truncate(draft.for_world, _CARD_FOR_WORLD_MAX)}\n"
        "\n"
        f"{_card_quotes(draft)}"
        f"{note_line}\n"
        f"{guide}"
    )


def _card_json(draft: DigDraft, *, excerpts: bool) -> str:
    """外のアプリへ渡すカードの中身(ADR 0008。欄の形は設計 01 §7)。

    Telegram のカードと同じ材料を、escape も長さの打ち切りもせずに欄へ分ける。excerpts=False
    (X の投稿)なら引用を入れない。引用への一言は引用が無いと意味を成さないので、一緒に外す。
    """
    quotes = draft.quotes if excerpts else []
    return json.dumps(
        {
            "title": draft.title_ja.strip(),
            "writer_stance": draft.writer_stance.strip(),
            "for_you": draft.for_you.strip(),
            "for_world": draft.for_world.strip(),
            "quotes": [
                {"text": _quote_text(quote).strip(), "why": quote.why.strip()} for quote in quotes
            ],
        },
        ensure_ascii=False,
    )


def _card_quotes(draft: DigDraft) -> str:
    """カードの「原文から」の欄(GH#394)。引用は Telegram の blockquote、一言はその下の 1 行。"""
    if not draft.quotes:
        return ""
    lines = ["原文から"]
    for quote in draft.quotes:
        text = escape_and_truncate(" ".join(_quote_text(quote).split()), _CARD_QUOTE_MAX)
        why = escape_and_truncate(" ".join(quote.why.split()), _CARD_QUOTE_WHY_MAX)
        lines.append(f"<blockquote>{text}</blockquote>")
        lines.append(f"→ {why}")
    return "\n".join(lines) + "\n\n"


def _note_slug(candidate: DigCandidate) -> str:
    # 原文タイトルの無い item(X の投稿)は、分析の日本語の見出しから名前を付ける(GH#167)。
    # ノート名は台帳(dig_results.note_name)に残して引くので、既存のノートとの対応は崩れない
    for text in (candidate.title, candidate.title_ja):
        slug = FORBIDDEN_IN_SLUG.sub("-", text or "").strip("-")[:40]
        if slug:
            return slug
    return "untitled"
