"""受信した操作のdig_cards処理。"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

from app.config import Config
from app.delivery.answer_worker import AnswerWorker
from app.delivery.poller_common import (
    _edit_markup_best_effort,
    _mark_processed_callback,
    _processed_callback_exists,
)
from app.delivery.telegram import (
    TelegramApi,
    dig_card_keyboard,
)
from app.dig import (
    dismiss_from_queue,
)
from app.dig_answer import (
    enqueue_request,
    questions_on,
    start_discussion,
)
from app.dig_take import (
    is_dismissed,
    is_read,
    mark_dismissed,
    mark_read,
)
from app.jst import JST

# 深掘りカードのボタン(GH#141)の code → 台帳の request と、受け付けたときの知らせ
_DIG_REQUESTS = {
    "s": ("summary", "📝 要約を作っています(数分かかることがあります)"),
    "m": ("more", "📖 詳しい説明を作っています(数分かかることがあります)"),
}


def _record_dig_request(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    dig_result_id: int,
    code: str,
    logger: logging.Logger,
    now: datetime,
    answer_worker: AnswerWorker | None,
) -> None:
    """深掘りカードの 📝 要約・📖 詳しく(GH#141)。依頼を台帳に積み、返事は `intel answer` が
    カードへのリプライで送る(質問と同じ流れ・同じ 1 日の上限)。新しいカードには要約を付けない
    (GH#403)が、既に送ったカードの要約のボタンは今までどおり受け付ける。

    押されたメッセージが、そのカードとして送ったメッセージであることを確かめる(callback_data
    だけを信じない)。同じカードの同じボタンは 1 回だけ受け付ける(再配達・二重押し)。
    """
    request, accepted_text = _DIG_REQUESTS[code]
    card = _pressed_dig_card(conn, config, callback, dig_result_id)
    if card is None:
        logger.warning("カードと結び付かない深掘りのボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ このカードには対応できません")
        return
    log_extra = {"stage": "poll", "item_id": card["item_id"], "extra": {"request": request}}
    cap = config.dig.answer_daily_cap
    if cap <= 0:
        api.answer_callback_query(callback_id, text="返事をしない設定です")
        return
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            requested = conn.execute(
                "SELECT 1 FROM dig_questions WHERE dig_result_id = ? AND request = ?",
                (dig_result_id, request),
            ).fetchone()
            today = now.astimezone(JST).date().isoformat()
            if requested is None and questions_on(conn, today) >= cap:
                conn.execute("ROLLBACK")
                logger.warning(f"質問の上限({cap} 件/日)に達したため受け付けない", extra=log_extra)
                api.answer_callback_query(
                    callback_id, text=f"今日の返事の上限({cap} 件)に達しました"
                )
                return
            accepted = requested is None and enqueue_request(conn, dig_result_id, request)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(f"深掘りのボタンを記帳できなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 受け付けに失敗、もう一度")
        return
    if not accepted:
        logger.info("受け付け済みの深掘りのボタン(再配達・二重押し)", extra=log_extra)
        api.answer_callback_query(callback_id, text="受け付け済みです(返事は届いているか作成中)")
        return
    logger.info("深掘りのボタンを受け付けた", extra=log_extra)
    api.answer_callback_query(callback_id, text=accepted_text)
    if answer_worker is not None:
        answer_worker.kick(logger)


def _pressed_dig_card(
    conn: sqlite3.Connection, config: Config, callback: dict, dig_result_id: int
) -> sqlite3.Row | None:
    """押されたメッセージが、その深掘りカードとして owner の chat に送ったメッセージなら、その行。

    callback_data だけを信じない(GH#141)。行は item_id と、盤面を作り直すための canonical_url。
    """
    message = callback.get("message")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    if chat_id != config.telegram.owner_chat_id:
        return None
    return conn.execute(
        "SELECT r.item_id, i.canonical_url FROM dig_results r "
        "JOIN items i ON i.id = r.item_id WHERE r.id = ? AND r.message_id = ?",
        (dig_result_id, message_id if type(message_id) is int else None),
    ).fetchone()


# 深掘りカードの「💬 話す」(GH#407)の answer。開いた / もう開いている
_DIG_DISCUSS_ANSWERS = {
    True: (
        "💬 議論を始めました。カードか返事にリプライしてください。"
        "終えるときは「まとめて」と送ってください"
    ),
    False: "💬 議論中です。リプライで続け、終えるときは「まとめて」と送ってください",
}


def _record_dig_discuss(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    dig_result_id: int,
    logger: logging.Logger,
) -> None:
    """深掘りカードの「💬 話す」(GH#407)。そのカードで議論を開く(返事はまだ作らない)。

    新しいカードには付けない(GH#706)。既に送ったカードのボタンを今までどおり受け付ける。

    押されたメッセージがそのカードであることを確かめる(読んだのボタンと同じ)。1 枚のカードで
    同時に開く議論は 1 つ(再配達・二重押しで 2 つ開かない)。返事をしない設定では開かない
    (議論の返事を作れないため)。開いた後のカードと返事へのリプライは、議論の一手になる
    (_handle_dig_card_reply)。盤面は変えない(議論は「まとめて」を受け付けた poller が閉じるが、
    まとめを作れなかったときに開き直すのは別のプロセスの `intel answer` なので、ボタンの表示を
    議論の状態に合わせて保てないため)。
    """
    card = _pressed_dig_card(conn, config, callback, dig_result_id)
    if card is None:
        logger.warning("カードと結び付かない話すのボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ このカードには対応できません")
        return
    log_extra = {"stage": "poll", "item_id": card["item_id"]}
    if config.dig.answer_daily_cap <= 0:
        api.answer_callback_query(callback_id, text="返事をしない設定です")
        return
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            started = start_discussion(conn, dig_result_id)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(f"議論を開けなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    logger.info("議論を開いた" if started else "議論は開いている(書かない)", extra=log_extra)
    api.answer_callback_query(callback_id, text=_DIG_DISCUSS_ANSWERS[started])


# 深掘りカードの読んだのボタン(GH#398)の code → 読んだにするか(False = 取り消す)
_DIG_READ_CODES = {"r": True, "u": False}
# 読んだのボタンの answer。(読んだにするか, 書いたか) で決める
_DIG_READ_ANSWERS = {
    (True, True): "✅ 読んだにしました(夜の一覧から外れます)",
    (True, False): "✅ 読んだにしてあります",
    (False, True): "↩️ 読んだを取り消しました(夜の一覧に戻ります)",
    (False, False): "↩️ 読んだにはしていません",
}
# 読んだを取り消しても、不要にしてある item は一覧に戻らない(GH#403)
_DIG_READ_UNDO_DISMISSED = "↩️ 読んだを取り消しました(不要にしてあるので、一覧には載りません)"


def _record_dig_read(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    dig_result_id: int,
    read: bool,
    logger: logging.Logger,
    now: datetime,
) -> None:
    """深掘りカードの ✅ 読んだ・↩️ 読んだを取り消す(GH#398)。followup_dig を記録する。

    押されたメッセージがそのカードであることを確かめる(📝 要約・📖 詳しく と同じ)。最新の記録の
    確認と記録は 1 つのトランザクションで行い(mark_read)、再配達・二重押しで同じ値を 2 回
    書かない。盤面は押した後の状態のボタンに差し替える(読んだ ⇄ 取り消す。不要にしてある
    item には ↩️ 不要を取り消すも付ける。GH#706)。
    """
    card = _pressed_dig_card(conn, config, callback, dig_result_id)
    if card is None:
        logger.warning("カードと結び付かない読んだのボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ このカードには対応できません")
        return
    log_extra = {"stage": "poll", "item_id": card["item_id"], "extra": {"read": read}}
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            duplicate = _processed_callback_exists(conn, callback_id)
            written = False
            if not duplicate:
                written = mark_read(
                    conn, card["item_id"], read, now.astimezone(JST).date().isoformat()
                )
                _mark_processed_callback(conn, callback_id, "dig_read")
            current_read = is_read(conn, card["item_id"])
            dismissed = is_dismissed(conn, card["item_id"])
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(f"読んだのボタンを記録できなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    logger.info(
        "読んだのボタンの再配達を省いた" if duplicate else
        "読んだのボタンを記録した" if written else "読んだのボタン(記録済み。書かない)",
        extra=log_extra,
    )
    answer_read = current_read if duplicate else read
    answer = (
        _DIG_READ_UNDO_DISMISSED
        if (answer_read, written, dismissed) == (False, True, True)
        else _DIG_READ_ANSWERS[(answer_read, written)]
    )
    api.answer_callback_query(callback_id, text=answer)
    keyboard = dig_card_keyboard(
        dig_result_id,
        card["canonical_url"],
        with_requests=config.dig.answer_daily_cap > 0,
        read=current_read,
        dismissed=dismissed,
    )
    _edit_markup_best_effort(api, callback, keyboard, logger)


# 深掘りカードの不要のボタン(GH#403)の code → 不要にするか(False = 取り消す)
_DIG_DISMISS_CODES = {"x": True, "y": False}
# 不要のボタンの answer。(不要にするか, 書いたか) で決める。一覧に載っていない item(🔖 も
# ブックマークも無い深掘り)もあるので、「外れます」ではなく「載りません」と言う
_DIG_DISMISS_ANSWERS = {
    (True, True): "👎 不要にしました(夜の一覧に載りません)",
    (True, False): "👎 不要にしてあります",
    (False, True): "↩️ 不要を取り消しました",
    (False, False): "↩️ 不要にはしていません",
}
# 調べ直しを頼んでキューに戻っていた item を不要にしたとき(深掘りの予定も外す)
_DIG_DISMISS_PASSED_ANSWERS = {
    True: "👎 不要にしました(夜の一覧に載りません。深掘りの予定も外しました)",
    False: "👎 不要にしてあります(深掘りの予定は外しました)",
}


def _record_dig_dismiss(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    dig_result_id: int,
    dismissed: bool,
    logger: logging.Logger,
) -> None:
    """深掘りカードの 👎 不要・↩️ 不要を取り消す(GH#403)。台帳 dig_dismissals に記録する。

    新しいカードには 👎 不要を付けない(GH#706)。既に送ったカードの 👎 不要と、不要にしてある
    item のカードに付ける ↩️ 不要を取り消すを受け付ける。

    押されたメッセージがそのカードであることを確かめる(読んだのボタンと同じ)。今の状態の確認と
    記録は 1 つのトランザクションで行い(mark_dismissed)、再配達・二重押しで 2 回書かない。
    反応(signals)には書かない(ダイジェストの 👎 とは別の操作。ユーザーの判断)。盤面は押した後の
    状態のボタンに差し替える(不要にしたら ↩️ 不要を取り消すを付け、取り消したら外す。読んだの
    ボタンは今の状態のまま)。

    不要にするとき、調べ直しの依頼などでキューに戻っている(queued)item は、未消化一覧の
    「⏭️ 外す」と同じくパスにする(明朝の予定に載せて掘り直さない)。ほかの状態でも受付の順序の
    印を進め、返事を作っている間の調べ直しの依頼でキューに戻させない(dismiss_from_queue)。
    取り消してもパスと印は戻さない(掘り直すなら、また頼む)。
    """
    card = _pressed_dig_card(conn, config, callback, dig_result_id)
    if card is None:
        logger.warning("カードと結び付かない不要のボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ このカードには対応できません")
        return
    log_extra = {"stage": "poll", "item_id": card["item_id"], "extra": {"dismissed": dismissed}}
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            duplicate = _processed_callback_exists(conn, callback_id)
            written = False
            passed = False
            if not duplicate:
                written = mark_dismissed(conn, card["item_id"], dig_result_id, dismissed)
                passed = dismissed and dismiss_from_queue(conn, card["item_id"])
                _mark_processed_callback(conn, callback_id, "dig_dismiss")
            read = is_read(conn, card["item_id"])
            current_dismissed = is_dismissed(conn, card["item_id"])
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(f"不要のボタンを記録できなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    logger.info(
        "不要のボタンの再配達を省いた" if duplicate else
        "不要のボタンを記録した" if written else "不要のボタン(記録済み。書かない)",
        extra={**log_extra, "extra": {"dismissed": dismissed, "passed": passed}},
    )
    answer_dismissed = current_dismissed if duplicate else dismissed
    answer = (
        _DIG_DISMISS_PASSED_ANSWERS[written]
        if passed
        else _DIG_DISMISS_ANSWERS[(answer_dismissed, written)]
    )
    api.answer_callback_query(callback_id, text=answer)
    keyboard = dig_card_keyboard(
        dig_result_id,
        card["canonical_url"],
        with_requests=config.dig.answer_daily_cap > 0,
        read=read,
        dismissed=current_dismissed,
    )
    _edit_markup_best_effort(api, callback, keyboard, logger)


# 読んだのまとめ確認(GH#399)の行のボタンの code → 読んだにするか(False = 取り消す)。全部は c:0:a
_READ_CONFIRM_CODES = {"r": True, "u": False}
