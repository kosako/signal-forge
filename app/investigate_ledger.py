"""出来事の調査(GH#415。設計 06 §9)の依頼の台帳(news_investigations)の受け付け側。

poller(ヘッダの「🔎 N」のボタン)と起動係(answer_worker)が使う。app.investigate は Telegram の
組み立て(app.delivery.telegram)を読み込む。app.delivery は読み込むと poller を読み込むので、
poller が app.investigate を直に読むと循環する。台帳の受け付けの関数だけをここに分け、DB と
models だけに依存させる(取り出し・記帳・生成は app.investigate)。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Literal

from app.models import NewsEntry, parse_news_json
from app.withdrawals import withdrawn_investigation

RequestOutcome = Literal[
    "accepted",
    "requested",
    "running",
    "unsent",
    "done",
    "no_sources",
    "withdrawn",
    "repeated",
    "failed",
]


def request_investigation(
    conn: sqlite3.Connection,
    digest_id: int,
    generation_key: str,
    event_index: int,
    entry: NewsEntry,
    *,
    callback_id: str | None = None,
    telegram: bool = True,
) -> RequestOutcome:
    """出来事の調査を依頼する。同じ世代の同じ番号の出来事は 1 回だけ作る。

    戻り値は accepted(受け付けた)・requested / running(受け付け済みで、待っている / 作っている)・
    unsent(作り終えたが、公開か送信がまだ)・done(カードを送ったか、Telegram には送らない調査を
    作り終えた)・no_sources(材料の記事が無い)・
    withdrawn(材料の記事か、その出来事の調査を取り下げた。設計 07 §7)・
    repeated(取り下げる前に受け付けた依頼の、callback の再配達か、待っている・作っている間の
    押し直し。または、失敗した後に外のアプリから頼み直した調査への、前の callback の再配達。
    どちらもカードを送らない)・
    failed(同じ callback の再配達で、その依頼は失敗して閉じている)。失敗した依頼は、もう一度押せば
    受け付け直す。unsent は作り直さず、台帳から公開・送信を進める。

    callback_id はヘッダのボタンを押した callback の id(GH#415 の 4 本目。手で頼む CLI は None)。
    受け付けたとき・受け付け済みと答えたときに行に残し、同じ callback の再配達では受け付け直さない
    (poller が答えた後、offset を保存する前に止まったとき。押し直した callback は id が違う)。
    telegram = カードと、作れなかった知らせを Telegram に送るか。外のアプリからの依頼は False
    (GH#827)。1 つの出来事の行を両方の依頼元が共有する。送らない依頼に Telegram からも頼まれたら、
    送るように変える(作り終えていれば unsent になる)。逆に、Telegram から頼まれた依頼を、外の
    アプリの依頼で送らないようにはしない。失敗した依頼の頼み直しは、頼み直した側に合わせる。
    呼び出し側はトランザクションの中で呼ぶ(状態の確認と反映の間に別の実行が書かない)。
    """
    if not entry.source_ids:
        return "no_sources"
    item_ids = json.dumps(entry.source_ids)
    find = (
        "SELECT id, status, message_id, request_callback_id, telegram FROM news_investigations"
        " WHERE digest_id = ? AND generation_key = ? AND event_index = ?"
    )
    row = conn.execute(find, (digest_id, generation_key, event_index)).fetchone()
    withdrawn = conn.execute(
        "SELECT 1 FROM (SELECT ? AS item_ids, ? AS id) AS event"
        f" WHERE {withdrawn_investigation('event')}",
        (item_ids, row and row["id"]),
    ).fetchone()
    redelivered = row and callback_id is not None and row["request_callback_id"] == callback_id
    if withdrawn:
        waiting = row and row["telegram"] and row["status"] in ("requested", "running")
        return "repeated" if redelivered or waiting else "withdrawn"
    if redelivered:  # 受け付け直さない
        # 失敗した後に外のアプリから頼み直した調査は、送る・送ったとは答えない
        elsewhere = not row["telegram"] and row["status"] != "failed"
        return "repeated" if elsewhere else _current_outcome(row)
    if row is None:
        conn.execute(
            "INSERT INTO news_investigations (digest_id, generation_key, event_index, label, "
            "summary, item_ids, request_callback_id, telegram) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                digest_id,
                generation_key,
                event_index,
                entry.label,
                entry.summary,
                item_ids,
                callback_id,
                int(telegram),
            ),
        )
        return "accepted"
    if callback_id is not None:
        conn.execute(
            "UPDATE news_investigations SET request_callback_id = ? WHERE id = ?",
            (callback_id, row["id"]),
        )
    if row["status"] == "failed":
        retried = conn.execute(
            "UPDATE news_investigations SET status = 'requested', "
            "requested_at = strftime('%Y-%m-%dT%H:%M:%SZ','now'), started_at = NULL, "
            "finished_at = NULL, failure = NULL, telegram = ? WHERE id = ? AND status = 'failed'",
            (int(telegram), row["id"]),
        ).rowcount
        return "accepted" if retried else "requested"
    if telegram and not row["telegram"]:
        conn.execute("UPDATE news_investigations SET telegram = 1 WHERE id = ?", (row["id"],))
        row = conn.execute(find, (digest_id, generation_key, event_index)).fetchone()
    return _current_outcome(row)


def _current_outcome(row: sqlite3.Row) -> RequestOutcome:
    if row["status"] == "done" and row["telegram"] and row["message_id"] is None:
        return "unsent"
    return row["status"]


def investigated_indexes(conn: sqlite3.Connection, digest_id: int, generation_key: str) -> set[int]:
    """そのヘッダで調査を受け付けた(か、作った)出来事の番号。✓ に使う。

    外のアプリからだけ頼まれた調査には付けない(押せば、カードが届く)。
    """
    return {
        row["event_index"]
        for row in conn.execute(
            "SELECT event_index FROM news_investigations WHERE digest_id = ? "
            "AND generation_key = ? AND status != 'failed' AND telegram = 1",
            (digest_id, generation_key),
        )
    }


def delivered_event_generation(
    conn: sqlite3.Connection, digest_id: int, position: int, entry: NewsEntry
) -> str | None:
    """今の配信のヘッダで届けた出来事の世代(generation_key)。届けた写しが entry と違えば None。

    ヘッダのボタンと同じ世代に積むため、外のアプリからの依頼(GH#827)が使う。
    """
    header = conn.execute(
        "SELECT id, news_json FROM digest_messages WHERE digest_id = ? "
        "AND item_id IS NULL AND news_json IS NOT NULL AND superseded_at IS NULL",
        (digest_id,),
    ).fetchone()
    sent = (parse_news_json(header["news_json"]) or []) if header is not None else []
    if position > len(sent) or sent[position - 1] != entry:
        return None
    return f"header:{header['id']}"


def cli_investigation_event(
    conn: sqlite3.Connection, digest_date: str, event_index: int
) -> tuple[int, str, NewsEntry] | None:
    """CLI の対象。最新の調査ボタン付きヘッダ、未配信なら現在の trend を読む。"""
    digest = conn.execute(
        "SELECT id, trend_json FROM digests WHERE digest_date = ?", (digest_date,)
    ).fetchone()
    if digest is None:
        return None
    header = conn.execute(
        "SELECT id, news_json FROM digest_messages WHERE digest_id = ? "
        "AND item_id IS NULL AND news_json IS NOT NULL ORDER BY id DESC LIMIT 1",
        (digest["id"],),
    ).fetchone()
    if header is not None:
        generation_key = f"header:{header['id']}"
        entries = parse_news_json(header["news_json"]) or []
    else:
        trend_json = digest["trend_json"]
        if trend_json is None:
            return None
        generation_key = f"trend:{hashlib.sha256(trend_json.encode()).hexdigest()}"
        entries = parse_news_json(trend_json) or []
    if not 1 <= event_index <= len(entries):
        return None
    return digest["id"], generation_key, entries[event_index - 1]


def has_investigation_requests(conn: sqlite3.Connection) -> bool:
    """作っていない依頼か、作り始めた印の残った依頼があるか。

    poller が `intel dig-now` を起動する合図(今すぐの深掘りの has_now_requests と同じ)。印の残った
    依頼は、作っている途中か、前の実行が途中で止まったもの。作っている途中なら、起動した dig-now は
    ロックが取れずに何もせず終わる。止まったものは、起動した dig-now が失敗として閉じて知らせる。
    """
    return (
        conn.execute(
            "SELECT 1 FROM news_investigations WHERE status IN ('requested', 'running') LIMIT 1"
        ).fetchone()
        is not None
    )


def has_unsent_investigations(conn: sqlite3.Connection) -> bool:
    """作り終えて、公開か、Telegram への送信がまだの調査があるか(中断した分の再開の合図)。"""
    return (
        conn.execute(
            "SELECT 1 FROM news_investigations AS v"
            " WHERE v.status = 'done' AND v.message_id IS NULL"
            " AND (v.telegram = 1 OR v.published_at IS NULL)"
            f" AND NOT {withdrawn_investigation('v')} LIMIT 1"
        ).fetchone()
        is not None
    )
