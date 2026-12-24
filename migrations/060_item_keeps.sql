-- GH#757: 気に入った記事に付ける「⭐ 保存版」(設計 04 §3・06 §11)。1 つの記事を扱うメッセージ(朝の
-- 記事・深掘りカード・🔖 の追い掛け)のどれから押しても、同じ 1 行になる。外すと行を消す。
-- 反応(signals)には書かない(👍 や「読んだ」とは別の記録で、KPI・今の重点・週の仮説の問いを変えない)。
--   item_id  保存版にした記事(1 つの記事に 1 行)
--   kept_at  保存版にした時刻(UTC)
CREATE TABLE item_keeps (
  item_id  INTEGER PRIMARY KEY REFERENCES items(id),
  kept_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
) STRICT;
