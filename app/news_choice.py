"""今日の IT ニュースの出来事の「気になる」と「見送る」の台帳(GH#825。ADR 0008 の決定 7)。

- 出来事ごとに 1 行で、後から選んだ方が今の状態になる。材料の記事には何も記録しない
- 反応(signals)には書かず、集計にも記事選びにも使わない
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Literal

from app.models import NewsEntry, parse_news_json

Choice = Literal["useful", "skip"]


def event_key(event: NewsEntry) -> str:
    """出来事の中身(見出し・要約・材料の記事)から作る値。調査の状態や番号が変わっても変わらない。"""
    content = json.dumps([event.label, event.summary, event.source_ids])
    return hashlib.sha256(content.encode()).hexdigest()[:16]


def current_event(
    conn: sqlite3.Connection, digest_id: int, position: int, key: str
) -> NewsEntry | None:
    """配信の position 番目(1 から)の出来事。今の中身が key と違えば None(配信を作り直した後など)。

    書き込むときは、同じトランザクションの中で呼ぶ(確認と記録の間に、配信を作り直させない)。
    """
    row = conn.execute("SELECT trend_json FROM digests WHERE id = ?", (digest_id,)).fetchone()
    events = (parse_news_json(row["trend_json"]) if row is not None else None) or []
    if position > len(events) or event_key(events[position - 1]) != key:
        return None
    return events[position - 1]


def choose_news(
    conn: sqlite3.Connection, digest_id: int, position: int, key: str, choice: Choice
) -> bool:
    """出来事に記録する。今の中身が key と違えば、書かずに False(current_event)。"""
    if current_event(conn, digest_id, position, key) is None:
        return False
    conn.execute(
        "INSERT INTO news_choices (digest_id, event_key, choice) VALUES (?, ?, ?)"
        " ON CONFLICT (digest_id, event_key) DO UPDATE"
        " SET choice = excluded.choice, chosen_at = excluded.chosen_at",
        (digest_id, key, choice),
    )
    return True


def news_choices(conn: sqlite3.Connection) -> dict[tuple[int, str], str]:
    """(配信の id, 出来事の値)→ 選んだ方。読むだけ。"""
    rows = conn.execute("SELECT digest_id, event_key, choice FROM news_choices")
    return {(row["digest_id"], row["event_key"]): row["choice"] for row in rows}
