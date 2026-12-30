"""Telegram 配信(設計 04 §1〜2 / 05 §8)。

- Bot API は httpx 直叩き。parse_mode=HTML。エスケープ規定: テキストノードは
  `& < >`、属性値はさらに `"` `'`(canonical_url は外部制御可能なため属性破壊を防ぐ)
- リンクプレビューは全送信で止める(link_preview_options。GH#377)
- 構成: ヘッダ1通+アイテム最大 `digest.max_items` 通(1アイテム=1メッセージ。
  ボタンをアイテム単位に付けるため)
- 冪等性: `digest_messages` 台帳(今の世代の行。GH#190)にある message は再送しない
  (部分再送)。全通完了で `digests.delivery_status='sent'` + `sent_at`。途中失敗は 'failed' を
  記録して例外。
  同じ DB への配信は DB の隣の `<DB>.deliver.lock`(flock。app/deliver_lock.py)で直列化する
  (GH#192)。digest の --force の置換も同じロックで配信と直列にする(GH#333)。送信できた
  message の記帳に失敗したら記帳だけをやり直し、それでも駄目なら message_id をログに残して
  止める(GH#225)
- token は `.env` の TELEGRAM_BOT_TOKEN。URL に token が入るため、httpx の例外を
  そのまま伝播させない(sanitize して再送出)
"""

from __future__ import annotations

import html
import json
import logging
import random
import re
import sqlite3
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime
from urllib.parse import urlsplit

import httpx

from app.config import Config
from app.deliver_lock import delivery_lock
from app.dig import items_with_material
from app.digest.builder import BOOKMARK_SECTION_MAX
from app.http import FatalError, FetchDeadlineError, ResponseTooLargeError, request_bounded
from app.item_keep import is_kept, kept_items
from app.item_translation_ledger import translatable_items
from app.language import language_mark
from app.models import (
    EXTRACTION_FAILED_NOTE,
    FOCUS_HEADING,
    FOCUS_MAX_TOPICS,
    NEWS_HEADING,
    NEWS_MAX_EVENTS,
    NEWS_MAX_LINKS,
    FocusEntry,
    NewsEntry,
    NewsEvent,
    NewsLink,
    focus_names,
    link_host,
    parse_focus_json,
    parse_news_json,
)
from app.withdrawals import ERASED, is_withdrawn_item, withdrawn_item

TELEGRAM_API_BASE = "https://api.telegram.org"
ENV_BOT_TOKEN = "TELEGRAM_BOT_TOKEN"

TIMEOUT_S = 30  # 設計 05 §8
MAX_RETRIES = 3  # 初回 + リトライ3回(同上)
MAX_RETRY_AFTER_S = 30  # 429 の待機上限(同上)
BACKOFF_S = (1.0, 2.0, 4.0)
LONG_POLL_S = 50  # getUpdates の long polling 秒(設計 05 §8)
ALLOWED_UPDATES = ["message", "callback_query"]  # 受信デーモンが処理する update の種類
# getUpdates の成功の応答の先頭。上限を超えて全部は読めない応答から、最初の update の番号だけを取る
_FIRST_UPDATE = re.compile(
    rb'\s*\{\s*"ok"\s*:\s*true\s*,\s*"result"\s*:\s*\[\s*\{\s*"update_id"\s*:\s*([0-9]+)\s*[,}]'
)

# 送信できた message の記帳だけのやり直し(GH#225)。待ちは BACKOFF_S
RECORD_RETRIES = 3

# 送信が恒久失敗しないよう、これより長い URL には本文のリンクも URL のボタンも付けない
_URL_MAX = 2048

# 1通の上限(概算。頭の番号は数えない)。超過は要約側で吸収(設計 04 §2)
ITEM_TEXT_MAX_CHARS = 1000
# タイトルは RSS 由来で長さ未検証。異常に長い1件で Telegram の 4096 字上限を超えて
# 配信全体が failed になるのを防ぐ(通常のタイトルはこの上限に届かない)
TITLE_MAX_CHARS = 300
# ソース名(sources.name)は運用者が手で入れる値で長さ未検証。タイトルと同じ理由で切る
# (通常の名前はこの上限に届かない。GH#356)
SOURCE_NAME_MAX_CHARS = 80
# 今日の IT ニュース(GH#413)の各欄の上限。escape_and_truncate で UTF-16 の code unit で数えて切る
# (見出し・要約は LLM の出力、リンクの文字は外部由来の host 名で、どれも長さを検証していない)。
# 上限いっぱいの出来事 6 件と 🔖 保存節を合わせても、ヘッダ 1 通は 4096 字に収まる
NEWS_LABEL_MAX_CHARS = 40
NEWS_SUMMARY_MAX_CHARS = 160
NEWS_LINK_LABEL_MAX_CHARS = 40
# 今の重点(GH#433)の名前の上限。名前は外部の本文から LLM が作った文で長さを検証していないので、
# escape_and_truncate で UTF-16 の code unit で数えて切る(5 個でも 200 字ほど)
FOCUS_NAME_MAX_CHARS = 30

# 🔖 保存節(GH#99)のタイトル上限。ヘッダ 1 通に同梱するため短めに取り、可視テキストを
# 4096 字制限に収める(URL は href 側で不算入)。表示件数上限は builder と共通
BOOKMARK_TITLE_MAX_CHARS = 80

# 深掘りカードへの質問への返事(GH#126)の 1 通の上限。Telegram の 4096 字に余裕を残す
ANSWER_TEXT_MAX_CHARS = 4000

# すべての送信でリンクプレビューを止める(GH#377。Bot API 7.0+ の link_preview_options)。
# 本文には LLM 出力や外部記事の文字列が入り、任意の URL を含みうる。プレビューがあると、
# 本人が開かなくても Telegram のサーバーがその URL を取りに行く。リンクは押せるまま残す
_LINK_PREVIEW_OPTIONS = json.dumps({"is_disabled": True})

_WEEKDAYS_JA = "月火水木金土日"

