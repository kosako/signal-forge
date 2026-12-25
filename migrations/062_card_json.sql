-- GH#763: 外のアプリへ渡すカードの中身(ADR 0008)。card_text は Telegram に送る HTML で、案内の文や
-- vault の path が混ざり、X の投稿の深掘りでは投稿の文の引用も入る。送る文から後で取り出さず、生成の
-- ときに同じ材料から欄を分けて記帳する。欄の形は設計 01 §7。
-- この migration より前に記帳した行は NULL のまま(過去のカードの取り込みは GH#764)。
ALTER TABLE dig_results ADD COLUMN card_json TEXT
  CHECK (card_json IS NULL OR json_valid(card_json));
ALTER TABLE news_investigations ADD COLUMN card_json TEXT
  CHECK (card_json IS NULL OR json_valid(card_json));
