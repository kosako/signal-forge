-- 朝バッチの通算期限による打ち切りを、段ごとの上限と区別して記録する。
CREATE TABLE budget_cuts_new (
  id         INTEGER PRIMARY KEY,
  created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  run_id     TEXT,
  kind       TEXT    NOT NULL CHECK (kind IN (
    'rss_items', 'collect_time', 'extract_time',
    'collect_deadline', 'extract_deadline', 'analyze_deadline'
  )),
  source_id  INTEGER REFERENCES sources(id),
  deferred   INTEGER NOT NULL CHECK (deferred > 0),
  CHECK ((kind = 'rss_items') = (source_id IS NOT NULL))
) STRICT;

INSERT INTO budget_cuts_new (id, created_at, run_id, kind, source_id, deferred)
SELECT id, created_at, run_id, kind, source_id, deferred FROM budget_cuts;
DROP TABLE budget_cuts;
ALTER TABLE budget_cuts_new RENAME TO budget_cuts;
CREATE INDEX ix_budget_cuts_created ON budget_cuts(created_at);
