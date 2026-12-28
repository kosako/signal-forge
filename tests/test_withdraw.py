"""取り下げの対象と候補(`intel withdraw`。GH#768・設計 01 §6)。"""

from __future__ import annotations

import json
import random
import sqlite3
from itertools import zip_longest
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app.cli import app
from app.db import apply_migrations, connect
from app.investigate import (
    InvestigationDraft,
    InvestigationRequest,
    Material,
    render_note,
)
from app.normalize import UrlError, content_hash, normalize_text_for_hash, normalize_url
from app.note_body import md_url
from app.withdraw import (
    MIXED_COLUMNS,
    TEXT_COLUMNS,
    _material_urls,
    find_targets,
    mixed_rows,
    render_withdraw,
    text_rows,
)

AT = "2026-12-20T02:00:00Z"
POST = "https://x.com/i/web/status/"
CONTROL = "対照"

# --- 列の分類 ---

# どの記事のことかが残っていない、本人の文。候補に出して人が決める
HUMAN = {"digest_notes": "note", "weekly_question_notes": "note"}
# URL・投稿の id・文の hash。同じ記事をもう一度集めないために残す
KEYS = {
    "items": "external_id url canonical_url content_hash",
    "x_signals": "tweet_id",
    "x_signal_cursors": "since_id",
    "short_url_resolutions": "entry_key url canonical_url",
    "focus_evidence": "subject",
    "sources": "cursor last_error",
    "collect_runs": "error",
    "x_signal_runs": "error",
    "documents": "extraction_error",
    "news_choices": "event_key",
}
# 決まった語・id・件数・設定。記事の文は入らない
NO_TEXT = {
    "analyses": "run_id category novelty negative_labels engine model prompt_version input_hash "
    "source_language",
    "analysis_review_calls": "run_id model error_kind",
    "analysis_reviews": "verdict changed_fields",
    "budget_cuts": "run_id kind",
    "collect_runs": "status",
    "dig_backlog_messages": "old_item_ids",
    "dig_questions": "request status kind",
    "dig_outside_requests": "status failure",
    "dig_queue": "status source now_callback_id",
    "dig_results": "run_id review_status bilingual_language",
    "dig_review_calls": "run_id model",
    "digests": "run_id status item_ids delivery_status bookmark_item_ids",
    "documents": "language extraction_status",
    "failed_updates": "update_kind error_class failure_path",
    "focus_evidence": "signal_kind run_id",
    "focus_matches": "run_id prompt_version",
    "focus_topics": "status",
    "focus_x_slots": "status replaced_query shown_slots",  # 後の 2 つは config の枠のコピー
    "investigation_x_reads": "status",
    "item_translations": "status failure",
    "items": "status skip_reason",
    "llm_fallback_calls": "run_id stage model primary_error",
    "news_choices": "choice",
    "news_investigations": "generation_key item_ids status failure request_callback_id",
    "processed_callbacks": "callback_id kind",
    "read_confirm_messages": "item_ids",
    "reader_operations": "operation_id kind refused_reason",
    "schema_migrations": "filename",
    "signals": "kind value callback_id",
    "sources": "type name config moved_url",
    "telegram_state": "key value",
    "weekly_answers": "value",
    "weekly_profile_proposals": "section status",
    "weekly_questions": "kind run_id prompt_version",
    "withdrawals": "kind",
    "x_signal_cursors": "kind",
    "x_signal_runs": "status run_id outcomes",
    "x_signals": "kind run_id",
}