# 反応ボタン(callback_data 形式の正本は設計 04 §3)
_REACTION_BUTTONS = (
    ("👍 価値あり", "up"),
    ("🔖 深掘り", "dig"),
    ("✅ 既知", "knw"),
    ("👎 不要", "no"),
)
# digest の記事の今すぐのボタン(GH#388。callback_data `g:{item_id}:n` の正本は設計 04 §3)
_DIG_NOW_LABEL = "⚡ 今すぐ深掘り"
# 和訳のボタン。digest の記事(GH#719。callback_data `g:{item_id}:j`)と深掘りカード(GH#708)で共通
_TRANSLATION_LABEL = "🇯🇵 和訳"
# 保存版のボタン(GH#757)。digest の記事(`g:{item_id}`)・深掘りカード(`d:{dig_result_id}`)・追い掛け
# (`f:{item_id}`)と、和訳・詳しく・返事(`a:{item_id}`。GH#847)で共通。code は k(保存版にする)と
# o(外す)で、正本は設計 04 §3
_KEEP_LABEL = "⭐ 保存版"
_KEEP_CODE = {False: "k", True: "o"}  # 今の状態(保存版にしてあるか)→ 押したときの操作
# 反応の行の下のボタンは、1 行に 2 つまで(3 つ並べると、携帯の幅で文言が切れる。GH#720)
_EXTRA_PER_ROW = 2
# ヘッダの出来事の調査のボタン(GH#415 の 4 本目。callback_data `e:{digest_id}:{N}` の正本は設計
# 04 §3)。N はヘッダの今日の IT ニュースの番号。1 行に 3 つまで並べる
INVESTIGATE_LABEL = "🔎 {n}"
_INVESTIGATE_PER_ROW = 3
# ヘッダの今の重点を外す・戻すボタン(GH#433 の 3 本目。callback_data `t:{digest_id}:{N}`(外す)と
# `u:{digest_id}:{N}`(戻す)の正本は設計 04 §3)。N は台帳のヘッダの行の写し
# (digest_messages.focus_json)の何番目か。名前は外部の本文から LLM が作った文なので、1 行に潰して
# 短く切る(ボタンの文字は HTML でない)。外した話題のボタンは「戻す」にする
FOCUS_DISMISS_LABEL = "🎯 外す: {name}"
FOCUS_RESTORE_LABEL = "↩️ 戻す: {name}"
FOCUS_BUTTON_NAME_MAX = 12
_FOCUS_PER_ROW = 2


class DeliveryError(Exception):
    """配信の失敗(設定不備・API エラー・リトライ上限)。"""


class OversizedResponseError(DeliveryError):
    """Bot API の応答が大きさの上限(app.http.MAX_RESPONSE_BYTES)を超えた。

    first_update_id は、getUpdates の成功の応答の先頭にある update の番号。応答の先頭から読めた
    ときだけ入る(エラーの応答や、形の違う応答では None)。
    """

    def __init__(self, message: str, *, first_update_id: int | None = None):
        super().__init__(message)
        self.first_update_id = first_update_id


class TelegramApi:
    """Bot API の薄いラッパ。テストは transport(httpx.MockTransport)を注入する。"""

    def __init__(
        self,
        token: str,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sleep = sleep
        self._clock = clock
        self._client = httpx.Client(
            base_url=f"{TELEGRAM_API_BASE}/bot{token}",
            transport=transport,
            trust_env=False,
            timeout=TIMEOUT_S,
        )

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict | None = None,
        reply_to_message_id: int | None = None,
    ) -> int:
        """sendMessage を実行し message_id を返す。リトライ規約は設計 05 §8。"""
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            # 本文を送る口はここだけ。呼び出し側で外せないようここで必ず付ける(GH#377)
            "link_preview_options": _LINK_PREVIEW_OPTIONS,
        }
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup)
        if reply_to_message_id is not None:
            # 返信先が消されていても送る(返事そのものを落とさない)
            payload["reply_parameters"] = json.dumps(
                {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
            )
        result = self._post("sendMessage", payload)
        if not isinstance(result, dict):
            raise DeliveryError(f"sendMessage の応答形が不正: {type(result).__name__}")
        message_id = result.get("message_id")
        if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id < 1:
            raise DeliveryError("sendMessage の応答の message_id が不正")
        return message_id

    def get_me(self) -> dict:
        """getMe(token 有効性検査。doctor #4)。bot 情報 dict を返す。"""
        result = self._post("getMe", {})
        if not isinstance(result, dict):
            raise DeliveryError(f"getMe の応答形が不正: {type(result).__name__}")
        return result

    def get_updates(
        self, offset: int | None, *, timeout: int = LONG_POLL_S, limit: int | None = None
    ) -> list[dict]:
        """getUpdates(long polling。通常 50s。設計 05 §8)。update の list を返す。

        受け取る種類は、処理する 2 つ(ALLOWED_UPDATES)に限る。limit は 1 回に受け取る件数で、
        None なら Telegram の既定(100 件まで)。
        """
        payload: dict[str, object] = {
            "timeout": timeout,
            "allowed_updates": json.dumps(ALLOWED_UPDATES),
        }
        if offset is not None:
            payload["offset"] = offset
        if limit is not None:
            payload["limit"] = limit
        # read timeout は long poll 秒より長く取る(通常の 30s では poll 中に切れる)
        result = self._post("getUpdates", payload, timeout=timeout + 10)
        if not isinstance(result, list):
            raise DeliveryError(f"getUpdates の応答形が不正: {type(result).__name__}")
        for index, update in enumerate(result):
            if not isinstance(update, dict):
                raise DeliveryError(f"getUpdates の応答に不正な update がある: index={index}")
            update_id = update.get("update_id")
            if not isinstance(update_id, int) or isinstance(update_id, bool):
                raise DeliveryError(f"getUpdates の応答に不正な update がある: index={index}")
        return result

    def answer_callback_query(self, callback_query_id: str, *, text: str | None = None) -> None:
        """answerCallbackQuery(10秒失効対策の即時応答。設計 04 §3)。"""
        payload: dict[str, object] = {"callback_query_id": callback_query_id}
        if text is not None:
            payload["text"] = text
        self._post("answerCallbackQuery", payload)

    def edit_message_reply_markup(self, chat_id: int, message_id: int, reply_markup: dict) -> None:
        """editMessageReplyMarkup(選択状態 ✓ の盤面差し替え。設計 04 §3)。"""
        self._post(
            "editMessageReplyMarkup",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": json.dumps(reply_markup),
            },
        )

    def _post(
        self, method: str, payload: dict[str, object], *, timeout: float | None = None
    ) -> object:
        # timeout=None は httpx では「無制限」の意味になるため、未指定は client 既定に倒す
        request_timeout = timeout if timeout is not None else TIMEOUT_S
        last_error = "不明"
        for attempt in range(MAX_RETRIES + 1):
            try:
                response = request_bounded(
                    self._client,
                    "POST",
                    f"/{method}",
                    data=payload,
                    timeout=request_timeout,
                    deadline_s=request_timeout + 30,
                    clock=self._clock,
                )
            except ResponseTooLargeError as e:
                first = _FIRST_UPDATE.match(e.head)
                raise OversizedResponseError(
                    f"Telegram {method} の応答が失敗: {type(e).__name__}",
                    first_update_id=int(first[1]) if first else None,
                ) from None
            except (FetchDeadlineError, FatalError) as e:
                raise DeliveryError(f"Telegram {method} の応答が失敗: {type(e).__name__}") from None
            except httpx.HTTPError as e:
                # httpx 例外の repr は token 入り URL を含みうるため型名だけ持ち越す
                last_error = f"transport エラー: {type(e).__name__}"
                self._backoff(attempt)
                continue
            body = self._parse_body(response)
            if body.get("ok") is True:
                # result の形は method 依存(dict / list / bool)。検証は呼び出し側
                return body.get("result")
            last_error = f"HTTP {response.status_code}: {body.get('description', '(説明なし)')}"
            if response.status_code == 429:
                self._wait_retry_after(method, body, attempt)
                continue
            if 500 <= response.status_code <= 599:
                self._backoff(attempt)
                continue
            # 4xx(chat 不在・パース不能等)は恒久エラー。リトライしない
            raise DeliveryError(f"Telegram {method} が失敗: {last_error}")
        raise DeliveryError(f"Telegram {method} がリトライ上限で失敗: {last_error}")

    @staticmethod
    def _parse_body(response: httpx.Response) -> dict:
        try:
            body = response.json()
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}

    def _wait_retry_after(self, method: str, body: dict, attempt: int) -> None:
        if attempt >= MAX_RETRIES:
            return
        parameters = body.get("parameters")
        retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
        if isinstance(retry_after, int) and retry_after >= 0:
            if retry_after > MAX_RETRY_AFTER_S:
                raise DeliveryError(
                    f"Telegram {method} の retry_after {retry_after}s は"
                    f"上限 {MAX_RETRY_AFTER_S}s を超える"
                )
            self._sleep(retry_after)
        else:
            self._backoff(attempt)

    def _backoff(self, attempt: int) -> None:
        if attempt < MAX_RETRIES:
            self._sleep(BACKOFF_S[attempt] + random.random())


