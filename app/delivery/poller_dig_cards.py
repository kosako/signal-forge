"""受信した操作のdig_cards処理。"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
from datetime import UTC, datetime

from app.config import Config
from app.delivery.answer_worker import AnswerWorker
from app.delivery.poller_common import (
    ACCEPTED_BEFORE_WITHDRAWAL_ANSWER,
    WITHDRAWN_ANSWER,
    _answer_best_effort,
    _edit_markup_best_effort,
    _mark_processed_callback,
    _processed_callback_exists,
    _shown_callback_data,
)
from app.delivery.telegram import (
    DeliveryError,
    TelegramApi,
    dig_card_keyboard,
    keep_keyboard,
    translation_messages,
)
from app.dig import (
    dismiss_from_queue,
)
from app.dig_answer import (
    failed_request_notice,
    receive_request,
    start_discussion,
)
from app.dig_take import (
    is_dismissed,
    is_read,
    mark_dismissed,
    mark_read,
)
from app.item_keep import is_kept
from app.jst import JST
from app.reply_targets import record_reply_target
from app.withdrawals import is_withdrawn_item

# 深掘りカードのボタン(GH#141)の code → 台帳の request と、受け付けたときの知らせ
_DIG_REQUESTS = {
    "s": ("summary", "📝 要約を作っています(数分かかることがあります)"),
    "m": ("more", "📖 詳しい説明を作っています(数分かかることがあります)"),
}
# 受け付け済みのボタンを押し直したときの知らせ。依頼が失敗したまま(failed_request_notice)なら、
# 作れなかったことと、失敗の知らせへのリプライでのやり直し(GH#236)を伝える(GH#730)
_DIG_REQUEST_REPEATED = {
    None: "受け付け済みです(返事は届いているか作成中)",
    "sent": "⚠️ 作れませんでした。届いた知らせにリプライすると作り直します",
    "unsent": "⚠️ 作れませんでした。これから届く知らせにリプライすると作り直します",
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
) -> bool:
    """深掘りカードの 📝 要約・📖 詳しく(GH#141)。依頼を台帳に積み、返事は `intel answer` が
    カードへのリプライで送る(質問と同じ流れ・同じ 1 日の上限)。新しいカードには要約を付けない
    (GH#403)が、既に送ったカードの要約のボタンは今までどおり受け付ける。

    押されたメッセージが、そのカードとして送ったメッセージであることを確かめる(callback_data
    だけを信じない)。同じカードの同じボタンは 1 回だけ受け付ける(再配達・二重押し)。作れなかった
    依頼を押し直しても積み直さず、やり直し方を答える(GH#730)。受け付けたら(受け付け済みを含む)
    True、断ったか記帳できなければ False を返す。
    """
    request, accepted_text = _DIG_REQUESTS[code]
    card = _pressed_dig_card(conn, config, callback, dig_result_id)
    if card is None:
        logger.warning("カードと結び付かない深掘りのボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ このカードには対応できません")
        return False
    log_extra = {"stage": "poll", "item_id": card["item_id"], "extra": {"request": request}}
    cap = config.dig.answer_daily_cap
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            outcome = receive_request(
                conn, config, dig_result_id, card["item_id"], request, now=now
            )
            if outcome == "repeated":
                repeated_text = (
                    ACCEPTED_BEFORE_WITHDRAWAL_ANSWER
                    if is_withdrawn_item(conn, card["item_id"])
                    else _DIG_REQUEST_REPEATED[failed_request_notice(conn, dig_result_id, request)]
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(f"深掘りのボタンを記帳できなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 受け付けに失敗、もう一度")
        return False
    if outcome == "disabled":
        api.answer_callback_query(callback_id, text="返事をしない設定です")
        return False
    if outcome == "withdrawn":
        logger.info("取り下げた記事の深掘りのボタンを破棄", extra=log_extra)
        api.answer_callback_query(callback_id, text=WITHDRAWN_ANSWER)
        return False
    if outcome == "capped":
        logger.warning(f"質問の上限({cap} 件/日)に達したため受け付けない", extra=log_extra)
        api.answer_callback_query(callback_id, text=f"今日の返事の上限({cap} 件)に達しました")
        return False
    if outcome == "repeated":
        logger.info("受け付け済みの深掘りのボタン(再配達・二重押し)", extra=log_extra)
        _answer_best_effort(api, callback_id, repeated_text, logger, log_extra)
        return True
    logger.info("深掘りのボタンを受け付けた", extra=log_extra)
    _answer_best_effort(api, callback_id, accepted_text, logger, log_extra)
    if answer_worker is not None:
        answer_worker.kick(logger)
    return True


def _pressed_dig_card(
    conn: sqlite3.Connection, config: Config, callback: dict, dig_result_id: int
) -> sqlite3.Row | None:
    """押されたメッセージが、その深掘りカードとして owner の chat に送ったメッセージなら、その行。

    callback_data だけを信じない(GH#141)。行は item_id と、盤面を作り直すための canonical_url と
    has_translation(🇯🇵 和訳を付けるか。GH#708)。取り下げた記事のカードでも返す。文を作る・送る
    ボタンを断るのは、受け付ける側が行う(設計 07 §7)。
    """
    message = callback.get("message")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    if chat_id != config.telegram.owner_chat_id:
        return None
    return conn.execute(
        "SELECT r.item_id, i.canonical_url, r.translation_ja IS NOT NULL AS has_translation"
        " FROM dig_results r JOIN items i ON i.id = r.item_id"
        " WHERE r.id = ? AND r.message_id = ?",
        (dig_result_id, message_id if type(message_id) is int else None),
    ).fetchone()


def _dig_card_board(
    config: Config,
    callback: dict,
    dig_result_id: int,
    card: sqlite3.Row,
    *,
    read: bool,
    dismissed: bool,
    kept: bool,
) -> dict:
    """深掘りカードの盤面を作り直す(card は _pressed_dig_card の行)。1 行目は送ったときと同じ規則。

    押されたカードに付いていた詳しくと和訳は、条件に合わなくなっても残す。返事をしない設定に変えた・
    和訳の文が保存の期間を過ぎて消えたカードでも、押せば理由と対訳ノートの場所を答える(GH#757)。
    """
    shown = _shown_callback_data(callback)
    return dig_card_keyboard(
        dig_result_id,
        card["canonical_url"],
        with_requests=config.dig.answer_daily_cap > 0 or f"d:{dig_result_id}:m" in shown,
        read=read,
        dismissed=dismissed,
        translation=bool(card["has_translation"]) or f"d:{dig_result_id}:j" in shown,
        kept=kept,
    )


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
            withdrawn = is_withdrawn_item(conn, card["item_id"])
            if started and withdrawn:
                conn.execute("ROLLBACK")
                logger.info("取り下げた記事の話すのボタンを破棄", extra=log_extra)
                api.answer_callback_query(callback_id, text=WITHDRAWN_ANSWER)
                return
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
    answer = ACCEPTED_BEFORE_WITHDRAWAL_ANSWER if withdrawn else _DIG_DISCUSS_ANSWERS[started]
    _answer_best_effort(api, callback_id, answer, logger, log_extra)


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
    item には ↩️ 不要を取り消すも付ける。GH#706。⭐ 保存版は今の状態のまま。GH#757)。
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
            kept = is_kept(conn, card["item_id"])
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
        "読んだのボタンの再配達を省いた"
        if duplicate
        else "読んだのボタンを記録した"
        if written
        else "読んだのボタン(記録済み。書かない)",
        extra=log_extra,
    )
    answer_read = current_read if duplicate else read
    answer = (
        _DIG_READ_UNDO_DISMISSED
        if (answer_read, written, dismissed) == (False, True, True)
        else _DIG_READ_ANSWERS[(answer_read, written)]
    )
    _answer_best_effort(api, callback_id, answer, logger, log_extra)
    keyboard = _dig_card_board(
        config, callback, dig_result_id, card, read=current_read, dismissed=dismissed, kept=kept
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
    状態のボタンに差し替える(不要にしたら ↩️ 不要を取り消すを付け、取り消したら外す。読んだと
    保存版のボタンは今の状態のまま)。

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
            kept = is_kept(conn, card["item_id"])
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
        "不要のボタンの再配達を省いた"
        if duplicate
        else "不要のボタンを記録した"
        if written
        else "不要のボタン(記録済み。書かない)",
        extra={**log_extra, "extra": {"dismissed": dismissed, "passed": passed}},
    )
    answer_dismissed = current_dismissed if duplicate else dismissed
    answer = (
        _DIG_DISMISS_PASSED_ANSWERS[written]
        if passed
        else _DIG_DISMISS_ANSWERS[(answer_dismissed, written)]
    )
    _answer_best_effort(api, callback_id, answer, logger, log_extra)
    keyboard = _dig_card_board(
        config, callback, dig_result_id, card, read=read, dismissed=current_dismissed, kept=kept
    )
    _edit_markup_best_effort(api, callback, keyboard, logger)


# 深掘りカードの 🇯🇵 和訳(GH#708)の answer
_DIG_TRANSLATION_ANSWERS = {
    "sending": "🇯🇵 和訳を送ります(このカードへの返信で届きます)",
    "sent": "🇯🇵 和訳は送ってあります(このカードへの返信を見てください)",
    "none": "和訳がありません(保存の期間を過ぎました。対訳ノートは PC の Obsidian にあります)",
}
# 送っている途中で送れなかったときの知らせ(送れた分はそのまま。押し直すと頭から送る)
_DIG_TRANSLATION_FAILED = "⚠️ 和訳を送りきれませんでした。もう一度 🇯🇵 和訳を押してください"


# 和訳を送り終えたのに印を書けなかったカード(DB のロック競合など)と、送り終えた時刻。poller が
# 持ち、次に同じカードの和訳が押されたら、送り直さずに印だけをその時刻で書き直す(poller が
# 止まると失われ、その後の押下は頭から送る = 無配信より二重送信)
_TRANSLATIONS_SENT_UNRECORDED: dict[int, str] = {}


def _record_dig_translation(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    dig_result_id: int,
    logger: logging.Logger,
) -> bool:
    """深掘りカードの 🇯🇵 和訳(GH#708)。対訳の日本語の文を、カードへの返信で数通に分けて送る。

    押されたメッセージがそのカードであることを確かめる(読んだのボタンと同じ)。LLM は呼ばず、
    深掘りのときに台帳に残した文(dig_results.translation_ja)を送る。同じカードの和訳は 1 回だけ
    送る。送り終えたら translation_sent_at(送り終えた時刻)と callback の再配達の印を 1 つの
    トランザクションで書き、二重押しと再配達では送り直さない。印を書けなかったときは、送った
    ことを poller が持ち、次の押下で印だけを書き直す。answer は送る前に返し(数通の送信で
    callback の応答の期限を過ぎないため)、answer に失敗しても送る。途中で送れなかったときは
    印を書かず、知らせを 1 通試みる(押し直すと頭から送る。送り終えてから印を書くまでに poller が
    止まったときの再配達も頭から送る = 無配信より二重送信)。送っていないうちに保存の期間を
    過ぎて purge が文を消したカードでは、ボタンは残るが送るものが無いと答える(送ってあれば、
    文が消えた後も送ってあると答える)。和訳を送る・送ってあると答えたら True、断ったか読めなければ
    False を返す。
    """
    card = _pressed_dig_card(conn, config, callback, dig_result_id)
    if card is None:
        logger.warning("カードと結び付かない和訳のボタンを破棄", extra={"stage": "poll"})
        api.answer_callback_query(callback_id, text="⚠️ このカードには対応できません")
        return False
    log_extra = {"stage": "poll", "item_id": card["item_id"]}
    if dig_result_id in _TRANSLATIONS_SENT_UNRECORDED:
        sent_at = _TRANSLATIONS_SENT_UNRECORDED[dig_result_id]
        if _mark_translation_sent(conn, dig_result_id, callback_id, sent_at, logger, log_extra):
            del _TRANSLATIONS_SENT_UNRECORDED[dig_result_id]
        _answer_best_effort(api, callback_id, _DIG_TRANSLATION_ANSWERS["sent"], logger, log_extra)
        return True
    try:
        row = conn.execute(
            "SELECT translation_ja, translation_sent_at, message_id FROM dig_results WHERE id = ?",
            (dig_result_id,),
        ).fetchone()
        duplicate = _processed_callback_exists(conn, callback_id)
        withdrawn = is_withdrawn_item(conn, card["item_id"])
    except sqlite3.Error as e:
        logger.error(f"和訳を読めなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 読み込みに失敗、もう一度")
        return False
    if duplicate or row["translation_sent_at"] is not None:
        logger.info("和訳は送ってある(送らない)", extra=log_extra)
        _answer_best_effort(api, callback_id, _DIG_TRANSLATION_ANSWERS["sent"], logger, log_extra)
        return True
    if withdrawn:
        logger.info("取り下げた記事の和訳のボタンを破棄", extra=log_extra)
        api.answer_callback_query(callback_id, text=WITHDRAWN_ANSWER)
        return False
    messages = translation_messages(row["translation_ja"] or "")
    if not messages:
        logger.info("和訳の文が無い(保存の期間を過ぎた)", extra=log_extra)
        # 送るものが無い。応答に失敗したら、処理できなかった操作として後で知らせる
        api.answer_callback_query(callback_id, text=_DIG_TRANSLATION_ANSWERS["none"])
        return False
    _answer_best_effort(api, callback_id, _DIG_TRANSLATION_ANSWERS["sending"], logger, log_extra)
    chat_id = config.telegram.owner_chat_id
    sent = 0
    try:
        for text in messages:
            keyboard = None
            if sent + 1 == len(messages):  # ⭐ 保存版は、読み終えたところ(最後の 1 通)にだけ付ける
                keyboard = _keep_keyboard_best_effort(conn, card["item_id"], logger, log_extra)
            message_id = api.send_message(
                chat_id, text, reply_markup=keyboard, reply_to_message_id=row["message_id"]
            )
            sent += 1
            # 1 通ごとに残す(途中で送れなくなっても、届いた分へのリプライを受け付けるため)
            record_reply_target(
                conn,
                chat_id,
                message_id,
                card["item_id"],
                logger,
                log_extra,
                dig_result_id=dig_result_id,
            )
    except DeliveryError as e:
        logger.error(f"和訳を送りきれなかった({sent}/{len(messages)} 通): {e}", extra=log_extra)
        with contextlib.suppress(DeliveryError):
            api.send_message(
                chat_id, _DIG_TRANSLATION_FAILED, reply_to_message_id=row["message_id"]
            )
        return True
    sent_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")  # 送り終えた時刻
    if not _mark_translation_sent(conn, dig_result_id, callback_id, sent_at, logger, log_extra):
        _TRANSLATIONS_SENT_UNRECORDED[dig_result_id] = sent_at
        return True
    logger.info(f"和訳を送った({len(messages)} 通)", extra=log_extra)
    return True


def _keep_keyboard_best_effort(
    conn: sqlite3.Connection, item_id: int, logger: logging.Logger, log_extra: dict
) -> dict | None:
    """「⭐ 保存版」の盤面(GH#847)。読めなければ None(ボタンを付けずに送る。途中まで送った和訳を
    ここで止めると、次に押したときに初めから送り直すため)。"""
    try:
        return keep_keyboard(conn, item_id)
    except sqlite3.Error as e:
        logger.error(f"保存版の状態を読めなかった: {type(e).__name__}: {e}", extra=log_extra)
        return None


def _mark_translation_sent(
    conn: sqlite3.Connection,
    dig_result_id: int,
    callback_id: str,
    sent_at: str,
    logger: logging.Logger,
    log_extra: dict,
) -> bool:
    """和訳を送り終えた印(translation_sent_at = sent_at)と callback の再配達の印を書く。書けたら
    True。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE dig_results SET translation_sent_at = ?"
                " WHERE id = ? AND translation_sent_at IS NULL",
                (sent_at, dig_result_id),
            )
            if not _processed_callback_exists(conn, callback_id):
                _mark_processed_callback(conn, callback_id, "dig_translation")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        logger.error(f"和訳を送った印を書けなかった: {type(e).__name__}: {e}", extra=log_extra)
        return False
    return True


# 読んだのまとめ確認(GH#399)の行のボタンの code → 読んだにするか(False = 取り消す)。全部は c:0:a
_READ_CONFIRM_CODES = {"r": True, "u": False}
