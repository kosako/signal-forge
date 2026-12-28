"""外のアプリへ渡す一覧と全文(`intel reader list`・`reader get`。GH#763・GH#765・ADR 0008)。

記事・ニュース・深掘り・調査と、依頼の状態を、版つきの JSON にする。形の正本は設計 07。

- DB を読むだけで、vault もネットワークも使わない
- 変更は、項目ごとの中身の hash(rev)で見つける。相手が前に受け取った rev を渡すと、違う項目と、
  無くなった項目だけを返す。時刻で続きを取らないのは、時刻を残さずに変わるものがあるため
  (⭐ を外す、期限で消える、--force で作り直す)
- 一覧には長い文を載せず、有るかどうかと rev・消す時刻だけを載せる。全文は、一覧の id を指定して
  取る。どちらも同じ所(_Reader)で組み立てるので、一覧に出ない文は、id を指定しても出ない
- X の投稿の本文・原題・引用は渡さない。LLM が書いた見出しと要約は、投稿でも渡す
- 取り下げた記事(withdrawals)と、それをもとに作ったものは出さず、相手に消させる
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta

from app.config import Config
from app.models import link_host, parse_focus_json, parse_news_json
from app.news_choice import event_key, news_choices
from app.normalize import is_x_url
from app.note_body import (
    DISCUSSION_FOOTER,
    bilingual_body,
    explainer_body,
    investigation_body,
)
from app.withdrawals import erased_topics, withdrawn_investigation, withdrawn_item

VERSION = 1
_TIME = "%Y-%m-%dT%H:%M:%SZ"
# 依頼の状態(ADR 0008 の決定 5)。届けたかどうかは状態に含めない
_STATES = {"requested": "accepted", "running": "making", "done": "done", "failed": "failed"}
_QUESTION_STATES = {"pending": "waiting", "answered": "answered", "failed": "failed"}
# 項目が持ちうる長い文
_KINDS = {
    "article": ("translation",),
    "dig": ("explainer", "bilingual"),
    "investigation": ("note",),
}
# ノートの本文だけを取り出す(ノートでない translation は、そのまま渡す)
_BODIES = {
    "explainer": explainer_body,
    "bilingual": bilingual_body,
    "note": investigation_body,
}


def reader_list(
    conn: sqlite3.Connection,
    config: Config,
    known: Mapping[str, str] | None = None,
    *,
    now: datetime | None = None,
) -> dict:
    """一覧。known(id → 前に受け取った rev)を渡すと、変わった項目と無くなった項目だけにする。"""
    known = known or {}
    reader = _read(conn, config, now)
    entries = reader.entries
    current = {entry["id"]: _rev(json.dumps(entry, sort_keys=True)) for entry in entries}
    return {
        "version": VERSION,
        "generated_at": reader.now,
        # 受け取った側の項目の数が、反映した後にこれと同じになる
        "total": len(entries),
        "entries": [
            {"rev": current[entry["id"]], **entry}
            for entry in entries
            if known.get(entry["id"]) != current[entry["id"]]
        ],
        "removed": [reader.removed(key) for key in known if key not in current],
    }


def reader_get(
    conn: sqlite3.Connection,
    config: Config,
    ids: Iterable[str],
    *,
    now: datetime | None = None,
) -> dict:
    """一覧の id を指定して、長い文の全文と、感想・質問・返事を取る。頼んだ順に返す。"""
    reader = _read(conn, config, now)
    found = {entry["id"]: entry for entry in reader.entries}
    asked = list(dict.fromkeys(ids))
    return {
        "version": VERSION,
        "generated_at": reader.now,
        "entries": [reader.contents(found[key]) for key in asked if key in found],
        "removed": [reader.removed(key) for key in asked if key not in found],
    }


def not_listed(
    conn: sqlite3.Connection, config: Config, ids: Iterable[str], *, now: datetime | None = None
) -> dict[str, str]:
    """ids のうち、今の一覧に出ないもの → 理由(withdrawn か gone)。"""
    reader = _read(conn, config, now)
    listed = {entry["id"] for entry in reader.entries}
    return {key: reader.removed(key)["reason"] for key in ids if key not in listed}


def _read(conn: sqlite3.Connection, config: Config, now: datetime | None) -> _Reader:
    """すべての表を同じ時点で読む(途中の書き込みで、項目どうしの食い違いを出さない)。"""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    conn.execute("BEGIN")
    try:
        return _Reader(conn, config, moment.strftime(_TIME))
    finally:
        conn.execute("ROLLBACK")


def parse_known(text: str) -> dict[str, str]:
    """相手が持っている項目の id → rev。形が違えば ValueError。"""
    try:
        data = json.loads(text)
    except RecursionError:
        raise ValueError("入れ子が深すぎる") from None
    if not isinstance(data, dict) or not all(isinstance(rev, str) for rev in data.values()):
        raise ValueError("id と rev の文字列の組ではない")
    return data


class _Reader:
    """1 つの時点の DB から項目を組み立てる。"""

    def __init__(self, conn: sqlite3.Connection, config: Config, now: str) -> None:
        self._conn = conn
        self.now = now
        self._ttl = timedelta(days=config.retention.cache_ttl_days)
        self._full_texts: dict[str, str] = {}  # rev → 全文
        self._notes = self._load_notes()
        self._questions = self._load_questions()
        self._expired = self._load_expired()
        self._erased_topics = erased_topics(conn)
        self.entries, self._withdrawn_ids = self._load_entries()

    def removed(self, key: str) -> dict:
        return {"id": key, "reason": "withdrawn" if key in self._withdrawn_ids else "gone"}

    def contents(self, entry: dict) -> dict:
        """項目 1 つの全文・感想・質問と、無い文の理由。"""
        texts = entry.get("texts", [])
        shown = {text["kind"] for text in texts}
        return {
            "id": entry["id"],
            "texts": [text | {"markdown": self._full_texts[text["rev"]]} for text in texts],
            "missing": [
                {"kind": kind, "reason": self._why_missing(entry["id"], kind)}
                for kind in _KINDS.get(entry["type"], ())
                if kind not in shown
            ],
            "notes": self._notes.get(entry["id"], []),
            "questions": self._questions.get(entry["id"], []),
        }

    def _why_missing(self, key: str, kind: str) -> str:
        return "expired" if (key, kind) in self._expired else "absent"

    def _load_entries(self) -> tuple[list[dict], set[str]]:
        """出す項目と、取り下げで出さない項目の id。"""
        digests = self._conn.execute(
            "SELECT id, digest_date, status, generated_at, sent_at, item_ids, bookmark_item_ids,"
            " trend_json, focus_json FROM digests ORDER BY id"
        ).fetchall()
        investigations = self._investigations()
        withdrawn = self._withdrawn(digests)
        entries = [
            *(self._digest(row) for row in digests),
            *self._articles(digests),
            *self._news(digests, investigations),
            *self._digs(),
            *investigations,
        ]
        shown = [_without(entry, withdrawn) for entry in entries if entry["id"] not in withdrawn]
        return shown, withdrawn

    def _withdrawn(self, digests: Iterable[sqlite3.Row]) -> set[str]:
        """取り下げた記事と、それをもとに作ったものの id(設計 07 §7 の表)。"""
        items = {
            row["ref_id"]
            for row in self._conn.execute("SELECT ref_id FROM withdrawals WHERE kind = 'item'")
        }
        ids = {f"article:{item_id}" for item_id in items}
        ids |= {
            f"dig:{row['id']}"
            for row in self._conn.execute(
                f"SELECT r.id FROM dig_results AS r WHERE {withdrawn_item('r.item_id')}"
            )
        }
        # 出来事も調査も、残した材料で判断する(リンクは材料の中から選んである。設計 01 §7)
        ids |= {
            f"news:{row['id']}:{position}"
            for row in digests
            for position, event in enumerate(parse_news_json(row["trend_json"]) or [], start=1)
            if not items.isdisjoint(event.source_ids)
        }
        return ids | {
            f"investigation:{row['id']}"
            for row in self._conn.execute(
                f"SELECT n.id FROM news_investigations AS n WHERE {withdrawn_investigation('n')}"
            )
        }

    # --- 朝の配信と記事 ---

    def _digest(self, row: sqlite3.Row) -> dict:
        return {
            "id": f"digest:{row['id']}",
            "type": "digest",
            "date": row["digest_date"],
            "generated_at": row["generated_at"],
            "sent_at": row["sent_at"],
            "degraded": row["status"] == "degraded",
            "articles": [f"article:{i}" for i in json.loads(row["item_ids"])],
            "bookmarks": [f"article:{i}" for i in json.loads(row["bookmark_item_ids"] or "[]")],
            "news": [
                f"news:{row['id']}:{position}"
                for position, _ in enumerate(parse_news_json(row["trend_json"]) or [], start=1)
            ],
            # 本文を読めない配信には、消した話題の名前が残る(設計 01 §6)
            "focus": [
                topic.name
                for topic in parse_focus_json(row["focus_json"]) or []
                if topic.name and topic.topic_id not in self._erased_topics
            ],
            "notes": len(self._notes.get(f"digest:{row['id']}", [])),
        }

    def _articles(self, digests: Iterable[sqlite3.Row]) -> list[dict]:
        delivered = {
            item_id
            for row in digests
            for item_id in (
                *json.loads(row["item_ids"]),
                *json.loads(row["bookmark_item_ids"] or "[]"),
            )
        }
        touched = {
            row[0]
            for row in self._conn.execute(
                "SELECT item_id FROM dig_results UNION SELECT item_id FROM item_translations"
                " UNION SELECT item_id FROM item_keeps UNION SELECT item_id FROM item_notes"
                " UNION SELECT item_id FROM dig_queue"
                " WHERE status = 'queued'"
                " AND (requested_at IS NOT NULL OR now_requested_at IS NOT NULL)"
                " UNION SELECT item_id FROM dig_outside_requests WHERE status <> 'done'"
            )
        }
        rows = self._conn.execute(
            """
            SELECT items.id, items.title, items.canonical_url, items.published_at,
                   sources.name AS source, analyses.id AS analysis_id, analyses.title_ja,
                   analyses.summary, analyses.implication, analyses.recommendation_reason,
                   analyses.category, analyses.topic,
                   analyses.degraded, analyses.extraction_failed, analyses.source_language,
                   item_keeps.kept_at, dig_dismissals.item_id IS NOT NULL AS dismissed,
                   item_skips.item_id IS NOT NULL AS skipped
            FROM items
            JOIN sources ON sources.id = items.source_id
            LEFT JOIN analyses ON analyses.id = (
                SELECT id FROM analyses WHERE item_id = items.id
                ORDER BY analyzed_at DESC, id DESC LIMIT 1
            )
            LEFT JOIN item_keeps ON item_keeps.item_id = items.id
            LEFT JOIN dig_dismissals ON dig_dismissals.item_id = items.id
            LEFT JOIN item_skips ON item_skips.item_id = items.id
            WHERE items.id IN (SELECT value FROM json_each(?))
            ORDER BY items.id
            """,
            (json.dumps(sorted(delivered | touched)),),
        ).fetchall()
        reactions = self._latest_signals("reaction")
        followups = self._latest_signals("followup_dig")
        dig_requests = self._dig_requests()
        translation_requests = self._translation_requests()
        translations = self._translations()
        return [
            {
                **self._article(row),
                "reaction": reactions.get(row["id"]),
                "read": followups.get(row["id"]) == "yes",
                "dismissed": bool(row["dismissed"]),
                "skipped": bool(row["skipped"]),
                "kept_at": row["kept_at"],
                "notes": len(self._notes.get(f"article:{row['id']}", [])),
                "dig_request": dig_requests.get(row["id"]),
                "translation_request": translation_requests.get(row["id"]),
                "texts": [] if is_x_url(row["canonical_url"]) else translations.get(row["id"], []),
            }
            for row in rows
        ]

    def _article(self, row: sqlite3.Row) -> dict:
        # degraded の行の要約・理由・示唆は、分析の失敗を表す定型文か原題
        analyzed = row["analysis_id"] is not None and not row["degraded"]
        is_post = is_x_url(row["canonical_url"])
        original = None if is_post else row["title"]  # 投稿の原題は、投稿の文でありうる
        title = row["title_ja"] or original or None
        return {
            "id": f"article:{row['id']}",
            "type": "article",
            "title": title,
            "original_title": original if original != title else None,
            "url": row["canonical_url"],
            "is_post": is_post,
            "source": row["source"],
            "published_at": row["published_at"],
            "language": row["source_language"],
            "analyzed": analyzed,
            # 本文を読めずに作った要約か(記事のメッセージの ⚠️ と同じ)
            "body_missing": analyzed and bool(row["extraction_failed"]),
            "category": row["category"] if analyzed else None,
            "topic": row["topic"] if analyzed else None,
            "summary": row["summary"] if analyzed else None,
            "implication": row["implication"] if analyzed else None,
            "reason": row["recommendation_reason"] if analyzed else None,
        }

    def _latest_signals(self, kind: str) -> dict[int, str]:
        """記事ごとの最新の記録(同じ秒は id の大きい方。設計 01 §7)。"""
        return dict(
            self._conn.execute(
                """
                SELECT item_id, value FROM (
                    SELECT item_id, value, row_number() OVER (
                        PARTITION BY item_id ORDER BY created_at DESC, id DESC
                    ) AS position
                    FROM signals WHERE kind = ?
                ) WHERE position = 1
                """,
                (kind,),
            ).fetchall()
        )

    # --- 感想と質問 ---

    def _load_notes(self) -> dict[str, list[dict]]:
        """記事と配信への感想(古い順)。

        深掘りカードへのリプライは、感想と質問の両方の台帳に入る。質問として受け付けたものは
        深掘りの側に出すので、ここでは除く(読んだのまとめ確認と同じ。app/delivery/surveys.py)。
        外のアプリから届いた深掘りへの質問と感想も同じ(GH#829)。
        """
        notes: dict[str, list[dict]] = {}
        for row in self._conn.execute(
            """
            SELECT 'article:' || item_id AS owner, created_at, note, id FROM item_notes AS n
            WHERE NOT EXISTS (
                SELECT 1 FROM dig_questions AS q
                WHERE q.question_message_id = n.message_id OR q.item_note_id = n.id
            )
            UNION ALL
            SELECT 'digest:' || digest_id, created_at, note, id FROM digest_notes
            ORDER BY owner, id
            """
        ):
            notes.setdefault(row["owner"], []).append(
                {"created_at": row["created_at"], "text": row["note"]}
            )
        return notes

    def _load_questions(self) -> dict[str, list[dict]]:
        """深掘りごとの、リプライ(質問・感想)とボタンの依頼と、その返事(受け付けた順)。"""
        questions: dict[str, list[dict]] = {}
        for row in self._conn.execute(
            "SELECT dig_result_id, created_at, request, kind, question, status, answer,"
            " answered_at"
            " FROM dig_questions ORDER BY id"
        ):
            questions.setdefault(f"dig:{row['dig_result_id']}", []).append(
                {
                    "created_at": row["created_at"],
                    "request": row["request"],
                    "kind": row["kind"],
                    "question": row["question"],
                    "state": _QUESTION_STATES[row["status"]],
                    "answer": (row["answer"] or "").removesuffix(DISCUSSION_FOOTER) or None,
                    "answered_at": row["answered_at"],
                }
            )
        return questions

    # --- 依頼の状態 ---

    def _dig_requests(self) -> dict[int, dict]:
        """終わっていない深掘りの依頼と、作れなかった外のアプリからの依頼(GH#828)。

        🔖 で自動で並んだだけの記事は、依頼に数えない。両方から頼んであれば、作り始めた方を出し、
        どちらもまだなら Telegram の依頼を出す。
        """
        outside = {
            row["item_id"]: {"state": _STATES[row["status"]], "requested_at": row["requested_at"]}
            for row in self._conn.execute(
                "SELECT item_id, status, requested_at FROM dig_outside_requests"
                " WHERE status <> 'done'"
            )
        }
        making = {i: request for i, request in outside.items() if request["state"] == "making"}
        queued = {
            row["item_id"]: {
                # 今すぐの作成中にパスして頼み直すと、前の作り始めの印だけが残る
                "state": "making"
                if row["now_requested_at"] and row["now_started_at"]
                else "accepted",
                "requested_at": row["now_requested_at"] or row["requested_at"],
            }
            for row in self._conn.execute(
                "SELECT item_id, requested_at, now_requested_at, now_started_at FROM dig_queue"
                " WHERE status = 'queued'"
                " AND (requested_at IS NOT NULL OR now_requested_at IS NOT NULL)"
            )
        }
        return outside | queued | making

    def _translation_requests(self) -> dict[int, dict]:
        """記事ごとの最新の和訳の依頼。

        送り終える前に期限で消えた和訳は、台帳では failed になる。訳した時刻があれば、できたとする
        (届けたかどうかで状態を変えない)。
        """
        return {
            row["item_id"]: {"state": _STATES[row["state"]], "requested_at": row["requested_at"]}
            for row in self._conn.execute(
                "SELECT item_id, iif(translated_at IS NOT NULL, 'done', status) AS state,"
                " requested_at FROM item_translations ORDER BY id"
            )
        }

    # --- 期限のある文 ---

    def _translations(self) -> dict[int, list[dict]]:
        """記事ごとの、いちばん長く持てる和訳(記事の和訳か、深掘りの対訳から作った和訳)。"""
        texts: dict[int, list[dict]] = {}
        for row in self._conn.execute(
            """
            SELECT item_id, translation_ja, translated_at AS made_at FROM item_translations
            WHERE translation_ja IS NOT NULL
            UNION ALL
            SELECT item_id, translation_ja, created_at FROM dig_results
            WHERE translation_ja IS NOT NULL AND bilingual_language IS NOT NULL
            ORDER BY made_at, translation_ja
            """
        ):
            text = self._expiring_text("translation", row["translation_ja"], row["made_at"])
            if text is not None:
                texts[row["item_id"]] = [text]
        return texts

    def _expiring_text(self, kind: str, body: str | None, made_at: str | None) -> dict | None:
        """作った時刻から cache_ttl_days で消える文。

        期限は purge(app/purge.py)と同じ数え方。purge が動く前でも、過ぎていれば無いものとする。
        作った時刻が無く、消す時刻を示せない文は出さない。
        """
        if body is None or made_at is None:
            return None
        expires_at = self._expires_at(made_at)
        return self._text(kind, body, expires_at) if expires_at > self.now else None

    def _expires_at(self, made_at: str) -> str:
        return (datetime.strptime(made_at, _TIME) + self._ttl).strftime(_TIME)

    def _load_expired(self) -> set[tuple[str, str]]:
        """期限を過ぎた対訳・和訳を持っていた(項目の id, kind)。

        文が残っているかでなく時刻で決め、purge の前と後で理由が変わらないようにする。深掘りは、
        対訳を渡せたもの(本文の言語が日本語以外と決まったもの)だけを見る。
        """
        expired: set[tuple[str, str]] = set()
        for row in self._conn.execute(
            """
            SELECT t.item_id, NULL AS dig_id, t.translated_at AS made_at, items.canonical_url
            FROM item_translations AS t JOIN items ON items.id = t.item_id
            WHERE t.translated_at IS NOT NULL
            UNION ALL
            SELECT r.item_id, r.id, r.created_at, items.canonical_url
            FROM dig_results AS r JOIN items ON items.id = r.item_id
            WHERE r.bilingual_language IS NOT NULL
            """
        ):
            if is_x_url(row["canonical_url"]) or self._expires_at(row["made_at"]) > self.now:
                continue
            expired.add((f"article:{row['item_id']}", "translation"))
            if row["dig_id"] is not None:
                expired.add((f"dig:{row['dig_id']}", "bilingual"))
        return expired

    def _text(self, kind: str, body: str | None, expires_at: str | None = None) -> dict | None:
        """読める文の有無と rev。expires_at が None なら、期限なしで持ってよい文。"""
        if body is not None and kind in _BODIES:
            body = _BODIES[kind](body)
        if not body:
            return None
        rev = _rev(body)
        self._full_texts[rev] = body
        return {"kind": kind, "rev": rev, "chars": len(body), "expires_at": expires_at}

    # --- ニュースと調査 ---

    def _news(self, digests: Iterable[sqlite3.Row], investigations: Iterable[dict]) -> list[dict]:
        requests = {
            entry["news"]: {"id": entry["id"], "state": entry["state"]}
            for entry in investigations
            if entry["news"] is not None
        }
        events = [
            (row, position, event)
            for row in digests
            for position, event in enumerate(parse_news_json(row["trend_json"]) or [], start=1)
        ]
        ids = sorted({item_id for _, _, event in events for item_id in event.item_ids})
        urls = dict(
            self._conn.execute(
                "SELECT id, canonical_url FROM items WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(ids),),
            ).fetchall()
        )
        choices = news_choices(self._conn)
        return [
            {
                "id": f"news:{row['id']}:{position}",
                "type": "news",
                "digest": f"digest:{row['id']}",
                "date": row["digest_date"],
                "position": position,
                "title": event.label,
                "summary": event.summary,
                "links": [
                    {"url": urls[i], "host": link_host(urls[i])}
                    for i in event.item_ids
                    if i in urls
                ],
                "event": event_key(event),
                "choice": choices.get((row["id"], event_key(event))),
                "investigation": requests.get(f"news:{row['id']}:{position}"),
            }
            for row, position, event in events
        ]

    def _investigations(self) -> list[dict]:
        headers = {
            f"header:{row[0]}"
            for row in self._conn.execute(
                "SELECT id FROM digest_messages"
                " WHERE item_id IS NULL AND news_json IS NOT NULL AND superseded_at IS NULL"
            )
        }
        entries = []
        for row in self._conn.execute(
            """
            SELECT n.id, n.digest_id, n.generation_key, n.event_index, n.label, n.summary,
                   n.item_ids, n.status,
                   n.requested_at, n.finished_at, n.card_json, n.note_markdown,
                   digests.digest_date, digests.trend_json
            FROM news_investigations AS n JOIN digests ON digests.id = n.digest_id
            ORDER BY n.id
            """
        ):
            # 依頼は、届けたヘッダに付く。作り直した配信の出来事には、番号や中身が同じでも結ばない。
            # 届ける前に CLI で頼んだものは、作り直しを見分けられないので結ばない
            events = parse_news_json(row["trend_json"]) or []
            position = row["event_index"]
            same = (
                row["generation_key"] in headers
                and position <= len(events)
                and (events[position - 1].label, events[position - 1].summary)
                == (row["label"], row["summary"])
                and events[position - 1].source_ids == json.loads(row["item_ids"])
            )
            done = row["status"] == "done"
            entries.append(
                {
                    "id": f"investigation:{row['id']}",
                    "type": "investigation",
                    "news": f"news:{row['digest_id']}:{position}" if same else None,
                    "date": row["digest_date"],
                    "title": row["label"],
                    "summary": row["summary"],
                    "state": _STATES[row["status"]],
                    "requested_at": row["requested_at"],
                    "finished_at": row["finished_at"],
                    "card": json.loads(row["card_json"]) if done and row["card_json"] else None,
                    "texts": _present(self._text("note", row["note_markdown"]) if done else None),
                }
            )
        return entries

    # --- 深掘り ---

    def _digs(self) -> list[dict]:
        return [
            {
                "id": f"dig:{row['id']}",
                "type": "dig",
                "article": f"article:{row['item_id']}",
                "created_at": row["created_at"],
                "angle": row["angle"],
                "review": row["review_status"],
                "card": json.loads(row["card_json"]) if row["card_json"] else None,
                "questions": _count_states(self._questions.get(f"dig:{row['id']}", [])),
                "texts": _present(
                    self._text("explainer", row["kept_note_markdown"]),
                    self._expiring_text("bilingual", row["bilingual"], row["created_at"])
                    if row["bilingual_language"] and not is_x_url(row["canonical_url"])
                    else None,
                ),
            }
            for row in self._conn.execute(
                # 書き出す前の行の source_note_markdown には、日本語の記事の原文もありうる。
                # 渡すのは、日本語以外と決まった本文の対訳を、書き出し終えた後(app/dig_publish.py)
                """
                SELECT r.id, r.item_id, r.created_at, r.angle, r.review_status, r.card_json,
                       r.kept_note_markdown, r.bilingual_language, items.canonical_url,
                       CASE WHEN r.published_at IS NOT NULL THEN r.source_note_markdown END
                         AS bilingual
                FROM dig_results AS r JOIN items ON items.id = r.item_id ORDER BY r.id
                """
            )
        ]


def _without(entry: dict, withdrawn: set[str]) -> dict:
    """取り下げた項目への参照を外す。"""
    if entry["type"] == "digest":
        kept = {
            key: [ref for ref in entry[key] if ref not in withdrawn]
            for key in ("articles", "bookmarks", "news")
        }
        return entry | kept
    if entry["type"] == "news" and (entry["investigation"] or {}).get("id") in withdrawn:
        return entry | {"investigation": None}
    return entry


def _count_states(questions: list[dict]) -> dict[str, int]:
    counts = dict.fromkeys(_QUESTION_STATES.values(), 0)
    for question in questions:
        counts[question["state"]] += 1
    return counts


def _present(*texts: dict | None) -> list[dict]:
    return [text for text in texts if text is not None]


def _rev(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]
