"""取り下げた記事と調査(withdrawals。migration 063)を見分ける SQL の条件(GH#763・GH#768)。

取り下げた記事の行は、文を消した後も残す(id が別の記事に使われるため)。次の 3 つは、文を消した
だけでは同じ記事をまた選ぶので、この条件で除く。対象の一覧は設計 07 §7。

- 反応・感想・分析の行から、毎回計算し直す一覧
- Telegram のボタンと返信の受け付け(閉じた依頼も、押し直すと受け付け直すため)
- 作り終えたものの書き出しと送信(済んだ印の無い行を選ぶため。送っていないものに印は付けない)

受け付けでは、書くのと同じトランザクションの中で調べる。書き出しと送信では、1 件ごとに選び直す
(app.db.each_row)。先にまとめて調べると、その後に取り下げた記事を書くか送ってしまうため。

記事・キュー・依頼の status で仕事を選ぶ段には使わない(文を消すときに status を閉じる)。

記録を消せば戻るので、広く取る。文を消す対象は app/withdraw.py が狭く決める。

引数は SQL の式かテーブルの別名で、値は渡さない。scripts/kpi/05-spot-check.sql は sqlite3 で
直接流すので、同じ条件をそこにも書いてある。
"""

from __future__ import annotations

import re
import sqlite3

# 文を消した所に書く語(app/withdraw_mixed.py)。空にできない列と、番号を残す見出しに使う
ERASED = "(取り下げ)"
# 消した話題の名前は、この後ろに focus_topics.id を付ける。名前は UNIQUE。空白が 2 つ続く名前は
# app/focus.py の clean_name が作らないので、「(取り下げ)」で始まる普通の話題とも重ならない
ERASED_TOPIC = f"{ERASED}  "
# normalize_url が X の投稿をそろえる形。そろえる前の www つきの行は、本番に残っていない(設計 01 §4)
POST_URL = "https://x.com/i/web/status/"
# path が無いか、root の / だけの URL
_ROOT_URL = re.compile(r"([^/?#]+://[^/?#]+)/?((?:[?#].*)?)", re.S)


def withdrawn_item(item_id: str) -> str:
    """item_id(items.id を表す式)の記事が取り下げ済み。"""
    return f"EXISTS (SELECT 1 FROM withdrawals AS w WHERE w.kind = 'item' AND w.ref_id = {item_id})"


def is_withdrawn_item(conn: sqlite3.Connection, item_id: int) -> bool:
    """items.id の記事が取り下げ済みか。"""
    row = conn.execute(f"SELECT {withdrawn_item('?')} AS found", (item_id,)).fetchone()
    return bool(row["found"])


def erased_topics(conn: sqlite3.Connection) -> set[int]:
    """文を消した今の重点の話題(focus_topics.id)。"""
    rows = conn.execute("SELECT id FROM focus_topics WHERE name = ? || id", (ERASED_TOPIC,))
    return {row["id"] for row in rows}


def withdrawn_investigation(table: str) -> str:
    """news_investigations(別名 table)の調査が取り下げ済みか、取り下げた記事を材料にしている。"""
    return (
        "EXISTS (SELECT 1 FROM withdrawals AS w"
        f" WHERE (w.kind = 'investigation' AND w.ref_id = {table}.id)"
        " OR (w.kind = 'item' AND w.ref_id IN"
        f" (SELECT material.value FROM json_each({table}.item_ids) AS material)))"
    )


def withdrawn_signal(table: str) -> str:
    """x_signals(別名 table)の投稿か、その投稿のブックマークが指す記事が取り下げ済み。

    取り下げた記事が X のソースの行なら、external_id も投稿の id として見る。リンク付きの投稿を
    ブックマークした行は、リンク先の記事として取り下げても、その投稿のシグナルを除く。どちらの
    求めで記録したかは残っていないので、材料から除く一覧では広い方に合わせる。
    """
    return (
        "EXISTS (SELECT 1 FROM withdrawals AS w JOIN items AS wi ON wi.id = w.ref_id"
        " JOIN sources AS ws ON ws.id = wi.source_id WHERE w.kind = 'item' AND ("
        f"wi.canonical_url = '{POST_URL}' || {table}.tweet_id"
        f" OR (ws.type = 'x' AND wi.external_id = {table}.tweet_id)"
        " OR wi.id IN (SELECT same.item_id FROM x_signals AS same"
        f" WHERE same.tweet_id = {table}.tweet_id)))"
    )


def is_withdrawn_post(conn: sqlite3.Connection, tweet_id: str) -> bool:
    """X の投稿が、withdrawn_signal の意味で取り下げ済みか(取り込みと検索の入口が使う)。"""
    row = conn.execute(
        f"SELECT {withdrawn_signal('post')} AS found FROM (SELECT ? AS tweet_id) AS post",
        (tweet_id,),
    ).fetchone()
    return bool(row["found"])


def is_withdrawn_url(conn: sqlite3.Connection, url: str) -> bool:
    """正規化した URL(normalize_url の戻り値)の記事か投稿が取り下げ済みか。"""
    if url.startswith(POST_URL) and is_withdrawn_post(conn, url.removeprefix(POST_URL)):
        return True
    return withdrawn_item_at(conn, url) is not None


def withdrawn_item_at(conn: sqlite3.Connection, url: str) -> int | None:
    """正規化した URL の記事が取り下げ済みなら、その items.id。取り下げていなければ None。

    同じ文の記事に重ねた行(duplicate)は、親の記事が取り下げ済みなら、親の id を返す。
    """
    row = conn.execute(
        "SELECT w.ref_id FROM items JOIN withdrawals AS w"
        " ON w.kind = 'item' AND w.ref_id IN (items.id, items.dup_of_item_id)"
        " WHERE items.canonical_url IN (?, ?) ORDER BY w.ref_id LIMIT 1",
        stored_urls(url),
    ).fetchone()
    return None if row is None else row["ref_id"]


def stored_urls(url: str) -> tuple[str, str]:
    """items.canonical_url で、url と同じ記事とみなす 2 つの形。違いが無ければ、同じ値を 2 つ返す。

    path の無い URL は、今は root の / を付けるが、GH#682 より前の行は付けないまま残る(設計 01 §4)。
    どちらの形を渡しても、両方を返す。ほかの差は同じとみなさない(保存した URL をもう一度正規化すると
    別の記事の URL になることがある)。URL を読めなかった行は元の文字列を持つので、分解して
    組み立て直さず、/ だけを足すか除く。
    """
    root = _ROOT_URL.fullmatch(url)
    return (f"{root[1]}/{root[2]}", root[1] + root[2]) if root else (url, url)
