-- ヘッダの行と、その写しの番号で出来事を識別する。同じ見出しでも別の番号や世代は別の依頼。
-- ヘッダの無い CLI 依頼は trend_json の内容から作る世代を使う。旧行は写しとの一致が
-- 1 通に定まる場合だけ世代を埋める。定まらない行を誤った世代に結び付けないため NULL に残す。
-- 子の investigation_x_reads は旧 id を参照する。親表の DROP が遅延 FK 違反として
-- 数えられるため、子を一時退避して親の作り直し後に同じ id で戻す。
PRAGMA defer_foreign_keys = ON;
CREATE TEMP TABLE investigation_x_reads_backup AS SELECT * FROM investigation_x_reads;
DELETE FROM investigation_x_reads;

CREATE TABLE news_investigations_new (
  id                  INTEGER PRIMARY KEY,
  digest_id           INTEGER NOT NULL REFERENCES digests(id),
  generation_key      TEXT,             -- header:<digest_messages.id> / trend:<SHA-256> / 旧行は NULL
  event_index         INTEGER NOT NULL CHECK (event_index >= 1),
  label               TEXT NOT NULL,
  summary             TEXT NOT NULL,
  item_ids            TEXT NOT NULL CHECK (json_valid(item_ids)),
  status              TEXT NOT NULL DEFAULT 'requested'
                      CHECK (status IN ('requested', 'running', 'done', 'failed')),
  requested_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  started_at          TEXT,
  finished_at         TEXT,
  failure             TEXT,
  note_name           TEXT,
  note_markdown       TEXT,
  card_text           TEXT,
  published_at        TEXT,
  message_id          INTEGER,
  sent_at             TEXT,
  request_callback_id TEXT,
  UNIQUE (digest_id, generation_key, event_index)
) STRICT;

INSERT INTO news_investigations_new (
  id, digest_id, event_index, label, summary, item_ids, status, requested_at,
  started_at, finished_at, failure, note_name, note_markdown, card_text,
  published_at, message_id, sent_at, request_callback_id
)
SELECT id, digest_id, event_index, label, summary, item_ids, status, requested_at,
       started_at, finished_at, failure, note_name, note_markdown, card_text,
       published_at, message_id, sent_at, request_callback_id
FROM news_investigations;

UPDATE news_investigations_new AS n
SET generation_key = (
  SELECT 'header:' || dm.id FROM digest_messages AS dm
  WHERE dm.digest_id = n.digest_id AND dm.item_id IS NULL AND dm.news_json IS NOT NULL
    AND json_extract(dm.news_json, '$.events[' || (n.event_index - 1) || '].label') = n.label
    AND json_extract(dm.news_json, '$.events[' || (n.event_index - 1) || '].summary') = n.summary
    AND json(COALESCE(
      json_extract(dm.news_json, '$.events[' || (n.event_index - 1) || '].source_ids'),
      json_extract(dm.news_json, '$.events[' || (n.event_index - 1) || '].item_ids')
    )) = json(n.item_ids)
)
WHERE (
  SELECT count(*) FROM digest_messages AS dm
  WHERE dm.digest_id = n.digest_id AND dm.item_id IS NULL AND dm.news_json IS NOT NULL
    AND json_extract(dm.news_json, '$.events[' || (n.event_index - 1) || '].label') = n.label
    AND json_extract(dm.news_json, '$.events[' || (n.event_index - 1) || '].summary') = n.summary
    AND json(COALESCE(
      json_extract(dm.news_json, '$.events[' || (n.event_index - 1) || '].source_ids'),
      json_extract(dm.news_json, '$.events[' || (n.event_index - 1) || '].item_ids')
    )) = json(n.item_ids)
) = 1;

DROP TABLE news_investigations;
ALTER TABLE news_investigations_new RENAME TO news_investigations;
CREATE INDEX ix_news_investigations_status ON news_investigations (status);
INSERT INTO investigation_x_reads (
  id, investigation_id, searched_at, query, status, api_reads, estimated_cost_usd
)
SELECT id, investigation_id, searched_at, query, status, api_reads, estimated_cost_usd
FROM investigation_x_reads_backup;
DROP TABLE investigation_x_reads_backup;
