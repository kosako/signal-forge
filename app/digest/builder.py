"""digest 生成(設計 01 §8 / 03 §6)。

- 1 暦日(JST)1 行。生成済みなら skip、--force で置換(digest_date UNIQUE が冪等キー)。
  置換は配信と同じロック(deliver.lock)で配信と直列にする(GH#333)
- 通常: ランキング選抜(min_score 未満は載せない。0 件なら「該当なし」)
- degraded: 当日候補(当日に分析された候補)の分析が LLM 全滅(全件 degraded)のとき、
  当日候補をタイトルのみで最大 max_items 件(min_score は適用しない — 無配信より劣化配信。
  設計 00 §6)。閾値に届かず analyzed のまま残る過去の記事は判定にも劣化配信にも入れない(GH#175)
- 障害の空(GH#191): 分析の段が失敗した日(hold_if_empty)に載せる記事が無ければ(ランキングも
  劣化配信も 0 件)、「該当なし」として確定せず DigestHeldError を送出する(行を作らない)。確定すると
  復旧後の同じ日の再実行が skip し、回復した分析の結果が届かないため
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping, Sequence

from app.config import Config
from app.deliver_lock import delivery_lock
from app.jst import jst_day_bounds_utc, today_jst
from app.language import language_mark
from app.models import (
    EXTRACTION_FAILED_NOTE,
    FOCUS_HEADING,
    NEWS_HEADING,
    FocusEntry,
    NewsSection,
    focus_names,
    focus_to_json,
    link_label,
)
from app.ranking import RankedItem, digest_candidates, rank_for_digest

# 🔖 保存節(GH#99)の表示上限。超過は件数のみ示す(全件は Obsidian の Items ノートへ)
BOOKMARK_SECTION_MAX = 10


class DigestHeldError(RuntimeError):
    """分析の段が失敗した日に載せる記事が無かった(GH#191)。障害の空なので digest を確定しない。

    送出の前に同じトランザクションを ROLLBACK する(--force の旧採用 item の復帰も戻り、
    既存の digest はそのまま残る)。
    """


def generate_digest(
    conn: sqlite3.Connection,
    config: Config,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    force: bool = False,
    news: NewsSection | None = None,
    focus: list[FocusEntry] | None = None,
    focus_items: Mapping[int, int] | None = None,
    hold_if_empty: bool = False,
    digest_date: str | None = None,
) -> int | None:
    """当日ダイジェストを生成し digests.id を返す(skip 時は None)。

    news: 冒頭の「今日の IT ニュース」節(GH#75・GH#413)。付加機能なので None 可(節を省く)。
    focus: 冒頭の「🎯 今の重点」(GH#433)。digests.focus_json に写す。None・空なら行を出さない。
    focus_items: 今の重点に当たる記事(item_id → 話題の id。GH#433 の 4 本目)。focus の話題の
    ものだけを使い、ランキングがその記事の点を足す。
    hold_if_empty: 分析の段が失敗した日。載せる記事が無ければ DigestHeldError(GH#191)。
    digest_date: 保存する対象日(JST)。省略時は当日。

    --force は配信と同じロック(deliver.lock)を置換のトランザクションの前に取り、先の配信が
    終わるまで待つ(GH#333)。配信は最初に読んだ記事を送り続けて最後に id だけで送信済みにする
    ので、途中で置き換えると新しい世代が届かないまま送信済みになり、台帳にも世代が混ざる。
    置換でない生成はロックを取らない(新しい行を足すだけで、配信中の digest の内容・配信状態・
    台帳を変えない。生成済みなら何も変えずに skip する)。
    """
    if not force:
        return _generate_digest(
            conn,
            config,
            logger,
            run_id=run_id,
            force=False,
            news=news,
            focus=focus,
            focus_items=focus_items,
            hold_if_empty=hold_if_empty,
            digest_date=digest_date,
        )
    # 当日の行があるかはロックの中で読む(取る前に読むと、待つ間に変わった状態で置換しうる)
    with delivery_lock(
        conn,
        logger,
        run_id=run_id,
        stage="digest",
        wait_message="配信が実行中のため、終わるのを待ってから置換する",
    ):
        return _generate_digest(
            conn,
            config,
            logger,
            run_id=run_id,
            force=True,
            news=news,
            focus=focus,
            focus_items=focus_items,
            hold_if_empty=hold_if_empty,
            digest_date=digest_date,
        )


def _generate_digest(
    conn: sqlite3.Connection,
    config: Config,
    logger: logging.Logger,
    *,
    run_id: str | None,
    force: bool,
    news: NewsSection | None,
    focus: list[FocusEntry] | None,
    focus_items: Mapping[int, int] | None,
    hold_if_empty: bool,
    digest_date: str | None,
) -> int | None:
    """generate_digest の本体(--force のときは delivery_lock の中で呼ぶ)。"""
    if digest_date is None:
        digest_date = today_jst()
    # 置換の準備(旧採用 item の復帰)から新 digest 確定までを同一トランザクションで行う。
    # existing の読みもロック取得後に行う(取得前の読みだと、並行実行時に stale な
    # item_ids を基準に置換してしまう。id 維持の UPDATE 化で UNIQUE 衝突による
    # 検出も効かないため、読み自体をロック内に置く。Codex must)
    conn.execute("BEGIN IMMEDIATE")
    # ログは try の外で出す(COMMIT 後の try 内でログ例外が起きると、終了済み
    # トランザクションへの ROLLBACK が元例外をマスクする。Codex should)
    digest_id: int | None = None
    try:
        existing = conn.execute(
            "SELECT id, item_ids, bookmark_item_ids FROM digests WHERE digest_date = ?",
            (digest_date,),
        ).fetchone()
        skipped = bool(existing and not force)
        old_ids: list[int] = []
        if skipped:
            conn.execute("COMMIT")  # 変更なしで閉じる
        else:
            if existing:
                # --force 置換: 旧 digest 採用 item(🔖保存節の分も)を候補(analyzed)に
                # 戻してから再ランキング(戻さないと旧採用分が新 digest から黙って消える)。
                # 配信台帳は今の世代を空にする(次の deliver が全通を送り直す)
                old_ids = json.loads(existing["item_ids"]) + json.loads(
                    existing["bookmark_item_ids"] or "[]"
                )
                if old_ids:
                    placeholders = ",".join("?" * len(old_ids))
                    conn.execute(
                        f"UPDATE items SET status = 'analyzed' "
                        f"WHERE id IN ({placeholders}) AND status = 'digested'",
                        old_ids,
                    )
                # 前の世代の行は消さず、置換の印(superseded_at)を付けて残す。Telegram に残る
                # 前のメッセージへのリプライの帰属と、再選抜で外れた記事の感想の投影に使う(GH#190)
                conn.execute(
                    "UPDATE digest_messages "
                    "SET superseded_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                    "WHERE digest_id = ? AND superseded_at IS NULL",
                    (existing["id"],),
                )
                # digests 行は DELETE せず id を維持して下の UPDATE で上書きする。
                # digest_notes(日次感想 = 恒久記録。GH#96)が digest_id を参照しており、
                # DELETE は FK 違反(CASCADE にすると感想が消える)。置換後も同じ
                # digest_date への感想として意味が保たれるため id 維持が正しい

            # 当日候補の最新分析がすべて degraded なら通常ランキングを使わない(min_score=0 等の
            # 許容設定でも degraded 配信の契約を守る)
            ranked = _all_degraded_candidates(conn, config, digest_date, old_ids)
            degraded_digest = bool(ranked)
            if not degraded_digest:
                # 今の重点に当たる記事の点を足す(GH#433)。digest に出す重点の話題のものだけ
                focus_ids = {entry.topic_id for entry in focus or []}
                ranked = rank_for_digest(
                    conn,
                    config,
                    focus_items={
                        item_id: topic_id
                        for item_id, topic_id in (focus_items or {}).items()
                        if topic_id in focus_ids
                    },
                    include_item_ids=old_ids,
                    digest_date=digest_date,
                )
            if hold_if_empty and not ranked:
                # 分析の障害の空を「該当なし」として確定しない(GH#191)。下の except が
                # ROLLBACK して送出する(--force の旧採用 item の復帰も戻す)
                raise DigestHeldError(
                    "分析の段(analyze・extract)の失敗で載せる記事が無いため、"
                    "当日の digest を確定しない"
                )

            # 🔖 保存節(GH#99): ランキング外の must-include 別枠。台帳(bookmark_item_ids)
            # 未掲載のブックマーク item を保存順(新しい順)で全件載せる。リンク列で
            # 分析に依存しないため degraded 配信でも付ける
            bookmarks = _pending_bookmark_items(
                conn, exclude_digest_id=existing["id"] if existing else None
            )
            # ニュース節は degraded 配信では付けない(分析が無いため意味を成さない)
            section = None if degraded_digest else news
            # 今の重点は分析に依存しない(興味シグナルから作る)ので、degraded 配信でも付ける
            focus_json = focus_to_json(focus) if focus else None
            markdown = _render_markdown(
                digest_date,
                ranked,
                degraded=degraded_digest,
                news=section,
                bookmarks=bookmarks,
                focus=focus,
            )
            # trend_markdown はリンクを含まないプレーンテキスト、trend_json は出来事とリンクの
            # 記事の id(Telegram のヘッダがリンク付きで組む。GH#413)
            trend = section.plain_text() if section else None
            trend_json = section.to_json() if section else None
            item_ids = [item.item_id for item in ranked]
            bookmark_item_ids = [row["item_id"] for row in bookmarks]
            if existing:
                # --force 置換は id 維持の上書き。配信状態は新規行と同じ初期値へ戻す
                # (戻さないと置換後の deliver が「配信済み」として skip する)
                conn.execute(
                    """
                    UPDATE digests SET
                        run_id = ?,
                        generated_at = strftime('%Y-%m-%dT%H:%M:%SZ','now'),
                        status = ?, markdown = ?, item_ids = ?, item_count = ?,
                        delivery_status = 'pending', sent_at = NULL, trend_markdown = ?,
                        trend_json = ?, bookmark_item_ids = ?, focus_json = ?
                    WHERE id = ?
                    """,
                    (
                        run_id,
                        "degraded" if degraded_digest else "ok",
                        markdown,
                        json.dumps(item_ids),
                        len(item_ids),
                        trend,
                        trend_json,
                        json.dumps(bookmark_item_ids),
                        focus_json,
                        existing["id"],
                    ),
                )
                digest_id = existing["id"]
            else:
                digest_id = conn.execute(
                    """
                    INSERT INTO digests
                        (digest_date, run_id, status, markdown, item_ids, item_count,
                         trend_markdown, trend_json, bookmark_item_ids, focus_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        digest_date,
                        run_id,
                        "degraded" if degraded_digest else "ok",
                        markdown,
                        json.dumps(item_ids),
                        len(item_ids),
                        trend,
                        trend_json,
                        json.dumps(bookmark_item_ids),
                        focus_json,
                    ),
                ).lastrowid
            for item_id in item_ids + bookmark_item_ids:
                conn.execute("UPDATE items SET status = 'digested' WHERE id = ?", (item_id,))
            conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise

    if skipped:
        logger.info(
            "digest 生成済みのため skip(置換は --force)",
            extra={"run_id": run_id, "stage": "digest"},
        )
        return None

    logger.info(
        "digest 生成",
        extra={
            "run_id": run_id,
            "stage": "digest",
            "extra": {
                "items": len(item_ids),
                "bookmarks": len(bookmark_item_ids),
                "degraded": degraded_digest,
            },
        },
    )
    return digest_id


def _pending_bookmark_items(
    conn: sqlite3.Connection, *, exclude_digest_id: int | None = None
) -> list[sqlite3.Row]:
    """🔖 保存節に未掲載のブックマーク保存アイテムを保存順(新しい順)で返す(GH#99)。

    掲載済み判定は item の status でなく **bookmark_item_ids 台帳**で行う。配信済み
    (digested)の既存 item に後からブックマークが付く合流ケースでも、保存節・export に
    必ず一度は現れるため(status 基準だと恒久に落ちる。Codex レビュー P2)。
    --force 置換では自分自身の旧台帳を除外して再導出する(exclude_digest_id)。
    status は analyzed / digested のみ(分析前・blocklist skip・error は掲載しない)。
    """
    return conn.execute(
        """
        SELECT items.id AS item_id, items.title, items.canonical_url,
               (SELECT a.title_ja FROM analyses AS a WHERE a.item_id = items.id
                ORDER BY a.analyzed_at DESC, a.id DESC LIMIT 1) AS title_ja,
               (SELECT MAX(observed_at) FROM x_signals
                WHERE x_signals.kind = 'bookmark' AND x_signals.item_id = items.id
               ) AS marked_at
        FROM items
        WHERE items.status IN ('analyzed', 'digested')
          AND items.id IN (
            SELECT item_id FROM x_signals
            WHERE kind = 'bookmark' AND item_id IS NOT NULL
          )
          AND items.id NOT IN (
            SELECT listed.value
            FROM digests, json_each(digests.bookmark_item_ids) AS listed
            WHERE digests.bookmark_item_ids IS NOT NULL
              AND digests.id <> COALESCE(?, -1)
              AND listed.value IS NOT NULL
          )
        ORDER BY marked_at DESC, items.id DESC
        """,
        (exclude_digest_id,),
    ).fetchall()


def _all_degraded_candidates(
    conn: sqlite3.Connection, config: Config, digest_date: str, replaced_ids: list[int]
) -> list[RankedItem]:
    """LLM 全滅判定: 当日候補全件の最新分析が degraded なら、当日候補をタイトルのみで返す。

    候補はランキングと同じ集合(digest_candidates。ブックマーク紐付けの item を含まない。GH#99)。
    当日候補 = そのうち最新の分析が digest_date(JST)に行われたもの。閾値に届かなかった前日までの
    記事も、公開から 3 日ほどは候補に残るので、候補全体で見ると当日の全滅が隠れる(GH#175)。
    当日候補が無い(当日の分析が無い)ときは全滅としない(通常のランキングに任せる)。
    """
    start, end = jst_day_bounds_utc(digest_date)
    candidates = digest_candidates(
        conn, config, include_item_ids=replaced_ids, digest_date=digest_date
    )
    rows = [row for row in candidates if start <= row["analyzed_at"] < end]
    if not rows or any(row["degraded"] == 0 for row in rows):
        return []
    return [
        RankedItem(
            item_id=row["item_id"],
            analysis_id=row["analysis_id"],
            source_id=row["source_id"],
            source_label=row["source_label"],
            title=row["title"],
            canonical_url=row["canonical_url"],
            score=0.0,
            summary="",
            category="その他",
            recommendation_reason="",
            implication="",
            degraded=True,
            source_language=row["source_language"],
        )
        for row in rows[: config.digest.max_items]
    ]


NO_ITEMS_LINE = "本日は基準(min_score)を満たすアイテムがありませんでした。"


def md_link(title: str, url: str) -> str:
    """Markdown リンクを安全に組む(外部由来 title の []・URL の () で構造を壊さない)。"""
    safe_title = title.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    safe_url = url.replace("(", "%28").replace(")", "%29")
    return f"[{safe_title}]({safe_url})"


def _render_news_markdown(news: NewsSection) -> list[str]:
    """出来事ごとに見出し・要約・報道元のリンク(host 名。URL は items の正規 URL)を並べる。"""
    lines = [f"## {NEWS_HEADING}"]
    for event in news.events:
        lines.append(f"- {event.label}")
        lines.append(f"  {event.summary}")
        links = " / ".join(md_link(link_label(link.url), link.url) for link in event.links)
        lines.append(f"  {links}")
    return lines


def render_head(
    digest_date: str,
    *,
    degraded: bool,
    news: NewsSection | None = None,
    focus: list[FocusEntry] | None = None,
) -> list[str]:
    """本文の、🔖 の節より前の行。取り下げ(app/withdraw_mixed.py)が、台帳との照合にも使う。"""
    lines = [f"# 朝のダイジェスト {digest_date}", ""]
    if degraded:
        lines.append("> ⚠️ LLM 分析が失敗したため、タイトルのみの degraded 配信です。")
        lines.append("")
    names = focus_names(focus or [])
    # 今の重点(GH#433)。今日の IT ニュースの見出しと同じく、vault に書く前に neutralize する
    if names:
        lines.append(f"{FOCUS_HEADING}: " + "・".join(names))
        lines.append("")
    if news:  # 「今日の IT ニュース」節を全体感として冒頭に(GH#75・GH#413)
        lines.extend(_render_news_markdown(news))
        lines.append("")
    return lines


def render_bookmarks(bookmarks: Sequence[sqlite3.Row | Mapping[str, str | None]]) -> list[str]:
    """🔖 保存節の行(must-include の別枠。GH#99)。無ければ空。"""
    if not bookmarks:
        return []
    lines = [f"## 🔖 保存({len(bookmarks)}件)"]
    for row in bookmarks[:BOOKMARK_SECTION_MAX]:
        title = row["title_ja"] or row["title"] or row["canonical_url"]
        lines.append(f"- {md_link(title, row['canonical_url'])}")
    if len(bookmarks) > BOOKMARK_SECTION_MAX:
        lines.append(f"- …他 {len(bookmarks) - BOOKMARK_SECTION_MAX} 件(Items ノートに保存済み)")
    return [*lines, ""]


def _render_markdown(
    digest_date: str,
    items: list[RankedItem],
    *,
    degraded: bool,
    news: NewsSection | None = None,
    bookmarks: list[sqlite3.Row] = (),
    focus: list[FocusEntry] | None = None,
) -> str:
    lines = render_head(digest_date, degraded=degraded, news=news, focus=focus)
    lines += render_bookmarks(bookmarks)
    if not items:
        lines.append(NO_ITEMS_LINE)
        return "\n".join(lines)

    for position, item in enumerate(items, start=1):
        # 見出しは日本語タイトル優先(analyze-v002)。degraded / v001 世代は原文に fallback
        title = item.title_ja or item.title or "(タイトルなし)"
        lines.append(f"## {position}. {title}")
        source = f"- ソース: {item.source_label} / スコア: {item.score:.0f}"
        mark = language_mark(item.source_language)  # 元の記事の言語(GH#439。日本語は出さない)
        lines.append(f"{source} / {mark}" if mark else source)
        lines.append(f"- URL: {item.canonical_url}")  # DB 正規 URL のみ(LLM 出力 URL 不使用)
        if not degraded:
            lines.append(f"- カテゴリ: {item.category}")
            if item.extraction_failed and not item.degraded:
                lines.append(f"- {EXTRACTION_FAILED_NOTE}")
            lines.append("")
            lines.append(item.summary)
            lines.append("")
            lines.append(f"**推薦理由**: {item.recommendation_reason}")
            lines.append(f"**示唆**: {item.implication}")
        lines.append("")
    return "\n".join(lines)
