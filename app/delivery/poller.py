"""受信デーモン intel poll(設計 04 §3, §5, §6 / 00 §2)。

- getUpdates long polling(50s)。offset は telegram_state に永続化し、再起動で
  取りこぼし・二重処理しない(at-least-once。同じ callback の signals は id で重複を防ぎ、
  感想は受信したリプライの chat_id・message_id で 1 回だけ記帳する。GH#193)。受信の内容を
  DB のロック競合で保存できなかった update は offset を進めず、次の poll で再処理する(GH#181)
- callback 処理順: ①認可(from.id)→ ②検証(item 実在+digests 帰属)→
  ③signals INSERT → ④結果に応じて answerCallbackQuery(記帳成功=記録しました /
  検証失敗・期限切れ・DB 失敗など記帳できなかった場合=警告。answer は 1 callback
  1回のため記帳を先に行う。ローカル SQLite はミリ秒オーダーで10秒失効に間に合う)→
  ⑤editMessageReplyMarkup で ✓
- message 処理(URL 投入。設計 02 §4 / 04 §5): owner のメッセージから http/https
  URL を抽出し(Telegram の entities を優先し、無ければ平文を補助的に解析。GH#227)、
  items(source=manual)へ投入して即 ACK。重複判定は canonical_url のみ
  (manual は本文が無く content_hash が空になるため 24h 内容 dedup の対象外)
- allowlist 不一致は WARN 1行(from.id・update 種別・受信時刻のみ。本文ペイロードは
  保存しない)で破棄し、応答も返さない(bot の存在を確認させない。設計 04 §6)。配信先でない
  chat の message も同じく破棄する
- 夜アンケート(`q1:`/`q2:`)と追い掛け(`f:`)、未消化一覧の skip と今すぐのボタン(`b:`。
  GH#349・GH#388)、朝の digest の記事の今すぐと和訳のボタン(`g:`。GH#388・GH#719)の callback も
  本デーモンで処理する(送信は surveys.py の内蔵タイマー)。追い掛けにも、今すぐ・和訳・
  詳しくのボタンを付ける(GH#720)。今すぐの依頼は台帳に積み、深掘りは別プロセスの
  `intel dig-now` が作る(DigNowWorker)。和訳の依頼も同じく台帳に積み、`intel translate` が作る
  (TranslateWorker)。詳しくは digest の記事の本文で、保存済みの分析から作れるので、本デーモンが
  その場で返信する
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

from app.config import Config
from app.db import is_permanent_db_error, is_transient_db_error
from app.db_lock import db_in_use
from app.delivery.answer_worker import AnswerWorker, DigNowWorker, TranslateWorker
from app.delivery.poller_backlog import (
    _BACKLOG_DISMISS_CODES,
    _BACKLOG_READ_CODES,
    _record_backlog_dismiss,
    _record_backlog_now,
    _record_backlog_old_bulk,
    _record_backlog_read,
    _record_backlog_skip,
    _record_digest_now,
    _record_read_confirm,
)
from app.delivery.poller_common import (
    _REACTION_VALUES,
)
from app.delivery.poller_dig_cards import (
    _DIG_DISMISS_CODES,
    _DIG_READ_CODES,
    _DIG_REQUESTS,
    _READ_CONFIRM_CODES,
    _record_dig_discuss,
    _record_dig_dismiss,
    _record_dig_read,
    _record_dig_request,
    _record_dig_translation,
)
from app.delivery.poller_focus import (
    _record_focus_toggle,
    _record_focus_x,
    _record_investigation,
)
from app.delivery.poller_followup import (
    _record_followup_detail,
    _record_followup_now,
    _record_followup_translation,
)
from app.delivery.poller_keep import (
    KEEP_CODES,
    KEEP_PREFIXES,
    _record_keep,
    _refresh_keep_button,
)
from app.delivery.poller_messages import (
    _WEEKLY_NOTE_SQL,
    NO_URL_GUIDE,
    _digest_note_recorded,
    _extract_urls,
    _handle_dig_card_reply,
    _handle_dig_reply,
    _handle_digest_note,
    _handle_item_note,
    _ingest_manual_urls,
    _insert_note,
    _latest_sent_digest_id,
    _message_key,
    _replied_dig_backlog,
    _replied_dig_thread,
    _replied_digest_id,
    _replied_item_id,
    _replied_weekly_question,
)
from app.delivery.poller_messages import (
    DIG_ACK_ANGLE_MAX_CHARS as DIG_ACK_ANGLE_MAX_CHARS,
)
from app.delivery.poller_messages import (
    DIG_ACK_MAX_CHARS as DIG_ACK_MAX_CHARS,
)
from app.delivery.poller_messages import (
    DIG_REPLY_GUIDE as DIG_REPLY_GUIDE,
)
from app.delivery.poller_signals import (
    _record_followup,
    _record_reaction,
    _record_survey,
    _survey_value,
)
from app.delivery.poller_translation import _record_digest_translation
from app.delivery.poller_weekly import (
    _record_profile_proposal,
    _record_weekly_answer,
)
from app.delivery.state import get_state, set_state
from app.delivery.surveys import (
    PROPOSAL_CODES,
    SentBacklogMessage,
    SentReadConfirm,
    run_due_timers,
    run_isolated,
)
from app.delivery.telegram import (
    LONG_POLL_S,
    DeliveryError,
    OversizedResponseError,
    TelegramApi,
)
from app.jst import JST
from app.weekly import ANSWER_CODES

OFFSET_KEY = "getupdates_offset"
POLLER_LAST_OK_KEY = "poller_last_ok_at"
POLLER_HEARTBEAT_INTERVAL_S = 300
POLLER_STALE_AFTER_S = 3600
RECONNECT_BACKOFF_S = 30  # 連続失敗時の再接続間隔(設計 05 §8)
# 受信の内容を DB の一時的な失敗(ロック競合)で保存できなかった同じ update を、やり直す回数
# (初回 + やり直し 3 回。設計 05 §8 の Telegram 送信のリトライ回数に揃える。GH#181)
TRANSIENT_RETRIES = 3
# 内蔵タイマーが失敗した後、次に試すまでの間隔(設計 05 §8。GH#224)。受信の周期とは別に数え、
# 送れない通知で Telegram を毎周期叩かない
TIMER_RETRY_S = 300
# 子が台帳を読み終えた後に積まれた仕事を、子の終了後すぐ拾うための待ち時間(GH#620)。
SHORT_POLL_S = 5

# SQLite の INTEGER の最大(callback_data の番号の上限)
_SQLITE_MAX_INT = 2**63 - 1


def poller_last_ok_at(conn: sqlite3.Connection) -> datetime | None:
    value = get_state(conn, POLLER_LAST_OK_KEY)
    if value is None:
        return None
    recorded = datetime.fromisoformat(value)
    if recorded.tzinfo is None:
        raise ValueError("poller_last_ok_at にタイムゾーンがない")
    return recorded.astimezone(UTC)


def poller_liveness(conn: sqlite3.Connection, now: datetime) -> tuple[bool, str]:
    """受信の停止疑いと、最後に成功した時刻の表示を返す。"""
    last_ok = poller_last_ok_at(conn)
    if last_ok is None:
        return True, "記録なし"
    last_ok_jst = last_ok.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S JST")
    return now.astimezone(UTC) - last_ok > timedelta(seconds=POLLER_STALE_AFTER_S), last_ok_jst


def run_poller(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    logger: logging.Logger,
    *,
    sleep: Callable[[float], None] = time.sleep,
    should_stop: Callable[[], bool] = lambda: False,
    now_fn: Callable[[], datetime] = lambda: datetime.now(JST),
    answer_worker: AnswerWorker | None = None,
    dig_now_worker: DigNowWorker | None = None,
    translate_worker: TranslateWorker | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """常駐ループ。失敗は即時再接続、連続失敗は30s間隔(設計 05 §8)。

    各周期で内蔵タイマー(夜アンケート・watchdog。設計 05 §1.2)→ getUpdates の順に
    実行する。通常の long poll は最大50sブロックするため、タイマーの発火粒度は約1分。
    動いている子に未処理の仕事が残る間だけ 5s に短縮し、次の見回りを早める。
    タイマーが失敗しても同じ周期の getUpdates は止めず、タイマーは TIMER_RETRY_S 後に
    試し直す(GH#224)。プロセス生存は launchd KeepAlive の責務。should_stop / now_fn /
    clock はテスト用の注入点。
    """
    if config.telegram.owner_user_id is None:
        raise DeliveryError("config.toml の [telegram].owner_user_id が未設定(設計 04 §6)")
    if config.telegram.owner_chat_id is None:
        # 夜アンケート・watchdog の送信先(plan #19)。起動時に fail fast
        raise DeliveryError("config.toml の [telegram].owner_chat_id が未設定(設計 04 §6)")
    if answer_worker is None:
        answer_worker = AnswerWorker(config.config_dir)
    if dig_now_worker is None:
        dig_now_worker = DigNowWorker(config.config_dir)
    if translate_worker is None:
        translate_worker = TranslateWorker(config.config_dir)
    logger.info("poller 起動", extra={"stage": "poll"})
    # 一時的な失敗で再処理を待つ update の、続けて失敗した回数(周期をまたいで持つ。GH#181)
    transient_failures: dict[int, int] = {}
    # 内蔵タイマーが最後に失敗した時刻(clock の値。成功したら None。GH#224)
    timer_failed_at: float | None = None
    # 子の見回りの名前と、想定外の例外で最後に失敗した時刻(clock の値。GH#743)
    sweep_failed_at: dict[str, float] = {}
    # 送れたのに台帳へ記録できなかった読んだのまとめ確認(周期をまたいで持つ。GH#399)
    unrecorded_read_confirms: list[SentReadConfirm] = []
    # 送れたのに台帳へ記録できなかった夜の一覧(周期をまたいで持つ。GH#471)
    unrecorded_backlog_messages: list[SentBacklogMessage] = []
    last_ok_written_at: datetime | None = None

    def record_get_updates_success() -> None:
        nonlocal last_ok_written_at
        now = now_fn().astimezone(UTC)
        if last_ok_written_at is not None and now - last_ok_written_at < timedelta(
            seconds=POLLER_HEARTBEAT_INTERVAL_S
        ):
            return
        try:
            set_state(conn, POLLER_LAST_OK_KEY, now.isoformat().replace("+00:00", "Z"))
        except sqlite3.OperationalError as e:
            if not is_transient_db_error(e):
                raise
            logger.warning(f"受信成功時刻を記録できない: {e}", extra={"stage": "poll"})
            return
        last_ok_written_at = now

    def sweep(worker: AnswerWorker | DigNowWorker | TranslateWorker, name: str) -> None:
        failed_at = sweep_failed_at.get(name)
        if failed_at is not None and clock() - failed_at < TIMER_RETRY_S:
            return
        if not run_isolated(conn, name, lambda: worker.sweep(conn, logger), logger, now_fn):
            sweep_failed_at[name] = clock()

    while not should_stop():
        try:
            # 質問への返事の取りこぼしを拾う(GH#126)。受信やタイマーが失敗する周期でも
            # 終わった子の回収と起動し直しを止めないよう、周期の最初に行う。1 つの想定外の例外で、
            # ほかの見回り・タイマー・受信を止めない(GH#743)
            sweep(answer_worker, "質問への返事の見回り")
            # 今すぐの深掘りも同じ(GH#388)。朝バッチの dig 段の間に押された依頼は、段が終わった
            # 後の周期で作る
            sweep(dig_now_worker, "今すぐの深掘りの見回り")
            sweep(translate_worker, "記事の和訳の見回り")  # GH#719
            if timer_failed_at is None or clock() - timer_failed_at >= TIMER_RETRY_S:
                timer_ok = _run_timers(
                    conn,
                    config,
                    api,
                    logger,
                    now_fn(),
                    unrecorded_read_confirms,
                    unrecorded_backlog_messages,
                    now_fn=now_fn,
                )
                timer_failed_at = None if timer_ok else clock()
            poll_timeout_s = LONG_POLL_S
            try:
                if any(
                    worker.has_pending_while_running(conn)
                    for worker in (answer_worker, dig_now_worker, translate_worker)
                ):
                    poll_timeout_s = SHORT_POLL_S
            except Exception as e:
                # 待ちの判定だけが失敗しても受信を続ける。通常の待ちに戻す。
                logger.warning(
                    f"子の未処理の確認に失敗: {type(e).__name__}: {e}",
                    extra={"stage": "poll"},
                )
            poll_once(
                conn,
                config,
                api,
                logger,
                now_fn=now_fn,
                answer_worker=answer_worker,
                dig_now_worker=dig_now_worker,
                translate_worker=translate_worker,
                transient_failures=transient_failures,
                on_get_updates_success=record_get_updates_success,
                poll_timeout_s=poll_timeout_s,
            )
        except DeliveryError as e:
            logger.error(f"getUpdates 失敗(30s 後に再接続): {e}", extra={"stage": "poll"})
            sleep(RECONNECT_BACKOFF_S)
        except sqlite3.OperationalError as e:
            # 朝バッチの VACUUM・backup と重なると busy_timeout(5s)超過で
            # "database is locked/busy" が出うる。これは一過性なので待って再開する
            # (クラッシュ→KeepAlive 再起動のループより穏当)。
            # それ以外(no such table 等のスキーマ破損)は恒久エラーなので握らず落とす
            # (KeepAlive が再起動し、doctor #3 で検知できる)。受信の内容を保存できなかった
            # update は、poll_once が offset を進めずにここへ投げ直す(待った後に、再配達で
            # 再処理する。GH#181)
            if not is_transient_db_error(e):
                raise
            logger.error(f"DB ロック競合(30s 後に再開): {e}", extra={"stage": "poll"})
            sleep(RECONNECT_BACKOFF_S)


def _run_timers(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    logger: logging.Logger,
    now: datetime,
    unrecorded_read_confirms: list[SentReadConfirm] | None = None,
    unrecorded_backlog_messages: list[SentBacklogMessage] | None = None,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> bool:
    """内蔵タイマーを実行し、成功したかを返す(GH#224)。

    送信の失敗・DB のロック競合・想定外の例外はここで受け止め、同じ周期の受信(getUpdates)を
    止めない(通知先 chat の誤りなどで送信だけが失敗し続けても、通知 1 通の不具合があっても、
    ボタン操作や URL 投入を受け取る。GH#731)。
    通知系は送れてから state を立てるので、呼び出し側が TIMER_RETRY_S 後に試し直す。
    恒久的な DB エラー(is_permanent_db_error)だけは握らず投げる(run_poller が落とす)。
    """
    try:
        with ExitStack() as held:
            if not run_isolated(
                conn,
                "DB の共有ロック",
                lambda: held.enter_context(db_in_use(conn)),
                logger,
                now_fn or (lambda: now),
            ):
                return False
            run_due_timers(
                conn,
                config,
                api,
                logger,
                now,
                unrecorded_read_confirms=unrecorded_read_confirms,
                unrecorded_backlog_messages=unrecorded_backlog_messages,
                now_fn=now_fn,
            )
    except DeliveryError:
        logger.error(
            f"内蔵タイマーの送信失敗({TIMER_RETRY_S}s 後に再試行)", extra={"stage": "poll"}
        )
        return False
    except Exception as e:
        if is_permanent_db_error(e):
            raise
        # 型と発生した場所は、失敗したタイマーごとに run_due_timers が残している
        what = (
            "内蔵タイマーの DB ロック競合"
            if is_transient_db_error(e)
            else "内蔵タイマーの想定外の例外"
        )
        logger.error(f"{what}({TIMER_RETRY_S}s 後に再試行)", extra={"stage": "poll"})
        return False
    return True


def poll_once(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    logger: logging.Logger,
    *,
    now_fn: Callable[[], datetime] = lambda: datetime.now(JST),
    answer_worker: AnswerWorker | None = None,
    dig_now_worker: DigNowWorker | None = None,
    translate_worker: TranslateWorker | None = None,
    transient_failures: dict[int, int] | None = None,
    on_get_updates_success: Callable[[], None] | None = None,
    poll_timeout_s: int = LONG_POLL_S,
) -> int:
    """getUpdates 1回分を処理し、処理した update 数を返す。

    受信の内容を DB の一時的な失敗(ロック競合)で保存できなかった update は、offset を進めずに
    例外を投げ直す(GH#181)。run_poller が待ってから同じ offset で取り直し、再配達された同じ
    update を再処理する(後ろの update も、その offset より後なので一緒に再配達される)。
    transient_failures は update_id → 続けて一時的に失敗した回数で、周期をまたいで run_poller が
    持つ。TRANSIENT_RETRIES 回やり直しても失敗する update は隔離して進める。
    """
    if transient_failures is None:
        transient_failures = {}
    offset = _load_offset(conn, logger)
    try:
        if poll_timeout_s == LONG_POLL_S:
            updates = api.get_updates(offset)
        else:
            updates = api.get_updates(offset, timeout=poll_timeout_s)
    except OversizedResponseError:
        logger.warning(
            "受信の応答が大きさの上限を超えたため 1 件ずつ取り直す", extra={"stage": "poll"}
        )
        updates = _get_one_update(conn, api, offset, poll_timeout_s, logger)
    if on_get_updates_success is not None:
        on_get_updates_success()
    for update in updates:
        update_id = update.get("update_id")
        if not isinstance(update_id, int):
            logger.warning("update_id のない update を破棄", extra={"stage": "poll"})
            continue
        # 個別 update の処理失敗は poller を殺さず、offset を進めて次へ
        # (poison update を無限再処理しない。プロセス終了は launchd KeepAlive の責務)。
        # ただし DB の一時的な失敗は、待てば保存できるので offset を進めない(GH#181)
        # 共有ロックは、処理した update を再配達させないよう、offset の保存まで持つ。file を開け
        # なければ、update を失敗として進めずに落ちる(再起動の後に再配達)
        with db_in_use(conn):
            try:
                handle_update(
                    conn,
                    config,
                    api,
                    update,
                    logger,
                    now_fn=now_fn,
                    answer_worker=answer_worker,
                    dig_now_worker=dig_now_worker,
                    translate_worker=translate_worker,
                )
            except Exception as e:
                if not is_transient_db_error(e):
                    logger.error(
                        f"update 処理失敗: update_id={update_id} {type(e).__name__}: {e}",
                        extra={"stage": "poll"},
                        exc_info=True,
                    )
                    _record_failed_update(conn, update, update_id, e, "permanent", logger)
                else:
                    failures = transient_failures.get(update_id, 0) + 1
                    if failures <= TRANSIENT_RETRIES:
                        transient_failures.clear()  # 再処理を待つのは常に先頭の未確認の 1 件
                        transient_failures[update_id] = failures
                        raise
                    # やり直しても保存できない update は隔離して進める(無限に再処理しない)。
                    # 本文は残さない(設計 04 §6 と同じく、update_id と種別だけ)
                    logger.warning(
                        f"一時的な保存の失敗が {failures} 回続いた update を隔離して進める: "
                        f"update_id={update_id} {type(e).__name__}: {e}",
                        extra={
                            "stage": "poll",
                            "extra": {
                                "update_id": update_id,
                                "keys": sorted(set(update) - {"update_id"}),
                            },
                        },
                    )
                    _record_failed_update(conn, update, update_id, e, "quarantined", logger)
            _save_offset(conn, update_id + 1)
        transient_failures.pop(update_id, None)
    return len(updates)


def _get_one_update(
    conn: sqlite3.Connection,
    api: TelegramApi,
    offset: int | None,
    poll_timeout_s: int,
    logger: logging.Logger,
) -> list[dict]:
    """先頭の 1 件だけを取り直す(残りは次の周期で受け取る)。

    1 件でも上限を超えるなら、応答の先頭から読めた番号で失敗を記録し、次の番号へ進める。番号を
    読めない応答(エラーの応答など)では、どの update を飛ばすかが決まらないので、何も変えずに
    投げ直す(run_poller が待ってから、同じ所から受け取り直す)。
    """
    try:
        return api.get_updates(offset, timeout=poll_timeout_s, limit=1)
    except OversizedResponseError as e:
        update_id = e.first_update_id
        if update_id is None:
            raise
        with db_in_use(conn):
            _record_failed_update(conn, {}, update_id, e, "permanent", logger)
            _save_offset(conn, update_id + 1)
        logger.error(
            f"大きさの上限を超える update を飛ばす: update_id={update_id}", extra={"stage": "poll"}
        )
        return []


def _record_failed_update(
    conn: sqlite3.Connection,
    update: dict,
    update_id: int,
    error: Exception,
    failure_path: str,
    logger: logging.Logger,
) -> None:
    if "callback_query" in update:
        kind = "callback_query"
    elif "message" in update or "edited_message" in update:
        kind = "message"
    else:
        kind = "other"
    try:
        conn.execute(
            "INSERT INTO failed_updates (update_id, update_kind, error_class, failure_path) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(update_id) DO NOTHING",
            (update_id, kind, type(error).__name__, failure_path),
        )
    except Exception as record_error:
        # 記録の障害で poison update を再処理しない。例外の本文も残さない。
        logger.warning(
            "処理失敗 update の記録に失敗: update_id=%s error=%s",
            update_id,
            type(record_error).__name__,
            extra={"stage": "poll"},
        )


def handle_update(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    update: dict,
    logger: logging.Logger,
    *,
    now_fn: Callable[[], datetime] = lambda: datetime.now(JST),
    answer_worker: AnswerWorker | None = None,
    dig_now_worker: DigNowWorker | None = None,
    translate_worker: TranslateWorker | None = None,
) -> None:
    callback = update.get("callback_query")
    if isinstance(callback, dict):
        _handle_callback(
            conn,
            config,
            api,
            callback,
            logger,
            now_fn=now_fn,
            answer_worker=answer_worker,
            dig_now_worker=dig_now_worker,
            translate_worker=translate_worker,
        )
        return
    message = update.get("message")
    if isinstance(message, dict):
        _handle_message(
            conn, config, api, message, logger, now=now_fn(), answer_worker=answer_worker
        )
        return
    logger.info(
        "未対応の update 種別を破棄",
        extra={"stage": "poll", "extra": {"keys": sorted(set(update) - {"update_id"})}},
    )


def _handle_callback(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    callback: dict,
    logger: logging.Logger,
    *,
    now_fn: Callable[[], datetime],
    answer_worker: AnswerWorker | None = None,
    dig_now_worker: DigNowWorker | None = None,
    translate_worker: TranslateWorker | None = None,
) -> None:
    # 外部 API 由来のネスト値は形を仮定しない(型不正は未認可と同じ扱いで破棄)
    sender = callback.get("from")
    from_id = sender.get("id") if isinstance(sender, dict) else None
    if not isinstance(from_id, int) or from_id != config.telegram.owner_user_id:
        # 本文ペイロード・raw な異常値は書かない(untrusted data をログに拡散しない。
        # 設計 04 §6)。from_id は int 検証済みのときだけ記録する
        logger.warning(
            "allowlist 外の callback を破棄",
            extra={
                "stage": "poll",
                "extra": {
                    "from_id": from_id if isinstance(from_id, int) else None,
                    "from_type": type(from_id).__name__,
                    "kind": "callback_query",
                },
            },
        )
        return

    callback_id = callback.get("id")
    if not isinstance(callback_id, str):
        logger.warning("id のない callback を破棄", extra={"stage": "poll"})
        return

    # callback_data 種別のディスパッチ(形式の正本は設計 04 §3。64バイト以内・3要素)
    data = callback.get("data")
    parts = data.split(":") if isinstance(data, str) and len(data.encode()) <= 64 else []
    # 数字の引数は ASCII の数字で、SQLite の整数に収まるものだけ。str.isdigit は ² なども通し
    # (int にできない)、大きすぎる番号は照合で OverflowError になるので、不正形式として扱う
    if (
        len(parts) == 3
        and parts[1].isdigit()
        and (not parts[1].isascii() or int(parts[1]) > _SQLITE_MAX_INT)
    ):
        parts = []
    if len(parts) == 3:
        prefix, arg, code = parts
        if prefix == "s" and arg.isdigit() and code in _REACTION_VALUES:
            _record_reaction(conn, api, callback, callback_id, int(arg), code, logger)
            return
        survey_value = _survey_value(prefix, code) if prefix in ("q1", "q2") else None
        if survey_value is not None and re.fullmatch(r"\d{8}", arg):
            _record_survey(
                conn,
                api,
                callback,
                callback_id,
                prefix,
                arg,
                code,
                survey_value,
                logger,
                now=now_fn(),
            )
            return
        if prefix == "f" and arg.isdigit() and code in ("y", "n"):
            _record_followup(conn, config, api, callback, callback_id, int(arg), code, logger)
            return
        # 追い掛けの ⚡ 今すぐ(w)・🇯🇵 和訳(j)・📖 詳しく(m)。GH#720
        if prefix == "f" and arg.isdigit() and code == "w":
            _record_followup_now(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                logger,
                now_fn(),
                dig_now_worker,
            )
            return
        if prefix == "f" and arg.isdigit() and code == "m":
            if _record_followup_detail(conn, config, api, callback, callback_id, int(arg), logger):
                _refresh_keep_button(conn, config, api, callback, prefix, int(arg), logger)
            return
        if prefix == "f" and arg.isdigit() and code == "j":
            _record_followup_translation(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                logger,
                translate_worker,
            )
            return
        if prefix == "d" and arg.isdigit() and code in _DIG_REQUESTS:
            if _record_dig_request(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                code,
                logger,
                now_fn(),
                answer_worker,
            ):
                _refresh_keep_button(conn, config, api, callback, prefix, int(arg), logger)
            return
        if prefix == "d" and arg.isdigit() and code == "t":
            _record_dig_discuss(conn, config, api, callback, callback_id, int(arg), logger)
            return
        if prefix == "d" and arg.isdigit() and code == "j":
            if _record_dig_translation(conn, config, api, callback, callback_id, int(arg), logger):
                _refresh_keep_button(conn, config, api, callback, prefix, int(arg), logger)
            return
        if prefix == "d" and arg.isdigit() and code in _DIG_READ_CODES:
            _record_dig_read(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                _DIG_READ_CODES[code],
                logger,
                now_fn(),
            )
            return
        if prefix == "d" and arg.isdigit() and code in _DIG_DISMISS_CODES:
            _record_dig_dismiss(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                _DIG_DISMISS_CODES[code],
                logger,
            )
            return
        if prefix == "b" and arg.isdigit() and code == "p":
            _record_backlog_skip(conn, config, api, callback, callback_id, int(arg), logger)
            return
        if prefix == "b" and arg.isdigit() and code in _BACKLOG_READ_CODES:
            _record_backlog_read(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                _BACKLOG_READ_CODES[code],
                logger,
                now_fn(),
            )
            return
        # 古い記事の枠の「まとめて不要」(GH#449)。対象は押した 1 通の台帳の old_item_ids
        if prefix == "b" and arg == "0" and code == "z":
            _record_backlog_old_bulk(conn, config, api, callback, callback_id, logger)
            return
        if prefix == "b" and arg.isdigit() and code in _BACKLOG_DISMISS_CODES:
            _record_backlog_dismiss(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                _BACKLOG_DISMISS_CODES[code],
                logger,
            )
            return
        if prefix == "c" and (
            (arg.isdigit() and code in _READ_CONFIRM_CODES) or (arg == "0" and code == "a")
        ):
            _record_read_confirm(
                conn, config, api, callback, callback_id, arg, code, logger, now_fn()
            )
            return
        if prefix == "b" and arg.isdigit() and code == "n":
            _record_backlog_now(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                logger,
                now_fn(),
                dig_now_worker,
            )
            return
        # ⭐ 保存版(GH#757)。朝の記事(g)・深掘りカード(d)・追い掛け(f)と、和訳・詳しく・返事
        # (a。GH#847)で共通の操作
        if prefix in KEEP_PREFIXES and arg.isdigit() and code in KEEP_CODES:
            _record_keep(
                conn,
                config,
                api,
                callback,
                callback_id,
                prefix,
                int(arg),
                KEEP_CODES[code],
                logger,
            )
            return
        if prefix == "g" and arg.isdigit() and code == "n":
            _record_digest_now(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                logger,
                now_fn(),
                dig_now_worker,
            )
            return
        if prefix == "g" and arg.isdigit() and code == "j":
            _record_digest_translation(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                logger,
                translate_worker,
            )
            return
        # ASCII の数字だけ(isdigit は int にできない数字の文字も通す)。N はヘッダの件数まで
        if prefix == "e" and re.fullmatch(r"[0-9]{1,9}", arg) and re.fullmatch(r"[0-9]", code):
            _record_investigation(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                int(code),
                logger,
                dig_now_worker,
            )
            return
        # 週の仮説の問いへの答え(GH#440)。N は weekly_questions の id(ASCII の数字)
        if prefix == "w" and re.fullmatch(r"[0-9]{1,9}", arg) and code in ANSWER_CODES:
            _record_weekly_answer(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                ANSWER_CODES[code],
                logger,
                now=now_fn(),
            )
            return
        # 週の仮説の答えから送った、関心プロファイルに足す案(GH#440 の 2 本目)。N は案の id
        if prefix == "p" and re.fullmatch(r"[0-9]{1,9}", arg) and code in PROPOSAL_CODES:
            _record_profile_proposal(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                PROPOSAL_CODES[code],
                logger,
                now=now_fn(),
            )
            return
        # 今の重点で X の検索の枠を入れ替える案(GH#433 の 6 本目)。N は案の id。3 つ目は入れ替える
        # 枠の番号(1〜3)・入れない(n)・元に戻す(r)
        if prefix == "x" and re.fullmatch(r"[0-9]{1,9}", arg) and re.fullmatch(r"[1-3nr]", code):
            _record_focus_x(
                conn, config, api, callback, callback_id, int(arg), code, logger, now=now_fn()
            )
            return
        # ヘッダの今の重点を外す(t)・戻す(u)。N は写しの番号(1 桁の ASCII の数字。GH#433)
        if (
            prefix in ("t", "u")
            and re.fullmatch(r"[0-9]{1,9}", arg)
            and re.fullmatch(r"[0-9]", code)
        ):
            _record_focus_toggle(
                conn,
                config,
                api,
                callback,
                callback_id,
                int(arg),
                int(code),
                dismiss=prefix == "t",
                logger=logger,
                now=now_fn(),
            )
            return
    # 不正形式・未対応 prefix は記帳せずログのみ(設計 04 §3)。応答は返して
    # スピナーだけ止める(認可済み owner の誤操作・旧形式を無限に回さない)
    api.answer_callback_query(callback_id)
    logger.warning("未対応の callback_data を破棄", extra={"stage": "poll"})


def _handle_message(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    message: dict,
    logger: logging.Logger,
    *,
    now: datetime,
    answer_worker: AnswerWorker | None = None,
) -> None:
    """owner メッセージからの URL 投入(設計 02 §4 / 04 §5)。"""
    sender = message.get("from")
    from_id = sender.get("id") if isinstance(sender, dict) else None
    if not isinstance(from_id, int) or from_id != config.telegram.owner_user_id:
        logger.warning(
            "allowlist 外の message を破棄",
            extra={
                "stage": "poll",
                "extra": {
                    "from_id": from_id if isinstance(from_id, int) else None,
                    "from_type": type(from_id).__name__,
                    "kind": "message",
                },
            },
        )
        return

    # 受け付けるのは、設定した配信先の chat の発言だけ。ほかの chat では、本人の発言でも
    # 取り込まず、返信もしない(設計 04 §6)
    chat = message.get("chat")
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    if type(chat_id) is not int or chat_id != config.telegram.owner_chat_id:
        logger.warning(
            "配信先でない chat の message を破棄",
            extra={"stage": "poll", "extra": {"kind": "message"}},
        )
        return

    def reply(text: str) -> None:
        api.send_message(chat_id, text)

    text = message.get("text")
    # digest メッセージへのリプライ = 感想キャプチャ(記事 = GH#92 / ヘッダ = GH#96)。
    # 感想の正本は item_notes / digest_notes(Obsidian へは朝バッチ export が投影)。
    # リプライでは URL 取込をしない(感想内の URL は感想の一部)。リプライでないメッセージと、
    # 残す先のダイジェストがまだ無いときのリプライは、URL 投入へ。message_id は chat 単位なので、
    # 上の chat の照合が、別の chat の同じ message_id との取り違えも防ぐ
    if isinstance(text, str) and text.strip():
        if _digest_note_recorded(conn, chat_id, message):
            logger.info("記録済みのダイジェスト感想の再配達を破棄", extra={"stage": "poll"})
            return
        # 深掘りカード・その返事・カードの和訳へのリプライ = 質問・感想(GH#126・GH#841。
        # take の記録は GH#106)
        thread = _replied_dig_thread(conn, message.get("reply_to_message"), chat_id)
        if thread is not None:
            _handle_dig_card_reply(
                conn,
                config,
                thread,
                message,
                chat_id,
                text.strip(),
                reply,
                logger,
                now,
                answer_worker,
            )
            return
        note_item_id = _replied_item_id(conn, message.get("reply_to_message"), chat_id)
        if note_item_id is not None:
            _handle_item_note(conn, note_item_id, message, chat_id, text.strip(), reply, logger)
            return
        note_digest_id = _replied_digest_id(conn, message.get("reply_to_message"))
        if note_digest_id is not None:
            _handle_digest_note(conn, note_digest_id, message, chat_id, text.strip(), reply, logger)
            return
        # 週の仮説の問いへのリプライ = 補足(GH#440)。次の週の仮説の材料にする
        weekly_question_id = _replied_weekly_question(conn, message.get("reply_to_message"))
        if weekly_question_id is not None:
            recorded = _insert_note(
                conn, _WEEKLY_NOTE_SQL, weekly_question_id, text.strip(), chat_id, message
            )
            conn.commit()
            log_extra = {"stage": "poll", "extra": {"question_id": weekly_question_id}}
            if not recorded:
                logger.info("記録済みの仮説の補足の再配達を破棄", extra=log_extra)
                return
            logger.info("仮説の補足を記録", extra=log_extra)
            reply("📝 補足を記録しました。来週の仮説の材料にします")
            return
        # 未消化 🔖 一覧へのリプライ = 深掘り指定(GH#104 / 設計 06 §2)。
        if _replied_dig_backlog(conn, message.get("reply_to_message")):
            _handle_dig_reply(conn, text.strip(), chat_id, message, reply, logger)
            return
        # 行き先の決まらないリプライも感想として残す。本人はリプライの形でだけ感想を書くので、
        # URL があっても投入しない(GH#844)。番号が正の整数でなければ、リプライとして扱わない
        replied_to = message.get("reply_to_message")
        replied_id = _message_key(replied_to) if isinstance(replied_to, dict) else None
        if replied_id is not None and replied_id > 0:
            latest_digest_id = _latest_sent_digest_id(conn)
            if latest_digest_id is not None:
                _handle_digest_note(
                    conn,
                    latest_digest_id,
                    message,
                    chat_id,
                    text.strip(),
                    reply,
                    logger,
                    unmatched=True,
                )
                return

    urls = _extract_urls(text, message.get("entities")) if isinstance(text, str) else []
    if not urls:
        # どの記事か分からず、何も記録しない。本文は残さない(GH#841)
        replied = message.get("reply_to_message") is not None
        logger.info(
            "記録しないメッセージに案内を返す", extra={"stage": "poll", "extra": {"reply": replied}}
        )
        reply(NO_URL_GUIDE)
        return

    inserted, known = _ingest_manual_urls(conn, urls, logger)
    if inserted:
        note = f"(ほか{known}件は投入済み)" if known else ""
        reply(f"✅ {inserted}件受け付けました。明朝のダイジェストで分析します{note}")
    elif known:
        reply(f"投入済みです({known}件)")
    else:
        # 抽出はされたが全件が正規化 reject(userinfo・不正ポート・host なし等)
        reply("有効な URL がありませんでした")


def _load_offset(conn: sqlite3.Connection, logger: logging.Logger) -> int | None:
    value = get_state(conn, OFFSET_KEY)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        # 破損・手編集された offset で poller を落とさない。None(offset なし)で
        # 再開すると未確認 update が再配達される(at-least-once で安全側)
        logger.warning(
            f"telegram_state の offset が不正なためリセット: {value[:20]!r}",
            extra={"stage": "poll"},
        )
        return None


def _save_offset(conn: sqlite3.Connection, offset: int) -> None:
    set_state(conn, OFFSET_KEY, str(offset))
