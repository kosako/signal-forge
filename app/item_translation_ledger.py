"""記事の和訳(GH#719。設計 06 §10)の依頼の台帳(item_translations)の受け付け側。

和訳の生成(app.item_translation)は、対訳の生成(app.body_translation)と一緒に
app.delivery.telegram を読み込む。Telegram のボタンの側から生成を直に読むと循環するので、台帳の
受け付けと、和訳できる記事かの判定だけをここに分ける(出来事の調査の app.investigate_ledger と同じ)。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Literal, NamedTuple

from app.config import Config
from app.dig import has_material
from app.jst import JST, jst_day_bounds_utc
from app.language import detect_language
from app.normalize import is_x_url
from app.withdrawals import is_withdrawn_item, withdrawn_item

RequestOutcome = Literal[
    "accepted",
    "requested",
    "running",
    "unsent",
    "done",
    "unavailable",
    "withdrawn",
    "repeated",
    "capped",
]

# 送り終えていない行(訳した和訳か、作れなかった知らせ)。purge が和訳を消した行も含める(送る側が
# 期限切れとして閉じ、知らせる)。同じメッセージで頼み直された後の知らせは
# 送らない(新しい依頼の和訳より後に、古い失敗の知らせが届かないように)。取り下げた記事の和訳と
# 知らせも送らない(設計 07 §7)。外のアプリからの依頼(返信先が無い)は、送らずに終わる
UNSENT = f"""
    reply_to_message_id IS NOT NULL AND sent_at IS NULL
    AND (status = 'done' OR (status = 'failed' AND NOT EXISTS (
      SELECT 1 FROM item_translations AS newer
      WHERE newer.item_id = item_translations.item_id
        AND newer.reply_to_message_id = item_translations.reply_to_message_id
        AND newer.id > item_translations.id
    )))
    AND NOT {withdrawn_item("item_translations.item_id")}
