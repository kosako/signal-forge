"""週の仮説の問い(GH#440・設計 03 §4.2・04 §4)。

その週の行動から仮説を立て、本人が「そう」「ちがう」で答えられる問いにして、日曜の夜に送る。夜の
アンケートの 2 問(巡回した?・読むのにかかった時間)に代わる問いで、答えは次の週の材料にする。

- 作るのは日曜の朝バッチ(weekly 段)。その日(JST)の問いがあれば作らない(同じ週に 2 回は作らない)
- 材料は、直近 WINDOW_DAYS 日の行動。記事への反応(👍・📌・✅・👎)・感想・X の 🔖・❤️・🔁・読んだ・
  不要・出来事の調査の依頼と、コードで数えた週の集計(先週との比べ、未読の数、反応の時刻、夜の
  アンケートの答え、今の重点、ソース)。前の週までの問いと答え・補足も渡し、「ちがう」と答えた仮説を
  繰り返させない
- 根拠の件数はコードが数える。LLM には材料の id(s1・k1)だけを返させ、一覧に無い id は捨てる。根拠の
  無い仮説も捨てる。巡回についての仮説が無ければ、決まった文の問いを足す(毎晩の質問 1 の代わり)
- 材料の本文・話題の名前・前の週の問いは外部の本文に由来するので、prompt では nonce の囲みの中の
  data として渡す。関心プロファイルは本人が書いた file なので、囲みの外に置く
- 付加機能: LLM が失敗した週は作らず(ログには件数と失敗の種類だけ)、朝バッチは止めない

答えを使う(GH#440 の 2 本目):
- 今の重点ごとに、コードが「来週も重点のままでいい?」の問いを足す(focus_topic_id 付き)。
  ❌ ちがう はヘッダの 🎯 外すと同じ(受信デーモンが外す)。LLM には重点の当否の仮説を立てさせない
- 関心が移った・飽きたの仮説には、LLM が関心プロファイルに足す 1 行(profile_line)を添える。
  ⭕ そう と答えた後に案を送り、人が承認したときだけ「↑ 上げる」「↓ 下げる」の節に足す(外部の
  本文に由来する文を、人の承認なしに trusted な file に入れない)
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel

from app.analysis.llm import LLMEngine, LLMError, complete_with_retry
from app.config import Config
from app.focus import dismiss_topic, restore_topic
from app.jst import JST
from app.prompting import fill_template, sanitize
from app.withdrawals import (
    ERASED,
    ERASED_TOPIC,
    withdrawn_investigation,
    withdrawn_item,
    withdrawn_signal,
)

PROMPT_VERSION = "weekly-v004"
PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / f"{PROMPT_VERSION}.md"

WEEKDAY = 6  # datetime.weekday() の日曜。作る朝と送る夜
WINDOW_DAYS = 7
MIN_SIGNALS = 5  # 材料がこれより少ない週は作らない(根拠の薄い仮説しか立たない)
MAX_PER_KIND = 40  # 1 種類の材料の上限(新しい側から。X のいいねで材料が埋まらないように)
MAX_SIGNAL_TEXT = 160
MAX_NOTE = 200
MAX_QUESTION_CHARS = 120  # 長すぎる問い(prompt は 100 字以内を指示する)は捨てる
PREVIOUS_WEEKS = 4  # 前の週までの問いを渡す範囲(週)
MAX_PREVIOUS = 24
EXAMPLES = 2  # 送るときに添える根拠の見出しの例の数
EXAMPLE_CHARS = 40
PROFILE_LINE_CHARS = 60  # 関心プロファイルに足す 1 行の上限(prompt は 40 字以内を指示する)
FOCUS_NAME_CHARS = 30  # 重点の問いに入れる話題の名前の上限

Kind = Literal["interest_shift", "fatigue", "habit", "source", "focus", "patrol", "other"]
KINDS: tuple[str, ...] = get_args(Kind)
# LLM が立てる仮説の種類。今の重点の当否(focus)はコードが話題ごとに問うので、LLM には立てさせない
DraftKind = Literal["interest_shift", "fatigue", "habit", "source", "patrol", "other"]
# ⭕ そう のときに関心プロファイルに足す案を送る種類と、足す節
# (app.analysis.profile.PROFILE_SECTIONS のキー)
PROFILE_KINDS = {"interest_shift": "up", "fatigue": "down"}
# 巡回についての仮説が無い週に足す問い(毎晩の質問 1「自分から巡回した?」の代わり)
PATROL_FALLBACK = "今週も、ダイジェストのほかに、自分から情報を探しに巡回した日が多かった?"

ANSWER_CODES = {"y": "yes", "n": "no", "m": "unsure"}
ANSWER_LABELS = {"yes": "⭕ そう", "no": "❌ ちがう", "unsure": "🤷 どちらとも"}
SECTION_LABELS = {"up": "↑ 上げる", "down": "↓ 下げる"}
PROPOSAL_STATUS_LABELS = {"proposed": "承認待ち", "applied": "足した", "declined": "やめた"}

# 材料の種類と、送るときの根拠の印(今の重点の表示と同じ印。Telegram の 🔖 は 📌 で X の 🔖 と分ける)
SIGNAL_LABELS = {
    "tg_useful": ("👍", "記事への 👍 価値あり"),
    "tg_dig": ("📌", "記事への 🔖 深掘りしたい"),
    "tg_known": ("✅", "記事への ✅ 既知"),
    "tg_noise": ("👎", "記事への 👎 不要"),
    "note": ("📝", "記事への感想"),
    "read": ("📖", "読んだにした記事"),
    "dismissed": ("🚫", "不要にした記事"),
    "x_bookmark": ("🔖", "X のブックマーク"),
    "x_like": ("❤️", "X のいいね"),
    "x_self_rt": ("🔁", "X のリポスト"),
    "investigation": ("🔎", "出来事の調査の依頼"),
}
# 見出しの無い根拠の種類と、送るときの言い方
UNTITLED_EVIDENCE = {"stat": "週の集計", "previous": "前の週までの答え"}
_REACTION_KINDS = {"useful": "tg_useful", "dig": "tg_dig", "known": "tg_known", "noise": "tg_noise"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# 画面に出ない文字のうち、Unicode の分類(C = 制御・書式・私用・未割り当て)では見分けられないもの。
# 異体字セレクタなどの結合文字と、空白に見える字
_UNSEEN = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180d\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
    "\U000e0100-\U000e01ef]"
)


class HypothesisDraft(BaseModel):
    kind: DraftKind
    question: str
    evidence: list[str]  # 材料の id("s3")と集計の id("k1")。patrol は前の週までの答え("p1")も
    profile_line: str | None = None  # interest_shift・fatigue のときの、関心プロファイルに足す 1 行


class WeeklyDraft(BaseModel):
    hypotheses: list[HypothesisDraft]


@dataclass(frozen=True)
class Material:
    key: str  # prompt の中の id(材料は s1…、集計は k1…、前の週までの答えは p1…。答えが無ければ空)
    kind: str  # SIGNAL_LABELS か UNTITLED_EVIDENCE の種類
    text: str  # prompt に入れる本文(材料は外部由来。集計はコードの文だが、話題の名前を含みうる)
    title: str | None = None  # 送るときの例に使う見出し(外部由来。見出しの無い X の投稿は None)
    at: str = ""  # 材料の時刻(UTC の 'YYYY-MM-DDTHH:MM:SSZ')


@dataclass(frozen=True)
class Question:
    position: int
    kind: str
    question: str
    evidence: list[dict] = field(default_factory=list)  # [{"kind": ..., "title": ...}]
    focus_topic_id: int | None = None  # コードが足した今の重点の問いの話題
    profile_line: str | None = None  # 検査を通した、関心プロファイルに足す 1 行


@dataclass
class WeeklyRunResult:
    week_date: str
    skipped: str | None = None  # 作らなかった理由(not_sunday・exists・few_signals)
    signals: int = 0
    questions: int = 0
    dropped: int = 0  # 捨てた仮説(根拠が無い・長すぎる・重複・上限超え)
    llm_failed: bool = False


@dataclass(frozen=True)
class WeeklyAnswerResult:
    matched: bool
    recorded: bool
    focus_outcome: str | None
    proposal: sqlite3.Row | None
    duplicate: bool = False


def run_weekly(
    conn: sqlite3.Connection,
    config: Config,
    engine: LLMEngine,
    logger: logging.Logger,
    *,
    run_id: str | None = None,
    now: datetime | None = None,
    store: bool = True,
) -> tuple[WeeklyRunResult, list[Question]]:
    """日曜なら、その週の仮説を作って台帳に残す。store=False は作るだけ(intel weekly --preview)。"""
    now = now or datetime.now(UTC)
    week_date = now.astimezone(JST).strftime("%Y-%m-%d")
    result = WeeklyRunResult(week_date=week_date)
    extra = {"run_id": run_id, "stage": "weekly"}
    if store and now.astimezone(JST).weekday() != WEEKDAY:
        result.skipped = "not_sunday"
        return result, []
    if store and has_questions(conn, week_date):
        result.skipped = "exists"
        logger.info("今週の仮説は作り済み", extra=extra)
        return result, []
    signals = collect_signals(conn, now)
    result.signals = len(signals)
    if len(signals) < MIN_SIGNALS:
        result.skipped = "few_signals"
        logger.info(
            "材料が少ないので今週の仮説は作らない",
            extra={**extra, "extra": {"signals": len(signals)}},
        )
        return result, []
    materials = signals + collect_stats(conn, config, now)
    previous = previous_questions(conn, week_date)
    nonce = secrets.token_hex(4)
    prompt = build_prompt(config, materials, previous, nonce)
    try:
        draft = complete_with_retry(engine, prompt, WeeklyDraft)
    except LLMError as e:
        result.llm_failed = True
        logger.warning(f"今週の仮説を作れなかった: {type(e).__name__}", extra=extra)
        return result, []
    questions, result.dropped = select_questions(
        draft, materials + [m for m in previous if m.key], config.weekly.max_questions
    )
    questions = numbered(focus_questions(conn, config, now) + questions)
    result.questions = len(questions)
    if store:
        save_questions(conn, week_date, questions, run_id=run_id)
    logger.info(
        "今週の仮説を作った",
        extra={
            **extra,
            "extra": {
                "signals": result.signals,
                "questions": result.questions,
                "dropped": result.dropped,
            },
        },
    )
    return result, questions


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _one_line(value: str) -> str:
    return " ".join(_CONTROL.sub(" ", value).split())


_LATEST_TITLE = (
    "coalesce((SELECT a.title_ja FROM analyses a WHERE a.item_id = {item} "
    "ORDER BY a.analyzed_at DESC, a.id DESC LIMIT 1), "
    "(SELECT title FROM items WHERE id = {item}))"
)


def collect_signals(conn: sqlite3.Connection, now: datetime) -> list[Material]:
    """直近 WINDOW_DAYS 日の行動(新しい側から、種類ごとに MAX_PER_KIND 件まで)。

    記事への反応は、記事ごとにその週の最新の 1 つ(押し直しは最新を採る)。読んだは、その週に
    読んだにして、週の終わり(now)の時点でも読んだのままの記事。最新は週の終わりより前の行から
    選ぶ(集める間に受信デーモンが now の後の行を書いても、週の材料を変えない)。本文の無い材料
    (X の本文の保存期間が過ぎたなど)は渡さない。title は evidence_json に期限なしで残るので、
    見出しの無い X の投稿でも本文を入れない(X の本文は恒久保存しない。設計 01 §6・GH#732)。
    取り下げた記事・投稿・調査は、どの種類でも材料にしない(設計 07 §7)。
    """
    start, end = _iso(now - timedelta(days=WINDOW_DAYS)), _iso(now)
    found: list[tuple[str, str, str, str | None]] = []  # (kind, at, text, title)
    for row in conn.execute(
        f"""
        SELECT s.item_id, s.value, s.created_at, {_LATEST_TITLE.format(item="s.item_id")} AS title,
               src.name AS source_name,
               (SELECT a.category FROM analyses a WHERE a.item_id = s.item_id
                ORDER BY a.analyzed_at DESC, a.id DESC LIMIT 1) AS category
        FROM signals s
        JOIN items i ON i.id = s.item_id
        JOIN sources src ON src.id = i.source_id
        WHERE s.kind = 'reaction' AND s.created_at >= ? AND s.created_at < ?
          AND s.id = (SELECT id FROM signals s2 WHERE s2.kind = 'reaction'
                      AND s2.item_id = s.item_id AND s2.created_at < ?
                      ORDER BY s2.created_at DESC, s2.id DESC LIMIT 1)
          AND NOT {withdrawn_item("s.item_id")}
        """,
        (start, end, end),
    ):
        if row["title"]:
            text = f"{row['title']}(ソース: {row['source_name']} / {row['category'] or '分類なし'})"
            found.append((_REACTION_KINDS[row["value"]], row["created_at"], text, row["title"]))
    for row in conn.execute(
        f"""
        SELECT n.note, n.created_at, {_LATEST_TITLE.format(item="n.item_id")} AS title
        FROM item_notes n WHERE n.created_at >= ? AND n.created_at < ?
          AND NOT {withdrawn_item("n.item_id")}
        """,
        (start, end),
    ):
        note = row["note"][:MAX_NOTE]
        text = f"記事: {row['title']} / 感想: {note}" if row["title"] else f"感想: {note}"
        found.append(("note", row["created_at"], text, row["title"]))
    for row in conn.execute(
        f"""
        SELECT x.kind, x.observed_at, x.text_excerpt,
               CASE WHEN x.item_id IS NOT NULL THEN {_LATEST_TITLE.format(item="x.item_id")} END
                 AS title
        FROM x_signals x WHERE x.observed_at >= ? AND x.observed_at < ?
          AND NOT {withdrawn_signal("x")}
        """,
        (start, end),
    ):
        text = row["text_excerpt"] or row["title"]
        # 空白だけの見出しも、送る文では例に出ない(evidence_line)ので、無いものとして扱う
        title = row["title"] if _one_line(row["title"] or "") else None
        if text:
            found.append((f"x_{row['kind']}", row["observed_at"], text, title))
    for row in conn.execute(
        f"""
        SELECT f.created_at, {_LATEST_TITLE.format(item="f.item_id")} AS title
        FROM signals f
        WHERE f.kind = 'followup_dig' AND f.value = 'yes' AND f.created_at >= ? AND f.created_at < ?
          AND f.id = (SELECT id FROM signals f2 WHERE f2.kind = 'followup_dig'
                      AND f2.item_id = f.item_id AND f2.created_at < ?
                      ORDER BY f2.created_at DESC, f2.id DESC LIMIT 1)
          AND NOT {withdrawn_item("f.item_id")}
        """,
        (start, end, end),
    ):
        if row["title"]:
            found.append(("read", row["created_at"], row["title"], row["title"]))
    for row in conn.execute(
        f"""
        SELECT d.dismissed_at, {_LATEST_TITLE.format(item="d.item_id")} AS title
        FROM dig_dismissals d WHERE d.dismissed_at >= ? AND d.dismissed_at < ?
          AND NOT {withdrawn_item("d.item_id")}
        """,
        (start, end),
    ):
        if row["title"]:
            found.append(("dismissed", row["dismissed_at"], row["title"], row["title"]))
    for row in conn.execute(
        "SELECT v.label, v.summary, v.requested_at FROM news_investigations v "
        "WHERE v.requested_at >= ? AND v.requested_at < ? "
        f"AND NOT {withdrawn_investigation('v')}",
        (start, end),
    ):
        found.append(
            (
                "investigation",
                row["requested_at"],
                f"{row['label']}: {row['summary']}",
                row["label"],
            )
        )
    found.sort(key=lambda s: (s[1], s[0]), reverse=True)  # 新しい側から
    per_kind: Counter[str] = Counter()
    kept = []
    for kind, at, text, title in found:
        if per_kind[kind] >= MAX_PER_KIND:
            continue
        per_kind[kind] += 1
        kept.append((kind, at, text, title))
    return [
        Material(key=f"s{index}", kind=kind, text=text, title=title, at=at)
        for index, (kind, at, text, title) in enumerate(kept, start=1)
    ]


def collect_stats(conn: sqlite3.Connection, config: Config, now: datetime) -> list[Material]:
    """コードで数えた週の集計(k1…)。仮説の数字はここから取らせる(LLM に数えさせない)。"""
    this_start, end = _iso(now - timedelta(days=WINDOW_DAYS)), _iso(now)
    last_start = _iso(now - timedelta(days=2 * WINDOW_DAYS))
    lines: list[str] = []

    def reactions(start: str, stop: str) -> Counter[str]:
        return Counter(
            row["value"]
            for row in conn.execute(
                """
                SELECT s.value FROM signals s
                WHERE s.kind = 'reaction' AND s.created_at >= ? AND s.created_at < ?
                  AND s.id = (SELECT id FROM signals s2 WHERE s2.kind = 'reaction'
                              AND s2.item_id = s.item_id AND s2.created_at < ?
                              ORDER BY s2.created_at DESC, s2.id DESC LIMIT 1)
                """,
                (start, stop, stop),
            )
        )

    def reaction_text(counts: Counter[str]) -> str:
        return "・".join(
            f"{SIGNAL_LABELS[_REACTION_KINDS[value]][0]} {counts[value]}"
            for value in ("useful", "dig", "known", "noise")
        )

    # 配信した記事 = 記事のメッセージを送れた記事(台帳 digest_messages の記事の行。--force の置換で
    # 外れた前の世代も、送れていれば数える)。digest を作っただけで送れなかった記事は数えない
    delivered = conn.execute(
        "SELECT count(DISTINCT item_id) FROM digest_messages "
        "WHERE item_id IS NOT NULL AND sent_at >= ? AND sent_at < ?",
        (this_start, end),
    ).fetchone()[0]
    lines.append(
        f"配信した記事 {delivered} 件への反応(記事ごとの最新): 今週 "
        f"{reaction_text(reactions(this_start, end))}(先週 "
        f"{reaction_text(reactions(last_start, this_start))})"
    )

    def count(sql: str, start: str, stop: str) -> int:
        return conn.execute(sql, (start, stop)).fetchone()[0]

    notes_sql = "SELECT count(*) FROM item_notes WHERE created_at >= ? AND created_at < ?"
    lines.append(
        f"記事への感想: 今週 {count(notes_sql, this_start, end)} 件"
        f"(先週 {count(notes_sql, last_start, this_start)} 件)"
    )

    def x_counts(start: str, stop: str) -> str:
        counts = Counter(
            row["kind"]
            for row in conn.execute(
                "SELECT kind FROM x_signals WHERE observed_at >= ? AND observed_at < ?",
                (start, stop),
            )
        )
        return "・".join(
            f"{SIGNAL_LABELS['x_' + kind][0]} {counts[kind]}"
            for kind in ("bookmark", "like", "self_rt")
        )

    lines.append(f"X: 今週 {x_counts(this_start, end)}(先週 {x_counts(last_start, this_start)})")

    from app.delivery.surveys import pending_dig_items  # 夜の一覧と同じ条件で数える

    marked = count(
        "SELECT count(DISTINCT item_id) FROM ("
        "  SELECT item_id, created_at FROM signals WHERE kind = 'reaction' AND value = 'dig'"
        "  UNION ALL SELECT item_id, observed_at FROM x_signals"
        "  WHERE kind = 'bookmark' AND item_id IS NOT NULL"
        ") WHERE created_at >= ? AND created_at < ?",
        this_start,
        end,
    )
    consumed = count(
        "SELECT count(DISTINCT item_id) FROM ("
        "  SELECT item_id, created_at FROM signals WHERE kind = 'followup_dig' AND value = 'yes'"
        "  UNION ALL SELECT item_id, dismissed_at FROM dig_dismissals"
        ") WHERE created_at >= ? AND created_at < ?",
        this_start,
        end,
    )
    lines.append(
        f"夜の一覧の未読の記事は今 {len(pending_dig_items(conn))} 件。今週 📌 か 🔖 を付けた記事 "
        f"{marked} 件、読んだ・不要にした記事 {consumed} 件"
    )

    hours: Counter[str] = Counter()
    for row in conn.execute(
        "SELECT created_at FROM signals WHERE kind = 'reaction' AND created_at >= ? "
        "AND created_at < ? UNION ALL SELECT created_at FROM item_notes "
        "WHERE created_at >= ? AND created_at < ?",
        (this_start, end, this_start, end),
    ):
        hour = (
            datetime.strptime(row["created_at"], "%Y-%m-%dT%H:%M:%SZ")
            .replace(tzinfo=UTC)
            .astimezone(JST)
            .hour
        )
        hours[
            "朝(5〜10 時)"
            if 5 <= hour < 10
            else "昼(10〜17 時)"
            if 10 <= hour < 17
            else "夜(17〜24 時)"
            if hour >= 17
            else "深夜(0〜5 時)"
        ] += 1
    if hours:
        lines.append(
            "反応と感想を書いた時刻(JST): "
            + "・".join(
                f"{name} {hours[name]}"
                for name in ("朝(5〜10 時)", "昼(10〜17 時)", "夜(17〜24 時)", "深夜(0〜5 時)")
            )
        )

    days = [
        (now - timedelta(days=offset)).astimezone(JST).strftime("%Y-%m-%d")
        for offset in range(1, WINDOW_DAYS + 1)
    ]
    answers = dict(
        conn.execute(
            f"""
            SELECT s.signal_date, s.value FROM signals s
            WHERE s.kind = 'survey_patrol' AND s.signal_date IN ({",".join("?" * len(days))})
              AND s.id = (SELECT id FROM signals s2 WHERE s2.kind = 'survey_patrol'
                          AND s2.signal_date = s.signal_date ORDER BY s2.created_at DESC, s2.id DESC
                          LIMIT 1)
            """,
            days,
        ).fetchall()
    )
    yes = sum(1 for value in answers.values() if value == "yes")
    no = sum(1 for value in answers.values() if value == "no")
    # 夜の質問は 2026-11-22 で送るのをやめた(GH#440 の 3 本目)。答えのある週だけ出す(答えの
    # 無い週に「未回答 7 日」と出すと、巡回をやめたように読める)
    if yes or no:
        lines.append(
            f"夜の質問「今日、自分から情報を探しに巡回した?」の答え(直近 {WINDOW_DAYS} 日): "
            f"はい {yes} 日・いいえ {no} 日・未回答 {WINDOW_DAYS - yes - no} 日"
        )

    if config.focus.enabled:
        topics = conn.execute(
            "SELECT name, status, activated_at, deactivated_at, dismissed_at FROM focus_topics "
            "WHERE (status = 'active' OR activated_at >= ? OR deactivated_at >= ? "
            "OR dismissed_at >= ?) AND name <> ? || id ORDER BY id",
            # 取り下げで外した話題は、答えではない
            (this_start, this_start, this_start, ERASED_TOPIC),
        ).fetchall()
        active = [_one_line(t["name"]) for t in topics if t["status"] == "active"]
        entered = [_one_line(t["name"]) for t in topics if (t["activated_at"] or "") >= this_start]
        left = [
            _one_line(t["name"])
            for t in topics
            if (t["deactivated_at"] or "") >= this_start and t["status"] != "active"
        ]
        removed = [_one_line(t["name"]) for t in topics if (t["dismissed_at"] or "") >= this_start]

        def names(values: list[str]) -> str:
            return "・".join(values) or "なし"

        lines.append(
            f"今の重点: {names(active)}(今週入った: {names(entered)} / 外れた: {names(left)} / "
            f"🎯 外すを押した: {names(removed)})"
        )

    by_source = conn.execute(
        """
        SELECT src.name AS source_name,
               sum(s.value IN ('useful', 'dig')) AS good, sum(s.value = 'noise') AS bad
        FROM signals s
        JOIN items i ON i.id = s.item_id
        JOIN sources src ON src.id = i.source_id
        WHERE s.kind = 'reaction' AND s.created_at >= ? AND s.created_at < ?
          AND s.id = (SELECT id FROM signals s2 WHERE s2.kind = 'reaction'
                      AND s2.item_id = s.item_id AND s2.created_at < ?
                      ORDER BY s2.created_at DESC, s2.id DESC LIMIT 1)
        GROUP BY src.name
        """,
        (this_start, end, end),
    ).fetchall()
    good = sorted((r for r in by_source if r["good"]), key=lambda r: (-r["good"], r["source_name"]))
    bad = sorted((r for r in by_source if r["bad"]), key=lambda r: (-r["bad"], r["source_name"]))
    lines.append(
        "👍・📌 の多いソース: "
        + ("・".join(f"{r['source_name']} {r['good']}" for r in good[:5]) or "なし")
        + " / 👎 の多いソース: "
        + ("・".join(f"{r['source_name']} {r['bad']}" for r in bad[:5]) or "なし")
    )
    return [
        Material(key=f"k{index}", kind="stat", text=line)
        for index, line in enumerate(lines, start=1)
    ]


def previous_questions(conn: sqlite3.Connection, week_date: str) -> list[Material]:
    """前の週まで(PREVIOUS_WEEKS 週)の問いと、最新の答え・補足(新しい週から MAX_PREVIOUS 件)。

    答えか補足のある問いにだけ id を付ける(巡回の仮説の根拠にできる。GH#866)。
    """
    since = (datetime.strptime(week_date, "%Y-%m-%d") - timedelta(weeks=PREVIOUS_WEEKS)).strftime(
        "%Y-%m-%d"
    )
    rows = conn.execute(
        """
        SELECT q.id, q.week_date, q.question,
               (SELECT a.value FROM weekly_answers a WHERE a.question_id = q.id
                ORDER BY a.created_at DESC, a.id DESC LIMIT 1) AS answer
        FROM weekly_questions q
        WHERE q.week_date < ? AND q.week_date >= ? AND q.question <> ?
        ORDER BY q.week_date DESC, q.position
        LIMIT ?
        """,
        (week_date, since, ERASED, MAX_PREVIOUS),
    ).fetchall()
    found: list[Material] = []
    answered = 0
    for row in rows:
        notes = [
            _one_line(note["note"])[:MAX_NOTE]
            for note in conn.execute(
                "SELECT note FROM weekly_question_notes WHERE question_id = ? ORDER BY id",
                (row["id"],),
            )
        ]
        answer = ANSWER_LABELS.get(row["answer"] or "", "未回答")
        line = f"{row['week_date']} [{answer}] {row['question']}"
        if notes:
            line += " / 補足: " + " / ".join(notes)
        has_answer = bool(row["answer"] or notes)
        answered += has_answer
        found.append(Material(f"p{answered}" if has_answer else "", "previous", line))
    return found


def build_prompt(
    config: Config, materials: list[Material], previous: list[Material], nonce: str
) -> str:
    from app.analysis.profile import ProfileError, load_interest_profile

    template = PROMPT_PATH.read_text(encoding="utf-8")
    try:
        # 本人が書いた関心プロファイル(trusted)。囲みの外に置く。無ければ無しで作る
        profile = load_interest_profile(config.profile_path).body.strip() or "(なし)"
    except ProfileError:
        profile = "(なし)"
    signal_lines = "\n".join(
        f"[{m.key}] ({SIGNAL_LABELS[m.kind][1]}・{m.at[:10]}) "
        + sanitize(m.text, MAX_SIGNAL_TEXT, nonce)
        for m in materials
        if m.kind != "stat"
    )
    stat_lines = "\n".join(
        f"[{m.key}] {sanitize(m.text, 400, nonce)}" for m in materials if m.kind == "stat"
    )
    previous_lines = (
        "\n".join((f"[{m.key}] " if m.key else "") + sanitize(m.text, 400, nonce) for m in previous)
        or "(まだ無い)"
    )
    mapping = {
        "profile": profile,
        "stats": stat_lines,
        "signals": signal_lines,
        "previous": previous_lines,
        "max_questions": str(config.weekly.max_questions),
        "schema": json.dumps(WeeklyDraft.model_json_schema(), ensure_ascii=False),
        "nonce": nonce,
    }
    return fill_template(template, mapping)


def select_questions(
    draft: WeeklyDraft, materials: list[Material], max_questions: int
) -> tuple[list[Question], int]:
    """LLM の仮説から送る問いを選ぶ(選んだ問い, 捨てた数)。

    根拠の id は一覧にあるものだけを残し、根拠の無い仮説・長すぎる問い・同じ問いは捨てる。
    前の週までの答えを根拠にできるのは、巡回の仮説だけ(ほかの仮説は今週の行動から立てる)。
    巡回についての仮説は 1 つだけにし、無ければ PATROL_FALLBACK を最後に足す(上限の中で。
    上限に達していれば最後の仮説と入れ替える)。関心プロファイルに足す 1 行は、interest_shift と
    fatigue の仮説のものだけを clean_profile_line に通して残す(通らなければ問いだけを残す)。
    """
    by_key = {m.key: m for m in materials}
    selected: list[tuple[str, str, list[dict], str | None]] = []
    seen: set[str] = set()
    dropped = 0
    has_patrol = False
    for hypothesis in draft.hypotheses:
        question = _one_line(hypothesis.question)
        keys = [
            key
            for key in dict.fromkeys(hypothesis.evidence)
            if key in by_key and (by_key[key].kind != "previous" or hypothesis.kind == "patrol")
        ]
        if (
            not question
            or len(question) > MAX_QUESTION_CHARS
            or not keys
            or question in seen
            or (hypothesis.kind == "patrol" and has_patrol)
            or len(selected) >= max_questions
        ):
            dropped += 1
            continue
        seen.add(question)
        has_patrol = has_patrol or hypothesis.kind == "patrol"
        evidence = [
            {"kind": by_key[key].kind}
            if by_key[key].kind in UNTITLED_EVIDENCE
            else {"kind": by_key[key].kind, "title": by_key[key].title}
            for key in keys
        ]
        profile_line = (
            clean_profile_line(hypothesis.profile_line)
            if hypothesis.kind in PROFILE_KINDS
            else None
        )
        selected.append((hypothesis.kind, question, evidence, profile_line))
    if not has_patrol:
        if len(selected) >= max_questions:
            selected.pop()
            dropped += 1
        selected.append(("patrol", PATROL_FALLBACK, [], None))
    questions = [
        Question(
            position=position,
            kind=kind,
            question=question,
            evidence=evidence,
            profile_line=profile_line,
        )
        for position, (kind, question, evidence, profile_line) in enumerate(selected, start=1)
    ]
    return questions, dropped


def clean_profile_line(value: str | None) -> str | None:
    """LLM が書いた、関心プロファイルに足す 1 行の案を検査する(通らなければ None = 案を出さない)。

    1 行に潰し、先頭の箇条書き・見出しの記号を外す。長すぎる行と、prompt の囲み・コード・コメントの
    記号を含む行は捨てる(足した行は関心プロファイルとして分析の prompt に verbatim で入るため)。
    中身の確かめは人がする(⭕ そう の後に案を送り、承認したときだけ足す)。画面で見て承認する文と
    足す文が同じになるよう、画面に出ない文字を含む行も捨てる。
    """
    if not value:
        return None
    line = _one_line(value).lstrip("-*+•・#> ").strip()
    if not line or len(line) > PROFILE_LINE_CHARS:
        return None
    if any(mark in line for mark in ("<<<", ">>>", "```", "<!--", "-->", "DATA-")):
        return None
    if _UNSEEN.search(line) or any(unicodedata.category(c).startswith("C") for c in line):
        return None
    return line


def is_clean_profile_line(line: str | None) -> bool:
    """保存してある 1 行が、今の検査をそのまま通るか。案を作るときと足すときに、もう一度確かめる。

    検査が厳しくなる前に保存した行も、画面で見た文と足す文が違うまま足さないため。
    """
    return line is not None and clean_profile_line(line) == line


def focus_questions(conn: sqlite3.Connection, config: Config, now: datetime) -> list[Question]:
    """今の重点ごとに「来週も重点のままでいい?」を問う(GH#440 の 2 本目。❌ ちがう = 🎯 外す)。

    重点は digest と同じ active_focus(重みの高い順に 3 個まで)。話題の名前は外部の本文から LLM が
    作った文なので、1 行に潰して切る(送るときに escape する)。position は numbered で振り直す。
    """
    if not config.focus.enabled:
        return []
    from app.focus import active_focus

    questions = []
    for entry in active_focus(conn, config, now=now):
        name = _one_line(entry.name)
        if len(name) > FOCUS_NAME_CHARS:
            name = name[: FOCUS_NAME_CHARS - 1] + "…"
        row = conn.execute(
            "SELECT activated_at FROM focus_topics WHERE id = ?", (entry.topic_id,)
        ).fetchone()
        since = ""
        if row is not None and row["activated_at"]:
            day = (
                datetime.strptime(row["activated_at"], "%Y-%m-%dT%H:%M:%SZ")
                .replace(tzinfo=UTC)
                .astimezone(JST)
            )
            since = f" {day.month}/{day.day} から"
        questions.append(
            Question(
                position=0,
                kind="focus",
                question=f"「{name}」は{since}今の重点。来週も重点のままでいい?",
                focus_topic_id=entry.topic_id,
            )
        )
    return questions


def numbered(questions: list[Question]) -> list[Question]:
    return [replace(q, position=position) for position, q in enumerate(questions, start=1)]


def has_questions(conn: sqlite3.Connection, week_date: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM weekly_questions WHERE week_date = ? LIMIT 1", (week_date,)
        ).fetchone()
        is not None
    )


def save_questions(
    conn: sqlite3.Connection, week_date: str, questions: list[Question], *, run_id: str | None
) -> None:
    """その週の問いを 1 つのトランザクションで残す。同じ週の行が先にあれば何もしない
    (重なった実行)。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not has_questions(conn, week_date):
            conn.executemany(
                "INSERT INTO weekly_questions (week_date, position, kind, question, "
                "evidence_json, run_id, prompt_version, focus_topic_id, profile_line) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        week_date,
                        q.position,
                        q.kind,
                        q.question,
                        json.dumps(q.evidence, ensure_ascii=False),
                        run_id,
                        PROMPT_VERSION,
                        q.focus_topic_id,
                        q.profile_line,
                    )
                    for q in questions
                ],
            )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def evidence_line(evidence_json: str) -> str | None:
    """送るときの根拠の 1 行(`根拠: 📌 3・👍 2(例: 「…」「…」)`)。根拠が無ければ None。

    件数は台帳に写した根拠の種類から数える。集計と前の週までの答えは、件数でなく言葉で出す。
    """
    try:
        evidence = json.loads(evidence_json)
    except ValueError:
        return None
    if not isinstance(evidence, list):
        return None
    kinds = Counter(
        e["kind"] for e in evidence if isinstance(e, dict) and e.get("kind") in SIGNAL_LABELS
    )
    untitled = [e.get("kind") for e in evidence if isinstance(e, dict)]
    parts = [f"{SIGNAL_LABELS[kind][0]} {n}" for kind, n in kinds.most_common()]
    parts += [label for kind, label in UNTITLED_EVIDENCE.items() if kind in untitled]
    if not parts:
        return None
    titles: list[str] = []
    seen_titles: set[str] = set()
    for e in evidence:
        title = e.get("title") if isinstance(e, dict) else None
        # 同じ記事を感想と 🔖 の両方で根拠にしたときは、例を 1 つにする
        if (
            isinstance(title, str)
            and _one_line(title)
            and len(titles) < EXAMPLES
            and _one_line(title) not in seen_titles
        ):
            short = _one_line(title)
            seen_titles.add(short)
            if len(short) > EXAMPLE_CHARS:
                short = short[: EXAMPLE_CHARS - 1] + "…"
            titles.append(short)
    line = "根拠: " + "・".join(parts)
    if titles:
        line += "(例: " + "".join(f"「{t}」" for t in titles) + ")"
    return line


def answer_effect(row: Mapping) -> str | None:
    """答えが次の手になる問いに、送るときに添える 1 行(固定の文言。GH#440 の 2 本目)。"""
    if row["focus_topic_id"] is not None:
        return "❌ ちがう と答えると、この話題を今の重点から外します(🎯 外すと同じ)"
    if is_clean_profile_line(row["profile_line"]) and row["kind"] in PROFILE_KINDS:
        return "⭕ そう と答えると、関心のメモに足す 1 行の案を送ります"
    return None


def latest_answer(conn: sqlite3.Connection, question_id: int) -> str | None:
    row = conn.execute(
        "SELECT value FROM weekly_answers WHERE question_id = ? "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (question_id,),
    ).fetchone()
    return row["value"] if row else None


def record_weekly_answer(
    conn: sqlite3.Connection,
    question_id: int,
    message_id: int,
    value: str,
    now: datetime,
    callback_id: str | None = None,
) -> WeeklyAnswerResult:
    """問いの答えと、それに伴う重点・関心の案を一括で記録する。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        known = conn.execute(
            "SELECT kind, focus_topic_id, profile_line FROM weekly_questions "
            "WHERE id = ? AND message_id = ?",
            (question_id, message_id),
        ).fetchone()
        recorded = False
        focus_outcome = None
        proposal = None
        duplicate = False
        if known is not None:
            duplicate = (
                callback_id is not None
                and conn.execute(
                    "SELECT 1 FROM processed_callbacks WHERE callback_id = ?", (callback_id,)
                ).fetchone()
                is not None
            )
            previous_row = conn.execute(
                "SELECT value, focus_dismiss_seq FROM weekly_answers WHERE question_id = ? "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (question_id,),
            ).fetchone()
            previous = previous_row["value"] if previous_row else None
            if not duplicate and previous != value:
                answer_id = conn.execute(
                    "INSERT INTO weekly_answers (question_id, value) VALUES (?, ?)",
                    (question_id, value),
                ).lastrowid
                recorded = True
            topic_id = known["focus_topic_id"]
            if recorded and topic_id is not None and value == "no":
                focus_outcome = dismiss_topic(conn, topic_id, now)
                if focus_outcome == "dismissed":
                    topic = conn.execute(
                        "SELECT dismissed_at, dismiss_seq FROM focus_topics WHERE id = ?",
                        (topic_id,),
                    ).fetchone()
                    conn.execute(
                        "UPDATE weekly_answers SET focus_dismissed_at = ?, focus_dismiss_seq = ? "
                        "WHERE id = ?",
                        (topic["dismissed_at"], topic["dismiss_seq"], answer_id),
                    )
            elif recorded and topic_id is not None and previous == "no":
                topic = conn.execute(
                    "SELECT status, dismiss_seq FROM focus_topics WHERE id = ?", (topic_id,)
                ).fetchone()
                if topic is not None and topic["status"] == "dismissed":
                    previous_dismiss_seq = previous_row["focus_dismiss_seq"]
                    if (
                        previous_dismiss_seq is not None
                        and previous_dismiss_seq == topic["dismiss_seq"]
                    ):
                        restored = restore_topic(conn, topic_id)
                        focus_outcome = "restored" if restored == "restored" else None
                    else:
                        focus_outcome = "kept"
            section = PROFILE_KINDS.get(known["kind"])
            current_value = value if recorded else previous
            has_line = section is not None and is_clean_profile_line(known["profile_line"])
            if current_value == "yes" and has_line:
                if not duplicate:
                    conn.execute(
                        "INSERT OR IGNORE INTO weekly_profile_proposals "
                        "(question_id, section, line) VALUES (?, ?, ?)",
                        (question_id, section, known["profile_line"]),
                    )
                proposal = conn.execute(
                    "SELECT p.id, p.section, p.line, p.message_id, q.position "
                    "FROM weekly_profile_proposals p "
                    "JOIN weekly_questions q ON q.id = p.question_id WHERE p.question_id = ?",
                    (question_id,),
                ).fetchone()
            if callback_id is not None and not duplicate:
                conn.execute(
                    "INSERT INTO processed_callbacks (callback_id, kind) "
                    "VALUES (?, 'weekly_answer')",
                    (callback_id,),
                )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return WeeklyAnswerResult(known is not None, recorded, focus_outcome, proposal, duplicate)


def render_week(conn: sqlite3.Connection, week_date: str | None = None) -> str:
    """intel weekly の表示: 最新の週(または week_date の週)の問いと答え・補足。"""
    if week_date is None:
        row = conn.execute("SELECT max(week_date) AS week_date FROM weekly_questions").fetchone()
        week_date = row["week_date"] if row else None
    if not week_date:
        return "週の仮説はまだありません"
    lines = [f"週の仮説({week_date})"]
    for q in conn.execute(
        "SELECT * FROM weekly_questions WHERE week_date = ? ORDER BY position", (week_date,)
    ):
        answer = ANSWER_LABELS.get(latest_answer(conn, q["id"]) or "", "未回答")
        sent = "送信済み" if q["message_id"] is not None else "未送信"
        lines.append(f"{q['position']}. [{q['kind']}] {_one_line(q['question'])}({answer}・{sent})")
        evidence = evidence_line(q["evidence_json"])
        if evidence:
            lines.append(f"   {evidence}")
        if q["focus_topic_id"] is not None:
            lines.append("   ❌ ちがう で今の重点から外す")
        if q["profile_line"] and q["kind"] in PROFILE_KINDS:
            proposal = conn.execute(
                "SELECT status, message_id FROM weekly_profile_proposals WHERE question_id = ?",
                (q["id"],),
            ).fetchone()
            if proposal is None:
                state = "案は未送信"
            elif proposal["status"] == "proposed" and proposal["message_id"] is None:
                state = "案を送れていない"
            else:
                state = PROPOSAL_STATUS_LABELS[proposal["status"]]
            lines.append(
                f"   関心のメモ({SECTION_LABELS[PROFILE_KINDS[q['kind']]]})に足す案: "
                f"{_one_line(q['profile_line'])}({state})"
            )
        for note in conn.execute(
            "SELECT note FROM weekly_question_notes WHERE question_id = ? ORDER BY id", (q["id"],)
        ):
            lines.append(f"   補足: {_one_line(note['note'])}")
    return "\n".join(lines)


def render_preview(questions: list[Question]) -> str:
    """intel weekly --preview の表示(台帳に残さずに作った問い)。"""
    if not questions:
        return "仮説を作れませんでした"
    lines = []
    for q in questions:
        lines.append(f"{q.position}. [{q.kind}] {q.question}")
        evidence = evidence_line(json.dumps(q.evidence, ensure_ascii=False))
        if evidence:
            lines.append(f"   {evidence}")
        if q.focus_topic_id is not None:
            lines.append("   ❌ ちがう で今の重点から外す")
        if q.profile_line and q.kind in PROFILE_KINDS:
            lines.append(
                f"   関心のメモ({SECTION_LABELS[PROFILE_KINDS[q.kind]]})に足す案: {q.profile_line}"
            )
    return "\n".join(lines)
