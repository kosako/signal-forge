"""取り下げた記事と調査を、受け付けず、書き出さず、送らない(GH#768・設計 07 §7)。"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import dig_answer, item_translation
from app.config import Config, DigConfig, ObsidianConfig, TelegramConfig
from app.db import apply_migrations, connect
from app.deepdive import run_dig_stage
from app.delivery.poller import handle_update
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
from app.models import NewsEntry
from app.vault_guard import VaultGuard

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
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.answers: list[str | None] = []

    def send_message(self, chat_id, text, *, reply_markup=None, reply_to_message_id=None) -> int:
        self.sent.append(text)
        return 9000 + len(self.sent)

    def answer_callback_query(self, callback_query_id, *, text=None) -> None:
        self.answers.append(text)

    def edit_message_reply_markup(self, chat_id, message_id, reply_markup) -> None:
        pass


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
    """公開して送り終えた深掘りのカード。"""
    ids.dig = add_dig(conn, ids, f"{role} 送った", published_at="x", message_id=ids.card)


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


def _published(conn, config) -> list[str]:
    assert _publish_pending_notes(conn, config, logger, None, VaultGuard()) == []
    root = Path(config.obsidian.vault_path) / "SignalForge" / "DeepDive"
    return sorted(p.stem for p in root.glob("*.md"))


def _cards(conn, config) -> list[str]:
    api = Api()
    assert _send_pending_cards(conn, config, api, logger, None) == []
    return api.sent


def _answers(conn, config) -> list[str]:
    sent: list[str] = []
    dig_answer._Sender(conn, lambda _reply_to, text: sent.append(text) or 1, logger).flush()
    return sent


def _questions(conn, config) -> list[str]:
    """返事を作る順に取り出す(作れなかったことにして、次へ進める)。"""
    taken = []
    while (row := dig_answer._next_pending(conn)) is not None:
        taken.append(row["question"])
        conn.execute("UPDATE dig_questions SET status = 'failed' WHERE id = ?", (row["id"],))
    return taken


def _takes(conn, config) -> list[str]:
    record_takes(conn, config, logger, VaultGuard())  # ノートが無くても、記録した印は付く
    return [
        row["question"]
        for row in conn.execute(
            "SELECT question FROM dig_questions WHERE take_recorded_at IS NOT NULL ORDER BY id"
        )
    ]


def _translations(conn, config) -> list[str]:
    sent: list[str] = []
    item_translation._Sender(conn, lambda _reply_to, text: sent.append(text), logger).flush()
    return sent


def _item_notes(conn, config) -> list[str]:
    export_pending_notes(conn, config, logger)
    return _notes(config, "Items")


def _digest_notes(conn, config) -> list[str]:
    """朝の書き出しで作る、記事のノートとその日のノートのリンク。"""
    items = [row["item_id"] for row in conn.execute("SELECT DISTINCT item_id FROM item_notes")]
    conn.execute("UPDATE digests SET item_ids = ?", (json.dumps(items),))
    export_digest(conn, config, 1, logger)
    (daily,) = _notes(config, "Daily")
    links = [line for line in daily.splitlines() if "[[" in line]
    assert len(links) == len(_notes(config, "Items"))
    return _notes(config, "Items")


# 作り終えたものを選んで、書き出すか送る段。済んだ印の無い行を選ぶ段を足したら、ここにも足す
WORK: dict[str, Callable[[sqlite3.Connection, Config], list[str]]] = {
    "深掘りと調査のノート": _published,
    "深掘りと調査のカード": _cards,
    "作る質問": _questions,
    "質問の返事": _answers,
    "ノートに残す感想": _takes,
    "和訳": _translations,
    "感想を足す記事のノート": _item_notes,
    "朝に書き出す記事のノート": _digest_notes,
}


@pytest.mark.parametrize("name", WORK)
def test_finished_work_of_withdrawn_items_is_left(conn, config, name) -> None:
    target = seed_unfinished(conn, TARGET)
    seed_unfinished(conn, CONTROL)
    withdraw(conn, "item", target.item)
    done = WORK[name](conn, config)
    assert done and all(CONTROL in text and TARGET not in text for text in done)

    # 送っていないものに済んだ印を付けないので、間違えた記録を消せば続きから進む
    conn.execute("DELETE FROM withdrawals")
    assert any(TARGET in text for text in WORK[name](conn, config))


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
        lambda _to, t: sent.append(t),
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
    assert _published(conn, config) == [f"{CONTROL} 未公開"]
    assert _cards(conn, config) == [f"{CONTROL} 未公開 カード", f"{CONTROL} 未送信 カード"]


# --- 受け付け ---


def press(conn, config, data: str, message_id: int) -> list[str | None]:
    """ボタンを 1 回押し、答えた文を返す。"""
    api = Api()
    message = {
        "message_id": message_id,
        "chat": {"id": CHAT},
        "reply_markup": {"inline_keyboard": [[{"text": "ボタン", "callback_data": data}]]},
    }
    callback = {"id": f"cb:{data}", "from": {"id": OWNER}, "data": data, "message": message}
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


NO_ITEM = "⚠️ この番号の記事が見つかりません"
NO_CARD = "⚠️ このカードには対応できません"
NO_REPLY = "⚠️ 取り下げた記事なので、感想と質問は受け付けません"
ENTRIES: dict[str, tuple[Callable, str]] = {
    "記事の今すぐ": (lambda c, g, i: press(c, g, f"g:{i.item}:n", i.message), NO_ITEM),
    "追い掛けの今すぐ": (lambda c, g, i: press(c, g, f"f:{i.item}:w", 5), NO_ITEM),
    "記事の和訳": (
        lambda c, g, i: press(c, g, f"g:{i.item}:j", i.message),
        "⚠️ この記事は和訳できません(本文の保存の期間が過ぎました)",
    ),
    "追い掛けの詳しく": (
        lambda c, g, i: press(c, g, f"f:{i.item}:m", 5),
        "⚠️ この記事の要約が見つかりません",
    ),
    "出来事の調査": (
        lambda c, g, i: press(c, g, "e:1:1", i.message + 2),
        "⚠️ 1 件目には材料の記事がありません",
    ),
    "カードの詳しく": (lambda c, g, i: press(c, g, f"d:{i.dig}:m", i.card), NO_CARD),
    "カードの話す": (lambda c, g, i: press(c, g, f"d:{i.dig}:t", i.card), NO_CARD),
    "カードの読んだ": (lambda c, g, i: press(c, g, f"d:{i.dig}:r", i.card), NO_CARD),
    "記事への感想": (lambda c, g, i: reply(c, g, "面白い", i.message), NO_REPLY),
    "カードへの質問": (lambda c, g, i: reply(c, g, "なぜ?", i.card), NO_REPLY),
}


@pytest.mark.parametrize("name", ENTRIES)
def test_requests_for_withdrawn_items_are_refused(conn, config, name) -> None:
    enter, refusal = ENTRIES[name]
    target, control = seed_item(conn, TARGET), seed_item(conn, CONTROL)
    add_card(conn, target, TARGET)
    add_card(conn, control, CONTROL)
    withdraw(conn, "item", target.item)
    before = list(conn.iterdump())
    assert enter(conn, config, target) == [refusal]
    assert list(conn.iterdump()) == before  # 何も書かない

    assert refusal not in enter(conn, config, control)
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
        assert (status, outcome) == (status, "no_item")
        assert list(conn.iterdump()) == before

    insert(
        conn,
        "item_translations",
        item_id=target.item,
        reply_to_message_id=target.message,
        status="done",
        translation_ja="和訳",
    )
    assert request_translation(conn, config, target.item, target.message) == "unavailable"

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
    assert request_investigation(conn, *key, target.event, callback_id="cb") == "no_sources"
    assert list(conn.iterdump()) == before


def test_a_withdrawn_investigation_is_not_requested_again(conn) -> None:
    """調査だけを取り下げたら、その出来事の依頼だけを断る。"""
    item = seed_item(conn, CONTROL)
    key = f"header:{item.header}"
    assert request_investigation(conn, 1, key, 1, item.event) == "accepted"
    (row,) = conn.execute("SELECT id FROM news_investigations").fetchall()
    conn.execute("UPDATE news_investigations SET status = 'failed'")
    withdraw(conn, "investigation", row["id"])
    assert request_investigation(conn, 1, key, 1, item.event) == "no_sources"
    assert request_investigation(conn, 1, key, 2, item.event) == "accepted"


def test_digging_again_does_not_queue_a_withdrawn_item(conn) -> None:
    """返事を作っている間に取り下げた記事を、調べ直しの依頼でキューに戻さない。外す指定は通す。"""
    target, control = seed_item(conn, TARGET), seed_item(conn, CONTROL)
    withdraw(conn, "item", target.item)
    ids = (target.item, control.item)
    apply_instructions(conn, [DigInstruction(i, "request", angle="観点") for i in ids])
    rows = conn.execute("SELECT item_id, status FROM dig_queue ORDER BY item_id").fetchall()
    assert [tuple(row) for row in rows] == [(control.item, "queued")]
    apply_instructions(conn, [DigInstruction(i, "pass") for i in ids])
    rows = conn.execute("SELECT item_id, status FROM dig_queue ORDER BY item_id").fetchall()
    assert [tuple(row) for row in rows] == [(i, "passed") for i in ids]