"""


class TranslationSource(NamedTuple):
    """和訳の材料。作ってある和訳(ready_text と、訳した時刻の ready_at)か、訳す本文(body)。"""

    body: str | None
    ready_text: str | None
    ready_at: str | None


def translation_source(
    conn: sqlite3.Connection, config: Config, item_id: int
) -> TranslationSource | None:
    """その記事の和訳の材料。和訳しない記事と、取り下げた記事(設計 07 §7)なら None。

    ボタンを付けるとき・依頼を受けるとき・作るときの 3 か所が、この 1 つの判定を使う。
    - X の投稿は和訳しない(2026-12-22 のユーザーの判断)。X の本文は 7 日で消す決まり(GH#2)だが、
      和訳を Telegram に送ると、その文がチャットに残り続けるため。RSS の記事が X の投稿を指すことも
      あるので、ソースの種類ではなく URL で見る
    - 本文が材料に足り(has_material)、言語が日本語以外と決まる記事だけを対象にする。言語は記事に
      出す「🌐 英語」の印と同じ判定(detect_language)で決め、決まらない本文(短い日本語の記事、
      取り出しに失敗した PDF の中身など)は訳さない
    - 同じ記事の和訳が残っていれば(ほかのメッセージで作ったもの・深掘りの対訳)、訳さずにそれを
      使う。本文が先に消えていても使える。保存の期間を過ぎた本文と和訳は、purge が消す前でも
      使わない(GH#826)。深掘りの対訳は、その本文の言語が日本語以外と決まった
      ものだけを使う(上と同じ条件。GH#765)
    """
    row = conn.execute(
        "SELECT items.canonical_url, documents.extracted_text FROM items "
        "LEFT JOIN documents ON documents.item_id = items.id "
        "AND documents.expires_at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now') "
        f"WHERE items.id = ? AND NOT {withdrawn_item('items.id')}",
        (item_id,),
    ).fetchone()
    if row is None or is_x_url(row["canonical_url"]):
        return None
    body = row["extracted_text"]
    if body and (not has_material(body, config) or detect_language(body) in (None, "ja")):
        return None
    ready = conn.execute(
        """
        SELECT * FROM (
          SELECT translation_ja, translated_at AS ready_at FROM item_translations
          WHERE item_id = :item AND translation_ja IS NOT NULL
          UNION ALL
          SELECT translation_ja, created_at FROM dig_results
          WHERE item_id = :item AND translation_ja IS NOT NULL AND bilingual_language IS NOT NULL
        )
        WHERE ready_at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-' || :days || ' days')
        ORDER BY ready_at DESC LIMIT 1
        """,
        {"item": item_id, "days": config.retention.cache_ttl_days},
    ).fetchone()
    if ready is not None:
        return TranslationSource(None, ready["translation_ja"], ready["ready_at"])
    return TranslationSource(body, None, None) if body else None


def translatable_items(
    conn: sqlite3.Connection, config: Config, item_ids: Iterable[int]
) -> set[int]:
    """item のうち、和訳のボタンを付けるもの。和訳をしない設定(1 日の上限が 0)なら空。"""
    if config.dig.translation_daily_cap <= 0:
        return set()
    return {i for i in item_ids if translation_source(conn, config, i) is not None}


def request_translation(
    conn: sqlite3.Connection,
    config: Config,
    item_id: int,
    message_id: int | None,
    *,
    now: datetime | None = None,
) -> RequestOutcome:
    """記事の和訳を依頼する。message_id は返信先(押されたメッセージ)。None なら外のアプリからで、
    Telegram には送らない(ADR 0008)。

    外のアプリは和訳を一覧から読むので、読める和訳が残っていれば、依頼を足さずに done と答える。
    終わっていない依頼があれば、Telegram から頼まれたものでも、足さずにその状態を答える。

    戻り値は accepted(受け付けた)・requested / running(受け付け済みで、待っている / 作っている)・
    unsent(作り終えたが、送り終えていない)・done(送った)・unavailable(和訳しない記事か、本文の保存の
    期間が過ぎた)・withdrawn(取り下げた記事。設計 07 §7)・repeated(取り下げる前に受け付け、まだ
    閉じていない依頼の押し直し)・capped(1 日の上限に達した)。失敗した依頼は、もう一度頼めば
    受け付け直す。
    呼び出し側はトランザクションの中で呼ぶ(状態の確認と反映の間に別の実行が書かない)。受け付けた
    時刻はここで 1 回だけ決め、上限の数え方と記帳に使う(ロックを待つ間に JST の日付が変わっても、
    数えた日と記帳した日がずれない)。now は test が時刻を決めるときだけ渡す。
    """
    now = now or datetime.now(UTC)
    if message_id is None:
        row = conn.execute(
            "SELECT status FROM item_translations "
            "WHERE item_id = ? AND status IN ('requested', 'running') ORDER BY id DESC LIMIT 1",
            (item_id,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT status, sent_at FROM item_translations "
            "WHERE item_id = ? AND reply_to_message_id = ? AND status <> 'failed'",
            (item_id, message_id),
        ).fetchone()
    if is_withdrawn_item(conn, item_id):
        return "repeated" if row is not None and row["status"] != "done" else "withdrawn"
    if row is not None:
        if row["status"] != "done":
            return row["status"]
        return "unsent" if row["sent_at"] is None else "done"
    source = translation_source(conn, config, item_id)
    if source is None:
        return "unavailable"
    if message_id is None and source.ready_text is not None:
        return "done"
    today = now.astimezone(JST).date().isoformat()
    if requests_on(conn, today) >= config.dig.translation_daily_cap:
        return "capped"
    conn.execute(
        "INSERT INTO item_translations (item_id, reply_to_message_id, requested_at) "
        "VALUES (?, ?, ?)",
        (item_id, message_id, now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")),
    )
    return "accepted"


def requests_on(conn: sqlite3.Connection, day: str) -> int:
    """その JST 暦日に受け付けた依頼の数(1 日の上限の判定。失敗した依頼も数える)。"""
    return conn.execute(
        "SELECT count(*) AS n FROM item_translations WHERE requested_at >= ? AND requested_at < ?",
        jst_day_bounds_utc(day),
    ).fetchone()["n"]


def has_translation_requests(conn: sqlite3.Connection) -> bool:
    """作っていない依頼か、作り始めた印の残った依頼があるか。

    poller が `intel translate` を起動する合図。印の残った依頼は、作っている途中か、前の実行が途中で
    止まったもの。作っている途中なら、起動した実行はロックが取れずに何もせず終わる。
    """
    return (
        conn.execute(
            "SELECT 1 FROM item_translations WHERE status IN ('requested', 'running') LIMIT 1"
        ).fetchone()
        is not None
    )


def has_unsent_translations(conn: sqlite3.Connection) -> bool:
    """作り終えたが、Telegram に送り終えていない和訳(か、作れなかった知らせ)があるか。"""
    return (
        conn.execute(f"SELECT 1 FROM item_translations WHERE {UNSENT} LIMIT 1").fetchone()
        is not None
    )


def translation_accepted(conn: sqlite3.Connection, item_id: int, message_id: int) -> bool:
    """そのメッセージの和訳を受け付けてあるか(盤面の ✓)。作れなかった依頼は押し直せるので除く。"""
    return (
        conn.execute(
            "SELECT 1 FROM item_translations "
            "WHERE item_id = ? AND reply_to_message_id = ? AND status <> 'failed'",
            (item_id, message_id),
        ).fetchone()
        is not None
    )


def latest_digest_message(conn: sqlite3.Connection, item_id: int) -> int | None:
    """その記事を最後に送ったダイジェストのメッセージ(`intel translate --item` の返信先)。"""
    row = conn.execute(
        "SELECT message_id FROM digest_messages WHERE item_id = ? ORDER BY id DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    return row["message_id"] if row is not None else None
