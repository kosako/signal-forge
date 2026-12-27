"""取り下げる記事・投稿・調査を決め、残っている文と候補を見せる(`intel withdraw`。GH#768)。

DB は読むだけ。対象と候補の決め方は設計 01 §6。一覧から隠す条件(app/withdrawals.py)は、記録を
消せば戻るので広く取る。ここで決める対象は、文を消すと戻せないので狭く取り、同じ条件を使わない。
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from app.models import parse_news_json
from app.normalize import content_hash, is_x_url, normalize_url
from app.note_body import MATERIALS_HEADING, md_url
from app.weekly import PATROL_FALLBACK, PREVIOUS_WEEKS, WINDOW_DAYS
from app.withdraw_mixed import (
    ERASED,
    Unreadable,
    erase_digest,
    erase_events,
    erase_topics,
    event_hits,
    topic_hits,
    unsure_events,
)
from app.withdrawals import (
    POST_URL,
    stored_urls,
    withdrawn_investigation,
    withdrawn_item,
    withdrawn_signal,
)

_ITEMS = "IN (SELECT value FROM json_each(:items))"
_POSTS = "IN (SELECT value FROM json_each(:posts))"
_INVESTIGATIONS = "IN (SELECT value FROM json_each(:investigations))"
_TOPICS = "IN (SELECT value FROM json_each(:topics))"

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
# ほかの記事の文も混ざる列。文を除いた後の値を mixed_rows が作り、今と違う行を選ぶ
MIXED_COLUMNS: dict[str, tuple[str, ...]] = {
    "digests": ("markdown", "trend_markdown", "trend_json", "focus_json"),
    "digest_messages": ("news_json", "focus_json"),
    "focus_topics": ("name", "terms"),
    "focus_matches": ("reason",),
    "focus_x_slots": ("query",),
    "weekly_questions": ("question", "evidence_json", "profile_line"),
    "weekly_profile_proposals": ("line",),
}

# 週の問いの材料(app/weekly.py の collect_signals)のうち、対象のもの。(table、時刻の列、対象の条件、
# 作ったときにはもう取り下げ済みで、材料に入らなかった条件)。week の列は、下の _SURE と _MAYBE
_WEEKLY_MATERIALS = (
    (
        "signals",
        "created_at",
        # 読んだは、材料を集めたときの答えだけを使う。その前に答え直した分は入らない
        f"m.item_id {_ITEMS} AND (m.kind = 'reaction' OR (m.kind = 'followup_dig'"
        " AND m.value = 'yes' AND NOT EXISTS (SELECT 1 FROM signals AS later"
        " WHERE later.kind = m.kind AND later.item_id = m.item_id"
        " AND (later.created_at, later.id) > (m.created_at, m.id)"
        " AND later.created_at < week.judged)))",
        withdrawn_item("m.item_id", "week.judged"),
    ),
    (
        "item_notes",
        "created_at",
        f"m.item_id {_ITEMS}",
        withdrawn_item("m.item_id", "week.judged"),
    ),
    (
        "dig_dismissals",
        "dismissed_at",
        f"m.item_id {_ITEMS}",
        withdrawn_item("m.item_id", "week.judged"),
    ),
    (
        "x_signals",
        "observed_at",
        TEXT_COLUMNS["x_signals"][0],
        withdrawn_signal("m", "week.judged"),
    ),
    (
        "news_investigations",
        "requested_at",
        f"m.id {_INVESTIGATIONS}",
        withdrawn_investigation("m", "week.judged"),
    ),
)

# 調査のノートの frontmatter にある材料の数と、「材料」の 1 行(app/investigate.py の render_note)。
# URL に、崩した跡でありうる記号(`\`・バッククォート・文字参照)があれば、行として読まない。題の中の
# `]` は `\]` と書かれるので、リンクの終わりとして読まない
_MATERIAL_COUNT = re.compile(r"^materials: ([0-9]+)$", re.M)
_MATERIAL = re.compile(r"[0-9]+\. \[.*(?<!\\)\]\((https?://(?:(?!&lt;|&#)[^\s()\\`])+)\)\(.*\)")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")  # 端末の制御に使われる文字(C0・DEL・C1)
# 文の無い記事と、URL を読めなかった記事(app/collect.py)の hash。どの記事とも同じ文ではない
_NO_TEXT_HASHES = f"('', '{content_hash('')}')"
# 投稿の URL。host は英数字と `.` と `-` に限り、userinfo・ポート・角括弧の付いた URL は読まない。
# normalize_url が拒否した URL(元の文字列のまま残る行)を、投稿と結び付けないため
_POST = re.compile(
    r"https?://[A-Za-z0-9.-]+/(?:[A-Za-z0-9_]+|i/web)/status(?:es)?/([0-9]+)(?:[/?#].*)?", re.S
)


@dataclass(frozen=True)
class Targets:
    items: list[int]
    posts: list[str]
    investigations: list[int]
    topics: list[int]  # 証拠が対象だけの、今の重点の話題(名前も対象から作っている)
    shared_topics: list[int]  # 対象のほかにも証拠がある話題
    urls: set[str]  # 調査の材料と比べる URL(ノートのリンクに書く形)
    missing: list[str]  # 引数のうち、記事の行もシグナルの行も無いもの

    def params(self) -> dict[str, str]:
        return {
            "items": json.dumps(self.items),
            "posts": json.dumps(self.posts),
            "investigations": json.dumps(self.investigations),
            "topics": json.dumps(self.topics),
        }


# 週の問いの材料は、集めた時刻から 7 日前までの分。集めた時刻は残っていないので、問いを書いた時刻
# (written)より長くて 1 時間前とみる(LLM を待つのは、長くて 10 分ほど)。集めたのがその間のいつでも
# 入る期間と、いつかなら入る期間の 2 つを使う。judged は、取り下げと答え直しが済んでいたかを見る時刻
_WINDOW = f"'-{WINDOW_DAYS} days'"
_SURE = (f"written, {_WINDOW}", "written, '-1 hour'", "written")
_MAYBE = (f"written, '-1 hour', {_WINDOW}", "written", "written, '-1 hour'")
_NOT_ERASED = f"t.name <> '{ERASED} ' || t.id"  # 名前を消した後に作った週は選ばない
# 週の集計に話題 t の名前が入った週。期間のどこかで重点だったか、外すを押したか、その週に続けるかを
# 聞いた話題の名前が入る(app/weekly.py の collect_stats と focus_questions)
_NAMED = (
    f"{_NOT_ERASED} AND ("
    "(t.activated_at <= week.last AND (t.status = 'active' OR t.deactivated_at > week.last))"
    " OR t.deactivated_at BETWEEN week.first AND week.last"
    " OR t.dismissed_at BETWEEN week.first AND week.last"
    " OR EXISTS (SELECT 1 FROM weekly_questions AS q"
    " WHERE q.week_date = week.week_date AND q.focus_topic_id = t.id))"
)
# 台帳に残るのは、最後に入った・外れた・外した時刻だけ。どちらの時刻も週より後の話題は、その前の
# 出入りが分からない。戻した話題は、外した時刻が消えている
_LOST = (
    "t.created_at <= week.last AND ((t.activated_at > week.last AND t.deactivated_at > week.last)"
    f" OR (t.dismiss_seq > (t.dismissed_at IS NOT NULL) AND {_NOT_ERASED}))"
)


@dataclass(frozen=True)
class Change:
    """ほかの記事の文と混ざった行のうち、対象の文が残っているもの。"""

    table: str
    id: int
    values: dict[str, str | None]  # 対象の文を除いた後の値。今と違う列だけ
    where: str  # 報告に出す場所(配信の日付など)
    texts: tuple[str, ...]  # 丸ごと消える文。消す前に人が見る


class Mixed(NamedTuple):
    changes: list[Change]
    weeks: list[str]  # 対象を材料にして作った週の問いの、作った日
    unsure: list[str]  # 対象を材料にしたかを、台帳から決められない週の問いの、作った日
    unreadable: list[str]  # 本文がほかの列と合わず、どちらも変えない配信の日付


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
    # 正規化するのは引数だけ。記事と材料の URL は、保存した形のまま比べる
    urls = asked | {row[column] for row in items for column in ("url", "canonical_url")}
    investigations = [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM news_investigations WHERE id IN (SELECT value FROM json_each(?))"
            " OR EXISTS (SELECT 1 FROM json_each(item_ids) AS material"
            " WHERE material.value IN (SELECT value FROM json_each(?))) ORDER BY id",
            (json.dumps(list(investigation_ids)), json.dumps(ids)),
        )
    ]
    posts = sorted({_post_id(url) for url in urls} - {None})
    topics = _touched_topics(conn, ids, posts, investigations)
    return Targets(
        items=ids,
        posts=posts,
        investigations=investigations,
        topics=[topic for topic, only in topics.items() if only],
        shared_topics=[topic for topic, only in topics.items() if not only],
        urls={md_url(form) for url in urls for form in stored_urls(url)},
        missing=missing,
    )


def _touched_topics(
    conn: sqlite3.Connection, items: list[int], posts: list[str], investigations: list[int]
) -> dict[int, bool]:
    """対象を証拠に持つ、今の重点の話題。値は、証拠が対象だけなら True。"""
    signals = conn.execute(
        f"SELECT tweet_id FROM x_signals WHERE {TEXT_COLUMNS['x_signals'][0]}",
        {"items": json.dumps(items), "posts": json.dumps(posts)},
    )
    subjects = [f"item:{i}" for i in items] + [f"investigation:{i}" for i in investigations]
    subjects += [f"tweet:{i}" for i in {*posts, *(row["tweet_id"] for row in signals)}]
    rows = conn.execute(
        "SELECT topic_id, min(hit) AS only FROM (SELECT topic_id,"
        " subject IN (SELECT value FROM json_each(?)) AS hit FROM focus_evidence"
        " WHERE topic_id IS NOT NULL) GROUP BY topic_id HAVING max(hit) ORDER BY topic_id",
        (json.dumps(subjects),),
    )
    return {row["topic_id"]: bool(row["only"]) for row in rows}


def _same_url(conn: sqlite3.Connection, url: str) -> set[int]:
    """同じ URL の記事か投稿の行。保存した形が違う行(path の無い古い形、X の host の別名)も入る。"""
    rows = conn.execute(
        "SELECT id FROM items WHERE canonical_url IN (?, ?)", stored_urls(url)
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


def text_rows(
    conn: sqlite3.Connection, targets: Targets, changes: Iterable[Change]
) -> dict[str, int]:
    """対象の文が残っている行の数。table は TEXT_COLUMNS と MIXED_COLUMNS のすべて。

    changes は、同じ対象の mixed_rows。
    """
    counts = dict.fromkeys(MIXED_COLUMNS, 0) | Counter(change.table for change in changes)
    for table, (scope, columns) in TEXT_COLUMNS.items():
        filled = " OR ".join(f"{column} <> ''" for column in columns)
        counts[table] = conn.execute(
            f"SELECT count(*) FROM {table} WHERE ({scope}) AND ({filled})", targets.params()
        ).fetchone()[0]
    return counts


def mixed_rows(conn: sqlite3.Connection, targets: Targets) -> Mixed:
    """MIXED_COLUMNS のうち対象の文が残っている行と、文を除いた後の値。DB は読むだけ。"""
    (weeks, unsure), unreadable = _weeks(conn, targets), []
    changes = [
        *_digest_changes(conn, set(targets.items), set(targets.topics), unreadable),
        *_topic_changes(conn, targets),
        *_question_changes(conn, targets, weeks),
    ]
    return Mixed(changes, weeks, unsure, unreadable)


def _changed(
    table: str, row: sqlite3.Row, new: dict[str, str | None], where: str, *texts: str
) -> list[Change]:
    values = {column: value for column, value in new.items() if value != row[column]}
    return [Change(table, row["id"], values, where, texts)] if values else []


def _digest_changes(
    conn: sqlite3.Connection, items: set[int], topics: set[int], unreadable: list[str]
) -> Iterator[Change]:
    # 行の無い id は空の URL とみなす。本文と合わないので、変えずに候補に出る
    urls = defaultdict(str, conn.execute("SELECT id, canonical_url FROM items").fetchall())
    for row in conn.execute("SELECT * FROM digests ORDER BY id"):
        listed = {*json.loads(row["item_ids"]), *json.loads(row["bookmark_item_ids"] or "[]")}
        events = event_hits(row["trend_json"], items)
        if not (events or topic_hits(row["focus_json"], topics) or items & listed):
            continue
        try:
            new = erase_digest(row, urls=urls, items=items, topics=topics)
        except Unreadable:
            unreadable.append(row["digest_date"])
            continue
        where = f"配信 {row['digest_date']}"
        yield from _changed("digests", row, new, where, *_events(row["trend_json"], events))
    # ヘッダのコピー。--force で作り直す前の世代は、digests と中身が違う
    for row in conn.execute(
        "SELECT m.id, m.news_json, m.focus_json, d.digest_date FROM digest_messages AS m"
        " JOIN digests AS d ON d.id = m.digest_id WHERE m.item_id IS NULL ORDER BY m.id"
    ):
        new = {
            "news_json": erase_events(row["news_json"], items),
            "focus_json": erase_topics(row["focus_json"], topics),
        }
        texts = _events(row["news_json"], event_hits(row["news_json"], items))
        yield from _changed("digest_messages", row, new, f"配信 {row['digest_date']}", *texts)


def _events(news: str | None, hits: list[int]) -> list[str]:
    events = parse_news_json(news) or []
    return [f"出来事「{events[index].label}」: {events[index].summary}" for index in hits]


def _topic_changes(conn: sqlite3.Connection, targets: Targets) -> Iterator[Change]:
    params = targets.params()
    for row in conn.execute(f"SELECT * FROM focus_topics WHERE id {_TOPICS} ORDER BY id", params):
        new = {"name": f"{ERASED} {row['id']}", "terms": "[]"}  # 名前は UNIQUE
        text = f"名前と検索の語: {row['name']} {row['terms']}"
        yield from _changed("focus_topics", row, new, f"話題 {row['id']}", text)
    # ほかの記事を対象の話題に当てた理由の文にも、話題の名前が入る
    for row in conn.execute(
        f"SELECT * FROM focus_matches WHERE item_id {_ITEMS} OR topic_id {_TOPICS} ORDER BY id",
        params,
    ):
        text = f"記事 {row['item_id']} を当てた理由({row['digest_date']}): {row['reason']}"
        yield from _changed("focus_matches", row, {"reason": ""}, f"話題 {row['topic_id']}", text)
    for row in conn.execute(
        f"SELECT * FROM focus_x_slots WHERE topic_id {_TOPICS} ORDER BY id", params
    ):
        text = f"X の検索の枠({row['status']}): {row['query']}"
        where = f"話題 {row['topic_id']}"
        yield from _changed("focus_x_slots", row, {"query": ERASED}, where, text)


def _question_changes(
    conn: sqlite3.Connection, targets: Targets, weeks: list[str]
) -> Iterator[Change]:
    for row in conn.execute(
        "SELECT q.*, p.id AS proposal_id, p.line, p.status FROM weekly_questions AS q"
        " LEFT JOIN weekly_profile_proposals AS p ON p.question_id = q.id"
        f" WHERE q.focus_topic_id {_TOPICS} OR ("
        "q.week_date IN (SELECT value FROM json_each(:weeks))"
        # コードが書く文(ほかの重点の問いと、巡回の決まった問い)に、対象の文は入らない。LLM が
        # 決まった問いと同じ文を返したときは、根拠が付く
        " AND q.focus_topic_id IS NULL AND NOT (q.kind = 'patrol' AND q.question = :fallback"
        " AND q.evidence_json = '[]')) ORDER BY q.id",
        targets.params() | {"weeks": json.dumps(weeks), "fallback": PATROL_FALLBACK},
    ):
        where = f"週の問い {row['week_date']} の {row['position']} 問目"
        new = {"question": ERASED, "evidence_json": "[]", "profile_line": None}
        added = "関心プロファイルに足す 1 行: "
        texts = [row["question"]]
        if row["profile_line"] and row["profile_line"] != row["line"]:
            texts.append(added + row["profile_line"])  # 案の行は、そう と答えたときに作る
        if evidence := _evidence(row["evidence_json"]):
            texts.append(evidence)
        yield from _changed("weekly_questions", row, new, where, *texts)
        if row["proposal_id"] is not None and row["line"] != ERASED:
            kept = "(承認済み。関心プロファイルの file からも、人が消す)"
            text = added + row["line"] + (kept if row["status"] == "applied" else "")
            yield Change(
                "weekly_profile_proposals", row["proposal_id"], {"line": ERASED}, where, (text,)
            )


def _evidence(text: str) -> str | None:
    """問いと一緒に消える根拠の文。集計だけが根拠なら None(題が無い)。"""
    try:
        entries = json.loads(text)
    except ValueError:
        entries = None
    if not isinstance(entries, list):
        return f"根拠(題に分けられない): {text}"
    titles = [str(e["title"]) for e in entries if isinstance(e, dict) and e.get("title")]
    return "根拠の題: " + " / ".join(titles) if titles else None


def _weeks(conn: sqlite3.Connection, targets: Targets) -> tuple[list[str], list[str]]:
    """対象を材料にして作った週の問いの、作った日(week_date)。確かな週と、決められない週に分ける。

    根拠の欄には題しか残らないので、対象の反応や感想が材料の期間にある週を選ぶ。LLM は週の材料の
    全部を読んで書くので、その週に LLM が書いた問いは、どれにも対象の文が入りうる。
    """
    parts = [
        f"SELECT week.week_date FROM week JOIN {table} AS m"
        f" ON m.{at} >= week.first AND m.{at} < week.last WHERE ({scope}) AND NOT {withdrawn}"
        for table, at, scope, withdrawn in _WEEKLY_MATERIALS
    ]
    topics = f"SELECT week.week_date FROM week JOIN focus_topics AS t ON t.id {_TOPICS} AND "
    parts.append(topics + _NAMED)
    # 配信に名前を出した話題は、配信を作る前に重点を読んだときに、重点だった。読んだ時刻は残って
    # いないので、作った時刻の 1 時間前から作った時刻までが、全部期間に入る週だけを選ぶ。
    # 作り直す前のヘッダには作った時刻も無いので、配信の日の始まりから送った時刻までで見る
    shown = [
        (row["first"], row["last"])
        for row in conn.execute(
            "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', generated_at, '-1 hour') AS first,"
            " generated_at AS last, focus_json FROM digests"
            " UNION ALL SELECT strftime('%Y-%m-%dT%H:%M:%SZ', d.digest_date, '-9 hours'),"
            " m.sent_at, m.focus_json FROM digest_messages AS m"
            " JOIN digests AS d ON d.id = m.digest_id"
        )
        if erase_topics(row["focus_json"], targets.topics) != row["focus_json"]
    ]
    in_digest = (
        "SELECT week.week_date FROM week JOIN json_each(:shown) AS shown"
        " ON shown.value ->> 0 >= week.first AND shown.value ->> 1 <= week.last"
    )
    params = targets.params() | {"shown": json.dumps(shown)}
    sure = _week_dates(conn, _SURE, [*parts, in_digest], params)
    maybe = _week_dates(conn, _MAYBE, [*parts, topics + _LOST], params)
    return sorted(sure), sorted(maybe - sure)


def _week_dates(
    conn: sqlite3.Connection, window: tuple[str, str, str], parts: list[str], params: dict[str, str]
) -> set[str]:
    columns = ", ".join(
        f"strftime('%Y-%m-%dT%H:%M:%SZ', {at}) AS {name}"
        for name, at in zip(("first", "last", "judged"), window, strict=True)
    )
    week = f"SELECT week_date, {columns} FROM (SELECT week_date, min(created_at) AS written"
    query = f"WITH week AS ({week} FROM weekly_questions GROUP BY week_date)) "
    rows = conn.execute(query + " UNION ".join(parts), params)
    return {row["week_date"] for row in rows}


def _post_id(url: str) -> str | None:
    """X の投稿の URL なら、その ID。normalize_url がそろえない host(mobile.x.com など)も読む。"""
    post = _POST.fullmatch(url)
    return post[1] if post and is_x_url(url) else None


def _report(conn: sqlite3.Connection, targets: Targets) -> list[str]:
    lines = [
        "取り下げの対象(DB には書いていない)",
        f"  記事(items.id。同じ文で重ねた行を含む): {_join(targets.items)}",
        f"  X の投稿の ID: {_join(targets.posts)}",
        f"  調査(news_investigations.id): {_join(targets.investigations)}",
        f"  今の重点の話題(focus_topics.id。証拠が対象だけのもの): {_join(targets.topics)}",
    ]
    if targets.missing:
        lines += [
            f"  DB に行が無い: {_join(targets.missing)}",
            "    X の投稿は投稿の ID か /status/ の URL で、短縮 URL は開いた先の URL で渡す",
        ]
    lines += ["", "文が残っている行"]
    mixed = mixed_rows(conn, targets)
    rows = text_rows(conn, targets, mixed.changes)
    counts = {table: count for table, count in rows.items() if count}
    lines += [f"  {table}: {count}" for table, count in counts.items()] or ["  なし"]
    lines += [
        "",
        "ほかの記事の文と混ざっている所(配信は、対象のカードと出来事だけを消す。下の文は丸ごと消す)",
    ]
    lines += _mixed_texts(mixed.changes) or ["  なし"]
    lines += [
        "",
        "自分で書いた文(記事と一緒に消す。残したいものは先にコピーする)",
    ]
    lines += _own_texts(conn, targets) or ["  なし"]
    lines += [
        "",
        "候補(自動では対象にしない。当たる記事と調査は --item か --investigation で足す)",
    ]
    lines += [f"  {label}: {_join(found)}" for label, found in _candidates(conn, targets, mixed)]
    return lines


def _mixed_texts(changes: list[Change]) -> list[str]:
    places: dict[str, dict[str, None]] = {}
    for change in changes:
        # 配信のヘッダのコピーは、普段は digests と同じ中身なので、同じ文を 1 つにする
        places.setdefault(change.where, {}).update(dict.fromkeys(change.texts))
    lines = []
    for where, texts in places.items():
        lines += [f"  {where}", *(f"    {_CONTROL.sub(' ', text)}" for text in texts)]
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


def _candidates(
    conn: sqlite3.Connection, targets: Targets, mixed: Mixed
) -> list[tuple[str, list[object]]]:
    params = targets.params()

    def ids(sql: str) -> list[int]:
        return [row["id"] for row in conn.execute(sql, params)]

    investigations = conn.execute(
        "SELECT id, status, note_markdown FROM news_investigations"
        f" WHERE id NOT {_INVESTIGATIONS} AND status <> 'failed' ORDER BY id",
        params,
    ).fetchall()
    materials = {row["id"]: _material_urls(row["note_markdown"]) for row in investigations}
    used = mixed.weeks + mixed.unsure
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
                    url in targets.urls or _post_id(url) in targets.posts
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
        (
            "今日のニュースの、材料の記事が分からない配信(対象を分析した日のもの)",
            _unclear_news(conn, targets),
        ),
        (
            "対象の話題の検索の語で集めた記事(raw_payload の語は、本文のキャッシュと一緒に消える)",
            ids(
                f"SELECT i.id FROM items AS i WHERE i.id NOT {_ITEMS} AND ("
                "json_extract(i.raw_payload, '$.meta.query') IN"
                f" (SELECT query FROM focus_x_slots WHERE topic_id {_TOPICS})"
                " OR json_extract(i.raw_payload, '$.meta.focus_query') IN"
                " (SELECT term.value FROM focus_topics AS t, json_each(t.terms) AS term"
                f" WHERE t.id {_TOPICS})) ORDER BY i.id"
            ),
        ),
        (
            "本文がほかの列と合わず、どちらも変えない配信(対象の文が残っている)",
            mixed.unreadable,
        ),
        (
            f"対象の週(決められない週を含む)の問いを読んで作った、続く {PREVIOUS_WEEKS} 週の問い",
            [
                row["week_date"]
                for row in conn.execute(
                    "SELECT DISTINCT q.week_date FROM weekly_questions AS q JOIN json_each(?) AS w"
                    " ON w.value < q.week_date"
                    f" AND w.value >= date(q.week_date, '-{7 * PREVIOUS_WEEKS} days')"
                    " ORDER BY q.week_date",
                    (json.dumps(used),),
                )
                if row["week_date"] not in used
            ],
        ),
        (
            "対象が材料に入ったかを、台帳から決められない週の問い(作った日)",
            mixed.unsure,
        ),
        (
            "対象のほかにも証拠がある、今の重点の話題(名前は残す)",
            [
                f"{row['id']}({_CONTROL.sub(' ', row['name'])})"
                for row in conn.execute("SELECT id, name FROM focus_topics ORDER BY id")
                if row["id"] in targets.shared_topics
            ],
        ),
    ]


def _unclear_news(conn: sqlite3.Connection, targets: Targets) -> list[str]:
    """対象を分析した日(JST)の配信のうち、対象を材料にしたかどうかが、台帳から分からないもの。

    出来事に分けていない前の配信と、材料の id が足りない出来事のある配信(unsure_events)。--force で
    作り直す前のヘッダにだけ残る出来事も、1 つずつ見る。
    """
    dates = []
    for row in conn.execute(
        "SELECT digest_date, trend_markdown, trend_json, (SELECT json_group_array(news_json)"
        " FROM digest_messages WHERE digest_id = digests.id AND news_json IS NOT NULL) AS headers"
        " FROM digests WHERE digest_date IN (SELECT date(analyzed_at, '+9 hours') FROM analyses"
        f" WHERE degraded = 0 AND item_id {_ITEMS}) ORDER BY digest_date",
        targets.params(),
    ):
        copies = [row["trend_json"], *json.loads(row["headers"])]
        unknown = not row["trend_json"] and row["trend_markdown"]
        if unknown or any(unsure_events(news, targets.items) for news in copies):
            dates.append(row["digest_date"])
    return dates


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