def test_every_column_that_can_hold_text_is_classified(conn) -> None:
    """列を足したら、記事の文が入るかを決めて、どれか 1 つに入れる(時刻と日付の列は除く)。"""
    tables = {
        row["name"]: row["strict"]
        for row in conn.execute("SELECT name, strict FROM pragma_table_list")
        if not row["name"].startswith("sqlite_")
    }
    # STRICT の table では、INTEGER と REAL の列に文は入らない
    assert all(tables.values())
    columns = {
        (table, row["name"])
        for table in tables
        for row in conn.execute("SELECT name, type FROM pragma_table_info(?)", (table,))
        if row["type"] not in ("INTEGER", "REAL") and not row["name"].endswith(("_at", "_date"))
    }
    texts = {table: names for table, (_, names) in TEXT_COLUMNS.items()}
    ours = [
        {table: names.split() for table, names in group.items()} for group in (HUMAN, KEYS, NO_TEXT)
    ]
    classified = [
        (table, column)
        for group in (texts, MIXED_COLUMNS, *ours)
        for table, names in group.items()
        for column in names
    ]
    assert sorted(classified) == sorted(columns)


# --- 対象と候補 ---


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute(
        "INSERT INTO sources (type, name) VALUES "
        "('rss', 'feed'), ('x', 'x:bookmark'), ('x', 'x:home')"
    )
    yield conn
    conn.close()


def add_item(
    conn,
    canonical_url: str,
    *,
    url: str | None = None,
    source: str = "feed",
    external_id: str | None = None,
    text: str | None = None,
    dup_of: int | None = None,
) -> int:
    normalized = normalize_text_for_hash(None, canonical_url if text is None else text)
    return conn.execute(
        "INSERT INTO items (source_id, external_id, url, canonical_url, content_hash, "
        "dup_of_item_id) SELECT id, ?, ?, ?, ?, ? FROM sources WHERE name = ?",
        (
            external_id,
            url or canonical_url,
            canonical_url,
            # 既定では、記事ごとに違う hash にする
            f"sha256:{canonical_url}" if text is None else content_hash(normalized),
            dup_of,
            source,
        ),
    ).lastrowid


def add_signal(conn, kind: str, tweet_id: str, item_id: int | None = None) -> None:
    conn.execute(
        "INSERT INTO x_signals (kind, tweet_id, text_excerpt, observed_at, item_id) "
        "VALUES (?, ?, '抜粋', ?, ?)",
        (kind, tweet_id, AT, item_id),
    )


def add_investigation(
    conn, item_ids: list[int], *, note: str | None = None, status: str = "done"
) -> int:
    conn.execute(
        "INSERT OR IGNORE INTO digests (id, digest_date, markdown, item_ids, item_count) "
        "VALUES (1, '2026-12-20', '', '[]', 0)"
    )
    return conn.execute(
        "INSERT INTO news_investigations (digest_id, event_index, label, summary, item_ids, "
        "note_markdown, status) "
        "SELECT 1, count(*) + 1, '見出し', '要約', ?, ?, ? FROM news_investigations",
        (json.dumps(item_ids), note, status),
    ).lastrowid


# 調査のノートの書き方(app/investigate.py・app/export/neutralize.py)に関わる記号と、改行に近い字
NOTE_PIECES = [
    *("a", "1", "記事", " ", "\u3000", "\xa0", "\x85", "\u2028", "\x0b", "\x0c", "\n", "\n\n"),
    *(
        "![",
        "[",
        "]",
        "(",
        ")",
        "](",
        "[[x]]",
        "![[x]]",
        "<",
        ">",
        "<b>",
        "<!--",
        "-->",
        "\\",
        "\\[",
    ),
    *(
        "!",
        "`",
        "```",
        "*",
        "_",
        "~",
        "$",
        "|",
        '"',
        "'",
        "#t",
        "?q=",
        "&k=",
        "&lt;",
        "&#91;",
        "%28",
    ),
    *("://", "https://b.example/", "1. [x](https://c.example/)(h・報道)", "\n## 材料\n"),
    *("\nmaterials: 1\n", "\n---\n"),
]


