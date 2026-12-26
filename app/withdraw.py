"""取り下げる記事・投稿・調査を決め、残っている文と候補を見せる(`intel withdraw`。GH#768)。

DB は読むだけ。対象と候補の決め方は設計 01 §6。一覧から隠す条件(app/withdrawals.py)は、記録を
消せば戻るので広く取る。ここで決める対象は、文を消すと戻せないので狭く取り、同じ条件を使わない。
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.normalize import UrlError, content_hash, is_x_url, normalize_url
from app.note_body import MATERIALS_HEADING, md_url
from app.withdrawals import POST_URL, stored_urls

_ITEMS = "IN (SELECT value FROM json_each(:items))"
_POSTS = "IN (SELECT value FROM json_each(:posts))"
_INVESTIGATIONS = "IN (SELECT value FROM json_each(:investigations))"

# 対象の文が入る列。table ごとに、対象の行を選ぶ条件と列を持つ。ほかの列の分類は
# tests/test_withdraw.py に書き、列を足したときは、どれかに入れるまで test が落ちる
TEXT_COLUMNS: dict[str, tuple[str, tuple[str, ...]]] = {
    "items": (f"id {_ITEMS}", ("title", "author", "raw_payload")),
    "documents": (f"item_id {_ITEMS}", ("extracted_text",)),
    "analyses": (
        f"item_id {_ITEMS}",
        ("title_ja", "topic", "summary", "recommendation_reason", "implication"),
    ),
    "analysis_reviews": (f"item_id {_ITEMS}", ("note",)),
    "focus_matches": (f"item_id {_ITEMS}", ("reason",)),
    "item_notes": (f"item_id {_ITEMS}", ("note",)),
    "item_translations": (f"item_id {_ITEMS}", ("translation_ja",)),
    "dig_queue": (f"item_id {_ITEMS}", ("angle",)),
    "dig_results": (
        f"item_id {_ITEMS}",
        (
            "note_name",
            "source_note_name",
            "angle",
            "card_text",
            "card_json",
            "note_markdown",
            "kept_note_markdown",
            "source_note_markdown",
            "translation_ja",
            "review_findings",
        ),
    ),
    "dig_questions": (
        f"dig_result_id IN (SELECT id FROM dig_results WHERE item_id {_ITEMS})",
        ("question", "answer", "error"),
    ),
    # 記事をリンクした投稿の抜粋は、記事の題を写していることがある。ブックマークが記事を指す投稿の、
    # いいねとリポストの行も入れる
    "x_signals": (
        f"tweet_id {_POSTS} OR tweet_id IN (SELECT tweet_id FROM x_signals WHERE item_id {_ITEMS})",
        ("text_excerpt", "author_id", "author_username"),
    ),
    "news_investigations": (
        f"id {_INVESTIGATIONS}",
        ("label", "summary", "note_name", "note_markdown", "card_text", "card_json"),
    ),
    "investigation_x_reads": (f"investigation_id {_INVESTIGATIONS}", ("query",)),
}

# 調査のノートの frontmatter にある材料の数と、「材料」の 1 行(app/investigate.py の render_note)。
# URL に、崩した跡でありうる記号(`\`・バッククォート・文字参照)があれば、行として読まない。題の中の
# `]` は `\]` と書かれるので、リンクの終わりとして読まない
_MATERIAL_COUNT = re.compile(r"^materials: ([0-9]+)$", re.M)
_MATERIAL = re.compile(r"[0-9]+\. \[.*(?<!\\)\]\((https?://(?:(?!&lt;|&#)[^\s()\\`])+)\)\(.*\)")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")  # 端末の制御に使われる文字(C0・DEL・C1)
# 文の無い記事と、URL を読めなかった記事(app/collect.py)の hash。どの記事とも同じ文ではない
_NO_TEXT_HASHES = f"('', '{content_hash('')}')"
_POST_PATH = re.compile(r"/(?:[A-Za-z0-9_]+|i/web)/status(?:es)?/([0-9]+)(?:/.*)?")


@dataclass(frozen=True)
class Targets:
    items: list[int]
    posts: list[str]
    investigations: list[int]
    urls: set[str]  # 調査の材料と比べる URL(_link_url)
    missing: list[str]  # 引数のうち、記事の行もシグナルの行も無いもの

    def params(self) -> dict[str, str]:
        return {
            "items": json.dumps(self.items),
            "posts": json.dumps(self.posts),
            "investigations": json.dumps(self.investigations),
        }


def render_withdraw(
    conn: sqlite3.Connection,
    refs: Sequence[str],
    item_ids: Sequence[int] = (),
    investigation_ids: Sequence[int] = (),
) -> str:
    """対象、残っている文の行数、自分で書いた文、候補を並べる(読み取りだけ)。

    読めない URL は UrlError、DB に無い id は ValueError にする。
    """
    conn.execute("BEGIN")  # 同じ時点の DB から読む
    try:
        return "\n".join(_report(conn, find_targets(conn, refs, item_ids, investigation_ids)))
    finally:
        conn.execute("ROLLBACK")


def find_targets(
    conn: sqlite3.Connection,
    refs: Sequence[str],
    item_ids: Sequence[int] = (),
    investigation_ids: Sequence[int] = (),
) -> Targets:
    """引数(URL か投稿の ID、記事と調査の id)から、文を消す対象を決める。"""
    _require(conn, "items", item_ids)
    _require(conn, "news_investigations", investigation_ids)
    found, asked, missing = set(item_ids), set(), []
    for ref in refs:
        url = normalize_url(POST_URL + ref if ref.isascii() and ref.isdigit() else ref)
        asked.add(url)
        unresolved = conn.execute("SELECT id FROM items WHERE url IN (?, ?)", (url, ref))
        rows = _same_url(conn, url) | {row["id"] for row in unresolved}
        found |= rows
        signals = conn.execute(
            "SELECT 1 FROM x_signals WHERE tweet_id = ? LIMIT 1", (_post_id(url),)
        ).fetchone()
        if not rows and signals is None:
            missing.append(ref)
    # 24 時間 dedup で重ねた行とその親(2 層 dedup は 1 段)と、それらと同じ URL の行を、増えなくなる
    # まで集める
    while True:
        items = conn.execute(
            "SELECT id, url, canonical_url FROM items WHERE coalesce(dup_of_item_id, id) IN ("
            "SELECT coalesce(dup_of_item_id, id) FROM items"
            " WHERE id IN (SELECT value FROM json_each(?))) ORDER BY id",
            (json.dumps(sorted(found)),),
        ).fetchall()
        ids = [row["id"] for row in items]
        found = set(ids).union(*(_same_url(conn, row["canonical_url"]) for row in items))
        if len(found) == len(ids):
            break
    urls = asked | {row[column] for row in items for column in ("url", "canonical_url")}
    investigations = conn.execute(
        "SELECT id FROM news_investigations WHERE id IN (SELECT value FROM json_each(?))"
        " OR EXISTS (SELECT 1 FROM json_each(item_ids) AS material"
        " WHERE material.value IN (SELECT value FROM json_each(?))) ORDER BY id",
        (json.dumps(list(investigation_ids)), json.dumps(ids)),
    ).fetchall()
    return Targets(
        items=ids,
        posts=sorted({_post_id(url) for url in urls} - {None}),
        investigations=[row["id"] for row in investigations],
        urls={_link_url(url) for url in urls},
        missing=missing,
    )


def _same_url(conn: sqlite3.Connection, url: str) -> set[int]:
    """同じ URL の記事か投稿の行。保存した形が違う行(path の無い古い形、X の host の別名)も入る。"""
    rows = conn.execute(
        "SELECT id FROM items WHERE canonical_url IN (?, ?)", stored_urls(_normalized(url) or url)
    ).fetchall()
    if post := _post_id(url):
        like = conn.execute(
            "SELECT id, canonical_url FROM items WHERE canonical_url LIKE ?",
            (f"%/status%/{post}%",),
        )
        rows += [row for row in like if _post_id(row["canonical_url"]) == post]
    return {row["id"] for row in rows}


def _require(conn: sqlite3.Connection, table: str, ids: Sequence[int]) -> None:
    unknown = conn.execute(
        f"SELECT value FROM json_each(?) WHERE value NOT IN (SELECT id FROM {table})",
        (json.dumps(list(ids)),),
    ).fetchall()
    if unknown:
        raise ValueError(f"{table} に無い id: {_join(row['value'] for row in unknown)}")


def text_rows(conn: sqlite3.Connection, targets: Targets) -> dict[str, int]:
    """TEXT_COLUMNS のどれかに文が残っている、対象の行の数。"""
    counts = {}
    for table, (scope, columns) in TEXT_COLUMNS.items():
        filled = " OR ".join(f"{column} <> ''" for column in columns)
        counts[table] = conn.execute(
            f"SELECT count(*) FROM {table} WHERE ({scope}) AND ({filled})", targets.params()
        ).fetchone()[0]
    return counts


def _normalized(url: str) -> str | None:
    try:
        return normalize_url(url)
    except UrlError:
        return None


def _link_url(url: str) -> str:
    """調査のノートの材料と比べる形。どちらの URL も、今の規則で正規化してから比べる。"""
    return md_url(_normalized(url) or url)


def _post_id(url: str) -> str | None:
    """X の投稿の URL なら、その ID。normalize_url がそろえない host(mobile.x.com など)も読む。

    既定でないポートの URL は、normalize_url と同じく投稿とみなさない。
    """
    url = _normalized(url)
    if url is None:
        return None
    split = urlsplit(url)
    path = _POST_PATH.fullmatch(split.path)
    return path[1] if path and split.port is None and is_x_url(url) else None


def _report(conn: sqlite3.Connection, targets: Targets) -> list[str]:
    lines = [
        "取り下げの対象(DB には書いていない)",
        f"  記事(items.id。同じ文で重ねた行を含む): {_join(targets.items)}",
        f"  X の投稿の ID: {_join(targets.posts)}",
        f"  調査(news_investigations.id): {_join(targets.investigations)}",
    ]
    if targets.missing:
        lines += [
            f"  DB に行が無い: {_join(targets.missing)}",
            "    X の投稿は投稿の ID か /status/ の URL で、短縮 URL は開いた先の URL で渡す",
        ]
    lines += ["", "文が残っている行"]
    counts = {table: count for table, count in text_rows(conn, targets).items() if count}
    lines += [f"  {table}: {count}" for table, count in counts.items()] or ["  なし"]
    lines += [
        "  配信の本文、今日のニュース、週の問い、今の重点の話題は、まだ数えていない",
        "",
        "自分で書いた文(記事と一緒に消す。残したいものは先にコピーする)",
    ]
    lines += _own_texts(conn, targets) or ["  なし"]
    lines += ["", "候補(自動では対象にしない。当たるものは --item か --investigation で足す)"]
    lines += [f"  {label}: {_join(ids)}" for label, ids in _candidates(conn, targets)]
    return lines


def _own_texts(conn: sqlite3.Connection, targets: Targets) -> list[str]:
    # 観点はキューと深掘りの両方に残る。時刻を持たせず、同じ文を 1 つにする
    rows = conn.execute(
        f"""
        SELECT item_id, '感想' AS kind, created_at AS at, note AS text
        FROM item_notes WHERE item_id {_ITEMS}
        UNION SELECT r.item_id, '深掘りへの質問・感想', q.created_at, q.question
        FROM dig_questions AS q JOIN dig_results AS r ON r.id = q.dig_result_id
        WHERE r.item_id {_ITEMS} AND q.request IS NULL
        UNION SELECT item_id, '深掘りの観点', NULL, angle FROM dig_queue WHERE item_id {_ITEMS}
        UNION SELECT item_id, '深掘りの観点', NULL, angle FROM dig_results WHERE item_id {_ITEMS}
        ORDER BY item_id, at, kind, text
        """,
        targets.params(),
    )
    lines = []
    for row in rows:
        if row["text"]:
            lines.append(f"  記事 {row['item_id']} の{row['kind']} {row['at'] or ''}".rstrip())
            lines += [f"    {_CONTROL.sub(' ', line)}" for line in row["text"].splitlines()]
    return lines


def _candidates(conn: sqlite3.Connection, targets: Targets) -> list[tuple[str, list[int]]]:
    params = targets.params()

    def ids(sql: str) -> list[int]:
        return [row["id"] for row in conn.execute(sql, params)]

    investigations = conn.execute(
        "SELECT id, status, note_markdown FROM news_investigations"
        f" WHERE id NOT {_INVESTIGATIONS} AND status <> 'failed' ORDER BY id",
        params,
    ).fetchall()
    materials = {row["id"]: _material_urls(row["note_markdown"]) for row in investigations}
    return [
        (
            "対象の投稿がリンクした先の記事(本文を読み切れなかった記事は、投稿の文も分析に使っている)",
            ids(
                "SELECT i.id FROM items AS i JOIN sources AS s ON s.id = i.source_id"
                f" WHERE s.type = 'x' AND i.external_id {_POSTS} AND i.id NOT {_ITEMS}"
                " ORDER BY i.id"
            ),
        ),
        (
            "同じ文の記事",
            ids(
                "SELECT id FROM items WHERE content_hash IN ("
                f"SELECT content_hash FROM items WHERE id {_ITEMS})"
                f" AND content_hash NOT IN {_NO_TEXT_HASHES} AND id NOT {_ITEMS} ORDER BY id"
            ),
        ),
        (
            "材料に同じ URL がある調査",
            [
                row["id"]
                for row in investigations
                if any(
                    _link_url(url) in targets.urls or _post_id(url) in targets.posts
                    for url in materials[row["id"]] or ()
                )
            ],
        ),
        (
            "材料の URL を読めない調査(vault のノートの「材料」を見る)",
            [
                row["id"]
                for row in investigations
                if row["status"] == "done" and materials[row["id"]] is None
            ],
        ),
        (
            "作っている途中の調査(終わってから、もう一度見る)",
            [row["id"] for row in investigations if row["status"] != "done"],
        ),
        (
            "配信への感想(digest_notes.id。どの記事のことかは残っていない)",
            ids("SELECT id FROM digest_notes WHERE note <> '' ORDER BY id"),
        ),
        (
            "週の問いへの補足(weekly_question_notes.id。同じ)",
            ids("SELECT id FROM weekly_question_notes WHERE note <> '' ORDER BY id"),
        ),
    ]


def _material_urls(note: str | None) -> set[str] | None:
    """調査のノートの「材料」にある URL。1 つでも、書いたとおりに読めない行があれば None。

    ノートは外部の文に合わせてリンクの記号を崩すことがあり(app/export/neutralize.py)、崩れた行から
    元の URL へは戻せない。戻そうとせず、読めた行の数を、frontmatter の材料の数と比べる。
    """
    note = note or ""
    count = _MATERIAL_COUNT.search(note)
    section = note.rpartition(f"\n{MATERIALS_HEADING}\n")[2]
    found = [m[1] for m in map(_MATERIAL.fullmatch, section.split("\n")) if m]
    return set(found) if count and len(found) == int(count[1]) else None


def _join(values: Iterable[object]) -> str:
    return ", ".join(map(str, values)) or "なし"
