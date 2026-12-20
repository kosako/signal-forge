-- 深掘りカードの 🇯🇵 和訳(GH#708)。日本語以外の Web 記事の対訳から、原文の折りたたみを除いた
-- 日本語の文だけを残す。公開のときに消す source_note_markdown とは別の列にし、公開の後も残す
-- (本文の保存の期間を過ぎたら purge が NULL にする)。translation_sent_at は和訳を送り終えた時刻で、
-- 同じカードの和訳を 2 回送らないための印。
ALTER TABLE dig_results ADD COLUMN translation_ja TEXT;
ALTER TABLE dig_results ADD COLUMN translation_sent_at TEXT;
