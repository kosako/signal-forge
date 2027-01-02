"""ランキング式 v1(設計 03 §6)。LLM 出力後に決定的に合成する。

score = clamp(relevance × novelty係数 − negativeペナルティ − 鮮度減点 − 重複ペナルティ, 0, 100)

- 算出した score は digest 直前に analyses.total_score へ書き戻す(生産者はここのみ)
- 選抜: score 降順で最大 digest.max_items 件。min_score 未満は載せない。
  同一ソース上限 max_per_source 件(超過は次点繰上げ)
- 今の重点(GH#433 の 4 本目): 今の重点に当たる記事(app/focus_match.py が選ぶ)のうち、点の高い
  `[focus].bonus_items` 件の点に `[focus].score_bonus` を足す。min_score は足す前の点で見る
  (重点でも質の下限は守る)。並びは足した後の点で、同点(100 で揃ったときなど)は足す前の点の順
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.config import Config
from app.jst import jst_day_bounds_utc, today_jst

# 重点に当たるかを LLM に聞く候補の上限(点の高い順。GH#433)
FOCUS_POOL_MAX = 60


@dataclass(frozen=True)
class RankedItem:
    item_id: int
    analysis_id: int
    source_id: int
    source_label: str
    title: str | None
    canonical_url: str
    score: float
    summary: str
    category: str
    recommendation_reason: str
    implication: str
    degraded: bool
    # 日本語見出し(analyze-v002)。None = v001 世代 / degraded(表示は原文 title に fallback)
    title_ja: str | None = None
    # 記事の本文を読めずに分析した(analyses.extraction_failed。GH#240・GH#729)。表示用
    extraction_failed: bool = False
    # 元の記事の言語(analyses.source_language。GH#439)。表示用。None = 未判定
    source_language: str | None = None
    # 今の重点に当たる記事なら、その話題の id(GH#433)。点を足したかどうかは問わない
    focus_topic_id: int | None = None


def rank_for_digest(
    conn: sqlite3.Connection,
    config: Config,
    *,
    focus_items: Mapping[int, int] | None = None,
    include_item_ids: Collection[int] = (),
    digest_date: str | None = None,
) -> list[RankedItem]:
    """候補(digest_candidates)をスコアリングし、配信候補(選抜済み)を返す。

    total_score の書き戻しは候補全件に対して行う(選抜外too。週次レビューの分析材料)。
    focus_items は今の重点に当たる記事(item_id → 話題の id。GH#433)。点の高い順に
    `[focus].bonus_items` 件の点に `[focus].score_bonus` を足す(total_score も足した点)。
    include_item_ids と digest_date は digest_candidates に渡す。
    """
    focus_items = dict(focus_items or {})
    scored = _scored(conn, config, include_item_ids, digest_date)
    scored = _apply_focus_bonus(scored, config, focus_items)

    for row, _base, score in scored:
        conn.execute(
            "UPDATE analyses SET total_score = ? WHERE id = ?",
            (_clamp(score), row["analysis_id"]),
        )

    return _select(scored, config, focus_items)


def focus_pool(
    conn: sqlite3.Connection,
    config: Config,
    *,
    include_item_ids: Collection[int] = (),
    digest_date: str | None = None,
) -> list[sqlite3.Row]:
    """今の重点に当たるかを LLM に聞く候補(GH#433)。点の高い順に FOCUS_POOL_MAX 件まで。

    点を足すと上位に届きうる記事だけを聞く: 足す前の点が min_score 以上で、点の順に選んだときの
    最後の記事の点から score_bonus を引いた点以上。上位に入る記事も聞く(足す件数の上限
    `bonus_items` は点の高い重点の記事から使うため)。degraded は聞かない。include_item_ids は
    候補に戻してから順位を付け直す記事(`--force` で置き換える digest の記事。GH#433)。
    """
    scored = _scored(conn, config, include_item_ids, digest_date)
    selected = _select([(row, score, score) for row, score in scored], config, {})
    floor = config.ranking.min_score
    if len(selected) >= config.digest.max_items:
        floor = max(floor, selected[-1].score - config.focus.score_bonus)
    pool = [(row, score) for row, score in scored if not row["degraded"] and _clamp(score) >= floor]
    pool.sort(key=lambda pair: (-pair[1], pair[0]["item_id"]))
    return [row for row, _score in pool[:FOCUS_POOL_MAX]]


def _scored(
    conn: sqlite3.Connection,
    config: Config,
    include_item_ids: Collection[int],
    digest_date: str | None,
) -> list[tuple[sqlite3.Row, float]]:
    """候補と、足す前の生の点(新しさ・否定・鮮度・重複を当てた後。clamp 前)。"""
    rows = digest_candidates(
        conn, config, include_item_ids=include_item_ids, digest_date=digest_date
    )
    # 生スコアで合成し、clamp は全ペナルティ適用後に1回だけ(設計 03 §6 の式どおり。
    # 途中 clamp すると novelty 係数 >1.0 等の許容設定で結果がズレる)
    scored = [(row, _base_score(row, config)) for row in rows]
    return _apply_topic_dup_penalty(scored, config)


def digest_candidates(
    conn: sqlite3.Connection,
    config: Config,
    *,
    include_item_ids: Collection[int] = (),
    digest_date: str | None = None,
) -> list[sqlite3.Row]:
    """digest の候補(status='analyzed' で新しい items)を最新の分析と一緒に item_id 順で返す。

    新しい = digest_date(省略時は今日。JST)の 0 時までの `[analysis].freshness_hours` 時間より後に
    公開された(GH#777)。選外の記事は analyzed のまま残るので、期限が無いと、何日も前の記事が今日の
    記事を重複の減点で落とす。「今」でなく 0 時から数えるので、同じ日の再走で候補が減らず、事前選別
    (stage1 の鮮度)を同じ日に通った記事も落ちない。公開の時刻が無い記事と、本人が入れた URL
    (manual)は、事前選別が鮮度で落とさないので、分析した時刻で見る。公開の時刻が分析した時刻より
    後の記事(日時を誤ったフィード)も、分析した時刻で見る(GH#891)。

    通常のランキングと LLM 全滅(degraded)の判定は同じ集合を見る必要があるので、候補の条件は
    ここにだけ置く(GH#112)。全滅の判定はこのうち当日に分析されたものだけを見る
    (analyzed_at で絞るのは builder 側。GH#175)。include_item_ids は期限によらず候補に入れる記事
    (`--force` で置き換える digest の記事。analyzed に戻す前に読む focus_pool(GH#433)のため、
    digested でも入れる)。
    """
    day_start = datetime.fromisoformat(jst_day_bounds_utc(digest_date or today_jst())[0])
    oldest = day_start - timedelta(hours=config.analysis.freshness_hours)
    include = [int(item_id) for item_id in include_item_ids]
    include_marks = ",".join("?" * len(include))
    return conn.execute(
        f"""
        SELECT items.id AS item_id, items.source_id, items.title, items.canonical_url,
               items.published_at,
               sources.type AS source_type, sources.type || ':' || sources.name AS source_label,
               analyses.id AS analysis_id, analyses.relevance_score, analyses.novelty,
               analyses.negative_labels, analyses.topic, analyses.title_ja, analyses.summary,
               analyses.category, analyses.recommendation_reason, analyses.implication,
               analyses.degraded, analyses.extraction_failed, analyses.source_language,
               analyses.analyzed_at
        FROM items
        JOIN sources ON sources.id = items.source_id
        JOIN analyses ON analyses.id = (
            SELECT id FROM analyses WHERE item_id = items.id
            ORDER BY analyzed_at DESC, id DESC LIMIT 1
        )
        WHERE (
            items.status = 'analyzed'
            -- min の片方が NULL なら NULL。未来の公開の時刻は分析した時刻に置き換える
            AND COALESCE(
                min(
                    CASE WHEN sources.type <> 'manual' THEN items.published_at END,
                    analyses.analyzed_at
                ),
                analyses.analyzed_at
            ) >= ?
            OR items.status IN ('analyzed', 'digested') AND items.id IN ({include_marks})
          )
          -- ブックマーク紐付けのある item は候補に入れない(ランキングにも全滅の判定にも。
          -- must-include の別枠。判定は x_signals の紐付け = 既存 item への合流(RSS 等と
          -- canonical 重複)でも属性が失われない。GH#99)
          AND NOT EXISTS (
            SELECT 1 FROM x_signals
            WHERE x_signals.kind = 'bookmark' AND x_signals.item_id = items.id
          )
        ORDER BY items.id
        """,
        [oldest.strftime("%Y-%m-%dT%H:%M:%SZ"), *include],
    ).fetchall()


def _base_score(row: sqlite3.Row, config: Config) -> float:
    r = config.ranking
    novelty_factor = {
        "new": r.novelty_new,
        "update": r.novelty_update,
        "known": r.novelty_known,
    }[row["novelty"]]
    negative_count = len(json.loads(row["negative_labels"]))
    return (
        row["relevance_score"] * novelty_factor
        - negative_count * r.negative_penalty
        - _freshness_penalty(row, config)
    )


def _freshness_penalty(row: sqlite3.Row, config: Config) -> float:
    """24h以内=0 / 24〜48h / 48〜72h。manual は常に 0。

    published_at 不明(NULL)も 0(判定不能に減点しない — stage1 の方針と同じ)。分析した時刻より
    後の published_at は、分析した時刻とみなす(GH#891)。
    """
    if row["source_type"] == "manual" or row["published_at"] is None:
        return 0.0
    published_at = min(row["published_at"], row["analyzed_at"])
    published = datetime.strptime(published_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    age_hours = (datetime.now(UTC) - published).total_seconds() / 3600
    if age_hours < 24:
        return 0.0
    if age_hours < 48:
        return config.ranking.freshness_penalty_24_48
    return config.ranking.freshness_penalty_48_72


def _apply_topic_dup_penalty(
    scored: list[tuple[sqlite3.Row, float]], config: Config
) -> list[tuple[sqlite3.Row, float]]:
    """候補の中で topic 一致(完全一致・前後空白除去)の2件目以降に −penalty。

    最高 score の1件を残す(除外はしない)。同点は item_id 昇順で先勝ち(決定性)。
    """
    by_topic: dict[str, list[int]] = {}
    for index, (row, _score) in enumerate(scored):
        topic = (row["topic"] or "").strip()
        if topic:
            by_topic.setdefault(topic, []).append(index)

    result = list(scored)
    for indexes in by_topic.values():
        if len(indexes) < 2:
            continue
        best = max(indexes, key=lambda i: (result[i][1], -result[i][0]["item_id"]))
        for i in indexes:
            if i != best:
                row, score = result[i]
                result[i] = (row, score - config.ranking.topic_dup_penalty)
    return result


def _apply_focus_bonus(
    scored: list[tuple[sqlite3.Row, float]], config: Config, focus_items: Mapping[int, int]
) -> list[tuple[sqlite3.Row, float, float]]:
    """(row, 足す前の点, 足した後の点)。重点の記事のうち、足す前の点が min_score 以上で点の高い
    bonus_items 件に score_bonus を足す(同点は item_id 昇順)。"""
    focus = sorted(
        (
            (row, score)
            for row, score in scored
            if row["item_id"] in focus_items and _clamp(score) >= config.ranking.min_score
        ),
        key=lambda pair: (-pair[1], pair[0]["item_id"]),
    )
    boosted = {row["item_id"] for row, _score in focus[: config.focus.bonus_items]}
    bonus = config.focus.score_bonus
    return [
        (row, score, score + bonus if row["item_id"] in boosted else score) for row, score in scored
    ]


def _select(
    scored: list[tuple[sqlite3.Row, float, float]],
    config: Config,
    focus_items: Mapping[int, int],
) -> list[RankedItem]:
    # min_score は足す前の点で見る(重点の点を足しても質の下限は守る。GH#433)
    eligible = [
        (row, _clamp(final), _clamp(base))
        for row, base, final in scored
        if _clamp(base) >= config.ranking.min_score
    ]
    # score 降順、同点は足す前の点(clamp 後)の順、なお同点は item_id 昇順(決定性)。足さない記事は
    # 足す前と後が同じなので、今までの順(score が同じなら item_id 順)のまま
    eligible.sort(key=lambda t: (-t[1], -t[2], t[0]["item_id"]))

    selected: list[RankedItem] = []
    per_source: dict[int, int] = {}
    for row, score, _base in eligible:
        if len(selected) >= config.digest.max_items:
            break
        if per_source.get(row["source_id"], 0) >= config.ranking.max_per_source:
            continue  # 次点繰上げ(ソース上限超過はスキップして次へ)
        per_source[row["source_id"]] = per_source.get(row["source_id"], 0) + 1
        selected.append(
            RankedItem(
                item_id=row["item_id"],
                analysis_id=row["analysis_id"],
                source_id=row["source_id"],
                source_label=row["source_label"],
                title=row["title"],
                canonical_url=row["canonical_url"],
                score=score,
                summary=row["summary"],
                category=row["category"],
                recommendation_reason=row["recommendation_reason"],
                implication=row["implication"],
                degraded=bool(row["degraded"]),
                title_ja=row["title_ja"],
                extraction_failed=bool(row["extraction_failed"]),
                source_language=row["source_language"],
                focus_topic_id=focus_items.get(row["item_id"]),
            )
        )
    return selected


def _clamp(score: float) -> float:
    return max(0.0, min(100.0, score))
