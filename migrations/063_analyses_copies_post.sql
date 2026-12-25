-- GH#763: 分析の見出しか要約が、X の投稿の文のコピーになっているか。外のアプリへ期限なしで渡す
-- 一覧(app/reader_list.py)が、コピーを出さないために使う(ADR 0008)。短い日本語の投稿では、
-- LLM が投稿の文をそのまま見出しにすることがある。投稿の文は TTL で消えて後から比べられないので、
-- 分析の時に決めて残す(app/analysis/analyzer.py の _copies_post)。
-- 1 = コピー。0 = 比べて、コピーでなかった。NULL = 投稿の文を読まずに作った分析か、063 より前の行。
ALTER TABLE analyses ADD COLUMN copies_post INTEGER CHECK (copies_post IN (0, 1));
