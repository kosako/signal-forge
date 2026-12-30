"""記事の和訳(GH#719。設計 06 §10)。台帳(item_translations)の依頼を 1 件ずつ訳し、返信で送る。

- `intel translate` が別プロセスで動かす。LLM の待ち(数分)で受信デーモンを止めない。今すぐの深掘り
  (`intel dig-now`)とは別の実行にし、前の深掘りが終わるのを待たせない
- 訳し方は深掘りの対訳と同じ(app.body_translation。prompt・段落の分け方・長さの上限)。
  原文の折りたたみは使わず、訳文だけを送る
- 訳したら、送る前に台帳に残す。送れなくても LLM を呼び直さず、次の実行で続きの通から送る
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable

from app.analysis.llm import LLMEngine
from app.body_translation import translate_body
from app.config import Config
from app.db_lock import db_side_lock
from app.delivery.telegram import translation_messages
from app.item_translation_ledger import UNSENT, TranslationSource, translation_source
from app.reply_targets import record_reply_target

# DB の隣の `<DB>.translate.lock`(ほかの実行のロックと同じ名付け。設計 05 §1.2)
_LOCK_SUFFIX = ".translate.lock"
_NOW_UTC = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"

# 通数の上限(TRANSLATION_MAX_MESSAGES)を超えたときの注記。深掘りと違い、対訳のノートは無い
CUT_NOTE = "(長いので、ここまでにしました。続きは元の記事を見てください)"
# 作れなかった知らせ。固定の文言だけにする(例外の文や記事の題名を入れない)
FAILED_NOTICE = "⚠️ この記事の和訳を作れませんでした。もう一度頼むと、作り直します"
EXPIRED_NOTICE = "⚠️ この記事の本文の保存の期間が過ぎたため、和訳を送れませんでした"
NO_SOURCE_NOTICE = "⚠️ この記事は、和訳できる本文が無くなったため、和訳を作れませんでした"
# item_translations.failure の値(ほかは例外の型名)
_INTERRUPTED = "interrupted"
_NO_SOURCE = "no_source"
_EMPTY = "empty"
_EXPIRED = "expired"  # 送り終える前に保存の期間が過ぎ、purge が和訳を消した
_NOTICES = {_NO_SOURCE: NO_SOURCE_NOTICE, _EXPIRED: EXPIRED_NOTICE}


# 返信を 1 通送る(返信先の message_id, HTML の本文, ⭐ 保存版のボタンを付ける記事の id か None)
SendReply = Callable[[int, str, int | None], int]


def run_translations(
    conn: sqlite3.Connection,
    config: Config,
    engine_factory: Callable[[str], LLMEngine],
    send_reply: SendReply,
    logger: logging.Logger,
) -> bool:
    """未処理の依頼を古い順に訳して送る。別の実行が動いていれば、待たずに何もしないで False。

    作り始めた印(running)の残った依頼は、ロックを取れた時点で前の実行が途中で止まったものと分かる。
    作り直さずに失敗として閉じて知らせる(同じ記事で止まり続けても、LLM を繰り返し呼ばない)。同じ
    記事を待っている依頼も一緒に閉じる(_close_requests と同じ)。

    最後の依頼を終えてからロックを放すまでの間に頼まれた分は、頼んだ側の実行がロックを取れずに
    終わっている。放した後に台帳を見直し、残っていればもう一度回る。
    """
    sender = _Sender(conn, config.telegram.owner_chat_id, send_reply, logger)
    ran = False
    while True:
        with db_side_lock(conn, _LOCK_SUFFIX) as acquired:
            if not acquired:
                return ran
            ran = True
            interrupted = conn.execute(
                f"UPDATE item_translations SET status = 'failed', failure = ?, "
                f"finished_at = {_NOW_UTC} WHERE status = 'running' OR (status = 'requested' AND "
                "item_id IN (SELECT item_id FROM item_translations WHERE status = 'running'))",
                (_INTERRUPTED,),
            ).rowcount
            if interrupted:
                logger.warning(
                    f"途中で止まった和訳の依頼を失敗として閉じた: {interrupted} 件", extra=_extra()
                )
            sender.flush()  # 前回の実行で送れなかった分から
            while (row := _claim(conn)) is not None:
                _translate_one(conn, config, engine_factory, row, logger)
                sender.flush()
        left = conn.execute(
            "SELECT 1 FROM item_translations WHERE status = 'requested' LIMIT 1"
        ).fetchone()
        if left is None:
            return True


def _claim(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """一番古い依頼に、作り始めた印を付けて取り出す。"""
    return conn.execute(
        f"UPDATE item_translations SET status = 'running', started_at = {_NOW_UTC} "
        "WHERE id = (SELECT id FROM item_translations WHERE status = 'requested' "
        "ORDER BY id LIMIT 1) RETURNING id, item_id"
    ).fetchone()


def _translate_one(
    conn: sqlite3.Connection,
    config: Config,
    engine_factory: Callable[[str], LLMEngine],
    row: sqlite3.Row,
    logger: logging.Logger,
) -> None:
    """1 件を done / failed へ必ず進める。

    作れなければ、同じ記事を待っている依頼も failed にする(知らせは _Sender が送る)。
    ほかの記事は止めない。
    """
    extra = _extra(row["item_id"])
    try:
        source = _take_source(conn, config, row)
        if source is None:
            _close_requests(conn, row["item_id"], _NO_SOURCE)
            logger.warning("和訳できる本文が無くなった(消えたか、条件に合わない)", extra=extra)
            return
        if source.ready_text is not None:
            logger.info("作ってある和訳を使った", extra=extra)
            return
        text = translate_body(config, engine_factory, source.body).japanese
    except Exception as e:
        _close_requests(conn, row["item_id"], type(e).__name__)
        logger.error(f"和訳を作れなかった: {type(e).__name__}: {e}", extra=extra)
        return
    if not translation_messages(text, cut_note=CUT_NOTE):
        _close_requests(conn, row["item_id"], _EMPTY)
        logger.error("和訳の文が空だった", extra=extra)
        return
    _close_done(conn, row["id"], text, None)
    logger.info("和訳を作った", extra=extra)


def _take_source(
    conn: sqlite3.Connection, config: Config, row: sqlite3.Row
) -> TranslationSource | None:
    """和訳の材料を読む。作ってある和訳は、同じトランザクションでこの依頼に写して done にする。

    読んでから写すまでの間に purge が元の和訳を消すと、期限の過ぎた文が台帳に戻ってしまうため。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        source = translation_source(conn, config, row["item_id"])
        if source is not None and source.ready_text is not None:
            _close_done(conn, row["id"], source.ready_text, source.ready_at)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return source