def note_with(*urls: str, titles=(), body: str = "本文", name: str = "見出し") -> str:
    """材料に urls を持つ調査のノート(本番と同じ組み立てで作る)。"""
    draft = InvestigationDraft(
        title_ja=name, what_happened=body, background="", impact="", coverage=""
    )
    materials = [
        Material(n, None, "news", title, "a.example", url, None, "")
        for n, (url, title) in enumerate(zip_longest(urls, titles, fillvalue="題"), start=1)
    ]
    request = InvestigationRequest(1, 1, "2026-12-20", 1, name, "要約", (), None)
    return render_note(request, draft, materials, AT)


def candidate(report: str, label: str) -> str:
    """報告の候補のうち、label で始まる行の値。"""
    [line] = [line for line in report.splitlines() if line.startswith(f"  {label}")]
    return line.rpartition(": ")[2]


@pytest.mark.parametrize(
    "ref",
    [
        "1234",
        f"{POST}1234",
        "https://twitter.com/someone/status/1234?s=20",
        "https://mobile.twitter.com/someone/status/1234/photo/1",
        "https://mobile.x.com/someone/status/1234",
    ],
)
def test_a_post_is_found_by_its_whole_id(conn, ref) -> None:
    saved = add_item(conn, f"{POST}1234", source="x:home", external_id="1234")
    add_item(conn, f"{POST}12345", source="x:home", external_id="12345")
    add_item(conn, f"{POST}123", source="x:home", external_id="123")
    for tweet_id in ("1234", "12345", "123"):
        add_signal(conn, "like", tweet_id)
    targets = find_targets(conn, [ref])
    assert (targets.items, targets.posts, targets.missing) == ([saved], ["1234"], [])
    assert text_rows(conn, targets, [])["x_signals"] == 1


def test_a_post_saved_under_another_host_name_is_found(conn) -> None:
    saved = add_item(conn, "https://mobile.x.com/someone/status/1234")
    for other in (
        "https://mobile.x.com/someone/status/12345",
        "https://mobile.x.com/someone/status/1234abc",
        "http://mobile.twitter.com:8080/someone/status/1234",
        "https://a.example/someone/status/1234",
    ):
        add_item(conn, other)
    add_signal(conn, "like", "1234")
    for ref in ("1234", "https://mobile.x.com/someone/status/1234/photo/1"):
        targets = find_targets(conn, [ref])
        assert (targets.items, targets.posts) == ([saved], ["1234"])
    assert find_targets(conn, [], [saved]).posts == ["1234"]


@pytest.mark.parametrize(
    "ref",
    [
        "https://help.x.com/ja/rules?utm_source=mail",
        "https://mobile.x.com/someone/status/1234abc",
        "http://mobile.twitter.com:8080/someone/status/1234",
    ],
)
def test_only_posts_are_read_across_host_names(conn, ref) -> None:
    add_item(conn, f"{POST}1234")
    add_item(conn, "https://x.com/ja/rules")
    add_signal(conn, "like", "1234")
    saved = add_item(conn, normalize_url(ref))
    targets = find_targets(conn, [ref])
    assert (targets.items, targets.posts) == ([saved], [])


@pytest.mark.parametrize(
    ("canonical", "url", "ref"),
    [
        ("https://a.example/p", None, "https://A.example/p/?utm_source=x#top"),
        ("https://a.example", None, "https://a.example/"),  # GH#682 より前の行
        ("https://a.example/p", "https://short.example/1", "https://short.example/1"),
        ("https://a.example/p", "https://short.example/1?s=2", "https://short.example/1?s=2"),
    ],
)
def test_an_article_is_found_by_its_url(conn, canonical, url, ref) -> None:
    saved = add_item(conn, canonical, url=url)
    add_item(conn, "https://a.example/other")
    targets = find_targets(conn, [ref])
    assert (targets.items, targets.missing) == ([saved], [])


