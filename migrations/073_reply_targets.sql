-- GH#841: 記事の文を送ったメッセージ(🇯🇵 和訳と、追い掛けの 📖 詳しく)と、その記事の対応。
-- これらへのリプライを、記事への感想として受け付けるために使う。
--   chat_id        送り先の chat
--   message_id     Telegram の message_id。chat ごとの番号なので、chat_id との組で一意にする
--   dig_result_id  深掘りカードから送った和訳なら、そのカード。リプライは、カードへのリプライと
--                  同じに扱う。記事と追い掛けから送ったものは NULL
CREATE TABLE reply_targets (
  chat_id        INTEGER NOT NULL,
  message_id     INTEGER NOT NULL,
  item_id        INTEGER NOT NULL REFERENCES items(id),
  dig_result_id  INTEGER REFERENCES dig_results(id),
  sent_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  PRIMARY KEY (chat_id, message_id)
) STRICT;
