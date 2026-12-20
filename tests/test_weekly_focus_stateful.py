"""週の問いの答えと、今の重点の「🎯 外す」「↩️ 戻す」を、操作の列で確かめる(GH#703)。

engineering-catalog の test の書き方の指針の「操作の列を道具に作らせる test」を使う。
道具は Hypothesis の RuleBasedStateMachine。操作は、週の問いへの答え(押し直し・訂正を
含む)、見出しの外す・戻す、直前のボタンの再配達、時計を進めること(0 秒を含む)。
期待する状態だけを持つ model を対象と一緒に動かし、操作のたびに DB の状態を model と
比べる。

性質は設計の文から書いた。

- 設計 03 §4.2「答えを使う」と 04 §3 の `w:`: 今の重点の問いに ❌ ちがう と答えると、
  話題を外す(外し済みなら外したまま)。❌ ちがう から答えを直したときは、話題が外れた
  ままで、答えの世代と今の世代が等しい場合だけ候補に戻す。時刻が同じ秒でも、手で戻して
  外し直した話題は戻さない。答える前に手で外した話題も外したまま。今の最新の答えと同じ
  答えは書かない。関心のメモに足す 1 行のある問いは、最新の答えが ⭕ そう なら案を作る
  (問いごとに 1 行。設計 01 §7)。
- 04 §3 の `t:`・`u:`: 外すと dismissed にし、外れた時刻を残す。戻すと候補に戻す。同じ
  callback の再配達では状態を変えない。
- 01 §7: `weekly_answers` は追記だけで、最新(created_at・id の新しい行)を採る。答えが
  話題を外したときだけ、その時刻と世代(`focus_dismiss_seq`)を写す。
  `focus_topics.dismiss_seq` は外す操作ごとに 1 増え、戻しても減らさない。

本番で起こらない操作は入れない。

- 再配達は、直前に処理したボタンの update を、もう一度処理する。poller は update を 1 つ
  処理するたびに offset を保存するので、止まって再開したときに、記帳済みでもう一度処理され
  うるのは、offset を保存する前の最大 1 件だけ(設計 04 §3)。まだ処理していない update が
  届くのは、ふつうの操作として扱う。
- 朝の focus 段(refresh_status)は入れない。この test は、朝の focus 段を挟まないボタン操作の
  列を対象にする。戻した話題が candidate のままなのは、次の朝の focus 段までのこと。
- migration 054 より前の答え(世代が NULL)は、今の操作では作られないので入れない(例の
  test が見る)。
- 同時に動く 2 つの process(朝バッチと受信デーモン)は入れない。この書き方は、1 つの操作を
  終えてから次に進む。

列の作り方。話題は 1 つにし、2 つの週の問いで同じ話題を問う(重点のままの話題は週を
またいで問われる)。外すと戻すは 1 つの rule にまとめ、時計を進める幅の 0 を 2 つ置く。
道具は列ごとに一部の rule を止めて作るので、話題を 2 つにしたり、外すと戻すを別の rule
にしたりすると、「答えで外す・手で戻す・同じ秒に手で外す・訂正する」の列(GH#584 の誤りが
出る列)が、ほとんど作られなかった。作られた数は event で見る
(--hypothesis-show-statistics)。"""

from __future__ import annotations

import atexit
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hypothesis import event, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from app.db import apply_migrations, connect
from app.focus import dismiss_topic, restore_topic
from app.weekly import latest_answer, record_weekly_answer

START = datetime(2026, 10, 25, 12, 30, tzinfo=UTC)
TOPIC_A = 1


@dataclass(frozen=True)
class QuestionSpec:
    question_id: int
    message_id: int
    topic_id: int | None
    profile_line: str | None


# 話題 A を 2 つの週で問う(重点のままの話題は週をまたいで問われる)。関心のメモに足す 1 行の
# ある問いも置く
QUESTIONS = (
    QuestionSpec(1, 901, TOPIC_A, None),
    QuestionSpec(2, 902, TOPIC_A, None),
    QuestionSpec(3, 903, None, "道具の実運用の事例"),
)
VALUES = ("yes", "no", "unsure")


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _build_template() -> tuple[tempfile.TemporaryDirectory[str], sqlite3.Connection]:
    """migration を当て、話題と送った問いを入れた雛形の DB(列ごとに写して使う)。"""
    directory = tempfile.TemporaryDirectory()
    path = Path(directory.name) / "intel.db"
    conn = connect(path)
    apply_migrations(conn, path)
    for topic_id, name in ((TOPIC_A, "話題A"),):
        conn.execute(
            "INSERT INTO focus_topics (id, name, terms, status, activated_at) "
            "VALUES (?, ?, '[]', 'active', ?)",
            (topic_id, name, _iso(START - timedelta(days=3))),
        )
    weeks = {1: "2026-10-18", 2: "2026-10-25", 3: "2026-10-25"}
    positions = {1: 1, 2: 1, 3: 2}
    for q in QUESTIONS:
        conn.execute(
            "INSERT INTO weekly_questions (id, week_date, position, kind, question, "
            "prompt_version, focus_topic_id, profile_line, message_id, sent_at) "
            "VALUES (?, ?, ?, ?, '問い', 'weekly-v002', ?, ?, ?, ?)",
            (
                q.question_id,
                weeks[q.question_id],
                positions[q.question_id],
                "focus" if q.topic_id is not None else "interest_shift",
                q.topic_id,
                q.profile_line,
                q.message_id,
                _iso(START),
            ),
        )
    return directory, conn