@pytest.mark.parametrize("asked", ["parent", "copy", "sibling"])
def test_copies_of_the_same_text_are_targets(conn, asked) -> None:
    parent = add_item(conn, f"{POST}1")
    copy = add_item(conn, f"{POST}2", dup_of=parent)
    sibling = add_item(conn, "https://a.example/3", dup_of=parent)
    other = add_item(conn, "https://a.example/4")
    add_item(conn, "https://a.example/5", dup_of=other)
    ids = {"parent": parent, "copy": copy, "sibling": sibling}
    targets = find_targets(conn, [], [ids[asked]])
    assert targets.items == [parent, copy, sibling]
    assert targets.posts == ["1", "2"]


def test_rows_with_the_same_url_are_targets(conn) -> None:
    # path の無い URL の書き方が違う 2 行(GH#682)と、重ねた行の側にある、host の別名の 2 行
    rows = [add_item(conn, "https://a.example?id=7"), add_item(conn, "https://a.example/?id=7")]
    rows.append(add_item(conn, f"{POST}1234", dup_of=rows[1]))
    rows.append(add_item(conn, "https://mobile.x.com/someone/status/1234"))
    add_item(conn, "https://a.example/?id=8")
    for row in rows:
        assert find_targets(conn, [], [row]).items == rows
    assert find_targets(conn, ["https://a.example?id=7"]).items == rows


def test_a_saved_url_is_not_normalized_again(conn) -> None:
    # 1 回目の正規化は末尾の `/` だけを除き、2 回目は残った空白も除く
    saved = [normalize_url(f"https://a.example{path}") for path in ("/p /", "/p")]
    assert saved == ["https://a.example/p ", normalize_url("https://a.example/p ")]
    items = [add_item(conn, url) for url in saved]
    notes = [add_investigation(conn, [], note=note_with(url)) for url in saved]
    refs = ("https://a.example/p /", "https://a.example/p")
    for ref, item, note in zip(refs, items, notes, strict=True):
        assert find_targets(conn, [ref]).items == [item]
        assert find_targets(conn, [], [item]).items == [item]
        for report in (render_withdraw(conn, [ref]), render_withdraw(conn, [], [item])):
            assert candidate(report, "材料に同じ URL がある調査") == str(note)


def test_rows_that_kept_the_original_url_match_only_by_the_root_slash(conn) -> None:
    # URL を読めなかった行と、短縮 URL を解決できなかった行は、元の文字列を canonical_url に持つ
    for group in (
        ["https://example.com]/bad"],
        ["https://bit.ly?", "https://bit.ly/?"],
        ["https://bit.ly/"],
        ["https://bit.ly#top", "https://bit.ly/#top"],
        ["https://bit.lyp"],
        ["https://bit.ly/p/"],
        ["https://bit.ly/p"],
        [f"{POST}1234", "https://mobile.x.com/someone/status/1234?s=20"],
        ["ftp://x.com/someone/status/1234"],
        ["https://user@x.com/someone/status/1234"],
        ["https://x.com:99999/someone/status/1234"],
        ["https://[v1.x.com]/someone/status/1234"],
    ):
        rows = [add_item(conn, url) for url in group]
        for row in rows:
            targets = find_targets(conn, [], [row])
            assert targets.items == rows, group
            assert targets.posts == (["1234"] if group[0].startswith(POST) else []), group


def test_the_article_a_post_links_to_is_listed_apart(conn) -> None:
    linked = add_item(conn, "https://a.example/p", source="x:bookmark", external_id="1234")
    add_item(conn, "https://a.example/q", source="x:bookmark", external_id="12345")
    add_item(conn, "https://a.example/r", external_id="1234")  # RSS の guid は投稿の id ではない
    add_signal(conn, "bookmark", "1234", linked)
    add_signal(conn, "like", "1234")
    add_signal(conn, "like", "12345")
    targets = find_targets(conn, ["1234"])
    assert (targets.items, targets.missing) == ([], [])
    assert candidate(render_withdraw(conn, ["1234"]), "対象の投稿がリンクした") == str(linked)
    # 記事を求められたときは、リンクした投稿を対象にしない。その投稿のシグナルの抜粋は数える
    targets = find_targets(conn, ["https://a.example/p"])
    assert (targets.items, targets.posts) == ([linked], [])
    assert text_rows(conn, targets, [])["x_signals"] == 2
    # --item で足すと、記事として扱う
    report = render_withdraw(conn, ["1234"], [linked])
    assert candidate(report, "対象の投稿がリンクした") == "なし"


