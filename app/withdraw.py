"""取り下げる記事・投稿・調査を決め、残っている文と候補を見せる(`intel withdraw`。GH#768)。

DB は読むだけ。文は app/withdraw_write.py が消す。対象と候補の決め方は設計 01 §6。一覧から隠す条件
(app/withdrawals.py)は、記録を消せば戻るので広く取る。ここで決める対象は、文を消すと戻せないので
狭く取り、同じ条件を使わない。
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
from app.weekly import PATROL_FALLBACK, SIGNAL_LABELS, UNTITLED_EVIDENCE, WINDOW_DAYS
from app.withdraw_mixed import (
    Unreadable,
    erase_digest,
    erase_events,
    erase_topics,
    event_hits,
    topic_hits,
    unsure_events,
)
from app.withdrawals import (
    ERASED,
    ERASED_TOPIC,
    POST_URL,
    erased_topics,
    is_withdrawn_post,
    stored_urls,
)

_ITEMS = "IN (SELECT value FROM json_each(:items))"
_LINKED = "IN (SELECT value FROM json_each(:linked))"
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
# 対象の投稿がリンクした先の記事の行で、投稿から入れた列(ほかの列は、別の人が書いた記事の文)
LINKED_COLUMNS = (f"id {_LINKED}", ("author", "raw_payload"))
# 文を消すときに閉じる行の条件。記録する記事と、対象の調査・話題の、終わっていない仕事
OPEN_WORK: dict[str, str] = {
    "items": f"(id {_ITEMS} OR id {_LINKED}) AND status <> 'duplicate'"
    " AND skip_reason IS NOT 'withdrawn'",
    "dig_queue": f"(item_id {_ITEMS} OR item_id {_LINKED})"
    " AND (status = 'queued' OR coalesce(now_requested_at, now_started_at) IS NOT NULL)",
    "dig_outside_requests": f"(item_id {_ITEMS} OR item_id {_LINKED})"
    " AND status IN ('requested', 'running')",
    "news_investigations": "status IN ('requested', 'running')"
    f" AND (id {_INVESTIGATIONS} OR EXISTS"
    f" (SELECT 1 FROM json_each(item_ids) AS material WHERE material.value {_LINKED}))",
    "focus_topics": f"id {_TOPICS}",
    "focus_evidence": f"topic_id {_TOPICS}",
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

# 週の問いの材料(app/weekly.py の collect_signals)のうち、対象のもの。table、時刻の列、対象の条件。
# 候補の週を並べる順番にだけ使い、週を外す根拠にはしない
_WEEKLY_MATERIALS = (
    ("signals", "created_at", f"m.item_id {_ITEMS}"),
    ("item_notes", "created_at", f"m.item_id {_ITEMS}"),
    ("dig_dismissals", "dismissed_at", f"m.item_id {_ITEMS}"),
    ("x_signals", "observed_at", TEXT_COLUMNS["x_signals"][0]),
    ("news_investigations", "requested_at", f"m.id {_INVESTIGATIONS}"),
)
# 対象が DB に入った時刻。どれも、書いた後に変わらない列で見る。調査を頼んだ時刻は、頼み直すと変わる
# ので、調査のもとの配信の日の始まり(JST)で見る
_ENTERED = f"""
    SELECT min(at) AS at FROM (
      SELECT fetched_at AS at FROM items WHERE id {_ITEMS}
      UNION ALL SELECT observed_at FROM x_signals WHERE {TEXT_COLUMNS["x_signals"][0]}
      UNION ALL SELECT strftime('%Y-%m-%dT%H:%M:%SZ', d.digest_date, '-9 hours')
        FROM news_investigations AS v JOIN digests AS d ON d.id = v.digest_id
        WHERE v.id {_INVESTIGATIONS}
      UNION ALL SELECT created_at FROM focus_topics WHERE id {_TOPICS})
