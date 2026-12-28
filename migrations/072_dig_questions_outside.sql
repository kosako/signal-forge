-- GH#829: 外のアプリ(ADR 0008)からも、深掘りへの質問と感想を送れるようにする。
--   telegram      1 = 本人のリプライかカードのボタン。0 = 外のアプリ。返事も、作れなかった知らせも
--                 Telegram に送らない(answer_message_id・sent_at は空のまま)
--   item_note_id  外のアプリの行と一緒に記録した感想。感想を足さないやり直しと、message_id で対応が
--                 分かる Telegram のリプライでは NULL
-- 本人のリプライに必須だったメッセージの id を、外のアプリの行では空にする。CHECK を変えるには表の
-- 作り直しが要る(SQLite)。ほかの表・トリガ・ビューは dig_questions を参照しない。自分を指す
-- retry_of は、新しい表の名前で書く(古い表を指すと、消すときに外部キーの違反になる。名前を変えると、
-- 参照先の名前も一緒に変わる)。id は受付の順序の目盛り(migration 022)なので、そのまま写す。
CREATE TABLE dig_questions_new (
  id                   INTEGER PRIMARY KEY,
  dig_result_id        INTEGER NOT NULL REFERENCES dig_results(id),
  question             TEXT NOT NULL,     -- 本人が書いた文(ボタンなら決まった依頼文)
  question_message_id  INTEGER,           -- 本人のリプライの message_id(ボタンと外のアプリは NULL)
  request              TEXT CHECK (request IN ('summary', 'more')),
  status               TEXT NOT NULL DEFAULT 'pending'
                         CHECK (status IN ('pending', 'answered', 'failed')),
  kind                 TEXT CHECK (kind IN ('question', 'take', 'both')),
  answer               TEXT,
  error                TEXT,
  created_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  answered_at          TEXT,
  answer_message_id    INTEGER,
  sent_at              TEXT,
  take_recorded_at     TEXT,
  redig                INTEGER NOT NULL DEFAULT 0 CHECK (redig IN (0, 1)),
  retry_of             INTEGER REFERENCES dig_questions_new(id),
  received_signal_id   INTEGER,
  discussion_id        INTEGER REFERENCES dig_discussions(id),
  discussion_wrap      INTEGER NOT NULL DEFAULT 0 CHECK (discussion_wrap IN (0, 1)),
  telegram             INTEGER NOT NULL DEFAULT 1 CHECK (telegram IN (0, 1)),
  item_note_id         INTEGER REFERENCES item_notes(id),
  CHECK (
    CASE telegram
      WHEN 1 THEN (request IS NULL) = (question_message_id IS NOT NULL) AND item_note_id IS NULL
      ELSE request IS NULL AND question_message_id IS NULL AND answer_message_id IS NULL
    END
  )
) STRICT;

INSERT INTO dig_questions_new (
  id, dig_result_id, question, question_message_id, request, status, kind, answer, error,
  created_at, answered_at, answer_message_id, sent_at, take_recorded_at, redig, retry_of,
  received_signal_id, discussion_id, discussion_wrap
)
SELECT id, dig_result_id, question, question_message_id, request, status, kind, answer, error,
       created_at, answered_at, answer_message_id, sent_at, take_recorded_at, redig, retry_of,
       received_signal_id, discussion_id, discussion_wrap
FROM dig_questions ORDER BY id;

DROP TABLE dig_questions;
ALTER TABLE dig_questions_new RENAME TO dig_questions;

CREATE INDEX ix_dig_questions_thread ON dig_questions(dig_result_id);
CREATE INDEX ix_dig_questions_pending ON dig_questions(id) WHERE status = 'pending';
CREATE INDEX ix_dig_questions_unsent ON dig_questions(id)
  WHERE status <> 'pending' AND answer_message_id IS NULL AND telegram = 1;
CREATE INDEX ix_dig_questions_answer_message ON dig_questions(answer_message_id)
  WHERE answer_message_id IS NOT NULL;
CREATE UNIQUE INDEX ux_dig_questions_question_message ON dig_questions(question_message_id);
-- 外のアプリの感想は、返事を送らずに記録する(app/dig_take.py)。送った印は条件に入れない
CREATE INDEX ix_dig_questions_take_unrecorded ON dig_questions(id)
  WHERE status = 'answered' AND kind IN ('take', 'both') AND take_recorded_at IS NULL;
CREATE UNIQUE INDEX ux_dig_questions_request ON dig_questions(dig_result_id, request)
  WHERE request IS NOT NULL;
CREATE INDEX ix_dig_questions_discussion ON dig_questions(discussion_id)
  WHERE discussion_id IS NOT NULL;
-- 感想の一覧から、質問として出したものを除くときの照合(ほかの行は NULL)
CREATE INDEX ix_dig_questions_item_note ON dig_questions(item_note_id)
  WHERE item_note_id IS NOT NULL;
