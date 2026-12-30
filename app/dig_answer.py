"""深掘りカードへの質問に答える(GH#126 / ADR 0005 / 設計 06 §6)。

- 答えを作る部分は操作面に依存しない。送信は呼び出し側が send_reply として渡す
  (今は Telegram。操作するアプリが替わっても本モジュールはそのまま使う。ADR 0005)。
  send_reply にはプレーンテキストを渡し、整形・エスケープは送る側の責務
- 実行主体 = 使い捨て `codex exec`・LLM ツールなし(調査段と同じ隔離レール。設計 06 §4)。
  材料(カード・解説ノート・原文/対訳ノート・それまでのやり取り)はプロンプトで渡し、
  送信は呼び出し側(Python)が行う。PROPOSAL §フェーズ2境界の安全条件を構造的に満たす
- write-ahead(migration 011): 答え(または失敗)を台帳に記帳してから送り、送れたら
  answer_message_id を記帳する。途中で止まっても、次の実行は未送信の行の送信から再開し、
  同じ質問の答えを作り直さない
- 書き込みを伴う操作(take の記録 GH#106・調べ直しの依頼 GH#137)は、返事を作る呼び出しの
  出力で決めない(GH#245)。本人の入力(リプライの本文と、返信先が失敗の知らせか)だけを渡す
  別の呼び出し(prompts/dig-intent-v001)で決める。返事の材料(外部由来のノート・元記事)の中の
  文が、本人の質問を take として記録させたり、調べ直しを積ませたりできないようにするため
- 返事の形は依頼の種類ごとに分ける(GH#381)。質問・感想への答え方と、カードのボタンの 📝 要約・
  📖 詳しく の形を、別のファイル(prompts/<版>-<形>.md)に置き、枠のプロンプトの form に入れる。
  どの形にも、共通の書き方の手引き(app.prompting.load_writing_guide)を入れる
- 議論のモード(GH#407): カードの「💬 話す」で開いた議論の中のリプライは、議論の一手として
  答える(意図の判定をせず、take として記録せず、調べ直しも積まない)。返事にはその議論の
  やり取りを長めに渡す。「まとめて」で閉じ、まとめを返す。議論の中の本人の発言は、まとめを送った
  後に原文のまま take として記録する(app.dig_take。ノートには本人の原文だけを書く = ADR 0003)
- 外のアプリから届いた質問と感想(dig_questions.telegram = 0。GH#829・設計 07 §11)にも、同じ流れで
  返事を作る。返事も、作れなかった知らせも Telegram に送らない(一覧から読む)
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import unicodedata
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, NamedTuple

from pydantic import BaseModel, Field, field_validator

from app.analysis.llm import LLMEngine, complete_with_retry
from app.analysis.profile import load_interest_profile
from app.config import Config
from app.db import each_row
from app.dig import DigInstruction, apply_instructions, item_has_material
from app.dig_take import LIVE_QUESTIONS, discussion_turns
from app.item_feedback import record_item_note
from app.jst import JST
from app.note_body import DISCUSSION_FOOTER
from app.prompting import fill_template, load_writing_guide, sanitize_body
from app.vault_dir import DEEPDIVE_FOLDER, VaultDir, folder_dir, open_regular
from app.vault_guard import VaultGuard, VaultStalled
from app.withdrawals import is_withdrawn_item

# 枠のプロンプトと返事の形は同じ版で揃える(GH#381。prompts/dig-answer-v008.md と -question・
# -summary・-more・-discussion・-wrap)。どれかを変えるときは、まとめて次の版を足す。
# v005 は、書き方の手引きの v002 で外した読む場所の規則(Telegram で読む・Markdown の記号を
# 使わない・箇条書きと区切り)を枠の「返事の前提」に移した版(形のファイルは v004 と同じ文)。
# v006 は、質問・感想への返事を同意者ではなく批判的な助言者の姿勢にした版(GH#405。枠と
# 要約・詳しくの形は v005 と同じ文)。v007 は、議論とそのまとめの形を足した版(GH#407。枠と
# 質問・要約・詳しくの形は v006 と同じ文)。v008 は詳しくの形だけを変えた版(GH#672。枠と
# ほかの形は v007 と同じ文)。
PROMPT_VERSION = "dig-answer-v008"
INTENT_PROMPT_VERSION = "dig-intent-v001"  # 本人のリプライの意図の判定(GH#245)
_PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

# 返事の目安は、どの形(GH#381)もプロンプトで長くても 1,500 字。スキーマの上限は余裕を持たせる
# (少し超えただけで検証失敗 → 返事が届かない、を避ける。送る側が媒体の上限で切る)
ANSWER_MAX_CHARS = 3_000
QUESTION_MAX_CHARS = 2_000  # 1 リプライの上限(プロンプトに渡す長さ)
EXPLAINER_MAX_CHARS = 20_000  # 解説ノート(平均 3,500 字。本人の追記で伸びても抑える)
HISTORY_TURNS = 5  # 材料に含めるそれまでのやり取り(直近から)
# 議論(GH#407)の材料に含める、その議論のやり取り(直近から)。まとめも同じ件数まで振り返る。
# 議論の返事は短い(形の目安 200〜600 字)ので、件数を長くしても材料は伸びすぎない
DISCUSSION_HISTORY_TURNS = 20
DISCUSSION_ANSWER_MAX_CHARS = 1_500  # やり取りに入れる、議論の 1 つの返事の長さ

FAILURE_TEXT = "⚠️ 答えを作れませんでした。時間をおいて、もう一度リプライしてください"
# それまでのやり取りで、答えを作れなかった回に返事の代わりに置く文(GH#236)
FAILED_TURN_TEXT = "(回答失敗: このときは答えを作れなかった)"
# 失敗の知らせへのリプライに、答えられなかった元の質問を添えるときの前置き(GH#236)
RETRY_LEAD = (
    "(このリプライは「答えを作れなかった」という知らせへの返信。"
    "答えられなかった私の前のリプライ(古い順):)"
)

# 調べ直しの依頼(GH#137)。観点は本人のリプライの原文(LLM の出力は使わない。材料の外部本文が
# 翌朝の深掘りの指定観点 = プロンプトの信頼される側に入らないように)。上限は調査段が観点に使う長さ
REDIG_ANGLE_MAX_CHARS = 500
REDIG_NOTICE = (
    "\n\n🔁 次の朝の深掘りで、このリプライを観点にして調べ直します"
    "(新しい解説ノートとカードで届きます)"
)
# 調べ直しの依頼を受けられないときの知らせ(GH#197)。調査段の材料(元記事の本文)は保存の期間を
# 過ぎると消え、調べ直しでは取り直さない(X の本文を保持しない方針。GH#2)ので、翌朝の実行を約束しない
REDIG_NO_MATERIAL_NOTICE = (
    "\n\n⚠️ 元記事の本文の保存の期間が過ぎて材料が無いため、この記事は調べ直せません"
)
# 外のアプリで調べ直しを頼まれたときの知らせ(GH#829)。朝の深掘りで作るとカードが Telegram に届き、
# 頼んだ側にだけ届ける決まり(ADR 0008 の決定 6)と合わないので、受けない
REDIG_OUTSIDE_NOTICE = "\n\n⚠️ 調べ直しは、ここからは頼めません。Telegram で頼んでください"

# 議論を終えた返事の末尾に付ける文(続けるときの案内は app/note_body.py の DISCUSSION_FOOTER)
WRAP_FOOTER_TAKE = "\n\n🧾 議論を終えました。あなたの発言は take としてノートに残します"
WRAP_FOOTER_EMPTY = "\n\n🧾 議論を終えました"
# 議論を終える言葉(GH#407)。前後の空白と句読点・感嘆符を除いて、どれかとちょうど一致するときだけ
# まとめにする(「まとめてから考えたい」のような発言を議論の終わりと取り違えない)
WRAP_WORDS = frozenset(
    {
        "まとめて",
        "まとめ",
        "まとめる",
        "まとめてください",
        "まとめて下さい",
        "おわり",
        "終わり",
        "終了",
    }
)
_WRAP_STRIP = " \t\n\u3000。、.,!！?？"

# カードのボタンからの依頼(GH#141)。台帳の question にこの文を入れ、質問と同じ流れで答える
# (返事はカードへのリプライ。それまでのやり取りにもこの文で残る)。返事の形(何をどの順で
# 書くか)は依頼の文に書かず、プロンプトの返事の形(_FORMS)に持たせる(GH#381。2 か所に書いて
# 食い違わないように)
REQUESTS = {
    "summary": "(📝 要約のボタン)元記事を日本語で要約してほしい。",
    "more": "(📖 詳しくのボタン)元記事の中身を、概要カードより詳しく日本語で説明してほしい。",
}
# 返事の形(GH#381)。dig_questions.request(None = 本人のリプライ)から、prompts/<版>-<形>.md へ。
# 質問・感想には今までの答え方を、ボタンには要約・詳しくの専用の形を使う(質問の規則の「未検証と
# 明記」「材料が短ければ一言」などを要約に混ぜない)
_FORMS = {None: "question", "summary": "summary", "more": "more"}
# 議論の中のリプライ(GH#407)の返事の形。discussion_wrap(まとめか)から
_DISCUSSION_FORMS = {False: "discussion", True: "wrap"}

# Unicode の分類では文字・記号だが、空白として描かれる字(ハングルの埋め草 4 字と点字の空白)
_BLANK_LETTERS = "\u115f\u1160\u2800\u3164\uffa0"
_NOW_UTC = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"
# 受付の順序の印(GH#336。migration 025)。質問を受け付けた時点で記帳済みの signals.id の最大。
# take の記録が、受付の後の追い掛けの回答を古い take で上書きしないための照合に使う
_RECEIVED_SIGNAL_MARK = "(SELECT coalesce(max(id), 0) FROM signals)"

# (返信先 = 質問の message_id, プレーンテキスト, 返事なら記事の id・答えを作れなかった知らせなら
# None) -> 送った message_id。記事の id は、送る側が ⭐ 保存版のボタンを付けるのに使う(GH#847)
SendReply = Callable[[int, str, int | None], int]


def has_visible_text(text: str) -> bool:
    """見える文字が 1 字でもあるか。

    異体字セレクタなどの結合文字(M)は、前の文字が無ければ見えないので数えない
    (C = 制御・書式、Z = 空白)。
    """
    return any(unicodedata.category(c)[0] not in "CMZ" and c not in _BLANK_LETTERS for c in text)


class DigAnswer(BaseModel):
    """返事の構造化出力(prompts/dig-answer-v008.md)。

    リプライの種類と調べ直しの依頼かは返させない(DigIntent で別に決める。GH#245)。
    """

    answer: str = Field(min_length=1, max_length=ANSWER_MAX_CHARS)

    @field_validator("answer")
    @classmethod
    def _has_visible_text(cls, value: str) -> str:
        # 空白・改行・ゼロ幅などの見えない文字だけの返事は、検証の失敗として LLM の呼び直しへ回す。
        # Telegram が空の本文として断ると、送信がその行で止まり、後ろの返事も届かない(GH#730)。
        # 見える文字があれば、前後の空白も含めて値を変えない
        if not has_visible_text(value):
            raise ValueError("見える文字が 1 字も無い")
        return value


class DigIntent(BaseModel):
    """本人のリプライの意図(prompts/dig-intent-v001.md。GH#245)。

    kind は take の記録(#106)が使う。redig = 本人が観点を足して調べ直してほしいと求めている
    (GH#137。翌朝の深掘りのキューに積む)。判定に渡すのは本人の入力だけで、外部由来の材料と
    それから作った返事は渡さない。既定値を持たせない(書き漏らしを「依頼でない」と黙って受け付けて
    依頼を失わない。欠ければ検証の失敗として扱う)。
    """

    kind: Literal["question", "take", "both"]
    redig: bool


def _received_at(now: datetime | None) -> str:
    """台帳に残す受付の時刻。上限の判定と同じ now を渡す(判定と記録の間に日付が変わっても、
    その日の分として数える)。"""
    return (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def enqueue_question(
    conn: sqlite3.Connection,
    dig_result_id: int,
    question: str,
    question_message_id: int,
    replied_message_id: int,
    *,
    discussion_id: int | None = None,
    wrap: bool = False,
    now: datetime | None = None,
) -> int:
    """質問を台帳に積む(返事は answer_pending が作る)。トランザクションは呼び出し側が張る。

    replied_message_id = そのリプライの返信先(カード・返事・失敗の知らせ)。失敗の知らせへの
    リプライなら、答えられなかった元の質問に結び付ける(retry_of。GH#236)。
    discussion_id = 議論の中のリプライならその議論(GH#407)。wrap = 議論を閉じるまとめ。まとめを
    積んだら議論を閉じる(その後のリプライは議論の外の質問・感想になる)。
    """
    question_id = conn.execute(
        "INSERT INTO dig_questions "
        "(dig_result_id, question, question_message_id, retry_of, received_signal_id, "
        "discussion_id, discussion_wrap, created_at) "
        "VALUES (?, ?, ?, (SELECT id FROM dig_questions "
        "WHERE dig_result_id = ? AND answer_message_id = ? AND status = 'failed'), "
        f"{_RECEIVED_SIGNAL_MARK}, ?, ?, ?)",
        (
            dig_result_id,
            question,
            question_message_id,
            dig_result_id,
            replied_message_id,
            discussion_id,
            int(wrap),
            _received_at(now),
        ),
    ).lastrowid
    if wrap and discussion_id is not None:
        conn.execute(
            f"UPDATE dig_discussions SET closed_at = {_NOW_UTC} WHERE id = ? AND closed_at IS NULL",
            (discussion_id,),
        )
    return question_id


class QuestionReceipt(NamedTuple):
    """深掘りへの質問か感想を受け付けた結果(receive_question)。

    outcome は accepted(感想として記録し、返事も作る)・noted(記録だけ。返事をしない設定など)・
    capped(記録だけ。1 日の上限に達した)・repeated(同じメッセージの再配達)・withdrawn(取り下げた
    記事。何も残さない)。discussion と wrap は、議論の中の一手か、議論を閉じるまとめか。
    """

    outcome: Literal["accepted", "noted", "capped", "repeated", "withdrawn"]
    discussion: bool = False
    wrap: bool = False


def receive_question(
    conn: sqlite3.Connection,
    config: Config,
    dig_result_id: int,
    item_id: int,
    text: str,
    *,
    now: datetime,
    chat_id: int,
    message_id: int | None,
    replied_message_id: int,
) -> QuestionReceipt:
    """深掘りへの質問か感想を受け付ける(GH#126)。感想として記録し、上限までは質問としても積む。

    カードで議論を開いていれば(GH#407)、議論の一手として積む。本文が議論を終える言葉なら
    まとめとして積み、議論を閉じる。まとめは 1 日の上限で止めない(上限で議論を閉じられなく
    ならないように。上限 0 では返事を作れないので受けない)。
    呼び出し側のトランザクションの中で呼ぶ。感想と質問を一緒に記帳する(間で止まると、
    再配達で感想だけ二重になる)。議論の中かの判定も、作れなかったまとめの議論を開き直す
    `intel answer` と競わせない。
    """
    recorded = record_item_note(conn, item_id, text, chat_id=chat_id, message_id=message_id)
    if recorded != "recorded":
        return QuestionReceipt(recorded)
    discussion = discussion_of_reply(conn, dig_result_id, text, replied_message_id)
    discussion_id, wrap = discussion if discussion is not None else (None, False)
    cap = config.dig.answer_daily_cap
    if cap <= 0 or message_id is None:
        outcome = "noted"
    elif not wrap and questions_on(conn, now.astimezone(JST).date().isoformat()) >= cap:
        outcome = "capped"
    else:
        outcome = "accepted"
        # 返信先も渡す。失敗の知らせへのリプライを、答えられなかった元の質問に結び付ける(GH#236)
        enqueue_question(
            conn,
            dig_result_id,
            text,
            message_id,
            replied_message_id,
            discussion_id=discussion_id,
            wrap=wrap,
            now=now,
        )
    return QuestionReceipt(outcome, discussion=discussion is not None, wrap=wrap)


def receive_outside_comment(
    conn: sqlite3.Connection,
    config: Config,
    dig_result_id: int,
    text: str,
    *,
    now: datetime,
) -> Literal["accepted", "disabled", "withdrawn", "capped"]:
    """外のアプリから届いた、深掘りへの質問か感想を受け付ける(GH#829・設計 07 §11)。

    accepted のほかは何も残さない(相手が後で送り直しても、感想が二重にならない)。
    同じ深掘りに同じ文が前にあれば、最後のものを見る。返事を待っていれば何も足さず、作れなかった
    ものならやり直しとみなして感想を足さない(1 つの感想を、解説ノートに 2 回書かない)。
    Telegram で議論を開いていても、その一手にはせず、議論の中の発言とも比べない(議論の発言は、
    まとめたときに別の take になる)。
    呼び出し側のトランザクションの中で呼ぶ。
    """
    cap = config.dig.answer_daily_cap
    if cap <= 0:
        return "disabled"
    item_id = conn.execute(
        "SELECT item_id FROM dig_results WHERE id = ?", (dig_result_id,)
    ).fetchone()["item_id"]
    if is_withdrawn_item(conn, item_id):
        return "withdrawn"
    same = conn.execute(
        "SELECT status FROM dig_questions WHERE dig_result_id = ? AND question = ? "
        "AND request IS NULL AND discussion_id IS NULL ORDER BY id DESC LIMIT 1",
        (dig_result_id, text),
    ).fetchone()
    status = same["status"] if same is not None else None
    if status == "pending":
        return "accepted"
    if questions_on(conn, now.astimezone(JST).date().isoformat()) >= cap:
        return "capped"
    note_id = None
    if status != "failed":
        record_item_note(conn, item_id, text)
        note_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    # 上限の判定と同じ時刻で残す(まとめて実行している間に日付が変わっても、数え漏らさない)
    conn.execute(
        "INSERT INTO dig_questions "
        "(dig_result_id, question, telegram, item_note_id, created_at, received_signal_id) "
        f"VALUES (?, ?, 0, ?, ?, {_RECEIVED_SIGNAL_MARK})",
        (dig_result_id, text, note_id, _received_at(now)),
    )
    return "accepted"


def receive_request(
    conn: sqlite3.Connection,
    config: Config,
    dig_result_id: int,
    item_id: int,
    request: str,
    *,
    now: datetime,
) -> Literal["accepted", "repeated", "disabled", "withdrawn", "capped"]:
    """深掘りの要約・詳しくの依頼(REQUESTS)を受け付ける(GH#141)。

    disabled は返事をしない設定、repeated は同じカードの同じ依頼を受け付け済み。受け付け済みなら、
    取り下げた記事でも、1 日の上限に達していても repeated を返す。
    呼び出し側のトランザクションの中で呼ぶ(判定と記帳の間に、別の実行が割り込まない)。
    """
    cap = config.dig.answer_daily_cap
    if cap <= 0:
        return "disabled"
    if (
        conn.execute(
            "SELECT 1 FROM dig_questions WHERE dig_result_id = ? AND request = ?",
            (dig_result_id, request),
        ).fetchone()
        is not None
    ):
        return "repeated"
    if is_withdrawn_item(conn, item_id):
        return "withdrawn"
    if questions_on(conn, now.astimezone(JST).date().isoformat()) >= cap:
        return "capped"
    return "accepted" if enqueue_request(conn, dig_result_id, request, now=now) else "repeated"


def start_discussion(conn: sqlite3.Connection, dig_result_id: int) -> bool:
    """カードの「💬 話す」(GH#407)。議論を開いたら True、もう開いていれば False。

    1 枚のカードで同時に開く議論は 1 つ(migration 032 の部分 UNIQUE。再配達・二重押しで 2 つ
    開かない)。トランザクションは呼び出し側が張る。
    """
    cursor = conn.execute(
        "INSERT OR IGNORE INTO dig_discussions (dig_result_id) VALUES (?)", (dig_result_id,)
    )
    return cursor.rowcount == 1


def open_discussion(conn: sqlite3.Connection, dig_result_id: int) -> int | None:
    """そのカードで開いている議論の id(GH#407)。無ければ None。"""
    row = conn.execute(
        "SELECT id FROM dig_discussions WHERE dig_result_id = ? AND closed_at IS NULL",
        (dig_result_id,),
    ).fetchone()
    return row["id"] if row is not None else None


def discussion_of_reply(
    conn: sqlite3.Connection, dig_result_id: int, text: str, replied_message_id: int
) -> tuple[int, bool] | None:
    """カード・返事へのリプライが議論の中のものなら (議論の id, まとめか)。議論の外なら None。

    - まとめを作れなかった知らせへのリプライ(「もう一度」など)は、その議論のまとめのやり直し
      (議論が閉じていても。作れなかったまとめは議論を開き直すが、その間に次の議論を開いていると
      開き直せないため)。ただし、その議論のまとめが既に積まれている(作っている・作れた)なら
      やり直しにしない(「もう一度」を 2 回送った・まとめた後に古い知らせへ返信した。同じ発言を
      2 回 take にしない)。そのときは議論の外の返信として扱う
    - 開いている議論があれば、その議論の一手。本文が議論を終える言葉(WRAP_WORDS)ならまとめ

    poller が受付のトランザクションの中で呼ぶ(作れなかったまとめの議論を開き直す `intel answer`
    と競わない)。
    """
    failed_wrap = conn.execute(
        "SELECT discussion_id FROM dig_questions "
        "WHERE dig_result_id = ? AND answer_message_id = ? AND status = 'failed' "
        "AND discussion_wrap = 1",
        (dig_result_id, replied_message_id),
    ).fetchone()
    if failed_wrap is not None:
        if _has_live_wrap(conn, failed_wrap["discussion_id"]):
            return None
        return failed_wrap["discussion_id"], True
    discussion_id = open_discussion(conn, dig_result_id)
    if discussion_id is None:
        return None
    return discussion_id, text.strip(_WRAP_STRIP) in WRAP_WORDS


def enqueue_request(
    conn: sqlite3.Connection, dig_result_id: int, request: str, *, now: datetime | None = None
) -> bool:
    """カードのボタンからの依頼を台帳に積む(GH#141)。同じカードの同じボタンが既にあれば
    積まずに False を返す(再配達・二重押し。migration 014 の部分 UNIQUE)。"""
    cursor = conn.execute(
        "INSERT OR IGNORE INTO dig_questions "
        "(dig_result_id, question, request, received_signal_id, created_at) "
        f"VALUES (?, ?, ?, {_RECEIVED_SIGNAL_MARK}, ?)",
        (dig_result_id, REQUESTS[request], request, _received_at(now)),
    )
    return cursor.rowcount == 1


def failed_request_notice(
    conn: sqlite3.Connection, dig_result_id: int, request: str
) -> Literal["sent", "unsent"] | None:
    """ボタンからの依頼が失敗したままなら、失敗の知らせを送ったか(GH#730)。

    知らせへのリプライでのやり直し(やり直しの失敗の知らせへのリプライも含む)のどれかが作成中か
    作れていれば None。やり直しもすべて失敗していれば、届いているどの知らせへのリプライでも
    また作り直せるので、失敗したままとして返す。依頼が失敗していない・無いときも None。
    """
    row = conn.execute(
        """
        WITH RECURSIVE tries(id, status, answer_message_id) AS (
          SELECT id, status, answer_message_id FROM dig_questions
          WHERE dig_result_id = ? AND request = ?
          UNION ALL
          SELECT q.id, q.status, q.answer_message_id
          FROM dig_questions q JOIN tries t ON q.retry_of = t.id
        )
        SELECT min(status = 'failed') AS all_failed,
               max(answer_message_id IS NOT NULL) AS notified
        FROM tries
        """,
        (dig_result_id, request),
    ).fetchone()
    if not row["all_failed"]:
        return None
    return "sent" if row["notified"] else "unsent"


def question_received(conn: sqlite3.Connection, question_message_id: int) -> bool:
    """そのリプライを質問として受け付け済みか(再配達で 2 回積まない。migration 012)。"""
    return (
        conn.execute(
            "SELECT 1 FROM dig_questions WHERE question_message_id = ?", (question_message_id,)
        ).fetchone()
        is not None
    )


def questions_on(conn: sqlite3.Connection, day: str) -> int:
    """その JST 暦日に受け付けた質問の数(1 日の上限の判定。created_at は UTC 保存)。"""
    return conn.execute(
        "SELECT count(*) AS n FROM dig_questions WHERE date(created_at, '+9 hours') = ?",
        (day,),
    ).fetchone()["n"]


def has_pending(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            f"SELECT 1 FROM {LIVE_QUESTIONS} WHERE q.status = 'pending' LIMIT 1"
        ).fetchone()
        is not None
    )


def has_unsent(conn: sqlite3.Connection) -> bool:
    """返事(または失敗の知らせ)を作ったが送れていない行があるか。外のアプリの行は送らない。"""
    return (
        conn.execute(
            f"SELECT 1 FROM {LIVE_QUESTIONS} "
            "WHERE q.status <> 'pending' AND q.answer_message_id IS NULL AND q.telegram = 1 LIMIT 1"
        ).fetchone()
        is not None
    )


def answer_pending(
    conn: sqlite3.Connection,
    config: Config,
    engine_factory: Callable[[str], LLMEngine],
    send_reply: SendReply,
    logger: logging.Logger,
    vault: VaultGuard | None = None,
) -> int:
    """未処理の質問に古い順で答えて送り、送った通数(失敗の知らせを含む)を返す。

    1 件ずつ「答えを作る → 送る」を繰り返す(先の質問の返事を待たせない)。vault のノートは
    時間の上限つきで読み、vault が応答しないときはノートなしで答える(GH#145)。
    """
    vault = vault or VaultGuard()
    sender = _Sender(conn, send_reply, logger)
    sender.flush()  # 前回の実行で送れなかった返事から
    while (row := _next_pending(conn)) is not None:
        _answer_one(conn, config, engine_factory, row, logger, vault)
        sender.flush()
    return sender.sent


def _next_pending(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        f"""
        SELECT q.id, q.dig_result_id, q.question, q.request, q.retry_of,
               q.discussion_id, q.discussion_wrap, q.telegram,
               r.item_id, r.note_name, r.source_note_name, r.card_text
        FROM {LIVE_QUESTIONS}
        WHERE q.status = 'pending'
        ORDER BY q.id LIMIT 1
        """
    ).fetchone()


def _answer_one(
    conn: sqlite3.Connection,
    config: Config,
    engine_factory: Callable[[str], LLMEngine],
    row: sqlite3.Row,
    logger: logging.Logger,
    vault: VaultGuard,
) -> None:
    """1 件を pending から answered / failed へ必ず進める(残すと answer_pending が回り続ける)。"""
    log_extra = {"stage": "answer", "extra": {"question_id": row["id"]}}
    discussion = row["discussion_id"] is not None
    try:
        engine = engine_factory(config.dig.answer_reasoning_effort)
        # 議論の一手は take でも調べ直しの依頼でもないので、意図を判定しない(GH#407)
        intent = (
            DigIntent(kind="question", redig=False) if discussion else _intent(engine, config, row)
        )
        prompt = build_answer_prompt(conn, config, row, vault)
        result = complete_with_retry(engine, prompt, DigAnswer, timeout_s=config.dig.timeout_s)
    except Exception as e:
        # 想定外の例外も 1 件に閉じ、失敗として本人に知らせる(返事を待たせたままにしない)
        conn.execute("BEGIN IMMEDIATE")  # 接続は autocommit
        try:
            conn.execute(
                f"UPDATE dig_questions SET status = 'failed', error = ?, "
                f"answered_at = {_NOW_UTC} WHERE id = ?",
                (f"{type(e).__name__}: {e}"[:500], row["id"]),
            )
            if row["discussion_wrap"]:
                _reopen_discussion(conn, row)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        logger.error(f"返事を作れなかった: {type(e).__name__}: {e}", extra=log_extra)
        return
    if discussion:
        _record_discussion_answer(conn, row, result.answer)
        logger.info(
            "議論のまとめを作った" if row["discussion_wrap"] else "議論の返事を作った",
            extra=log_extra,
        )
        return
    kind = intent.kind
    answer = result.answer
    # 調べ直しは深掘りの段が動いているときだけ受ける(daily_cap = 0 では翌朝に掘られない)
    redig = intent.redig and config.dig.daily_cap > 0
    if intent.redig and not row["telegram"]:  # 深掘りの段が止まっていても伝える
        redig = False
        answer += REDIG_OUTSIDE_NOTICE
        logger.info("外のアプリからの調べ直しは積まない(返事に添える)", extra=log_extra)
    if redig and not item_has_material(conn, config, row["item_id"]):
        # 材料(元記事の本文)が無ければ翌朝に掘れないので、積まずに理由を伝える(GH#197)
        redig = False
        answer += REDIG_NO_MATERIAL_NOTICE
        logger.info(
            "本文の保存の期間が過ぎて材料が無いため、調べ直しを積まない(理由を返事に添える)",
            extra=log_extra,
        )
    if redig and not _record_answer_with_redig(conn, row, kind, answer, logger, log_extra):
        redig = False
    if not redig:
        _record_answer(conn, row["id"], kind, answer, redig=False)
    logger.info(f"返事を作った(kind={kind}・調べ直し={redig})", extra=log_extra)


def _has_live_wrap(conn: sqlite3.Connection, discussion_id: int) -> bool:
    """その議論のまとめが積まれているか(作っている・作れた。作れなかったものは除く)。"""
    return (
        conn.execute(
            "SELECT 1 FROM dig_questions WHERE discussion_id = ? AND discussion_wrap = 1 "
            "AND status IN ('pending', 'answered')",
            (discussion_id,),
        ).fetchone()
        is not None
    )


def _record_discussion_answer(conn: sqlite3.Connection, row: sqlite3.Row, answer: str) -> None:
    """議論の返事を記録する(GH#407)。末尾に決まった案内を付ける。

    まとめは、議論の中に本人の発言があれば kind = take にする(返事を送った後に app.dig_take が
    その発言の原文を take として記録する)。発言が無ければ記録するものが無いので question のまま。
    同じ議論の別のまとめが先に take になっていれば、take にしない(議論ごとに 1 回だけ記録する。
    受付で重複は防いでいるが、記録の側でも 2 回書かない)。
    """
    if not row["discussion_wrap"]:
        _record_answer(conn, row["id"], "question", answer + DISCUSSION_FOOTER, redig=False)
        return
    already = conn.execute(
        "SELECT 1 FROM dig_questions WHERE discussion_id = ? AND discussion_wrap = 1 "
        "AND kind = 'take' AND id <> ?",
        (row["discussion_id"], row["id"]),
    ).fetchone()
    has_turns = already is None and discussion_turns(conn, row["discussion_id"]) != []
    _record_answer(
        conn,
        row["id"],
        "take" if has_turns else "question",
        answer + (WRAP_FOOTER_TAKE if has_turns else WRAP_FOOTER_EMPTY),
        redig=False,
    )


def _reopen_discussion(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    """まとめを作れなかった議論を開き直す(GH#407。「まとめて」をもう一度受けられるように)。

    その間に同じカードで次の議論を開いていれば開き直さない(同時に開く議論は 1 つ)。その場合も、
    作れなかった知らせへのリプライはこの議論のまとめのやり直しになる(discussion_of_reply)。
    """
    conn.execute(
        "UPDATE dig_discussions SET closed_at = NULL WHERE id = ? AND NOT EXISTS ("
        "SELECT 1 FROM dig_discussions WHERE dig_result_id = ? AND closed_at IS NULL)",
        (row["discussion_id"], row["dig_result_id"]),
    )


def _intent(engine: LLMEngine, config: Config, row: sqlite3.Row) -> DigIntent:
    """take の記録・調べ直しの依頼を決める本人の意図(GH#245)。

    返事を作る呼び出し(外部由来の材料を読む)とは別に、本人の入力だけで判定する。同じエンジン・
    同じ effort で呼び、1 日の上限(answer_daily_cap は質問の数)と予備の台帳(段 answer)も
    返事と共有する。判定に失敗したら返事も作らず失敗として知らせる(依頼を黙って落とさない)。
    ボタンからの依頼は本人の take でも調べ直しの依頼でもないので、呼ばずに question にする
    (GH#141。GH#106 が記録しない)。
    """
    if row["request"] is not None:
        return DigIntent(kind="question", redig=False)
    return complete_with_retry(
        engine, build_intent_prompt(row), DigIntent, timeout_s=config.dig.timeout_s
    )


def _record_answer(
    conn: sqlite3.Connection, question_id: int, kind: str, answer: str, *, redig: bool
) -> None:
    conn.execute(
        f"UPDATE dig_questions SET status = 'answered', kind = ?, answer = ?, redig = ?, "
        f"answered_at = {_NOW_UTC} WHERE id = ?",
        (kind, answer, int(redig), question_id),
    )


def _record_answer_with_redig(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    kind: str,
    answer: str,
    logger: logging.Logger,
    log_extra: dict,
) -> bool:
    """返事(調べ直しの知らせ付き)と深掘りのキューへの依頼を 1 つのトランザクションで記録する。

    キューに積めたときだけ知らせを付ける(積めなかったのに「調べ直します」と送らない)。
    キューへの積み方は未消化一覧へのリプライ指定と同じ(dig.apply_instructions: queued へ戻し、
    requested_at を更新して優先し、観点を上書きする。source は変えない)。
    質問を受け付けた後に本人がそのアイテムをパス・指定し直していたら(返事を作る数分の間の
    未消化一覧への操作)、古い依頼で上書きせず、積まずに False を返す(GH#235)。その間に
    取り下げた記事も積まない(設計 07 §7)。
    """
    angle = row["question"].strip()[:REDIG_ANGLE_MAX_CHARS] or None
    try:
        conn.execute("BEGIN IMMEDIATE")  # 接続は autocommit
        if _operated_after(conn, row["item_id"], row["id"]):
            conn.execute("ROLLBACK")
            logger.info(
                "受け付けた後にパス・指定し直しがあったため、調べ直しを積まない(返事だけ送る)",
                extra=log_extra,
            )
            return False
        refused = apply_instructions(
            conn,
            [DigInstruction(row["item_id"], "request", angle=angle)],
            from_backlog=False,
        )
        if refused:
            conn.execute("ROLLBACK")
            logger.info("取り下げた記事のため、調べ直しを積まない", extra=log_extra)
            return False
        _record_answer(conn, row["id"], kind, answer + REDIG_NOTICE, redig=True)
        conn.execute("COMMIT")
    except sqlite3.Error as e:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        logger.error(
            f"調べ直しをキューに積めなかった(返事だけ送る): {type(e).__name__}: {e}",
            extra=log_extra,
        )
        return False
    return True


def _operated_after(conn: sqlite3.Connection, item_id: int, question_id: int) -> bool:
    """質問を受け付けた後に、本人が未消化一覧でそのアイテムをパス・指定し直したか(GH#235)。

    未消化一覧への操作は、反映した時点で受け付け済みだった質問の id の最大を印に残す
    (dig_queue.backlog_op_question_id。migration 022)。質問の id がそれ以下なら、質問は
    その操作より前に受け付けている。時刻は秒の単位で同じ秒の先後が分からないので使わない。
    先の調べ直しの依頼と朝の深掘りの done は印を変えない(本人の未消化一覧への操作ではない。
    続けて送った調べ直しや、掘った後の調べ直しは今どおり積む)。
    """
    queue = conn.execute(
        "SELECT backlog_op_question_id AS mark FROM dig_queue WHERE item_id = ?", (item_id,)
    ).fetchone()
    return queue is not None and queue["mark"] is not None and queue["mark"] >= question_id


class _Sender:
    """未送信の返事を送る。送信に 1 度失敗したら、この実行では以後送らない。

    送信先の障害中に同じ行へ再送を繰り返さないため。未送信の行は台帳に残り、
    次の実行の最初の flush で送る。
    """

    def __init__(
        self, conn: sqlite3.Connection, send_reply: SendReply, logger: logging.Logger
    ) -> None:
        self._conn = conn
        self._send_reply = send_reply
        self._logger = logger
        self._broken = False
        self.sent = 0

    def flush(self) -> None:
        if self._broken:
            return
        # 返信先: 質問は本人のリプライ、ボタンからの依頼はカード(GH#141)
        for row in each_row(
            self._conn,
            f"""
            SELECT q.id, q.status, q.answer, r.item_id,
                   coalesce(q.question_message_id, r.message_id) AS reply_to
            FROM {LIVE_QUESTIONS}
            WHERE q.status <> 'pending' AND q.answer_message_id IS NULL AND q.telegram = 1
              AND q.id > :after
            ORDER BY q.id LIMIT 1
            """,
        ):
            answered = row["status"] == "answered"
            text = row["answer"] if answered else FAILURE_TEXT
            try:
                message_id = self._send_reply(
                    row["reply_to"], text, row["item_id"] if answered else None
                )
            except Exception as e:
                self._broken = True
                self._logger.error(
                    f"返事の送信に失敗(次の実行で再送): {type(e).__name__}: {e}",
                    extra={"stage": "answer", "extra": {"question_id": row["id"]}},
                )
                return
            self._conn.execute(
                f"UPDATE dig_questions SET answer_message_id = ?, sent_at = {_NOW_UTC} "
                "WHERE id = ?",
                (message_id, row["id"]),
            )
            self._conn.commit()
            self.sent += 1


def build_answer_prompt(
    conn: sqlite3.Connection, config: Config, row: sqlite3.Row, vault: VaultGuard | None = None
) -> str:
    vault = vault or VaultGuard()
    nonce = secrets.token_hex(4)
    template = (_PROMPTS_DIR / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
    profile = load_interest_profile(config.profile_path).body
    question = sanitize_body(row["question"], nonce)[:QUESTION_MAX_CHARS]
    retried = _retried_questions(conn, row["retry_of"])
    if retried:
        question = "\n\n".join(
            [question, RETRY_LEAD]
            + [sanitize_body(q["question"], nonce)[:QUESTION_MAX_CHARS] for q in retried]
        )
    # ボタンからの依頼のやり直しは、材料と返事の形もボタンと同じにする(元記事の本文。
    # GH#141・GH#236・GH#381)
    request = retried[0]["request"] if retried else row["request"]
    # 議論の中のリプライ(GH#407)は議論・まとめの形で答え、その議論のやり取りを渡す
    discussion_id = row["discussion_id"]
    form_name = (
        _DISCUSSION_FORMS[bool(row["discussion_wrap"])]
        if discussion_id is not None
        else _FORMS[request]
    )
    form = (_PROMPTS_DIR / f"{PROMPT_VERSION}-{form_name}.md").read_text(encoding="utf-8")
    return fill_template(
        template,
        {
            "writing_guide": load_writing_guide(),
            "form": form.strip(),
            "interest_profile": profile,
            "materials": (
                _request_materials(conn, config, row, nonce, vault)
                if request is not None
                else _materials(config, row, nonce, vault)
            ),
            "history": (
                _discussion_history(conn, discussion_id, row["id"], nonce)
                if discussion_id is not None
                else _history(conn, row["dig_result_id"], row["id"], nonce)
            ),
            "question": question,
            "schema": json.dumps(DigAnswer.model_json_schema(), ensure_ascii=False),
            "nonce": nonce,
        },
    )


_REPLIED_TO = {
    False: "深掘りの概要カード、またはそのカードへのあなたの返事",
    True: "「答えを作れなかった」という知らせ(私の前のリプライに答えられなかったときに送られる)",
}


def build_intent_prompt(row: sqlite3.Row) -> str:
    """本人のリプライの意図を分けるプロンプト(GH#245)。

    渡すのは本人の入力だけ: リプライの本文と、返信先が失敗の知らせか(本人の操作から分かること)。
    外部由来の材料(カード・ノート・元記事)と、それから作った返事(それまでのやり取り)は渡さない。
    失敗の知らせへのリプライでも元の質問は渡さない(take として書く原文・調べ直しの観点は今回の
    リプライの本文なので、判定も今回の本文だけで行う。元の質問は返事の材料にだけ渡す)。
    """
    nonce = secrets.token_hex(4)
    template = (_PROMPTS_DIR / f"{INTENT_PROMPT_VERSION}.md").read_text(encoding="utf-8")
    return fill_template(
        template,
        {
            "replied_to": _REPLIED_TO[row["retry_of"] is not None],
            "reply": sanitize_body(row["question"], nonce)[:QUESTION_MAX_CHARS],
            "schema": json.dumps(DigIntent.model_json_schema(), ensure_ascii=False),
            "nonce": nonce,
        },
    )


def _retried_questions(conn: sqlite3.Connection, retry_of: int | None) -> list[sqlite3.Row]:
    """失敗の知らせへのリプライが、やり直しを求めている元の質問(古い順。GH#236)。

    やり直しも失敗し、その知らせにまたリプライしたときは、最初の質問まで辿る(retry_of は常に
    前の行を指すので巡回しない)。最初の質問(ボタンからの依頼でありうる)は必ず残し、途中の
    やり直しは直近の分だけにする(合わせて HISTORY_TURNS 件まで。プロンプトを伸ばしすぎない)。
    """
    chain: list[sqlite3.Row] = []
    while retry_of is not None:
        row = conn.execute(
            "SELECT question, request, retry_of FROM dig_questions WHERE id = ?", (retry_of,)
        ).fetchone()
        chain.append(row)
        retry_of = row["retry_of"]
    chain.reverse()
    if len(chain) > HISTORY_TURNS:
        chain = [chain[0], *chain[len(chain) - HISTORY_TURNS + 1 :]]
    return chain


def _materials(config: Config, row: sqlite3.Row, nonce: str, vault: VaultGuard) -> str:
    """カード(台帳)+ 解説ノート + 原文/対訳ノート(vault)。

    ノート本文は vault から読む(台帳に残る本文(ADR 0008)には、本人が足したメモと感想が無い)。
    本人がノートを動かした・消した場合や vault が応答しない場合も、手元の材料で答えられるよう
    欠落は注記で済ませる。
    """
    deepdive_dir = _deepdive_dir(config)
    parts = ["## 概要カード", sanitize_body(row["card_text"], nonce)]

    explainer = _read_note_guarded(vault, deepdive_dir, row["note_name"])
    parts.append("## 解説ノート")
    if explainer is None:
        parts.append(_missing_note("解説ノート", vault))
    else:
        parts.append(_truncate(sanitize_body(explainer, nonce), EXPLAINER_MAX_CHARS))

    if row["source_note_name"] is not None:
        source = _read_note_guarded(vault, deepdive_dir, row["source_note_name"])
        parts.append("## 原文/対訳ノート")
        if source is None:
            parts.append(_missing_note("原文/対訳ノート", vault))
        else:
            parts.append(
                _truncate(sanitize_body(source, nonce), config.dig.answer_source_max_chars)
            )
    return "\n\n".join(parts)


def _request_materials(
    conn: sqlite3.Connection, config: Config, row: sqlite3.Row, nonce: str, vault: VaultGuard
) -> str:
    """カードのボタンからの依頼の材料(GH#141): カード + 元記事の本文。

    スマホの Telegram で完結させるため、元記事の本文は DB(抽出済みの documents)を第一にし、
    vault のノートには頼らない。保持期限を過ぎて DB に無いときだけ、原文/対訳ノート(vault)を使う。
    """
    parts = ["## 概要カード", sanitize_body(row["card_text"], nonce), "## 元記事の本文"]
    doc = conn.execute(
        "SELECT extracted_text FROM documents WHERE item_id = ? AND extracted_text IS NOT NULL",
        (row["item_id"],),
    ).fetchone()
    body = doc["extracted_text"] if doc is not None else None
    if body is None and row["source_note_name"] is not None:
        body = _read_note_guarded(vault, _deepdive_dir(config), row["source_note_name"])
    if body is None:
        parts.append("(元記事の本文が手元に無い。概要カードの範囲で答える)")
    else:
        parts.append(_truncate(sanitize_body(body, nonce), config.dig.answer_source_max_chars))
    return "\n\n".join(parts)


def _history(conn: sqlite3.Connection, dig_result_id: int, before_id: int, nonce: str) -> str:
    """同じカードへのそれまでのやり取り(直近 HISTORY_TURNS 件を古い順)。

    答えを作れなかった質問も、返事の代わりに決まった文を付けて含める(GH#236。失敗の知らせへの
    「もう一度」で、何をやり直すかが分かるように)。
    """
    rows = conn.execute(
        """
        SELECT question, status, answer FROM dig_questions
        WHERE dig_result_id = ? AND id < ? AND status IN ('answered', 'failed')
        ORDER BY id DESC LIMIT ?
        """,
        (dig_result_id, before_id, HISTORY_TURNS),
    ).fetchall()
    if not rows:
        return "(なし)"
    turns = []
    for r in reversed(rows):
        question = sanitize_body(r["question"], nonce)[:QUESTION_MAX_CHARS]
        if r["status"] == "answered":
            answer = sanitize_body(r["answer"], nonce)[:ANSWER_MAX_CHARS]
        else:
            answer = FAILED_TURN_TEXT
        turns.append(f"私: {question}\nあなた: {answer}")
    return "\n\n".join(turns)


def _discussion_history(
    conn: sqlite3.Connection, discussion_id: int, before_id: int, nonce: str
) -> str:
    """その議論のそれまでのやり取り(直近 DISCUSSION_HISTORY_TURNS 件を古い順。GH#407)。

    議論の外のやり取り(議論を始める前の質問・感想)は入れない。返事の末尾の決まった案内は除く。
    """
    rows = conn.execute(
        """
        SELECT question, status, answer FROM dig_questions
        WHERE discussion_id = ? AND id < ? AND status IN ('answered', 'failed')
        ORDER BY id DESC LIMIT ?
        """,
        (discussion_id, before_id, DISCUSSION_HISTORY_TURNS),
    ).fetchall()
    if not rows:
        return "(なし。議論の最初のリプライ)"
    turns = []
    for r in reversed(rows):
        question = sanitize_body(r["question"], nonce)[:QUESTION_MAX_CHARS]
        if r["status"] == "answered":
            answer = r["answer"].removesuffix(DISCUSSION_FOOTER)
            answer = sanitize_body(answer, nonce)[:DISCUSSION_ANSWER_MAX_CHARS]
        else:
            answer = FAILED_TURN_TEXT
        turns.append(f"私: {question}\nあなた: {answer}")
    return "\n\n".join(turns)


def _deepdive_dir(config: Config) -> VaultDir | None:
    if config.obsidian.vault_path is None:
        return None
    return folder_dir(config, DEEPDIVE_FOLDER)


def _read_note_guarded(
    vault: VaultGuard, deepdive_dir: VaultDir | None, note_name: str
) -> str | None:
    """_read_note を時間の上限つきで(vault が応答しないときは None。理由は vault.stalled)。"""
    if deepdive_dir is None:
        return None
    try:
        return vault.call(lambda: _read_note(deepdive_dir, note_name))
    except VaultStalled:
        return None


def _missing_note(label: str, vault: VaultGuard) -> str:
    if vault.stalled:
        return f"({label}を読めない: vault が応答しない)"
    return f"({label}が見つからない)"


def _read_note(deepdive_dir: VaultDir | None, note_name: str) -> str | None:
    # note_name は調査段が付けた名前(台帳由来)。念のため DeepDive の外を指すもの(`/` を含む
    # 名前や symlink)は読まない。vault の実体から DeepDive まで 1 段ずつ symlink を辿らずに開き、
    # その中の通常のファイルだけを読む(途中のフォルダが外への symlink でも、外の同名のノートを
    # 読まない。GH#204)
    if deepdive_dir is None:
        return None
    try:
        with deepdive_dir.opened() as dir_fd:
            fd = open_regular(dir_fd, f"{note_name}.md")
        with open(fd, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "\n(…以降は長さ上限で切り詰め)"