"""
# LLM が書いた問い(q)。コードが書く文は、今の重点の問いと、巡回の決まった問いの 2 つ。LLM が
# 決まった問いと同じ文を返したときは、根拠が付く
_BY_LLM = (
    "q.focus_topic_id IS NULL AND NOT (q.kind = 'patrol' AND q.question = :fallback"
    " AND q.evidence_json = '[]')"
)

# 調査のノートの frontmatter にある材料の数と、「材料」の 1 行(app/investigate.py の render_note)。
# URL に、崩した跡でありうる記号(`\`・バッククォート・文字参照)があれば、行として読まない。題の中の
# `]` は `\]` と書かれるので、リンクの終わりとして読まない
_MATERIAL_COUNT = re.compile(r"^materials: ([0-9]+)$", re.M)
_MATERIAL = re.compile(r"[0-9]+\. \[.*(?<!\\)\]\((https?://(?:(?!&lt;|&#)[^\s()\\`])+)\)\(.*\)")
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
    linked: list[int]  # 対象の投稿がリンクした先の記事。記録するが、記事の文は消さない
    posts: list[str]
    investigations: list[int]
    topics: list[int]  # 証拠が対象だけの、今の重点の話題(名前も対象から作っている)
    shared_topics: list[int]  # 対象のほかにも証拠がある話題
    urls: set[str]  # 調査の材料と比べる URL(ノートのリンクに書く形)
    missing: list[str]  # 引数のうち、記事の行もシグナルの行も無いもの
    weeks: list[str]  # 人が選んだ、LLM の問いを消す週(weekly_questions.week_date)
    unrecorded: list[str]  # 記録で止められない投稿。いいねとリポストが、また入りうる

    def params(self) -> dict[str, str]:
        return {
            "items": json.dumps(self.items),
            "linked": json.dumps(self.linked),
            "posts": json.dumps(self.posts),
            "investigations": json.dumps(self.investigations),
            "topics": json.dumps(self.topics),
            "weeks": json.dumps(self.weeks),
        }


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
    unreadable: list[str]  # 本文がほかの列と合わず、どちらも変えない配信の日付


def render_withdraw(
    conn: sqlite3.Connection,
    refs: Sequence[str],
    item_ids: Sequence[int] = (),
    investigation_ids: Sequence[int] = (),
    weeks: Sequence[str] = (),
) -> str:
    """対象、残っている文の行数、自分で書いた文、候補を並べる(読み取りだけ)。

    読めない URL は UrlError、DB に無い id と週は ValueError にする。
    """
    conn.execute("BEGIN")  # 同じ時点の DB から読む
    try:
        return report(conn, find_targets(conn, refs, item_ids, investigation_ids, weeks))
    finally:
        conn.execute("ROLLBACK")


def find_targets(
    conn: sqlite3.Connection,
    refs: Sequence[str],
    item_ids: Sequence[int] = (),
    investigation_ids: Sequence[int] = (),
    weeks: Sequence[str] = (),
) -> Targets:
    """引数(URL か投稿の ID、記事と調査の id、週の問いを作った日)から、文を消す対象を決める。"""
    _require(conn, "items", item_ids)
    _require(conn, "news_investigations", investigation_ids)
    _require(conn, "weekly_questions", weeks, "week_date")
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
    linked = conn.execute(
        "SELECT i.id FROM items AS i JOIN sources AS s ON s.id = i.source_id"
        " WHERE s.type = 'x' AND i.external_id IN (SELECT value FROM json_each(?))"
        " AND i.id NOT IN (SELECT value FROM json_each(?)) ORDER BY i.id",
        (json.dumps(posts), json.dumps(ids)),
    )
    linked = [row["id"] for row in linked]
    # これから記録する行のどれも、その投稿を指さない(withdrawn_signal と同じ見方)
    unrecorded = conn.execute(
        "SELECT value FROM json_each(?) AS post WHERE NOT EXISTS (SELECT 1 FROM items AS i"
        " JOIN sources AS s ON s.id = i.source_id WHERE i.id IN (SELECT value FROM json_each(?))"
        " AND (i.canonical_url = ? || post.value OR (s.type = 'x' AND i.external_id = post.value)"
        " OR i.id IN (SELECT item_id FROM x_signals WHERE tweet_id = post.value)))",
        (json.dumps(posts), json.dumps(ids + linked), POST_URL),
    ).fetchall()
    return Targets(
        items=ids,
        linked=linked,
        posts=posts,
        investigations=investigations,
        topics=[topic for topic, only in topics.items() if only],
        shared_topics=[topic for topic, only in topics.items() if not only],
        urls={md_url(form) for url in urls for form in stored_urls(url)},
        missing=missing,
        weeks=sorted(set(weeks)),
        unrecorded=[
            row["value"] for row in unrecorded if not is_withdrawn_post(conn, row["value"])
        ],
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


def _require(
    conn: sqlite3.Connection, table: str, ids: Sequence[int | str], column: str = "id"
) -> None:
    unknown = conn.execute(
        f"SELECT value FROM json_each(?) WHERE value NOT IN (SELECT {column} FROM {table})",
        (json.dumps(list(ids)),),
    ).fetchall()
    if unknown:
        raise ValueError(f"{table} に無い {column}: {_join(row['value'] for row in unknown)}")


def text_rows(
    conn: sqlite3.Connection, targets: Targets, changes: Iterable[Change]
) -> dict[str, int]:
    """対象の文が残っている行の数。table は TEXT_COLUMNS と MIXED_COLUMNS のすべて。

    changes は、同じ対象の mixed_rows。
    """
    counts = dict.fromkeys(MIXED_COLUMNS, 0) | Counter(change.table for change in changes)
    for table, (scope, columns) in [*TEXT_COLUMNS.items(), ("items", LINKED_COLUMNS)]:
        filled = " OR ".join(f"{column} <> ''" for column in columns)
        counts[table] = counts.get(table, 0) + _count(
            conn, table, f"({scope}) AND ({filled})", targets
        )
    return counts


def _count(conn: sqlite3.Connection, table: str, scope: str, targets: Targets) -> int:
    [count] = conn.execute(f"SELECT count(*) FROM {table} WHERE {scope}", targets.params())
    return count[0]


def mixed_rows(conn: sqlite3.Connection, targets: Targets) -> Mixed:
    """MIXED_COLUMNS のうち対象の文が残っている行と、文を除いた後の値。DB は読むだけ。"""
    unreadable: list[str] = []
    # 前に消した話題も探す。証拠から切り離した後は対象に入らないが、合わない配信には名前が残る
    topics = {*targets.topics, *erased_topics(conn)}
    changes = [
        *_digest_changes(conn, set(targets.items), topics, unreadable),
        *_topic_changes(conn, targets),
        *_question_changes(conn, targets),
    ]
    return Mixed(changes, unreadable)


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
        new = {"name": f"{ERASED_TOPIC}{row['id']}", "terms": "[]"}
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


def _question_changes(conn: sqlite3.Connection, targets: Targets) -> Iterator[Change]:
    """対象の話題を続けるかを聞いた問い(コードが名前を入れて書く)と、人が選んだ週の LLM の問い。

    LLM は週の材料の全部を読んで書くので、その週に LLM が書いた問いは、どれにも対象の文が入りうる。
    """
    for row in conn.execute(
        "SELECT q.*, p.id AS proposal_id, p.line, p.status FROM weekly_questions AS q"
        " LEFT JOIN weekly_profile_proposals AS p ON p.question_id = q.id"
        f" WHERE q.focus_topic_id {_TOPICS}"
        f" OR (q.week_date IN (SELECT value FROM json_each(:weeks)) AND {_BY_LLM}) ORDER BY q.id",
        targets.params() | {"fallback": PATROL_FALLBACK},
    ):
        where = f"週の問い {row['week_date']} の {row['position']} 問目"
        new = {"question": ERASED, "evidence_json": "[]", "profile_line": None}
        added = "関心プロファイルに足す 1 行: "
        texts = [row["question"]]
        # 案の行は、そう と答えたときに作る。文が同じなら、下で 1 回だけ出す
        proposed = row["proposal_id"] is not None and row["line"] != ERASED
        if row["profile_line"] and not (proposed and row["profile_line"] == row["line"]):
            texts.append(added + row["profile_line"])
        if evidence := _evidence(row["evidence_json"]):
            texts.append(evidence)
        yield from _changed("weekly_questions", row, new, where, *texts)
        if proposed:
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
    # 形の違うものが 1 つでもあれば、全部をそのまま出す
    if not isinstance(entries, list) or not all(map(_is_evidence, entries)):
        return f"根拠(題に分けられない): {text}"
    titles = [entry["title"] for entry in entries if entry.get("title")]
    return "根拠の題: " + " / ".join(titles) if titles else None


def _is_evidence(entry: object) -> bool:
    """app/weekly.py の select_questions が書く根拠(題のある材料か、題の無い集計・前の答え)。"""
    match entry:
        case {"kind": str(kind), **rest} if kind in UNTITLED_EVIDENCE:
            return not rest
        case {"kind": str(kind), "title": str() | None, **rest}:
            return kind in SIGNAL_LABELS and not rest
    return False


def question_weeks(conn: sqlite3.Connection, targets: Targets) -> tuple[list[str], list[str]]:
    """LLM が書いた問いに、対象の文が入りうる週。先に見るとよい週と、ほかの週に分ける。

    どの材料を LLM に渡したかは残っていない。件数の上限で外れたか、抜粋が残っていたか、いつ頼んだ
    調査かも、後からは分からないので、材料があったことは示せない。そこで、週は人が選ぶ。候補から
    外すのは、対象が DB に入る前に作った週と、もう文の無い週だけ。前の週の問いも LLM に渡すので、
    取り下げを記録した後の週も外さない。

    先に見るとよいのは、作る前に対象の記録がある週と、対象の話題を続けるかを聞いた週。材料を集めた
    時刻は残っていないので、材料の期間より 1 日長く見る。
    """
    near = " OR ".join(
        [
            "EXISTS (SELECT 1 FROM weekly_questions AS f"
            f" WHERE f.week_date = week.week_date AND f.focus_topic_id {_TOPICS})"
        ]
        + [
            f"EXISTS (SELECT 1 FROM {table} AS m WHERE ({scope}) AND m.{at} BETWEEN"
            f" strftime('%Y-%m-%dT%H:%M:%SZ', week.written, '-{WINDOW_DAYS + 1} days')"
            " AND week.written)"
            for table, at, scope in _WEEKLY_MATERIALS
        ]
    )
    rows = conn.execute(
        f"WITH entered AS ({_ENTERED}), week AS ("
        "SELECT q.week_date, min(q.created_at) AS written FROM weekly_questions AS q"
        " LEFT JOIN weekly_profile_proposals AS p ON p.question_id = q.id"
        # 外すのは、_question_changes が書く値と、全部の列が同じ行だけ
        f" WHERE {_BY_LLM} AND ((q.question, q.evidence_json, q.profile_line)"
        " IS NOT (:erased, '[]', NULL) OR p.line <> :erased)"
        " AND q.week_date NOT IN (SELECT value FROM json_each(:weeks)) GROUP BY q.week_date)"
        f" SELECT week.week_date, ({near}) AS near FROM week JOIN entered"
        " ON week.written >= entered.at ORDER BY week.week_date",
        targets.params() | {"fallback": PATROL_FALLBACK, "erased": ERASED},
    ).fetchall()
    return (
        [row["week_date"] for row in rows if row["near"]],
        [row["week_date"] for row in rows if not row["near"]],
    )


def _post_id(url: str) -> str | None:
    """X の投稿の URL なら、その ID。normalize_url がそろえない host(mobile.x.com など)も読む。"""
    post = _POST.fullmatch(url)
    return post[1] if post and is_x_url(url) else None


def report(conn: sqlite3.Connection, targets: Targets) -> str:
    """人が読む報告。文を消すときに書くものは、どれもここに出す(app/withdraw_write.py)。"""
    lines = [
        "取り下げの対象(DB には書いていない)",
        f"  記事(items.id。同じ文で重ねた行を含む): {_join(targets.items)}",
        *_urls(conn, targets.items),
        "  対象の投稿がリンクした先の記事(一覧から外し、投稿者の名前と取得した元データを消す。"
        f"記事の文も消すなら --item で足す): {_join(targets.linked)}",
        *_urls(conn, targets.linked),
        f"  X の投稿の ID: {_join(targets.posts)}",
        f"  調査(news_investigations.id): {_join(targets.investigations)}",
        f"  今の重点の話題(focus_topics.id。証拠が対象だけのもの): {_join(targets.topics)}",
        f"  LLM の問いを消す週(--week で足したもの): {_join(targets.weeks)}",
    ]
    if targets.missing:
        lines += [
            f"  DB に行が無い: {_join(map(_ascii, targets.missing))}",
            "    X の投稿は投稿の ID か /status/ の URL で、短縮 URL は開いた先の URL で渡す",
        ]
    if targets.unrecorded:
        lines += [
            f"  記録できない投稿(抜粋は消す): {_join(targets.unrecorded)}",
            "    指す記事の行が無い。いいねとリポストを取り込むと、抜粋がまた入ることがある",
        ]
    lines += ["", "文が残っている行"]
    mixed = mixed_rows(conn, targets)
    rows = text_rows(conn, targets, mixed.changes)
    counts = {table: count for table, count in rows.items() if count}
    lines += [f"  {table}: {count}" for table, count in counts.items()] or ["  なし"]
    work = {table: _count(conn, table, scope, targets) for table, scope in OPEN_WORK.items()}
    lines += [
        "",
        "閉じる行(記事は選抜の対象から外し、キューと調査は終わらせ、話題は外して証拠から切り離す)",
    ]
    lines += [f"  {table}: {count}" for table, count in work.items() if count] or ["  なし"]
    if stopped := _stopped(conn, targets):
        lines.append(f"  作り終えずに止める調査(news_investigations.id): {_join(stopped)}")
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
        "vault から人が消すもの(名前は DB からも消えるので、文を消した後は出せない)",
    ]
    lines += [f"  {label}: {_join(found)}" for label, found in _notes(conn, targets, mixed)]
    lines += [
        # 朝の処理は、送る前にノートを書く。送る前に作り直すと、前の世代は DB に残らない
        "  送る前に作り直した配信の Daily は、日付が出ないことがある。"
        "記事の id、URL、話題の名前でも vault を探す",
        "",
        "候補(自動では対象にしない。当たるものは --item・--investigation・--week で足す)",
    ]
    lines += [f"  {label}: {_join(found)}" for label, found in _candidates(conn, targets, mixed)]
    return "\n".join(lines)


def _urls(conn: sqlite3.Connection, ids: list[int]) -> list[str]:
    """id だけでは、どの記事かが人にも、書く前の照合(app/withdraw_write.py)にも分からない。"""
    rows = conn.execute(
        "SELECT id, canonical_url FROM items WHERE id IN (SELECT value FROM json_each(?))"
        " ORDER BY id",
        (json.dumps(ids),),
    )
    return [f"    {row['id']}: {_ascii(row['canonical_url'])}" for row in rows]


def _stopped(conn: sqlite3.Connection, targets: Targets) -> list[int]:
    scope = OPEN_WORK["news_investigations"]
    rows = conn.execute(
        f"SELECT id FROM news_investigations WHERE {scope} ORDER BY id", targets.params()
    )
    return [row["id"] for row in rows]


def _notes(
    conn: sqlite3.Connection, targets: Targets, mixed: Mixed
) -> list[tuple[str, list[object]]]:
    names = conn.execute(
        f"SELECT note_name AS name FROM dig_results WHERE item_id {_ITEMS}"
        f" UNION SELECT source_note_name FROM dig_results WHERE item_id {_ITEMS}"
        f" UNION SELECT note_name FROM news_investigations WHERE id {_INVESTIGATIONS}"
        " ORDER BY name",
        targets.params(),
    )
    # Daily は、本文に出さない 🔖 も、記事の題の入ったノートの名前でリンクする。--force で配信を
    # 作り直しても書き直さないので、前の世代のメッセージも見る
    dates = conn.execute(
        "SELECT d.digest_date FROM digests AS d, json_each(d.bookmark_item_ids) AS saved"
        f" WHERE saved.value {_ITEMS}"
        " UNION SELECT d.digest_date FROM digest_messages AS m JOIN digests AS d"
        f" ON d.id = m.digest_id WHERE m.item_id {_ITEMS}",
        targets.params(),
    )
    days = {row["digest_date"] for row in dates} | {
        change.where.removeprefix("配信 ")
        for change in mixed.changes
        if change.table in ("digests", "digest_messages")
    }
    return [
        (
            "Items の、名前が次の形で始まるノート(YYYYMMDD は配信の日付)",
            [f"YYYYMMDD-{item}-" for item in targets.items],
        ),
        ("DeepDive のノート", [_visible(row["name"]) for row in names if row["name"]]),
        ("Daily の、次の日のノートにある対象の文", sorted(days | {*mixed.unreadable})),
    ]


def _mixed_texts(changes: list[Change]) -> list[str]:
    places: dict[str, dict[str, None]] = {}
    for change in changes:
        # 配信のヘッダのコピーは、普段は digests と同じ中身なので、同じ文を 1 つにする
        places.setdefault(change.where, {}).update(dict.fromkeys(change.texts))
    lines = []
    for where, texts in places.items():
        lines += [f"  {where}", *(f"    {_visible(text)}" for text in texts)]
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
            lines += [f"    {_visible(line)}" for line in row["text"].split("\n")]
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
    stopped = _stopped(conn, targets)
    materials = {row["id"]: _material_urls(row["note_markdown"]) for row in investigations}
    near, others = question_weeks(conn, targets)
    if not (targets.items or targets.posts or targets.investigations):
        near = others = ["調べていない(記事か投稿か調査を渡すと出る)"]
    return [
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
            [
                row["id"]
                for row in investigations
                if row["status"] != "done" and row["id"] not in stopped
            ],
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
            "週の問いのうち、作る前に対象への反応などの記録がある週(作った日。先に見るとよい)",
            near,
        ),
        (
            "ほかの、対象が DB に入ってから作った週の問い(作った日)",
            others,
        ),
        (
            "対象のほかにも証拠がある、今の重点の話題(名前は残す)",
            [
                f"{row['id']}({_visible(row['name'])})"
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


def _ascii(url: str) -> str:
    """見た目の似た文字も区別できるように、ASCII 以外の文字をすべて `\\u3042` の形にした URL。"""
    return json.dumps(url)[1:-1]


def _visible(text: str) -> str:
    """見えない文字と、普通の空白と見分けにくい文字を、`\\u001b` の形にした文。

    違う文が同じ表示になると、人も、書く前の照合(app/withdraw_write.py)も、違いを見落とす。
    """
    return "".join(
        char if char.isprintable() and char != "\\" else json.dumps(char)[1:-1] for char in text
    )


def _join(values: Iterable[object]) -> str:
    return ", ".join(map(str, values)) or "なし"
