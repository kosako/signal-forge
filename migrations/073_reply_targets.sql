-- GH#841: 記事の文を送ったメッセージ(🇯🇵 和訳と、追い掛けの 📖 詳しく)と、その記事の対応。
-- これらへのリプライを、記事への感想として受け付けるために使う。
--   message_id     Telegram の message_id(送り先は owner の chat だけ)
--   dig_result_id  深掘りカードから送った和訳なら、そのカード。リプライは、カードへのリプライと
--                  同じに扱う。記事と追い掛けから送ったものは NULL
CREATE TABLE reply_targets (
  message_id     INTEGER PRIMARY KEY,
  item_id        INTEGER NOT NULL REFERENCES items(id),
  dig_result_id  INTEGER REFERENCES dig_results(id),
  sent_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
) STRICT;
