"""取り下げた記事と調査を、受け付けず、書き出さず、送らない(GH#768・設計 07 §7)。"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import deepdive, dig_answer, item_translation
from app.config import Config, DigConfig, ObsidianConfig, TelegramConfig
from app.db import apply_migrations, connect
from app.deepdive import run_dig_stage
from app.delivery.poller import handle_update
from app.delivery.telegram import DeliveryError
from app.dig import DigInstruction, apply_instructions, has_unsent_cards, request_dig_now
from app.dig_answer import has_pending, has_unsent
from app.dig_publish import _publish_pending_notes, _send_pending_cards
from app.dig_take import has_unrecorded_take, record_takes
from app.export.obsidian import ExportError, export_digest, export_pending_notes
from app.investigate_ledger import has_unsent_investigations, request_investigation
from app.item_translation_ledger import (
    has_unsent_translations,
    request_translation,
    translatable_items,
)
from app.models import NewsEntry, parse_news_json
from app.vault_guard import VaultGuard
from app.withdraw import find_targets, render_withdraw
from app.withdraw_write import write_withdraw

OWNER, CHAT = 1, 10
DAY = "2026-12-20"  # JST
NOW = datetime(2026, 12, 20, 3, 0, tzinfo=UTC)
TARGET, CONTROL = "対象", "対照"
BODY = "The quick brown fox jumps over the lazy dog and then it goes back to the house. " * 5
logger = logging.getLogger("intel.test")


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")
    conn.execute(
        "INSERT INTO digests (id, digest_date, markdown, item_ids, item_count) "
        "VALUES (1, ?, '# md', '[]', 0)",
        (DAY,),
    )
    yield conn
    conn.close()


@pytest.fixture
def config(tmp_path: Path) -> Config:
    vault = tmp_path / "vault"
    (vault / "SignalForge" / "DeepDive").mkdir(parents=True)
    return Config(
        config_dir=tmp_path,
        obsidian=ObsidianConfig(vault_path=str(vault)),
        telegram=TelegramConfig(owner_user_id=OWNER, owner_chat_id=CHAT),
        dig=DigConfig(),
    )


class Api:
    def __init__(self, after: Callable[[], None] = lambda: None) -> None:
        self.sent: list[str] = []
        self.answers: list[str | None] = []
        self.after = after

    def send_message(self, chat_id, text, *, reply_markup=None, reply_to_message_id=None) -> int:
        self.sent.append(text)
        self.after()
        return 9000 + len(self.sent)

    def answer_callback_query(self, callback_query_id, *, text=None) -> None:
        self.answers.append(text)

    def edit_message_reply_markup(self, chat_id, message_id, reply_markup) -> None:
        pass


class Vault(VaultGuard):
    """vault を 1 回使うたびに、after を呼ぶ。"""

    def __init__(self, after: Callable[[], None]) -> None:
        super().__init__()
        self.after = after

    def call(self, fn):
        try:
            return super().call(fn)
        finally:
            self.after()


class Racing(sqlite3.Connection):
    """最初の書き込みのトランザクションを始める直前に、before を 1 回呼ぶ。"""

    before: Callable[[], None] | None = None

    def execute(self, sql, *args):
        if sql == "BEGIN IMMEDIATE" and self.before is not None:
            before, self.before = self.before, None
            before()
        return super().execute(sql, *args)


@pytest.fixture
def racing(conn, tmp_path: Path) -> Racing:
    other = sqlite3.connect(tmp_path / "intel.db", factory=Racing, autocommit=True)
    other.row_factory = sqlite3.Row
    yield other
    other.close()


class Ids:
    """1 つの記事の行の id。Telegram の message_id は、記事の番号の 100 倍から取る。"""

    def __init__(self, item: int) -> None:
        self.item = item
        self.message = item * 100
        self.card = item * 100 + 1
        self.dig = 0
        self.investigation = 0
        self.header = 0
        self.event = NewsEntry(label="", summary="", item_ids=[], source_ids=[])


def insert(conn, table: str, **values: object) -> int:
    columns = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    return conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values())
    ).lastrowid


def seed_item(conn, role: str) -> Ids:
    """本文と分析があり、朝のダイジェストで送った記事。"""
    url = f"https://a.example/{role}"
    ids = Ids(
        insert(
            conn,
            "items",
            source_id=1,
            url=url,
            canonical_url=url,
            title=role,
            content_hash=f"sha256:{role}",
            status="digested",
        )
    )
    insert(
        conn,
        "documents",
        item_id=ids.item,
        extracted_text=BODY,
        extraction_status="ok",
        expires_at="2099-01-01T00:00:00Z",
    )
    insert(
        conn,
        "analyses",
        item_id=ids.item,
        title_ja=f"{role} の題",
        summary="要約",
        category="課題直結",
        topic="話題",
        relevance_score=80,
        novelty="new",
        recommendation_reason="理由",
        implication="示唆",
        degraded=0,
        engine="codex-cli",
        model="m",
        prompt_version="v",
        input_hash=role,
    )
    insert(conn, "digest_messages", digest_id=1, item_id=ids.item, message_id=ids.message)
    ids.event = NewsEntry(
        label=f"{role} の出来事", summary="要約", item_ids=[ids.item], source_ids=[ids.item]
    )
    ids.header = insert(
        conn,
        "digest_messages",
        digest_id=1,
        message_id=ids.message + 2,
        superseded_at="x",  # 今の世代のヘッダは、1 つの配信に 1 通だけ
        news_json=json.dumps({"events": [ids.event._asdict()]}, ensure_ascii=False),
    )
    return ids


def add_dig(conn, ids: Ids, name: str, **values: object) -> int:
    return insert(
        conn, "dig_results", item_id=ids.item, note_name=name, card_text=f"{name} カード", **values
    )


def add_card(conn, ids: Ids, role: str) -> None:
    """公開して送り終えた深掘りのカード。対訳の文を持つ。"""
    name, text = f"{role} 送った", f"{role} 対訳"
    ids.dig = add_dig(conn, ids, name, published_at="x", message_id=ids.card, translation_ja=text)


def add_question(conn, ids: Ids, text: str, number: int, **values: object) -> None:
    insert(
        conn,
        "dig_questions",
        dig_result_id=ids.dig,
        question=text,
        question_message_id=ids.message + number,
        **values,
    )


def seed_unfinished(conn, role: str) -> Ids:
    """書き出しと送信を待つ行を、1 種類ずつ。文はすべて role で始める。"""
    ids = seed_item(conn, role)
    add_dig(conn, ids, f"{role} 未公開", note_markdown=f"{role} 解説")
    add_dig(conn, ids, f"{role} 未送信", published_at="x")
    add_card(conn, ids, role)
    add_question(conn, ids, f"{role} 待ち", 11)
    add_question(conn, ids, f"{role} 未返信", 12, status="answered", answer=f"{role} 返事")
    add_question(conn, ids, f"{role} 感想", 13, status="answered", kind="take", answer_message_id=1)
    insert(
        conn,
        "item_translations",
        item_id=ids.item,
        reply_to_message_id=ids.message,
        status="done",
        translation_ja=f"{role} 和訳",
    )
    insert(conn, "item_notes", item_id=ids.item, note=f"{role} の感想")
    for number, (name, published) in enumerate((("未公開", None), ("未送信", "x")), start=1):
        ids.investigation = insert(
            conn,
            "news_investigations",
            digest_id=1,
            generation_key=f"header:{ids.header}",
            event_index=number,
            label=f"{role} {name}",
            summary="要約",
            item_ids=json.dumps([ids.item]),
            status="done",
            note_name=f"{role} 調査 {name}",
            note_markdown=f"{role} 調査",
            card_text=f"{role} 調査 {name} カード",
            published_at=published,
        )
    return ids


def withdraw(conn, kind: str, *refs: int) -> None:
    conn.executemany(
        "INSERT INTO withdrawals (kind, ref_id) VALUES (?, ?)", [(kind, ref) for ref in refs]
    )


def _notes(config: Config, folder: str) -> list[str]:
    root = Path(config.obsidian.vault_path) / "SignalForge" / folder
    return sorted(p.read_text(encoding="utf-8") for p in root.glob("*.md"))


# WORK の段。1 件を外に出すたびに after を呼び、出したものを返す
def _published(conn, config, after) -> list[str]:
    assert _publish_pending_notes(conn, config, logger, None, Vault(after)) == []
    root = Path(config.obsidian.vault_path) / "SignalForge" / "DeepDive"
    return sorted(p.stem for p in root.glob("*.md"))


def _cards(conn, config, after) -> list[str]:
    api = Api(after)
    assert _send_pending_cards(conn, config, api, logger, None) == []
    return api.sent


def _answers(conn, config, after) -> list[str]:
    api = Api(after)
    dig_answer._Sender(conn, lambda to, text, _item_id: api.send_message(to, text), logger).flush()
    return api.sent


def _questions(conn, config, after) -> list[str]:
    """返事を作る順に取り出す(作れなかったことにして、次へ進める)。"""
    taken = []
    while (row := dig_answer._next_pending(conn)) is not None:
        taken.append(row["question"])
        conn.execute("UPDATE dig_questions SET status = 'failed' WHERE id = ?", (row["id"],))
        after()
    return taken


def _takes(conn, config, after) -> list[str]:
    record_takes(conn, config, logger, Vault(after))  # ノートが無くても、記録した印は付く
    return [
        row["question"]
        for row in conn.execute(
            "SELECT question FROM dig_questions WHERE take_recorded_at IS NOT NULL ORDER BY id"
        )
    ]


def _translations(conn, config, after) -> list[str]:
    api = Api(after)
    send = lambda to, text, _item_id: api.send_message(to, text)  # noqa: E731
    item_translation._Sender(conn, 1, send, logger).flush()
    return api.sent


def _item_notes(conn, config, after) -> list[str]:
    export_pending_notes(conn, config, logger, vault=Vault(after))
    return _notes(config, "Items")


def _digest_notes(conn, config, after) -> list[str]:
    """朝の書き出しで作る、記事のノートとその日のノートのリンク。"""
    items = [row["item_id"] for row in conn.execute("SELECT DISTINCT item_id FROM item_notes")]
    conn.execute("UPDATE digests SET item_ids = ?", (json.dumps(items),))
    export_digest(conn, config, 1, logger, vault=Vault(after))
    return _notes(config, "Items")


def _daily_links(conn, config, after) -> list[str]:
    _digest_notes(conn, config, after)
    (daily,) = _notes(config, "Daily")
    return [line for line in daily.splitlines() if "[[" in line]


# 作り終えたものを選んで、書き出すか送る段。済んだ印の無い行を選ぶ段を足したら、ここにも足す
Work = Callable[[sqlite3.Connection, Config, Callable[[], None]], list[str]]
WORK: dict[str, Work] = {
    "深掘りと調査のノート": _published,
    "深掘りと調査のカード": _cards,
    "作る質問": _questions,
    "質問の返事": _answers,
    "ノートに残す感想": _takes,
    "和訳": _translations,
    "感想を足す記事のノート": _item_notes,
    "朝に書き出す記事のノート": _digest_notes,
    "その日のノートのリンク": _daily_links,
}


@pytest.mark.parametrize("name", WORK)
def test_finished_work_of_withdrawn_items_is_left(conn, config, name) -> None:
    target = seed_unfinished(conn, TARGET)
    seed_unfinished(conn, CONTROL)
    withdraw(conn, "item", target.item)
    done = WORK[name](conn, config, lambda: None)
    assert done and all(CONTROL in text and TARGET not in text for text in done)

    # 送っていないものに済んだ印を付けないので、間違えた記録を消せば続きから進む
    conn.execute("DELETE FROM withdrawals")
    assert any(TARGET in text for text in WORK[name](conn, config, lambda: None))


@pytest.mark.parametrize(
    ("name", "at", "left"),
    [
        # 深掘りの 2 件の間と、調査の 2 件の間。調査の間では、対象の深掘りはもう出ている
        ("深掘りと調査のノート", 1, 0),
        ("深掘りと調査のノート", 3, 1),
        ("深掘りと調査のカード", 1, 0),
        ("深掘りと調査のカード", 3, 1),
        ("作る質問", 1, 0),
        ("質問の返事", 1, 0),
        ("ノートに残す感想", 1, 0),
        ("和訳", 1, 0),
        # 書き出しは、置き場を用意してから、記事のノート 2 件、その日のノートの順に書く
        ("感想を足す記事のノート", 2, 0),
        ("朝に書き出す記事のノート", 2, 0),
        ("その日のノートのリンク", 3, 0),
    ],
)
def test_items_withdrawn_during_the_work_are_left(conn, config, name, at, left) -> None:
    """at 件目を出している間に取り下げたら、次からは出さない。"""
    seed_unfinished(conn, CONTROL)
    target = seed_unfinished(conn, TARGET)
    count = 0

    def after() -> None:
        nonlocal count
        count += 1
        if count == at:
            withdraw(conn, "item", target.item)

    done = WORK[name](conn, config, after)
    assert sum(TARGET in text for text in done) == left
    assert any(CONTROL in text for text in done)
    conn.execute("DELETE FROM withdrawals")  # 残した行に、済んだ印は付いていない
    assert any(TARGET in text for text in WORK[name](conn, config, lambda: None))


def test_unsaved_notes_of_withdrawn_items_are_not_announced(conn, config) -> None:
    """作っている間に取り下げた件を、保存できしだいカードが届くと知らせない。"""

    class Broken(VaultGuard):
        def call(self, fn):
            raise OSError("vault に書けない")

    def announced(table: str, role: str) -> list[str]:
        api = Api()
        (row,) = conn.execute(
            f"SELECT id FROM {table} WHERE published_at IS NULL AND note_name LIKE ?", (f"{role}%",)
        )
        made = deepdive._Made(table, row["id"], "保存できませんでした")
        deepdive._publish_and_send(conn, config, api, logger, None, Broken(), made=made)
        return [text for text in api.sent if text == made.unsaved_notice]

    target = seed_unfinished(conn, TARGET)
    seed_unfinished(conn, CONTROL)
    withdraw(conn, "item", target.item)
    for table in ("dig_results", "news_investigations"):
        assert (announced(table, TARGET), len(announced(table, CONTROL))) == ([], 1)


# poller と調査段が、仕事を始めるかを決める合図
SIGNALS: dict[str, Callable[[sqlite3.Connection], bool]] = {
    "深掘りのカード": has_unsent_cards,
    "待っている質問": has_pending,
    "送っていない返事": has_unsent,
    "ノートに残していない感想": has_unrecorded_take,
    "送っていない和訳": has_unsent_translations,
    "送っていない調査": has_unsent_investigations,
}


@pytest.mark.parametrize("name", SIGNALS)
def test_withdrawn_items_do_not_start_work(conn, name) -> None:
    target = seed_unfinished(conn, TARGET)
    assert SIGNALS[name](conn)
    withdraw(conn, "item", target.item)
    assert not SIGNALS[name](conn)
    seed_unfinished(conn, CONTROL)
    assert SIGNALS[name](conn)


def test_cards_of_withdrawn_items_are_not_counted_as_unsent(conn, config, caplog) -> None:
    """Telegram が未設定の朝に、送るつもりの無いカードを数えて知らせない。"""
    target = seed_unfinished(conn, TARGET)
    seed_unfinished(conn, CONTROL)
    withdraw(conn, "item", target.item)
    engines = lambda effort: pytest.fail("LLM を呼んだ")  # noqa: E731
    run_dig_stage(conn, config, engines, None, logger, today=DAY)
    warned = [record.message for record in caplog.records if record.levelno >= logging.WARNING]
    assert warned == ["Telegram 未設定のため概要カード 2 件は未送信のまま"]


def test_notes_on_withdrawn_items_do_not_open_the_vault(conn, config, caplog) -> None:
    """残った感想のために、毎朝 vault を開いたり、書けない知らせを残したりしない。"""
    target = seed_unfinished(conn, TARGET)
    stalled = SimpleNamespace(stalled=True)  # vault を使おうとすると ExportError になる
    with pytest.raises(ExportError):
        export_pending_notes(conn, config, logger, vault=stalled)
    withdraw(conn, "item", target.item)
    export_pending_notes(conn, config, logger, vault=stalled)

    seed_unfinished(conn, CONTROL)
    export_pending_notes(conn, config, logger)
    assert len(_notes(config, "Items")) == 1
    assert [record.message for record in caplog.records if record.levelno >= logging.WARNING] == []


def test_accepted_translations_of_withdrawn_items_are_closed_without_the_text(conn, config) -> None:
    """取り下げる前に受け付けた和訳は、本文を LLM に渡さずに閉じる。知らせも送らない。"""
    target, control = seed_item(conn, TARGET), seed_item(conn, CONTROL)
    assert request_translation(conn, config, target.item, target.message) == "accepted"
    withdraw(conn, "item", target.item)
    assert translatable_items(conn, config, [target.item, control.item]) == {control.item}

    sent: list[str] = []
    assert item_translation.run_translations(
        conn,
        config,
        lambda effort: pytest.fail("LLM を呼んだ"),
        lambda _to, t, _item_id: sent.append(t),
        logger,
    )
    (row,) = conn.execute("SELECT status, translation_ja FROM item_translations").fetchall()
    assert (tuple(row), sent) == (("failed", None), [])


def test_a_withdrawn_investigation_is_neither_saved_nor_sent(conn, config) -> None:
    """調査だけを取り下げる。同じ番号の記事の深掘りは止めない。"""
    item = seed_unfinished(conn, CONTROL)
    rows = [row["id"] for row in conn.execute("SELECT id FROM news_investigations")]
    assert item.item in rows
    withdraw(conn, "investigation", *rows)
    assert not has_unsent_investigations(conn)
    assert has_unsent_cards(conn)
    assert _published(conn, config, lambda: None) == [f"{CONTROL} 未公開"]
    assert _cards(conn, config, lambda: None) == [
        f"{CONTROL} 未公開 カード",
        f"{CONTROL} 未送信 カード",
    ]


# --- 受け付け ---


def press(conn, config, data: str, message_id: int, *, again: str = "") -> list[str | None]:
    """ボタンを 1 回押し、答えた文を返す。again を渡すと、再配達でなく押し直しになる。"""
    api = Api()
    message = {
        "message_id": message_id,
        "chat": {"id": CHAT},
        "reply_markup": {"inline_keyboard": [[{"text": "ボタン", "callback_data": data}]]},
    }
    callback = {"id": f"cb:{data}{again}", "from": {"id": OWNER}, "data": data, "message": message}
    handle_update(conn, config, api, {"callback_query": callback}, logger, now_fn=lambda: NOW)
    assert len(api.answers) == 1
    return [*api.answers, *api.sent]


def reply(conn, config, text: str, message_id: int) -> list[str]:
    """message_id のメッセージに返信し、返ってきた文を返す。"""
    api = Api()
    message = {
        "message_id": 77,
        "text": text,
        "from": {"id": OWNER},
        "chat": {"id": CHAT},
        "reply_to_message": {"message_id": message_id},
    }
    handle_update(conn, config, api, {"message": message}, logger, now_fn=lambda: NOW)
    return api.sent


# 依頼を受け付けて、行を書く入口
REQUESTS: dict[str, Callable[[sqlite3.Connection, Config, Ids], list[str | None]]] = {
    "記事の今すぐ": lambda c, g, i: press(c, g, f"g:{i.item}:n", i.message),
    "追い掛けの今すぐ": lambda c, g, i: press(c, g, f"f:{i.item}:w", 5),
    "記事の和訳": lambda c, g, i: press(c, g, f"g:{i.item}:j", i.message),
    "追い掛けの和訳": lambda c, g, i: press(c, g, f"f:{i.item}:j", 5),
    "出来事の調査": lambda c, g, i: press(c, g, "e:1:1", i.message + 2),
    "カードの要約": lambda c, g, i: press(c, g, f"d:{i.dig}:s", i.card),
    "カードの詳しく": lambda c, g, i: press(c, g, f"d:{i.dig}:m", i.card),
    "カードの話す": lambda c, g, i: press(c, g, f"d:{i.dig}:t", i.card),
    "記事への感想": lambda c, g, i: reply(c, g, "面白い", i.message),
    "カードへの質問": lambda c, g, i: reply(c, g, "なぜ?", i.card),
}
REPLIES = ("記事への感想", "カードへの質問")
# 保存してある文を、すぐに送る入口
SENDS = {
    "追い掛けの詳しく": lambda c, g, i: press(c, g, f"f:{i.item}:m", 5),
    "カードの和訳": lambda c, g, i: press(c, g, f"d:{i.dig}:j", i.card),
}
# 文を作らず、送りもしない操作
SIGNS = {
    "カードの読んだ": lambda c, g, i: press(c, g, f"d:{i.dig}:r", i.card),
    "カードの不要": lambda c, g, i: press(c, g, f"d:{i.dig}:x", i.card),
    "カードの保存版": lambda c, g, i: press(c, g, f"d:{i.dig}:k", i.card),
    "記事の保存版": lambda c, g, i: press(c, g, f"g:{i.item}:k", i.message),
}


def unanswerable(self, callback_query_id, *, text=None) -> None:
    self.answers.append(text)
    raise DeliveryError("応答できない")


def uneditable(self, chat_id, message_id, reply_markup) -> None:
    raise DeliveryError("盤面を差し替えられない")


@pytest.mark.parametrize("name", REQUESTS | SENDS)
def test_requests_for_withdrawn_items_are_refused(conn, config, monkeypatch, name) -> None:
    enter = (REQUESTS | SENDS)[name]
    target, control = seed_item(conn, TARGET), seed_item(conn, CONTROL)
    add_card(conn, target, TARGET)
    add_card(conn, control, CONTROL)
    withdraw(conn, "item", target.item)
    before = list(conn.iterdump())
    with monkeypatch.context() as patched:
        patched.setattr(Api, "edit_message_reply_markup", uneditable)  # 盤面は差し替えない
        (answer,) = enter(conn, config, target)
    assert "取り下げた記事" in answer
    assert list(conn.iterdump()) == before  # 何も書かない

    assert not any("取り下げた記事" in text for text in enter(conn, config, control))
    assert list(conn.iterdump()) != before


@pytest.mark.parametrize("name", [n for n in REQUESTS | SENDS if n not in REPLIES])
def test_refusals_that_cannot_be_answered_are_failures(conn, config, monkeypatch, name) -> None:
    """断った依頼は残らないので、応答できなければ、処理できなかった操作として後で知らせる。"""

    monkeypatch.setattr(Api, "answer_callback_query", unanswerable)
    target = seed_item(conn, TARGET)
    add_card(conn, target, TARGET)
    withdraw(conn, "item", target.item)
    with pytest.raises(DeliveryError):
        (REQUESTS | SENDS)[name](conn, config, target)


@pytest.mark.parametrize("name", REQUESTS)
def test_items_withdrawn_just_before_the_request_is_written(conn, racing, config, name) -> None:
    """ボタンや返信を調べた後、書き込みを始めるまでに取り下げても、書かずに断る。"""
    target = seed_item(conn, TARGET)
    add_card(conn, target, TARGET)
    before: list[str] = []

    def withdraw_now() -> None:
        withdraw(conn, "item", target.item)
        before.extend(conn.iterdump())

    racing.before = withdraw_now
    (answer,) = REQUESTS[name](racing, config, target)
    assert before and "取り下げた記事" in answer
    assert list(conn.iterdump()) == before


@pytest.mark.parametrize("name", SIGNS)
def test_marks_on_withdrawn_items_are_still_accepted(conn, config, name) -> None:
    target = seed_item(conn, TARGET)
    add_card(conn, target, TARGET)
    withdraw(conn, "item", target.item)
    before = list(conn.iterdump())
    (answer,) = SIGNS[name](conn, config, target)
    assert "⚠️" not in answer
    assert list(conn.iterdump()) != before


def test_closed_requests_of_withdrawn_items_are_not_reopened(conn, config) -> None:
    """済んだ・閉じた依頼が残っていても、押し直しで受け付け直さず、送り直しも始めない。"""
    target = seed_item(conn, TARGET)
    withdraw(conn, "item", target.item)

    add_dig(conn, target, "未送信", published_at="x")
    for status in ("passed", "queued", "done"):
        conn.execute("DELETE FROM dig_queue")
        insert(conn, "dig_queue", item_id=target.item, status=status, source="request")
        before = list(conn.iterdump())
        outcome = request_dig_now(conn, config, target.item, DAY, "cb", from_backlog=True)
        assert (status, outcome) == (status, "withdrawn")
        assert list(conn.iterdump()) == before

    insert(
        conn,
        "item_translations",
        item_id=target.item,
        reply_to_message_id=target.message,
        status="done",
        translation_ja="和訳",
    )
    assert request_translation(conn, config, target.item, target.message) == "withdrawn"

    key = (1, f"header:{target.header}", 1)
    insert(
        conn,
        "news_investigations",
        **dict(zip(("digest_id", "generation_key", "event_index"), key, strict=True)),
        label="",
        summary="",
        item_ids=json.dumps([target.item]),
        status="failed",
    )
    before = list(conn.iterdump())
    assert request_investigation(conn, *key, target.event, callback_id="cb") == "withdrawn"
    assert list(conn.iterdump()) == before


def test_a_linked_item_is_a_material_even_if_it_is_not_in_the_source_ids(conn) -> None:
    """リンクは材料から選んで作る。保存した値がそうなっていなくても、調査は取り下げで止まる。"""
    target, control = seed_item(conn, TARGET), seed_item(conn, CONTROL)
    event = {"label": "出来事", "summary": "要約", "source_ids": [control.item]}
    event["item_ids"] = [control.item, target.item]
    [entry] = parse_news_json(json.dumps({"events": [event]}))
    key = f"header:{control.header}"
    assert request_investigation(conn, 1, key, 1, entry) == "accepted"
    [asked] = conn.execute("SELECT id FROM news_investigations WHERE label = '出来事'").fetchone()

    assert asked in find_targets(conn, [], [target.item]).investigations
    withdraw(conn, "item", target.item)
    assert request_investigation(conn, 1, key, 2, entry) == "withdrawn"


def test_a_withdrawn_investigation_is_not_requested_again(conn) -> None:
    """調査だけを取り下げたら、その出来事の依頼だけを断る。"""
    item = seed_item(conn, CONTROL)
    key = f"header:{item.header}"
    assert request_investigation(conn, 1, key, 1, item.event) == "accepted"
    (row,) = conn.execute("SELECT id FROM news_investigations").fetchall()
    conn.execute("UPDATE news_investigations SET status = 'failed'")
    withdraw(conn, "investigation", row["id"])
    assert request_investigation(conn, 1, key, 1, item.event) == "withdrawn"
    assert request_investigation(conn, 1, key, 2, item.event) == "accepted"


def test_digging_again_does_not_queue_a_withdrawn_item(conn) -> None:
    """返事を作っている間に取り下げた記事を、調べ直しの依頼でキューに戻さない。外す指定は通す。"""
    target, control = seed_item(conn, TARGET), seed_item(conn, CONTROL)
    withdraw(conn, "item", target.item)
    ids = (target.item, control.item)
    requests = [DigInstruction(i, "request", angle="観点") for i in ids]
    assert apply_instructions(conn, requests) == {target.item}
    rows = conn.execute("SELECT item_id, status FROM dig_queue ORDER BY item_id").fetchall()
    assert [tuple(row) for row in rows] == [(control.item, "queued")]
    assert apply_instructions(conn, [DigInstruction(i, "pass") for i in ids]) == set()
    rows = conn.execute("SELECT item_id, status FROM dig_queue ORDER BY item_id").fetchall()
    assert [tuple(row) for row in rows] == [(i, "passed") for i in ids]


@pytest.mark.parametrize("withdrawn", [True, False])
def test_answers_promise_to_dig_again_only_when_queued(conn, withdrawn) -> None:
    """返事を作っている間に取り下げた記事の返事に、調べ直すと書かない。"""
    target = seed_item(conn, TARGET)
    add_card(conn, target, TARGET)
    add_question(conn, target, "別の観点で調べて", 11)
    row = dig_answer._next_pending(conn)
    if withdrawn:
        withdraw(conn, "item", target.item)
    before = list(conn.iterdump())
    recorded = dig_answer._record_answer_with_redig(conn, row, "question", "返事", logger, {})
    assert recorded is not withdrawn
    assert (list(conn.iterdump()) == before) is withdrawn


def test_reply_to_the_backlog_does_not_claim_to_have_queued_it(conn, racing, config) -> None:
    """番号を読んだ後に取り下げた記事を、登録したと答えない。"""
    target = seed_item(conn, TARGET)
    insert(conn, "signals", kind="reaction", item_id=target.item, value="dig", signal_date=DAY)
    insert(conn, "dig_backlog_messages", message_id=640, sent_date=DAY)
    racing.before = lambda: withdraw(conn, "item", target.item)
    before = list(conn.iterdump())
    assert reply(racing, config, f"{target.item} を別の観点で", 640) == [
        f"⚠️ {target.item} は取り下げた記事のため登録できません"
    ]
    withdrawn = conn.execute("DELETE FROM withdrawals").rowcount
    assert withdrawn == 1 and list(conn.iterdump()) == before


def test_other_numbers_in_the_reply_to_the_backlog_are_queued(conn, racing, config) -> None:
    """一部の番号だけを断ったときは、残りを反映し、同じ返信の再配達を受け付けない。"""
    target, control = seed_item(conn, TARGET), seed_item(conn, CONTROL)
    for ids in (target, control):
        insert(conn, "signals", kind="reaction", item_id=ids.item, value="dig", signal_date=DAY)
    insert(conn, "dig_backlog_messages", message_id=640, sent_date=DAY)
    racing.before = lambda: withdraw(conn, "item", target.item)
    text = f"{target.item} を別の観点で。{control.item} をコストの観点で"
    (answer,) = reply(racing, config, text, 640)
    assert f"⚠️ {target.item} は" in answer and f"🔍 {control.item} を登録しました" in answer
    assert [row["item_id"] for row in conn.execute("SELECT item_id FROM dig_queue")] == [
        control.item
    ]
    assert reply(racing, config, text, 640) == []


@pytest.mark.parametrize("cap", [0, 5])  # 0 なら、カードへの返信は感想だけを記録する
@pytest.mark.parametrize("name", REQUESTS | SENDS)
def test_requests_accepted_before_the_withdrawal_are_not_refused(conn, config, name, cap) -> None:
    """受け付けた後に取り下げ、同じ操作が再配達されても、断らず、もう一度は書かず、送らない。"""
    config = replace(config, dig=replace(config.dig, answer_daily_cap=cap))
    target = seed_item(conn, TARGET)
    add_card(conn, target, TARGET)
    request = (REQUESTS | SENDS)[name]
    request(conn, config, target)
    withdraw(conn, "item", target.item)
    before = list(conn.iterdump())
    answers = request(conn, config, target)
    assert len(answers) == (0 if name in REPLIES else 1)  # ボタンの答えだけ
    # 待つことも、続きの操作も案内しない
    for answer in answers:
        assert re.search("受け付け済みです$|送ってあります|^返事をしない設定です$", answer)
    assert list(conn.iterdump()) == before


@pytest.mark.parametrize("name", [n for n in REQUESTS if n not in REPLIES])
def test_pressing_again_while_waiting_is_not_refused(conn, config, monkeypatch, name) -> None:
    """作り終える前に取り下げた依頼は、押し直しにも、受け付け済みとだけ答える。"""
    target = seed_item(conn, TARGET)
    add_card(conn, target, TARGET)
    REQUESTS[name](conn, config, target)
    withdraw(conn, "item", target.item)
    before = list(conn.iterdump())
    monkeypatch.setitem(globals(), "press", partial(press, again="2 回目"))
    [answer] = REQUESTS[name](conn, config, target)
    assert re.search("受け付け済みです$", answer)
    assert list(conn.iterdump()) == before


@pytest.mark.parametrize("name", [n for n in REQUESTS | SENDS if n not in REPLIES])
def test_pressing_again_after_it_is_finished(conn, config, monkeypatch, name) -> None:
    """作り終えたか閉じた依頼を、取り下げた後に押し直したときの答え(設計 07 §7)。"""
    target = seed_item(conn, TARGET)
    add_card(conn, target, TARGET)
    (REQUESTS | SENDS)[name](conn, config, target)
    conn.execute("UPDATE dig_queue SET status = 'done', now_requested_at = NULL")
    conn.execute("UPDATE item_translations SET status = 'done', translation_ja = '訳'")
    conn.execute("UPDATE news_investigations SET status = 'done'")
    conn.execute("UPDATE dig_questions SET status = 'answered', answer = '返事'")
    conn.execute("UPDATE dig_discussions SET closed_at = 'x'")
    withdraw(conn, "item", target.item)
    before = list(conn.iterdump())
    monkeypatch.setitem(globals(), "press", partial(press, again="2 回目"))
    [answer] = (REQUESTS | SENDS)[name](conn, config, target)
    told = {
        "カードの要約": "受け付け済みです",
        "カードの詳しく": "受け付け済みです",
        "カードの和訳": "送ってあります",
    }
    assert told.get(name, "取り下げた記事") in answer
    assert list(conn.iterdump()) == before


@pytest.mark.parametrize("name", [n for n in REQUESTS | SENDS if n not in REPLIES])
def test_accepted_requests_that_cannot_be_answered_are_not_failures(
    conn, config, monkeypatch, name
) -> None:
    """応答できなくても、処理できなかった操作として、もう一度押すよう知らせない。"""
    target = seed_item(conn, TARGET)
    add_card(conn, target, TARGET)
    (REQUESTS | SENDS)[name](conn, config, target)
    withdraw(conn, "item", target.item)
    monkeypatch.setattr(Api, "answer_callback_query", unanswerable)
    monkeypatch.setattr(Api, "edit_message_reply_markup", uneditable)
    (REQUESTS | SENDS)[name](conn, config, target)


@pytest.mark.parametrize("status", ["requested", "running", "failed", "done"])
def test_redelivered_investigation_is_only_said_to_be_accepted(conn, status) -> None:
    """取り下げた調査は、カードを送り直すとも、もう一度押せとも答えない(dig-now も起動しない)。"""
    target = seed_item(conn, TARGET)
    request = partial(request_investigation, conn, 1, "header:1", 9, target.event)
    again = partial(request, callback_id="押し直し")
    request = partial(request, callback_id="前の押下")
    assert request() == "accepted"
    conn.execute("UPDATE news_investigations SET status = ?", (status,))
    assert request() == {"done": "unsent"}.get(status, status)
    withdraw(conn, "item", target.item)
    assert request() == "repeated"
    assert again() == ("repeated" if status in ("requested", "running") else "withdrawn")


@pytest.mark.parametrize("status", ["requested", "running"])
def test_first_press_after_an_outside_request_was_withdrawn(conn, status) -> None:
    """外のアプリからだけ頼んだ調査を取り下げた後の、初めての押下(GH#827)。押し直しと答えない。"""
    target = seed_item(conn, TARGET)
    request = partial(request_investigation, conn, 1, "header:1", 9, target.event)
    assert request(telegram=False) == "accepted"
    conn.execute("UPDATE news_investigations SET status = ?", (status,))
    withdraw(conn, "item", target.item)
    assert request(callback_id="初めての押下") == "withdrawn"


@pytest.mark.parametrize("name", ["カードの要約", "カードの詳しく"])
def test_failed_request_is_not_said_to_be_retried_after_the_withdrawal(conn, config, name) -> None:
    target = seed_item(conn, TARGET)
    add_card(conn, target, TARGET)
    REQUESTS[name](conn, config, target)
    conn.execute("UPDATE dig_questions SET status = 'failed'")
    [answer] = REQUESTS[name](conn, config, target)
    assert "作り直します" in answer
    withdraw(conn, "item", target.item)
    assert REQUESTS[name](conn, config, target) == ["受け付け済みです"]


# --- 文を消した後 ---


def erase(conn, item: int) -> None:
    write_withdraw(conn, render_withdraw(conn, [], [item]), NOW, [], [item])


@pytest.mark.parametrize("name", WORK)
def test_nothing_is_sent_after_the_text_is_erased(conn, config, name) -> None:
    """文が空になった行を、書き出さず、送らない。"""
    target = seed_unfinished(conn, TARGET)
    seed_unfinished(conn, CONTROL)
    erase(conn, target.item)
    done = WORK[name](conn, config, lambda: None)
    assert done and all(CONTROL in text for text in done)


@pytest.mark.parametrize("name", SIGNALS)
def test_no_work_starts_after_the_text_is_erased(conn, name) -> None:
    target = seed_unfinished(conn, TARGET)
    erase(conn, target.item)
    assert not SIGNALS[name](conn)


@pytest.mark.parametrize("name", REQUESTS | SENDS | SIGNS)
def test_buttons_and_replies_after_the_text_is_erased(conn, config, name) -> None:
    target = seed_item(conn, TARGET)
    add_card(conn, target, TARGET)
    erase(conn, target.item)
    (answer,) = (REQUESTS | SENDS | SIGNS)[name](conn, config, target)
    assert ("取り下げた記事" in answer) is (name not in SIGNS)
    assert TARGET not in answer
