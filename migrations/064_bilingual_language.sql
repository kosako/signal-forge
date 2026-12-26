-- GH#765: 外のアプリへ対訳を渡してよいかを、対訳にした本文の言語で決める(ADR 0008)。深掘りは、言語を
-- 決めきれない本文(コードが本文より多い日本語の記事など)にも対訳を作り、そこには日本語の原文が入る。
-- 分析の行の source_language は使わない。分析の後に本文を取り直すと、対訳にした本文とずれる。
-- NULL = 対訳でない、本文にかなが混じる、言語を決めきれない、この migration より前に記帳した。どれも
-- 渡さない。
ALTER TABLE dig_results ADD COLUMN bilingual_language TEXT
  CHECK (bilingual_language IN ('en', 'zh', 'ko', 'other'));