def create_api(env: dict[str, str]) -> TelegramApi:
    """`.env` から TelegramApi を組み立てる(token 欠落は fail fast)。"""
    token = env.get(ENV_BOT_TOKEN)
    if not token:
        raise DeliveryError(f".env に {ENV_BOT_TOKEN} がない(設計 05 §6)")
    return TelegramApi(token)


def deliver_digest(
    conn: sqlite3.Connection,
    config: Config,
    api: TelegramApi,
    digest_id: int,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """digest を配信し、送信した message 数を返す(送信済みは 0)。

    台帳(digest_messages)に無い message のみ送る部分再送。1通送るごとに台帳へ
    コミットし、途中失敗しても送信済み分を二重送信しない。台帳の確認から送信・記帳までは
    同じ DB への配信どうしで直列化し、朝バッチと手動の `intel deliver` が重なっても、後の側は
    先の側の記帳を読んでから判断する(GH#192)。sleep は記帳のやり直しの待ち(GH#225)。
    """
    if config.telegram.owner_chat_id is None:
        raise DeliveryError("config.toml の [telegram].owner_chat_id が未設定(設計 04 §6)")
    # 置換(digest の --force)も同じロックを取るので、配信の途中で内容と台帳の世代が
    # 置き換わらない(GH#333)。ロックは記帳と完了の更新(sent / failed)まで持つ
    with delivery_lock(
        conn,
        logger,
        run_id=run_id,
        stage="deliver",
        wait_message="別の配信が実行中のため、終わるのを待つ",
    ):
        return _deliver_locked(
            conn, config, config.telegram.owner_chat_id, api, digest_id, logger, run_id, sleep
        )


def _deliver_locked(
    conn: sqlite3.Connection,
    config: Config,
    chat_id: int,
    api: TelegramApi,
    digest_id: int,
    logger: logging.Logger,
    run_id: str | None,
    sleep: Callable[[float], None],
) -> int:
    """deliver_digest の本体(delivery_lock の中で呼ぶ)。"""
    digest = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    if digest is None:
        raise DeliveryError(f"digest id={digest_id} が存在しない")
    if digest["delivery_status"] == "sent":
        logger.info(
            "配信済みのため skip",
            extra={"run_id": run_id, "stage": "deliver"},
        )
        return 0

    item_ids: list[int] = json.loads(digest["item_ids"])
    items = _load_items(conn, item_ids)
    sent_item_ids, header_sent = _load_ledger(conn, digest_id)
    # 今すぐのボタン(GH#388)は、深掘りの段が動いていて、本文が材料に足りる記事にだけ付ける
    now_ids = items_with_material(conn, config, item_ids) if config.dig.daily_cap > 0 else set()
    # 和訳のボタン(GH#719)は、日本語以外の Web の記事にだけ付ける(X の投稿には付けない)
    translation_ids = translatable_items(conn, config, item_ids)
    kept_ids = kept_items(conn, item_ids)  # 送り直しや、前に別のメッセージで付けた記事(GH#757)

    sent = 0
    try:
        if not header_sent:
            news_events = _load_news_events(conn, digest)
            # 出来事の調査のボタン(GH#415)は、深掘りの段が動いていて、材料の記事のある出来事にだけ
            # 付ける。今の重点を外すボタン(GH#433)は、digest に今の重点があるときに付ける。
            # 付けたときは、押したときに読む写しを、それぞれ台帳のヘッダの行に残す
            news_entries = (
                parse_news_json(digest["trend_json"]) or []
                if news_events and config.dig.daily_cap > 0
                else []
            )
            focus_entries = parse_focus_json(digest["focus_json"]) or []
            with_news = investigate_keyboard(digest_id, news_entries) is not None
            with_focus = bool(focus_buttons(digest_id, focus_entries))
            message_id = api.send_message(
                chat_id,
                _header_text(digest, _load_bookmark_rows(conn, digest), news_events),
                reply_markup=header_keyboard(
                    digest_id,
                    news_entries,
                    focus_entries,
                    dismissed=dismissed_topic_ids(conn, focus_entries),
                ),
            )
            _record_message(
                conn,
                digest_id,
                None,
                message_id,
                logger,
                run_id,
                sleep,
                news_json=digest["trend_json"] if with_news else None,
                focus_json=digest["focus_json"] if with_focus else None,
            )
            sent += 1
        for position, row in enumerate(items, start=1):
            if row["item_id"] in sent_item_ids or is_withdrawn_item(conn, row["item_id"]):
                continue
            message_id = api.send_message(
                chat_id,
                f"{position}. {_item_text(row)}",
                reply_markup=reaction_keyboard(
                    row["item_id"],
                    with_now=row["item_id"] in now_ids,
                    with_translation=row["item_id"] in translation_ids,
                    kept=row["item_id"] in kept_ids,
                ),
            )
            _record_message(conn, digest_id, row["item_id"], message_id, logger, run_id, sleep)
            sent += 1
    except DeliveryError:
        conn.execute("UPDATE digests SET delivery_status = 'failed' WHERE id = ?", (digest_id,))
        logger.error(
            "配信が途中失敗(台帳にある分は再走で送らない。未送信のみ再送)",
            extra={"run_id": run_id, "stage": "deliver", "extra": {"sent": sent}},
        )
        raise

    conn.execute(
        "UPDATE digests SET delivery_status = 'sent', "
        "sent_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id = ?",
        (digest_id,),
    )
    logger.info(
        "配信完了",
        extra={"run_id": run_id, "stage": "deliver", "extra": {"messages": sent}},
    )
    return sent


def is_telegram_configured(config: Config, env: dict[str, str]) -> bool:
    """deliver 段を実行すべきかの判定(朝バッチ用。設計 00 §6 の局所化と両立)。

    完全未設定(chat_id も token も無い)= 未セットアップとして False。
    片方だけの設定は設定ミスなので True を返し、deliver 段で fail fast させる。
    """
    return config.telegram.owner_chat_id is not None or bool(env.get(ENV_BOT_TOKEN))


# --- メッセージ組み立て(設計 04 §2) ---


def escape_text(value: str) -> str:
    """HTML テキストノード用エスケープ(& < > の3文字)。"""
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def escape_attr(value: str) -> str:
    """HTML 属性値用エスケープ(テキストノード + " ')。"""
    return escape_text(value).replace('"', "&quot;").replace("'", "&#x27;")


def link_html(url: str, label: str) -> str:
    """label(escape 済みの HTML)を url へのリンクにする。本文のリンクは必ずこれで作る。

    url の長さは記事の配信元が決めるので、ボタンと同じ上限(_URL_MAX)を超えたらリンクを付けず、
    label だけを返す(1 件の長い URL で送信が失敗し、後ろの記事が届かなくなるのを防ぐ)。
    """
    if len(url) > _URL_MAX:
        return label
    return f'<a href="{escape_attr(url)}">{label}</a>'


def _header_text(
    digest: sqlite3.Row,
    bookmark_rows: list[sqlite3.Row] = (),
    news_events: list[NewsEvent] | None = None,
) -> str:
    date = datetime.strptime(digest["digest_date"], "%Y-%m-%d")
    weekday = _WEEKDAYS_JA[date.weekday()]
    header = f"📡 {digest['digest_date']}({weekday})のダイジェスト — {digest['item_count']}件"
    if digest["status"] == "degraded":
        # LLM の全滅によるタイトルのみの配信。本文の抽出の失敗は記事ごとに出す(GH#240)
        header += "\n⚠️ 分析縮退あり(LLM の失敗でタイトルのみ)"
    focus = focus_names(parse_focus_json(digest["focus_json"]) or [])
    if focus:  # 今の重点(GH#433)。分析に依存しないので degraded 配信でも出す
        header += f"\n{FOCUS_HEADING}: " + "・".join(
            f"<b>{escape_and_truncate(name, FOCUS_NAME_MAX_CHARS)}</b>" for name in focus
        )
    if news_events:  # 「今日の IT ニュース」節を冒頭メッセージに同梱(GH#75・GH#413)
        header += "\n\n" + _news_html(news_events)
    elif digest["trend_markdown"]:  # trend_json の無い前の digest は、今までどおり文だけで出す
        # trend はプレーンテキスト。HTML(parse_mode=HTML)へ載せる前に必ず escape する
        # (LLM 生成の <>& で配信全体が 400 で落ちるのを防ぐ)
        header += "\n\n" + escape_text(digest["trend_markdown"])
    if bookmark_rows:  # 🔖 保存節(must-include の別枠。GH#99)
        lines = [f"🔖 保存({len(bookmark_rows)}件)"]
        for position, row in enumerate(bookmark_rows[:BOOKMARK_SECTION_MAX], start=1):
            if row["withdrawn"]:  # 番号と件数は、本文と同じまま変えない
                lines.append(f"{position}. {ERASED}")
                continue
            title = escape_and_truncate(
                (row["title_ja"] or row["title"] or row["canonical_url"]).strip(),
                BOOKMARK_TITLE_MAX_CHARS,
            )
            lines.append(f"{position}. {link_html(row['canonical_url'], title)}")
        if len(bookmark_rows) > BOOKMARK_SECTION_MAX:
            lines.append(f"(他 {len(bookmark_rows) - BOOKMARK_SECTION_MAX} 件は Items ノートへ)")
        header += "\n\n" + "\n".join(lines)
    return header


def _news_html(events: list[NewsEvent]) -> str:
    """出来事ごとに番号と見出し(太字)・要約・報道元のリンクを並べる。出来事の間は 1 行あける。

    番号はヘッダの「🔎 N」のボタン(GH#415)の N と同じ。

    見出しと要約は LLM の出力なので escape する。リンクの URL は items の正規 URL(http/https を
    挿入時に保証済み)で、属性として escape する。リンクの文字は host 名。各欄は UTF-16 の単位の
    上限で切り、出来事とリンクの数も上限で切る(trend_json は自前の値だが、ヘッダ 1 通の上限を
    中身に頼らない)。
    """
    blocks = []
    for number, event in enumerate(events[:NEWS_MAX_EVENTS], start=1):
        lines = [
            f"{number}. <b>{escape_and_truncate(event.label, NEWS_LABEL_MAX_CHARS)}</b>",
            escape_and_truncate(event.summary, NEWS_SUMMARY_MAX_CHARS),
        ]
        links = [
            link_html(
                link.url,
                escape_and_truncate(link_host(link.url) or "記事", NEWS_LINK_LABEL_MAX_CHARS),
            )
            for link in event.links[:NEWS_MAX_LINKS]
        ]
        if links:
            lines.append(" / ".join(links))
        blocks.append("\n".join(lines))
    return NEWS_HEADING + "\n" + "\n\n".join(blocks)


def investigate_keyboard(
    digest_id: int, entries: list[NewsEntry], *, marked: Collection[int] = ()
) -> dict | None:
    """ヘッダの「🔎 N」のボタン(GH#415 の 4 本目)。材料の記事のある出来事にだけ付ける。

    marked(このヘッダで調査を受け付けた・作った出来事の番号)のボタンには ✓ を付ける。
    付けるボタンが無ければ None。N はヘッダの番号(_news_html)と同じで、
    ヘッダに出す件数(NEWS_MAX_EVENTS)まで。
    """
    buttons = [
        {
            "text": INVESTIGATE_LABEL.format(n=number) + (" ✓" if number in marked else ""),
            "callback_data": f"e:{digest_id}:{number}",
        }
        for number, entry in enumerate(entries[:NEWS_MAX_EVENTS], start=1)
        if entry.source_ids
    ]
    if not buttons:
        return None
    rows = [
        buttons[i : i + _INVESTIGATE_PER_ROW] for i in range(0, len(buttons), _INVESTIGATE_PER_ROW)
    ]
    return {"inline_keyboard": rows}


def focus_buttons(
    digest_id: int, entries: list[FocusEntry], *, dismissed: Collection[int] = ()
) -> list[list[dict]]:
    """ヘッダの今の重点を外す・戻すボタンの行(GH#433 の 3 本目)。付けるボタンが無ければ空。

    N は写しの何番目か(1 から。FOCUS_MAX_TOPICS まで)。名前が空の重点には付けない。dismissed
    (外した話題の id)のボタンは「戻す」にする。1 行に 2 つまで並べる。
    """
    buttons = []
    for number, entry in enumerate(entries[:FOCUS_MAX_TOPICS], start=1):
        names = focus_names([entry])
        if not names:
            continue
        name = names[0]
        if len(name) > FOCUS_BUTTON_NAME_MAX:
            name = name[: FOCUS_BUTTON_NAME_MAX - 1] + "…"
        restore = entry.topic_id in dismissed
        buttons.append(
            {
                "text": (FOCUS_RESTORE_LABEL if restore else FOCUS_DISMISS_LABEL).format(name=name),
                "callback_data": f"{'u' if restore else 't'}:{digest_id}:{number}",
            }
        )
    return [buttons[i : i + _FOCUS_PER_ROW] for i in range(0, len(buttons), _FOCUS_PER_ROW)]


def header_keyboard(
    digest_id: int,
    news_entries: list[NewsEntry],
    focus_entries: list[FocusEntry],
    *,
    marked: Collection[int] = (),
    dismissed: Collection[int] = (),
) -> dict | None:
    """ヘッダの盤面。出来事の調査のボタン(🔎 N)の行の後ろに、今の重点のボタンの行を並べる。

    配信のときと、poller がどちらかのボタンを押されて盤面を作り直すときの両方で使い、片方のボタンを
    押しても、もう片方のボタンを消さない。付けるボタンが無ければ None。
    """
    news = investigate_keyboard(digest_id, news_entries, marked=marked)
    rows = (news["inline_keyboard"] if news else []) + focus_buttons(
        digest_id, focus_entries, dismissed=dismissed
    )
    return {"inline_keyboard": rows} if rows else None


def dismissed_topic_ids(conn: sqlite3.Connection, entries: list[FocusEntry]) -> set[int]:
    """写しの重点のうち、外した話題(focus_topics の status が dismissed)の id。"""
    ids = [entry.topic_id for entry in entries]
    if not ids:
        return set()
    placeholders = ", ".join("?" for _ in ids)
    return {
        row[0]
        for row in conn.execute(
            f"SELECT id FROM focus_topics WHERE status = 'dismissed' AND id IN ({placeholders})",
            ids,
        )
    }


def _load_news_events(conn: sqlite3.Connection, digest: sqlite3.Row) -> list[NewsEvent] | None:
    """digests.trend_json の出来事に、リンクの記事の正規 URL を items から引いて付ける(GH#413)。

    trend_json が無い・読めない digest は None(呼び出し側は trend_markdown の文に戻す)。記事が
    消えていて引けない id はリンクを外す(出来事の見出しと要約は残す)。
    """
    parsed = parse_news_json(digest["trend_json"])
    if parsed is None:
        return None
    ids = sorted({item_id for entry in parsed for item_id in entry.item_ids})
    urls: dict[int, str] = {}
    if ids:
        placeholders = ",".join("?" * len(ids))
        urls = {
            row["id"]: row["canonical_url"]
            for row in conn.execute(
                f"SELECT id, canonical_url FROM items WHERE id IN ({placeholders})"
                f" AND NOT {withdrawn_item('items.id')}",
                ids,
            )
        }
    return [
        NewsEvent(
            label=entry.label,
            summary=entry.summary,
            links=tuple(NewsLink(item_id=i, url=urls[i]) for i in entry.item_ids if i in urls),
        )
        for entry in parsed
    ]


def _load_bookmark_rows(conn: sqlite3.Connection, digest: sqlite3.Row) -> list[sqlite3.Row]:
    """digests.bookmark_item_ids の表示素材を保存順のまま返す(GH#99)。"""
    ids = json.loads(digest["bookmark_item_ids"] or "[]")
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        f"""
        SELECT items.id AS item_id, items.title, items.canonical_url,
               {withdrawn_item("items.id")} AS withdrawn,
               (SELECT a.title_ja FROM analyses AS a WHERE a.item_id = items.id
                ORDER BY a.analyzed_at DESC, a.id DESC LIMIT 1) AS title_ja
        FROM items WHERE items.id IN ({placeholders})
        """,
        ids,
    ).fetchall()
    by_id = {row["item_id"]: row for row in rows}
    return [by_id[i] for i in ids if i in by_id]


