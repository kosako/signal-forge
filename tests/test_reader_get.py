"""外のアプリへ渡す全文(`intel reader get`。GH#765・設計 07 §10)。"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app import deepdive
from app.cli import app
from app.dig import DigCandidate
from app.dig_prompt import DigDraft
from app.investigate import InvestigationRequest, Material, render_note
from app.language import detect_language, looks_japanese
from app.note_body import EXPLAINER_TAIL
from app.purge import purge_expired
from app.reader_list import reader_get, reader_list
from tests import test_reader_list as listed
from tests.test_delivery import add_digest, add_item
from tests.test_investigate import DRAFT

db_path, conn, config = listed.db_path, listed.conn, listed.config
NOW, MADE, seed = listed.NOW, listed.MADE, listed.seed
EXPIRES = datetime(2027, 1, 19, tzinfo=UTC)


def get(conn, config, *ids: str, now: datetime | None = NOW) -> dict:
    return reader_get(conn, config, ids, now=now)


def get_one(conn, config, key: str, now: datetime | None = NOW) -> dict:
    [entry] = get(conn, config, key, now=now)["entries"]
    return entry


def ask(conn, message_id: int | None, status: str = "answered", **columns) -> None:
    row = {"dig_result_id": 1, "question": "質問", "question_message_id": message_id} | columns
    conn.execute(
        f"INSERT INTO dig_questions ({', '.join(row)}, status)"
        f" VALUES ({', '.join('?' * len(row))}, ?)",
        (*row.values(), status),
    )


def test_format_is_fixed(conn, config) -> None:
    # 外のアプリとの約束。項目を消す・意味を変えるときは VERSION を上げ、設計 07 も直す
    seed(conn)
    conn.execute("UPDATE dig_results SET translation_ja = '和訳の全文'")
    ask(conn, 9, created_at=MADE, kind="take", answer="返事", answered_at=MADE)
    ask(conn, None, "pending", created_at=MADE, request="summary", question="要約して")
    conn.execute(
        "INSERT INTO item_notes (item_id, note, created_at) VALUES (1, '感想', ?)", (MADE,)
    )
    conn.execute(
        "INSERT INTO digest_notes (digest_id, note, created_at) VALUES (1, '配信の感想', ?)",
        (MADE,),
    )

    result = get(
        conn,
        config,
        *("dig:1", "article:1", "article:2", "investigation:1", "digest:1", "news:1:1"),
        *("dig:1", "article:3"),
    )

    for entry in result["entries"]:
        for text in entry["texts"]:
            assert text.pop("rev") == hashlib.sha256(text["markdown"].encode()).hexdigest()[:16]
    empty = {"texts": [], "missing": [], "notes": [], "questions": []}
    assert result == {
        "version": 1,
        "generated_at": "2026-12-26T03:00:00Z",
        "entries": [
            empty
            | {
                "id": "dig:1",
                "texts": [
                    {
                        "kind": "explainer",
                        "chars": 5,
                        "expires_at": None,
                        "markdown": "解説の全文",
                    },
                    {
                        "kind": "bilingual",
                        "chars": 5,
                        "expires_at": "2027-01-19T00:00:00Z",
                        "markdown": "対訳の全文",
                    },
                ],
                "questions": [
                    {
                        "created_at": MADE,
                        "request": None,
                        "kind": "take",
                        "question": "質問",
                        "state": "answered",
                        "answer": "返事",
                        "answered_at": MADE,
                    },
                    {
                        "created_at": MADE,
                        "request": "summary",
                        "kind": None,
                        "question": "要約して",
                        "state": "waiting",
                        "answer": None,
                        "answered_at": None,
                    },
                ],
            },
            empty
            | {
                "id": "article:1",
                "texts": [
                    {
                        "kind": "translation",
                        "chars": 5,
                        "expires_at": "2027-01-19T00:00:00Z",
                        "markdown": "和訳の全文",
                    }
                ],
                "notes": [{"created_at": MADE, "text": "感想"}],
            },
            empty | {"id": "article:2", "missing": [{"kind": "translation", "reason": "absent"}]},
            empty
            | {
                "id": "investigation:1",
                "texts": [
                    {
                        "kind": "note",
                        "chars": 5,
                        "expires_at": None,
                        "markdown": "調査の全文",
                    }
                ],
            },
            empty | {"id": "digest:1", "notes": [{"created_at": MADE, "text": "配信の感想"}]},
            empty | {"id": "news:1:1"},
        ],
        # 取り込んだだけの記事は、一覧に無い
        "removed": [{"id": "article:3", "reason": "gone"}],
    }


def test_same_as_the_list(conn, config) -> None:
    # 一覧の rev と数が、取り直す合図になる
    seed(conn)
    conn.execute("UPDATE dig_results SET translation_ja = '和訳の全文'")
    for message_id, status in enumerate(["pending", "answered", "answered", "failed"], start=9):
        ask(conn, message_id, status)
        conn.execute(
            "INSERT INTO item_notes (item_id, note, message_id) VALUES (1, '質問', ?)",
            (message_id,),
        )
    conn.execute("INSERT INTO item_notes (item_id, note, message_id) VALUES (1, '感想', 99)")
    conn.execute("INSERT INTO digest_notes (digest_id, note) VALUES (1, '感想')")
    entries = reader_list(conn, config, now=NOW)["entries"]

    result = get(conn, config, *(entry["id"] for entry in entries))

    assert result["removed"] == [] and len(result["entries"]) == len(entries) == 7
    for entry, full in zip(entries, result["entries"], strict=True):
        assert full["id"] == entry["id"]
        bodies = [text.pop("markdown") for text in full["texts"]]
        assert full["texts"] == entry.get("texts", [])
        assert [len(body) for body in bodies] == [text["chars"] for text in full["texts"]]
        assert len(full["notes"]) == entry.get("notes", 0)
        states = [question["state"] for question in full["questions"]]
        for state, count in entry.get("questions", {}).items():
            assert states.count(state) == count


# --- ノートの枠(作る側の関数をそのまま通す) ---


def candidate(url: str, title: str) -> DigCandidate:
    return DigCandidate(
        item_id=1,
        angle=None,
        requested=True,
        queue_updated_at=None,
        queue_requested_at=None,
        title=title,
        author="書き手",
        published_at=None,
        canonical_url=url,
        body="Original.",
        language="en",
        title_ja="見出し",
        summary="要約",
        previous_note_name=f"20261201-1-{title}",
    )


def save_notes(
    conn,
    url: str,
    title: str,
    explainer: str,
    bilingual: str | None = None,
    language: str | None = "en",
) -> None:
    item_id = add_item(conn, url, title=title, title_ja="見出し", source_language=language)
    add_digest(conn, [item_id])
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, source_note_name, card_text,"
        " kept_note_markdown, source_note_markdown, created_at, published_at)"
        " VALUES (?, 'n', 's', 'カード', ?, ?, ?, ?)",
        (item_id, explainer, bilingual, MADE, MADE),
    )


NOTE = "## 概要\n\n本文 **強調**。\n\n---\n\n続き。\n\n## ソース\n\n- [[20261220-1-対訳-題]]"


@pytest.mark.parametrize(
    ("review", "callout"),
    [
        (None, ""),
        (
            deepdive.ReviewOutcome("clean", "m"),
            "\n\n> [!note] 別 AI のレビュー(m): 指摘なし",
        ),
    ],
)
@pytest.mark.parametrize("host", ["x.com", "mobile.x.com"])
def test_explainer_of_a_post_has_no_frame(conn, config, host, review, callout) -> None:
    url = f"https://{host}/u/status/1"
    draft = DigDraft(
        title_ja="見出し", writer_stance="w", for_you="y", for_world="w", note_markdown=NOTE
    )
    note = deepdive._explainer_note(
        candidate(url, "投稿の原題"), draft, None, review, excerpts=False
    )
    assert "投稿の原題" in note and "take 領域" in note  # 前回のノートの名前に、原題が入る
    save_notes(conn, url, "投稿の原題", note)

    [explainer] = get_one(conn, config, "dig:1")["texts"]

    assert explainer["markdown"] == NOTE + callout
    both = [get(conn, config, "dig:1", "article:1"), reader_list(conn, config, now=NOW)]
    assert "投稿の原題" not in json.dumps(both, ensure_ascii=False)


def test_bilingual_has_no_frame(conn, config, monkeypatch) -> None:
    body = "## 節\n\n> [!quote]- 原文(英語)\n> Original.\n\n訳文。"
    monkeypatch.setattr(deepdive, "_translate_body", lambda *_: deepdive.TranslatedBody(body, "訳"))
    url = "https://a.example/1"
    note, _ = deepdive._source_note_translated(config, None, candidate(url, "Raw"), "解説の名前")
    assert "解説の名前" in note
    save_notes(conn, url, "Raw", "解説", note)

    [explainer, bilingual] = get_one(conn, config, "dig:1")["texts"]

    assert (explainer["markdown"], bilingual["markdown"]) == ("解説", body)


@pytest.mark.parametrize("bracket", ["[", "&#91;"])
def test_saved_bilingual_has_no_frame(conn, config, bracket) -> None:
    # 保存済みの対訳からも除くので、案内の文はここに直接書く。長い対訳では `[` が全部崩れる
    lead = f"> {bracket}!info] 全訳(私的利用)。解説と検証は {bracket}{bracket}解説の名前]] へ。"
    url = "https://a.example/1"
    save_notes(conn, url, "Raw", "解説", f"---\nid: 1\n---\n\n{lead}\n\n## 節\n\n訳文。\n")
    [_, bilingual] = get_one(conn, config, "dig:1")["texts"]
    assert bilingual["markdown"] == "## 節\n\n訳文。"


@pytest.mark.parametrize(("language", "shown"), [("en", True), ("ja", False), (None, False)])
def test_original_of_a_japanese_article_is_not_shown(conn, config, language, shown) -> None:
    # コードが本文より多い日本語の記事には対訳を作り、日本語の原文が折りたたみに入る。分析の言語は
    # 決まらない(None)
    code = "kubectl apply -f deploy.yaml --namespace monitoring --server-side\n" * 20
    body = f"この記事では、監視の基盤を新しい構成へ移した手順をまとめます。\n\n{code}"
    assert detect_language(body) is None and not looks_japanese(body)
    save_notes(conn, "https://a.example/1", "Raw", "解説", body, language)
    conn.execute(
        "UPDATE dig_results SET source_note_name = '20261220-1-対訳-Raw', translation_ja = ?",
        (body,),
    )
    for moment in (NOW, EXPIRES):
        found = reasons(conn, config, moment)
        state = ("shown" if moment is NOW else "expired") if shown else "absent"
        assert found == {
            "article:1": {"translation": state},
            "dig:1": {"explainer": "shown", "bilingual": state},
        }
    # ボタンで頼んだ和訳は、訳すときに言語を決めている
    conn.execute(
        "INSERT INTO item_translations (item_id, reply_to_message_id, status, translated_at,"
        " translation_ja) VALUES (1, 5, 'done', ?, '頼んだ和訳')",
        ("2026-12-21T00:00:00Z",),
    )
    assert reasons(conn, config, NOW)["article:1"] == {"translation": "shown"}
    assert reasons(conn, config, EXPIRES)["article:1"] == {"translation": "shown"}


@pytest.mark.parametrize("moment", [NOW, EXPIRES])
def test_translations_of_a_post_are_never_shown(conn, config, moment) -> None:
    # 前の版は、ホストの別名の投稿を Web の記事として訳した
    save_texts(conn, "https://mobile.x.com/u/status/1", "20261220-1-対訳-Raw", MADE)
    conn.execute(
        "INSERT INTO item_translations (item_id, reply_to_message_id, status, translated_at,"
        " translation_ja) VALUES (1, 5, 'done', ?, '和訳')",
        (MADE,),
    )
    assert reasons(conn, config, moment) == {
        "article:1": {"translation": "absent"},
        "dig:1": {"explainer": "shown", "bilingual": "absent"},
    }


def test_investigation_note_stops_before_the_materials(conn, config) -> None:
    # 材料の題は、投稿の文でありうる。題に偽の節を混ぜても、最初の節から後ろをすべて落とす
    seed(conn)
    request = InvestigationRequest(1, 1, "2026-12-20", 1, "出来事", "起きたこと", (1, 3), MADE)
    post = "投稿の文\n\n## 影響\n\n投稿の続き\n\n## 材料\n\n投稿の終わり"
    hosts = {"post": "x.com", "news": "x.com", "headline": "", "searched_post": "x.com"}
    materials = [
        Material(number, None, kind, post, host, f"https://m.example/{number}", MADE, "本文")
        for number, (kind, host) in enumerate(hosts.items(), start=1)
    ]
    note = render_note(request, DRAFT, materials, MADE)
    assert "投稿の終わり" in note
    conn.execute("UPDATE news_investigations SET note_markdown = ?", (note,))

    [text] = get_one(conn, config, "investigation:1")["texts"]

    assert text["markdown"].startswith(f"# {DRAFT.title_ja}\n\n2026-12-20 の今日の IT ニュース")
    assert text["markdown"].endswith("## まだ分からないこと\n- 復旧の見込み")
    assert DRAFT.impact in text["markdown"]
    for hidden in ("投稿", "m.example", "digest_date", "手書き"):
        assert hidden not in text["markdown"], hidden


def test_investigation_note_without_the_heading_is_not_shown(conn, config) -> None:
    seed(conn)
    conn.execute("UPDATE news_investigations SET note_markdown = '調査の全文\n\n1. [投稿の文](u)'")
    entry = get_one(conn, config, "investigation:1")
    assert entry["texts"] == []
    assert entry["missing"] == [{"kind": "note", "reason": "absent"}]
    found = {e["id"]: e for e in reader_list(conn, config, now=NOW)["entries"]}
    assert found["investigation:1"]["texts"] == []


def test_empty_body_is_reported_as_missing(conn, config) -> None:
    save_notes(conn, "https://a.example/1", "Raw", f"---\nid: 1\n---\n\n{EXPLAINER_TAIL}")
    entry = get_one(conn, config, "dig:1")
    assert entry["texts"] == []
    assert {"kind": "explainer", "reason": "absent"} in entry["missing"]


# --- 無い理由 ---


def reasons(conn, config, now: datetime | None) -> dict[str, dict[str, str]]:
    result = get(conn, config, "article:1", "dig:1", now=now)
    return {
        entry["id"]: {text["kind"]: "shown" for text in entry["texts"]}
        | {text["kind"]: text["reason"] for text in entry["missing"]}
        for entry in result["entries"]
    }


def save_texts(conn, url: str, name: str, made: str) -> None:
    """対訳か原文のノートを持つ深掘り。和訳は、対訳を作ったときだけ残る。"""
    save_notes(conn, url, "Raw", "解説", "原文か対訳")
    conn.execute(
        "UPDATE dig_results SET source_note_name = ?, translation_ja = ?, created_at = ?",
        (name, "和訳" if "-1-対訳-Raw" in name else None, made),
    )


def test_expired_text_has_its_own_reason(conn, config) -> None:
    save_texts(conn, "https://a.example/1", "20261220-1-対訳-Raw", MADE)
    before = datetime(2027, 1, 18, 23, 59, 59, tzinfo=UTC)
    assert reasons(conn, config, before) == {
        "article:1": {"translation": "shown"},
        "dig:1": {"explainer": "shown", "bilingual": "shown"},
    }
    assert reasons(conn, config, EXPIRES) == {
        "article:1": {"translation": "expired"},
        "dig:1": {"explainer": "shown", "bilingual": "expired"},
    }
    # 頼み直してできた和訳があれば、古い期限切れは理由にならない
    conn.execute(
        "INSERT INTO item_translations (item_id, reply_to_message_id, status, translated_at,"
        " translation_ja) VALUES (1, 5, 'done', '2027-01-10T00:00:00Z', '新しい和訳')"
    )
    assert reasons(conn, config, EXPIRES)["article:1"] == {"translation": "shown"}
    later = datetime(2027, 2, 9, tzinfo=UTC)
    assert reasons(conn, config, later)["article:1"] == {"translation": "expired"}


@pytest.mark.parametrize(
    ("url", "name", "reason"),
    [
        ("https://a.example/1", "20200101-1-対訳-Raw", "expired"),
        ("https://a.example/1", "20200101-1-原文-1-対訳-", "absent"),  # 日本語の記事に対訳は無い
        ("https://x.com/i/web/status/1", "20200101-1-対訳-Raw", "absent"),  # もともと渡さない
    ],
)
def test_reason_does_not_change_when_purge_runs(conn, config, url, name, reason) -> None:
    save_texts(conn, url, name, "2020-01-01T00:00:00Z")
    before = reasons(conn, config, None)
    assert before == {
        "article:1": {"translation": reason},
        "dig:1": {"explainer": "shown", "bilingual": reason},
    }
    purge_expired(conn, config, logging.getLogger("test"))
    assert conn.execute("SELECT source_note_markdown FROM dig_results").fetchone()[0] is None
    assert reasons(conn, config, None) == before


def test_translation_alone_expires_before_and_after_purge(conn, config) -> None:
    # 深掘りの無い記事の、ボタンで頼んだ和訳
    add_item(conn, "https://a.example/1")
    conn.execute(
        "INSERT INTO item_translations (item_id, reply_to_message_id, status, translated_at,"
        " translation_ja, sent_at) VALUES (1, 5, 'done', '2020-01-01T00:00:00Z', '和訳',"
        " '2020-01-01T00:00:00Z')"
    )
    expired = [{"kind": "translation", "reason": "expired"}]
    assert get_one(conn, config, "article:1", None)["missing"] == expired
    purge_expired(conn, config, logging.getLogger("test"))
    assert conn.execute("SELECT translation_ja FROM item_translations").fetchone()[0] is None
    assert get_one(conn, config, "article:1", None)["missing"] == expired


def test_each_entry_gets_its_own_contents(conn, config) -> None:
    # 記事・配信・深掘りの番号をずらして置き、1 つずつにだけ中身を持たせる
    items = [
        add_item(conn, f"https://a.example/{n}", title_ja="見出し", source_language="en")
        for n in range(1, 4)
    ]
    add_digest(conn, items[:1])
    conn.execute("UPDATE digests SET digest_date = '2026-12-19'")
    add_digest(conn, items[1:])
    for item_id, name, made in [
        (3, "20200101-3-対訳-a", "2020-01-01T00:00:00Z"),
        (1, "20261220-1-対訳-b", MADE),
        (2, None, MADE),
    ]:
        conn.execute(
            "INSERT INTO dig_results (item_id, note_name, source_note_name, card_text, created_at,"
            " published_at) VALUES (?, 'n', ?, 'カード', ?, ?)",
            (item_id, name, made, made),
        )
    conn.execute("INSERT INTO item_notes (item_id, note) VALUES (2, '記事 2 の感想')")
    conn.execute("INSERT INTO digest_notes (digest_id, note) VALUES (2, '配信 2 の感想')")
    ask(conn, 9, dig_result_id=2, question="深掘り 2 の質問")

    keys = [f"{kind}:{n}" for kind in ("article", "digest", "dig") for n in range(1, 4)]
    found = {e["id"]: e for e in get(conn, config, *keys)["entries"]}

    assert {key: [n["text"] for n in e["notes"]] for key, e in found.items() if e["notes"]} == {
        "article:2": ["記事 2 の感想"],
        "digest:2": ["配信 2 の感想"],
    }
    asked = {key: [q["question"] for q in e["questions"]] for key, e in found.items()}
    assert {key: questions for key, questions in asked.items() if questions} == {
        "dig:2": ["深掘り 2 の質問"]
    }
    assert {
        (key, text["kind"])
        for key, e in found.items()
        for text in e["missing"]
        if text["reason"] == "expired"
    } == {("article:3", "translation"), ("dig:1", "bilingual")}


def test_withdrawn_and_unknown_ids(conn, config) -> None:
    seed(conn)
    conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', 1)")
    asked = ["dig:1", "article:2", "article:1", "investigation:1", "article:99", "unknown", ""]
    result = get(conn, config, *asked, now=EXPIRES)
    assert [entry["id"] for entry in result["entries"]] == ["article:2"]
    assert result["removed"] == [
        {"id": "dig:1", "reason": "withdrawn"},
        {"id": "article:1", "reason": "withdrawn"},
        {"id": "investigation:1", "reason": "withdrawn"},
        {"id": "article:99", "reason": "gone"},
        {"id": "unknown", "reason": "gone"},
        {"id": "", "reason": "gone"},
    ]


# --- 感想と質問 ---


def test_reply_to_a_dig_card_appears_once(conn, config) -> None:
    # poller は、深掘りカードへの返信を感想と質問の両方に記帳する。質問にならなかったものは感想だけ
    seed(conn)
    note = "INSERT INTO item_notes (item_id, note, message_id) VALUES (1, ?, ?)"
    conn.execute(note, ("質問になった", 9))
    conn.execute(note, ("上限を超えた", 10))
    conn.execute(note, ("古い記録", None))
    conn.execute(note, ("作れなかった", 11))
    conn.execute(note, ("待っている", 12))
    # 保存済みの返事からも除くので、案内の文はここに直接書く
    footer = "\n\n💬 続けるときはこの返事にリプライ、終えるときは「まとめて」と送ってください"
    ask(conn, 9, question="質問になった", answer="続きの返事" + footer, error="内部")
    ask(conn, 11, "failed", question="作れなかった", error="内部の誤り")
    ask(conn, 12, "pending", question="待っている")

    result = get(conn, config, "article:1", "dig:1")

    article, dig = result["entries"]
    assert [entry["text"] for entry in article["notes"]] == ["上限を超えた", "古い記録"]
    assert [(q["question"], q["state"], q["answer"]) for q in dig["questions"]] == [
        ("質問になった", "answered", "続きの返事"),
        ("作れなかった", "failed", None),
        ("待っている", "waiting", None),
    ]
    assert "内部" not in json.dumps(result, ensure_ascii=False)


# --- command ---


def run(config_dir: Path, *args: str):
    return CliRunner().invoke(app, ["reader", "get", "--config-dir", str(config_dir), *args])


def test_command(conn, config) -> None:
    seed(conn)
    result = run(config.config_dir, "dig:1", "dig:99")
    assert result.exit_code == 0 and result.stdout.isascii()
    data = json.loads(result.stdout)
    assert [entry["id"] for entry in data["entries"]] == ["dig:1"]
    assert data["removed"] == [{"id": "dig:99", "reason": "gone"}]
    assert run(config.config_dir, "dig:99").exit_code == 0

    nothing = run(config.config_dir)
    assert (nothing.exit_code, nothing.stdout) == (2, "")
    conn.execute("DROP TABLE withdrawals")
    old = run(config.config_dir, "dig:1")
    assert (old.exit_code, old.stdout) == (1, "")


def test_command_does_not_create_a_db(config, db_path) -> None:
    result = run(config.config_dir, "dig:1")
    assert (result.exit_code, result.stdout, db_path.exists()) == (1, "", False)
