"""受信した操作のweekly処理。"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime

from app.config import Config
from app.delivery.poller_common import _edit_markup_best_effort
from app.delivery.surveys import (
    proposal_keyboard,
    proposal_text,
    weekly_keyboard,
)
from app.delivery.telegram import (
    DeliveryError,
    TelegramApi,
)
from app.jst import JST
from app.weekly import (
    ANSWER_LABELS,
    is_clean_profile_line,
    latest_answer,
    record_weekly_answer,
)
from app.withdrawals import ERASED


def _record_weekly_answer(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    question_id: int,
    value: str,
    logger: logging.Logger,
    *,
    now: datetime,
) -> None:
    """週の仮説の問いのボタン(GH#440。設計 04 §3・§4)。

    押されたメッセージが、その問いとして送ったメッセージ(weekly_questions.message_id)で owner の
    chat にあることを確かめてから記録する(callback_data の番号だけを信じない)。答えは追記だけで、
    今の最新の答えと同じなら書かない(押し直し・再配達は記録済みとして答える)。確認と記録は 1 つの
    トランザクション。押した後は、選んだボタンに ✓ を付けた盤面に差し替える。

    答えを使う(2 本目): 今の重点の問い(focus_topic_id)は、❌ ちがう を記録したら 🎯 外すと
    同じく話題を外し、❌ ちがう から答えを直したら、その答えが外した話題だけ戻す。
    関心プロファイルに足す 1 行のある問いは、最新の答えが ⭕ そう なら案の行を作る。
    まだ送れていなければ answer の後に送る。
    送れなかったら、もう一度 ⭕ そう を押したときに送り直す。
    """
    message = callback.get("message")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    log_extra = {"stage": "poll", "extra": {"question_id": question_id}}
    if chat_id != config.telegram.owner_chat_id or type(message_id) is not int:
        logger.warning("週の仮説の問いと結び付かないボタンを破棄", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ この問いには対応できません")
        return
    try:
        result = record_weekly_answer(conn, question_id, message_id, value, now, callback_id)
    except sqlite3.Error as e:
        logger.error(f"週の仮説の答えを記帳できなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    if not result.matched:
        logger.warning("週の仮説の問いと結び付かないボタンを破棄", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ この問いには対応できません")
        return
    selected = latest_answer(conn, question_id)
    label = ANSWER_LABELS[selected if result.duplicate else value]
    recorded = result.recorded
    focus_outcome = result.focus_outcome
    proposal = result.proposal
    send_proposal = proposal is not None and proposal["message_id"] is None
    logger.info(
        "週の仮説の答えの再配達を省いた"
        if result.duplicate
        else "週の仮説の答えを記録"
        if recorded
        else "週の仮説の答えは記録済み",
        extra={
            "stage": "poll",
            "extra": {"question_id": question_id, "value": value, "focus": focus_outcome},
        },
    )
    text = f"{label} と記録しました" if recorded else f"{label} と記録してあります"
    if focus_outcome == "dismissed":
        text = f"{label} と記録し、🎯 今の重点から外しました"
    elif focus_outcome == "already":
        text = f"{label} と記録しました(🎯 外し済みです)"
    elif focus_outcome == "restored":
        text = f"{label} と記録し、↩️ 今の重点の候補に戻しました(次の朝から重みで決めます)"
    elif focus_outcome == "kept":
        text = f"{label} と記録しました(🎯 外したままにしてあります)"
    if send_proposal:
        text += "。関心のメモに足す案を送ります"
    api.answer_callback_query(callback_id, text=text)
    try:
        _edit_markup_best_effort(
            api, callback, weekly_keyboard(question_id, selected=selected), logger
        )
    finally:
        # 盤面を書き換えられなくても、記録した案は送る(盤面の失敗はこの後に投げ直す)
        if send_proposal:
            _send_profile_proposal(conn, config, api, proposal, logger)


def _send_profile_proposal(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    proposal: sqlite3.Row,
    logger: logging.Logger,
) -> None:
    """関心プロファイルに足す案を 1 通送り、message_id を残す(GH#440 の 2 本目)。

    送れなかったときはログだけ残して続ける(ほかの update の処理を止めない)。案の行は残るので、
    もう一度 ⭕ そう を押したときに送り直す。記録の前に止まったときも同じ(無配信より二重送信)。
    """
    log_extra = {"stage": "poll", "extra": {"proposal_id": proposal["id"]}}
    try:
        message_id = api.send_message(
            config.telegram.owner_chat_id,
            proposal_text(proposal["position"], proposal["section"], proposal["line"]),
            reply_markup=proposal_keyboard(proposal["id"]),
        )
    except DeliveryError as e:
        logger.warning(f"関心のメモに足す案を送れなかった: {type(e).__name__}", extra=log_extra)
        return
    try:
        conn.execute(
            "UPDATE weekly_profile_proposals SET message_id = ?, "
            "sent_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = ? AND message_id IS NULL",
            (message_id, proposal["id"]),
        )
        conn.commit()
    except sqlite3.Error as e:
        logger.error(
            f"関心のメモに足す案の送信を記帳できなかった: {type(e).__name__}: {e}"
            f"(message_id={message_id})",
            extra=log_extra,
        )
        return
    logger.info("関心のメモに足す案を送った", extra=log_extra)


# 関心プロファイルに足す案のボタンの答え(GH#440 の 2 本目)。固定の文言だけ(案の行は入れない)
_PROPOSAL_ANSWERS = {
    ("applied", "added"): "✅ 関心のメモに足しました。次の朝の判定から使います",
    ("applied", "exists"): "✅ 同じ行が関心のメモにもうあります",
    ("applied", "already"): "✅ 足してあります",
    ("declined", "declined"): "やめました。関心のメモは変えていません",
    ("declined", "already"): "やめてあります",
    ("declined", "applied"): "もう足してあります。外すときは関心のメモを直接直してください",
}


def _record_profile_proposal(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    callback_id: str,
    proposal_id: int,
    decision: str,
    logger: logging.Logger,
    *,
    now: datetime,
) -> None:
    """関心プロファイルに足す案の「✅ 足す」「やめる」(GH#440 の 2 本目。設計 03 §4・04 §3)。

    押されたメッセージが、その案として送ったメッセージ(weekly_profile_proposals.message_id)で
    owner の chat にあることを確かめる。足すと、送ったときの写し(section・line)を関心プロファイルの
    節の末尾に足し(app.analysis.profile.append_profile_line)、案を applied にする。file の書き換えは
    案の状態の確認と同じトランザクションの中で行い、書けなければ状態を変えない。やめると declined に
    する(file は変えない)。やめた後に足すことはできる。足した後のやめるは、file を戻さず、直し方を
    答える。今の検査(clean_profile_line)をそのまま通らない行は足さない。
    """
    from app.analysis.profile import ProfileError, append_profile_line

    message = callback.get("message")
    message_id = message.get("message_id") if isinstance(message, dict) else None
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    log_extra = {"stage": "poll", "extra": {"proposal_id": proposal_id}}
    if chat_id != config.telegram.owner_chat_id or type(message_id) is not int:
        logger.warning("関心のメモの案と結び付かないボタンを破棄", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ この案には対応できません")
        return
    stamp = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT section, line, status FROM weekly_profile_proposals "
                "WHERE id = ? AND message_id = ? AND line <> ?",
                (proposal_id, message_id, ERASED),
            ).fetchone()
            if (
                row is not None
                and decision == "applied"
                and row["status"] != "applied"
                and not is_clean_profile_line(row["line"])
            ):
                row = None  # 今の検査を通らない行は足さない(やめるは受け付ける)
            outcome = None
            status = row["status"] if row is not None else None
            if status is None:
                pass
            elif decision == "applied" and status == "applied":
                outcome = "already"
            elif decision == "applied":
                outcome = append_profile_line(  # added・exists
                    config.profile_path,
                    row["section"],
                    row["line"],
                    today=now.astimezone(JST).strftime("%Y-%m-%d"),
                )
            elif status == "proposed":
                outcome = "declined"
            else:
                outcome = "already" if status == "declined" else "applied"
            if outcome in ("added", "exists", "declined"):
                conn.execute(
                    "UPDATE weekly_profile_proposals SET status = ?, decided_at = ? WHERE id = ?",
                    (decision, stamp, proposal_id),
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except (ProfileError, OSError) as e:
        logger.error(f"関心のメモに足せなかった: {type(e).__name__}", extra=log_extra)
        api.answer_callback_query(
            callback_id, text="⚠️ 関心のメモに足せませんでした。file と節の見出しを確かめてください"
        )
        return
    except sqlite3.Error as e:
        logger.error(f"関心のメモの案を記帳できなかった: {type(e).__name__}: {e}", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ 記録失敗、もう一度")
        return
    if row is None:
        logger.warning("関心のメモの案と結び付かないボタンを破棄", extra=log_extra)
        api.answer_callback_query(callback_id, text="⚠️ この案には対応できません")
        return
    logger.info(f"関心のメモの案: {decision}({outcome})", extra=log_extra)
    api.answer_callback_query(callback_id, text=_PROPOSAL_ANSWERS[(decision, outcome)])
    selected = "applied" if decision == "applied" or outcome == "applied" else "declined"
    _edit_markup_best_effort(
        api, callback, proposal_keyboard(proposal_id, selected=selected), logger
    )