_template: tuple[tempfile.TemporaryDirectory[str], sqlite3.Connection] | None = None


def _close_template() -> None:
    if _template is not None:
        directory, conn = _template
        conn.close()
        directory.cleanup()


def _fresh_conn() -> sqlite3.Connection:
    """雛形を写したメモリ上の DB。雛形は最初に使うときに作り、process の終わりに消す。"""
    global _template
    if _template is None:
        _template = _build_template()
        atexit.register(_close_template)
    conn = sqlite3.connect(":memory:", autocommit=True)
    conn.row_factory = sqlite3.Row
    _template[1].backup(conn)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@dataclass
class TopicModel:
    status: str = "active"  # 戻した話題は、次の朝の focus 段まで candidate
    seq: int = 0
    dismissed_at: datetime | None = None
    dismissed_by: str | None = None  # 最後に外した操作(answer か button)。event で数えるだけ

    @property
    def dismissed(self) -> bool:
        return self.status == "dismissed"


@dataclass(frozen=True)
class AnswerRow:
    value: str
    seq: int | None  # その答えが話題を外したときの世代
    dismissed_at: datetime | None  # 同じく、外した時刻


@dataclass
class AnswerModel:
    rows: list[AnswerRow] = field(default_factory=list)  # 書いた順(追記だけ)

    @property
    def latest(self) -> AnswerRow | None:
        return self.rows[-1] if self.rows else None


