-- GH#778: X を読みに行って 0 件だった日と、当日の枠が無く読まなかった日を分ける。どちらも api_reads は 0 で、
-- 分けないと、X が空の応答を返し続けても新着なしの知らせが出ない(設計 02 §2)。
-- 1 = 予定した読み取りをすべて要求して終わった。0 = 枠や rate limit で要求しなかった読み取りがある、失敗した、
-- この migration より前の行(前の行は、api_reads で見分ける)。
ALTER TABLE collect_runs ADD COLUMN requested INTEGER NOT NULL DEFAULT 0
  CHECK (requested IN (0, 1));
