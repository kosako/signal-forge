-- 深掘りのレビューの呼び出しごとの費用台帳。生成物の保存に失敗しても費用を残す。
-- 旧 dig_results は複数の呼び出しを合算しているため、既存の正の額は結果ごとに 1 行へ移す。
-- 旧行の実際のモデルは残っていないので legacy とする。
CREATE TABLE dig_review_calls (
  id          INTEGER PRIMARY KEY,
  run_id      TEXT,
  item_id     INTEGER NOT NULL REFERENCES items(id),
  model       TEXT    NOT NULL,
  ok          INTEGER NOT NULL CHECK (ok IN (0, 1)),
  cost_usd    REAL    NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
  created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
) STRICT;

CREATE INDEX ix_dig_review_calls_created_at ON dig_review_calls (created_at);

INSERT INTO dig_review_calls (run_id, item_id, model, ok, cost_usd, created_at)
SELECT run_id, item_id, 'legacy', CASE WHEN review_status = 'failed' THEN 0 ELSE 1 END,
       review_cost_usd, created_at
FROM dig_results
WHERE review_cost_usd > 0;
