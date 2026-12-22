-- 記事の和訳の依頼(GH#719)。Telegram の記事のメッセージの 🇯🇵 和訳で頼まれた 1 回分が 1 行。日本語
-- 以外の Web 記事の本文を LLM で訳し、押されたメッセージへの返信で送る(設計 06 §10)。
-- 状態: requested(依頼を受けた)→ running(作っている)→ done(訳した)/ failed(作れなかった)。
-- 同じメッセージの依頼は、失敗したものを除いて 1 つだけにする(続けて押しても 2 回作らない)。失敗した
-- 行は残し、頼み直しは新しい行にする(1 日の上限は、失敗した分も含めた受け付けの数で数える)。
-- sent_parts は、数通に分けた和訳のうち送り終えた通数(途中で送れなかったら、続きから送る)。sent_at は
-- 和訳、または作れなかった知らせを送り終えた時刻。
-- translation_ja は記事の本文と同じ期間だけ持つ(translated_at から数えて purge が NULL にする)。
CREATE TABLE item_translations (
  id                  INTEGER PRIMARY KEY,
  item_id             INTEGER NOT NULL REFERENCES items(id),
  reply_to_message_id INTEGER NOT NULL,   -- 押された Telegram のメッセージ(和訳はその返信で送る)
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

CREATE UNIQUE INDEX ux_item_translations_live
  ON item_translations (item_id, reply_to_message_id) WHERE status <> 'failed';
CREATE INDEX ix_item_translations_status ON item_translations (status);
