"""受信した操作のfocus処理。"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

from app.config import Config
from app.delivery.answer_worker import DigNowWorker
from app.delivery.poller_common import _answer_best_effort, _edit_markup_best_effort
from app.delivery.surveys import (
    focus_x_keyboard,
)
from app.delivery.telegram import (
    TelegramApi,
    dismissed_topic_ids,
    header_keyboard,
)
from app.investigate_ledger import RequestOutcome, investigated_indexes, request_investigation
from app.models import FOCUS_MAX_TOPICS, NEWS_MAX_EVENTS, parse_focus_json, parse_news_json

# 出来事の調査のボタンの答え(GH#415 の 4 本目)。固定の文言と番号だけ(外部由来の見出しを入れない)
_INVESTIGATE_ANSWERS: dict[RequestOutcome, str] = {
    "accepted": "🔎 {n} 件目を調べます。数分でカードが届きます",
    "requested": "🔎 {n} 件目は受け付け済みです。順番に調べます",
    "running": "🔎 {n} 件目はいま調べています",
    "unsent": "🔎 {n} 件目は調べ終えています。カードを送り直します",
    "done": "🔎 {n} 件目は調べ終えています(カードを送りました)",
    "no_sources": "⚠️ {n} 件目には材料の記事がありません",
    "withdrawn": "⚠️ {n} 件目は、取り下げた記事か調査のため調べられません",
    "repeated": "🔎 {n} 件目は受け付け済みです",
    "failed": "⚠️ {n} 件目は調べられませんでした。もう一度押してください",
}
_INVESTIGATE_KICK = frozenset({"accepted", "unsent"})  # dig-now を起動する答え


def _record_investigation(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    digest_id: int,
    number: int,
    logger: logging.Logger,
    dig_now_worker: DigNowWorker | None,
) -> None:
    """ヘッダの「🔎 N」(GH#415 の 4 本目。設計 06 §9)。出来事の調査の依頼を台帳に積む。

    押されたメッセージが、その digest のヘッダとしてボタンを付けて送ったメッセージ(digest_messages。
    置換の前の世代も含む)で owner の chat にあることを確かめ、そのメッセージを送ったときの写し
    (news_json)の N 件目を調べる(callback_data だけを信じない。--force で trend_json が変わっても、
    押したメッセージに載っていた出来事を調べる)。状態の確認と反映は 1 つのトランザクションで行い、
    受け付けたとき(と、作り終えて送れていないとき)だけ `intel dig-now` を起動する。同じ callback の
    再配達は受け付け直さない。押した後は、調べた・受け付けた出来事のボタンに ✓ を付ける。
    """
    message = callback.get("message")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    row = (
        conn.execute(
            "SELECT id, news_json, focus_json FROM digest_messages WHERE message_id = ? "
            "AND digest_id = ? AND item_id IS NULL AND news_json IS NOT NULL",
            (message_id, digest_id),
        ).fetchone()
        if type(message_id) is int
        else None
    )
    entries = (parse_news_json(row["news_json"]) or []) if row is not None else []
    if chat_id != config.telegram.owner_chat_id or not 1 <= number <= min(
        len(entries), NEWS_MAX_EVENTS
    ):
        logger.warning("ヘッダの出来事と結び付かない調査のボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ この出来事には対応できません")
        return
    if config.dig.daily_cap <= 0:
        api.answer_callback_query(callback_id, text="深掘りをしない設定です")
        return
    log_extra = {"stage": "poll", "extra": {"digest_id": digest_id, "event": number}}
    generation_key = f"header:{row['id']}"
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            outcome = request_investigation(
                conn,
                digest_id,
                generation_key,
                number,
                entries[number - 1],
                callback_id=callback_id,
            )
            marked = investigated_indexes(conn, digest_id, generation_key)
            focus_entries = parse_focus_json(row["focus_json"]) or []
            dismissed = dismissed_topic_ids(conn, focus_entries)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(f"調査のボタンを記帳できなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 受け付けに失敗、もう一度押してください")
        return
    logger.info(f"調査のボタン: {outcome}", extra=log_extra)
    if outcome in _INVESTIGATE_KICK and dig_now_worker is not None:
        dig_now_worker.kick(logger)  # 答えが期限切れで失敗しても起動する(GH#730)
    answer = _INVESTIGATE_ANSWERS[outcome].format(n=number)
    if outcome == "repeated":  # 応答や盤面の失敗で、もう一度押すよう知らせない
        _answer_best_effort(api, callback_id, answer, logger, log_extra)
        return
    api.answer_callback_query(callback_id, text=answer)
    if outcome == "withdrawn":
        return
    # 今の重点のボタン(GH#433)を消さないよう、盤面は両方のボタンで作り直す
    keyboard = header_keyboard(
        digest_id, entries, focus_entries, marked=marked, dismissed=dismissed
    )
    if keyboard is not None:
        _edit_markup_best_effort(api, callback, keyboard, logger)


# 今の重点のボタンの答え(GH#433 の 3 本目)。固定の文言だけ(外部の本文から作った話題の名前を入れない)
_FOCUS_ANSWERS = {
    "dismissed": "🎯 外しました。重みが上がっても戻しません",
    "restored": "↩️ 戻しました。次の朝から重みで決めます",
}
_FOCUS_ALREADY = {True: "🎯 外し済みです", False: "↩️ 外していません"}


def _record_focus_toggle(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    digest_id: int,
    number: int,
    *,
    dismiss: bool,
    logger: logging.Logger,
    now: datetime,
) -> None:
    """ヘッダの「🎯 外す」「↩️ 戻す」(GH#433 の 3 本目。設計 03 §4.1・04 §3)。

    押されたメッセージが、その digest のヘッダとしてボタンを付けて送ったメッセージ(digest_messages。
    置換の前の世代も含む)で owner の chat にあることを確かめ、そのメッセージを送ったときの写し
    (focus_json)の N 番目の話題を外す・戻す(callback_data だけを信じない)。外すと戻すは別の
    callback なので、同じ callback が再配達されても状態は変わらない(済みと答える)。押した後は、
    出来事の調査のボタンを残したまま、盤面を作り直す。
    """
    from app.focus import dismiss_topic, restore_topic

    message = callback.get("message")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    row = (
        conn.execute(
            "SELECT id, news_json, focus_json FROM digest_messages WHERE message_id = ? "
            "AND digest_id = ? AND item_id IS NULL AND focus_json IS NOT NULL",
            (message_id, digest_id),
        ).fetchone()
        if type(message_id) is int
        else None
    )
    entries = (parse_focus_json(row["focus_json"]) or []) if row is not None else []
    if chat_id != config.telegram.owner_chat_id or not 1 <= number <= min(
        len(entries), FOCUS_MAX_TOPICS
    ):
        logger.warning("ヘッダの今の重点と結び付かないボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ この話題には対応できません")
        return
    topic_id = entries[number - 1].topic_id
    log_extra = {"stage": "poll", "extra": {"digest_id": digest_id, "topic_id": topic_id}}
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            outcome = (
                dismiss_topic(conn, topic_id, now) if dismiss else restore_topic(conn, topic_id)
            )
            dismissed = dismissed_topic_ids(conn, entries)
            news_entries = parse_news_json(row["news_json"]) or []
            marked = (
                investigated_indexes(conn, digest_id, f"header:{row['id']}")
                if news_entries
                else set()
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(
            f"今の重点のボタンを記帳できなかった: {type(e).__name__}: {e}", extra=log_extra
        )
        api.answer_callback_query(callback_id, text="⚠️ 受け付けに失敗、もう一度押してください")
        return
    logger.info(f"今の重点のボタン: {outcome}", extra=log_extra)
    if outcome == "missing":
        api.answer_callback_query(callback_id, text="⚠️ この話題には対応できません")
        return
    api.answer_callback_query(
        callback_id,
        text=_FOCUS_ALREADY[dismiss] if outcome == "already" else _FOCUS_ANSWERS[outcome],
    )
    # 出来事の調査のボタンは、深掘りの段が動いているときに付けたもの(写しがあるときだけ)を残す
    keyboard = header_keyboard(digest_id, news_entries, entries, marked=marked, dismissed=dismissed)
    if keyboard is not None:
        _edit_markup_best_effort(api, callback, keyboard, logger)


# X の検索の枠の案のボタンの答え(GH#433 の 6 本目)。固定の文言と番号だけ(話題の名前と検索の文は
# 入れない)
_FOCUS_X_ANSWERS = {
    "approved": "🔍 {slot} 本目を入れ替えました。次の朝の検索から使います",
    "declined": "入れないことにしました。この重点の間はもう聞きません",
    "reverted": "↩️ 元の枠に戻しました。次の朝の検索から元に戻ります",
    "expired": "この話題はもう今の重点から外れています。入れ替えません",
    "not_approved": "↩️ 入れ替えていません",
    "no_slot": "⚠️ その番号の枠がありません",
    "slots_changed": "⚠️ 案を送った後に枠の設定が変わりました。今の枠で案を送り直します",
    "missing": "⚠️ この案には対応できません",
}
_FOCUS_X_ALREADY = {
    "approved": "🔍 {slot} 本目と入れ替え中です。戻すときは「↩️ 元に戻す」を押してください",
    "declined": "入れないことにしてあります",
    "reverted": "↩️ 元に戻してあります",
}
_FOCUS_X_CLOSED = {
    "approved": "🔍 {slot} 本目と入れ替え中です。戻すときは「↩️ 元に戻す」を押してください",
    "declined": "入れないことにしてあります",
    "expired": "この話題はもう今の重点から外れています。入れ替えません",
    "reverted": "↩️ 元に戻してあります。この重点の間は入れ替えません",
}


def _record_focus_x(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    proposal_id: int,
    code: str,
    logger: logging.Logger,
    *,
    now: datetime,
) -> None:
    """X の検索の枠を入れ替える案のボタン(GH#433 の 6 本目。設計 03 §4.1・04 §3)。

    押されたメッセージが、その案として送ったメッセージ(focus_x_slots.message_id)で owner の chat に
    あることを確かめてから記録する(callback_data の番号だけを信じない)。確認と記録は 1 つの
    トランザクション(app.focus_x.decide)。押した後は、今の状態のボタンに差し替える。
    """
    from app.focus_x import decide

    message = callback.get("message")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    log_extra = {"stage": "poll", "extra": {"proposal_id": proposal_id}}
    if chat_id != config.telegram.owner_chat_id or type(message_id) is not int:
        logger.warning("X の検索の枠の案と結び付かないボタンを破棄", extra=log_extra)
        api.answer_callback_query(callback_id, text=_FOCUS_X_ANSWERS["missing"])
        return
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            outcome, row = decide(conn, config, proposal_id, message_id, code, now)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(
            f"X の検索の枠の案を記帳できなかった: {type(e).__name__}: {e}", extra=log_extra
        )
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    logger.info(f"X の検索の枠の案: {outcome}", extra=log_extra)
    if row is None:
        logger.warning("X の検索の枠の案と結び付かないボタンを破棄", extra=log_extra)
        api.answer_callback_query(callback_id, text=_FOCUS_X_ANSWERS["missing"])
        return
    status = row["status"]
    if outcome == "already":
        text = _FOCUS_X_ALREADY[status]
    elif outcome == "closed":
        text = _FOCUS_X_CLOSED[status]
    else:
        text = _FOCUS_X_ANSWERS[outcome]
    api.answer_callback_query(callback_id, text=text.format(slot=row["slot"]))
    if outcome in ("no_slot", "not_approved", "slots_changed"):
        return
    _edit_markup_best_effort(
        api,
        callback,
        focus_x_keyboard(proposal_id, len(config.x_search.slots), status=status, slot=row["slot"]),
        logger,
    )