def _close_done(
    conn: sqlite3.Connection, translation_id: int, text: str, translated_at: str | None
) -> None:
    """translated_at は、使い回す和訳を最初に訳した時刻(今訳したなら None)。"""
    conn.execute(
        f"UPDATE item_translations SET status = 'done', finished_at = {_NOW_UTC}, "
        f"translation_ja = ?, translated_at = coalesce(?, {_NOW_UTC}) WHERE id = ?",
        (text, translated_at, translation_id),
    )


def _close_requests(conn: sqlite3.Connection, item_id: int, failure: str) -> None:
    """作れなかった依頼を、同じ記事の和訳を待っている依頼と一緒に閉じる。

    ほかのメッセージや外のアプリから頼まれた分も、同じ 1 回の結果を待っている。残すと、続けて
    同じ本文を LLM に渡すことになる。作り直すのは、失敗の後にまた頼まれたときだけ。
    """
    conn.execute(
        f"UPDATE item_translations SET status = 'failed', failure = ?, finished_at = {_NOW_UTC} "
        "WHERE item_id = ? AND status IN ('requested', 'running')",
        (failure, item_id),
    )


def _close_failed(conn: sqlite3.Connection, translation_id: int, failure: str) -> None:
    conn.execute(
        f"UPDATE item_translations SET status = 'failed', failure = ?, finished_at = {_NOW_UTC} "
        "WHERE id = ?",
        (failure, translation_id),
    )


