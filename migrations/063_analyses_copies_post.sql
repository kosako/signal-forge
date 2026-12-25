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
  SELECT 1 FROM (
    -- host は '.' を先頭に付けたホスト名(https://a.example/1 なら .a.example)
    SELECT sources.type AS source_type,
           '.' || substr(rest, 1, instr(rest, '/') - 1) AS host
    FROM (
      SELECT id, source_id,
             substr(canonical_url, instr(canonical_url, '://') + 3) || '/' AS rest
      FROM items WHERE id = analyses.item_id
    ) AS item JOIN sources ON sources.id = item.source_id
  )
  WHERE host NOT LIKE '%.x.com' AND host NOT LIKE '%.twitter.com'
    AND (source_type <> 'x' OR analyses.analyzed_at < '2026-12-22T22:57:19Z')
);

-- 062 の版が記帳したカードは、題が投稿の文のコピーかを確かめていないので残さない。
UPDATE dig_results SET card_json = NULL WHERE card_json IS NOT NULL;
UPDATE news_investigations SET card_json = NULL WHERE card_json IS NOT NULL;