def test_the_same_text_is_a_candidate_unless_there_is_no_text(conn) -> None:
    add_item(conn, "https://a.example/1", text="同じ文")
    same = add_item(conn, "https://a.example/2", text="同じ文")
    add_item(conn, "https://a.example/3", text="")
    add_item(conn, "https://a.example/4", text="")
    add_item(conn, "https://a.example/5", text="別の文")
    assert candidate(render_withdraw(conn, ["https://a.example/1"]), "同じ文の") == str(same)
    assert candidate(render_withdraw(conn, ["https://a.example/3"]), "同じ文の") == "なし"
    # URL を読めなかった記事は、hash を空で持つ
    conn.execute("UPDATE items SET content_hash = '' WHERE id <> ?", (same,))
    assert candidate(render_withdraw(conn, ["https://a.example/3"]), "同じ文の") == "なし"


def test_investigations_that_used_the_article_are_targets(conn) -> None:
    item = add_item(conn, "https://a.example/1")
    used = add_investigation(conn, [item + 1, item])
    asked = add_investigation(conn, [])
    add_investigation(conn, [item + 1])
    assert find_targets(conn, ["https://a.example/1"], [], [asked]).investigations == [used, asked]


@pytest.mark.parametrize(
    ("ref", "same", "other"),
    [
        ("1234", f"{POST}1234", f"{POST}12345"),
        ("1234", "https://mobile.x.com/someone/status/1234", "https://mobile.x.com/someone"),
        ("https://a.example/w/A_(b)", "https://a.example/w/A_(b)", "https://a.example/w/A_"),
        ("https://a.example/?a=1&lt=2", "https://a.example/?a=1&lt=2", "https://a.example/?a=1<=2"),
        ("https://a.example/a<1", "https://a.example/a<1", "https://a.example/a"),
    ],
)
def test_investigations_with_the_url_in_materials_are_candidates(conn, ref, same, other) -> None:
    found = add_investigation(conn, [], note=note_with("https://b.example/", same))
    # 材料の節より前は見ない(本文のリンクは、材料にしたことを示さない)
    note = note_with(other).replace("本文", f"[題]({same})\n\n## 材料\n1. [題]({same})(a・記事)")
    add_investigation(conn, [], note=note)
    report = render_withdraw(conn, [ref])
    assert candidate(report, "材料に同じ URL がある調査") == str(found)
    assert candidate(report, "材料の URL を読めない調査") == "なし"


@pytest.mark.parametrize("saved", ["https://a.example?id=7", "https://a.example/?id=7"])
def test_materials_are_compared_in_every_form_of_the_url(conn, saved) -> None:
    # 解決する前の短縮 URL と、GH#682 の前と後の形
    urls = ("https://short.example/1", "https://a.example?id=7", "https://a.example/?id=7")
    item = add_item(conn, saved, url=urls[0])
    found = [add_investigation(conn, [], note=note_with(url)) for url in urls]
    report = render_withdraw(conn, [], [item])
    assert candidate(report, "材料に同じ URL がある調査") == ", ".join(map(str, found))