def item_card_text(conn: sqlite3.Connection, item_id: int) -> str | None:
    """digest の記事のメッセージと同じ本文(頭の番号は付けない)。分析が無ければ None。

    追い掛けの 📖 詳しくが送る(GH#720)。保存済みの分析から作り、LLM は呼ばない。
    """
    row = _items_by_id(conn, [item_id]).get(item_id)
    return _item_text(row) if row is not None else None


def _item_text(row: sqlite3.Row) -> str:
    """記事のメッセージの本文。頭の番号は配信のときに付ける。

    番号を長さの上限に数えないので、要約を切る位置は番号に左右されない(詳しくの返信も同じ所で
    切れる。GH#720)。
    """
    # 見出しは日本語タイトル優先(analyze-v002)。NULL / 空は原文に fallback
    raw_title = row["title_ja"] or row["title"] or "(タイトルなし)"
    title = escape_and_truncate(raw_title.strip(), TITLE_MAX_CHARS)
    source_line = link_html(
        row["canonical_url"], escape_and_truncate(row["source_name"], SOURCE_NAME_MAX_CHARS)
    )
    published = _published_md(row["published_at"])
    if published:
        source_line += f" ・{published}"
    # 元の記事の言語(GH#439)。見出しと要約は日本語にして出すので、日本語でない記事だけ印を出す
    mark = language_mark(row["source_language"])
    if mark:
        source_line += f" ・{mark}"

    fixed_lines = [f"<b>{title}</b>", source_line]
    # 記事の本文を読めずに作った分析は、本文に基づく要約と見分けられるよう印を出す(GH#240)。
    # 切り詰め対象外の行として予算に含める。degraded は分析が無いので出さない
    if row["extraction_failed"] and not row["degraded"]:
        fixed_lines.append(EXTRACTION_FAILED_NOTE)
    # 🎯 推薦の理由と 💡 示唆の行は切り詰め対象外(設計 04 §2: タイトル・URL・理由・示唆は
    # 削らない)。degraded の理由欄は記録用の定型文(LLM 分析失敗)なので出さない(GH#90)
    reason = "" if row["degraded"] else (row["recommendation_reason"] or "").strip()
    implication = (row["implication"] or "").strip()
    trailers = []
    if reason:
        trailers.append(f"🎯 {escape_text(reason)}")
    if implication:
        trailers.append(f"💡 {escape_text(implication)}")

    summary = (row["summary"] or "").strip()
    budget = ITEM_TEXT_MAX_CHARS - sum(len(line) + 1 for line in fixed_lines + trailers)
    if summary and budget > 1:
        fixed_lines.append(escape_and_truncate(summary, budget))
    return "\n".join(fixed_lines + trailers)


