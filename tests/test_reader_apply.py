"""外のアプリの操作の受け付け(`intel reader apply`。GH#824・設計 07 §11)。"""

from __future__ import annotations

import json
import sqlite3

import pytest
from typer.testing import CliRunner

from app import reader_apply as module
from app.cli import app
from app.delivery.surveys import pending_dig_items
from app.dig_take import is_read
from app.item_keep import is_kept
from app.reader_apply import parse_operations, reader_apply
from tests import test_reader_list as listed
from tests.test_delivery import add_digest, add_item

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
        patch.setitem(module._ACTIONS, "keep", locked)
        with pytest.raises(sqlite3.OperationalError):
            send(conn, config, *operations)
    assert send(conn, config, *operations) == [OK, ("refused", "gone")]


def test_a_stop_in_the_middle_can_be_resumed(conn, config, items, monkeypatch) -> None:
    real = module._ACTIONS["read"]

    def written_then_locked(*args) -> None:
        real(*args)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setitem(module._ACTIONS, "read", written_then_locked)
    operations = [op("1", "keep"), op("2", "read"), op("3", "useful")]
    with pytest.raises(sqlite3.OperationalError):
        send(conn, config, *operations)
    assert not conn.in_transaction
    assert is_kept(conn, 1) and not is_read(conn, 1) and reactions(conn) == []

    monkeypatch.setitem(module._ACTIONS, "read", real)
    conn.execute("DELETE FROM item_keeps")  # もう一度実行すれば、また入る
    assert send(conn, config, *operations) == [OK] * 3
    assert not is_kept(conn, 1) and is_read(conn, 1) and len(reactions(conn)) == 1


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

    monkeypatch.setitem(module._ACTIONS, "read", locked)
    result = run(config, body(op("1", "keep"), op("2", "read")))
    assert (result.exit_code, result.stdout) == (1, "")
    assert "同じ入力でやり直せば" in result.stderr
    assert is_kept(conn, 1)