@pytest.mark.parametrize(
    "url",
    [
        "https://a.example/a![1]",  # `!` の前に `\` が付く
        "https://a.example/記事\u3000続報",
        "https://a.example/a<b",  # `&lt;` に変わる
        "https://a.example/a&lt;b",  # 元からこの字のときと、区別できない
        "https://a.example/a`b",
    ],
)
def test_investigations_with_an_unreadable_material_are_listed(conn, url) -> None:
    unreadable = add_investigation(conn, [], note=note_with("https://b.example/", url))
    disarmed = note_with(url).replace("://", "&#58;//").replace("[", "&#91;")
    ids = [unreadable, add_investigation(conn, [], note=disarmed)]
    # 材料の数が分からないノートも、読めたことにしない
    ids.append(add_investigation(conn, [], note=note_with(POST).replace("materials: 1\n", "")))
    report = render_withdraw(conn, [url])
    assert candidate(report, "材料に同じ URL がある調査") == "なし"
    assert candidate(report, "材料の URL を読めない調査") == ", ".join(map(str, ids))


def test_materials_are_never_misread() -> None:
    """読めたと答えたノートに、材料の URL の漏れが無い。記号の並びは固定の種で作る。"""
    rng = random.Random(768)
    outcomes = set()
    for _ in range(400):
        text = ["".join(rng.choices(NOTE_PIECES, k=rng.randint(0, 3))) for _ in range(6)]
        urls = [f"https://a.example/{part}" for part in text[:2]]
        note = note_with(*map(normalize_url, urls), titles=text[2:4], body=text[4], name=text[5])
        read = _material_urls(note)
        outcomes.add(read is None)
        assert read is None or read == {md_url(normalize_url(url)) for url in urls}, note
    assert outcomes == {True, False}


def test_investigations_that_cannot_be_checked_are_listed_apart(conn) -> None:
    unknown = add_investigation(conn, [])
    making = [add_investigation(conn, [], status=status) for status in ("requested", "running")]
    add_investigation(conn, [], status="failed")
    add_investigation(conn, [], note=note_with("https://b.example/"))
    report = render_withdraw(conn, ["1234"])
    assert candidate(report, "材料に同じ URL がある調査") == "なし"
    assert candidate(report, "材料の URL を読めない調査") == str(unknown)
    assert candidate(report, "作っている途中の調査") == ", ".join(map(str, making))


def seed_texts(conn, name: str, tweet_id: str) -> tuple[int, int]:
    """TEXT_COLUMNS のすべての table に、name の文の行を入れる。(記事, 調査) の id を返す。"""
    item = add_item(conn, f"{POST}{tweet_id}", source="x:home", external_id=tweet_id)
    conn.execute("UPDATE items SET title = ? WHERE id = ?", (name, item))
    conn.execute(
        "INSERT INTO documents (item_id, extracted_text, extraction_status, expires_at) "
        "VALUES (?, ?, 'ok', ?)",
        (item, name, AT),
    )
    analysis = conn.execute(
        "INSERT INTO analyses (item_id, summary, category, topic, relevance_score, novelty, "
        "recommendation_reason, implication, degraded, engine, model, prompt_version, input_hash) "
        "VALUES (?, ?, 'c', 't', 1, 'new', 'r', 'i', 0, 'codex-cli', 'm', 'v', ?)",
        (item, name, name),
    ).lastrowid
    call = conn.execute(
        "INSERT INTO analysis_review_calls (model, ok, item_count) VALUES ('m', 1, 1)"
    ).lastrowid
    conn.execute(
        "INSERT INTO analysis_reviews (analysis_id, item_id, call_id, verdict, note) "
        "VALUES (?, ?, ?, 'ok', ?)",
        (analysis, item, call, name),
    )
    topic = conn.execute("INSERT INTO focus_topics (name) VALUES (?)", (name,)).lastrowid
    conn.execute(
        "INSERT INTO focus_matches (digest_date, item_id, topic_id, reason, prompt_version) "
        "VALUES ('2026-12-20', ?, ?, ?, 'v')",
        (item, topic, name),
    )
    conn.execute(
        "INSERT INTO item_notes (item_id, chat_id, message_id, note, created_at) "
        "VALUES (?, 1, ?, ?, ?)",
        (item, item, f"{name} の感想\n2 行目\x1b[31m", AT),
    )
    conn.execute(
        "INSERT INTO item_translations (item_id, reply_to_message_id, translation_ja) "
        "VALUES (?, 1, ?)",
        (item, name),
    )
    conn.execute(
        "INSERT INTO dig_queue (item_id, status, source, angle) VALUES (?, 'done', 'request', ?)",
        (item, f"{name} の観点"),
    )
    dig = conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, angle) VALUES (?, ?, 'c', ?)",
        (item, name, f"{name} の観点"),
    ).lastrowid
    conn.execute(
        "INSERT INTO dig_questions (dig_result_id, question, question_message_id, request) "
        "VALUES (?, ?, ?, NULL), (?, '決まった依頼文', NULL, 'more')",
        (dig, f"{name} の質問", item, dig),
    )
    add_signal(conn, "bookmark", tweet_id, item)
    investigation = add_investigation(conn, [item])
    conn.execute(
        "INSERT INTO investigation_x_reads (investigation_id, searched_at, query, status, "
        "api_reads, estimated_cost_usd) VALUES (?, ?, ?, 'ok', 0, 0)",
        (investigation, AT, name),
    )
    return item, investigation