def escape_and_truncate(raw: str, budget: int) -> str:
    """raw をエスケープし、エスケープ後長が budget 内に収まるよう末尾を … で切る。

    エスケープ済み文字列の任意位置 slice は HTML entity(&amp; 等)を分断し、
    Telegram の parse_mode=HTML が 400 を返しうるため、raw 1文字単位で積む。
    長さは Telegram と同じ UTF-16 の code unit で数える(絵文字などは 1 字で 2。GH#394。
    文字数で数えると、上限の予算を組んだ本文でも 4096 の上限を超えうる)。
    """
    escaped = escape_text(raw)
    if _utf16_len(escaped) <= budget:
        return escaped
    parts: list[str] = []
    used = 0
    for char in raw:
        piece = escape_text(char)
        if used + _utf16_len(piece) > budget - 1:  # 「…」1文字分を確保
            break
        parts.append(piece)
        used += _utf16_len(piece)
    return "".join(parts) + "…"


def format_answer_text(raw: str, budget: int) -> str:
    """返事を escape・切り詰めし、独立した【】ラベル行だけを太字にする。"""
    escaped = escape_and_truncate(raw, budget)
    lines = escaped.split("\n")
    for index, line in enumerate(lines):
        if not (line.startswith("【") and line.endswith("】")):
            continue
        label = line[1:-1]
        if "【" in label or "】" in label or "\r" in label:
            continue
        if 1 <= len(html.unescape(label)) <= 40:
            lines[index] = f"<b>{line}</b>"
    return "\n".join(lines)


