"""外のアプリの操作の受け付け(`intel reader apply`。GH#824・設計 07 §11)。"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app import item_feedback
from app import reader_apply as module
from app.cli import app
from app.config import DigConfig, TelegramConfig
from app.db import connect
from app.delivery.poller import poll_once
from app.delivery.surveys import pending_dig_items
from app.dig_take import is_read
from app.item_feedback import record_reaction
from app.item_keep import is_kept
from app.models import NewsEntry
from app.news_choice import event_key
from app.reader_apply import parse_operations, reader_apply
from app.reader_list import reader_list
from tests import test_reader_list as listed
from tests.test_delivery import add_digest, add_item
from tests.test_poller import CHAT_ID, OWNER_ID, FakeApi, make_callback_update

db_path, conn, config = listed.db_path, listed.conn, listed.config
NOW = listed.NOW


@pytest.fixture
def items(conn) -> list[int]:
    """1 = 配信した記事、2 = 🔖 の節に載せただけの記事、3 = 取り込んだだけの記事。"""
    ids = [add_item(conn, f"https://a.example/{n}") for n in range(3)]
    add_digest(conn, [ids[0]], bookmark_item_ids=[ids[1]])
    assert ids == [1, 2, 3]
    return ids


def op(operation_id: str, kind: str, target: object = "article:1", **extra) -> dict:
    return {"id": operation_id, "kind": kind, "target": target} | extra


def body(*operations: object, version: object = 1) -> str:
    return json.dumps({"version": version, "operations": operations})


def send(conn, config, *operations: dict) -> list[tuple[str, str | None]]:
    result = reader_apply(conn, config, parse_operations(body(*operations)), now=NOW)
    assert [row["id"] for row in result["results"]] == [row["id"] for row in operations]
    return [(row["status"], row["reason"]) for row in result["results"]]


def reactions(conn) -> list[tuple]:
    rows = conn.execute("SELECT item_id, value, signal_date FROM signals WHERE kind = 'reaction'")
    return [tuple(row) for row in rows]


def react(conn, value: str) -> None:
    conn.execute(
        "INSERT INTO signals (kind, item_id, value, signal_date) "
        "VALUES ('reaction', 1, ?, '2026-12-20')",
        (value,),
    )


OK = ("accepted", None)


def test_format_is_fixed(conn, config, items) -> None:
    # 外のアプリとの約束。項目を消す・意味を変えるときは VERSION を上げ、設計 07 も直す
    text = body(op("a", "useful"), op("b_-9", "keep", "article:3"))
    assert reader_apply(conn, config, parse_operations(text), now=NOW) == {
        "version": 1,
        "results": [
            {"id": "a", "status": "accepted", "reason": None},
            {"id": "b_-9", "status": "refused", "reason": "gone"},
        ],
    }


def test_each_kind_is_recorded(conn, config, items) -> None:
    assert send(conn, config, op("1", "useful"), op("2", "keep"), op("3", "read")) == [OK] * 3
    day = conn.execute("SELECT digest_date FROM digests").fetchone()[0]
    assert reactions(conn) == [(1, "useful", day)]
    assert is_kept(conn, 1) and is_read(conn, 1)
    read_day = conn.execute("SELECT signal_date FROM signals WHERE kind = 'followup_dig'")
    assert read_day.fetchone()[0] == "2026-12-26"

    assert send(conn, config, op("4", "unkeep"), op("5", "unread")) == [OK] * 2
    assert not is_kept(conn, 1) and not is_read(conn, 1)


def test_read_is_dated_by_the_day_in_japan(conn, config, items) -> None:
    operations = parse_operations(body(op("1", "read")))
    reader_apply(conn, config, operations, now=NOW.replace(hour=15))  # 日本では翌日の 0 時
    row = conn.execute("SELECT signal_date FROM signals WHERE kind = 'followup_dig'").fetchone()
    assert row[0] == "2026-12-27"


def test_the_same_id_works_once(conn, config, items) -> None:
    keep, unkeep = op("1", "keep"), op("2", "unkeep")
    assert send(conn, config, keep, keep, unkeep, keep) == [OK] * 4
    assert not is_kept(conn, 1)  # 後から届いた 1 回目の「する」で戻さない
    assert send(conn, config, keep, op("3", "useful"), op("3", "useful")) == [OK] * 3
    assert not is_kept(conn, 1)
    assert len(reactions(conn)) == 1


def test_a_refusal_is_returned_again(conn, config, items) -> None:
    refused = [("refused", "gone")]
    assert send(conn, config, op("1", "keep", "article:3")) == refused
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (3)")  # 後で一覧に出ても、前の結果を返す
    assert send(conn, config, op("1", "keep", "article:3")) == refused
    assert send(conn, config, op("2", "read", "article:3")) == [OK]


@pytest.mark.parametrize(
    "later",
    [op("1", "keep", "article:01"), op("1", "unknown"), op("1", "keep", more=1), op("1", "unkeep")],
)
def test_a_used_id_returns_the_first_result_whatever_follows(conn, config, items, later) -> None:
    first = op("1", "keep", "article:3")
    assert send(conn, config, first, later) == [("refused", "gone")] * 2
    assert send(conn, config, later) == [("refused", "gone")]


def test_a_malformed_operation_does_not_use_up_its_id(conn, config, items) -> None:
    broken = op("1", "keep", "article:01")
    assert send(conn, config, broken, op("1", "keep")) == [("refused", "invalid"), OK]
    assert send(conn, config, broken) == [OK]


def test_one_refusal_does_not_stop_the_others(conn, config, items) -> None:
    conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', 2)")
    assert send(
        conn,
        config,
        op("1", "keep", "article:2"),
        op("2", "submit_url", "https://a.example/new"),
        op("3", "keep", "https://a.example/0"),
        op("4", "keep"),
    ) == [("refused", "withdrawn"), ("refused", "unknown_kind"), ("refused", "invalid"), OK]
    assert [row[0] for row in conn.execute("SELECT item_id FROM item_keeps")] == [1]


@pytest.mark.parametrize(
    "operation",
    [
        op("1", "keep", 1),
        op("1", "keep", None),
        op("1", "keep", "article:01"),
        op("1", "keep", "article:1\n"),
        op("1", "keep", "article:-1"),
        op("1", "keep", "digest:1"),
        op("1", "keep", "article:" + "9" * 19),
        op("1", "keep", 10**19),
        op("1", "keep", note="文"),
        op("1", "keep", "article:1:1"),
        op("1", "skip", event="0123456789abcdef"),
        op("1", "skip", "news:1", event="0123456789abcdef"),
        op("1", "skip", "news:1:0", event="0123456789abcdef"),
        op("1", "skip", "news:1:1"),
        op("1", "skip", "news:1:1", event=None),
        op("1", "keep", "news:1:1", event="0123456789abcdef"),
        {"id": "1", "kind": "keep"},
    ],
)
def test_malformed_operation_is_refused_without_a_record(conn, config, items, operation) -> None:
    assert send(conn, config, operation) == [("refused", "invalid")]
    assert send(conn, config, op("1", "keep")) == [OK]  # 残していないので、直せば同じ id で通る


@pytest.mark.parametrize("kind", ["", "KEEP", None, ["keep"]])
def test_unknown_kind_is_refused_without_a_record(conn, config, items, kind) -> None:
    assert send(conn, config, op("1", kind)) == [("refused", "unknown_kind")]
    assert conn.execute("SELECT count(*) FROM reader_operations").fetchone()[0] == 0


def test_record_has_no_target_and_no_text(conn, config, items) -> None:
    send(conn, config, op("1", "keep"), op("2", "useful", "article:2"))
    rows = conn.execute("SELECT operation_id, kind, refused_reason FROM reader_operations")
    assert [tuple(row) for row in rows] == [
        ("1", "keep", None),
        ("2", "useful", "not_delivered"),
    ]


def test_useful_needs_a_delivered_article(conn, config, items) -> None:
    # 🔖 の節に載せただけの記事は、一覧には出るが、KPI の分母に無い
    assert send(conn, config, op("1", "useful", "article:2")) == [("refused", "not_delivered")]
    assert reactions(conn) == []


@pytest.mark.parametrize("value", ["useful", "dig"])
def test_useful_is_refused_after_the_article_left_the_digest(conn, config, items, value) -> None:
    # 配信の作り直しで外れても、保存版なので一覧に残る
    react(conn, value)
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (1)")
    conn.execute("UPDATE digests SET item_ids = '[]'")
    assert send(conn, config, op("1", "useful")) == [("refused", "not_delivered")]
    assert [row[1] for row in reactions(conn)] == [value]


@pytest.mark.parametrize(
    ("before", "written"), [("useful", False), ("dig", False), ("known", True), ("noise", True)]
)
def test_useful_does_not_replace_a_stronger_mark(conn, config, items, before, written) -> None:
    react(conn, "noise")
    react(conn, before)
    backlog = len(pending_dig_items(conn))
    assert send(conn, config, op("1", "useful")) == [OK]
    assert [value for _, value, _ in reactions(conn)][2:] == ["useful"] * written
    assert len(pending_dig_items(conn)) == backlog == (before == "dig")


def test_article_listed_only_as_kept_can_be_kept_again(conn, config, items) -> None:
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (3)")
    operations = [op("1", "unkeep", "article:3"), op("2", "keep", "article:3")]
    assert send(conn, config, *operations) == [OK, OK]
    assert is_kept(conn, 3)


def test_the_rest_is_judged_again_by_the_new_list(conn, config, items, monkeypatch) -> None:
    conn.execute("INSERT INTO item_keeps (item_id) VALUES (3)")
    operations = [op("1", "unkeep", "article:3"), op("2", "keep", "article:3")]

    def locked(*args) -> None:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setitem(module._ACTIONS["article"], "keep", locked)
        with pytest.raises(sqlite3.OperationalError):
            send(conn, config, *operations)
    assert send(conn, config, *operations) == [OK, ("refused", "gone")]


def test_a_stop_in_the_middle_can_be_resumed(conn, config, items, monkeypatch) -> None:
    articles = module._ACTIONS["article"]
    real = articles["read"]

    def written_then_locked(*args) -> None:
        real(*args)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setitem(articles, "read", written_then_locked)
    operations = [op("1", "keep"), op("2", "read"), op("3", "useful")]
    with pytest.raises(sqlite3.OperationalError):
        send(conn, config, *operations)
    assert not conn.in_transaction
    assert is_kept(conn, 1) and not is_read(conn, 1) and reactions(conn) == []

    monkeypatch.setitem(articles, "read", real)
    conn.execute("DELETE FROM item_keeps")  # もう一度実行すれば、また入る
    assert send(conn, config, *operations) == [OK] * 3
    assert not is_kept(conn, 1) and is_read(conn, 1) and len(reactions(conn)) == 1


# --- 見送ると、ニュースの振り分け(GH#825)---


def article(conn, config, number: int = 1) -> dict:
    return entry(conn, config, f"article:{number}")


def entry(conn, config, key: str) -> dict:
    [found] = [e for e in reader_list(conn, config, now=NOW)["entries"] if e["id"] == key]
    return found


@pytest.fixture
def news(conn, items) -> None:
    write_news(conn, ("一つ目", [1]), ("二つ目", [1, 2]))


def write_news(conn, *events: tuple[str, list[int]]) -> None:
    rows = [{"label": label, "summary": "要約", "item_ids": ids} for label, ids in events]
    conn.execute("UPDATE digests SET trend_json = ?", (json.dumps({"events": rows}),))


def sort_news(conn, config, operation_id: str, kind: str, position: int = 1) -> dict:
    target = f"news:1:{position}"
    return op(operation_id, kind, target, event=entry(conn, config, target)["event"])


def test_the_later_of_useful_and_skip_is_the_state(conn, config, items) -> None:
    assert send(conn, config, op("1", "skip")) == [OK]
    assert article(conn, config)["skipped"] and reactions(conn) == []

    assert send(conn, config, op("2", "useful")) == [OK]
    assert not article(conn, config)["skipped"]

    assert send(conn, config, op("3", "skip"), op("4", "skip")) == [OK] * 2
    found = article(conn, config)
    assert (found["skipped"], found["reaction"]) == (True, "useful")  # 付けた反応は残る

    assert send(conn, config, op("5", "useful")) == [OK]  # 👍 は重ねないが、見送りは消える
    assert not article(conn, config)["skipped"] and len(reactions(conn)) == 1


@pytest.mark.parametrize("value", ["useful", "dig", "known", "noise"])
def test_a_later_reaction_in_telegram_replaces_skip(conn, config, items, value) -> None:
    send(conn, config, op("1", "skip"))
    assert record_reaction(conn, 1, value, "callback").outcome == "recorded"
    assert not article(conn, config)["skipped"]
    send(conn, config, op("2", "skip"))
    record_reaction(conn, 1, value, "callback")  # 前の反応の再配達では、見送りを消さない
    assert article(conn, config)["skipped"]


def test_reaction_in_telegram_and_the_end_of_skip_are_one_change(
    conn, config, items, monkeypatch
) -> None:
    send(conn, config, op("1", "skip"))

    def stopped(*_args) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(item_feedback, "_unskip", stopped)
    owned = replace(config, telegram=TelegramConfig(owner_user_id=OWNER_ID, owner_chat_id=CHAT_ID))
    api = FakeApi([[make_callback_update(1, "up")]])
    poll_once(conn, owned, api, logging.getLogger("test"))
    assert api.answered == [("cb1", "⚠️ 記録失敗、もう一度")]
    assert reactions(conn) == [] and article(conn, config)["skipped"]


def test_redelivered_reaction_is_answered_while_the_db_is_locked(conn, config, items) -> None:
    owned = replace(config, telegram=TelegramConfig(owner_user_id=OWNER_ID, owner_chat_id=CHAT_ID))
    press = make_callback_update(1, "up")
    record_reaction(conn, 1, "useful", press["callback_query"]["id"])
    send(conn, config, op("1", "skip"))
    conn.execute("PRAGMA busy_timeout=0")
    file = conn.execute("SELECT file FROM pragma_database_list WHERE name = 'main'").fetchone()[0]
    api = FakeApi([[press]])
    with contextlib.closing(connect(Path(file))) as other:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):  # offset の保存
            poll_once(conn, owned, api, logging.getLogger("test"))
    assert api.answered == [("cb1", "👍 記録しました")] and len(api.edited) == 1
    assert len(reactions(conn)) == 1 and article(conn, config)["skipped"]


def test_undelivered_article_can_be_skipped(conn, config, items) -> None:
    assert send(conn, config, op("1", "skip", "article:2")) == [OK]
    assert article(conn, config, 2)["skipped"]


def test_news_choice_is_one_per_event(conn, config, news) -> None:
    first = sort_news(conn, config, "1", "useful")
    second = sort_news(conn, config, "2", "skip", 2)
    assert send(conn, config, first, second) == [OK] * 2
    choices = [entry(conn, config, f"news:1:{n}")["choice"] for n in (1, 2)]
    assert choices == ["useful", "skip"]

    conn.execute("UPDATE news_choices SET chosen_at = '2026-01-01T00:00:00Z'")
    assert send(conn, config, sort_news(conn, config, "3", "skip")) == [OK]
    assert entry(conn, config, "news:1:1")["choice"] == "skip"
    changed = "SELECT count(*) FROM news_choices WHERE chosen_at > '2026-01-01T00:00:00Z'"
    assert conn.execute(changed).fetchone()[0] == 1  # 選び直した出来事だけ
    assert conn.execute("SELECT count(*) FROM news_choices").fetchone()[0] == 2
    # 材料の記事が 1 件だけの出来事でも、記事には何も付かない
    assert reactions(conn) == [] and not article(conn, config)["skipped"]


def test_news_operation_does_not_move_to_another_event(conn, config, news) -> None:
    late = sort_news(conn, config, "1", "useful")
    write_news(conn, ("作り直した一つ目", [1]), ("一つ目", [1]))
    assert send(conn, config, late) == [("refused", "changed")]
    # 今の値を付ければ通る。番号が変わっても、同じ中身の出来事の値は同じ
    moved = sort_news(conn, config, "2", "useful", 2)
    assert moved["event"] == late["event"]
    assert send(conn, config, moved) == [OK]
    assert entry(conn, config, "news:1:1")["choice"] is None


def test_news_remade_after_the_list_was_read(conn, config, news, monkeypatch) -> None:
    operation = sort_news(conn, config, "1", "skip", 2)
    real = module.not_listed

    def remade(*args, **kwargs):
        listed_before = real(*args, **kwargs)
        write_news(conn, ("一つ目", [1]))
        return listed_before

    monkeypatch.setattr(module, "not_listed", remade)
    assert send(conn, config, operation) == [("refused", "changed")]


@pytest.mark.parametrize(
    "change",
    [("別の題", "要約", [1], [1]), ("題", "別", [1], [1]), ("題", "要約", [1], [1, 2])],
)
def test_event_key_follows_the_contents(change) -> None:
    before = NewsEntry("題", "要約", [1], [1])
    assert event_key(before) == event_key(NewsEntry("題", "要約", [1], [1]))
    assert event_key(before) != event_key(NewsEntry(*change))


def test_choices_are_read_only_by_the_reader() -> None:
    """見送りとニュースの振り分けは、集計にも記事選びにも使わない(ADR 0008 の決定 7)。"""
    root = Path(module.__file__).parent.parent
    files = [*root.glob("app/**/*.py"), *root.glob("scripts/**/*")]
    users = {
        path.relative_to(root).as_posix()
        for path in files
        if path.is_file()
        and path.suffix in (".py", ".sql", ".sh")
        and any(name in path.read_text() for name in ("item_skips", "news_choices"))
    }
    assert users == {"app/item_feedback.py", "app/news_choice.py", "app/reader_list.py"}


# --- 出来事の調査(GH#827)---


def deliver(conn) -> None:
    """今の出来事で、ヘッダを送る(前のヘッダには置換の印を付ける)。"""
    conn.execute("UPDATE digest_messages SET superseded_at = '2026-12-20T00:00:00Z'")
    conn.execute(
        "INSERT INTO digest_messages (digest_id, message_id, news_json)"
        " SELECT id, 700 + (SELECT count(*) FROM digest_messages), trend_json FROM digests"
    )


def investigations(conn) -> list[tuple]:
    rows = conn.execute(
        "SELECT generation_key, event_index, label, status, telegram FROM news_investigations"
    )
    return [tuple(row) for row in rows]


def test_investigation_is_requested_for_the_delivered_event(conn, config, news) -> None:
    deliver(conn)
    header = conn.execute("SELECT max(id) FROM digest_messages").fetchone()[0]
    asked = [sort_news(conn, config, str(n), "investigate", 2) for n in (1, 2)]
    assert send(conn, config, *asked) == [OK] * 2
    assert investigations(conn) == [(f"header:{header}", 2, "二つ目", "requested", 0)]
    assert entry(conn, config, "news:1:2")["investigation"]["state"] == "accepted"
    assert entry(conn, config, "news:1:1")["investigation"] is None

    conn.execute("UPDATE news_investigations SET status = 'failed'")
    assert entry(conn, config, "news:1:2")["investigation"]["state"] == "failed"
    assert send(conn, config, sort_news(conn, config, "3", "investigate", 2)) == [OK]
    assert [row[3] for row in investigations(conn)] == ["requested"]


def test_investigation_of_a_remade_digest_is_refused(conn, config, news) -> None:
    deliver(conn)
    late = sort_news(conn, config, "1", "investigate")
    write_news(conn, ("作り直した一つ目", [1]))
    assert send(conn, config, late) == [("refused", "changed")]
    # 作り直した配信を、まだ届けていない
    assert send(conn, config, sort_news(conn, config, "2", "investigate")) == [
        ("refused", "not_delivered")
    ]
    deliver(conn)
    assert send(conn, config, sort_news(conn, config, "3", "investigate")) == [OK]
    assert [row[2] for row in investigations(conn)] == ["作り直した一つ目"]


def test_the_same_event_can_be_asked_after_the_digest_was_remade(conn, config, news) -> None:
    """中身が同じなら同じ出来事として受け付け、今のヘッダの世代に積む。"""
    deliver(conn)
    late = sort_news(conn, config, "1", "investigate")
    deliver(conn)
    header = conn.execute("SELECT max(id) FROM digest_messages").fetchone()[0]
    assert send(conn, config, late) == [OK]
    assert [row[0] for row in investigations(conn)] == [f"header:{header}"]
    assert entry(conn, config, "news:1:1")["investigation"]["state"] == "accepted"


def test_investigation_is_refused_with_the_reason(conn, config, news) -> None:
    ask = sort_news(conn, config, "1", "investigate")
    assert send(conn, config, ask) == [("refused", "not_delivered")]
    deliver(conn)
    off = replace(config, dig=DigConfig(daily_cap=0))
    assert send(conn, off, ask | {"id": "2"}) == [("refused", "disabled")]
    write_news(conn, ("材料の無い出来事", []))
    deliver(conn)
    empty = sort_news(conn, config, "3", "investigate")
    assert send(conn, config, empty) == [("refused", "unavailable")]
    assert investigations(conn) == []


def test_investigation_of_an_event_withdrawn_after_the_list_was_read(
    conn, config, news, monkeypatch
) -> None:
    deliver(conn)
    ask = sort_news(conn, config, "1", "investigate")
    real = module.not_listed

    def withdrawn(*args, **kwargs):
        listed_before = real(*args, **kwargs)
        conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', 1)")
        return listed_before

    monkeypatch.setattr(module, "not_listed", withdrawn)
    assert send(conn, config, ask) == [("refused", "withdrawn")]
    assert investigations(conn) == []


# --- 和訳(GH#826)---


@pytest.fixture
def foreign(conn, items) -> int:
    """本文のある英語の記事。"""
    conn.execute(
        "INSERT INTO documents (item_id, extracted_text, extraction_status, expires_at)"
        " VALUES (1, ?, 'ok', '2099-01-01T00:00:00Z')",
        ("The company said that sales rose in the quarter. " * 10,),
    )
    return 1


def translations(conn) -> list[tuple]:
    rows = conn.execute("SELECT item_id, reply_to_message_id, requested_at FROM item_translations")
    return [tuple(row) for row in rows]


def test_translation_is_requested_without_a_telegram_message(conn, config, foreign) -> None:
    assert send(conn, config, op("1", "translate"), op("2", "translate")) == [OK] * 2
    requested = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert translations(conn) == [(1, None, requested)]  # 待っている依頼があれば、足さない
    state = {"state": "accepted", "requested_at": requested}
    assert article(conn, config)["translation_request"] == state

    conn.execute("UPDATE item_translations SET status = 'failed'")
    assert article(conn, config)["translation_request"]["state"] == "failed"
    assert send(conn, config, op("3", "translate")) == [OK]  # 作れなかった依頼は、頼み直せる
    assert len(translations(conn)) == 2


def test_translation_is_refused_with_the_reason(conn, config, foreign) -> None:
    def capped(cap: int):
        return replace(config, dig=DigConfig(translation_daily_cap=cap))

    assert send(conn, config, op("1", "translate", "article:2")) == [("refused", "unavailable")]
    assert send(conn, capped(0), op("2", "translate")) == [("refused", "disabled")]
    assert send(conn, capped(1), op("3", "translate")) == [OK]
    conn.execute("UPDATE item_translations SET status = 'failed'")
    assert send(conn, capped(1), op("4", "translate")) == [("refused", "capped")]
    assert len(translations(conn)) == 1


@pytest.mark.parametrize("waiting", [False, True])
def test_translation_of_an_article_withdrawn_after_the_list_was_read(
    conn, config, foreign, monkeypatch, waiting
) -> None:
    if waiting:
        send(conn, config, op("0", "translate"))
    real = module.not_listed

    def withdrawn_later(*args, **kwargs):
        before = real(*args, **kwargs)
        conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', 1)")
        return before

    monkeypatch.setattr(module, "not_listed", withdrawn_later)
    assert send(conn, config, op("1", "translate")) == [("refused", "withdrawn")]


# --- command ---


def run(config, text: str, *args: str):
    return CliRunner().invoke(
        app, ["reader", "apply", *(args or ("-",)), "--config-dir", str(config.config_dir)], text
    )


def test_command_prints_results_in_ascii(conn, config, items, tmp_path) -> None:
    path = tmp_path / "operations.json"
    path.write_text(body(op("1", "keep"), op("2", "keep", "https://a.example/記事")))
    for result in (run(config, "", str(path)), run(config, path.read_text())):
        assert result.exit_code == 0 and result.stdout.isascii()
        assert [row["reason"] for row in json.loads(result.stdout)["results"]] == [None, "invalid"]
    assert run(config, body()).stdout == '{"version": 1, "results": []}\n'


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[]",
        "[" * 100_000,
        '{"operations": []}',
        '{"version": 1, "operations": {}}',
        '{"version": 1, "operations": [], "more": 1}',
        *(
            body(op("ok", "keep"), op("2", "keep", float(value)))
            for value in ("nan", "inf", "-inf")
        ),
        body(version=2),
        body(version=True),
        body(version="1"),
        *(
            body(op("ok", "keep"), bad)
            for bad in (
                "x",
                {"kind": "keep", "target": "article:1"},
                op("", "keep"),
                op("a b", "keep"),
                op("a\n", "keep"),
                op("あ", "keep"),
                op("a" * 65, "keep"),
                op(1, "keep"),
            )
        ),
    ],
)
def test_command_runs_nothing_on_a_broken_input(conn, config, items, text) -> None:
    result = run(config, text)
    assert (result.exit_code, result.stdout) == (2, "")
    assert "操作の一覧を読めない" in result.stderr
    assert not is_kept(conn, 1)


def test_command_refuses_only_the_operation_with_a_huge_number(conn, config, items) -> None:
    huge = body(op("ok", "keep"), op("2", "keep", 0)).replace(
        '"target": 0', f'"target": {"9" * 5000}'
    )
    result = run(config, huge)
    assert [row["reason"] for row in json.loads(result.stdout)["results"]] == [None, "invalid"]
    assert is_kept(conn, 1)


def test_command_tells_that_it_can_be_resumed(conn, config, items, monkeypatch) -> None:
    def locked(*args) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setitem(module._ACTIONS["article"], "read", locked)
    result = run(config, body(op("1", "keep"), op("2", "read")))
    assert (result.exit_code, result.stdout) == (1, "")
    assert "同じ入力でやり直せば" in result.stderr
    assert is_kept(conn, 1)


# --- 深掘り(GH#828)---


def outside_digs(conn) -> list[tuple]:
    return [tuple(row) for row in conn.execute("SELECT item_id, status FROM dig_outside_requests")]


def add_body(conn, item_id: int = 1) -> None:
    conn.execute(
        "INSERT INTO documents (item_id, extracted_text, language, extraction_status, expires_at)"
        " VALUES (?, ?, 'ja', 'ok', '2099-01-01T00:00:00Z')",
        (item_id, "本文。" * 100),
    )


def test_dig_is_requested_without_touching_the_telegram_queue(conn, config, items) -> None:
    add_body(conn)
    assert send(conn, config, op("1", "dig"), op("2", "dig")) == [OK] * 2
    assert outside_digs(conn) == [(1, "requested")]
    assert conn.execute("SELECT count(*) FROM dig_queue").fetchone()[0] == 0
    assert entry(conn, config, "article:1")["dig_request"]["state"] == "accepted"

    conn.execute("UPDATE dig_outside_requests SET status = 'failed', failure = 'x'")
    assert send(conn, config, op("1", "dig")) == [OK]  # 送り直しは、前の結果だけを返す
    assert outside_digs(conn) == [(1, "failed")]
    assert send(conn, config, op("3", "dig")) == [OK]
    assert outside_digs(conn) == [(1, "requested")]


@pytest.mark.parametrize("queue", ["done", "queued"])
def test_dig_of_an_article_already_dug_is_accepted_without_a_request(
    conn, config, items, queue
) -> None:
    add_body(conn)
    conn.execute(
        "INSERT INTO dig_queue (item_id, status, source) VALUES (1, ?, 'bookmark')", (queue,)
    )
    day = NOW.astimezone(module.JST).date().isoformat()
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, dig_date, telegram)"
        " VALUES (1, 'n', 'カード', ?, 0)",
        (day,),
    )
    assert send(conn, config, op("1", "dig")) == [OK]
    assert outside_digs(conn) == []
    assert conn.execute("SELECT telegram FROM dig_results").fetchone()[0] == 0


def test_dig_is_refused_with_the_reason(conn, config, items, monkeypatch) -> None:
    off = replace(config, dig=DigConfig(daily_cap=0))
    assert send(conn, off, op("1", "dig")) == [("refused", "disabled")]
    conn.execute("UPDATE items SET canonical_url = 'https://x.com/i/web/status/42' WHERE id = 1")
    assert send(conn, config, op("2", "dig")) == [("refused", "unavailable")]
    add_body(conn)
    real = module.not_listed

    def withdrawn(*args, **kwargs):
        listed_before = real(*args, **kwargs)
        conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', 1)")
        return listed_before

    monkeypatch.setattr(module, "not_listed", withdrawn)
    assert send(conn, config, op("3", "dig")) == [("refused", "withdrawn")]
    assert outside_digs(conn) == []
