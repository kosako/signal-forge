"""外のアプリの操作をまとめて受け取る(`intel reader apply`。GH#824・設計 07 §11・ADR 0008)。

- 操作ごとに 1 つのトランザクションで、書き込みと結果(reader_operations)を一緒に確定する。途中で
  止まっても、同じ入力をもう一度渡せば、済んだ操作は前の結果が返り、残りが進む
- 頼める相手は、呼んだ時点の `intel reader list` に出る記事と出来事だけ
- 受け付けてよいかの判定と記録は、Telegram のボタンと同じ関数を使う
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections.abc import Callable
from datetime import UTC, datetime
from typing import NamedTuple

from app.config import Config
from app.dig import request_dig_now
from app.dig_answer import QUESTION_MAX_CHARS, has_visible_text, receive_outside_comment
from app.dig_take import mark_read
from app.investigate_ledger import delivered_event_generation, request_investigation
from app.item_feedback import mark_useful, record_item_note, skip_item
from app.item_keep import mark_kept
from app.item_translation_ledger import request_translation
from app.jst import JST
from app.news_choice import choose_news, current_event
from app.reader_list import not_listed

VERSION = 1
_OPERATION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TARGET = re.compile(r"(article|dig|news):([1-9][0-9]{0,17})(?::([1-9][0-9]{0,8}))?")
# ひとことの上限。返事を作るときに渡す長さと同じにする(途中で切った文に答えない)
TEXT_MAX_CHARS = QUESTION_MAX_CHARS


class Operation(NamedTuple):
    """操作 1 件。invalid は、実行する前に分かった断る理由。"""

    id: str
    kind: str
    target: str = ""
    event: str = ""  # ニュースだけ。相手が見ていた出来事の中身の値(一覧の event)
    text: str = ""  # ひとこと(comment)だけ
    invalid: str | None = None


class _Call(NamedTuple):
    """呼び出し 1 回で共通の値。"""

    config: Config
    now: datetime

    @property
    def day(self) -> str:
        """今日の日付(JST)。"""
        return self.now.astimezone(JST).date().isoformat()


# 操作を実行する関数。断るなら理由を返す。numbers は target の番号
_Action = Callable[[sqlite3.Connection, list[int], Operation, _Call], str | None]


def _useful(
    conn: sqlite3.Connection, numbers: list[int], _op: Operation, _call: _Call
) -> str | None:
    return None if mark_useful(conn, numbers[0]) else "not_delivered"


def _skip(conn: sqlite3.Connection, numbers: list[int], _op: Operation, _call: _Call) -> None:
    skip_item(conn, numbers[0])


def _keep(conn: sqlite3.Connection, numbers: list[int], op: Operation, _call: _Call) -> None:
    mark_kept(conn, numbers[0], op.kind == "keep")


def _read(conn: sqlite3.Connection, numbers: list[int], op: Operation, call: _Call) -> None:
    mark_read(conn, numbers[0], op.kind == "read", call.day)


def _translate(
    conn: sqlite3.Connection, numbers: list[int], _op: Operation, call: _Call
) -> str | None:
    """作るのは intel translate(受信のデーモンが台帳を見て起動する)。Telegram には送らない。"""
    if call.config.dig.translation_daily_cap <= 0:
        return "disabled"
    outcome = request_translation(conn, call.config, numbers[0], None, now=call.now)
    if outcome in ("unavailable", "capped"):
        return outcome
    return "withdrawn" if outcome in ("withdrawn", "repeated") else None


def _dig(conn: sqlite3.Connection, numbers: list[int], _op: Operation, call: _Call) -> str | None:
    """作るのは intel dig-now(受信のデーモンが台帳を見て起動する)。Telegram には送らない。"""
    if call.config.dig.daily_cap <= 0:
        return "disabled"
    outcome = request_dig_now(
        conn, call.config, numbers[0], call.day, None, from_backlog=False, telegram=False
    )
    return {"no_body": "unavailable", "withdrawn": "withdrawn"}.get(outcome)


def _note(conn: sqlite3.Connection, numbers: list[int], op: Operation, _call: _Call) -> str | None:
    outcome = record_item_note(conn, numbers[0], op.text)
    return "withdrawn" if outcome == "withdrawn" else None


def _comment_dig(
    conn: sqlite3.Connection, numbers: list[int], op: Operation, call: _Call
) -> str | None:
    """返事を作るのは intel answer(受信のデーモンが台帳を見て起動する)。Telegram には送らない。"""
    outcome = receive_outside_comment(conn, call.config, numbers[0], op.text, now=call.now)
    return None if outcome == "accepted" else outcome


def _choose(
    conn: sqlite3.Connection, numbers: list[int], op: Operation, _call: _Call
) -> str | None:
    return None if choose_news(conn, *numbers, op.event, op.kind) else "changed"


def _investigate(
    conn: sqlite3.Connection, numbers: list[int], op: Operation, call: _Call
) -> str | None:
    """作るのは intel dig-now(受信のデーモンが台帳を見て起動する)。Telegram には送らない。"""
    if call.config.dig.daily_cap <= 0:
        return "disabled"
    digest_id, position = numbers
    entry = current_event(conn, digest_id, position, op.event)
    if entry is None:
        return "changed"
    generation = delivered_event_generation(conn, digest_id, position, entry)
    if generation is None:
        return "not_delivered"
    outcome = request_investigation(conn, digest_id, generation, position, entry, telegram=False)
    if outcome == "no_sources":
        return "unavailable"
    return "withdrawn" if outcome in ("withdrawn", "repeated") else None


# target の種類 → 操作の種類 → 関数
_ACTIONS: dict[str, dict[str, _Action]] = {
    "article": {
        "useful": _useful,
        "skip": _skip,
        "keep": _keep,
        "unkeep": _keep,
        "read": _read,
        "unread": _read,
        "translate": _translate,
        "dig": _dig,
        "comment": _note,
    },
    "dig": {"comment": _comment_dig},
    "news": {"useful": _choose, "skip": _choose, "investigate": _investigate},
}


def parse_operations(text: str) -> list[Operation]:
    """入力の JSON。全体の形か操作の id が違えば ValueError(1 件も実行しない)。"""
    try:
        data = json.loads(text, parse_constant=_no_constant, parse_int=_small_int)
    except RecursionError:
        raise ValueError("入れ子が深すぎる") from None
    if not isinstance(data, dict) or data.keys() != {"version", "operations"}:
        raise ValueError("version と operations の組ではない")
    if type(data["version"]) is not int or data["version"] != VERSION:
        raise ValueError(f"version が {VERSION} ではない")
    if not isinstance(data["operations"], list):
        raise ValueError("operations が配列ではない")
    return [_operation(number, raw) for number, raw in enumerate(data["operations"], start=1)]


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} は JSON の値ではない")


def _small_int(digits: str) -> int | None:
    """長い整数は値にしない(桁の多い整数の変換は ValueError になり、ほかの操作まで断ってしまう)。"""
    return int(digits) if len(digits) < 20 else None


def _operation(number: int, raw: object) -> Operation:
    operation_id = raw.get("id") if isinstance(raw, dict) else None
    if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
        raise ValueError(f"{number} 件目の id が、英数字と _ - の 64 字までの文字列ではない")
    kind = raw.get("kind")
    if not isinstance(kind, str) or not any(kind in kinds for kinds in _ACTIONS.values()):
        return Operation(operation_id, "", invalid="unknown_kind")
    target, event, text = raw.get("target"), raw.get("event"), raw.get("text")
    match = _TARGET.fullmatch(target) if isinstance(target, str) else None
    news = match is not None and match[1] == "news"
    comment = kind == "comment"
    fields = {"id", "kind", "target"} | ({"event"} if news else set())
    fields |= {"text"} if comment else set()
    if (
        match is None
        or news != (match[3] is not None)
        or kind not in _ACTIONS[match[1]]
        or (news and not isinstance(event, str))
        # 知らない項目を無視すると、相手は伝わったと思う。操作ごと断る
        or raw.keys() != fields
    ):
        return Operation(operation_id, kind, invalid="invalid")
    if comment:
        text, refused = _clean_text(text)
        if refused is not None:
            return Operation(operation_id, kind, invalid=refused)
    return Operation(operation_id, kind, target, event or "", text or "")


def _clean_text(raw: object) -> tuple[str, str | None]:
    """ひとことの、残す文と、断る理由。前後の空白を除き、改行を \\n にそろえる。"""
    if not isinstance(raw, str):
        return "", "invalid"
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    # 片方だけのサロゲートは UTF-8 にできず、DB に書けない。1 件で、残りの操作まで止まる
    if not has_visible_text(text) or any(
        unicodedata.category(c) in ("Cc", "Cs") and c not in "\n\t" for c in text
    ):
        return "", "invalid"
    text = text.strip()  # 制御文字の一部も空白として除くので、上の判定より後にする
    return ("", "too_long") if len(text) > TEXT_MAX_CHARS else (text, None)


def reader_apply(
    conn: sqlite3.Connection,
    config: Config,
    operations: list[Operation],
    *,
    now: datetime | None = None,
) -> dict:
    """操作を順に実行し、1 件ずつの結果を、受け取った順に返す。"""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    targets = [operation.target for operation in operations]
    unlisted = not_listed(conn, config, targets, now=moment)
    call = _Call(config, moment)
    return {
        "version": VERSION,
        "results": [
            _result(operation.id, _apply(conn, operation, unlisted, call))
            for operation in operations
        ],
    }


def _result(operation_id: str, refused: str | None) -> dict:
    return {
        "id": operation_id,
        "status": "accepted" if refused is None else "refused",
        "reason": refused,
    }


def _apply(
    conn: sqlite3.Connection, operation: Operation, unlisted: dict[str, str], call: _Call
) -> str | None:
    """1 件を実行して結果を残す。断ったなら、その理由を返す。

    同じ id の結果があれば、中身を見ずにそれを返す。無くて形が違う操作は、断るだけで残さない。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        done = conn.execute(
            "SELECT refused_reason FROM reader_operations WHERE operation_id = ?", (operation.id,)
        ).fetchone()
        if done is not None:
            refused = done["refused_reason"]
        elif operation.invalid is not None:
            refused = operation.invalid
        else:
            refused = unlisted.get(operation.target)
            if refused is None:
                target, *numbers = operation.target.split(":")
                action = _ACTIONS[target][operation.kind]
                refused = action(conn, [int(number) for number in numbers], operation, call)
            conn.execute(
                "INSERT INTO reader_operations (operation_id, kind, refused_reason)"
                " VALUES (?, ?, ?)",
                (operation.id, operation.kind, refused),
            )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return refused