def _utf16_len(text: str) -> int:
    """Telegram が数える長さ(UTF-16 の code unit 数)。"""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


# 深掘りカードの 🇯🇵 和訳(GH#708)。対訳の日本語の文をカードへの返信で送る。1 通は返事と同じ
# ANSWER_TEXT_MAX_CHARS まで、通数は TRANSLATION_MAX_MESSAGES まで(対訳は入力の
# [dig].translation_max_chars で打ち切っているので、ふつうは数通に収まる)
TRANSLATION_MAX_MESSAGES = 8
_TRANSLATION_CUT_NOTE = (
    "(長いので、ここまでにしました。続きは PC の Obsidian の対訳ノートにあります)"
)
# 対訳を入力の長さの上限で打ち切ったときに、和訳の文の最後に置く行(深掘りの段が書く)。送るときは
# 本文と分けて、最後の 1 通に必ず載せる(通数の上限で本文を落としても消さない)
TRANSLATION_TRUNCATED_NOTE = "(長さの上限で、ここから後は訳していません。元記事を見てください)"
# 見出しの行(「🇯🇵 和訳 8/8」)と打ち切りの注記の分を、1 通の上限から空けておく
_TRANSLATION_BODY_BUDGET = ANSWER_TEXT_MAX_CHARS - 120
# 閉じの # は、前に空白があるときだけ外す(「## C#」の # は見出しの文の一部)
_MARKDOWN_HEADING_RE = re.compile(r"^#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")


def translation_messages(raw: str, *, cut_note: str = _TRANSLATION_CUT_NOTE) -> list[str]:
    """和訳の文(untrusted な LLM の出力)を、parse_mode=HTML の 1 通ずつの本文に分ける。

    行の単位で詰め、1 行が上限を超えるときだけ行の途中で切る。各行は escape し、Markdown の
    見出しの行だけを太字にする(リンクや強調の記法は文字のまま見せる)。各通の頭に
    「🇯🇵 和訳 N/M」を置く。TRANSLATION_MAX_MESSAGES 通を超える分は送らず、最後の 1 通に
    打ち切りの注記(cut_note)を足す(送らない訳文があるときだけ)。最後の行が
    TRANSLATION_TRUNCATED_NOTE なら本文と分け、最後の 1 通の末尾に必ず置く。空の文なら空のリスト。
    """
    body_raw = raw.strip()
    footer = None
    if body_raw == TRANSLATION_TRUNCATED_NOTE or body_raw.endswith(
        "\n" + TRANSLATION_TRUNCATED_NOTE
    ):
        footer = TRANSLATION_TRUNCATED_NOTE
        body_raw = body_raw[: -len(TRANSLATION_TRUNCATED_NOTE)].rstrip()
    # 見出しかどうかは、切る前の元の行で決める(切った断片の頭の # を見出しと読まない)
    pieces: list[str] = []
    for line in body_raw.split("\n"):
        heading = _MARKDOWN_HEADING_RE.match(line)
        if heading is not None:
            line = heading.group(1)
        rendered: list[str] = []
        while _utf16_len(line) > _TRANSLATION_BODY_BUDGET:
            cut = _utf16_prefix_chars(line, _TRANSLATION_BODY_BUDGET)
            rendered.append(line[:cut])
            line = line[cut:]
        rendered.append(line)
        pieces.extend(
            f"<b>{escape_text(text)}</b>" if heading is not None else escape_text(text)
            for text in rendered
        )
    chunks: list[list[str]] = [[]]
    used = 0
    for piece in pieces:
        size = visible_length(piece) + 1  # 改行の分
        if chunks[-1] and used + size > _TRANSLATION_BODY_BUDGET:
            chunks.append([])
            used = 0
        if chunks[-1] or piece.strip():  # 通の頭の空行は捨てる
            chunks[-1].append(piece)
            used += size
    chunks = [chunk for chunk in chunks if any(line.strip() for line in chunk)]
    cut = len(chunks) > TRANSLATION_MAX_MESSAGES
    chunks = chunks[:TRANSLATION_MAX_MESSAGES]
    if not chunks:
        return [] if footer is None else [f"<b>🇯🇵 和訳 1/1</b>\n\n{escape_text(footer)}"]
    messages = []
    for index, chunk in enumerate(chunks, start=1):
        body = "\n".join(chunk).strip("\n")
        if index == len(chunks):
            if cut:
                body += f"\n\n{escape_text(cut_note)}"
            if footer is not None:
                body += f"\n\n{escape_text(footer)}"
        messages.append(f"<b>🇯🇵 和訳 {index}/{len(chunks)}</b>\n\n{body}")
    return messages


def _utf16_prefix_chars(text: str, budget: int) -> int:
    """text の先頭から、UTF-16 の長さが budget 以内に収まる文字の数(1 以上)。"""
    used = 0
    for index, char in enumerate(text):
        used += _utf16_len(char)
        if used > budget:
            return max(index, 1)
    return len(text)


_TAG_RE = re.compile(r"<[^>]*>")


def visible_length(html_text: str) -> int:
    """parse_mode=HTML の本文が Telegram で数えられる長さ(タグを除き entity を戻した可視の
    テキストの UTF-16 の code unit 数。href の URL は数えない)。

    本モジュールが組み立てる本文(escape_text・escape_attr を通した値と固定のタグ)が前提。
    属性値の < > は escape 済みなので、タグの範囲を > で閉じてよい。
    """
    return _utf16_len(html.unescape(_TAG_RE.sub("", html_text)))