class _Sender:
    """送り終えていない和訳と、作れなかった知らせを送る。

    1 通ごとに送った数を台帳に残し、途中で送れなくなったら次の実行で続きから送る。送れなかった行は
    この実行ではもう試さず、ほかの行へ進む(1 件の失敗で、後の和訳を止めない)。
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        chat_id: int | None,
        send_reply: SendReply,
        logger: logging.Logger,
    ) -> None:
        self._conn = conn
        self._chat_id = chat_id  # send_reply の送り先
        self._send_reply = send_reply
        self._logger = logger
        self._failed: set[int] = set()

    def flush(self) -> None:
        ids = self._conn.execute(
            f"SELECT id FROM item_translations WHERE {UNSENT} ORDER BY id"
        ).fetchall()
        for (translation_id,) in ids:
            if translation_id in self._failed:
                continue
            try:
                self._send(translation_id)
            except Exception as e:
                self._failed.add(translation_id)
                self._logger.error(
                    f"和訳の送信に失敗(次の実行で続きから送る): {type(e).__name__}: {e}",
                    extra={**_extra(), "extra": {"translation_id": translation_id}},
                )

    def _send(self, translation_id: int) -> None:
        """送り終えるまで 1 通ずつ送る。

        1 通ごとに行を読み直す。送っている間に purge が和訳を消したら、読んであった続きは送らず、
        期限切れとして閉じて知らせる。依頼の状態を変えるのは、ロックを持つこの実行だけにする
        (purge は文を消すだけ)。最後の通を送っている間に消えても、すべて届いた依頼は done の
        まま終わる。最後の通は、送った数と送り終えた時刻を 1 回で書く。
        """
        while True:
            row = self._conn.execute(
                f"SELECT * FROM item_translations WHERE id = ? AND {UNSENT}", (translation_id,)
            ).fetchone()
            if row is None:
                return
            if row["status"] == "done" and row["translation_ja"] is None:
                _close_failed(self._conn, translation_id, _EXPIRED)
                continue
            if row["status"] == "done":
                messages = translation_messages(row["translation_ja"], cut_note=CUT_NOTE)
                part = row["sent_parts"] + 1
            else:  # 知らせは 1 通。和訳を途中まで送ってから期限が過ぎた行でも送る
                messages = [_NOTICES.get(row["failure"], FAILED_NOTICE)]
                part = 1
            finished = part == len(messages)
            # ⭐ 保存版は、読み終えたところ(最後の 1 通)にだけ付ける。知らせには付けない(GH#847)
            keep_item_id = row["item_id"] if finished and row["status"] == "done" else None
            message_id = self._send_reply(
                row["reply_to_message_id"], messages[part - 1], keep_item_id
            )
            if row["status"] == "done":
                # 送った数より先に残す。間で止まって送り直しても、どちらの通へのリプライも受け付ける
                record_reply_target(
                    self._conn,
                    self._chat_id,
                    message_id,
                    row["item_id"],
                    self._logger,
                    _extra(row["item_id"]),
                )
            self._conn.execute(
                "UPDATE item_translations SET sent_parts = ?, "
                f"sent_at = iif(?, {_NOW_UTC}, NULL) WHERE id = ?",
                (part, finished, translation_id),
            )
            if finished:
                self._logger.info(
                    f"和訳の依頼に返信した(状態={row['status']})", extra=_extra(row["item_id"])
                )


def _extra(item_id: int | None = None) -> dict[str, object]:
    extra: dict[str, object] = {"stage": "translate"}
    if item_id is not None:
        extra["item_id"] = item_id
    return extra
