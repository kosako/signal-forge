-- GH#763: X や投稿者から削除を求められた記事と調査の、取り下げの記録(ADR 0008 の決定 3)。外のアプリへ
-- 渡す一覧(app/reader_list.py)が、その記事と、それをもとに作ったものを外し、相手に消させる。
-- 行は、設計 01 §6 の削除リクエストの手順の中で人が入れる。間違えて入れた行は、消せば元に戻る。
-- 外部キーにしないので、指す行が無くても記録は残る。ただし、記事と調査の行は消さない(最後の行を
-- 消すと、同じ id が次の行に使われ、記録が別の記事や調査に当たる)。
-- kind: item = 記事(items.id)。investigation = 検索で足した投稿や記事を材料にした調査
--       (news_investigations.id)。検索で足したものは item_ids に残らないので、調査の側を指す。
CREATE TABLE withdrawals (
  kind         TEXT    NOT NULL CHECK (kind IN ('item', 'investigation')),
  ref_id       INTEGER NOT NULL,
  withdrawn_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  PRIMARY KEY (kind, ref_id)
) STRICT;