def pack_lines(lines: list[str], budget: int, *, measure: Callable[[str], int] = len) -> list[str]:
    """行を改行でつなぎ、1 通が budget を超えないように分ける(行の途中では切らない)。

    1 行が budget を超えないことは呼び出し側が保証する(観点を切り詰めて組み立てる)。
    measure は 1 通の長さの数え方(既定は文字数。可視の長さで数えるなら visible_length)。
    深掘り指定の確認返信(GH#228)と未消化一覧(GH#349)が使う。
    """
    return [
        "\n".join(lines[index] for index in group)
        for group in pack_line_groups(lines, budget, measure=measure)
    ]


def pack_line_groups(
    lines: Sequence[str],
    budget: int,
    *,
    measure: Callable[[str], int] = len,
    counted: Mapping[int, int] | None = None,
    max_counted: int | None = None,
) -> list[list[int]]:
    """pack_lines の分け方で、1 通ごとの行の添字を返す。

    counted は行(添字)→ その行の数(ボタンの数)。1 通の合計を max_counted までにする
    (1 通のボタンの数の上限に収める。未消化一覧の行のボタン。GH#349・GH#388)。
    """
    counted = counted or {}
    groups: list[list[int]] = []
    current: list[int] = []
    used = 0
    in_current = 0
    for index, line in enumerate(lines):
        size = measure(line)
        weight = counted.get(index, 0)
        full = max_counted is not None and weight > 0 and in_current + weight > max_counted
        if current and (used + 1 + size > budget or full):
            groups.append(current)
            current, used, in_current = [], 0, 0
        used = used + 1 + size if current else size
        current.append(index)
        in_current += weight
    if current:
        groups.append(current)
    return groups


def _published_md(published_at: str | None) -> str | None:
    if not published_at:
        return None
    try:
        date = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
    except ValueError:
        return None  # 不正な日付は日付表示だけ落とす(配信自体は止めない)
    return f"{date.month}/{date.day}"


def reaction_keyboard(
    item_id: int,
    *,
    selected: str | None = None,
    with_now: bool = False,
    now_marked: bool = False,
    with_translation: bool = False,
    translation_marked: bool = False,
    kept: bool = False,
) -> dict:
    """4ボタン InlineKeyboard。selected(up|dig|knw|no)のボタンに ✓ を付ける。

    2 行目からは、with_now なら「⚡ 今すぐ深掘り」(GH#388)、with_translation なら「🇯🇵 和訳」
    (GH#719)、どの記事にも「⭐ 保存版」(GH#757)を、1 行に 2 つまで並べる。now_marked(今すぐの
    依頼を受け付けた・掘り終えた)・translation_marked(和訳を受け付けた・送った)・kept(保存版に
    してある)なら、それぞれに ✓ を付ける。
    """
    rows = [
        [
            {
                "text": f"{label} ✓" if code == selected else label,
                "callback_data": f"s:{item_id}:{code}",
            }
            for label, code in _REACTION_BUTTONS
        ]
    ]
    extra = now_and_translation_buttons(
        f"g:{item_id}",
        now_code="n",
        with_now=with_now,
        now_marked=now_marked,
        with_translation=with_translation,
        translation_marked=translation_marked,
    )
    extra.append(keep_button(f"g:{item_id}", kept))
    return {"inline_keyboard": rows + extra_button_rows(extra)}


def extra_button_rows(buttons: list[dict]) -> list[list[dict]]:
    """反応・はい / いいえの行の下に並べるボタンを、1 行に 2 つまでに分ける。"""
    return [buttons[i : i + _EXTRA_PER_ROW] for i in range(0, len(buttons), _EXTRA_PER_ROW)]


def keep_button(prefix: str, kept: bool) -> dict:
    """「⭐ 保存版」のボタン(GH#757)。kept なら ✓ を付け、押すと外す。

    prefix は callback_data の前半。押したときの操作を code で分けるので、古い盤面のボタンや
    二重押しで、状態が逆にならない。
    """
    return {
        "text": f"{_KEEP_LABEL} ✓" if kept else _KEEP_LABEL,
        "callback_data": f"{prefix}:{_KEEP_CODE[kept]}",
    }


def keep_keyboard(conn: sqlite3.Connection, item_id: int) -> dict:
    """「⭐ 保存版」だけの盤面(GH#847)。和訳・📖 詳しく・返事に付ける。✓ は今の状態。"""
    return {"inline_keyboard": [[keep_button(f"a:{item_id}", is_kept(conn, item_id))]]}


def now_and_translation_buttons(
    prefix: str,
    *,
    now_code: str,
    with_now: bool,
    now_marked: bool,
    with_translation: bool,
    translation_marked: bool,
) -> list[dict]:
    """「⚡ 今すぐ深掘り」と「🇯🇵 和訳」のボタン。digest の記事と 🔖 の追い掛けが使う。

    prefix は callback_data の前半(`g:{item_id}` か `f:{item_id}`)。今すぐの code は渡してもらう
    (追い掛けの `n` は「いいえ」で使っているため)。
    """
    return [
        {"text": f"{label} ✓" if marked else label, "callback_data": f"{prefix}:{code}"}
        for shown, label, code, marked in (
            (with_now, _DIG_NOW_LABEL, now_code, now_marked),
            (with_translation, _TRANSLATION_LABEL, "j", translation_marked),
        )
        if shown
    ]


# 深掘りカードのボタン(GH#141。callback_data 形式の正本は設計 04 §3)。📝 要約(s)は付けない
# (GH#403。使われていなかった)。💬 話す(t。GH#407)も付けない(GH#706。使われなくなった)。
# 既に送ったカードの要約・話すのボタンは、poller が今までどおり受け付ける
_DIG_REQUEST_BUTTONS = (("📖 詳しく", "m"),)
# 2 行目の読んだのボタン(GH#398)。押した後は、取り消すボタンに替える
_DIG_READ_BUTTONS = {False: ("✅ 読んだ", "r"), True: ("↩️ 読んだを取り消す", "u")}
# 👎 不要(x。GH#403)は付けない(GH#706。押されなかった。夜の一覧の行の不要は残す)。不要に
# してある item のカードには、取り消す手段を残すため ↩️ 不要を取り消す(y)だけを付ける
_DIG_UNDISMISS_BUTTON = ("↩️ 不要を取り消す", "y")
# 🇯🇵 和訳(j。GH#708)。日本語以外の Web 記事で、深掘りのときに作った対訳の日本語の文が台帳に
# あるカードにだけ付ける。返事を作らない(LLM を呼ばない)ので、返事をしない設定でも付ける
_DIG_TRANSLATION_BUTTON = (_TRANSLATION_LABEL, "j")
_HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")


