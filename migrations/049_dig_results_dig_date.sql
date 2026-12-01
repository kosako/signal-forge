-- GH#481: 日次上限は記帳時刻でなく、候補を選んだ JST 暦日に帰属させる。
-- 既存行は従来の集計と同じ日付で埋める。
ALTER TABLE dig_results ADD COLUMN dig_date TEXT;
UPDATE dig_results SET dig_date = date(created_at, '+9 hours');
