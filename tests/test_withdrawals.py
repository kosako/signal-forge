"""取り下げた記事・投稿・調査を、毎回計算し直す一覧が選ばない(GH#768・設計 07 §7)。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app import focus, weekly
from app.analysis.review import pending_reviews, unreviewed_count
from app.analysis.trend import _fetch_today_items
from app.config import Config
from app.db import apply_migrations, connect
from app.delivery.surveys import _followup_targets, on_backlog, pending_dig_items
from app.dig import queue_item_ids
from app.insights import author_insights, recent_signals, render_insights, topic_insights
from app.keep_list import render_kept
from app.withdrawals import is_withdrawn_post, is_withdrawn_url, withdrawn_signal

DAY = "2026-12-20"  # JST
AT = "2026-12-20T02:00:00Z"
NOW = datetime(2026, 12, 20, 3, 0, tzinfo=UTC)
TARGET, CONTROL = "対象", "対照"
POST = "https://x.com/i/web/status/"
SPOT_CHECK = Path(__file__).resolve().parent.parent / "scripts/kpi/05-spot-check.sql"


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed'), ('x', 'x:bookmark')")
    yield conn
    conn.close()


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(config_dir=tmp_path)


def add_item(
    conn, name: str, *, source: str = "feed", url: str | None = None, external_id: str | None = None
) -> int:
    url = url or f"https://a.example/{name}"
    item_id = conn.execute(
        "INSERT INTO items (source_id, external_id, url, canonical_url, title, content_hash, "
        "status) SELECT id, ?, ?, ?, ?, ?, 'analyzed' FROM sources WHERE name = ?",
        (external_id, url, url, f"原題 {name}", f"sha256:{name}", source),
    ).lastrowid
    conn.execute(
        "INSERT INTO analyses (item_id, title_ja, summary, category, topic, relevance_score, "
        "novelty, recommendation_reason, implication, degraded, engine, model, prompt_version, "
        "input_hash, analyzed_at) VALUES (?, ?, 's', '課題直結', ?, 80, 'new', 'r', 'i', 0, "
        "'codex-cli', 'm', 'v', ?, ?)",
        (item_id, name, f"話題 {name}", name, AT),
    )
    return item_id


def add_signal(conn, item_id: int, kind: str, value: str) -> None:
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (kind, item_id, value, DAY, AT),
    )


def add_x_signal(
    conn, kind: str, tweet_id: str, text: str | None, item_id: int | None = None
) -> None:
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, author_id, text_excerpt, observed_at, item_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (kind, tweet_id, text and text.split()[0], text, AT, item_id),
    )


def add_investigation(conn, label: str, item_ids: list[int], position: int) -> int:
    conn.execute(
        "INSERT OR IGNORE INTO digests (id, digest_date, markdown, item_ids, item_count) "
        "VALUES (1, ?, '', '[]', 0)",
        (DAY,),
    )
    return conn.execute(
        "INSERT INTO news_investigations (digest_id, event_index, label, summary, item_ids, "
        "requested_at) VALUES (1, ?, ?, '要約', ?, ?)",
        (position, label, json.dumps(item_ids), AT),
    ).lastrowid


def seed(conn, role: str, number: int) -> list[int]:
    """どの一覧にも 1 件以上が載るだけの行。文はすべて role で始める。記事の id を返す。"""
    react = {value: add_item(conn, f"{role} {value}") for value in weekly._REACTION_KINDS}
    for value, item_id in react.items():
        add_signal(conn, item_id, "reaction", value)
    read, dismissed, queued = (add_item(conn, f"{role} {n}") for n in ("読んだ", "不要", "キュー"))
    add_signal(conn, read, "followup_dig", "yes")
    conn.execute(
        "INSERT INTO dig_dismissals (item_id, dismissed_at) VALUES (?, ?)", (dismissed, AT)
    )
    conn.execute(
        "INSERT INTO dig_queue (item_id, status, source) VALUES (?, 'done', 'request')", (queued,)
    )
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (?)", (read,))
    conn.execute(
        "INSERT INTO item_notes (item_id, note, created_at) VALUES (?, ?, ?)",
        (read, f"{role} の感想", AT),
    )
    # 投稿を保存した記事。いいねとリポストの行は記事を指さない
    post = add_item(
        conn, f"{role} 投稿", source="x:bookmark", url=f"{POST}{number}", external_id=str(number)
    )
    add_x_signal(conn, "bookmark", str(number), None, post)
    add_x_signal(conn, "like", str(number), f"{role} いいね")
    add_x_signal(conn, "self_rt", str(number), f"{role} リポスト")
    # 手で足した投稿。external_id は無く、URL だけが投稿を指す
    pasted = add_item(conn, f"{role} 貼った投稿", source="manual", url=f"{POST}{number + 1}")
    add_x_signal(conn, "like", str(number + 1), f"{role} 貼った投稿のいいね")
    investigation = add_investigation(conn, f"{role} 出来事", [react["useful"]], number)
    topic = conn.execute("INSERT INTO focus_topics (name) VALUES (?)", (f"話題 {role}",)).lastrowid
    for ref, subject in enumerate(
        (f"item:{read}", f"tweet:{number + 1}", f"investigation:{investigation}"), start=number
    ):
        conn.execute(
            "INSERT INTO focus_evidence (signal_kind, signal_ref, topic_id, subject, observed_at) "
            "VALUES ('x_self_rt', ?, ?, ?, ?)",
            (ref + 1000, topic, subject, AT),
        )
    return [*react.values(), read, dismissed, queued, post, pasted]


def _titles(rows) -> list[str]:
    return [row["title_ja"] for row in rows]


def _queued(conn, config) -> list[str]:
    ids = json.dumps(sorted(queue_item_ids(conn)))
    return _titles(
        conn.execute(
            "SELECT title_ja FROM analyses WHERE item_id IN (SELECT value FROM json_each(?))",
            (ids,),
        )
    )


def _kept(conn, config) -> list[str]:
    return [line for line in render_kept(conn, config).splitlines() if line.startswith("■")]


def _spot_check(conn, config) -> list[str]:
    week_ago = "date('now', '+9 hours', '-7 days')"
    sql = SPOT_CHECK.read_text(encoding="utf-8")
    assert week_ago in sql
    return sorted(row["title"] for row in conn.execute(sql.replace(week_ago, f"'{DAY}'")))


def _examples(conn, config) -> list[str]:
    topics = [row["id"] for row in conn.execute("SELECT id FROM focus_topics ORDER BY id")]
    return [text for topic in topics for text in focus.topic_examples(conn, topic)]


def _weekly(kind: str) -> Callable:
    return lambda conn, config: [
        m.text for m in weekly.collect_signals(conn, NOW) if m.kind == kind
    ]


def _focus(kind: str) -> Callable:
    return lambda conn, config: [
        s.text for s in focus.collect_signals(conn, config, NOW) if s.kind == kind
    ]


# 反応・感想・分析の行から、毎回計算し直す一覧。足したら、ここにも足す
LISTS: dict[str, Callable[[sqlite3.Connection, Config], list[str]]] = {
    "夜の一覧": lambda conn, config: _titles(pending_dig_items(conn)),
    "追い掛け": lambda conn, config: _titles(_followup_targets(conn, DAY)),
    "夜の一覧で指定できる番号": _queued,
    "今日のニュース": lambda conn, config: _titles(_fetch_today_items(conn, DAY)),
    "分析の確かめ": lambda conn, config: _titles(pending_reviews(conn, DAY)),
    "保存版": _kept,
    "重点の例": _examples,
    "スポットチェック": _spot_check,
    "インサイトの著者": lambda conn, config: [a.author for a in author_insights(conn, config)],
    "インサイトの話題": lambda conn, config: [t.topic for t in topic_insights(conn, config)],
    "インサイトの直近": lambda conn, config: [
        row["text_excerpt"] for row in recent_signals(conn) if row["text_excerpt"]
    ],
    **{f"週の問い {kind}": _weekly(kind) for kind in weekly.SIGNAL_LABELS},
    **{f"重点 {kind}": _focus(kind) for kind in focus.KIND_LABELS},
}


def withdraw(conn, kind: str, *refs: int) -> None:
    conn.executemany(
        "INSERT INTO withdrawals (kind, ref_id) VALUES (?, ?)", [(kind, ref) for ref in refs]
    )


@pytest.mark.parametrize("name", LISTS)
def test_lists_leave_out_withdrawn_items(conn, config, name) -> None:
    targets = seed(conn, TARGET, 100)
    seed(conn, CONTROL, 200)
    before = LISTS[name](conn, config)
    kept = [text for text in before if TARGET not in text]
    assert kept and len(kept) < len(before)  # 対象と対照の両方が載っている

    withdraw(conn, "item", *targets)
    assert LISTS[name](conn, config) == kept

    conn.execute("DELETE FROM withdrawals")  # 間違えた記録は、消せば戻る
    assert LISTS[name](conn, config) == before


def test_counts_leave_out_withdrawn_items(conn, config) -> None:
    targets = seed(conn, TARGET, 100)
    controls = seed(conn, CONTROL, 200)
    assert unreviewed_count(conn, DAY) == len(targets) + len(controls)
    assert "(全 8 件" in render_insights(conn, config)
    listed = [row["item_id"] for row in pending_dig_items(conn)]
    withdraw(conn, "item", *targets)
    assert unreviewed_count(conn, DAY) == len(controls)
    assert "(全 4 件" in render_insights(conn, config)
    assert [i for i in listed if on_backlog(conn, i)] == [i for i in listed if i in controls]


def test_a_withdrawn_investigation_does_not_hide_the_item_with_the_same_id(conn, config) -> None:
    """記事と調査は id の番号が重なる。調査だけを記録したら、調査だけが消える。"""
    item_id = add_item(conn, "記事")
    add_signal(conn, item_id, "reaction", "useful")
    add_x_signal(conn, "bookmark", "11", None, item_id)
    investigation = add_investigation(conn, "出来事", [], 1)
    other = add_investigation(conn, "別の出来事", [item_id], 2)  # 同じ番号の記事を材料にした調査
    assert investigation == item_id != other

    withdraw(conn, "investigation", investigation)
    rest = {("tg_useful", "記事"), ("x_bookmark", "記事"), ("investigation", "別の出来事")}
    assert {(m.kind, m.title) for m in weekly.collect_signals(conn, NOW)} == rest
    assert {s.kind for s in focus.collect_signals(conn, config, NOW)} == {kind for kind, _ in rest}

    # 記事の記録は、同じ番号の調査を消さず、その記事を材料にした調査を消す
    conn.execute("DELETE FROM withdrawals")
    withdraw(conn, "item", item_id)
    assert {m.title for m in weekly.collect_signals(conn, NOW)} == {"出来事"}


def _withdrawn_signals(conn) -> set[tuple[str, str]]:
    rows = conn.execute(
        f"SELECT x.kind, x.tweet_id FROM x_signals AS x WHERE {withdrawn_signal('x')}"
    )
    return {(row["kind"], row["tweet_id"]) for row in rows}


def test_withdrawn_signal_finds_the_post_and_what_its_bookmark_points_to(conn) -> None:
    linked = add_item(conn, "リンク先", source="x:bookmark", external_id="11")
    merged = add_item(conn, "合流した記事")
    guid = add_item(conn, "数字の guid", external_id="33")
    add_x_signal(conn, "like", "11", "リンク付きの投稿のいいね")
    add_x_signal(conn, "like", "22", "合流した投稿のいいね")
    add_x_signal(conn, "bookmark", "22", "合流した投稿", merged)
    add_x_signal(conn, "like", "33", "guid と同じ番号の投稿")
    add_x_signal(conn, "like", "1", "番号の一部だけが同じ投稿")
    assert _withdrawn_signals(conn) == set()

    withdraw(conn, "item", linked, guid)
    assert _withdrawn_signals(conn) == {("like", "11")}
    withdraw(conn, "item", merged)
    # ブックマークの行だけでなく、同じ投稿のいいねも除く
    assert _withdrawn_signals(conn) == {("like", "11"), ("bookmark", "22"), ("like", "22")}


def test_withdrawn_post_and_url_are_found_by_what_was_recorded(conn) -> None:
    article = add_item(conn, "記事")
    post = add_item(conn, "投稿", url=f"{POST}11")
    linked = add_item(conn, "リンク先", source="x:bookmark", external_id="22")
    urls = ["https://a.example/記事", f"{POST}11", f"{POST}22", "https://a.example/リンク先"]
    assert not any(is_withdrawn_url(conn, url) for url in urls)

    withdraw(conn, "investigation", article, post, linked)  # 番号が同じ調査の記録では当たらない
    assert not any(is_withdrawn_url(conn, url) for url in urls)
    withdraw(conn, "item", article, post, linked)
    assert all(is_withdrawn_url(conn, url) for url in urls)
    assert [is_withdrawn_post(conn, i) for i in ("11", "22", "1", "2")] == [
        True,
        True,
        False,
        False,
    ]
    assert not is_withdrawn_url(conn, "https://a.example/記")


def test_withdrawn_url_matches_old_root_form_and_duplicates(conn) -> None:
    # path の無い URL は、GH#682 より前の行では末尾の / が無い(設計 01 §4)
    old = add_item(conn, "古い行", url="https://old.example?id=10")
    parent = add_item(conn, "親")
    copy = add_item(conn, "同じ文")
    conn.execute(
        "UPDATE items SET status = 'duplicate', dup_of_item_id = ? WHERE id = ?", (parent, copy)
    )
    withdraw(conn, "item", old, parent)
    assert is_withdrawn_url(conn, "https://old.example/?id=10")
    assert is_withdrawn_url(conn, "https://a.example/同じ文")
    for other in ("https://old.example/?id=11", "https://old.example/", "https://old.example/a"):
        assert not is_withdrawn_url(conn, other)
