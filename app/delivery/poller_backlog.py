"""受信した操作のbacklog処理。"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime

from app.config import Config
from app.delivery.answer_worker import DigNowWorker
from app.delivery.poller_common import (
    _answer_best_effort,
    _digest_item_keyboard,
    _digest_item_message,
    _edit_markup_best_effort,
    _latest_reaction_code,
    _mark_processed_callback,
    _processed_callback_exists,
)
from app.delivery.surveys import (
    DIG_BACKLOG_OLD_BULK,
    BacklogButtons,
    backlog_keyboard,
    old_bulk_button,
    on_backlog,
    read_confirm_keyboard,
)
from app.delivery.telegram import (
    TelegramApi,
)
from app.dig import (
    DigInstruction,
    NowRequestOutcome,
    apply_instructions,
    dig_now_marked,
    dismiss_from_queue,
    now_requests_ahead,
    request_dig_now,
)
from app.dig_take import (
    dismissed_items,
    is_dismissed,
    is_read,
    mark_dismissed,
    mark_read,
    read_items,
)
from app.jst import JST
from app.withdrawals import is_withdrawn_item


def _record_read_confirm(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    arg: str,
    code: str,
    logger: logging.Logger,
    now: datetime,
) -> None:
    """読んだのまとめ確認の ✅ {id}・全部(GH#399。設計 04 §3)。followup_dig を記録する(mark_read)。

    押されたメッセージが、まとめ確認として owner の chat に送った 1 通(read_confirm_messages)で
    あることと、行のボタンならその 1 通に載せた item であることを確かめる。最新の記録の確認と
    記録は 1 つのトランザクションで行い、再配達・二重押しで同じ値を 2 回書かない。盤面は台帳の
    item の順で、今の記録から作り直す(読んだにしてある行に ✓)。
    """
    message = callback.get("message")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    ledger = (
        conn.execute(
            "SELECT item_ids FROM read_confirm_messages WHERE message_id = ?", (message_id,)
        ).fetchone()
        if type(message_id) is int and chat_id == config.telegram.owner_chat_id
        else None
    )
    item_ids = [int(item_id) for item_id in json.loads(ledger["item_ids"])] if ledger else []
    targets = item_ids if code == "a" else [int(arg)] if int(arg) in item_ids else []
    if not targets:
        logger.warning("まとめ確認と結び付かない読んだのボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ この確認には対応できません")
        return
    read = code != "u"
    day = now.astimezone(JST).date().isoformat()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            duplicate = _processed_callback_exists(conn, callback_id)
            written = (
                []
                if duplicate
                else [item_id for item_id in targets if mark_read(conn, item_id, read, day)]
            )
            if not duplicate:
                _mark_processed_callback(conn, callback_id, "read_confirm")
            now_read = read_items(conn, item_ids)
            # 不要にしてある item は、読んだを取り消しても一覧に戻らない(GH#403)
            dismissed = code == "u" and is_dismissed(conn, targets[0])
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(
            f"まとめ確認の読んだを記録できなかった: {type(e).__name__}: {e}",
            extra={"stage": "poll"},
        )
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    logger.info(
        "まとめ確認の読んだの再配達を省いた" if duplicate else "まとめ確認の読んだを記録した",
        extra={"stage": "poll", "extra": {"code": code, "written": len(written)}},
    )
    api.answer_callback_query(
        callback_id,
        text=(
            _read_confirm_duplicate_answer(code, targets, now_read)
            if duplicate
            else _read_confirm_answer(code, targets, written, dismissed=dismissed)
        ),
    )
    _edit_markup_best_effort(api, callback, read_confirm_keyboard(item_ids, now_read), logger)


def _read_confirm_answer(
    code: str, targets: list[int], written: list[int], *, dismissed: bool = False
) -> str:
    """まとめ確認のボタンの answer(GH#399)。

    dismissed = 取り消した item が不要にしてある(GH#403。一覧には戻らない)。
    """
    if code == "a":
        return (
            f"✅ {len(written)} 件を読んだにしました" if written else "✅ 全部読んだにしてあります"
        )
    item_id = targets[0]
    if code == "r":
        return (
            f"✅ {item_id} を読んだにしました(夜の一覧から外れます)"
            if written
            else f"✅ {item_id} は読んだにしてあります"
        )
    if not written:
        return f"↩️ {item_id} は読んだにしていません"
    if dismissed:
        return f"↩️ {item_id} の読んだを取り消しました(不要にしてあるので、一覧には載りません)"
    return f"↩️ {item_id} の読んだを取り消しました(夜の一覧に戻ります)"


def _read_confirm_duplicate_answer(code: str, targets: list[int], now_read: set[int]) -> str:
    if code == "a":
        count = sum(item_id in now_read for item_id in targets)
        return f"✅ 現在 {count} 件を読んだにしてあります"
    item_id = targets[0]
    return (
        f"✅ {item_id} は読んだにしてあります"
        if item_id in now_read
        else f"↩️ {item_id} は読んだにしていません"
    )


# 未消化一覧の行のボタンの callback_data(skip = p は GH#349、今すぐ = n は GH#388、読んだ = r|u と
# 不要 = x|y は GH#409。設計 04 §3)。盤面を作り直すときに、押されたメッセージのボタンから item id と
# ボタンの種類を読む
_BACKLOG_DATA_RE = re.compile(r"b:(\d+):([pnruxy])")
# ボタンの種類。読んだと不要は、押す前(r・x)と取り消し(u・y)を同じ種類として読む
_BACKLOG_KINDS = {"p": "p", "n": "n", "r": "r", "u": "r", "x": "x", "y": "x"}
# 一覧の行の読んだ・不要のボタンの code → 読んだ・不要にするか(False = 取り消す。GH#409)
_BACKLOG_READ_CODES = {"r": True, "u": False}
_BACKLOG_DISMISS_CODES = {"x": True, "y": False}


def _backlog_board(callback: dict) -> dict[int, set[str]]:
    """押された未消化一覧の 1 通のボタンから、行の item id → ボタンの種類(_BACKLOG_KINDS の値)。

    行の順(dict の挿入順)を保つ。読めないボタンは飛ばす。値は Telegram が送る押されたメッセージの
    盤面で、callback_data だけを信じないための照合と、盤面の作り直しに使う。
    """
    message = callback.get("message")
    markup = message.get("reply_markup") if isinstance(message, dict) else None
    rows = markup.get("inline_keyboard") if isinstance(markup, dict) else None
    kinds: dict[int, set[str]] = {}
    for buttons in rows if isinstance(rows, list) else []:
        for button in buttons if isinstance(buttons, list) else []:
            data = button.get("callback_data") if isinstance(button, dict) else None
            match = _BACKLOG_DATA_RE.fullmatch(data) if isinstance(data, str) else None
            if match is not None:
                kinds.setdefault(int(match.group(1)), set()).add(_BACKLOG_KINDS[match.group(2)])
    return kinds


def _is_backlog_message(conn: sqlite3.Connection, config: Config, callback: dict) -> bool:
    """押されたメッセージが owner の chat の未消化一覧(dig_backlog_messages)か。

    callback_data だけを信じない(深掘りカードのボタンと同じ)。前の夜の一覧も受け付ける。
    """
    message = callback.get("message")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    listed = type(message_id) is int and (
        conn.execute(
            "SELECT 1 FROM dig_backlog_messages WHERE message_id = ?", (message_id,)
        ).fetchone()
        is not None
    )
    return listed and chat_id == config.telegram.owner_chat_id


def _record_backlog_skip(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    item_id: int,
    logger: logging.Logger,
) -> None:
    """未消化一覧の「⏭️ {id} を外す」(GH#349。設計 06 §2)。リプライのパスと同じ関数でキューから外す。

    押されたメッセージが未消化一覧で、その 1 通の盤面にその行の skip のボタンがあることを確かめる
    (_pressed_backlog_row。GH#411 でボタンを上の行だけに付けたので、ボタンの無い行は受け付けない)。
    - queued: パスにする(apply_instructions。観点・requested_at は残り、受付の順序の印も
      リプライのパスと同じく残す。GH#235)。朝の生成中でも、done 化の compare-and-set が外れて
      パスが残る(app.deepdive)。今すぐの依頼も取り消す(GH#388)
    - passed(二重押し・再配達・リプライで外した後): もう一度パスにする。キューの状態は変わらず、
      印はリプライでパスし直したときと同じく今の時点に進む
    - done(掘り終えた): 書かない。キューから外す対象が無い(調べ直しを止めるのとは別の操作)
    - キューに無い: 書かない(予定の行はキューにあるので、偽造か壊れた data)
    外した後は、押したメッセージのボタンのうち外した item に ✓ を付けた盤面に差し替える。
    """
    if not _pressed_backlog_row(conn, config, callback, item_id, "p"):
        logger.warning("未消化一覧と結び付かない skip のボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ この一覧には対応できません")
        return
    log_extra = {"stage": "poll", "item_id": item_id}
    try:
        # 状態の確認と反映を 1 つのトランザクションにする(朝の done 化と競わない)
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT status FROM dig_queue WHERE item_id = ?", (item_id,)
            ).fetchone()
            status = row["status"] if row is not None else None
            if status in ("queued", "passed"):
                apply_instructions(conn, [DigInstruction(item_id, "pass")])
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(f"skip のボタンを反映できなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 外せませんでした。もう一度押してください")
        return
    if status is None:
        logger.warning("キューに無い item の skip のボタンを破棄", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ この番号は深掘りのキューにありません")
        return
    if status == "done":
        logger.info("掘り終えた item の skip のボタン(書かない)", extra=log_extra)
        api.answer_callback_query(callback_id, text=f"✅ {item_id} はもう掘り終えています")
        return
    if status == "passed":
        logger.info("外し済みの item の skip のボタン(二重押し・再配達)", extra=log_extra)
        api.answer_callback_query(callback_id, text=f"⏭️ {item_id} は外し済みです")
    else:
        logger.info("skip のボタンで深掘りのキューから外した", extra=log_extra)
        api.answer_callback_query(
            callback_id,
            text=f"⏭️ {item_id} を外しました(戻すときは一覧へ「{item_id} も」とリプライ)",
        )
    _refresh_backlog_board(conn, api, callback, logger)


def _pressed_backlog_row(
    conn: sqlite3.Connection, config: Config, callback: dict, item_id: int, kind: str
) -> bool:
    """押されたメッセージが未消化一覧で、その 1 通の盤面に、その item のその種類のボタンがあるか。

    callback_data の item id だけを信じず、一覧の 1 通に載せた行のボタンであることを確かめる
    (カードのボタンの _pressed_dig_card と同じ考え)。読んだ・不要(GH#409)に加え、今すぐ・外すも
    確かめる(GH#411。ボタンは上の行にだけ付けるので、ボタンの無い行は受け付けない)。盤面を
    読めないときも受け付けない(Telegram は押されたメッセージの盤面を必ず付けて送る)。
    """
    return _is_backlog_message(conn, config, callback) and kind in _backlog_board(callback).get(
        item_id, set()
    )


def _record_backlog_read(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    item_id: int,
    read: bool,
    logger: logging.Logger,
    now: datetime,
) -> None:
    """未消化一覧の「✅ {id} を読んだ」と、その取り消し(GH#409。設計 06 §2)。

    深掘りカードの ✅ 読んだと同じ記録(mark_read = followup_dig)。押されたメッセージが一覧で、
    その行のボタンであることを確かめる(_pressed_backlog_row)。最新の記録の確認と記録は 1 つの
    トランザクションで行い、再配達・二重押しで同じ値を 2 回書かない。answer は、押した前後で
    一覧(on_backlog)に載るかで言い分ける(_backlog_mark_answer)。押した後は盤面を差し替え、
    読んだに ✓ を付ける(押すと取り消す)。
    """
    if not _pressed_backlog_row(conn, config, callback, item_id, "r"):
        logger.warning("未消化一覧と結び付かない読んだのボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ この一覧には対応できません")
        return
    log_extra = {"stage": "poll", "item_id": item_id, "extra": {"read": read}}
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            listed_before = on_backlog(conn, item_id)
            duplicate = _processed_callback_exists(conn, callback_id)
            written = False
            if not duplicate:
                written = mark_read(conn, item_id, read, now.astimezone(JST).date().isoformat())
                _mark_processed_callback(conn, callback_id, "backlog_read")
            listed_after = on_backlog(conn, item_id)
            current_read = is_read(conn, item_id)
            # 不要にしてある item は、読んだを取り消しても一覧に戻らない(GH#403)
            dismissed = is_dismissed(conn, item_id)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(
            f"一覧の読んだのボタンを記録できなかった: {type(e).__name__}: {e}", extra=log_extra
        )
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    logger.info(
        "一覧の読んだのボタンの再配達を省いた"
        if duplicate
        else "一覧の読んだのボタンを記録した"
        if written
        else "一覧の読んだのボタン(記録済み。書かない)",
        extra=log_extra,
    )
    api.answer_callback_query(
        callback_id,
        text=_backlog_mark_answer(
            item_id,
            "read",
            current_read if duplicate else read,
            written,
            listed=(listed_before, listed_after),
            other_mark=dismissed,
        ),
    )
    _refresh_backlog_board(conn, api, callback, logger)


# 一覧の行の読んだ・不要のボタンの answer の語(GH#409)。(付けた, 記録済み, 取り消した, していない,
# 取り消してももう片方で一覧に載らないときの理由)
_BACKLOG_MARK_WORDS = {
    "read": (
        "✅ {id} を読んだにしました",
        "✅ {id} は読んだにしてあります",
        "↩️ {id} の読んだを取り消しました",
        "↩️ {id} は読んだにしていません",
        "不要にしてある",
    ),
    "dismiss": (
        "👎 {id} を不要にしました",
        "👎 {id} は不要にしてあります",
        "↩️ {id} の不要を取り消しました",
        "↩️ {id} は不要にしていません",
        "読んだにしてある",
    ),
}


def _backlog_mark_answer(
    item_id: int,
    kind: str,
    marked: bool,
    written: bool,
    *,
    listed: tuple[bool, bool],
    other_mark: bool,
    passed: bool = False,
) -> str:
    """一覧の行の ✅ 読んだ・👎 不要のボタンの answer(GH#409。文言は設計 04 §3)。

    listed = 押す前と後に、未消化 🔖 の一覧に載るか(on_backlog)。外れる・戻ると言うのは、実際に
    そうなるときだけ(予定の行だけで載った item は、🔖 もブックマークも無いので、どちらでもない)。
    other_mark = もう片方(読んだなら不要、不要なら読んだ)にしてある(取り消しても一覧に戻らない)。
    passed = 不要にしたとき、キューの item をパスにした(深掘りの予定も外した)。
    """
    done, kept, undone, not_marked, reason = _BACKLOG_MARK_WORDS[kind]
    before, after = listed
    plan = "深掘りの予定も外しました" if written else "深掘りの予定は外しました"
    if marked:
        notes = (["夜の一覧から外れます"] if written and before and not after else []) + (
            [plan] if passed else []
        )
        text = (done if written else kept).format(id=item_id)
        return text + (f"({'。'.join(notes)})" if notes else "")
    if not written:
        return not_marked.format(id=item_id)
    text = undone.format(id=item_id)
    if after and not before:
        return text + "(夜の一覧に戻ります)"
    if other_mark:
        return text + f"({reason}ので、一覧には載りません)"
    return text


def _record_backlog_dismiss(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    item_id: int,
    dismissed: bool,
    logger: logging.Logger,
) -> None:
    """未消化一覧の「👎 {id} は不要」と、その取り消し(GH#409。設計 06 §2)。

    深掘りカードの 👎 不要と同じ台帳 dig_dismissals に書く(カードの列は NULL = 一覧の行から。
    カードの無い記事もある。migration 033)。反応(signals)には書かない。押されたメッセージが一覧で、
    その行のボタンであることを確かめる(_pressed_backlog_row)。今の状態の確認と記録は 1 つの
    トランザクションで行い、再配達・二重押しで 2 回書かない。不要にするとき、キューに積んである
    (queued)item はパスにして明朝の予定から外し、ほかの状態でも受付の順序の印を進める
    (dismiss_from_queue。カードの 👎 不要と同じ)。取り消してもパスと印は戻さない。押した後は
    盤面を差し替え、不要に ✓ を付ける(押すと取り消す)。
    """
    if not _pressed_backlog_row(conn, config, callback, item_id, "x"):
        logger.warning("未消化一覧と結び付かない不要のボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ この一覧には対応できません")
        return
    log_extra = {"stage": "poll", "item_id": item_id, "extra": {"dismissed": dismissed}}
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            listed_before = on_backlog(conn, item_id)
            duplicate = _processed_callback_exists(conn, callback_id)
            written = False
            passed = False
            if not duplicate:
                written = mark_dismissed(conn, item_id, None, dismissed)
                passed = dismissed and dismiss_from_queue(conn, item_id)
                _mark_processed_callback(conn, callback_id, "backlog_dismiss")
            listed_after = on_backlog(conn, item_id)
            read = is_read(conn, item_id)
            current_dismissed = is_dismissed(conn, item_id)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(
            f"一覧の不要のボタンを記録できなかった: {type(e).__name__}: {e}", extra=log_extra
        )
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    logger.info(
        "一覧の不要のボタンの再配達を省いた"
        if duplicate
        else "一覧の不要のボタンを記録した"
        if written
        else "一覧の不要のボタン(記録済み。書かない)",
        extra={**log_extra, "extra": {"dismissed": dismissed, "passed": passed}},
    )
    api.answer_callback_query(
        callback_id,
        text=_backlog_mark_answer(
            item_id,
            "dismiss",
            current_dismissed if duplicate else dismissed,
            written,
            listed=(listed_before, listed_after),
            other_mark=read,
            passed=passed,
        ),
    )
    _refresh_backlog_board(conn, api, callback, logger)


def _old_item_ids(conn: sqlite3.Connection, callback: dict) -> list[int]:
    """押された一覧の 1 通に載せた古い記事の枠の item(台帳 dig_backlog_messages.old_item_ids)。"""
    message = callback.get("message")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    if type(message_id) is not int:
        return []
    row = conn.execute(
        "SELECT old_item_ids FROM dig_backlog_messages WHERE message_id = ?", (message_id,)
    ).fetchone()
    try:
        ids = json.loads(row["old_item_ids"]) if row is not None and row["old_item_ids"] else []
    except ValueError:
        return []
    return [i for i in ids if type(i) is int] if isinstance(ids, list) else []


def _has_old_bulk(callback: dict) -> bool:
    """押された 1 通の盤面に、古い記事の「まとめて不要」のボタンがあるか(GH#449)。"""
    message = callback.get("message")
    markup = message.get("reply_markup") if isinstance(message, dict) else None
    rows = markup.get("inline_keyboard") if isinstance(markup, dict) else None
    return any(
        isinstance(button, dict) and button.get("callback_data") == DIG_BACKLOG_OLD_BULK
        for buttons in (rows if isinstance(rows, list) else [])
        for button in (buttons if isinstance(buttons, list) else [])
    )


def _record_backlog_old_bulk(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    logger: logging.Logger,
) -> None:
    """古い記事の枠の「👎 古い記事 N 件をまとめて不要」(GH#449。設計 06 §2)。

    押されたメッセージが未消化一覧で、その 1 通の盤面にこのボタンがあり、台帳にその 1 通の古い
    記事(old_item_ids)があることを確かめる。対象は、その 1 通に載せた古い記事のうち、まだ不要にも
    読んだにもしていない記事だけ(行の 👎 不要と同じ mark_dismissed と dismiss_from_queue。記録は
    1 つのトランザクション)。再配達・二重押しで同じ記事を 2 回書かない。押した後は盤面を作り直す。
    """
    item_ids = _old_item_ids(conn, callback)
    if not (_is_backlog_message(conn, config, callback) and _has_old_bulk(callback) and item_ids):
        logger.warning(
            "未消化一覧と結び付かないまとめて不要のボタンを破棄", extra={"stage": "poll"}
        )
        api.answer_callback_query(callback_id, text="⚠️ この一覧には対応できません")
        return
    log_extra = {"stage": "poll", "extra": {"items": len(item_ids)}}
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            duplicate = _processed_callback_exists(conn, callback_id)
            written = 0
            if not duplicate:
                for item_id in item_ids:
                    if is_read(conn, item_id) or item_id in dismissed_items(conn, [item_id]):
                        continue
                    if mark_dismissed(conn, item_id, None, True):
                        dismiss_from_queue(conn, item_id)
                        written += 1
                _mark_processed_callback(conn, callback_id, "backlog_old_bulk")
            current_dismissed_count = len(dismissed_items(conn, item_ids))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(
            f"古い記事のまとめて不要を記録できなかった: {type(e).__name__}: {e}", extra=log_extra
        )
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    logger.info(
        "古い記事のまとめて不要の再配達を省いた"
        if duplicate
        else "古い記事のまとめて不要を記録した",
        extra={**log_extra, "extra": {"written": written}},
    )
    api.answer_callback_query(
        callback_id,
        text=(
            f"👎 古い記事のうち {current_dismissed_count} 件を不要にしてあります"
            if duplicate
            else f"👎 古い記事 {written} 件を不要にしました(夜の一覧に載りません)"
            if written
            else "👎 古い記事はどれも不要か読んだにしてあります"
        ),
    )
    _refresh_backlog_board(conn, api, callback, logger)


# 今すぐのボタンの answer(GH#388。設計 04 §3)
_NOW_ANSWERS: dict[NowRequestOutcome, str] = {
    "accepted": "⚡ {item_id} を今すぐ掘ります。数分でカードが届きます",
    "duplicate": "⚡ {item_id} は受け付け済みです",
    "pending": "⚡ {item_id} は受け付け済みです(数分でカードが届きます)",
    "running": "⚡ {item_id} は作成中です",
    "done": "✅ {item_id} はもう掘り終えています",
    # ノートを保存できていないときと、保存できてカードの送信だけが済んでいないときの両方がある
    "unsent": "⚡ {item_id} は作り終えています。ノートの保存かカードの送信がまだ済んでいません。"
    "済みしだいカードが届きます",
    "dug_today": "🗓 {item_id} は今日もう掘りました(掘り直しは明日以降)",
    "no_body": "⚠️ {item_id} は本文が無いため掘れません",
    "no_item": "⚠️ この番号の記事が見つかりません",
    "withdrawn": "⚠️ {item_id} は取り下げた記事のため掘れません",
}
_NOW_KICK = frozenset({"accepted", "unsent"})  # dig-now を起動する答え
# 断った。依頼は残らない
_NOW_REFUSED = frozenset({"dug_today", "no_body", "no_item", "withdrawn"})
# 前に待っている依頼があるときの answer(GH#396)。今すぐの深掘りは 1 件ずつ順に作るので、後ろの
# 依頼は前の件の分だけ待つ。前の件が無いときは _NOW_ANSWERS のまま
_NOW_QUEUED_ANSWERS: dict[NowRequestOutcome, str] = {
    "accepted": "⚡ {item_id} を受け付けました。前に {ahead} 件あり、順番に作ります"
    "({minutes} 分ほどで届きます)",
    "pending": "⚡ {item_id} は受け付け済みです(前に {ahead} 件。{minutes} 分ほどで届きます)",
}
# 届く目安の 1 件あたりの分。2026-11 の実測は 1 件 2〜4 分(下書き・別の AI のレビュー・直し)で、
# その上側に置く(目安を短く言って待たせるより、早く届く方がよい)
_NOW_MINUTES_PER_REQUEST = 4


def _now_answer(outcome: NowRequestOutcome, item_id: int, ahead: int) -> str:
    """今すぐのボタンの answer。前に待っている依頼があれば、その数と届く目安を添える(GH#396)。"""
    queued = _NOW_QUEUED_ANSWERS.get(outcome)
    if ahead > 0 and queued is not None:
        minutes = (ahead + 1) * _NOW_MINUTES_PER_REQUEST
        return queued.format(item_id=item_id, ahead=ahead, minutes=minutes)
    return _NOW_ANSWERS[outcome].format(item_id=item_id)


def _record_backlog_now(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    item_id: int,
    logger: logging.Logger,
    now: datetime,
    dig_now_worker: DigNowWorker | None,
) -> None:
    """未消化一覧の「⚡ {id} を今すぐ」(GH#388。設計 06 §2〜3)。今すぐの依頼を台帳に積む。

    押されたメッセージが未消化一覧で、その 1 通の盤面にその行の今すぐのボタンがあることを確かめる
    (_pressed_backlog_row。GH#411)。受け付けは _accept_dig_now(朝の digest の記事のボタンと
    共通)。押した後は盤面を差し替え、今すぐに ✓ を付ける。
    """
    if not _pressed_backlog_row(conn, config, callback, item_id, "n"):
        logger.warning("未消化一覧と結び付かない今すぐのボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ この一覧には対応できません")
        return
    if _accept_dig_now(
        conn, config, api, callback_id, item_id, logger, now, dig_now_worker, from_backlog=True
    ):
        _refresh_backlog_board(conn, api, callback, logger)


def _record_digest_now(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    item_id: int,
    logger: logging.Logger,
    now: datetime,
    dig_now_worker: DigNowWorker | None,
) -> None:
    """朝の digest の記事の「⚡ 今すぐ深掘り」(GH#388。設計 06 §2〜3)。今すぐの依頼を台帳に積む。

    押されたメッセージが、その記事として送った digest のメッセージ(digest_messages。置換の前の
    世代も含む)で owner の chat にあることを確かめる(callback_data だけを信じない)。受け付けは
    未消化一覧のボタンと共通(_accept_dig_now)。未消化一覧への操作ではないので、受付の順序の印
    (GH#235)は付けない。押した後は、記事の反応の ✓ を残したまま今すぐに ✓ を付ける。
    """
    if _digest_item_message(conn, config, callback, item_id) is None:
        logger.warning("digest の記事と結び付かない今すぐのボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ この記事には対応できません")
        return
    if _accept_dig_now(
        conn, config, api, callback_id, item_id, logger, now, dig_now_worker, from_backlog=False
    ):
        _edit_markup_best_effort(
            api,
            callback,
            _digest_item_keyboard(
                conn, callback, item_id, selected=_latest_reaction_code(conn, item_id)
            ),
            logger,
        )


def _accept_dig_now(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback_id: str,
    item_id: int,
    logger: logging.Logger,
    now: datetime,
    dig_now_worker: DigNowWorker | None,
    *,
    from_backlog: bool,
) -> bool:
    """今すぐの依頼を受け付けて答える(GH#388)。盤面を差し替えてよければ True。

    状態の確認と反映は 1 つのトランザクションで行い(app.dig.request_dig_now)、受け付けたときと、
    作り終えてカードを送れていないとき(GH#730)だけ `intel dig-now` を起動する。二重押し・
    再配達は受け付け済みとして答え、2 回は作らない
    (再配達は callback の id で見分け、依頼を閉じた後に届いても受け付け直さない)。深掘りの段が
    止まっている設定(`[dig].daily_cap = 0`)では受け付けない(ボタンも付かないので、前の
    メッセージのボタン)。DB に書けなかったときは警告で答え、押し直してもらう。
    """
    log_extra = {"stage": "poll", "item_id": item_id}
    if config.dig.daily_cap <= 0:
        api.answer_callback_query(callback_id, text="深掘りをしない設定です")
        return False
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            today = now.astimezone(JST).date().isoformat()
            outcome = request_dig_now(
                conn, config, item_id, today, callback_id, from_backlog=from_backlog
            )
            # 受け付けと同じトランザクションで数える(数えた後に前の件が増減しない)
            ahead = now_requests_ahead(conn, item_id) if outcome in _NOW_QUEUED_ANSWERS else 0
            withdrawn = is_withdrawn_item(conn, item_id)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(f"今すぐのボタンを記帳できなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 受け付けに失敗、もう一度押してください")
        return False
    if outcome == "no_item":
        logger.warning("item の無い今すぐのボタンを破棄", extra=log_extra)
    else:
        logger.info(f"今すぐのボタン: {outcome}", extra=log_extra)
    if outcome in _NOW_KICK and dig_now_worker is not None:
        dig_now_worker.kick(logger)  # 答えが期限切れで失敗しても起動する(GH#730)
    answer = _now_answer(outcome, item_id, ahead)
    if outcome in _NOW_REFUSED:
        # 依頼が残らないので、応答に失敗したら、処理できなかった操作として後で知らせる
        api.answer_callback_query(callback_id, text=answer)
    else:
        _answer_best_effort(api, callback_id, answer, logger, log_extra)
    return not withdrawn  # 盤面を差し替えられない失敗で、もう一度押すよう知らせない


def _refresh_backlog_board(
    conn: sqlite3.Connection, api: TelegramApi, callback: dict, logger: logging.Logger
) -> None:
    """押された未消化一覧の 1 通のボタンを、今の状態の ✓ を付けて差し替える(GH#349・GH#388・
    GH#409)。

    その 1 通にどの行を載せたかは台帳に残していないので、押されたメッセージのボタン
    (callback の message.reply_markup)から item id とボタンの種類だけを読み、盤面は自前で作り直す
    (Telegram の値の文言は使わない)。✓ はキューと記録の今の状態で付けるので(外した = passed、
    今すぐ = 依頼を受け付けた・掘り終えた、読んだ = 最新の followup_dig が yes、不要 = 台帳
    dig_dismissals に行がある)、同じ 1 通の前に押したボタンの ✓ も残る。カードやまとめ確認で
    読んだ・不要にした記事も、この 1 通を差し替えるときに ✓ が付く。本文の印(🗓 明朝)は
    書き換えない。読めなければ差し替えない。
    """
    kinds = _backlog_board(callback)
    if not kinds:
        logger.warning("一覧のボタンを読めないため盤面の差し替えを skip", extra={"stage": "poll"})
        return
    item_ids = list(kinds)
    placeholders = ", ".join("?" for _ in item_ids)
    passed = {
        row["item_id"]
        for row in conn.execute(
            "SELECT item_id FROM dig_queue "
            f"WHERE status = 'passed' AND item_id IN ({placeholders})",
            item_ids,
        )
    }
    board = [
        BacklogButtons(
            item_id, now="n" in found, skip="p" in found, read="r" in found, dismiss="x" in found
        )
        for item_id, found in kinds.items()
    ]
    keyboard = backlog_keyboard(
        board,
        passed=passed,
        now_marked=dig_now_marked(conn, item_ids),
        read=read_items(conn, item_ids),
        dismissed=dismissed_items(conn, item_ids),
    )
    # 古い記事の「まとめて不要」は、押した 1 通にあれば最後の段に残す(GH#449)
    old_ids = _old_item_ids(conn, callback) if _has_old_bulk(callback) else []
    if old_ids:
        handled = read_items(conn, old_ids) | dismissed_items(conn, old_ids)
        keyboard["inline_keyboard"].append(
            [old_bulk_button(len(old_ids), done=all(i in handled for i in old_ids))]
        )
    _edit_markup_best_effort(api, callback, keyboard, logger)
