"""今日の IT ニュース(GH#75 の「今日のトレンド」を GH#413 で出来事の単位にした)。

その日(JST)の非 degraded 分析を読み、IT 業界の全体にとって大きい出来事を 3〜6 個選んで
日本語でまとめる。出来事ごとに、報じた記事のリンクを最大 MAX_LINKS 本付ける。ダイジェスト冒頭
(Telegram ヘッダメッセージ + Obsidian markdown)に載せ、「全体感を掴む → 個別アイテム → 深掘り」の
入口にする。下の 10 件(関心で選ぶ)とは別に、関心の低い大きいニュースもここで拾う。

- 付加機能: 失敗・対象少数は None を返して節を省く(digest 本体は止めない)
- 入力の各フィールドは未検証データ。nonce フェンス + sanitize で data として扱う
- item_ids は幻の id を allowlist で排除(接地確認。接地の無い出来事は捨てる)
- リンクの URL は items の正規 URL だけ(LLM の出力の URL は使わない)。どの記事をリンクにするかは
  コードが決める(X の投稿を後ろにし、同じ host は 1 本)
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
from collections.abc import Iterable
from contextlib import nullcontext
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, Field

from app.analysis.llm import (
    DEFAULT_TIMEOUT_S,
    LLMEngine,
    LLMError,
    OptionalLLMBudget,
    complete_with_retry,
)
from app.jst import jst_day_bounds_utc, today_jst
from app.models import (
    NEWS_MAX_EVENTS,
    NEWS_MAX_LINKS,
    NEWS_MAX_SOURCES,
    NewsEvent,
    NewsLink,
    NewsSection,
    link_host,
)
from app.prompting import fill_template, sanitize
from app.withdrawals import withdrawn_item

PROMPT_VERSION = "trend-v004"
PROMPT_PATH = Path(__file__).resolve().parent.parent.parent / "prompts" / f"{PROMPT_VERSION}.md"

MIN_ITEMS = 5  # これ未満は全体の出来事として意味が出ないので節を省く
# LLM 入力の上限(コスト・文脈保護)。1 日の分析の件数(日次上限。既定 150)より大きくして、
# 関心の低い大きいニュースを relevance の順で削らない(GH#413)
MAX_INPUT_ITEMS = 200
MAX_EVENTS = NEWS_MAX_EVENTS
MAX_LABEL = 40  # 見出しの字数。prompt で指示し、超えた分は応答を読むときに切る
# prompt(v004) の 120 字は目標で、code では強制しない。160 字は Telegram の
# ヘッダ 1 通を 4096 字に収める安全網。超過時は十分な長さの文末を優先する。
MAX_SUMMARY = 160
# 文末が前半にしかない場合は大半の内容を捨てず、上限近くまで残す。
MIN_SUMMARY_SENTENCE_LENGTH = MAX_SUMMARY // 2
MAX_LINKS = NEWS_MAX_LINKS
# 個人の投稿の host。報道の記事・公式の発表より後ろに回す(リンクの順だけで、外しはしない)
_SOCIAL_HOSTS = frozenset({"x.com", "twitter.com", "mobile.twitter.com"})


def _cut_label(value: object) -> object:
    """長い見出しを字数に切る。検証で弾くと、1 件が 1 字超えただけで全部の出来事を失う(GH#864)。"""
    if isinstance(value, str) and len(value) > MAX_LABEL:
        value = value.strip()
        if len(value) > MAX_LABEL:
            return value[: MAX_LABEL - 1].rstrip() + "…"
    return value


class TrendTheme(BaseModel):
    label: Annotated[str, BeforeValidator(_cut_label)] = Field(max_length=MAX_LABEL)
    summary: str
    item_ids: list[int]


class TrendSummary(BaseModel):
    themes: list[TrendTheme]


def synthesize_trend(
    conn: sqlite3.Connection,
    engine: LLMEngine,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    digest_date: str | None = None,
    optional_llm_budget: OptionalLLMBudget | None = None,
    fallback_enabled: bool = False,
) -> NewsSection | None:
    """対象日の分析から今日の IT ニュースの節を作る。日付省略時は当日。

    対象少数・失敗・接地なしは None。

    出来事の文字列は markup を含まない(consumer 側で escape/整形する)。
    """
    rows = _fetch_today_items(conn, digest_date)
    if len(rows) < MIN_ITEMS:
        logger.info(
            "トレンド対象が少数のため節を省略",
            extra={"run_id": run_id, "stage": "digest", "extra": {"items": len(rows)}},
        )
        return None
    rows = rows[:MAX_INPUT_ITEMS]
    nonce = secrets.token_hex(4)
    prompt = _build_prompt(rows, nonce)
    timeout_s = (
        optional_llm_budget.timeout_s(fallback_enabled=fallback_enabled)
        if optional_llm_budget
        else DEFAULT_TIMEOUT_S
    )
    if timeout_s is None:
        logger.warning(
            f"trend LLM を省略(上限 {optional_llm_budget.limit_s} 秒、"
            f"残り {optional_llm_budget.remaining_s:.1f} 秒)",
            extra={"run_id": run_id, "stage": "digest"},
        )
        return None
    try:
        with optional_llm_budget.measure() if optional_llm_budget else nullcontext():
            result = complete_with_retry(engine, prompt, TrendSummary, timeout_s=timeout_s)
    except LLMError as e:
        # 付加機能なので失敗しても digest 本体は止めない(節を省くだけ)
        logger.warning(
            f"トレンド synthesis 失敗(節を省略): {e}",
            extra={"run_id": run_id, "stage": "digest"},
        )
        return None
    return _section(result, {row["item_id"]: row for row in rows})


def _fetch_today_items(
    conn: sqlite3.Connection, digest_date: str | None = None
) -> list[sqlite3.Row]:
    """対象日 JST に分析された非 degraded アイテム(最新分析)。relevance 上位から。

    上限も持つ(未来時刻・時計ずれの分析を翌日ぶんとして拾わない)。'digested' 済みの
    item も含む(--force 再生成時に当日分を落とさない。status で絞らず analyzed_at で絞る)。
    取り下げた記事は、作り直すときも材料にしない(設計 07 §7)。
    """
    if digest_date is None:
        digest_date = today_jst()
    start, end = jst_day_bounds_utc(digest_date)
    return conn.execute(
        f"""
        SELECT items.id AS item_id, items.canonical_url, items.published_at,
               sources.type || ':' || sources.name AS source_label,
               a.title_ja, a.summary, a.topic, a.category, a.relevance_score
        FROM items
        JOIN sources ON sources.id = items.source_id
        JOIN analyses a ON a.id = (
            SELECT id FROM analyses WHERE item_id = items.id
            ORDER BY analyzed_at DESC, id DESC LIMIT 1
        )
        WHERE a.degraded = 0 AND a.analyzed_at >= ? AND a.analyzed_at < ?
          -- ブックマークは過去の任意時点の内容のため「今日のトレンド」に混ぜない
          -- (合流ケースでも属性が残るよう x_signals の紐付けで判定。GH#99)
          AND NOT EXISTS (
            SELECT 1 FROM x_signals
            WHERE x_signals.kind = 'bookmark' AND x_signals.item_id = items.id
          )
          AND NOT {withdrawn_item("items.id")}
        ORDER BY a.relevance_score DESC, items.id
        """,
        (start, end),
    ).fetchall()


def _build_prompt(rows: list[sqlite3.Row], nonce: str) -> str:
    template = PROMPT_PATH.read_text(encoding="utf-8")
    items = "\n".join(
        f"[id={row['item_id']}] "
        + " | ".join(
            [
                sanitize(row["title_ja"] or "(タイトルなし)", 120, nonce),
                f"summary: {sanitize(row['summary'], 200, nonce)}",
                "published_at: "
                + (
                    sanitize(row["published_at"], 30, nonce)
                    if row["published_at"] is not None
                    else "(不明)"
                ),
                f"topic: {sanitize(row['topic'], 60, nonce)}",
                f"category: {sanitize(row['category'], 40, nonce)}",
                f"source: {sanitize(row['source_label'], 60, nonce)}",
                # 自前の数値(外部由来でない)。出来事の大きさが同じくらいのときだけ使わせる
                f"relevance: {round(row['relevance_score'])}",
            ]
        )
        for row in rows
    )
    mapping = {
        "items": items,
        "schema": json.dumps(TrendSummary.model_json_schema(), ensure_ascii=False),
        "nonce": nonce,
    }
    return fill_template(template, mapping)


def _section(result: TrendSummary, rows_by_id: dict[int, sqlite3.Row]) -> NewsSection | None:
    """接地のある出来事(一覧にある id を 1 つ以上含む)だけを節にする。

    要約は MAX_SUMMARY で切り詰めて、ヘッダ 1 通が Telegram の上限を超えないようにする。
    """
    events: list[NewsEvent] = []
    for theme in result.themes:
        label = theme.label.strip()
        summary = theme.summary.strip()
        # 出来事を報じた記事は、リンクにしない分も材料として残す(出来事の調査。GH#415)。リンクも
        # 残した材料から選ぶ(どの記事をもとにした出来事か、材料だけで分かるように。GH#763)
        sources = tuple(i for i in dict.fromkeys(theme.item_ids) if i in rows_by_id)
        sources = sources[:NEWS_MAX_SOURCES]
        links = _pick_links(sources, rows_by_id)
        if not label or not summary or not links:  # 幻の id だけの出来事を排除
            continue
        if len(summary) > MAX_SUMMARY:
            sentence_end = 0
            for index, char in enumerate(summary[:MAX_SUMMARY]):
                if char in "。｡．！？" or (
                    char in ".!?" and (index + 1 == len(summary) or summary[index + 1].isspace())
                ):
                    sentence_end = index + 1
            summary = (
                summary[:sentence_end]
                if sentence_end >= MIN_SUMMARY_SENTENCE_LENGTH
                else summary[: MAX_SUMMARY - 1].rstrip() + "…"
            )
        events.append(NewsEvent(label=label, summary=summary, links=links, sources=sources))
        if len(events) >= MAX_EVENTS:
            break
    return NewsSection(events=tuple(events)) if events else None


def _pick_links(
    item_ids: Iterable[int], rows_by_id: dict[int, sqlite3.Row]
) -> tuple[NewsLink, ...]:
    """出来事のリンクにする記事を、一覧にある id から最大 MAX_LINKS 本選ぶ。

    LLM の並べた順(報道・公式を先に)を保ったまま、X の投稿を後ろに回す。同じ host は 1 本にする
    (同じサイトの記事を並べても報道元が増えないため)。
    """
    rows: list[sqlite3.Row] = []
    for item_id in dict.fromkeys(item_ids):  # 重複を除き、順を保つ
        row = rows_by_id.get(item_id)
        if row is not None:
            rows.append(row)
    rows.sort(key=lambda row: link_host(row["canonical_url"]) in _SOCIAL_HOSTS)  # 安定ソート
    links: list[NewsLink] = []
    hosts: set[str] = set()
    for row in rows:
        host = link_host(row["canonical_url"])
        if not host or host in hosts:
            continue
        hosts.add(host)
        links.append(NewsLink(item_id=row["item_id"], url=row["canonical_url"]))
        if len(links) >= MAX_LINKS:
            break
    return tuple(links)
