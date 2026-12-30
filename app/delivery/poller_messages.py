"""受信した操作のmessages処理。"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime

from app.config import Config
from app.db import insert_item_with_dedup
from app.delivery.answer_worker import AnswerWorker
from app.delivery.surveys import (
    pending_dig_items,
)
from app.delivery.telegram import (
    escape_and_truncate,
    pack_lines,
)
from app.dig import (
    apply_instructions,
    parse_dig_reply,
    queue_item_ids,
)
from app.dig_answer import (
    question_received,
    receive_question,
)
from app.export.obsidian import note_projection_date
from app.item_feedback import record_item_note
from app.normalize import (
    content_hash,
    is_dedup_eligible,
    normalize_text_for_hash,
    normalize_url,
)
from app.reply_targets import find_reply_target

_URL_RE = re.compile(r"https?://\S+")
# URL の抜き出し(設計 04 §5。GH#227)。URL を終える文字 = URL に生のまま現れない `<>"` と、
# 全角の句読点・引用符。URL の直後に空白なしで続けた文(「https://…、あとで読む」)を含めない
_URL_STOP_CHARS = frozenset('<>"、。，．！？：；…“”‘’')
# 平文の URL の末尾から外す ASCII の句読点(文の区切り。URL の途中にあるものは外さない。
# url entity の範囲には当てない)
_URL_TRAILING_PUNCT = ".,;:!?'"
# 閉じ括弧 → 開き括弧(ASCII と全角)。対になっていない閉じ括弧の手前で URL を終える
# (「（https://…）を読む」)。Wikipedia の `Foo_(bar)` のような URL の中の対になった括弧は残す
_URL_BRACKETS = {
    ")": "(",
    "]": "[",
    "}": "{",
    "）": "（",
    "］": "［",
    "｝": "｛",
    "」": "「",
    "』": "『",
    "】": "【",
    "〕": "〔",
    "〉": "〈",
    "》": "《",
}
# scheme の後ろの authority(最初の `/` `?` `#` まで)。`@` を含めば userinfo 付き
_URL_AUTHORITY_RE = re.compile(r"https?://([^/?#]*)")
# どの記事か分からず、URL も無いメッセージへの案内。記録しなかったことを伝える(GH#841)
NO_URL_GUIDE = (
    "⚠️ このメッセージは記録していません。感想は、記事か深掘りカードへのリプライで残せます。"
    "URL を送ると翌朝のダイジェスト候補になります"
)
# 感想を記録した返事。Obsidian への反映は、export が投影する記事のときだけ約束する(GH#229)
NOTED = "📝 感想を記録しました"
NOTED_PROJECTED = f"{NOTED}。明朝の export で Obsidian ノートに反映します"
DIGEST_NOTED = "📝 ダイジェストへの感想を記録しました。明朝の export で Daily ノートに反映します"
# どの記事か分からないリプライを、ダイジェストへの感想にした返事(GH#844)
UNMATCHED_NOTED = (
    "📝 感想を記録しました。どの記事のことか分からないので、最新のダイジェストへの感想として、"
    "明朝の export で Daily ノートに反映します。記事への感想にするには、記事か深掘りカードへの"
    "リプライで送ってください"
)


def _extract_urls(text: str, entities: object) -> list[str]:
    """メッセージから投入する http/https の URL を出現順に抜き出す(設計 04 §5。GH#227)。

    Telegram の entities の url(本文中の URL の範囲)と text_link(文字列に付けたリンクの
    url)を優先する。entities から http/https の URL が 1 つも得られないとき(entities が
    無い・形が不正など)だけ、平文を正規表現で補助的に解析する。
    """
    urls = _entity_urls(text, entities)
    if urls:
        return urls
    candidates = (_trim_url(match) for match in _URL_RE.findall(text))
    return [url for url in candidates if _URL_RE.fullmatch(url)]


def _entity_urls(text: str, entities: object) -> list[str]:
    if not isinstance(entities, list):
        return []
    # entity の offset・length は UTF-16 の code unit で数える(Telegram Bot API)
    encoded = text.encode("utf-16-le", "surrogatepass")
    urls: list[str] = []
    for entity in entities:
        if not isinstance(entity, dict) or entity.get("type") not in ("url", "text_link"):
            continue
        # 範囲が本文の外を指す・surrogate pair の途中で切れる entity は使わない
        span = _utf16_span(encoded, entity.get("offset"), entity.get("length"))
        if span is None:
            continue
        # text_link は文字列に付けたリンクの url をそのまま使う。url は本文の範囲を、Telegram の
        # 範囲が全角の句読点・括弧まで含む場合に備えて、URL を終える文字と対になっていない閉じ
        # 括弧の手前で切る。末尾の ASCII の句読点は、Telegram が URL の一部として範囲に含めた
        # 文字なので外さない(`https://example.com/report!` の `!`)
        if entity["type"] == "text_link":
            url = entity.get("url")
        else:
            url = _trim_url(span, strip_trailing_punct=False)
        if isinstance(url, str) and _URL_RE.fullmatch(url):
            urls.append(url)
    return urls


def _utf16_span(encoded: bytes, offset: object, length: object) -> str | None:
    """UTF-16LE に直した本文から entity の範囲を取り出す。範囲が不正なら None。"""
    if type(offset) is not int or type(length) is not int:  # bool は int の派生型のため除く
        return None
    if offset < 0 or length <= 0 or (offset + length) * 2 > len(encoded):
        return None
    try:
        return encoded[offset * 2 : (offset + length) * 2].decode("utf-16-le")
    except UnicodeDecodeError:  # surrogate pair の途中で切れた範囲
        return None


def _trim_url(candidate: str, *, strip_trailing_punct: bool = True) -> str:
    """URL の候補から、URL の後ろに続けて書いた文字を外す(GH#227)。

    URL を終える文字(_URL_STOP_CHARS)か、対になっていない閉じ括弧の手前で切り、
    strip_trailing_punct なら(平文の解析)末尾の ASCII の句読点を外す。URL の中の対になった
    括弧は残す。正規化(normalize_url)の規則は変えない。
    """
    authority = _URL_AUTHORITY_RE.match(candidate)
    if authority is not None and "@" in authority.group(1):
        # userinfo 付きの URL は切らずに渡し、正規化で拒否させる(`https://a:1)@host` を `)` で
        # 切ると、資格情報の一部が host・port として通ってしまう)
        return candidate
    depth = dict.fromkeys(_URL_BRACKETS.values(), 0)
    end = len(candidate)
    for i, ch in enumerate(candidate):
        if ch in _URL_STOP_CHARS:
            end = i
            break
        if ch in depth:
            depth[ch] += 1
        elif ch in _URL_BRACKETS:
            opener = _URL_BRACKETS[ch]
            if depth[opener] == 0:
                end = i
                break
            depth[opener] -= 1
    trimmed = candidate[:end]
    return trimmed.rstrip(_URL_TRAILING_PUNCT) if strip_trailing_punct else trimmed


def _ingest_manual_urls(
    conn: sqlite3.Connection, urls: list[str], logger: logging.Logger
) -> tuple[int, int]:
    """URL 群を items(source=manual)へ投入し (新規件数, 既存件数) を返す。

    重複判定は canonical_url のみ(INSERT OR IGNORE)。manual は本文が無く
    正規化テキストが空 = dedup_eligible False で、24h 内容 dedup の親子にならない
    (設計 01 §5〜6。空ハッシュ一致で別 URL が duplicate 化する誤爆の防止)。
    """
    source_id = conn.execute(
        "SELECT id FROM sources WHERE type = 'manual' AND name = 'manual'"
    ).fetchone()["id"]
    empty_text = normalize_text_for_hash(None, None)
    inserted = 0
    known = 0
    seen: set[str] = set()
    for url in urls:
        try:
            # 短縮 URL 展開はしない(poller の外向き HTTP を Telegram API のみに保つ。
            # 設計 01 §4 の resolver 注入を manual では使わない例外 — 同 §4 に明記)
            canonical = normalize_url(url)
        except Exception as e:
            logger.warning(
                f"URL 正規化失敗のため skip: {type(e).__name__}", extra={"stage": "poll"}
            )
            continue
        if canonical in seen:  # 同一メッセージ内の重複は1件として扱う
            continue
        seen.add(canonical)
        outcome = insert_item_with_dedup(
            conn,
            source_id=source_id,
            external_id=None,
            url=url,
            canonical_url=canonical,
            title=None,
            author=None,
            published_at=None,
            raw_payload=None,
            content_hash=content_hash(empty_text),
            dedup_eligible=is_dedup_eligible(empty_text),
        )
        if outcome.outcome == "inserted":
            inserted += 1
            logger.info("manual URL 投入", extra={"stage": "poll", "item_id": outcome.item_id})
        else:
            known += 1
    return inserted, known


DIG_REPLY_GUIDE = (
    "一覧の番号で指定してください。例: 「3664 を◯◯の観点で」= 登録 / 「3664 はパス」= 除外"
)
# 深掘り指定の確認返信の長さの予算(Telegram の 1 通 4096 字に余裕を残す)。観点は 1 件
# ごとに切り詰め、行を足すと 1 通の上限を超えるなら次の 1 通に分ける(引き継いだ長い観点が
# 何件も並んでも送信が失敗しない。GH#228)。観点の上限は深掘りカードの観点の表示と揃える
DIG_ACK_ANGLE_MAX_CHARS = 300
DIG_ACK_MAX_CHARS = 3500


def _handle_dig_reply(
    conn: sqlite3.Connection,
    text: str,
    chat_id: int,
    message: dict,
    reply: Callable[[str], None],
    logger: logging.Logger,
) -> None:
    """未消化一覧へのリプライを深掘りキューへ反映し、結果を確認応答する(GH#104)。

    指定できる番号 = 未消化候補 ∪ キュー在籍(過去にキュー入りした item はパス・
    再指定のため一覧から消えていても受け付ける)。候補にない番号は本文(観点の一部)
    扱いで無視されるため、確認応答に「何が登録されたか」を必ず列挙する(黙って
    落とさない)。同じリプライの再配達は反映も確認応答もしない(GH#335)。
    """
    valid_ids = {row["item_id"] for row in pending_dig_items(conn)} | queue_item_ids(conn)
    instructions = parse_dig_reply(text, valid_ids)
    if not instructions:
        reply(DIG_REPLY_GUIDE)
        return
    # 指定はまとめて 1 つのトランザクションで反映する(接続は autocommit)。途中でロック競合に
    # なったら全部を戻し、再配達で全部をやり直す(GH#181)。反映済みの指定をやり直すと
    # requested_at が動き、生成中の深掘りの compare-and-set(deepdive)が外れて同じ依頼を
    # 翌朝も掘ってしまうため。反映の後、offset を保存する前に止まったときの再配達は、
    # リプライの記帳で見分ける(記帳と反映を同じトランザクションに入れる。GH#335)
    conn.execute("BEGIN IMMEDIATE")
    try:
        recorded = _record_dig_backlog_reply(conn, chat_id, message)
        refused = apply_instructions(conn, instructions) if recorded else set()
        # 全部の番号を断ったら、記帳も残さない
        conn.execute("ROLLBACK" if len(refused) == len(instructions) else "COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if not recorded:
        logger.info("反映済みの深掘り指定の再配達を破棄", extra={"stage": "poll"})
        return
    lines = []
    for instruction in instructions:
        if instruction.action == "pass":
            lines.append(f"⏭️ {instruction.item_id} を深掘り対象から外しました")
            continue
        if instruction.item_id in refused:
            lines.append(f"⚠️ {instruction.item_id} は取り下げた記事のため登録できません")
            continue
        # 返信は parse_mode=HTML。観点は本人の自由文なので escape して埋め込む
        # (設計 04 §1。キューには原文のまま記録する。GH#194)。表示だけ上限で切る
        if instruction.angle:
            lines.append(
                f"🔍 {instruction.item_id} を登録しました"
                f"(観点: {escape_and_truncate(instruction.angle, DIG_ACK_ANGLE_MAX_CHARS)})"
            )
            continue
        # 観点を省いた再指定は前回の観点を引き継ぐ(apply_instructions の COALESCE)。
        # 入力ではなく反映後のキューの観点を出す(GH#228)
        kept = conn.execute(
            "SELECT angle FROM dig_queue WHERE item_id = ?", (instruction.item_id,)
        ).fetchone()
        if kept is not None and kept["angle"]:
            lines.append(
                f"🔍 {instruction.item_id} を登録しました"
                "(前回の観点を引き継ぎ: "
                f"{escape_and_truncate(kept['angle'], DIG_ACK_ANGLE_MAX_CHARS)})"
            )
        else:
            lines.append(f"🔍 {instruction.item_id} を登録しました(観点なし)")
    for message in pack_lines(lines, DIG_ACK_MAX_CHARS):
        reply(message)
    logger.info(
        "深掘り指定を記録",
        extra={
            "stage": "poll",
            "extra": {
                "requests": sum(1 for i in instructions if i.action == "request"),
                "passes": sum(1 for i in instructions if i.action == "pass"),
            },
        },
    )


def _record_dig_backlog_reply(conn: sqlite3.Connection, chat_id: int, message: dict) -> bool:
    """深掘りの指定を反映するリプライを記帳し、初めて受けたなら True を返す(GH#335)。

    受信したリプライの (chat_id, message_id) を冪等キーにする(migration 026 の主キー。感想の
    _insert_note と同じ形)。message_id が int でない(Telegram は必ず付ける)ときは記帳せず、
    初めての受信として扱う(キーなしで反映する)。
    """
    message_id = message.get("message_id")
    if type(message_id) is not int:  # bool は int の派生型のため除く
        return True
    return (
        conn.execute(
            "INSERT INTO dig_backlog_replies (chat_id, message_id) VALUES (?, ?) "
            "ON CONFLICT (chat_id, message_id) DO NOTHING",
            (chat_id, message_id),
        ).rowcount
        == 1
    )


def _replied_dig_backlog(conn: sqlite3.Connection, replied: object) -> bool:
    """リプライ先が未消化 🔖 一覧のメッセージか(台帳照合。GH#104)。"""
    if not isinstance(replied, dict):
        return False
    message_id = replied.get("message_id")
    if type(message_id) is not int:  # bool 除外(_replied_ledger_row と同じ理由)
        return False
    return (
        conn.execute(
            "SELECT 1 FROM dig_backlog_messages WHERE message_id = ?", (message_id,)
        ).fetchone()
        is not None
    )


def _replied_item_id(conn: sqlite3.Connection, replied: object, chat_id: int) -> int | None:
    """リプライ先が digest の記事メッセージか、記事の和訳・詳しくなら item_id を返す。

    外部 API 由来のネスト値は形を仮定しない(型不正は「記事へのリプライでない」扱い)。
    digest_messages は owner chat にしか送っていないため message_id 単独で一意に引ける。
    和訳・📖 詳しく・夜の追い掛けは reply_targets で引く(GH#841・GH#844)。カードから送った和訳は、
    先に呼ぶ _replied_dig_thread が受ける。
    ヘッダは _replied_digest_id(GH#96)・深掘りカードとその返事は _replied_dig_thread
    (GH#126)・台帳に無いメッセージ(知らせ・出来事の調査のカードなど)は対象外。
    """
    row = _replied_ledger_row(conn, replied, "item_id IS NOT NULL")
    if row is None:
        row = _replied_target(conn, replied, chat_id)
    return row["item_id"] if row is not None else None


def _replied_target(conn: sqlite3.Connection, replied: object, chat_id: int) -> sqlite3.Row | None:
    """リプライ先が和訳・📖 詳しく・夜の追い掛けなら、その記事とカードを返す(GH#841・GH#844)。"""
    if not isinstance(replied, dict):
        return None
    message_id = replied.get("message_id")
    if type(message_id) is not int:  # bool は int の派生型のため isinstance では素通りする
        return None
    return find_reply_target(conn, chat_id, message_id)


def _replied_dig_thread(
    conn: sqlite3.Connection, replied: object, chat_id: int
) -> tuple[int, int] | None:
    """リプライ先が深掘り概要カードかその返事、カードから送った和訳なら (dig_result_id, item_id) を
    返す(GH#126・GH#841)。

    カードと返事は owner chat にしか送っていないため message_id 単独で引ける。返事と和訳への
    リプライは、元のカードに帰属させる(同じカードのやり取りとして続ける)。
    """
    if not isinstance(replied, dict):
        return None
    message_id = replied.get("message_id")
    if type(message_id) is not int:  # bool は int の派生型のため isinstance では素通りする
        return None
    row = conn.execute(
        "SELECT id, item_id FROM dig_results WHERE message_id = ?", (message_id,)
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT r.id, r.item_id FROM dig_questions q "
            "JOIN dig_results r ON r.id = q.dig_result_id WHERE q.answer_message_id = ?",
            (message_id,),
        ).fetchone()
    if row is not None:
        return row["id"], row["item_id"]
    target = find_reply_target(conn, chat_id, message_id)
    if target is None or target["dig_result_id"] is None:
        return None
    return target["dig_result_id"], target["item_id"]


def _handle_dig_card_reply(
    conn: sqlite3.Connection,
    config: Config,
    thread: tuple[int, int],
    message: dict,
    chat_id: int,
    text: str,
    reply: Callable[[str], None],
    logger: logging.Logger,
    now: datetime,
    answer_worker: AnswerWorker | None,
) -> None:
    """深掘りカード・その返事へのリプライ(GH#126 / 設計 06 §6)。

    感想としては従来どおり item_notes に記録する(朝の export が Obsidian に投影するのは、
    digest に記事メッセージとして送った item だけ。設計 04 §5)。そのうえで質問として台帳に
    積み、別プロセスの `intel answer` が返事を作って送る(LLM の待ちで受信を止めない)。
    上限を超えた日・上限 0 は記録だけ。

    カードで議論を開いていれば(GH#407)、議論の一手として積む。本文が議論を終える言葉なら
    まとめとして積み、議論を閉じる。まとめは 1 日の上限で止めない(上限で議論を閉じられなく
    ならないように。上限 0 では返事を作れないので受けない)。
    """
    dig_result_id, item_id = thread
    message_id = message.get("message_id")
    if type(message_id) is int and question_received(conn, message_id):
        # 台帳に積んだ後、offset を保存する前に止まると同じ update が再配達される。
        # 受け付け済みなら何もしない(感想も返事も二重にしない)
        logger.info("受け付け済みの質問の再配達を破棄", extra={"stage": "poll", "item_id": item_id})
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        receipt = receive_question(
            conn,
            config,
            dig_result_id,
            item_id,
            text,
            now=now,
            chat_id=chat_id,
            message_id=_message_key(message),
            # 形は _replied_dig_thread が確かめ済み
            replied_message_id=message["reply_to_message"]["message_id"],
        )
        # Obsidian への反映は、export が感想を投影する item のときだけ案内する。🔖 保存節にだけ
        # 載った X ブックマークのカードなど、対象外の item への感想は item_notes に残るだけ(GH#229)
        projected = receipt.outcome == "noted" and note_projection_date(conn, item_id) is not None
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    log_extra = {"stage": "poll", "item_id": item_id}
    cap = config.dig.answer_daily_cap
    match receipt.outcome:
        case "withdrawn":
            _refuse_withdrawn_note(item_id, reply, logger)
            return
        case "repeated":
            # 質問として受け付けなかった感想(上限・上限 0)は台帳に無く、上の判定では分からない。
            # 感想の記帳で判定する(GH#193)
            logger.info("記録済みの感想の再配達を破棄", extra=log_extra)
            return
        case "noted":
            logger.info("感想を記録", extra=log_extra)
            reply(NOTED_PROJECTED if projected else NOTED)
            return
        case "capped":
            logger.warning(f"質問の上限({cap} 件/日)に達したため返事を作らない", extra=log_extra)
            logger.info("感想を記録", extra=log_extra)
            reply(f"📝 記録しました。今日の返事の上限({cap} 件)に達したため、返事は作りません")
            return
    if receipt.wrap:
        accepted = "議論のまとめを受け付けた"
        notice = "🧾 議論をまとめています(数分かかることがあります)"
    elif receipt.discussion:
        accepted = "議論の一手を受け付けた"
        notice = "💬 返事を作っています(数分かかることがあります)"
    else:
        accepted = "質問を受け付けた"
        notice = "📝 記録しました。返事を作っています(数分かかることがあります)"
    logger.info(accepted, extra=log_extra)
    reply(notice)
    if answer_worker is not None:
        answer_worker.kick(logger)


def _handle_item_note(
    conn: sqlite3.Connection,
    item_id: int,
    message: dict,
    chat_id: int,
    text: str,
    reply: Callable[[str], None],
    logger: logging.Logger,
) -> None:
    """記事のメッセージと、その和訳・詳しく・追い掛けへのリプライ = 感想(GH#92・GH#841・GH#844)。

    取り下げた記事への感想は残さない(設計 07 §7)。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        outcome = record_item_note(
            conn, item_id, text, chat_id=chat_id, message_id=_message_key(message)
        )
        projected = note_projection_date(conn, item_id) is not None
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    log_extra = {"stage": "poll", "item_id": item_id}
    if outcome == "withdrawn":
        _refuse_withdrawn_note(item_id, reply, logger)
        return
    if outcome == "repeated":
        logger.info("記録済みの感想の再配達を破棄", extra=log_extra)
        return
    logger.info("感想を記録", extra=log_extra)
    reply(NOTED_PROJECTED if projected else NOTED)


def _refuse_withdrawn_note(
    item_id: int, reply: Callable[[str], None], logger: logging.Logger
) -> None:
    logger.info("取り下げた記事へのリプライを破棄", extra={"stage": "poll", "item_id": item_id})
    reply("⚠️ 取り下げた記事のため、感想と質問は受け付けません")


# 記事以外への感想の記帳(GH#96・GH#440。記事への感想は app/item_feedback.py)。
# 受信したリプライの (chat_id, message_id) を冪等キーにする
# (GH#193。migration 019 の UNIQUE)
_WEEKLY_NOTE_SQL = (
    "INSERT INTO weekly_question_notes (question_id, note, chat_id, message_id) "
    "VALUES (?, ?, ?, ?) ON CONFLICT (chat_id, message_id) DO NOTHING"
)
_DIGEST_NOTE_SQL = (
    "INSERT INTO digest_notes (digest_id, note, chat_id, message_id) VALUES (?, ?, ?, ?) "
    "ON CONFLICT (chat_id, message_id) DO NOTHING"
)


def _insert_note(
    conn: sqlite3.Connection, sql: str, parent_id: int, note: str, chat_id: int, message: dict
) -> bool:
    """感想を記帳し、記帳したら True を返す(GH#193)。

    記帳した後、offset を保存する前に止まる(または保存に失敗する)と同じ update が再配達される。
    同じリプライを記帳済みなら記帳せずに False を返す(記帳と処理済みの判定を同じ 1 文で確定する)。
    message_id が int でない(Telegram は必ず付ける)ときは、キーなしで記帳する。
    """
    return conn.execute(sql, (parent_id, note, chat_id, _message_key(message))).rowcount == 1


def _handle_digest_note(
    conn: sqlite3.Connection,
    digest_id: int,
    message: dict,
    chat_id: int,
    text: str,
    reply: Callable[[str], None],
    logger: logging.Logger,
    *,
    unmatched: bool = False,
) -> None:
    """ダイジェストのヘッダへのリプライ = その日の感想(GH#96)。

    unmatched は、どの記事か分からないリプライを、最新のダイジェストへの感想にするとき(GH#844)。
    記録済みのリプライの再配達は、行き先を決める前に _digest_note_recorded で破棄してある。
    """
    _insert_note(conn, _DIGEST_NOTE_SQL, digest_id, text, chat_id, message)
    conn.commit()
    logger.info(
        "ダイジェスト感想を記録", extra={"stage": "poll", "extra": {"unmatched": unmatched}}
    )
    reply(UNMATCHED_NOTED if unmatched else DIGEST_NOTED)


def _digest_note_recorded(conn: sqlite3.Connection, chat_id: int, message: dict) -> bool:
    """このメッセージを、ダイジェストへの感想として記録済みか(再配達。GH#193・GH#844)。

    行き先を決める前に見る。どの記事か分からずに記録した後、再配達までに記事との対応が書かれると、
    行き先が変わって、記事への感想としてもう一度記録してしまうため。
    """
    row = conn.execute(
        "SELECT 1 FROM digest_notes WHERE chat_id = ? AND message_id = ?",
        (chat_id, _message_key(message)),
    ).fetchone()
    return row is not None


def _latest_sent_digest_id(conn: sqlite3.Connection) -> int | None:
    """送信済みの最新のダイジェスト。1 つも無ければ None。"""
    row = conn.execute(
        "SELECT id FROM digests WHERE delivery_status = 'sent' ORDER BY digest_date DESC LIMIT 1"
    ).fetchone()
    return row["id"] if row else None


def _message_key(message: dict) -> int | None:
    """受信したメッセージの id。int でなければ None(bool は int の派生型のため除く)。"""
    message_id = message.get("message_id")
    return message_id if type(message_id) is int else None


def _replied_weekly_question(conn: sqlite3.Connection, replied: object) -> int | None:
    """リプライ先が週の仮説の問いのメッセージなら、その問いの id を返す(GH#440)。"""
    if not isinstance(replied, dict):
        return None
    message_id = replied.get("message_id")
    if type(message_id) is not int:  # bool は int の派生型のため isinstance では素通りする
        return None
    row = conn.execute(
        "SELECT id FROM weekly_questions WHERE message_id = ?", (message_id,)
    ).fetchone()
    return row["id"] if row else None


def _replied_digest_id(conn: sqlite3.Connection, replied: object) -> int | None:
    """リプライ先が digest のヘッダメッセージなら digest_id を返す(GH#96)。"""
    row = _replied_ledger_row(conn, replied, "item_id IS NULL")
    return row["digest_id"] if row else None


def _replied_ledger_row(
    conn: sqlite3.Connection, replied: object, where: str
) -> sqlite3.Row | None:
    if not isinstance(replied, dict):
        return None
    message_id = replied.get("message_id")
    if type(message_id) is not int:  # bool は int の派生型のため isinstance では素通りする
        return None
    # --force の置換で印を付けた前の世代の行(superseded_at)も引く。Telegram に残る
    # 置換の前のメッセージへのリプライも、そのメッセージの記事・digest に帰属させる(GH#190)
    return conn.execute(
        f"SELECT digest_id, item_id FROM digest_messages WHERE message_id = ? AND {where}",
        (message_id,),
    ).fetchone()
