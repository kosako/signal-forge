-- GH#826: 外のアプリ(ADR 0008)からも記事の和訳を頼めるよう、返信先のメッセージの列を空にできるように
-- する。NULL = 外のアプリから頼まれた。和訳も、作れなかった知らせも Telegram に送らない(sent_at は
-- 空のまま)。
-- 列の NOT NULL を外すには表の作り直しが要る(SQLite)。item_translations を参照する表・トリガ・
-- ビューは無い。ほかの列・既定値・制約と、2 つの索引は 058 のまま。
CREATE TABLE item_translations_new (
  id                  INTEGER PRIMARY KEY,
  item_id             INTEGER NOT NULL REFERENCES items(id),
  reply_to_message_id INTEGER,            -- 押された Telegram のメッセージ(和訳はその返信で送る)
  status              TEXT    NOT NULL DEFAULT 'requested'
                      CHECK (status IN ('requested', 'running', 'done', 'failed')),
  requested_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  started_at          TEXT,
  finished_at         TEXT,
  failure             TEXT,               -- 失敗の種類(例外の型名など。外部由来の本文は残さない)
  translation_ja      TEXT,
  translated_at       TEXT,               -- 訳した時刻(深掘りの対訳などを使い回したら、その時刻)
  sent_parts          INTEGER NOT NULL DEFAULT 0 CHECK (sent_parts >= 0),
  sent_at             TEXT
) STRICT;

INSERT INTO item_translations_new (
  id, item_id, reply_to_message_id, status, requested_at, started_at, finished_at, failure,
  translation_ja, translated_at, sent_parts, sent_at
)
SELECT id, item_id, reply_to_message_id, status, requested_at, started_at, finished_at, failure,
       translation_ja, translated_at, sent_parts, sent_at
FROM item_translations;

DROP TABLE item_translations;
ALTER TABLE item_translations_new RENAME TO item_translations;

CREATE UNIQUE INDEX ux_item_translations_live
  ON item_translations (item_id, reply_to_message_id) WHERE status <> 'failed';
CREATE INDEX ix_item_translations_status ON item_translations (status);
-- 上の UNIQUE は NULL 同士を別の値として扱うので、外のアプリからの依頼は別に 1 つに絞る。できた後は、
-- 期限で消えた和訳を頼み直せるよう、終わっていない依頼だけを見る
CREATE UNIQUE INDEX ux_item_translations_outside
  ON item_translations (item_id)
  WHERE reply_to_message_id IS NULL AND status IN ('requested', 'running');