class WeeklyFocusMachine(RuleBasedStateMachine):
    """週の答えと、見出しの外す・戻すを並べた列で、DB の状態を model と比べる。"""

    def __init__(self) -> None:
        super().__init__()
        self.conn = _fresh_conn()
        self.now = START
        self.topics = {TOPIC_A: TopicModel()}
        self.answers = {q.question_id: AnswerModel() for q in QUESTIONS}
        self.proposals = {q.question_id: False for q in QUESTIONS}
        self.callbacks = 0
        self.last: tuple | None = None  # 直前に処理したボタン(再配達で届き直す)

    def teardown(self) -> None:
        self.conn.close()

    # --- 操作 ---

    @rule(question=st.sampled_from(QUESTIONS), value=st.sampled_from(VALUES))
    def answer(self, question: QuestionSpec, value: str) -> None:
        self.callbacks += 1
        callback_id = f"cb-{self.callbacks}"
        self._answer(question, value, callback_id, redelivered=False)
        self.last = ("w", question, value, callback_id)

    @rule(kind=st.sampled_from(("t", "u")))
    def press(self, kind: str) -> None:
        # 見出しの「🎯 外す」(t)と「↩️ 戻す」(u)。1 つの rule にまとめる。別の rule にすると、
        # 道具が列ごとに一部の rule を止めて作るとき、外すと戻すがそろう列が少なくなる
        self._press(kind, TOPIC_A)
        self.last = (kind, TOPIC_A)

    @precondition(lambda self: self.last is not None)
    @rule()
    def redeliver_last(self) -> None:
        # 止まって再開すると、処理し終えて offset を保存する前の update(最大 1 件)が、もう一度
        # 届く
        if self.last[0] == "w":
            _, question, value, callback_id = self.last
            self._answer(question, value, callback_id, redelivered=True)
        else:
            self._press(*self.last)

    @rule(seconds=st.sampled_from((0, 0, 1, 3600)))
    def tick(self, seconds: int) -> None:
        # 0 秒を入れないと、同じ秒の順が作られない。0 を 2 つ置き、同じ秒の順を作りやすくする
        self.now += timedelta(seconds=seconds)
        event(f"tick: {seconds}")

    # --- 操作の中身と model ---

    def _answer(
        self, question: QuestionSpec, value: str, callback_id: str, *, redelivered: bool
    ) -> None:
        result = record_weekly_answer(
            self.conn, question.question_id, question.message_id, value, self.now, callback_id
        )
        expected = (False, None) if redelivered else self._model_answer(question, value)
        assert result.matched
        assert result.duplicate == redelivered
        assert (result.recorded, result.focus_outcome) == expected, (result, expected)
        event(f"answer: recorded={result.recorded} outcome={result.focus_outcome}")
        if redelivered:
            event("redeliver: w")

    def _model_answer(self, question: QuestionSpec, value: str) -> tuple[bool, str | None]:
        """設計 03 §4.2・04 §3 の決まりで、答えの記録と話題の行き先を決める。"""
        state = self.answers[question.question_id]
        before = state.latest
        previous = before.value if before else None
        recorded = previous != value
        outcome = None
        if recorded:
            row = AnswerRow(value, None, None)
            topic = self.topics.get(question.topic_id) if question.topic_id else None
            if topic is not None and value == "no":
                if topic.dismissed:
                    outcome = "already"  # 答える前に外してあった話題は、外したまま
                else:
                    self._model_dismiss(topic, "answer")
                    row = AnswerRow(value, topic.seq, self.now)
                    outcome = "dismissed"
            elif topic is not None and previous == "no" and topic.dismissed:
                # 答えの世代と今の世代が等しいときだけ戻す。手で戻して外し直した話題は戻さない
                if before.seq is not None and before.seq == topic.seq:
                    topic.status, topic.dismissed_at = "candidate", None
                    outcome = "restored"
                elif before.seq is None:
                    outcome = "kept"
                    event("kept: dismissed before the answer")
                else:
                    outcome = "kept"
                    same = before.dismissed_at == topic.dismissed_at
                    event(
                        f"kept: dismissed again after the answer "
                        f"(by {topic.dismissed_by}, same second: {same})"
                    )
            state.rows.append(row)
        latest = value if recorded else previous
        if latest == "yes" and question.profile_line is not None:
            self.proposals[question.question_id] = True
        return recorded, outcome

    def _press(self, kind: str, topic_id: int) -> None:
        """ヘッダのボタン(poller_focus と同じく 1 つのトランザクション)。"""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if kind == "t":
                outcome = dismiss_topic(self.conn, topic_id, self.now)
            else:
                outcome = restore_topic(self.conn, topic_id)
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        topic = self.topics[topic_id]
        if kind == "t" and not topic.dismissed:
            self._model_dismiss(topic, "button")
            expected = "dismissed"
        elif kind == "u" and topic.dismissed:
            topic.status, topic.dismissed_at = "candidate", None
            expected = "restored"
        else:
            expected = "already"
        assert outcome == expected, (kind, outcome, expected)
        event(f"press {kind}: {outcome}")

    def _model_dismiss(self, topic: TopicModel, by: str) -> None:
        """外す(世代を 1 進め、外した時刻を残す)。"""
        topic.status, topic.seq, topic.dismissed_at = "dismissed", topic.seq + 1, self.now
        topic.dismissed_by = by

    # --- 性質(操作のたびに確かめる) ---

    @invariant()
    def topics_match_model(self) -> None:
        for topic_id, model in self.topics.items():
            row = self.conn.execute(
                "SELECT status, dismiss_seq, dismissed_at FROM focus_topics WHERE id = ?",
                (topic_id,),
            ).fetchone()
            assert row["status"] == model.status
            assert row["dismiss_seq"] == model.seq
            expected_at = _iso(model.dismissed_at) if model.dismissed_at else None
            assert row["dismissed_at"] == expected_at

    @invariant()
    def answers_match_model(self) -> None:
        for question_id, model in self.answers.items():
            latest = model.latest
            assert latest_answer(self.conn, question_id) == (latest.value if latest else None)
            # 追記だけ。同じ答えと再配達は書かず、書いた行は後から変えない
            rows = [
                (row["value"], row["focus_dismiss_seq"], row["focus_dismissed_at"])
                for row in self.conn.execute(
                    "SELECT value, focus_dismiss_seq, focus_dismissed_at FROM weekly_answers "
                    "WHERE question_id = ? ORDER BY id",
                    (question_id,),
                )
            ]
            assert rows == [
                (r.value, r.seq, _iso(r.dismissed_at) if r.dismissed_at else None)
                for r in model.rows
            ]

    @invariant()
    def proposals_match_model(self) -> None:
        for question_id, expected in self.proposals.items():
            count = self.conn.execute(
                "SELECT count(*) FROM weekly_profile_proposals WHERE question_id = ?",
                (question_id,),
            ).fetchone()[0]
            assert count == (1 if expected else 0)

    @invariant()
    def each_answer_callback_is_recorded_once(self) -> None:
        count = self.conn.execute(
            "SELECT count(*) FROM processed_callbacks WHERE kind = 'weekly_answer'"
        ).fetchone()[0]
        assert count == self.callbacks


# 設定を変えるときは、machine の設定を土台にする(engineering-catalog の python-uv の小節)。
# CI の設定(毎回同じ列)で GH#584 と GH#506 の前の誤りを見つけるのに、既定の 100 本では
# 足りなかったので、300 本にする
WeeklyFocusMachine.TestCase.settings = settings(
    WeeklyFocusMachine.TestCase.settings, max_examples=300
)
TestWeeklyFocusMachine = WeeklyFocusMachine.TestCase
