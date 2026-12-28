-- GH#828: 外のアプリ(ADR 0008)からの深掘りの依頼。Telegram のキュー(dig_queue)に積むと、夜の一覧・
-- 明朝の予定・朝の選定に混ざるので、別に持つ。記事ごとに 1 行で、頼み直したら同じ行を使う。
-- 作るのは `intel dig-now`。どの経路で掘っても、結果を記帳するときに done にする。作れなければ
-- failed で閉じ、明朝には回さない。
CREATE TABLE dig_outside_requests (
  id           INTEGER PRIMARY KEY,
  item_id      INTEGER NOT NULL UNIQUE REFERENCES items(id),
  status       TEXT    NOT NULL DEFAULT 'requested'
               CHECK (status IN ('requested', 'running', 'done', 'failed')),
  requested_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  started_at   TEXT,
  finished_at  TEXT,
  failure      TEXT    -- 失敗の種類(例外の型名など。外部由来の本文は残さない)
) STRICT;

-- 1 = カードを Telegram に送る(前からある行)。0 = 外のアプリからだけ頼まれた。作り終えた後に
-- Telegram でも頼まれたら 1 に変える
ALTER TABLE dig_results ADD COLUMN telegram INTEGER NOT NULL DEFAULT 1 CHECK (telegram IN (0, 1));