def dig_card_keyboard(
    dig_result_id: int,
    url: str | None,
    *,
    with_requests: bool,
    read: bool = False,
    dismissed: bool = False,
    translation: bool = False,
    kept: bool = False,
) -> dict:
    """深掘りカードのボタン。1 行目は 🔗 元記事(URL ボタン)/ 📖 詳しく / 🇯🇵 和訳(GH#141・
    GH#403・GH#706・GH#708)。

    URL ボタンは http(s) の URL のときだけ付ける(不正な URL があると sendMessage 自体が
    400 になり、カードが届かなくなるため)。詳しくは返事をする設定のときだけ付ける。和訳は
    translation(台帳に和訳の文がある)のときだけ付ける。
    2 行目は ✅ 読んだ(GH#398)と ⭐ 保存版(GH#757)。read(読んだにしてある)なら取り消すボタンに
    替え、kept(保存版にしてある)なら ✓ を付ける。dismissed(夜の一覧の行や前のカードで不要にして
    ある)なら、3 行目に ↩️ 不要を取り消すを付ける(GH#706)。返事をしない設定でも付ける(どの記録も
    返事を作らない)。
    """
    row: list[dict] = []
    if _is_button_url(url):
        row.append({"text": "🔗 元記事", "url": url})
    if with_requests:
        row.extend(
            {"text": label, "callback_data": f"d:{dig_result_id}:{code}"}
            for label, code in _DIG_REQUEST_BUTTONS
        )
    if translation:
        label, code = _DIG_TRANSLATION_BUTTON
        row.append({"text": label, "callback_data": f"d:{dig_result_id}:{code}"})
    label, code = _DIG_READ_BUTTONS[read]
    marks = [
        {"text": label, "callback_data": f"d:{dig_result_id}:{code}"},
        keep_button(f"d:{dig_result_id}", kept),
    ]
    if dismissed:
        label, code = _DIG_UNDISMISS_BUTTON
        marks.append({"text": label, "callback_data": f"d:{dig_result_id}:{code}"})
    return {"inline_keyboard": ([row] if row else []) + extra_button_rows(marks)}


def _is_button_url(url: str | None) -> bool:
    """URL ボタンに載せてよい URL か。

    http(s)・ASCII・空白や制御文字なし・ホスト名の文字が正しいものだけ(Telegram が拒否すると
    sendMessage が 400 になり、再送でも同じボタンを付けるのでカードが届かなくなる)。
    """
    if url is None or len(url) > _URL_MAX or not url.isascii():
        return False
    if any(ch <= " " or ch == "\x7f" for ch in url):
        return False
    parts = urlsplit(url)
    host = parts.hostname or ""
    return parts.scheme in ("http", "https") and _HOST_RE.fullmatch(host) is not None


# --- DB アクセス ---


def _load_items(conn: sqlite3.Connection, item_ids: list[int]) -> list[sqlite3.Row]:
    by_id = _items_by_id(conn, item_ids)
    missing = [i for i in item_ids if i not in by_id]
    if missing:
        raise DeliveryError(f"digest の item が items/analyses に無い: {missing}")
    return [by_id[i] for i in item_ids]  # 配信順を維持


def _items_by_id(conn: sqlite3.Connection, item_ids: list[int]) -> dict[int, sqlite3.Row]:
    """記事のメッセージの本文に使う列(item id → 行)。分析の無い item は入らない。"""
    if not item_ids:
        return {}
    placeholders = ",".join("?" * len(item_ids))
    rows = conn.execute(
        f"""
        SELECT items.id AS item_id, items.title, items.canonical_url, items.published_at,
               sources.name AS source_name,
               analyses.title_ja, analyses.summary, analyses.implication,
               analyses.recommendation_reason, analyses.degraded, analyses.extraction_failed,
               analyses.source_language
        FROM items
        JOIN sources ON sources.id = items.source_id
        JOIN analyses ON analyses.id = (
            SELECT id FROM analyses WHERE item_id = items.id
            ORDER BY analyzed_at DESC, id DESC LIMIT 1
        )
        WHERE items.id IN ({placeholders})
        """,
        item_ids,
    ).fetchall()
    return {row["item_id"]: row for row in rows}


def _load_ledger(conn: sqlite3.Connection, digest_id: int) -> tuple[set[int], bool]:
    # 今の世代の行だけを見る。--force の置換で印を付けた前の世代の行は、送り直しの判定に
    # 使わない(リプライの帰属と感想の投影のために残している。GH#190)
    rows = conn.execute(
        "SELECT item_id FROM digest_messages WHERE digest_id = ? AND superseded_at IS NULL",
        (digest_id,),
    ).fetchall()
    item_ids = {row["item_id"] for row in rows if row["item_id"] is not None}
    header_sent = any(row["item_id"] is None for row in rows)
    return item_ids, header_sent


def _record_message(
    conn: sqlite3.Connection,
    digest_id: int,
    item_id: int | None,
    message_id: int,
    logger: logging.Logger,
    run_id: str | None,
    sleep: Callable[[float], None],
    *,
    news_json: str | None = None,
    focus_json: str | None = None,
) -> None:
    """news_json は、出来事の調査のボタンを付けたヘッダの今日の IT ニュースの写し(GH#415)。

    focus_json は、今の重点のボタンを付けたヘッダの今の重点の写し(GH#433)。
    """
    # 接続は autocommit(app/db.py)。1通ごとに即確定し、途中クラッシュでも
    # 台帳と送信実績がずれない。
    # 送信は済んでいるので、記帳に失敗しても送り直さず記帳だけをやり直す(GH#225。ディスクの
    # 一時的な異常など)。台帳に無い message は再走で未送信として送り直され、リプライの帰属も
    # 引けない。やり直しても記帳できなければ message_id をログに残して止める(runbook §15)
    error: sqlite3.Error | None = None
    for attempt in range(RECORD_RETRIES + 1):
        if attempt > 0:
            sleep(BACKOFF_S[attempt - 1])
        try:
            conn.execute(
                "INSERT INTO digest_messages "
                "(digest_id, item_id, message_id, news_json, focus_json) VALUES (?, ?, ?, ?, ?)",
                (digest_id, item_id, message_id, news_json, focus_json),
            )
            return
        except sqlite3.OperationalError as e:  # ディスク満杯・I/O エラーなど。やり直す
            error = e
        except sqlite3.Error as e:  # 制約違反などはやり直しても通らない
            error = e
            break
    logger.error(
        "送信済みの message を台帳に記帳できない(この 1 通は台帳に無い。"
        "再走の前に runbook §15 で台帳に入れる)",
        extra={
            "run_id": run_id,
            "stage": "deliver",
            "item_id": item_id,  # null = ヘッダ
            "extra": {
                "digest_id": digest_id,
                "message_id": message_id,
                "error": f"{type(error).__name__}: {error}",
            },
        },
    )
    raise DeliveryError(
        f"送信済みの message_id={message_id} を台帳に記帳できない"
        f"(digest_id={digest_id}, item_id={item_id}): {type(error).__name__}"
    ) from error
