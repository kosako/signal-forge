-- GH#763: 分析の見出しか要約が、X の投稿の文のコピーになっているか。外のアプリへ期限なしで渡す
-- 一覧(app/reader_list.py)が、コピーを出さないために使う(ADR 0008)。短い日本語の投稿では、
-- LLM が投稿の文をそのまま見出しにすることがある。投稿の文は TTL で消えて後から比べられないので、
-- 分析の時に決めて残す(app/analysis/analyzer.py の _copies_post)。
-- 1 = コピー。0 = コピーでない(比べたか、投稿の文を渡していない)。
-- NULL = 確かめていない(063 より前の行)。コピーでありうるとみなす。
ALTER TABLE analyses ADD COLUMN copies_post INTEGER CHECK (copies_post IN (0, 1));

-- 投稿の文を渡していないと分かる過去の分析は 0 にする。投稿そのものではない記事のうち、X から取り込んだ
-- もの(リンク付きのブックマーク)以外と、ブックマークの投稿の文を渡すようになる(GH#736)前のもの。
UPDATE analyses SET copies_post = 0
WHERE EXISTS (
  SELECT 1 FROM items JOIN sources ON sources.id = items.source_id
  WHERE items.id = analyses.item_id
    AND items.canonical_url NOT LIKE '%://x.com%' AND items.canonical_url NOT LIKE '%.x.com%'
    AND items.canonical_url NOT LIKE '%://twitter.com%'
    AND items.canonical_url NOT LIKE '%.twitter.com%'
    AND (sources.type <> 'x' OR analyses.analyzed_at < '2026-12-22T22:57:19Z')
);

-- 062 の版が記帳したカードは、題が投稿の文のコピーかを確かめていないので残さない。
UPDATE dig_results SET card_json = NULL WHERE card_json IS NOT NULL;
UPDATE news_investigations SET card_json = NULL WHERE card_json IS NOT NULL;