def test_the_report_counts_only_the_rows_of_the_target(conn) -> None:
    item, investigation = seed_texts(conn, "対象", "1234")
    seed_texts(conn, CONTROL, "12345")
    targets = find_targets(conn, ["1234"])
    assert (targets.items, targets.investigations) == ([item], [investigation])
    counts = text_rows(conn, targets, mixed_rows(conn, targets).changes)
    assert counts == {
        **dict.fromkeys(MIXED_COLUMNS, 0),
        **dict.fromkeys(TEXT_COLUMNS, 1),
        "dig_questions": 2,
        "focus_matches": 1,
    }

    report = render_withdraw(conn, ["1234"])
    assert CONTROL not in report
    assert f"  調査(news_investigations.id): {investigation}\n" in report
    assert "  dig_questions: 2\n" in report
    # 自分で書いた文は、消す前にコピーできるように全文を出す。ボタンの依頼文は本人の文ではない
    start = report.index("自分で書いた文")
    own = report[start : report.index("vault から人が消すもの", start)]
    assert own.splitlines()[1:-1] == [
        f"  記事 {item} の深掘りの観点",
        "    対象 の観点",
        f"  記事 {item} の感想 {AT}",
        "    対象 の感想",
        "    2 行目\\u001b[31m",
        own.splitlines()[6],
        "    対象 の質問",
    ]
    assert own.splitlines()[6].startswith(f"  記事 {item} の深掘りへの質問・感想 20")


def test_the_notes_to_delete_are_named_while_the_db_has_the_names(conn) -> None:
    item, investigation = seed_texts(conn, "対象", "1234")
    seed_texts(conn, CONTROL, "12345")
    conn.execute("UPDATE dig_results SET source_note_name = note_name || ' 原文'")
    conn.execute("UPDATE news_investigations SET note_name = '調査 ' || id")
    report = render_withdraw(conn, ["1234"])
    assert candidate(report, "Items の") == f"YYYYMMDD-{item}-"
    assert candidate(report, "DeepDive の") == f"対象, 対象 原文, 調査 {investigation}"


@pytest.mark.parametrize(
    "column", [(t, c) for t, (_, names) in TEXT_COLUMNS.items() for c in names]
)
def test_a_row_counts_while_any_of_its_text_columns_is_filled(conn, column) -> None:
    seed_texts(conn, "対象", "1234")
    targets = find_targets(conn, ["1234"])
    conn.execute("PRAGMA ignore_check_constraints = ON")
    table, name = column
    required = {
        row["name"]
        for row in conn.execute("SELECT * FROM pragma_table_info(?)", (table,))
        if row["notnull"]
    }
    for other in TEXT_COLUMNS[table][1]:
        empty = "''" if other in required else "NULL"
        conn.execute(f"UPDATE {table} SET {other} = {empty}")
    assert text_rows(conn, targets, [])[table] == 0
    conn.execute(f"UPDATE {table} SET {name} = '\"文\"'")
    assert text_rows(conn, targets, [])[table] > 0


def test_notes_without_a_link_to_an_article_are_candidates(conn) -> None:
    add_investigation(conn, [])  # 配信の行も入る
    conn.execute(
        "INSERT INTO digest_notes (id, digest_id, chat_id, message_id, note) "
        "VALUES (7, 1, 1, 1, '感想'), (8, 1, 1, 2, '')"
    )
    question = conn.execute(
        "INSERT INTO weekly_questions (week_date, position, kind, question, prompt_version) "
        "VALUES ('2026-12-20', 1, 'other', 'q', 'v')"
    ).lastrowid
    conn.execute(
        "INSERT INTO weekly_question_notes (id, question_id, chat_id, message_id, note) "
        "VALUES (9, ?, 1, 1, '補足')",
        (question,),
    )
    report = render_withdraw(conn, ["1234"])
    assert candidate(report, "配信への感想") == "7"
    assert candidate(report, "週の問いへの補足") == "9"


def test_what_is_not_in_the_db_is_reported(conn) -> None:
    add_signal(conn, "like", "1234")
    targets = find_targets(conn, ["1234", "99", "https://t.co/abc"])
    assert targets.missing == ["99", "https://t.co/abc"]
    assert "DB に行が無い: 99, https://t.co/abc\n" in render_withdraw(
        conn, ["1234", "99", "https://t.co/abc"]
    )


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ((["not a url"],), UrlError),
        (([], [5]), ValueError),
        (([], [], [5]), ValueError),
        (([], [], [], ["2026-12-20"]), ValueError),
    ],
)
def test_wrong_arguments_are_refused(conn, args, error) -> None:
    with pytest.raises(error):
        render_withdraw(conn, *args)
    assert not conn.in_transaction


# --- command ---


def run(tmp_path: Path, *args: str):
    conf = tmp_path / "conf"
    conf.mkdir(exist_ok=True)
    # db_path を書かないと、既定の本番の DB を読む
    (conf / "config.toml").write_text(f'[storage]\ndb_path = "{tmp_path / "intel.db"}"\n')
    return CliRunner().invoke(app, ["withdraw", *args, "--config-dir", str(conf)])


def test_command_only_reads_the_db(conn, tmp_path) -> None:
    item, investigation = seed_texts(conn, "対象", "1234")
    conn.execute(
        "INSERT INTO weekly_questions (week_date, position, kind, question, evidence_json, "
        "prompt_version) VALUES ('2026-12-20', 1, 'other', '選んだ週の問い', '[]', 'v')"
    )
    conn.close()
    before = (tmp_path / "intel.db").read_bytes()
    assert "選んだ週の問い" in run(tmp_path, "--week", "2026-12-20").output
    result = run(tmp_path, "1234", "--item", str(item), "--investigation", str(investigation))
    assert result.exit_code == 0, result.output
    assert "取り下げの対象(DB には書いていない)" in result.output
    assert (tmp_path / "intel.db").read_bytes() == before


def test_command_never_migrates_the_db(tmp_path) -> None:
    db_path = tmp_path / "intel.db"
    old = sqlite3.connect(db_path)
    old.execute("PRAGMA user_version = 1")
    old.close()
    before = db_path.read_bytes()
    result = run(tmp_path, "1234")
    assert (result.exit_code, db_path.read_bytes()) == (1, before)
    assert "DB が読めない" in result.output


@pytest.mark.parametrize(
    "args",
    [(), ("not a url",), ("--item", "5"), ("--investigation", "5"), ("--week", "2026-12-20")],
)
def test_command_explains_wrong_arguments(conn, tmp_path, args) -> None:
    result = run(tmp_path, *args)
    assert result.exit_code == 2
    assert "Traceback" not in result.output
    assert "渡す" in result.output or "対象を決められない" in result.output
